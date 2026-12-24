# tessera-robotics-surfaces

Read-only routes, MCP tools and CLI verbs over robotics evidence, built on the other four robotics
packages. It writes no state, imports no robot SDK and sends no command.

Install the packages together from the repository root, since they are resolved by name (`.` is
`tessera-control`):

```
pip install . ./packages/tessera-robotics ./packages/tessera-robotics-datasets \
  ./packages/tessera-robotics-eval ./packages/tessera-robotics-rl \
  ./packages/tessera-robotics-surfaces
```

## Surfaces

Each is `GET /robotics/surfaces/<name>`, the tool `tessera_robotics_<name>` (with underscores) and
the verb `surfaces <name>`.

| Name | Filters | Shows |
| --- | --- | --- |
| `module-status` | none | Manifest, vocabulary, package checks, plan summary |
| `episode-review` | `episode_id`, `task_id` | Manifests, sync report, group keys |
| `eval-summary` | `policy_digest`, `level` | Outcome, latency and recovery per policy and level |
| `paired-comparisons` | `protocol_id` | A/B differences with clustered intervals |
| `rl-campaigns` | `campaign_id` | Rounds, label lineage, practice-session audits |
| `safety-incidents` | `site_id`, `cell_id` | Interventions and safety stops in time order |

## Disabled by default

Installing the package does not enable the module. Until the owner enables it, every surface
refuses with `robotics_module_disabled`: 409 on a route, exit 2 on a command, an exception from a
view builder. No MCP tool is registered. `tessera_control` decides; if it cannot answer, the module
counts as disabled.

## Evidence

`RoboticsEvidenceStore` is an immutable snapshot that the caller builds:

```python
store = RoboticsEvidenceStore.model_validate(json.loads(text))
router = build_router(store=store, enabled_fn=is_enabled)
```

With `enabled_fn`, the caller also adds its own authentication. Without it, `tessera_control`
decides whether the module is enabled, and its credential and `data:read` checks apply. If its
authentication cannot be loaded, every enabled route refuses with 503 and
`robotics_authentication_unavailable`.

Evidence that is valid but cannot be computed, or cannot be sent as UTF-8 JSON, is refused with
`evidence_not_computable`: 422 on a route, exit 2 on a command.

The CLI reads the same JSON with `--snapshot-file`, or asks the control service with
`--owner-header`. A separate command does not hold the control service's module registry. With
`--owner-header`, the control service decides whether the module is enabled and the command relays
its refusal. With `--snapshot-file`, `--state-dir STATE_DIR` reads that instance's enabled state
without changing the database or its `-wal` file (SQLite may update its `-shm` index); without it, the registry of the process that runs the command decides.

## Limits

* **Core mounts these surfaces only when the robotics module is enabled.** They are declared as
  `robotics.surfaces` in the neutral groups `tessera.module.routers`, `tessera.module.mcp_tools` and
  `tessera.module.cli`, which core loads for an enabled module. While the module is installed but not
  enabled, core refuses its paths and commands with `robotics_module_disabled` and registers no tool. A host application can also call `build_router` itself.
* A router mounted from its entry point has an empty snapshot, because nothing in core supplies
  one yet. `evidence_supplied` in each view tells missing evidence from empty evidence.
* Evidence is taken as declared. Nothing is checked against a recording or a robot log.
* `module-status` lists `package_checks`, none of them verified by core. `holdout_sealed` is false
  for a missing or all-zero placeholder digest.
* In `episode-review`, `sync_timestamps_unchecked_count` counts episodes with a stream that had no
  order or jitter check. `sync_timestamps_incomplete_count` counts those with a stream that does not
  list every timestamp, so some frames were not checked.
* Value and advantage artifacts and practice sessions name no campaign, so `campaign_id` filters
  only the campaigns. Admission, holdout and owner-release checks are reported as not made.
* An episode manifest and an evaluation record may report the same incident. Both are listed, and
  counts are given per source.

## Tests

```
python -m pytest packages/tessera-robotics-surfaces
```
