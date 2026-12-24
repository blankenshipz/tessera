# Multi-objective scoring

`tessera_control.objective_scores` scores candidates that are judged on several
things at once, such as success rate and throughput, without folding them into
one number. You lock what counts before measuring. It then drops candidates that
break a hard limit, ranks the rest by Pareto dominance, and says how much of
that ranking the measurements support.

It is a Python library. No API route, command or stored table computes these
scores yet, and a locked plan that asks for them is refused; see
[Relation to the gate score](#relation-to-the-gate-score).

## The locked objective set

An `ObjectiveSet` holds a list of specs. Each names a `metric`, its `unit`, a
`direction` (`minimize` or `maximize`) and a `role`:

| Role | Effect |
|---|---|
| `objective` | Ranked. May carry a `weight`. |
| `constraint` | A hard limit. Needs a `bound`. `minimize` means the value must be `<=` the bound, `maximize` means `>=`. A value exactly on the bound passes. |
| `report_only` | Recorded. Never affects feasibility or rank. |

For a two-sided limit, use two constraints on the same metric. A spec can also
name a `fidelity_level`; a measurement that does not declare the same level is
refused.

The set also fixes these values:

- `confidence`: the level of every interval (default 0.95).
- `reference_point`: one value per objective, needed for hypervolume.
- `seed`: needed for a cluster bootstrap, or for hypervolume with more than three
  objectives.
- `resamples` (default 2,000) and `hypervolume_samples` (default 20,000).

`ObjectiveSet.digest` is the SHA-256 of the set's canonical JSON: sorted keys,
compact separators, ASCII escapes and every default written out. Key order and
spec order do not change it. Changing a weight, bound, direction, unit,
reference point, seed or interval method does. Scores under two different
digests are results of two different definitions.

`ObjectiveSet.from_dict` reads the same thing from JSON. It needs
`"schema": "tessera.objective_set.v1"` and refuses unknown keys.

## Uncertainty

Each spec locks one interval method, and each method takes one kind of
measurement:

| `method` | Use it for | Measurement |
|---|---|---|
| `wilson` | Success rate over independent trials | `CountMeasurement` |
| `clopper_pearson` | The same, when undercoverage is not acceptable; wider | `CountMeasurement` |
| `cluster_bootstrap` | Trials that share a site, batch or unit; resamples whole clusters | `ClusterMeasurement` |
| `clustered_wilson` | The same, by shrinking the sample size; steadier when clusters agree | `ClusterMeasurement` |
| `paired_difference` | Candidate minus baseline on the same trials | `PairedMeasurement` |
| `supplied` | Any value whose interval you computed yourself, at the set's confidence | `ValueMeasurement` |
| `none` | A bare value | `ValueMeasurement` |

The five methods computed here give fractions, so a rate of 90% is `0.9`; a
constraint bound outside their range is refused. The clustered methods need
`cluster_by`, which names what the clusters are. The formulas are described in
[Research statistics](research-stats.md#success-rates-and-pareto-ranking).

`min_samples` and `min_clusters` set the smallest sample that counts. A candidate
below the minimum on an objective or constraint gets no rank. It is listed as
`insufficient`, which is not the same as infeasible.

## How candidates are ranked

1. **Constraints first.** A candidate that breaks any constraint has
   `feasible: false`, no rank, and no influence on the others, however good its
   objectives are.
2. **Then Pareto.** One candidate dominates another if it is no worse on every
   objective and better on at least one. Rank 0 is the front that nothing
   dominates. Within a front, candidates with more space around them come first,
   and ties are broken by identifier.
3. **Hypervolume**, if a reference point is locked, is the volume that the first
   front covers beyond that point. It is exact up to three objectives. Above
   that it is a Monte Carlo estimate, recorded with its seed, sample count and
   standard error.

Weights are optional: give every objective one, or none. They add a
`scalarized` value, the sum of `weight × value` with minimized values negated,
so higher is better. It never changes a rank.

## Is the front certain?

Ranks and feasibility use the point estimates. The `uncertainty` part of the
record says what happens when each objective varies within its interval:

| Field | Meaning |
|---|---|
| `robust_front` | On the first front whatever values the intervals allow |
| `possible_front` | On the first front for at least one choice of values |
| `overlapping_front` | First-front members whose intervals overlap another member's on every objective |
| `assumed_exact` | Objectives and constraints where some candidate has no interval, or one of zero width |
| `front_settled` | True only if the three fronts agree, nothing was assumed exact, no constraint is uncertain and no candidate was left out for its sample |

Each candidate also lists `uncertain_constraints`: those whose interval reaches
both sides of the bound.

## Example

The data is synthetic.

```python
from tessera_control.objective_scores import (
    CountMeasurement,
    ObjectiveScoreRecord,
    ObjectiveSet,
    ObjectiveSpec,
    UncertaintySpec,
    ValueMeasurement,
    compute_objective_scores,
)

objective_set = ObjectiveSet(
    specs=(
        ObjectiveSpec(
            "success_rate", "completed / trials", "fraction", "maximize", "objective",
            UncertaintySpec("wilson", min_samples=50),
        ),
        ObjectiveSpec(
            "throughput", "trials per hour", "1/h", "maximize", "objective",
            UncertaintySpec("supplied"),
        ),
        ObjectiveSpec(
            "fault_rate", "faults / trials", "fraction", "minimize", "constraint",
            UncertaintySpec("clopper_pearson"), bound=0.10,
        ),
    ),
    reference_point={"success_rate": 0.0, "throughput": 0.0},
)


def measured(successes, per_hour, faults):
    return {
        "success_rate": CountMeasurement(successes, 200),
        "throughput": ValueMeasurement(per_hour, per_hour - 1, per_hour + 1),
        "fault_rate": CountMeasurement(faults, 200),
    }


record = compute_objective_scores(
    objective_set,
    {
        "careful": measured(196, 10.0, 2),
        "quick": measured(120, 40.0, 6),
        "quick_v2": measured(116, 39.5, 6),
        "reckless": measured(200, 90.0, 60),
    },
)

for item in record.candidates:
    print(item.candidate_id, item.rank, item.violations)
print("first front:", record.fronts[0])
print("could be on it:", record.uncertainty.possible_front)
print("settled:", record.uncertainty.front_settled)
print("hypervolume:", round(record.hypervolume.value, 3))

assert ObjectiveScoreRecord.from_record(record.to_record()) == record
```

It prints:

```text
careful 0 ()
quick 0 ()
quick_v2 1 ()
reckless None ('fault_rate',)
first front: ('careful', 'quick')
could be on it: ('careful', 'quick', 'quick_v2')
settled: False
hypervolume: 27.8
```

`reckless` is best on both objectives but has too many faults, so it is not
ranked. `quick` beats `quick_v2` on the estimates, but the intervals do not rule
out the reverse, so the front is not settled.

## The record

`ObjectiveScoreRecord.to_record()` gives plain JSON values tagged
`tessera.objective_score.v1`, `version` 1. It holds the full objective set and
its digest, each candidate's estimates, feasibility and rank, the fronts, the
hypervolume, the uncertainty fields and a `digest`. That digest is the SHA-256 of
the canonical JSON of everything else in the record. The order in which
candidates were supplied has no effect. Pass `plan_digest` to record which locked
plan the set came from.

`crowding_distance` is null for a candidate at the edge of its front, where it is
infinite; `boundary` is then true.

`ObjectiveScoreRecord.from_record()` recomputes feasibility, ranks, flags and an
exact hypervolume from the recorded estimates, and refuses a record that does not
match. For a Monte Carlo hypervolume it checks only the settings.

Bad input raises `ObjectiveScoreRefused`, a `ValueError` with a `code`:
`objective_set_invalid`, `objective_measurement_invalid`,
`objective_record_invalid` or `score_kind_ambiguous`.

## Relation to the gate score

The existing gate score is unchanged: its terms, canonical bytes and digests are
the same as before. `select_score_kind(extension)` tells a caller which score a
plan extension asks for:

- `"objectives"` when it has an `objective_set` section;
- `"gate"` in every other case;
- a refusal (`score_kind_ambiguous`) when it has both `objective_set` and
  `scoring`, so adding objectives cannot switch off a gate.

A plan extension therefore has one kind of score. The check runs when a plan is
proposed, dry-run, previewed for lock and locked:

| Step | Answer when both sections are set |
|---|---|
| Create, or propose a new version | 400, code `score_kind_ambiguous` |
| `POST /experiments/validate` | `valid: false`, with the code in the extension's error message |
| Lock preview | `score_kind_ambiguous` in `blockers` |
| Lock | 409, code `score_kind_ambiguous` |

A null section counts as absent. The check reads the extension as you sent it,
before the module's own format does, so you get this code and not an unknown-key
error.

**`objective_set` alone is refused too, for now.** Core does not score a campaign
by its objectives yet. If a module's plan format accepts `objective_set` and such
a plan is locked, core refuses to admit a campaign under it, score it, open its
sealed holdout or build fold cuts for it. The code is
`plan_terms_not_enforced`; scoring a plan with no `scoring` section stops earlier,
with `scoring_terms_missing`. The Trading plan format does not accept
`objective_set` at all.

An objective score is a description, not a gate verdict, and it promotes nothing.

## Limitations

- **No campaign can use it yet.** Plans with an `objective_set` are refused, as
  described above, and no score is stored. If you call the library directly,
  fixing the set in advance is up to you.
- **The section is not validated at lock.** Core checks only whether
  `objective_set` is present. `ObjectiveSet.from_dict` checks what is in it.
- **Point-estimate ranks.** Read a rank together with the uncertainty fields.
- **Not a joint confidence statement.** Intervals are per candidate and per
  objective, with no correction for how many you compare. `robust_front` means
  robust within those intervals, not a stated probability.
- **Estimates are taken as given.** The record does not hold the raw outcomes, so
  it proves neither that a measurement took place nor that a `supplied` interval
  is right.
- **Tested on synthetic data only.**
- At most 32 specs and 2,000 candidates per record.
