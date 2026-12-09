# ADR 0280: Several Salad executor/guardian pairs on one Salad organization

## Status

Accepted. No schema change and no migration. Opt-in: one unlabelled guardian with one
`salad_guardian_read` behaves exactly as before (same group names, receipts, settlement and
cleanup). Builds on ADR 0041 (control's own guardian read), ADR 0214 (deploy-check runs each
service's `--check-config`), ADR 0228 (pass-shared project group list, settled-group deletion)
and ADR 0045 (program budget).

## Context

More stages must run at once. One guardian admits only a few open billable frames, so the plan
is several executor/guardian pairs, all on the same Salad organization and project. Each
guardian keeps its own custody database. Nobody had checked that two guardians on one project
never treat each other's container groups as their own, and control could talk to only one
guardian.

## What the code already guarantees (audit)

Every guardian path that can stop, delete, start, bind, charge or quarantine a group is keyed
to a row of the guardian's **own** custody database: the exact reserved name
(`attempt-<operation id>`, minted by control from its unique operation id and part of the
approved, digested selection) and the bound provider id. The project-wide list
(`list_groups`, one read per pass) is only used to ask "is my own reserved name in it?".
The total cap, open-frame count, restart recovery and stop-everything-on-breach paths read only
the local `reservations` table. Control's settled-group cleanup and the audited cleanup command
work from control's own records and never list the provider. So a guardian never acts on a
group it did not reserve, whether that group belongs to another pair, is a leftover, or has no
recognisable name. The full table is in the lane result.

Two real gaps were found instead:

1. **Control read only one guardian.** `salad_guardian_read` named one guardian. Frames held by
   any other guardian never got control's verdict read, never settled at the guardian-bounded
   hold, and their groups were never deleted after settlement.
2. **The 100-group list rule is project-wide.** Salad's unpaged list is complete only below 100
   groups, and every pair's groups (live and settled-but-not-yet-deleted) count. Once the
   project holds 100 or more groups, every guardian's list is `partial`: a lost create, a
   never-ready create or a rejected create can no longer be released automatically (it waits
   for an operator attestation, with the hold kept), and lost-create watches fall back to one
   exact read per pass. Stops are not affected (they use exact reads by name and id).
   Forty live frames plus settled groups kept for their one-hour minimum age reach 100 quickly
   if settled groups of four of five guardians are never deleted, which gap 1 caused.

## Decision

1. **Guardian label.** A guardian may set `group_label` (`[a-z0-9][a-z0-9-]{0,31}`). It names
   the guardian; it never widens what the guardian may act on. Absent or null is today's
   unlabelled guardian. The guardian's `--check-config` report carries the label and its
   `total_cap_cents`. **Group names do not carry the label**: they stay `attempt-<operation
   id>`, and ownership comes from each guardian's own custody records (the exact reserved name
   plus the bound provider id), not from the label. A duplicate label is caught only when
   deploy-check is given both guardians' configs, or when control's `salad_guardian_reads`
   lists both guardians; two guardians outside both are not detected (operator rule: one
   label per guardian, every guardian listed in both).
2. **`holds` admin question.** Read-only, on the authenticated admin channel: whether the
   guardian's own custody database holds a reservation, plus its label. No provider call, no
   write.
3. **Control reads several guardians.** `salad_guardian_reads` (2 to 8 reader configs, distinct
   host and pinned certificate; exclusive with `salad_guardian_read`) builds a reader set.
   Before every verdict read, final read and settled-group delete, control asks every guardian
   `holds`; the call goes to the one holder only when every guardian answered, every label is
   present and distinct, and exactly one holds the reservation. Anything else (a guardian
   unreachable or older, a missing or repeated label, nobody or two holding it) is no answer:
   the hold stays and the group is kept, as when the single reader cannot answer. Ownership is
   never cached. This is also the runtime refusal of two guardians configured with one label.
4. **Deploy check.** With two or more `--guardian-args`, deploy-check fails when a guardian has
   no label or two share one, when a guardian of several has no `total_cap_cents`, or when the
   guardians' `total_cap_cents` sum above the smallest program cap covering the Salad profiles'
   projects. serve's `--check-config` reports `program_budget` with a `state` that keeps the
   cases apart: `none` (no program budget configured) or `uncovered` (no program covers those
   projects) only warn; `cap` compares the number; `error` (serve could not compute it; the
   report names the exception class only), a missing `--serve-args` check and any other report
   shape fail closed. Route widths keep being summed
   (control ≤ Σ executors ≤ Σ guardian frames). A single guardian only gets warnings, never a
   new refusal.
5. **Pair units.** `tessera-salad-executor@.service` and `tessera-salad-guardian@.service`
   derive config, environment, work directory and health file from the pair name; hardening is
   the single units'. The single units are unchanged.

### Not done, and why

* **The label is not put into group names.** The name is minted by control when it derives the
  selection, before any executor leases the attempt, and it is part of the approved selection
  digest and of several exact-name checks (`attempt-[a-f0-9]{32}`). Putting a pair label in it
  would need control to assign a pair before the lease (parallel scheduling work) and would
  change approved digests. Ownership by custody row is already exact (audit above), so foreign
  and unlabelled groups are left alone without it.
* **No paged list.** Completeness above 100 groups needs Salad's paging, which cannot be
  checked without live calls here. Deleting settled groups across all pairs keeps the count
  down; the partial-list behaviour stays fail-closed.

## Splitting a program budget

Give each guardian its own `total_cap_cents` so the sum fits the program budget. For a $225
(22500 cents) program over five pairs: 4500 cents each. Each guardian still enforces its own
cap on its own frames; control's program budget and campaign caps still apply on top.

## Consequences

* With pairs, control makes one `holds` call per guardian before each guardian read: five pairs
  mean six small local HTTPS calls instead of one.
* **Coupled availability.** Because control acts only when every guardian answered `holds`,
  one unreachable guardian stalls control's verdict reads, final reads and settled-group
  cleanup for **all** pairs until it answers again. This fails closed (holds stay, groups are
  kept, nothing is settled on a guess); the guardians themselves keep enforcing their own caps
  and stops. Runbook: restore or restart the silent guardian; do not remove it from
  `salad_guardian_reads` while it still holds frames.
* **The 100-group list limit comes sooner with 40 routes.** A settled group is deleted no
  earlier than one hour after it settled (the guardian's minimum age), at most four per cleanup
  sweep. With 40 routes whose stages last T minutes, the project holds about
  `40 × (1 + 60 / T)` groups even with prompt cleanup: 120 for 30-minute stages, 100 for
  40-minute stages. Past 100, every guardian's list is partial and lost, never-ready or
  rejected creates wait for an operator attestation (holds kept). Round-3 expectation: keep
  settled-group cleanup on with every guardian in `salad_guardian_reads`; with stages shorter
  than about 40 minutes, run fewer routes at once or expect operator attestations, and watch
  for `project_group_list_full` events.
* An older guardian refuses `holds`, so control reads nothing from a set that includes it:
  upgrade every guardian before setting `salad_guardian_reads`.
* Guardians share Salad's organization replica quota; one pair's running replicas can make
  another's preflight refuse (correct, not per-pair diagnosed).
* On this release control's `salad_max_concurrent_routes` is at most 4 (or unset), so more
  pairs add parallelism only up to that width until the larger width limits land.
