# Robotics module

The robotics module describes robot-learning research in Tessera: episodes, evaluations, offline
reinforcement learning and the evidence behind them. It is a set of optional packages. Tessera
works without them.

**It never moves a robot.** The packages contain no robot SDK and send no motion or actuator
command. The local cell, its interlocks and its operator are the only safety enforcement. Limits
recorded in Tessera are declarations.

## Current status

The control service can discover, register and enable the module, which adds the `robotics.*`
metric names and the plan format. These parts still need work in core:

| Gap | Effect today |
|---|---|
| Core has no group-disjoint split kind. The only kind it knows is `purged_walk_forward`. | The module does not declare core's `SplitPolicy` interface. Campaign admission does not check the split. |
| Core knows none of the five package checks and has no verifier for them. | The module declares no required checks. Campaign admission runs none of them. |
| Core can only open a plan-sealed holdout through a walk-forward split policy. | A pinned holdout protocol is sealed, but no campaign can claim it. |
| Core loads the `tessera.module.*` entry points ([research modules](research-modules.md)). | Routes, tools and commands are mounted only once the owner has enabled the module on the instance. |
| Core supplies no evidence to the surfaces. | A router built without a store shows empty views. A host application can pass its own snapshot. |
| The module digest covers the files of `tessera-robotics` only. | Changing one of the other four packages does not change the digest an owner approved. |
| The repository's default test run covers `tests/` only. CI builds, installs and loads each package, but does not run its tests. | The package tests must be run by hand. |

## Three levels: installed is not enabled

[ADR 0192](decisions/0192-research-modules.md) separates installing a module from enabling it. For
this package family that gives three levels:

| Level | Routes and commands | MCP tools |
|---|---|---|
| Not installed | None | None |
| Installed, not enabled | Refuse with `robotics_module_disabled` where mounted | Not registered |
| Enabled by the owner | Available where mounted, read-only | Available where mounted, for credentials with `data:read` |

Installing a package never enables the module. If the control service cannot say whether the module
is enabled, it counts as disabled.

