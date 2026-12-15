# ADR 0325: Evidence-based Salad settlement with a true-up

## Status

Accepted (control part), **shipped off**: the settlement policy defaults to `off`, in which nothing
is recorded, no counted amount can be lowered and every report, status and API reply is
unchanged. Mode `record` stores evidence and shows an estimate with no money effect. Mode
`release` additionally needs the owner's recorded enablement (`tessera salad-trueup enable`); the
mode alone releases nothing, and the open decisions below need the owner's sign-off first.
Schema step 97. Takes effect when control is restarted; the guardian, the executor and the
runtime image are unchanged.

## Upgrade, mixed versions and rollback

- **Restart.** Control only. The policy file (`--salad-settlement-policy`) is read at start; a
  change of mode needs a control restart.
- **Schema step 97.** Adds four empty tables (evidence, accepted billed periods, releases, the
  enablement and latch singleton); no existing table, row or column changes. The step also
  re-runs the idempotent store-clock schema of [ADR 0201](0201-agent-tool-registry.md), which
  adds the clock triggers for `campaign_salad_stages`; until the step has run, the trigger count
  does not match and no `as_of_cursor` read is served (fail closed).
- **Mixed versions.** Only control reads or writes the new tables. A control older than step 97
  does not open a database at schema 97.
- **Rollback.** Before any `release`, setting the mode to `off` (or removing the policy file) and
  restarting control restores the previous behaviour exactly; evidence rows already stored are
  inert. Going back to code older than step 97 means restoring the backup taken before the
  upgrade. After a release has lowered a counted amount there is no automatic undo: the
  release rows are append-only and a recorded charge is the way to raise an amount again.

## Decision

- Policy file `--salad-settlement-policy PATH` on `serve`, schema
  `tessera.salad-settlement-policy.v1`, modes `off` (default; absent or unusable file), `record`,
  `release`. Constants have floors (uplift 25 %, tail 120 s, margin 10 %, period age 3600 s,
  quiet 600 s); a constant below its floor makes the file unusable, which means `off`.
- Settlement is unchanged in every mode: a Salad attempt that reaches the guardian-bounded hold
  settles at its full hold. In `record` or `release` the settle transaction also stores one
  evidence row (bound, or a closed refusal code) and one event
  `campaign.salad_evidence_bound_recorded`. Bound =
  `min(hold, ceil(estimate * (1 + U) + rate_cents_per_second * TAIL) + 1)`, Decimal only.
- Evidence inputs are pure reads of stored records. An input that cannot be read without a side
  effect (a fresh guardian read, a provider call) counts as absent: the attempt is refused and
  stays at its hold.
- True-up commands (`tessera salad-trueup record|enable|ack|status`, routes under
  `/salad/settlement/`), owner-declared, tenant-checked, idempotent. In mode `off`, `enable`,
  `ack` and `status` refuse with `settlement_policy_off` before the database is opened, and a
  `record` that would lower any amount refuses with the same code and writes nothing.
- Release lowers counted amounts only for finished campaigns, per cap group to
  `min(H_g, max(B + ceil(B * M) + 1 c per attempt, sum of bounds))`, never below a bound. A
  billed total above the bounds latches; above everything known adds an excess and latches.
- **Only a release needs release mode, the enablement and a clear latch.** A period that can
  only add (a billed total above everything known, or a higher total for an accepted period)
  is accepted in every mode, also `off` (then with the default constants), without an
  enablement and while the latch is set. Refusing it would leave caps counting less than the
  bill, for example after a release and a rollback to `off`.
- **A group with nothing settled cannot carry the excess.** The excess is split only over a
  group's settled attempts, so a group with none keeps counting its holds. When no settled
  attempt at all can carry a billed total above everything known, `record` refuses with
  `no_attempt_to_carry_excess` before the release gate, so that code comes before
  `settlement_policy_off`, `mode_not_release` and `trueup_latched`. Nothing is written
  either way.
- **Additions are permanent.** An addition passes no gate and has no undo: a mistyped
  total, in any mode, stays counted, and a lower correction is refused with
  `correction_not_higher`.
- **The latch can be set in mode `off`.** An excess recorded in mode `off` sets the latch,
  and `ack` refuses in mode `off`. This is harmless: the latch only gates a release, which
  needs release mode, where `ack` works.
