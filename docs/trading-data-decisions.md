# Trading data decisions

> **EXPERIMENTAL.** These decisions belong to the [trading security master](trading-security-master.md),
> which is not fit for research use yet and works only while the Trading module is enabled.

A trading data decision changes what the security master stores or how a proposal ends:

- **Builds:** fetch the proposed sources, then write a new master.
- **Final-return policies:** approve the policy that a final return may cite.
- **Review items:** record how an uncertain event, such as a delisting, is resolved.
- **Proposals:** reject one, or withdraw one you made.

Agents read and propose, and a proposer can withdraw its own proposal. Every other decision is the
instance owner's, with one optional exception: the owner can sign a
[trading data rule](involvement-levels.md#trading-data-builds) in an approval delegation, which lets an
enrolled agent run the proposed builds that the rule covers. Without that rule, no agent runs a build.
Policies, resolutions and rejections always stay with the owner.

**Live order execution does not exist in Tessera.** It is out of scope and fails closed: there is no
route, tool, rule or label for submitting a live order, and no decision on this page can lead to one.
Approving a policy or running a build changes research data only.

## Decision commands and access

Routes are under `/trading/data/secmaster`. Each one is a `POST` and needs an `Idempotency-Key` header,
except `reconcile`, which takes neither a key nor a body.

| Command | Route | Who | What it changes |
|---|---|---|---|
| `run_build` | `/builds/{proposal_id}/run` | Instance owner | The logs of the proposed sources (vendor, EDGAR), the master log and the proposal's status. |
| `approve_policy` | `/policies/{proposal_id}/approve` | Instance owner | Adds the approved policy to the review log; the proposal becomes `approved`. |
| `resolve_item` | `/review/{item_id}/resolve` | Instance owner | Adds a resolution to the review log. No proposal is involved. |
| `approve_resolution` | `/resolutions/{proposal_id}/approve` | Instance owner | Adds the proposed resolution to the review log; the proposal becomes `approved`. |
| `reject` | `/proposals/{proposal_id}/reject` | Instance owner | The proposal becomes `rejected`. |
| `withdraw` | `/proposals/{proposal_id}/withdraw` | Its proposer: an agent with `data:propose`, or a person | The proposal becomes `withdrawn`. |
| Delegated decision | `/proposals/{proposal_id}/delegated-decision` | An agent with `data:decide_delegated`, under a signed trading data rule | The same as `run_build`, for a proposed build only. |
| `reconcile` | `/delegated-decisions/reconcile` | Instance owner | Finishes or reports each delegated decision that an interrupted call left open. |

An agent that calls an owner route gets 403 `owner_route_denied`. Withdrawing another principal's
proposal is refused with 409 `proposal_not_yours`.

A decision about a proposal names its digest, so you decide exactly what you read:

```json
{"expected_digest": "<the proposal's digest>", "rationale": "optional, up to 500 characters"}
```

`resolve_item` takes `values` and a required `rationale` instead. A delegated decision takes
`delegation_id` and `expected_digest`, and no rationale. An approval or resolution takes
effect from the time it is made; it does not change what was known earlier.

## Delegated builds

A delegated decision runs the build only if the delegation's trading data rule, its caps, the
[involvement level](involvement-levels.md) and the self-approval rule all allow it. Otherwise it is
refused with 409 `outside_delegation`, which names the reasons, and the proposal waits for the owner.
That is final for the delegated path: asking again, under another delegation too, changes nothing.

- **It runs at most once.** If a response is lost, send the same request again, with the same key or a
  new one. It finishes an interrupted decision or returns the recorded outcome.
- **The owner can finish it too.** `reconcile` settles every delegated decision that is still open and
  reports each one. Nothing runs it on a schedule. An interrupted decision that the delegation or the
  level no longer covers is closed without running.
- **Records that disagree stop it.** If control has a decision as settled but the security master no
  longer shows it, for example after its files alone were restored, the request is refused with 409
  `outcome_unknown` and nothing runs.

## Idempotency and safe retries

This section describes the six named commands. Delegated decisions are described above.


If a response is lost, send the same request again with the same `Idempotency-Key`. The key is bound
to a digest of the whole request: the command, its target, the expected digest or values, and the
rationale. Keys belong to the caller who used them and are shared by all six commands.

| You send | You get |
|---|---|
| The same key and the same request | The stored response of the first call. Nothing runs or is written again. |
| The same key with anything changed, the rationale included | 409 `idempotency_conflict` |
| The same key on another command | 409 `idempotency_conflict` |
| A new key for a proposal that is already decided | 409 `proposal_not_pending` |

An approval or resolution first records what it is about to do (its intent), then writes the review
log, then records the decision. If it is interrupted in between, the next decision request of any kind
settles it first:

- **The row reached the review log:** Tessera finishes recording the decision. If that request is a
  retry of the interrupted one, it gets the recorded response and no second row is written. The
  response's `report` is `null` if the write's report was lost.
- **The row did not:** Tessera drops the intent, and the request runs normally.

A request that was refused before it was recorded does not use up its key. The same key still works
once the reason for the refusal is gone.

The `tessera trading secmaster` commands send no key. After an interrupted command, read `status` and
the proposal before you repeat it.

## Single-flight builds

One build runs at a time for a data root, whichever process on the machine started it. Before it
fetches anything, `run_build`:

1. takes a build lock that the API, the CLI and any other process on that machine share;
2. records a claim: the proposal, its digest and the current head of each security master log.

While that build runs, another `run_build` gets 409 `build_in_progress` at once. It does not wait and
does not fetch. This also applies to a retry with the running build's own key: wait, then retry to get
the stored response. The proposal being built cannot be rejected or withdrawn either.

A build that finishes but could not read a source answers with status `failed`. That is a recorded
outcome, not an unknown one: a retry with the same key returns it again. To try once more, propose a
new build.

## Restore hold

After a restore, the control plane's recovery state is `held_restore` (see [recovery](recovery.md)).
While it is, all six commands, delegated decisions and `reconcile` are refused before their
first write. The refusal is 409 `restore_hold` for the six commands. This
includes a retry that would otherwise return a stored response. Reads still answer.

A hold can also start while a build is fetching. The build checks again before each source, before it
writes the master and before it records its result, and stops with 409 `restore_hold`:

- no new master is written if the hold started before that step;
- no completion or decision is recorded;
- rows already ingested from a source stay in that source's log.

The claim then has no outcome, so the build is reported as described next. If the recovery state
cannot be read, it counts as held. An instance with no control database file has nothing to hold.

## Unknown outcomes and crash reconciliation

### Interrupted approvals and resolutions

If a process dies while it approves a policy or a resolution, the proposal reads as follows until the
next decision request settles it, as described under
[Idempotency and safe retries](#idempotency-and-safe-retries):

- `outcome_unknown` if the row reached the review log, or if Tessera cannot tell. Its `reconciliation`
  has the `intent_id`, the `command` and a `state`: `applied` or `unclear`.
- `proposed` if the row did not reach the log. You can still decide it.

`GET /trading/data/secmaster/status` lists every interrupted decision that is `applied` or `unclear`
under `unknown_outcome_decisions`, with a `count`. This includes a direct `resolve_item`, which has no
proposal to read. Each entry has the `intent_id`, `command`, `proposal_id` (`null` for a direct
decision), `by`, `at` and `state`, and a `result` that names the review item or policy. The `result` is
left out while a sealed window limits reads. The key is absent when there is nothing to list.

Settling runs the review log's recovery first, which removes a partly written batch. A write whose own
rollback failed can therefore still be settled. Unreadable lines in the ingest journal make a decision
`unclear` only if nothing readable settles it and such a line could hold its outcome.

Reading a proposal or the status never settles a decision. Once an `applied` decision is settled, the proposal is
`approved` and cannot be rejected or withdrawn. While a `state` is `unclear`, all six commands are
refused with 409 `outcome_unknown`, because the review log may hold a decision that is not recorded.

### Interrupted builds

If a process dies after it claimed a build, for example because it was killed or the machine lost
power, nobody can tell from the claim alone how far it got. The proposal's status becomes
`outcome_unknown`, and running it again is refused with 409 `outcome_unknown`, whatever key you use. A
build that stops on an unexpected error is reported the same way.

Tessera never runs such a build again by itself. The first run may have added rows to some logs, and a
second one would fetch again and hide what the first one did.

### Inspect it

- `GET /trading/data/secmaster/status` lists these builds under `unknown_outcome_builds`, with a
  `count`. The list empties after the next build that succeeds.
- `GET /trading/data/secmaster/proposals/{proposal_id}` (and the list at `/proposals`) shows the same
  details in the proposal's `reconciliation`.

| Field | Meaning |
|---|---|
| `claim_id`, `claimed_at`, `claimed_by`, `sources` | Which build it was, and what it was going to fetch. |
| `claimed_digest`, `stored_proposal_digest` | The digest that was claimed and the one the proposal has. For a proposed build they should be equal. |
| `logs` | For each security master log, its head before the claim (`pre_claim`), its head at the time of the comparison (`stored`), and whether they differ (`changed`). |
| `changed_logs` | The logs that differ. |

A changed log shows that something was written after the claim, not that the build finished. The review
log also moves when the owner approves a policy or resolves an item.

After a process that died or a restore hold, the comparison is live until the next `run_build` request.
That request records it, and from then on the recorded comparison is shown. A build that stopped on an
error records its comparison immediately.

### Continue

1. Read `changed_logs`. If it is empty, the build added nothing. If a source log changed, its rows are
   valid and stay; a new build adds only what differs. If the master log changed, the master was
   written, but its result was not recorded.
2. Propose a new build, then run it. If nobody has called `run_build` since the crash, the first
   request is refused with `outcome_unknown` even for the new proposal, because it records the lost
   build. Send it again to start the new one.

The old proposal keeps the status `outcome_unknown` as a record. It cannot be run, rejected or
withdrawn.

## Refusal codes

Refusals are JSON with a `detail` for people and a stable `code` for programs.

| Status | Code | Meaning | What to do |
|---|---|---|---|
| 403 | `owner_route_denied` | An agent called an owner route. | Ask the owner to decide. |
| 404 | `proposal_unknown` | No proposal has that id. | Check the id in `/proposals`. |
| 404 | `review_item_unknown` | No review item has that id. | Read `/review` again. |
| 409 | `trading_module_disabled` | The Trading module is not enabled. | Enable it; see [Trading module](trading-module-v1.md). |
| 409 | `data_not_configured` | The operator has not configured research data. | Configure it; see [Configure](trading-security-master.md#configure). |
| 409 | `proposal_invalid` | The build, policy or resolution does not validate, for example no `values`. | Correct the request. |
| 409 | `idempotency_conflict` | The key was used for a different decision. | Use a new key for a new request. |
| 409 | `build_in_progress` | A build is running. | Wait for it to finish, then retry. |
| 409 | `outcome_unknown` | A build stopped without recording its outcome, or an interrupted approval or resolution cannot be settled. | Read the proposal's `reconciliation`, or `status` for a decision without a proposal. For a build, propose a new one. For an `unclear` decision, check the review log and its custody on the server. |
| 409 | `restore_hold` | Control state is held after a restore. | Do not retry; see [recovery](recovery.md). |
| 409 | `proposal_not_pending` | The proposal was already decided or withdrawn. | Read its status. |
| 409 | `proposal_digest_stale` | `expected_digest` is not the proposal's digest. | Read the proposal again. |
| 409 | `proposal_kind_mismatch` | The route is for another kind of proposal. | Use the route for its kind. |
| 409 | `proposal_not_yours` | Only the proposer withdraws a proposal. | Ask the proposer, or have the owner reject it. |
| 409 | `outside_delegation` | The delegation or the involvement level does not cover this proposal. | Leave it to the owner; the reasons are named. |
| 409 | `already_decided` | Another delegated request already named this proposal. | Its own caller sends it again, or the owner reconciles. |
| 409 | `trading_data_kind_unknown` | No decision exists for this kind of proposal. | Nobody can approve it. |
| 409 | `not_applied` | The delegated decision was closed without running the build. | Read the proposal; the owner can still decide it while it is `proposed`. |
| 409 | `connector_not_configured` | The build names a source the operator has not configured. | Configure it; see [Configure](trading-security-master.md#configure). |
| 409 | `review_not_recorded` | The review log could not be written. | Read the server's `detail`, then retry with the same key. |