In the desktop, web and mobile clients, this module has no separate screen. **Domain modules** in a project shows
whether the module is active there and what to do next. See
[choose modules for a project](research-modules.md#in-the-desktop-web-and-mobile-clients).

A project that uses the module also shows a read-only card: at the top of **Experiments** on Desktop and
Remote Web, and in the project's workspace on Mobile. It says whether the module is ready on this server,
shows which of the project's 10 newest campaigns use it, with their status and latest activity, and opens the
one that changed last. See
[module readiness and recent activity](research-modules.md#module-readiness-and-recent-activity).

## Packages

| Package | Responsible for | Not responsible for |
|---|---|---|
| [`tessera-robotics`](../packages/tessera-robotics/README.md) | Vocabulary, plan format, split policy, sealed holdout | Enforcing the safety envelope |
| [`tessera-robotics-datasets`](../packages/tessera-robotics-datasets/README.md) | Episode and human-video manifests, sync checks, group keys | Reading or decoding media |
| [`tessera-robotics-eval`](../packages/tessera-robotics-eval/README.md) | Evaluation ladder, metrics, paired statistics | Running an evaluation |
| [`tessera-robotics-rl`](../packages/tessera-robotics-rl/README.md) | Batch campaigns, label lineage, practice-session import | Training, or updating a policy online |
| [`tessera-robotics-surfaces`](../packages/tessera-robotics-surfaces/README.md) | Read-only routes, tools and commands | Writing state or deciding anything |

The Action module, which would send commands to equipment, is out of scope for all five.

## Vocabulary

Metric names are under `robotics.`:

| Metric | Unit |
|---|---|
| `robotics.task_success` | fraction |
| `robotics.fractional_progress` | fraction |
| `robotics.time_to_completion` | seconds |
| `robotics.throughput` | tasks per hour |
| `robotics.intervention_rate` | interventions per episode |
| `robotics.safety_stop_rate` | stops per episode |
| `robotics.control_latency_ms` | milliseconds |
| `robotics.deadline_miss_rate` | fraction |
| `robotics.recovery_rate` | fraction |
| `robotics.physical_horizon` | seconds |

## Package checks

These five checks belong to the packages. **Core verifies none of them**, so the manifest does not
list them as required checks.

| Check | A plan is refused unless | Checked on evidence by |
|---|---|---|
| `group_disjoint_split` | It declares a group-disjoint split that includes `capture_session` | `check_group_disjointness` |
| `timestamp_sync` | It declares its sync limits | `check_episode_sync` |
| `safety_envelope_declared` | It declares a safety envelope | Nothing. `check_harness_envelope` only compares two declarations |
| `intervention_accounting` | Each stage that measures an outcome also measures interventions and safety stops | `EpisodeEvalRecord` |
| `sealed_protocol_holdout` | Its holdout protocol is pinned by a real digest, or waived | Nothing |

Core runs the plan rules when it validates or activates a plan. The evidence checks run only when
someone calls them or reads a surface that does.

## Splits and sealed holdouts

Episodes from one scene or session resemble each other, so a random split leaks. The split policy
is **group-disjoint**: no group may appear in two of train, evaluation and holdout. It has no time
folds or embargo, so the module does not present it to core as a walk-forward split.

- The axes are `task`, `scene`, `object`, `cell` and `capture_session`. A plan chooses which apply,
  and `capture_session` is always one of them.
- A generated scene belongs to the capture session it came from, through any number of generation
  steps. The check needs every step: pass intermediate scenes and original captures that are in no
  split as `lineage_keys`. A source that nothing describes fails the check.
- A scene cannot name its own capture session as its source: the manifest is refused. A longer loop
  of sources that never reaches an original capture fails the check.
- `min_holdout_groups` applies to each chosen axis separately.

The **sealed holdout** pins an open-world test protocol by artifact id and SHA-256, and is revealed
after the policy is frozen. A plan without a pinned protocol must state a `seal_waiver`, and then no
stage may use the holdout. Otherwise only the last evaluation stage may use it. An offline replay
stage never may, and it measures only latency and deadline misses.

## Episodes and human videos

An `EpisodeManifest` records the robot, streams, action representation, events and group ids of one
episode. It refers to recordings by digest and carries no media. All text, including the keys and
values of event `metadata`, must be valid UTF-8; a lone surrogate is refused.

A `HumanVideoManifest` holds camera streams only. It cannot carry robot actions, needs a consent
record and a licence id, and accepts hand motion only when it is labelled as inferred.

`check_episode_sync` compares the timestamps in a manifest:

| Check | Default limit |
|---|---|
| Difference between stream starts, or between stream ends | 20 ms |
| Dropped frames | 2% |
| Interval jitter | 15 ms |

A plan states its own limits in `timestamp_sync`, and `episode-review` uses them when the snapshot
has a plan.

The check also reports timestamps that do not increase, frame counts that do not fit the rate, events
outside the episode and interventions without a start or an end. Timestamps from different clocks
are compared as declared, without conversion.

**Sampled timestamps.** A stream may list a timestamp for every frame, for a sample of them, or for
none. Order and jitter are checked only between the listed timestamps, so read `passed` together
with these two fields:

| Field | True when | If false |
|---|---|---|
| `timestamps_checked` | Every stream lists at least two timestamps, or one for every frame | Some stream had no order or jitter check |
| `timestamps_complete` | Every stream lists a timestamp for every frame | Some frames were not checked |

Two timestamps are enough for `timestamps_checked`, even in a stream of 100,000 frames. The spacing
of a sample is unknown, so a gap of a whole number of frame periods in it is not reported as jitter.
`stats["streams"]` in the report gives both fields for each stream. `episode-review` counts the
episodes where they are false, in `sync_timestamps_unchecked_count` and
`sync_timestamps_incomplete_count`.

## Evaluation

### The ladder

Each level supports a limited claim:

| Level | Name | Supports |
|---|---|---|
| 0 | `offline_replay` | Action error on logged data, never task success |
| 1 | `colocated_simulation` | Success in the named simulator and scenes |
| 2 | `randomized_stress_scenes` | Simulated robustness over the declared randomization |
| 3 | `physical_robot_cell` | Success at this site, on this robot, under this protocol |
| 4 | `sealed_open_world` | Generalization to the declared unseen population |

Level 0 records cannot hold a completion, progress, failure, recovery, intervention or safety stop.

A real-cell contract (levels 3 and 4) must state that a local interlock is required, name the local
stop authority and confirm that the emergency stop was verified. `check_harness_envelope` compares
it with the safety envelope it names. Both are declarations.

### Metrics

Outcome, latency and recovery are three separate reports. Each covers one policy at one level;
mixed records are refused.

**Interventions and safety stops.** An episode is an autonomous success only if the task was
completed with no human intervention and no safety stop. A completion with either one is an
assisted completion. The two are counted apart, and logged help always counts. A plan cannot relax
this: `requires_zero_human_intervention` can only be true.

**Recoveries.** Each intervention marked `recovered_with_help` counts as at least one helped failure.
A record is refused if its `recovered_with_help` count is lower than the number of those
interventions, so a helped recovery cannot be reported as an autonomous one. If one failure took
several interventions, mark only the one that recovered it. Help marked `handed_back` or `aborted`
cannot be matched to a failure, so the counts for it are taken as declared.

**Physical task horizon.** `fit_physical_horizon` estimates how long a task, measured in expert
time, can be before progress falls to a threshold (0.5 by default). It reports no interval when the
data does not bound the horizon, and says when the estimate is extrapolated.

### Paired comparisons

Two policies are compared in pairs that run back to back, so drift during the day affects both. The
order is fixed in advance. The result is policy B minus policy A.

Trials that share a site, an object or a session are not independent. The interval uses multiway
clustering, so sharing any one of the protocol's axes counts as dependence. It is never narrower
than the interval for a single axis with the same degrees of freedom, and uses Student's t with the
smallest number of clusters on an axis, minus one.

An axis with one cluster is left out and listed in `single_cluster_axes`: the interval says nothing
about variation along it. If no axis varies there is no interval, and a few clusters give an
unreliable one.

## Offline reinforcement learning

A campaign is a series of batch rounds. Each runs collect, label, admit, retrain and evaluate, in
that order. Online updates cannot be allowed.

- **Reward changes.** Results under two rewards are not comparable. A changed reward needs a higher
  `experiment_version`.
- **Label lineage.** Advantage labels must name the right value function, digest and round, and only
  admitted episodes.
- **Practice sessions.** A cell may run a session locally under limits its owner signed. Tessera
  imports the record afterwards and compares duration, force and speed with those limits. The longer
  of the reported and the elapsed duration counts. It records the digest of the signature but does not verify the signature.

## Read-only surfaces

| Surface | Filters |
|---|---|
| `module-status` | none |
| `episode-review` | `episode_id`, `task_id` |
| `eval-summary` | `policy_digest`, `level` |
| `paired-comparisons` | `protocol_id` |
| `rl-campaigns` | `campaign_id` |
| `safety-incidents` | `site_id`, `cell_id` |

- **REST:** `GET /robotics/surfaces/<name>`. There are no other methods.
- **MCP:** `tessera_robotics_<name>`, with underscores. Every tool is marked read-only.
- **CLI:** `surfaces <name>`, with `--owner-header` to ask the control service or `--snapshot-file`
  to read a local evidence file. A separate command runs as its own process, which does not hold
  the control service's module registry. With `--owner-header`, the command therefore leaves the
  enabled check to the control service, which answers 409 `robotics_module_disabled` when the
  module is disabled, and relays that refusal. `tessera robotics` itself first checks that the
  module is enabled in the instance on this host, for both sources. Name that instance directly after
  `robotics`, or set `TESSERA_STATE_DIR`; without either it is the current directory:

  ```sh
  tessera robotics --state-dir STATE_DIR surfaces module-status --snapshot-file evidence.json
  TESSERA_STATE_DIR=STATE_DIR tessera robotics surfaces module-status --snapshot-file evidence.json
  ```

  A `--state-dir` after `surfaces <name>` does not select the instance. It is refused with
  `give --state-dir directly after 'tessera robotics'`, unless it is the same path as the instance
  already selected. With `--snapshot-file`, the command also reads, without writing, whether that
  instance enabled the module and whether it can activate. The read never changes the database or its
  `-wal` file and never creates files in the state directory. While it reads a WAL database in
  place, SQLite may update the database's `-shm` file, its shared-memory index.
  A database in WAL mode is read in place when its `-wal` and `-shm` files exist, as they do while
  the control service runs; otherwise it is copied, with its WAL, to a temporary directory that is
  deleted afterwards. If the state cannot be read, the module counts as disabled.

While the module is disabled, a route answers 409:

```json
{"code": "robotics_module_disabled", "detail": "the robotics module is not enabled on this instance"}
```

A command prints the same code and exits 2, including with `--snapshot-file`.

When the control service decides whether the module is enabled, its authentication and `data:read`
check protect every route. If that authentication cannot be loaded, the enabled routes refuse every
request with 503 and `robotics_authentication_unavailable`. They are never served without it. A host
application that passes its own `enabled_fn` must add its own authentication.

Evidence that is valid but cannot be computed, or cannot be sent as UTF-8 JSON, is refused with
`evidence_not_computable`: 422 on a route, exit 2 on a command. A command refuses an answer that is
not valid JSON, over 256 MiB or nested more than 64 deep with `control_bad_response`.

### Reading the views

- `evidence_supplied` says which evidence was given. An empty incident log means "no incidents" only
  when its sources were supplied.
- `module-status` lists the package checks with `verified_by_core: false`. Its `holdout_sealed` is
  true only if the plan pins its protocol by a real digest, not the all-zero placeholder.
- `safety-incidents` lists an event once per source. An episode manifest and an evaluation record
  may describe the same event, so do not add their counts.
- Check `schedule_complete` and `issues` before using a paired `report`.
- Fields ending in `_checked` say whether a check was made. A `passed` result does not cover a check
  that was not.
