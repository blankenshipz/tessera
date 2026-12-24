# tessera-materials

The Materials secondary research module for Tessera (ADR 0192). It is a separate
distribution: a default `tessera-control` install does not include or list it. It imports no
simulator, runs no calculation and controls no instrument.

```
pip install ./packages/tessera-materials
```

Installing only makes the module discoverable. It becomes active on an instance after an
enable proposal is approved there.

## Contents

* **Manifest**: the `materials.*` metric vocabulary with units, and the required checks.
* **Plan format**: `experiment.schema.json`, and `example_experiment.json`, an **EXAMPLE** with
  placeholder values. It is not a recommended plan.
* **Holdouts** (`verify_split`): train, validation and sealed holdout must not share a chemical
  system, polymorph group or parent framework. A missing group key is refused. A material with
  no parent framework names itself as the parent.
* **Objective templates**: `gas_adsorption_capture`, `thermodynamic_discovery` and
  `synthesizable_framework`. The template fixes metrics, units and directions; the plan states
  every bound.
* **Hazard gate** (`require_passing_hazard_screen`): blocks a synthesis proposal unless a
  current, passing screen under the plan's pinned policy is attached. It recomputes the result
  from the policy.

## Hazard screening

This package ships **no substance list**. The instance supplies a versioned
`HazardScreenPolicy` from a source it trusts, and the plan pins it by digest. A pass means only
that no rule in that policy matched. It is not a safety assessment, and the receiving
laboratory's own review still applies.

Refusals start with `materials_hazard_`: `screen_missing`, `screen_unreadable`,
`screen_malformed`, `screen_unversioned`, `screen_expired`, `screen_not_yet_valid`,
`screen_policy_mismatch`, `screen_subject_mismatch`, `screen_failed`, `screen_not_reproduced`
and `restricted_substance`.

## What a locked plan pins

`plan_sealed_inputs` reports only the sealed holdout snapshot, because core refuses a sealed
digest as an input to any ordinary stage. The cascade spec, hazard policy, reference set and
sibling packages are ordinary inputs: they are pinned in the plan, and `gate_pinned_inputs`
makes core refuse a gate score from a stage that did not receive them.

## Limits

The split check and the hazard gate are functions a caller must run. Core has no required-check
id for either, so campaign admission does not run them.
