# ADR 0334: The executor ends an unbound group's stop hold by its reserved name

## Status

Accepted. Narrows the group-stop hold of ADR 0160 / ADR 0266 for a route with a sent create
and no recorded provider group. Executor only: no control schema, guardian, setting or
contract change. One optional receipt key (`executor_group_stop_by_name`), absent until used.

## Context

f-02 (2026-12-18): a create was sent, but control's bind never completed, so the route had no
`provider_id`. The child's own stop failed its preflight read. `_report_group_stop` needed the
route's `provider_id` and held on `group_identity_unrecorded` every pass; nothing could change,
so the finish ran out its 30 deferrals (about 6 minutes) and recorded the outcome unconfirmed.
A later `salad-group-state` read by the reservation's deterministic group name showed the group
stopped with 0 instances.

## Decision

When the route records no provider group and the hold applies (a create that was not proven
unsent), the executor asks the guardian's read-only `group_state` admin action
(`salad_group_state`) for the route's reservation (`canonical_digest([route_id,
proposal_digest])`). The guardian looks up the group by the reservation's group name (or its own
recorded id), using provider GETs only. Nothing is stopped or written. The existing id path
never stopped anything either; it only read the guardian.

Invariant:

- The hold ends as **confirmed** only on an affirmative reading: outcome `stopped` with provider
  status `stopped`, a complete instance count of exactly 0; or outcome `absent` with the
  guardian's proof (`name_404_list_complete`: an exact-name 404 and a complete project list).
- `exists` (running, deploying, pending, failed, state unread), `unreadable`, non-zero or
  incomplete counts, a malformed reply, or any failed read **never** confirm. The hold continues
  within the existing finish bound, and the reason is noted (`group_stop_held reserved_name_*`).
- A refusal no later pass can change (`reservation_missing`, `invalid_admin_request`, or no
  guardian client composed: `guardian_unconfigured`) ends the hold at once as
  `group_stop_unresolvable <code>`. It is not a confirmation.
- The first terminal reading is kept in the private marker `group-stop-by-name.json`, never
  rewritten (so a restart neither re-reads nor changes the outcome payload). It is carried on
  the recorded outcome's receipt as `executor_group_stop_by_name`.
- The reading is **not** reported to control as `provider_group_stopped` termination evidence.
  Control accepts that evidence only for the group it recorded on the route
  (`ExecutionStore._check_termination_evidence`).
- A route with a recorded `provider_id` keeps the guardian's exact-group stop path unchanged. A
  route with no sent launch effect keeps its exemption and is never read.
- The marker only short-circuits the name read while the route records no group. If control
  records the route's `provider_id` later, the exact-id path still reads the guardian and sends
  the `provider_group_stopped` report. A final refusal (`group_stop_unresolvable`) ends the hold
  but does not give up that report.

## Consequences and limits

- This shortens the hold; it does not confirm termination to control. The executor no longer
  spins through 30 deferrals behind a terminal group, and the outcome carries an honest, closed
  reason, but control's termination contract is unchanged in v0.150.5.
- Control still classifies a route that never confirmed termination as before. Unless control
  learns to accept reserved-name evidence (a separate contract change in `execution.py` /
  `campaign_salad.py`), such an attempt can still end `observed_unknown` and need reconcile. The
  receipt key makes the evidence visible to that reconcile.
- Over the guardian's HTTPS admin channel, a refusal arrives as a non-200 with no code. There,
  `reservation_missing` is indistinguishable from a transient failure and holds to the bound.
  Only the unix channel's coded refusals resolve early.