- **Excess: each cap group carries the whole total**, as each group of a release does. Every
  group is raised until it alone counts the target, split over its settled attempts by hold;
  a higher correction with nothing released adds the whole difference to every group. The
  same amounts are added to the project's spend limit ledger (`execution_project_limits`),
  which counts a Salad attempt at its grant settlement. The experiment (arm) budget is not
  written: it counts the reservation's hold and the charges a person recorded, not settled
  Salad spend. A finished campaign pushed over its cap gets `campaign.late_overrun`; a
  running one is blocked with `budget_overrun` and `campaign.blocked`, as for a late charge.
- **Late human charges and a release.** A release moves the revision of the Salad attempt row
  that the late-charge pass swaps on, so a pass that read the attempt before the release
  loses its write and reads again; the excess does the same. Once an attempt is released, a
  late charge is measured from the amount counted now, not from the hold it was settled at,
  so charges between the released amount and the hold are added in full. A release refuses
  an attempt with any recorded compute charge entry, absorbed or not.
- **Reopened campaigns.** One path moves a finished campaign back to unfinished: the owner
  re-measure of [ADR 0253](0253-derive-measurement-hold-and-remeasure.md) takes a campaign that failed by a
  `metrics_incomplete` miss back to `running`. A release therefore leaves out, and the
  ledger refuses, any campaign with a recorded `campaign.remeasure_requested` event and any
  `failed` campaign whose stop reason a re-measure would still accept.
- The evidence hook never fails a settlement. An input it cannot read (for example malformed
  stored route receipts) becomes a refusal row with the closed code `evidence_unreadable`;
  if even that row cannot be stored, the settlement commits with no evidence row. Either way
  the attempt keeps its hold and cannot be released.
- A requested policy file that cannot be used is shown as `warnings` on `/health/ready`
  (closed code `salad_settlement_policy_unusable`); without it the reply is unchanged.
- Reads: the campaign report, `tessera status` and the agent campaign-budget read show
  "estimated spend" beside the counted figure only when the mode is not `off`. `tessera status`
  then also shows the latch and the oldest estimate not yet covered by a true-up. With the mode
  `off` these replies are unchanged (tested).

## Known gaps (safe direction)

- Check R3 needs a cleanup receipt with a later read for each released attempt. Today the
  settled-group cleanup skips bounded-hold attempts and does not store the read, so no attempt
  passes R3 and a true-up releases nothing.
- Every settlement sets `charged_cents` to the settled amount, and the release set excludes
  attempts with `charged_cents` set, which also prevents release.
- The latch and enablement are one deployment-wide singleton.
- A late human charge above the hold is added to the attempt and the campaign but not to the
  project's spend limit ledger (unchanged here; the true-up excess is added to both).
- A release does not lower the project's spend limit ledger, so that ledger keeps the hold
  of a released attempt, and a later correction on that attempt adds on top of the hold
  there.
- On an attempt that was not released, an excess followed by a person's charge above the
  hold counts both: the late charge is measured from the hold, not from the raised amount.

## Needs the owner's sign-off (not decided here)

- D1: accept that no cap room is freed before a true-up.
- D2: run `record` for at least one round and compare the sum of bounds with one real Salad
  bill before choosing `release`.
- D3: how R3 is satisfied (store the cleanup read for bounded-hold attempts, or add an explicit
  second guardian read), and the matching change to the `charged_cents` check. Preconditions
  of that change, already in the code and tested through the campaign driver: the release
  moves the Salad row revision, refuses on any recorded compute charge entry, and late
  charges of a released attempt measure from the counted amount. Whatever replaces the
  `charged_cents` check must keep refusing an attempt whose settlement a charge confirmed.
- D4: the constants (25 %, 120 s, 10 %, 24 h, 1 h) until `record` data exists.
- D5: no operator-declared "other usage" subtraction.
- D6 (condition before `release`): the monthly cap group reads the campaign's `updated_at`
  month, which a later write to a finished campaign (for example completion recovery) can move.
  A released campaign would then count its released amount in a monthly window whose group never
  carried the bill. Before `release` is enabled, pin the finish month used for grouping or refuse
  the release for a campaign whose `updated_at` moved after it finished. Not reachable today.
- Recording the release enablement itself is an owner act; `mode: release` alone does nothing.

Unverified: how Salad's billing totals are reported per period and how late usage posts; whether
Salad bills above the published rate; whether the executor's termination receipt is a separate
Salad read from the guardian's latching read.
