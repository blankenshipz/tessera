# Robotics and world simulation cookbook

How to take one robot-learning question from recorded episodes, through generated scenes and a policy
comparison, to a result you can run again. Each step says what the packages check and what stays your job.

> **Status.** Developer alpha. The robotics and world-simulation packages are optional and off by default.
> They **run no simulator, train no policy, render nothing and never move a robot**. You bring the
> simulator, the training code and the data. Tessera checks the declarations, runs the containers you
> approve and keeps the record.

[Physical AI, materials and simulation](physical-ai-materials-and-simulation.md) compares the domains and lists
what is connected to the control service. This page is the hands-on companion for two of them.

## Who this is for

- Robot-learning engineers who train on generated scenes and must show that no test data leaked in.
- Simulation engineers who need a broken scene kept apart from a failed policy.
- Evaluation leads who compare two policies and want an honest interval, not only two success rates.

## 5-minute quickstart

You need Python 3.11 or newer, [uv](https://docs.astral.sh/uv/getting-started/installation/) and a source
checkout. This part needs no running service, simulator, GPU or account. From the root of the checkout:

```bash
uv venv ~/tessera-robotics-venv
uv pip install --python ~/tessera-robotics-venv . \
  ./packages/tessera-robotics ./packages/tessera-robotics-{datasets,eval,rl,surfaces} \
  ./packages/tessera-worldsim ./packages/tessera-worldsim-{scenes,eval,surfaces}
```

Save this as `check_scene.py`. It describes a 10 cm cube on a floor, checks it, then removes the mass:

```python
import json
from pathlib import Path

from tessera_worldsim import ExplicitWorld, permitted_robotics_use
from tessera_worldsim_scenes import (
    SourceCapture,
    inherit_lineage,
    physics_check_evidence,
    validate_scene,
)

# Placeholder digests: use the SHA-256 of your own capture and asset files.
CAPTURE = SourceCapture(capture_id="kitchen-04", digest="b" * 64, group_key="kitchen")
ASSET_DIGEST = "a" * 64


def box(name, body_type, z, half, physics=None):
    return {
        "asset_id": name,
        "body_type": body_type,
        "asset_format": "usdz",
        "asset_digest": ASSET_DIGEST,
        "geometry_ref": f"meshes/{name}",
        "transform": {"position": [0.0, 0.0, z], "rotation": [1.0, 0.0, 0.0, 0.0]},
        "bounds": {"minimum": [-h for h in half], "maximum": half},
        "collision": [{"shape": "box", "center": [0.0, 0.0, 0.0], "half_extents": half}],
        "physics": physics,
    }


friction = {"value": 0.5, "unit": "1", "provenance": "randomized", "low": 0.4, "high": 0.6}
cube = {
    "mass": {"value": 0.5, "unit": "kg", "provenance": "measured", "source": "scale"},
    "static_friction": {"value": 0.6, "unit": "1", "provenance": "assumed"},
    "dynamic_friction": friction,
}
scene = {
    "format": "tessera-worldsim-scene-v1",
    "scene_id": "kitchen-04-gen-1",
    "lineage": inherit_lineage(CAPTURE).model_dump(),
    "units": {"length": "m", "mass": "kg", "time": "s"},
    "gravity": [0.0, 0.0, -9.81],
    "scene_bounds": {"minimum": [-3.0, -3.0, -1.0], "maximum": [3.0, 3.0, 3.0]},
    "workspace": {"minimum": [-1.0, -1.0, 0.0], "maximum": [1.0, 1.0, 1.0]},
    "assets": [
        box("floor", "static", -0.05, [2.0, 2.0, 0.05]),
        box("cube", "dynamic", 0.05, [0.05, 0.05, 0.05], cube),
    ],
    "spawn_poses": [{"spawn_id": "start", "position": [-0.5, 0.0, 0.3], "clearance_radius": 0.2}],
    "target_asset_ids": ["cube"],
}

good = validate_scene(scene)
world = ExplicitWorld(
    model_class="explicit_world", scene_digest=good.scene_digest, scene_format="usdz"
)
print(good.disposition.value, permitted_robotics_use(world, [physics_check_evidence(good)]))
Path("rollout.json").write_text(json.dumps({"world": world.model_dump(), "scene": scene}))

del cube["mass"]  # the same scene, with a gap
bad = validate_scene(scene)
print(bad.disposition.value, sorted(bad.codes), bad.counts_as_policy_failure)
```

```sh
~/tessera-robotics-venv/bin/python check_scene.py
```

```text
accepted physics_stress_scene
invalid_scene_discarded ['mass_missing'] False
```

The missing mass was reported, not filled in, and the broken scene does not count against any policy.
Keep `rollout.json`: [step 6](#6-read-the-evidence) shows it.

## How the parts fit

```text
 your recordings       your generator          your simulator and trainer
       |                     |                            |
       v                     v                            v
 episode manifests --> scene checks --> split check --> campaign stages (pinned images)
 (robotics-datasets)  (worldsim-scenes)  (robotics)      approval, budget, receipt
                                                          |
                                                          v
                           evaluation records and reports, as stage outputs
                              (robotics-eval, robotics-rl, worldsim-eval)
                                                          |
                                                          v
                              read-only views  -->  you decide
                          (robotics-surfaces, worldsim-surfaces)
```

You run the checks, in your own code or in a campaign stage. The control service keeps the approval, budget,
custody and receipt. A physical trial belongs to the local cell and its operator, outside Tessera.

**Campaign admission runs none of the package checks.** If a check must stop a campaign, make it a stage
that exits with an error when the check fails, and let later stages depend on it.

## The scenario

A team has a pick-and-place policy, A. It trained policy B with extra scenes generated from recordings of
real kitchens. The question is: **does B succeed more often than A in kitchens neither has seen?**

Five mistakes would spoil the answer:

| Mistake | What catches it |
|---|---|
| A generated scene copies a held-out kitchen | `require_no_holdout_leakage`, `check_group_disjointness` |
| A scene without a mass is scored as a policy failure | `validate_scene` and its disposition |
| The reward changes halfway and the curves are joined | `check_reward_change_versioning` |
| Trials that share a session are counted as independent | `evaluate_paired_ab` with cluster axes |
| Success in a simulator is reported as success on a robot | The [evaluation ladder](../robotics-module.md#the-ladder) |

## Walkthrough

The commands below need the quickstart's environment. Activate it in each new terminal:

```sh
. ~/tessera-robotics-venv/bin/activate
```

### 1. Describe the datasets

Write one `EpisodeManifest` for each robot episode. It names the robot, streams, action format, task, scene,
objects, cell and capture session, and refers to each recording by SHA-256. It holds no media, and the
packages never open your files.

`check_episode_sync` then compares the declared timestamps: stream offsets, dropped frames, jitter and
events outside the episode. Read `timestamps_checked` together with `passed`, because a stream with no
listed timestamps gets no order or jitter check. See
[episodes and human videos](../robotics-module.md#episodes-and-human-videos).

### 2. Validate every generated scene

Run `validate_scene` on each scene, as in the quickstart. Keep the whole result, discarded scenes
included: a generator that breaks a third of its scenes is a finding of its own.

`accepted` means the scene is usable, not accurate. Read `undeclared_parameters` too. In the quickstart it
lists the cube's `restitution`, among others, and your simulator will use its own default there. Colliders
are boxes and spheres, so a mesh needs a primitive decomposition first.

A **learned renderer** has no scene to check. By default it may be used for visual variation only. See
[two model classes](../worldsim-module.md#two-model-classes).

### 3. Prove the split before training

A scene generated from a held-out kitchen is held out as well. Add this to the end of `check_scene.py` to
see a leak refused:

```python
from tessera_worldsim_scenes import SceneSpec, holdout_leakage_problems

problems = holdout_leakage_problems(
    [SceneSpec.model_validate(scene)],
    [CAPTURE],
    scene_splits={"kitchen-04-gen-1": "train"},
    capture_splits={"kitchen-04": "holdout"},
)
print([problem.code for problem in problems])  # ['holdout_leakage']
```

In a pipeline, call `require_no_holdout_leakage` with the same arguments: it raises on the first problem.
For the episodes, pass the output of `build_dataset_group_index` for each split to
`check_group_disjointness`. It also compares tasks, scenes, objects or cells, as your plan chooses, and
follows a chain of generated scenes back to the original capture. Both checks trust the declared ids. A
scene that does not name its source cannot be recognised.

### 4. Plan the reinforcement-learning rounds

`ExperienceCampaignSpec` describes offline training in rounds. Every round runs `collect`, `label`, `admit`,
`retrain` and `evaluate`, in that order, and online updates cannot be switched on. It is a **record of your
plan, not a Tessera campaign**: nothing starts from it.

- `check_reward_change_versioning` fails when the reward changed and `experiment_version` did not go up.
- `validate_artifact_lineage` checks that advantage labels name the right value function and round, and use
  admitted episodes only.

See [offline reinforcement learning](../robotics-module.md#offline-reinforcement-learning).

### 5. Run the workloads as a campaign

Simulator, training and evaluation jobs run as [campaign](../campaigns.md) stages. For this scenario:

| Stage | Your container does | Declared output |
|---|---|---|
| `check` | Steps 1 to 3; exits non-zero on a leak | Scene results, split report |
| `train` | Trains policy B with a fixed seed | Checkpoint, training metrics |
| `evaluate` | Runs A and B in pairs on held-out scenes | `evidence.json`, success metrics |

This is the `check` stage in a version 2 spec. Replace every value in capitals:

```json
{
  "version": 2,
  "name": "kitchen-policy-b",
  "budget_cap_cents": 0,
  "deadline_seconds": 7200,
  "stages": [
    {
      "key": "check",
      "provider": "local-docker",
      "runtime": "docker-cpu-v1",
      "image": "REGISTRY/IMAGE@sha256:IMAGE_DIGEST",
      "argv": ["python", "/inputs/check_dataset.py"],
      "max_duration_seconds": 600,
      "inputs": [
        {"kind": "snapshot", "name": "dataset", "snapshot_id": "SNAPSHOT_ID",
         "digest": "SNAPSHOT_DIGEST", "data_class": "public"}
      ],
      "outputs": [
        {"name": "report", "path": "report.json", "kind": "metrics", "max_bytes": 1048576}
      ]
    }
  ]
}
```

A later stage reads the report with the input
`{"kind": "stage", "name": "checked", "stage": "check", "outputs": ["report"]}`. Choose the `data_class`
that is true for your recordings. A single snapshot is mounted at `/inputs/`, so `check_dataset.py`, your
script for steps 1 to 3, must be at the root of that snapshot. The image must contain Python and the
robotics and world simulation packages that the script imports. Then submit, read and approve:

```sh
tessera campaign submit --project-id PROJECT --spec spec.json \
  --idempotency-key kitchen-b-1 --owner-header FILE
tessera campaign get --campaign-id CAMPAIGN --owner-header FILE
tessera campaign approve --campaign-id CAMPAIGN --expected-spec-digest DIGEST --owner-header FILE
```

Submitting grants nothing and spends nothing. Approval binds that exact spec digest. Local stages need a
[worker](../worker-deployment.md) named in the [provider file](../campaign-providers.md#the-provider-file);
GPU stages need a [configured provider](../campaign-providers.md) or
[your own GPU host](../operations/gpu-host-setup.md), which has no recorded live run yet.

For several seeds, use a [campaign wave](../campaigns.md#results-digest-and-waves).

### 6. Read the evidence

The views need the modules enabled on an instance. With a control service running from an environment that
holds the packages, propose each module. `FILE` is your private `owner.header`:

```sh
curl -X POST http://127.0.0.1:8765/modules/tessera.robotics/enable \
  -H @FILE -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: enable-robotics-1' \
  -d '{"config": {"mode": "data_only"}}'
curl -X POST http://127.0.0.1:8765/modules/tessera.worldsim/enable \
  -H @FILE -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: enable-worldsim-1' \
  -d '{"config": {}}'
tessera modules approve PROPOSAL --expected-proposal-digest DIGEST --owner-header FILE
```

Approve each proposal, then restart the control service. `data_only` means that the robotics module reads no
locked plan. Now view the quickstart scene and your comparison:

```sh
export TESSERA_STATE_DIR=STATE_DIR
tessera-worldsim-view rollout rollout.json
tessera robotics surfaces paired-comparisons --snapshot-file evidence.json
```

Without the state directory, both commands refuse even when the module is enabled. The first prints the
replay contract, the scene checks and where each physical value came from. The second
reads a file with `paired_protocols` and `paired_results` and computes the interval again from the trials.

| Surface | Robotics | World simulation |
|---|---|---|
| Command | `tessera robotics surfaces NAME` | `tessera-worldsim-view compare` and `rollout` |
| REST | `GET /robotics/surfaces/NAME`; empty until a host application supplies evidence | Not mounted; a host application includes the router |
| MCP | `tessera_robotics_*` tools, read-only | Not registered by the Tessera MCP server |

The names are in [read-only surfaces](../robotics-module.md#read-only-surfaces).

### 7. Decide what the result supports

Suppose B wins two of four pairs and the other two are ties. The success rates are 25% and 75%, which looks
decisive. With each pair in its own session, `evaluate_paired_ab` gives a 95% interval for the difference of
about -0.42 to 1.42. **Four pairs decide nothing.** Run more sessions, not more trials in one session.

Then limit the claim to its level. A comparison in simulation supports success in that simulator and those
scenes. A claim about a robot needs trials on the robot, run by the local operator under a protocol fixed in
advance. Only then can `evaluate_worldsim_suite` report whether generated scenes helped: its downstream part
needs real sealed tasks, and it reports visual, physical and downstream results without an overall score.

## Make the run reproducible

| Pin | How |
|---|---|
| Scene | `scene_digest` in the validation result |
| Dataset and code | Snapshot id and digest in the spec |
| Environment | Image by `sha256` digest |
| Seed and simulator settings | In `argv` or `env`, so that the spec digest covers them |
| Upstream outputs | Bound by digest when the next stage starts |

```sh
tessera campaign fetch-outputs --campaign-id CAMPAIGN --out DIR --owner-header FILE
tessera campaign rerun --campaign-id CAMPAIGN --mode identical --owner-header FILE
```

A re-run is a new campaign and needs its own approval. **The same inputs do not promise the same bytes.** GPU
kernels and physics engines may not be deterministic, so compare metrics as well as digests and record the
simulator version.

## Limits

- The packages check that declarations are complete and agree. They do not open recordings or assets, look
  up digests, or prove that a run happened.
- Core supplies no evidence to the robotics views, and a pinned robotics holdout cannot be claimed by a
  campaign yet. See [current status](../robotics-module.md#current-status).
- Scene checks do not cover balance, joint limits or motion planning.
- A safety envelope is a declaration. The cell's interlocks and its operator are the only enforcement.
- No simulator adapter, checkpoint or dataset is included.

## Next step

Try Tessera now on one concrete project: one task, one scene and the two policies you already want to compare.

1. Run the [quickstart](#5-minute-quickstart), then describe **one** of your own scenes. The first refusal
   code usually names a value that your simulator was choosing for you.
2. Run the split check on your current training set, before the next training job.
3. [Start a local control service](../quickstart.md#prerequisites-and-setup) and submit the `check` stage as
   your first campaign. The environment in that guide does not include the robotics and world simulation
   packages; for the views in [step 6](#6-read-the-evidence), run the service from the environment of this
   guide's quickstart.

If the record answers a question that your current scripts cannot, widen it one step at a time:

- **Automate:** submit from your own tools with the [API and MCP quickstart](../api-mcp-quickstart.md) and the
  [CLI reference](../cli-reference.md).
- **Deploy:** follow [installation](../installation.md), then add a [worker](../worker-deployment.md) on the
  machine that runs your simulator.
- **Go deeper:** read the [robotics](../robotics-module.md) and [world simulation](../worldsim-module.md)
  contracts.

Simulator adapters and a store that feeds campaign outputs to the views are useful places to contribute.
Read [write a module package](../research-modules.md#write-a-module-package) and
[Contributing](../../CONTRIBUTING.md), or open an issue at <https://github.com/blankenshipz/tessera> with the
simulator you use and the check you miss.
