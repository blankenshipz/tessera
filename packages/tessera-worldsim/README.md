# tessera-worldsim

The World Simulation secondary research module for Tessera (ADR 0192). It is a separate
distribution: a default `tessera-control` install does not include or list it. It runs no
model, renderer or physics engine and contacts no provider.

```
pip install ./packages/tessera-worldsim
```

Installing only makes the module discoverable. It becomes active on an instance after an
enable proposal is approved. It has no instance settings and declares no `required_checks`.

## Two model classes

| | `explicit_world` | `learned_renderer` |
|---|---|---|
| State | Exportable scene | Frames and model context |
| Replay needs | `scene_digest` | `seed`, `input_frames`, actions (sequence or digest), `model_digest` |
| Battery a plan must select | `scene_validity` | `long_horizon_stability` |
| Robotics use by default | Physics scene, after checks | Visual variation only |

## Claims

A `WorldSimClaim` cannot be built without evidence that supports it.

| Claim | Needs |
|---|---|
| `visual_consistency` | A multi-view consistency metric |
| `long_horizon_stability` | A failure horizon |
| `action_controllability` | An action response metric |
| `physical_accuracy` | A physical metric against matching real reference data |
| `downstream_policy_value` | The policy's success change on real tasks (the plan requires them sealed) |
| `robotics_stress_scene_eligibility` | Explicit world: a passing physics check of that exact scene. Learned renderer: the same evidence as `physical_accuracy` |

Every metric that counts toward a claim must meet its threshold. PSNR, SSIM, LPIPS and rated
visual appeal are in the vocabulary so they can be reported, but they support **no** claim.

Evidence is a declaration bound to digests. This package checks that it fits the claim; it does
not open reports or prove that a run happened.

## Plans

`WorldSimPlan` (`tessera-worldsim-plan-v1`) is the `worldsim` extension of a governed plan
experiment. It names the worlds, batteries, thresholds, reference data and intended claims.
`plan_sealed_inputs` reports its sealed reference pins to core, and `check_claim_against_plan`
refuses a claim whose world, metrics, thresholds or references differ from the plan.

Refusals are `ValueError`s with a stable code: `error.type` when raised directly, or
`refusal_codes(error)` for a pydantic `ValidationError`.
