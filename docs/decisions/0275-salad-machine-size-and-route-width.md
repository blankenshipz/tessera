# ADR 0275: Bigger Salad machines by profile, a wider route setting, and spend guardrails

## Status

Accepted. No schema change and no migration. Every new behaviour is opt-in through operator
configuration or a spec value; with none of it set, routes, digests, holds, guardian bounds and
admission are exactly as before. Amends [ADR 0041](0041-execution-frames.md) section 7.2,
resolved question 4b (the guardian's frame limit), [ADR 0208](0208-route-width-admission-and-sibling-stop.md)
(the route width range), [ADR 0045](0045-campaign-gates-program-budget.md) section 3 (the
program budget), [ADR 0254](0254-configurable-route-limits.md) (its route width hard cap of 16
and guardian frame limit of 4), [ADR 0191](0191-salad-cpu-fallback-and-concurrent-frames.md) (the guardian bound)
and [ADR 0238](0238-guardian-pass-structure.md) (the liveness ceiling, 600 s at 16 frames). Related: [ADR 0151](0151-salad-alternate-execution-profiles.md).

## Context

Experiments are slow. Every stage runs on a 2 vCPU / 4 GB lowest-priority Salad CPU node, and
at most four Salad routes run at once (the 1 to 4 validation on control's
`salad_max_concurrent_routes`, the executor's `max_concurrent_paid_routes` and the guardian's
`max_open_billable_frames`). The owner wants bigger and faster Salad machines and many more
routes at once, and accepts higher spend within two guardrails: $25 per campaign unless the spec
sets its own cap, and a $300 monthly program ceiling. Compute stays on Salad.

Some of this already existed. A stage already chooses an operator profile by name
(`salad.profile`, `alternate_profiles`), the profile file is the allow-list, profiles may already
name up to 64 vCPU and 256 GB (the Salad transport accepts 1 to 16 vCPU and up to 61440 MB), and
a CPU profile's hold check already uses its own rate at its own size. What was missing: a way to
ask for Salad's cheaper GPU priority, a guarantee that the vCPU count a stage's code pins its
threads to equals the container's CPU count, a receipt record of the machine each attempt asked
for, a route width above four, a default campaign cap, and a monthly program ceiling.

## Decision

1. **Machine size stays a named operator profile.** A spec picks only among operator profiles,
   per stage (`salad.profile`, then its `alternate_profiles`); the same profile in every stage is
   the per-campaign choice. No spec field carries raw resource numbers, so a spec cannot ask for
   a machine the operator did not approve. `docs/examples/salad-machine-profiles.example.json`
   shows a 16 vCPU / 32 GB CPU profile, high-priority RTX 4090 profiles at 16 vCPU / 32 GB and
   8 vCPU / 16 GB, and a batch-priority RTX 3090 profile, with placeholder GPU class ids and no
   credentials or real hosts.
2. **Priority (GPU profiles only).** A profile may set `priority` to `high` or `batch`. Absent or
   `high` is today's route: the selection carries no priority field, so its bytes, target digest
   and every reviewed digest are unchanged. `batch` adds `priority: "batch"` to the route's Salad
   selection and to its target digest (a different target), is sent in the create body, must be
   echoed on readback (anything else is `identity_mismatch`), and makes the published rate the
   class's `batch` price; a class without exactly one `batch` price is `malformed_response`, so
   the route is never priced at a guessed rate. A selection with a priority on a CPU-only route is
   refused when parsed. The pre-start availability read still counts high-priority capacity only:
   which availability field matches batch is not verified, and counting less is the safe side.
3. **Declared vCPUs (opt-in).** A profile may set `require_declared_vcpus: true`. A stage on it
   must declare `TESSERA_DECLARED_VCPUS` (in the workload `env` or as an `env NAME=N` argv token)
   as exactly the profile's whole vCPUs, the CPU count the container is created with, so code that
   pins threads reads the container's real quota. The check runs at submit (for the profile and
   each alternate), on an operator fallback move (it re-runs the submit checks), and in
   `derive_selection`, which both the runner and the executor use, so no route can be built with
   a mismatch. Without the flag nothing is checked: today's specs, including ones that declare
   fewer threads than vCPUs on purpose, are unaffected. The platform does not inject the value,
   because the environment is part of the reviewed workload contract and its digest.
4. **Receipts name the machine.** Each Salad attempt with a route gets `salad_resources` in its
   receipt entry: `profile`, `vcpus`, `memory_mb`, `disk_mb`, `gpu_class`, `gpu_count` and
   `priority`, read from the route's latest reviewed selection (the same one the create body is
   built from), not from the profile file, which may have changed. A CPU-only route records
   `provider_lowest_for_cpu_only`, since Salad runs it at its lowest priority whatever is sent.
   An attempt without a route, or with an unreadable state, has no section; other receipts keep
   their shape.
5. **Route width 1 to 64.** Control's `salad_max_concurrent_routes`, the executor's
   `max_concurrent_paid_routes`, the executor's capacity report and the slot reader share one
   ceiling, `SALAD_ROUTE_WIDTH_MAX = 64`. Defaults are unchanged (executor 1, control unbounded
   when unset). The executor's health file now carries its configured width. The executor still
   never starts a route its guardian's live `max_open_billable_frames` does not admit, and
   deploy-check still refuses control above the summed executors and an executor above its
   guardians, so a wide setting is refused, never silently exceeded.
