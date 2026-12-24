# tessera-robotics-rl

Contracts for offline, batch reinforcement learning from robot experience, built on
`tessera-robotics` and `tessera-robotics-datasets`. It trains nothing, imports no robot SDK, sends
no command, and never updates a policy online.

Install the packages together from the repository root, since they are resolved by name (`.` is
`tessera-control`):

```
pip install . ./packages/tessera-robotics ./packages/tessera-robotics-datasets \
  ./packages/tessera-robotics-rl
```

## Contents

* `ExperienceCampaignSpec`: rounds numbered from 0, each running collect, label, admit, retrain,
  evaluate in that order. `online_updates_allowed` can only be false.
* `check_reward_change_versioning(prev, next)`: fails if the reward changed without a higher
  `experiment_version`. Every reward field counts except `description`.
* `ValueFunctionArtifact`, `AdvantageLabelArtifact` and `validate_artifact_lineage`: labels must
  name the right value function, sha256 and round, and only admitted episodes.
* `SignedPracticeEnvelope`, `PracticeSessionImport` and `validate_practice_session_import`: a
  session the cell ran locally, checked against the limits its owner signed.

Each check returns a report with `passed` and what it found. Invalid data is refused earlier, when
the model is built.

## Limits

* Holdout checks need input. Pass `holdout_episode_ids` to the lineage check, or both
  `holdout_capture_sessions` and `session_capture_ids` to the practice check. Without them the
  report has `holdout_checked: false`, and `passed` does not cover leakage.
* An empty holdout set checks nothing, so it is reported as `holdout_check_incomplete`.
* The owner signature is recorded as a digest and is not verified cryptographically.
* Digests and observed force, speed and times are compared as the cell declared them. Nothing is
  recomputed from files or robot logs.
* The import records no observed position, so `workspace_bounds_m` is not checked. The cell
  enforces it.

## Tests

```
python -m pytest packages/tessera-robotics-rl
```
