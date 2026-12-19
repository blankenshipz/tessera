# ADR 0331: A start refused before its provider call is retried, never latched as started

## Status

Accepted. Ships **on**. Narrows the begin-once rule of control's route effects
(`RemoteExecutionStore.begin`) for `start` only, using the "never sent" reading of
[ADR 0205](0205-salad-precreate-auto-release.md) (amendment) and the server windows of
[ADR 0235](0235-presend-failure-classes.md).

No control schema change, no migration, no new table or column, no guardian change, no
setting. Two optional live receipt fields, absent unless a refusal happened, so other
receipts keep their digests.

## Upgrade, mixed versions and rollback

- **Restart.** Control and the executor (the trusted server runs inside the live check child).
- **Mixed versions.** An older executor never asks for a second start, so the widened begin is
  never reached. A newer executor against an older control gets the old
  `Conflict("Effect already attempted")` on its retry: the run fails before start and falls
  through to the exact cancel/stop with `start_refused_before_call` set, which is still never
  latched as started.
- **Rollback.** Restart the previous build. A route that holds more than one start effect is
  read by every older reader as "a start may have been sent" (conservative).

## Context

e-08 (2026-12-18): the trusted server refused a Salad `start` before any provider call
(`operation=start detail=preflight_stale_after_ready`). `_refused_before_call` recorded
`salad_proxy.claim_refused` and *returned* `ProxyResult(status="unknown",
reason="admission_denied", presend=<window>)`. The live check inspected the create result for
exactly this shape but not the start result: it latched the route "started", stamped `start`,
waited for a group that was never started, and the stage settled 13c.

## Decision

1. **A start is latched only once it may have been sent.** After the start dispatch the live
   check reads the route's newest effect. When it is a start whose receipts have exactly the
   trusted server's own pre-call refusal shape (`salad_precreate.server_refused_start`:
   `effect_unsent`, the same `SERVER_PRESEND` window on every receipt, `proxy_detail` empty or
   that window, no other exchange field, no evidence), the start is not latched and `start`
   is not stamped. The server names a window on the result only after it recorded
   `salad_proxy.claim_refused` for the nonce. Any other start result (accepted, unknown after
   send, a transport refusal) is latched as before and never repeated.
2. **An unsent start is retried, bounded.** At most `START_PREFLIGHT_ATTEMPTS` (4) start
   dispatches in all, never past the run deadline, beating the guardian and pausing
   `START_PREFLIGHT_BACKOFF_SECONDS` between them. Before each retry the route (left `unknown`
   by the refusal's receipt) must read stopped and settled again by at most
   `RESTART_SETTLE_READS` (3) exact observes, as control's begin requires. Each retry counts
   `start_refused_retries`. Giving up records the last window as `start_refused_before_call`
   and fails the run at the `start_failed` step, falling through to the exact cancel/stop like
   a create refused before its call. On an accepted retry `start_refused_before_call` is absent.
   The failed fresh-preflight read retry (`start_preflight_retries`) is unchanged and applies
   inside each dispatch.
3. **Control admits a second start only after provably unsent starts.** `begin("start")` on a
   route that already holds a start effect is admitted only when every earlier start effect is
   provably unsent (`salad_unclaimed.prior_starts_unsent`): its receipts have the shape of (1)
   AND the same organization holds the server's `salad_proxy.claim_refused` record for that
   nonce, route and `start` action, with `provider_call_made` false and the same window; and
   the route holds fewer than `salad_precreate.START_EFFECT_LIMIT` (4) start effects. Read in
   the same transaction that commits the intent, under the caller's organization. All other
   start checks (approval, desired run, stopped and terminated group, fresh preflight, use-time
   authority and admission hooks) are unchanged. Create, stop and delete stay begin-once.
4. **Use-time admission stays full on a re-start.** `preflight_authority` counts a route as
   launched only for a start that is not provably unsent (`salad_unclaimed.sent_starts`), so a
   re-start still runs workload admission and does not get the launched route's soft-lease
   lapse tolerance.

## Invariant

A start is latched only once it was sent or may have been; an unsent start is retried at most
three times (four dispatches); a second start effect is admitted only when every prior start
on the route is provably unsent by control's own record.

## Not changed

Readers that treat any start effect as "may have launched" (the running latch's reconnect
reading, `campaign_salad_stop_retry`, `campaign_provider_salad`, the heartbeat's authority
refusal path) stay conservative: for a route whose starts were all unsent they still read it
as possibly launched, exactly as they did for the single unsent start before this change.
