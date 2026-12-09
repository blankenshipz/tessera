# ADR 0273: Remote route idempotency rows keep a digest, not the whole route state

## Status

Accepted. No schema change and no migration. Narrows what the control store writes into
`idempotency.response_json` for the internal remote-route paths only. The event log, the
route-state history and every other idempotency path are unchanged.

## Context

The control database grows by roughly 9 to 11 GB a day while long remote routes run. Every
provider poll of a running route goes through four store commands, and each one returned the
whole route state, which `Store._mutate` then stored again, uncapped and never pruned, as
the command's idempotency response:

- `begin` (the effect intent), key `uuid4` made inside the call;
- the proxy claim and its recheck after credential resolution (`claim_proxy`), key `uuid4`
  made inside the call;
- `record` (the provider receipt), key = the effect id.

The route state grows by about 0.7 KB per poll (one effect plus one receipt), so these rows
grow with the square of a route's poll count. They duplicate state that is already kept: each
`begin` and `record` also writes the full state as a `remote_execution.state` event. On a
synthetic 300-poll proxy route (test below) the internal-path idempotency rows reached
127.4 MB, from 43.6 KB per poll at the start to 751 KB per poll at the end.

Two smaller internal route paths follow the same pattern with small responses: the group
cleanup audit (`record_group_cleanup`) and the trusted server's claim refusal
(`record_claim_refused`), both with a `uuid4` key made inside the call.

## Decision

1. **`Store._mutate` can store a digest stub instead of the response.** Two optional
   arguments, both off by default so every other caller behaves exactly as before:
   - `stub_response(status, response)` returns what to store. `store.idempotency_stub`
     builds it: `{"idempotency_stub": "digest_only", "digest": <canonical digest of the
     response>, "bytes": <its size>}` plus any anchors a replay needs. It is written by the
     same `INSERT` in the same `BEGIN IMMEDIATE` transaction as the command's state and
     events, so the one-transaction rule and the key's primary-key uniqueness are unchanged.
   - `replay_stub(connection, principal, stub)` rebuilds the response for a same-key,
     same-request retry, in the retry's transaction. The rebuilt response must have the
     stub's digest or the retry is refused with `Conflict`. With no `replay_stub`, a retry of
     a stubbed row is refused with `Conflict`. A request with a different body under the same
     key is still refused first ("Idempotency key was already used with a different
     request."). The held-restore refusal and `replay_guard` still run as before.
   Stub detection only applies when the caller passes `stub_response`, and a row written
   before this change (a full response) still replays as it did.

2. **One-use server keys store a stub that is never replayed.** `begin`, `claim_proxy`
   (claim and recheck), `record_group_cleanup` and `record_claim_refused` pass
   `remote_execution.digest_only`. Their key is `uuid4().hex`, made inside the store method,
   never returned in the response and never accepted from a caller, so no second request can
   carry it. We keep a stub row rather than no row so the write stays where it was, inside
   the command's transaction, and any impossible replay fails closed. Callers still get the
   full live response from the command; only the stored copy changes.

3. **`record` stores a stub that replays from the saved state event.** A receipt's key is
   its effect id, which the worker can send again with the same body. Its stub also names
   the route id and the revision the receipt saved. A retry reads the newest
   `remote_execution.state` event of that route at that revision, scoped to the caller's
   organization, and returns it only if its canonical digest equals the stub's. That event
   is exactly the response the receipt returned (the same dict, saved by `_save`), so the
   retry gets the same result as before, also after the route moved on; nothing is written.
   If the event is missing or differs, the retry is refused with `Conflict` and the worker
   reads the route instead. Like the full-response replay it replaces, the replay reads under
   the caller's organization and does not re-run the receipt's admission checks.

4. **Unchanged.** Campaign-path idempotency (delegated steps, `campaign_step_intents`),
   human route commands (`command`, `worker_cancel`, `propose`, whose keys come from
   callers), heartbeats and lease renewals (their key is passed in by the caller and shared
   with client-retriable HTTP routes; rows are small), the event log and route-state
   history, effect budgets, fences, leases, custody, budgets and every admission check.

## Consequences

- On the synthetic 300-poll proxy route, internal-path idempotency bytes fall from
  127.4 MB to 0.17 MB: about 560 bytes per poll (four stub rows), flat across the route
  (560 at the start, 567 at the end) while the route state itself reaches about 255 KB.
- Rows already written stay as they are; trimming them is a separate offline tool.
- The route-state event history is still quadratic and is now the larger part of the
  growth. Collapsing unchanged consecutive polls is separate work.
- A future tool that rewrites superseded `remote_execution.state` events must keep any state
  a recent receipt stub points at, or a late retry of that receipt is refused (fail closed,
  not wrong).

## Verification

`tests/test_route_idempotency_digest.py`: every internal route row is a stub of at most
300 bytes with no route state; a retried receipt returns the exact saved state, also after
the route moved on, and writes nothing; a retry with a different body is refused; a
tampered saved state refuses the retry; a failing stub write rolls back the receipt's state
event and row together; a stubbed one-use row is never replayed and a full row from before
still replays; a 300-poll route keeps idempotency bytes per poll flat.
