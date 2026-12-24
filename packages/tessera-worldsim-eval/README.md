# tessera-worldsim-eval

Evaluation contracts and scorers for the Tessera World Simulation module. Pure Python and
pydantic, deterministic, with no file or network access. It is a library and registers no module
of its own.

It does **not** replace a physics simulator. It renders nothing, simulates nothing and runs no
policy: it scores measurements the caller supplies.

```
pip install ./packages/tessera-worldsim ./packages/tessera-worldsim-scenes ./packages/tessera-worldsim-eval
```

## Evaluators

| Function | Measures | Refuses |
|---|---|---|
| `evaluate_multiview_consistency` | Reprojection error (mean, max, p95), depth agreement (RMSE, relative error, inlier rate), object permanence on return to a view | No samples; samples without a tolerance |
| `evaluate_long_horizon_stability` | Drift curves, area under each curve, failure horizon | A curve with gaps; a first sample after 0 s; a rollout that ends early without a breach |
| `evaluate_action_response` | Position and angular error, directional correlation, compliance rate | A command so small that no response would pass |
| `evaluate_physical_accuracy` | Trajectory, contact and rest-state error against a recording | A missing `reference_data_digest` or `source_capture_id`; a synthetic reference; the prediction used as its own reference |
| `evaluate_downstream_value` | Change in success rate and task metrics on real sealed tasks, with and without generated scenes | A missing `sealed_protocol_digest` or `sealed_claim_id`; trials in generated scenes; arms with different tasks; an invalid scene counted as a policy result |

Tolerances have no defaults. A part without samples is `None`, never a zero or a perfect score.

Refusals are `ValueError`s with a stable code: `error.type` when raised directly, or
`tessera_worldsim.refusal_codes(error)` for a pydantic `ValidationError`.

## Failure horizon

`failure_horizon_seconds` is the first sampled time at which an active threshold is breached, or
`None` when there is no breach up to `horizon_seconds`. The true onset lies between
`last_stable_seconds` and that time, so the spacing of the samples limits its precision.

The first sample must be at 0 s, or the evaluation is refused with `horizon_start_not_covered`.

For a stable world the `worldsim.failure_horizon` metric is the horizon that was covered, marked
`bound: "lower"`. It does not mean the world never fails.

## Suite report

`evaluate_worldsim_suite` returns a `WorldSimEvaluationReport` with the `worldsim.*` metric map, a
digest, and three separate outcomes. There is no overall score or overall pass.

The format is `tessera-worldsim-evaluation-v2`. Physical scores record the bodies they cover,
digests of the trajectory sample times (`sample_times_digest`), of the recorded trajectory positions
and rest states (`recorded_values_digest` in each score) and of the recorded contact events
(`recorded_events_digest`), and the contact time tolerance. A downstream result records a digest of
its tasks and the number of trials of each (`task_trials_digest`). Scores made differently are
therefore not compared. A `v1` report is refused.

| Outcome | Covers |
|---|---|
| `visual_only` | Multi-view consistency, long-horizon stability, action response, image quality |
| `physical_accuracy` | Agreement with a real recording |
| `downstream_value` | Policy change on real sealed tasks |

Each outcome is `not_evaluated`, `measured` (no thresholds given), `incomplete` (a metric with a
threshold was not measured), `thresholds_missed` or `thresholds_met`.

`metric_evidence(report)` gives the evidence a `WorldSimClaim` takes. The claim decides what that
evidence supports.

## Limits

- Digests, capture ids, sealed claim ids and `reference_origin` are declarations. The package
  checks that they are present and consistent; it does not look them up or open the data.
- Contact times are matched with an extra nanosecond of tolerance, so that rounding does not
  decide a contact that lies exactly at the limit.
- `success_delta` is an effect size with sample counts, not a significance test.
- Projection, depth alignment, object detection and time alignment are the caller's work.
- The same inputs give the same report on one platform. Another platform's math library may
  differ in the last digit of a value, and so in the digest.
