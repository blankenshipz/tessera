# tessera-robotics-eval

Evaluation contracts and statistics for robot policies, built on `tessera-robotics` and
`tessera-robotics-datasets`. It imports no robot SDK, sends no command, and runs no evaluation:
it describes harnesses and computes reports from episode records.

Install the packages together from the repository root, since they are resolved by name (`.` is
`tessera-control`):

```
pip install . ./packages/tessera-robotics ./packages/tessera-robotics-datasets \
  ./packages/tessera-robotics-eval
```

## Evaluation ladder

`supported_claim_scope(level)` states what a result may be used to claim.

| Level | Name | Supports |
| --- | --- | --- |
| 0 | `offline_replay` | Action error on logged data, never task success |
| 1 | `colocated_simulation` | Success in the named simulator and scenes |
| 2 | `randomized_stress_scenes` | Simulated robustness over the declared randomization |
| 3 | `physical_robot_cell` | Success at this site, on this robot, under this protocol |
| 4 | `sealed_open_world` | Generalization to the declared unseen population |

## Contents

* `SimulationHarnessContract` (levels 0 to 2) and `RealCellHarnessContract` (levels 3 and 4).
  Both fix `motion_commands_forbidden` to true. The real-cell contract must also state
  `local_interlock_required: true`, a `local_estop_authority` and `local_estop_verified: true`.
* `check_harness_envelope(harness, envelope)`: whether the contract matches the safety envelope it
  names. Both are declarations; it does not show that a cell enforces either.
* `EpisodeEvalRecord`: one episode with its interventions and safety stops.
  `autonomous_success` is derived, and is false if there was any intervention or safety stop.
  `recovered_with_help` may not be lower than the number of interventions marked
  `recovered_with_help`. If one failure took several, mark only the one that recovered it.
* `compute_outcome_metrics`, `compute_latency_metrics`, `compute_recovery_metrics`: three separate
  reports, each for one policy at one level. Mixed records are refused.
* `fit_physical_horizon`: the expert time at which fractional progress falls to a threshold.
* `PairedABProtocol` and `evaluate_paired_ab`: an interleaved trial order, and policy B minus
  policy A with cluster-robust intervals.

## Limits

* Records are taken as declared. Nothing here checks them against a recording or a robot log, or
  checks that a digest or owner release exists.
* Interventions do not name the failure they helped with. Help marked `handed_back` or `aborted`
  cannot be matched to a failure, so the recovery counts for it are taken as declared.
* `observation_age_ms` and `inference_time_ms` are one value per episode, so their p95 is across
  episodes and does not show the tail of single control steps.
* Time to completion and throughput include assisted completions. Throughput excludes reset time.
* The horizon fit limits progress to 0.01 to 0.99 before taking log-odds, and reports how many
  points that changed. It treats points as independent.
* Intervals are unreliable with few clusters. If every pair has the same difference, the interval
  has zero width, which does not mean the result is certain.
* By default, pairs that share a site, an object or a session count as dependent (multiway
  clustering). `cluster_axes` selects other axes. An axis with one cluster is left out and listed in
  `single_cluster_axes`.

## Tests

```
python -m pytest packages/tessera-robotics-eval
```
