# tessera-materials-cascades

A typed five-level gas-adsorption cascade: the spec, the contract each stage adapter meets, and
the evaluator that applies the locked promotion rule. Pure Python. It imports no simulator and
executes nothing; simulators stay in the pinned stage images that a spec names.

```
pip install ./packages/tessera-materials ./packages/tessera-materials-structures \
    ./packages/tessera-materials-cascades
```

## The reference cascade

| Level | Evaluator | Typical decision | Main risk recorded |
|---|---|---|---|
| 0 | Validity, duplicate and hazard checks | Reject malformed candidates | Over-strict filters removing disorder |
| 1 | Relaxation with Orb, MatterSim, MACE or UMA | Reject unstable or diverged structures | Use outside the training domain |
| 2 | kUPS sampling and Widom insertion | Rank uptake and selectivity | Rigid framework or potential error |
| 3 | DFT with pinned code, functional and convergence settings | Check selected energies | Systematic functional error |
| 4 | Synthesis and characterization | Test the claim | Wrong phase, impurity, lab differences |

kUPS supports MACE and UMA itself. An Orb or MatterSim potential at level 2 is refused unless
the spec pins an adapter.

`gas_adsorption_cascade(...)` builds the spec. The caller supplies every image digest,
checkpoint, energy method, condition and bound. The package ships no real digests and no default
thresholds, and it refuses placeholder digests. `spec.plan_reference()` is the `cascade` value of
a Materials plan, and `spec.canonical_bytes()` is the file whose sha256 that value holds.

## Running a level

```python
stage_input = prepare_stage_input(spec, level=0, candidate_id="cand-1", structure=structure)
adapter = JsonStageAdapter(0)
request = adapter.build_request(spec, stage_input)  # deliver this to the pinned image
output = adapter.read_output(spec, stage_input, raw_report)

decision = evaluate_promotion(
    spec,
    [output],
    from_level=0,
    to_level=1,
    locked_spec_digest=plan_pinned_digest,
    rule_digest=spec.stages[0].promotion.digest,
)
```

A stage reports values; whether it `passed`, was `rejected` or `failed` is derived from them.
`StageAdapter` is a protocol, so an instance can supply its own adapter.

## Promotion

A candidate that misses a threshold gets a decision with `advance=False` and coded reasons. A
promotion the rule does not permit raises `CascadeRefused`:

* `materials_cascade_unlocked_promotion`: the spec or rule is not the locked one.
* `materials_cascade_level_skipped`: a level is skipped or has no output.
* `materials_cascade_level_not_passed`: an earlier level does not meet its own rule.
* `materials_cascade_output_repeated`: two outputs are given for one level.
* `materials_cascade_hazard_unscreened`: level 4 without a current, passing hazard screen that
  covers every element of the candidate.
* `materials_cascade_owner_release_required`, `_mismatch`, `_expired`: level 4 without a current
  owner release of this exact evidence. A release cannot replace the rule.

`rank_candidates` orders candidates by the rule's `rank_by` metrics. It promotes nothing.

## Limits

* A stage report states which image it ran in. The execution receipt is the evidence for that,
  and this package does not read it.
* An owner release is a record, not authentication. The instance must establish who made it.
* A rule cannot cap how many candidates advance.
