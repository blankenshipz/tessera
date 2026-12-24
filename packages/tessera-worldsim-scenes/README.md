# tessera-worldsim-scenes

Scene, asset and camera schema for the Tessera World Simulation module, with the checks a scene
passes before a robotics program may use it. Pure Python and pydantic: no renderer, no physics
engine, no file or network access. It is a library and registers no module of its own.

```
pip install ./packages/tessera-worldsim ./packages/tessera-worldsim-scenes
```

## Checks

`validate_scene(scene_or_payload)` returns a `SceneValidationResult` with coded issues.

| Check | Covers |
|---|---|
| `import` | Asset format, digest and geometry reference; unique ids; camera intrinsics and pose |
| `unit` | Explicit SI length, mass and time units, and an explicit SI unit on every parameter |
| `geometry` | Finite coordinates, unit quaternions, positive scale, boxes with volume |
| `collision` | Usable colliders, scene bounds, overlap between bodies at the start |
| `solvability` | Mass and friction on dynamic bodies, gravity, support at rest, reach, spawn poses |

A check that needs sound input from an earlier one is reported `not_run`, never `passed`.

A failed scene has status `invalid_scene`, disposition `invalid_scene_discarded` and
`counts_as_policy_failure` false: it is evidence about the scene, not about a policy.

## Physical parameters

Every parameter must state a unit and its provenance: `measured`, `assumed` or `randomized`. A
dynamic body must declare mass, static friction and dynamic friction. A missing one is an issue
(`mass_missing`), even when a density is given. Other parameters the scene leaves out are listed
in `undeclared_parameters`, because a simulator would fill them with its own defaults.

`convert_scene_to_si` converts only from units the scene declares. A missing or unknown unit is
refused.

## Holdout groups

A scene's `group_key` is its source capture's, read from its lineage; it cannot be set
separately. `require_no_holdout_leakage` compares that lineage with the recorded captures and
refuses a scene placed outside its capture's split. Missing assignments are refused too.

## Limits

- Colliders are boxes and spheres. A mesh collider needs a primitive decomposition.
- Bounds and reach are axis-aligned boxes. There is no motion planning or kinematics.
- Support means contact below the body. Balance and tipping are not checked.
- Asset files are not opened: digests, formats and bounds are checked as declared.