6. **Guardian frames 1 to 16.** The guardian's `max_open_billable_frames` may be 1 to 16. The pass
   gap formula (60 s plus 16 s per further frame) is a fixed per-frame worst case, and the IPC
   drain, call limit, absence and lost-create budgets are per pass, so they hold for any count;
   module asserts check every count from 1 to 16. Counts 1 to 4 keep every default, the 216 s
   liveness ceiling and the admission charge exactly. Above 4:
   - the liveness ceiling is twice the pass gap for that count (600 s at 16);
   - admission, backdated accrual and begin-once charge the whole interval between two checks of
     one frame (twice the pass gap: 248 s at 5 frames, 600 s at 16), not one pass gap. Frames
     rotate through the pass, so one frame's deadline and running cap can be checked up to that
     interval apart; charging it keeps a late-noticed stop inside what admission counted.
   Sixteen is the highest count checked; 64 routes control-wide therefore need at least four
   executor and guardian pairs.
7. **Spend.** A campaign spec (version 1 or 2) without `budget_cap_cents` gets 2500 cents ($25).
   The value is filled when the spec is parsed, so it is stored in the spec JSON and pinned in the
   spec digest the approval binds; a later change to the default never changes an approved spec.
   A spec that sets a cap keeps it exactly (the 0 to 5000 bound is unchanged). A program in the
   `--program-budget` file may add `monthly_cap_cents`: admission (forward approval and standing
   starts, inside the admission transaction) is refused with
   `program_monthly_budget_exhausted:<id>` when this calendar month's committed money (UTC) plus
   the new campaign's cap would exceed it. An open campaign counts its full cap whatever its age;
   a finished one counts what it held and settled when it was last updated this month. The count
   can over-state (a finished campaign touched again this month counts again) but never
   under-states. The lifetime `cap_cents` stays required and checked first; an unusable file still
   refuses everything.
8. **Concurrency stays inside the money caps.** Each running stage holds its own exposure, and
   the runner sums `held_cents + settled_cents + hold` against the campaign cap in one
   transaction (`campaign_runner._reserve_hold`); the program caps count each open campaign's full
   cap. A wider route setting therefore never admits more concurrent holds than the campaign and
   program caps allow; it only lets more of the already-admitted money run at once.

## Consequences

- With nothing set, behaviour is unchanged; the only visible differences are the executor
  health file's new `max_concurrent_paid_routes` key, the `salad_resources` receipt section on
  Salad attempts, and the operator profile view's `vcpus`, `priority` and
  `require_declared_vcpus` fields.
- A spec that omits `budget_cap_cents` is now admitted with $25 instead of refused. The cap is
  still shown and approved like any other.
- On a guardian with more than one frame, a stage hold sized for a single 60 s gap (the adapter's
  estimate uses `unseen_run_gap_seconds(1)`) is refused at reserve (`budget_insufficient`). This
  already happened for 2 to 4 frames; above 4 the charge jumps from 108 s to 248 s or more, so
  holds must be sized for it. It fails closed. Guardian status reports the pass gap, not the
  admission charge.
- Above 4 frames the missed-poll ceiling equals its default, so an operator may lengthen
  heartbeat silence but not missed poll.
- At high frame counts slow provider reads can starve heartbeats within the 16 s IPC drain and
  stop a healthy run for heartbeat silence; that is a fail-closed stop, not a money risk.

## Not done

- Counts 2 to 4 still charge one pass gap at admission, although a frame's checks can be up to
  twice that apart, so a late-noticed stop can bill up to about one more gap (about 77 s at four
  frames) beyond what admission counted. It is unchanged here because charging more would change
  today's admissions; it is a follow-up.
- Running several stages of one campaign at once is separate work: today a campaign still runs
  its stages one at a time.
- The batch-priority availability read, real Salad batch prices and the speed of the bigger
  machines are not checked live (no live calls were made).

## Amendment: hold estimate, injected vCPUs and the quota check

Three follow-ups narrow the gaps above; each stays opt-in, and with none set every route, digest
and estimate is as before.

1. **The adapter's hold estimate charges the configured guardian's gap.** The operator records
   the guardian's frame count in control's providers file
   (`salad_guardian_max_open_billable_frames`, 1 to 16, absent means 1). The adapted Salad
   estimate then bills workload + upload grace + `admission_gap_seconds(N)`, the guardian's own
   reserve charge, so a hold equal to the estimate is admitted and one cent under is refused. One
   frame keeps the old 180 s allowance, so today's estimates are byte-identical. The value is not
   read from the live guardian (the estimate is pinned at submit); a wrong value fails safe: too
   low is refused at reserve, too high holds more. This replaces the hold-sizing consequence above
   once the setting matches the guardian.
2. **Declared vCPUs are injected, not only checked.** With `require_declared_vcpus`, a route whose
   stage did not declare `TESSERA_DECLARED_VCPUS` gets it from the profile in its reviewed
   workload environment; the route's digests include it exactly as if the stage had declared it,
   and the runner and executor derive the same bytes. A different declared count is still
   refused. Item 3's "does not inject" is superseded. The create body's `cpu` and `memory` already
   came only from the profile through the reviewed selection, and readback refuses drift, so
   nothing changed there.
3. **The real CPU quota can be checked.** A profile may add `verify_cpu_quota` (needs
   `require_declared_vcpus`): the route's environment gets `TESSERA_VERIFY_CPU_QUOTA=1`, and the
   reviewed GPU runtime reads the cgroup quota before any fetch or claim, failing with the closed
   reason `cpu_quota_unreadable`, `cpu_quota_mismatch` or `cpu_quota_declaration`. It fails
   closed on a missing quota only when the check is required. The image must be declared with the
   `cpu_quota_check` capability, so an older runtime is refused rather than silently unchecked.
   Whether Salad sets a cgroup quota equal to `cpu` is not verified live.

Also: an explicit `priority: "high"` now serializes like an absent one (no route digest used the
profile's own serialization). The pre-start availability read still counts high-priority capacity
for a batch route, because Salad's availability answer has no batch field.
