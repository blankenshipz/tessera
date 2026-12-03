# 0244 — An adapted Salad candidate's estimate covers guardian admission; GPU twins by adapt request

## Status

Accepted (implemented). Amends [ADR 0076](0076-salad-cpu-stage-adapter-and-cpu-runtime.md) and
[ADR 0141](0141-heavy-stage-remote-candidate.md) (amendment 2026-11-23) on the candidate estimate,
and the ADR 0141 amendment's rule that an explicit `{"adapt": ...}` request takes a CPU-only
profile only. No schema change, no migration, no change to any stored or approved spec.

## Context

An adapted candidate's hold (`max_exposure_cents`) was its full `max_duration_seconds` at the
profile's rate (CPU rates, or the GPU profile's `stage_adapter.gpu_hour_usd`), rounded up. The
route's `max_cost_cents` is that hold. The guardian's reserve check (`salad_safety_service`)
charges more: the running window, which for `workload_v1` is the workload's seconds plus the
120 s upload grace (`RESERVED_UPLOAD_GRACE_SECONDS`), plus one unseen poll gap
(`unseen_run_gap_seconds`, 60 s with one open frame), at the published GPU rate or the operator
CPU rate, and refuses the reservation (`budget_insufficient`) when that exceeds `max_cost_cents`.

So a hold equal to the estimate was refused at the operator's own price whenever rounding up did
not absorb the extra 180 s. A 3600 s stage at 0.30 USD/h held 30 cents; the guardian requires
31.5. The heavy-stage rule always sets the hold to the estimate, so every such GPU candidate failed
at reserve. Nothing was spent (fail closed), but the stage could never run.

Separately, a GPU stage could not list country twins in an adapted form: operator
`fallback_profiles` are CPU-only (the operator fallback relies on static CPU rates), the heavy rule
adds a single profile, and an explicit adapt request refused every GPU profile.

## Decision

1. **Estimate basis.** `candidate_estimate_cents` takes `admission_billed_seconds(d) = d + 180`
   (`ADMISSION_EXTRA_SECONDS` = upload grace + the one-frame unseen gap) at the profile's rate,
   rounded up to a cent and at least 1. A test pins `ADMISSION_EXTRA_SECONDS` to the guardian's own
   constants and checks, over a grid of rates and durations, that the guardian's required cents are
   at most the estimate and less than one cent below it. The estimate is computed only at submit
   (`expand_spec`, the heavy-stage rule), so stored and approved specs are unchanged; a new
   submission of the same stage gets a higher hold, still never above the stage's, the operator's,
   the campaign's or a program budget's cap (none is raised).
2. **GPU adapt requests.** An explicit adapt request may name a GPU profile opened to adapted stages
   (a `stage_adapter` with `gpu_hour_usd`) only when the stage itself is `gpu`-tagged; it derives the
   GPU candidate with the same derivation as the heavy rule. Its `alternate_profiles` (ADR 0151) must
   be of the same kind and derive exactly the same workload (only the profile name may differ), so
   GPU country twins are approved up front in the spec. A non-`gpu`-tagged stage is refused any GPU
   profile, and a GPU stage's twins are never CPU profiles. Operator `fallback_profiles` remain
   CPU-only.

## Consequences

- Worked example: 3600 s at 0.30 USD/h holds 32 cents; the profile needs `route_max_seconds` at
  least 5100 (3600 + the 1500 s provisioning allowance), `max_run_cents` at least 32 and
  `max_task_cents` at least 32 x `retry.hold_attempts`; twins also need `retry.max_class_fallbacks`
  at least 1, and each twin's `max_run_cents` covers the costliest twin's hold.
- Holds of new CPU candidates rise by the cost of 180 s at their rate, rounded up.
- Limits, unchanged here: the estimate assumes one open guardian frame (a guardian allowing more
  charges a longer gap; set an explicit hold). While an instance is still pulling after the group
  reads `running`, the guardian projects the remaining route window, not the run, and fences the
  attempt (`cost_cap`) if that passes the hold; per-attempt spend stays within the hold, but a slow
  pull can lose the attempt unless `route_max_seconds` is kept near the minimum or the hold is
  raised explicitly. The CPU worst-case submit check for explicit (non-adapted) stages still uses
  the run alone.
