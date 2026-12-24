# tessera-robotics

The Robotics secondary research module for Tessera (ADR 0192). It is a separate, optional
distribution that needs `tessera-control` and pydantic. It holds declarations and checks: no robot SDK, no
motion or actuator command, and no network access.

From the repository root:

```
pip install . ./packages/tessera-robotics
```

## Contents

* `manifest()`: the `robotics.*` metric vocabulary, as core's own manifest type.
* `PACKAGE_CHECKS`: the five checks this package family makes, and what each covers.
* The plan experiment format (`RoboticsExperiment`, published as `experiment.schema.json`): task
  success definitions, safety envelope, split policy, sync limits, sealed holdout and evaluation
  ladder.
* `example_experiment.json`: an **EXAMPLE** with illustrative values. It is not a recommended
  plan or a source of safety limits, and a configured instance refuses it.
* `check_group_disjointness(train, eval, holdout, policy)`: reports every task, scene, object,
  cell or capture session shared by two splits. A generated scene counts as part of the capture
  session it came from, through any number of generation steps. Pass intermediate scenes that are in
  no split as `lineage_keys`; a source that nothing describes fails the check, and so does a loop of
  sources. `GroupKeys` refuses an item that names its own capture session as its source.
* `group_split_policy(config, resolve=...)`: the locked plan's split parameters.
* `plan_sealed_inputs(extension)`: the holdout protocol artifact a plan pins.

## Instance config

| Config | Effect |
| --- | --- |
| `{"mode": "plan", "experiment_ref": "rexp_<id>@<digest>"}` | Reads a LOCKED plan whose holdout protocol is pinned, or waived with `seal_waiver`. |
| `{"mode": "data_only"}` | Reads no plan. `group_split_policy` refuses. |

## Use with tessera-control

`tessera-control` is a peer install and owns the module contract. The entry point `robotics` in
`tessera.research_modules` makes the module discoverable. An owner must still enable it.

The manifest claims only what core can act on:

* **No required checks.** Core refuses a manifest that names a check it does not know, and it knows
  none of the five in `PACKAGE_CHECKS`. The plan format and `validate_instance_config` enforce the
  plan side of them, and functions in these packages check evidence. Campaign admission runs none
  of them.
* **No `SplitPolicy` interface.** Core defines it as parameters of its purged walk-forward split. A
  group-disjoint split has no test years or embargo, so the module neither declares the interface
  nor offers a `split_policy` hook.

Core needs three additions before it can enforce these itself: a group-disjoint split kind, a
verifier for each check, and a holdout claim that does not depend on a walk-forward policy. Until
the last one exists, a pinned protocol stays sealed and no campaign can claim it.

## Limits

* `requires_zero_human_intervention` can only be true. Autonomous success never allows an
  intervention, so a plan cannot say otherwise.
* The safety envelope is a declaration. The local cell, its interlocks and its operator enforce
  it; this package does not.
* Split checks trust declared ids. A generated scene that does not declare its source capture
  session cannot be detected.
* `min_holdout_groups` applies to each disjoint axis separately.

## Tests

```
python -m pytest packages/tessera-robotics
```
