# World Simulation module

World Simulation is an optional research module for comparing simulated worlds and recording what
the evidence about them supports. It does not generate, render or simulate a world. You bring
scenes, rollouts and measurements; the packages check them, score them and show them.

It ships as separate distributions under `packages/`. A default `tessera-control` install does not
include them.

In the desktop, web and mobile clients, this module has no separate screen. **Domain modules** in a project shows
whether the module is active there and what to do next. See
[choose modules for a project](research-modules.md#in-the-desktop-web-and-mobile-clients).

A project that uses the module also shows a read-only card: at the top of **Experiments** on Desktop and
Remote Web, and in the project's workspace on Mobile. It says whether the module is ready on this server,
shows which of the project's 10 newest campaigns use it, with their status and latest activity, and opens the
one that changed last. See
[module readiness and recent activity](research-modules.md#module-readiness-and-recent-activity).

## Packages

| Package | Does | Does not |
|---|---|---|
| `tessera-worldsim` | Defines the module, metric vocabulary, plan format, model classes and claim types | Run a model, renderer or physics engine, or contact a provider |
| `tessera-worldsim-scenes` | Defines the scene schema, validates scenes and checks holdout lineage | Open asset files, simulate physics or fill in missing values |
| `tessera-worldsim-eval` | Scores supplied measurements and writes the evaluation report | Render, run a policy or replace a physics simulator |
| `tessera-worldsim-surfaces` | Shows reports and rollout evidence through REST, MCP and a command | Write anything, enable the module, start a run or authenticate a caller |

From a source checkout:

```
pip install ./packages/tessera-worldsim ./packages/tessera-worldsim-scenes \
  ./packages/tessera-worldsim-eval ./packages/tessera-worldsim-surfaces
```

Only `tessera-worldsim` registers entry points with Tessera. The other three are libraries, and
`tessera-worldsim-surfaces` also installs the `tessera-worldsim-view` command.

Installing `tessera-worldsim` makes the module discoverable. It becomes active on an instance only
after an enable proposal is approved ([ADR 0192](decisions/0192-research-modules.md)).

## Two model classes

A world is one of two classes. They are replayed differently, and a robotics program may use them
differently.

| | Explicit world (`explicit_world`) | Learned renderer (`learned_renderer`) |
|---|---|---|
| What it is | An exportable scene with geometry | A model that generates frames |
| Replay needs | The scene digest | Seed, input frame digests, actions digest and model digest, plus a context digest if there is other context |
| Battery a plan must select | Scene validity | Long-horizon stability |
| Default robotics use | Physics scene, after its checks pass | Visual variation only |
| To qualify as a physics stress scene | All five physics checks pass for that exact scene | Physical accuracy shown against real reference data |

**Visual quality is never physical truth.** A sharp, consistent video can show wrong contacts,
masses and motion. PSNR, SSIM, LPIPS and rated visual appeal can be reported, but they support no
claim.

## Scene validation

`validate_scene` reports six checks in order. The first, `schema`, decides whether the input is a
scene at all; the other five are the physics checks that a physics stress scene must pass:

| Check | Covers |
|---|---|
| Schema | The input fits the scene schema: known fields, required values and valid types |
| Import | Asset formats, digests, unique ids and camera parameters |
| Unit | Explicit SI units for the scene and for every parameter |
| Geometry | Finite coordinates, valid rotations and boxes with volume |
| Collision | Usable colliders, scene bounds and no overlap at the start |
| Solvability | Mass and friction, gravity, support at rest, reach and start poses |

A check that depends on a failed one is reported as `not_run`, never as passed. When `schema` fails,
all five physics checks are `not_run`.

### Parameter provenance

Every physical parameter must say where its value came from:

- `measured`: taken from a real measurement.
- `assumed`: chosen without one.
- `randomized`: drawn from a range.

There is no default, and a parameter without a tag makes the scene invalid. Other parameters that
the scene leaves out are listed as undeclared, because a simulator would use its own defaults for
them.

### Rejected scenes

A scene that fails is discarded with the disposition `invalid_scene_discarded`, and
`counts_as_policy_failure` is always false. A broken scene says nothing about a policy. The
downstream evaluation refuses input that counts a discarded scene as a policy success or failure.

### Holdout groups

A scene inherits its `group_key` from the real capture it was generated from. It cannot set its
own. If a capture is held out, every scene made from it is held out too; otherwise a policy could
train on a copy of its own test data. `require_no_holdout_leakage` compares scenes with the
recorded captures and refuses a scene outside its capture's split.

## Evaluation suite

`evaluate_worldsim_suite` runs the parts that have input and returns one report with a digest. The
report format is `tessera-worldsim-evaluation-v2`. It records what each physical score covers: the
bodies, a digest of the trajectory sample times, digests of the recorded trajectory positions, rest
states and contact events, and the contact time tolerance. For downstream value it records a digest
of the tasks and the number of trials of each. Reports in the earlier `v1` format lack these fields
and are refused; run the suite again on the same inputs.

| Part | Measures | Outcome |
|---|---|---|
| Multi-view consistency | Reprojection error, depth agreement, and whether objects persist when a view returns | `visual_only` |
| Long-horizon stability | Drift curves over time and the failure horizon | `visual_only` |
| Action response | Whether commanded motion has the declared effect | `visual_only` |
| Physical accuracy | Trajectory, contact and rest-state error against a real recording | `physical_accuracy` |
| Downstream value | Change in a policy's success on real sealed tasks, with and without generated scenes | `downstream_value` |

The three outcomes are never combined, and there is no overall score.

The **failure horizon** is the first sampled time at which a drift threshold is breached. If there
was no breach, the report gives the time that was covered as a lower bound. That does not mean the
world never fails.

The samples must cover the whole time. The first must be at 0 seconds, or the evaluation refuses
with `horizon_start_not_covered`. Without a breach the last must be at the horizon, or it refuses
with `horizon_not_covered`. A breach between two samples is not seen, so sample densely enough.

Physical accuracy needs a real recording; a synthetic reference is refused. Downstream value needs
a sealed protocol and a sealed claim. Its result is an effect size, not a significance test.

## Read-only views

There are two views:

- **Comparison:** two or more reports side by side. It lists the model classes apart, shows drift
  curves and failure horizons, and gives physical-accuracy and downstream deltas against the first
  report. There is no delta, and the view says why, when the reports were not scored alike:
  - any physical metric: different references (`reference_data_digest_differs`) or source captures
    (`source_capture_id_differs`);
  - trajectory or rest-state error: different bodies (`body_ids_differs`);
  - trajectory error: different sample times for a body (`sample_times_differs`). Error usually
    grows with time, so a shorter span would look better;
  - trajectory or rest-state error: different recorded values (`recorded_values_differs`), such as
    another point on the body or another moment at which it had settled;
  - contact agreement: different time tolerances (`time_tolerance_seconds_differs`) or different
    recorded events (`recorded_events_differs`);
  - downstream value: different sealed task data (`task_data_digest_differs`), protocols
    (`sealed_protocol_digest_differs`) or policies without scenes
    (`policy_digest_without_scenes_differs`);
  - downstream value: different tasks, or another number of trials of a task
    (`task_trials_digest_differs`). An easier selection of tasks would look better;
  - downstream value: different uses of the scenes (`scene_use_differs`). Training a policy on
    scenes and stress-testing it with them answer different questions.

  The policy with scenes may differ: its change is what downstream value measures.

  A delta favours neither report when the values are equal. Errors in metres count as equal when
  they differ by 10 nanometres or less, because rounding alone can cause that.
- **Rollout evidence:** the replay contract, scene validation, parameter provenance, source-capture
  group and evaluation summary of one rollout. Parts that belong to different worlds are refused.

### Command

```
tessera-worldsim-view compare baseline.json candidate.json --state-dir /path/to/state
tessera-worldsim-view rollout rollout.json --state-dir /path/to/state --json
```

`compare` reads evaluation reports. `rollout` reads a JSON object with `world` and any of `scene`,
`scene_validation`, `lineage` (learned renderer only) and `report`. Without `--state-dir` the
command uses `$TESSERA_STATE_DIR`, then the current directory. It exits 0 when it prints a view and
2 when it refuses.

### REST

| Route | View |
|---|---|
| `GET /worldsim/views/comparison?report=DIGEST&report=DIGEST` | Comparison |
| `GET /worldsim/views/rollouts/{rollout_id}` | Rollout evidence |

`build_fastapi_router(get_source)` returns a router with these routes and no others. The control
service does not mount it. A host application includes it and supplies `get_source`, a FastAPI
dependency that authenticates the caller and returns a source limited to what that caller may read.

FastAPI resolves `get_source` before the router checks that the module is enabled. So `get_source`
must not load evidence: it only authenticates and returns a source. Load evidence in the source's
`report` and `rollout` methods, which are called only after that check.

### MCP

The tools are `tessera_worldsim_compare` and `tessera_worldsim_rollout`. Both are annotated
`readOnlyHint: true`, `destructiveHint: false` and `idempotentHint: true`. The Tessera MCP server
does not register them; a host adds the descriptors and calls `call_tool`. A server that runs
outside the control service must pass a gate, because its own module registry is empty.

### Ids

REST and MCP check every id before they ask the source for anything. A bad id is refused with
`arguments_invalid` (status 422 in REST).

| Id | Format |
|---|---|
| Report digest | 64 lowercase hex digits |
| Rollout id | 1 to 128 letters, digits, `.`, `_` or `-`; starts with a letter or digit; no `..` |

### When the module is not enabled

Every surface refuses with `worldsim_module_disabled` before it reads any evidence. An instance
that cannot be read, or an installed module that no longer matches what was approved, counts as
not enabled.

`state_dir_gate`, which the command uses, reads the instance database without creating a file
beside it. It refuses a database that was not closed cleanly if reading it would need recovery.
Start the control service once to recover it. Do not use this gate inside the control service:
use `registry_gate` there.

| Surface | Refusal |
|---|---|
| Command | Exit code 2, and `worldsim_module_disabled: ...` on stderr |
| REST | Status 409, with `code` and `detail` in the body |
| MCP | A result with `isError: true`, and `code` and `detail` in its structured content |

## Limits

- Digests, capture ids and sealed claim ids are declarations. The packages check that they are
  present and agree with each other. They do not look them up or prove that a run happened.
- Colliders are boxes and spheres. Balance, joint limits and motion planning are not checked.
- The views show only the evidence they are given. They do not search an instance for reports.
