# tessera-worldsim-surfaces

Read-only REST, MCP and command-line views for the Tessera World Simulation module. The package
shows evaluation reports and rollout evidence that already exist. It never writes to the control
database or to a file, never registers or enables a module, and never starts a run.

```
pip install ./packages/tessera-worldsim ./packages/tessera-worldsim-scenes \
  ./packages/tessera-worldsim-eval ./packages/tessera-worldsim-surfaces
```

## Views

| Function | Shows |
|---|---|
| `build_comparison_view(reports)` | Two or more evaluation reports: the two model classes listed apart, the three outcomes, drift curves and failure horizons, and deltas for physical accuracy and downstream value |
| `build_rollout_evidence_view(evidence)` | One rollout: replay contract, scene validation, parameter provenance, source-capture group, and evaluation summary |

The first report is the baseline. A delta is given only when both reports used the same real
reference and source capture and scored the metric alike; otherwise the row says why not. Trajectory
error needs the same bodies, with the same sample times and recorded positions for each. Rest-state
error needs the same bodies, with the same recorded positions and velocities. Contact agreement needs the same recorded events and the same time tolerance. Downstream value needs the
same sealed task data and protocol, the same number of trials of each task, the same policy
without scenes, and the same `scene_use`. There is no ranking and no overall winner.

A delta favours `neither` when the values are equal. Errors in metres that differ by 10 nanometres
or less count as equal, because rounding alone can cause that.

The parts of a rollout must describe the same world. A given scene is validated again. A
validation result given without its scene is shown as `declared`.

## Enablement

Every surface refuses with `worldsim_module_disabled` unless `tessera.worldsim` is enabled. A gate
decides, and any doubt counts as not enabled.

| Gate | Use |
|---|---|
| `registry_gate` (default for REST and MCP) | Inside the control service, which has the module registered |
| `state_dir_gate(path)` (default for the command) | Any other process that can read the state directory, but not the control service itself |
| `connection_gate(connection)` | An open control database, on that connection's thread |
| Any callable returning `True` | Tests, or a host with its own check |

The view builders are plain functions and have no gate of their own.

`state_dir_gate` creates no file in the state directory. It refuses a database that is
mid-transaction or needs recovery.

## Surfaces

- **REST:** `build_fastapi_router(get_source, gate=None)` has two GET routes. `get_source` is a
  FastAPI dependency that returns an `EvidenceSource`. It runs before the gate, so it must only
  authenticate and return a source, not load evidence. FastAPI is needed only for the router.
- **MCP:** `MCP_TOOLS` and `call_tool(name, arguments, source=..., gate=None)`.
- **Command:** `tessera-worldsim-view compare` and `tessera-worldsim-view rollout` read JSON files.

REST and MCP refuse a badly formed id with `arguments_invalid` before the source is called. A
report digest is 64 lowercase hex digits. A rollout id is 1 to 128 letters, digits, `.`, `_` or
`-`, starts with a letter or digit, and has no `..`.

## Limits

- Core does not mount the router or the tools. A host application adds them.
- The package does not authenticate anyone. The host does that in `get_source`, and returns only
  the evidence the caller may read.
- A valid digest shows that a report was not changed. It does not prove that a run happened.
