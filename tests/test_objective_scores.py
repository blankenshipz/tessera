"""Neutral multi-objective scores: the locked set, constraints first, ranks and the record."""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import math
import random
import re
from pathlib import Path

import pytest

from tessera_control.objective_scores import (
    OBJECTIVE_MEASUREMENT_INVALID,
    OBJECTIVE_RECORD_INVALID,
    OBJECTIVE_SCORE_SCHEMA,
    OBJECTIVE_SET_INVALID,
    OBJECTIVE_SET_SCHEMA,
    SCORE_KIND_AMBIGUOUS,
    ClusterMeasurement,
    CountMeasurement,
    ObjectiveScoreRecord,
    ObjectiveScoreRefused,
    ObjectiveSet,
    ObjectiveSpec,
    PairedMeasurement,
    UncertaintySpec,
    ValueMeasurement,
    compute_objective_scores,
    select_score_kind,
)
from tessera_stats import (
    clopper_pearson_interval,
    cluster_bootstrap_interval,
    clustered_wilson_interval,
    hypervolume,
    paired_success_difference,
    wilson_interval,
)


def _section() -> dict:
    """A synthetic success-rate plan: success and throughput are separate axes."""
    return {
        "schema": OBJECTIVE_SET_SCHEMA,
        "confidence": 0.95,
        "reference_point": {"success_rate": 0.0, "throughput": 0.0},
        "seed": 11,
        "specs": [
            {
                "name": "success_rate",
                "metric": "completed trials / trials",
                "unit": "fraction",
                "direction": "maximize",
                "role": "objective",
                "uncertainty": {"method": "wilson", "min_samples": 50},
            },
            {
                "name": "throughput",
                "metric": "trials finished per hour",
                "unit": "1/h",
                "direction": "maximize",
                "role": "objective",
            },
            {
                "name": "fault_rate",
                "metric": "faults / trials",
                "unit": "fraction",
                "direction": "minimize",
                "role": "constraint",
                "bound": 0.1,
                "uncertainty": {"method": "clopper_pearson"},
            },
            {
                "name": "energy",
                "metric": "energy per trial",
                "unit": "kJ",
                "direction": "minimize",
                "role": "report_only",
            },
        ],
    }


def _row(successes, throughput, faults=0, trials=200, energy=1.0):
    return {
        "success_rate": CountMeasurement(successes, trials),
        "throughput": ValueMeasurement(throughput),
        "fault_rate": CountMeasurement(faults, trials),
        "energy": ValueMeasurement(energy),
    }


def _candidates() -> dict:
    return {
        "slow_reliable": _row(196, 10.0),
        "fast_unreliable": _row(120, 40.0),
        "balanced": _row(170, 25.0),
        "dominated": _row(110, 9.0),
        # Best on both objectives, but it breaks the constraint.
        "unsafe": _row(200, 100.0, faults=60),
    }


def _record(section=None, candidates=None, **kwargs) -> ObjectiveScoreRecord:
    objective_set = ObjectiveSet.from_dict(section or _section())
    return compute_objective_scores(objective_set, candidates or _candidates(), **kwargs)


def _simple_set(*directions, **kwargs) -> ObjectiveSet:
    """Objectives ``x0``, ``x1``, ... with supplied intervals."""
    return ObjectiveSet(
        tuple(
            ObjectiveSpec(f"x{i}", "m", "1", d, "objective", UncertaintySpec("supplied"))
            for i, d in enumerate(directions)
        ),
        **kwargs,
    )


def _around(*values, half=0.0):
    return {f"x{i}": ValueMeasurement(v, v - half, v + half) for i, v in enumerate(values)}


def _refused(code, action, match=None):
    with pytest.raises(ObjectiveScoreRefused, match=match) as caught:
        action()
    assert caught.value.code == code
    assert isinstance(caught.value, ValueError)


# --- the locked set -----------------------------------------------------------------------


def _spec(section, name):
    return next(spec for spec in section["specs"] if spec["name"] == name)


def _set_spec(name, key, value):
    def change(section):
        _spec(section, name)[key] = value

    return change


def _set_top(key, value):
    return lambda section: section.__setitem__(key, value)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (_set_top("surprise", 1), "unknown keys: 'surprise'"),
        (_set_top("schema", "other"), "schema must be"),
        (_set_top("specs", []), "at least one spec"),
        (_set_top("specs", {}), "specs must be a list"),
        (_set_top("confidence", 0.5), "confidence"),
        (_set_top("confidence", 95), "confidence"),
        (_set_top("seed", -1), "seed"),
        (_set_top("seed", True), "seed"),
        (_set_top("resamples", 1), "resamples"),
        (_set_top("hypervolume_samples", 10**9), "hypervolume_samples"),
        (_set_top("reference_point", {"success_rate": 0.0}), "missing: throughput"),
        (
            _set_top("reference_point", {"success_rate": 0, "throughput": 0, "energy": 0}),
            "unknown keys: 'energy'",
        ),
        (
            _set_top("reference_point", {"success_rate": 0, "throughput": math.nan}),
            "must be finite",
        ),
        (_set_top("reference_point", [["success_rate", 0], ["throughput", 0]]), "an object"),
        (_set_spec("throughput", "surprise", 1), "unknown keys"),
        (_set_spec("throughput", "name", "Bad Name"), "lowercase identifier"),
        (_set_spec("throughput", "name", "energy"), "unique"),
        (_set_spec("throughput", "metric", ""), "metric"),
        (_set_spec("throughput", "unit", " h"), "unit"),
        (_set_spec("throughput", "direction", "up"), "direction must be one of"),
        (_set_spec("throughput", "direction", ["maximize"]), "direction must be one of"),
        (_set_spec("throughput", "role", "goal"), "role must be one of"),
        (_set_spec("throughput", "fidelity_level", 3), "fidelity_level"),
        (_set_spec("throughput", "bound", 1.0), "only a constraint"),
        (_set_spec("throughput", "comparator", ">="), "only a constraint"),
        (_set_spec("throughput", "weight", 1.0), "every objective a weight, or none"),
        (_set_spec("throughput", "weight", 0.0), "must be positive"),
        (_set_spec("throughput", "weight", "1"), "must be a number"),
        (_set_spec("energy", "weight", 1.0), "only an objective takes a weight"),
        (_set_spec("fault_rate", "bound", None), "needs a bound"),
        (_set_spec("fault_rate", "bound", math.inf), "must be finite"),
        (_set_spec("fault_rate", "bound", 10**400), "must be finite"),
        (_set_spec("fault_rate", "bound", 10), "outside"),
        (_set_spec("fault_rate", "comparator", ">="), "needs comparator '<='"),
        (_set_spec("throughput", "uncertainty", "wilson"), "must be an object"),
        (_set_spec("throughput", "uncertainty", {}), "missing: method"),
        (_set_spec("throughput", "uncertainty", {"method": "wald"}), "method must be one of"),
        (_set_spec("throughput", "uncertainty", {"method": "none", "x": 1}), "unknown keys"),
        (
            _set_spec("throughput", "uncertainty", {"method": "none", "min_samples": 0}),
            "min_samples",
        ),
        (
            _set_spec("throughput", "uncertainty", {"method": "clustered_wilson"}),
            "needs cluster_by",
        ),
        (
            _set_spec("throughput", "uncertainty", {"method": "wilson", "cluster_by": ["site"]}),
            "would ignore cluster_by",
        ),
        (
            _set_spec(
                "throughput",
                "uncertainty",
                {"method": "clustered_wilson", "cluster_by": ["site", "site"]},
            ),
            "repeats a key",
        ),
        (
            _set_spec("throughput", "uncertainty", {"method": "none", "min_clusters": 2}),
            "min_clusters needs cluster_by",
        ),
    ],
)
def test_a_bad_objective_set_is_refused(change, match):
    section = _section()
    change(section)
    _refused(OBJECTIVE_SET_INVALID, lambda: ObjectiveSet.from_dict(section), match)


@pytest.mark.parametrize("key", ["name", "metric", "unit", "direction", "role"])
def test_a_spec_needs_every_required_key(key):
    section = _section()
    del section["specs"][0][key]
    _refused(OBJECTIVE_SET_INVALID, lambda: ObjectiveSet.from_dict(section), f"missing: {key}")


def test_a_seed_is_required_only_when_something_is_sampled():
    _simple_set("maximize", reference_point={"x0": 0.0})
    four = ("maximize",) * 4
    _simple_set(*four)
    reference = {f"x{i}": 0.0 for i in range(4)}
    _refused(OBJECTIVE_SET_INVALID, lambda: _simple_set(*four, reference_point=reference), "seed")
    _simple_set(*four, reference_point=reference, seed=0)
    bootstrap = UncertaintySpec("cluster_bootstrap", ("site",))
    spec = ObjectiveSpec("x", "m", "fraction", "maximize", "objective", bootstrap)
    _refused(OBJECTIVE_SET_INVALID, lambda: ObjectiveSet((spec,)), "seed")


def test_the_digest_is_the_sha256_of_canonical_json():
    objective_set = ObjectiveSet.from_dict(_section())
    expected = json.dumps(
        objective_set.as_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()
    assert objective_set.canonical_bytes() == expected
    assert objective_set.digest == hashlib.sha256(expected).hexdigest()
    assert ObjectiveSet.from_dict(json.loads(expected)) == objective_set
    # Pinned: an accidental change of the canonical form would orphan every stored digest.
    assert (
        objective_set.digest == "e9cc2b6ac06e99a7f46428521e4a7911e28f2629e9ddd55d462f4aaf52bf41db"
    )


def test_the_digest_ignores_presentation():
    def reverse(value):
        if isinstance(value, dict):
            return {key: reverse(value[key]) for key in reversed(value)}
        return value

    section = _section()
    base = ObjectiveSet.from_dict(section).digest
    shuffled = reverse(section)
    shuffled["specs"] = [reverse(spec) for spec in reversed(section["specs"])]
    assert ObjectiveSet.from_dict(shuffled).digest == base

    explicit = _section()
    explicit |= {"resamples": 2_000, "hypervolume_samples": 20_000}
    explicit["reference_point"] = {"success_rate": 0, "throughput": -0.0}
    _spec(explicit, "fault_rate")["comparator"] = "<="
    _spec(explicit, "energy")["uncertainty"] = {"method": "none", "cluster_by": []}
    assert ObjectiveSet.from_dict(explicit).digest == base


def _weigh(success, throughput):
    def change(section):
        _spec(section, "success_rate")["weight"] = success
        _spec(section, "throughput")["weight"] = throughput

    return change


def test_every_locked_choice_changes_the_digest():
    changes = [
        lambda section: None,
        _weigh(1.0, 1.0),
        _weigh(1.0, 2.0),
        _set_spec("fault_rate", "bound", 0.2),
        _set_spec("energy", "direction", "maximize"),
        _set_spec("energy", "role", "objective"),
        _set_spec("energy", "unit", "J"),
        _set_spec("energy", "metric", "peak energy"),
        _set_spec("energy", "fidelity_level", "bench"),
        _set_spec("success_rate", "uncertainty", {"method": "wilson", "min_samples": 51}),
        _set_spec("success_rate", "uncertainty", {"method": "clopper_pearson", "min_samples": 50}),
        _set_top("reference_point", {"success_rate": 0.1, "throughput": 0.0}),
        _set_top("reference_point", None),
        _set_top("seed", 12),
        _set_top("confidence", 0.9),
        _set_top("resamples", 3_000),
        _set_top("hypervolume_samples", 30_000),
    ]
    digests = []
    for change in changes:
        section = _section()
        change(section)
        if _spec(section, "energy")["role"] == "objective":
            section["reference_point"]["energy"] = 5.0
        digests.append(ObjectiveSet.from_dict(section).digest)
    assert len(set(digests)) == len(changes)


# --- scoring ------------------------------------------------------------------------------


def test_success_and_throughput_are_separate_axes():
    record = _record()
    ranks = {item.candidate_id: item.rank for item in record.candidates}
    assert ranks == {
        "balanced": 0,
        "dominated": 1,
        "fast_unreliable": 0,
        "slow_reliable": 0,
        "unsafe": None,
    }
    # The two extremes are unbounded; the tie between them is broken by identifier.
    assert record.fronts == (("fast_unreliable", "slow_reliable", "balanced"), ("dominated",))
    assert record.order == ("fast_unreliable", "slow_reliable", "balanced", "dominated")
    assert record.candidate("slow_reliable").boundary
    balanced = record.candidate("balanced")
    assert not balanced.boundary
    assert balanced.crowding_distance == pytest.approx(2.0)


def test_an_infeasible_candidate_is_never_ranked_however_good_it_is():
    record = _record()
    unsafe = record.candidate("unsafe")
    assert not unsafe.feasible
    assert unsafe.violations == ("fault_rate",)
    assert (unsafe.rank, unsafe.crowding_distance, unsafe.scalarized) == (None, None, None)
    assert "unsafe" not in record.order
    assert "unsafe" not in record.uncertainty.possible_front
    # It changes nothing for the others, the hypervolume included.
    without = _candidates()
    del without["unsafe"]
    other = _record(candidates=without)
    assert (other.fronts, other.hypervolume) == (record.fronts, record.hypervolume)


def test_a_value_on_the_bound_is_feasible():
    record = _record(candidates={"edge": _row(150, 1.0, faults=20)})
    assert record.candidate("edge").feasible
    assert record.candidate("edge").uncertain_constraints == ("fault_rate",)


def test_no_feasible_candidate_gives_an_empty_front():
    record = _record(candidates={"unsafe": _row(200, 100.0, faults=60)})
    assert record.fronts == ()
    assert record.hypervolume.value == 0.0
    assert ObjectiveScoreRecord.from_record(record.to_record()) == record


def test_a_small_sample_gets_no_rank_but_is_not_called_infeasible():
    record = _record(candidates=_candidates() | {"lucky": _row(20, 90.0, trials=20)})
    lucky = record.candidate("lucky")
    assert lucky.feasible
    assert lucky.insufficient == ("success_rate",)
    assert lucky.rank is None
    assert record.fronts == _record().fronts
    assert not record.uncertainty.front_settled


def test_a_small_sample_of_a_report_only_value_is_only_noted():
    section = _section()
    _spec(section, "energy")["uncertainty"] = {"method": "none", "min_samples": 5}
    row = _row(150, 5.0) | {"energy": ValueMeasurement(1.0, samples=2)}
    item = _record(section, {"a": row}).candidate("a")
    assert (item.insufficient, item.rank) == (("energy",), 0)


def test_report_only_values_do_not_affect_ranks():
    costly = {name: row | {"energy": ValueMeasurement(1e9)} for name, row in _candidates().items()}
    assert _record(candidates=costly).fronts == _record().fronts


def test_weights_add_a_scalarized_value_and_never_change_a_rank():
    section = _section()
    _weigh(100.0, 1.0)(section)
    weighted, plain = _record(section), _record()
    assert weighted.fronts == plain.fronts
    assert weighted.candidate("balanced").scalarized == pytest.approx(85.0 + 25.0)
    assert plain.candidate("balanced").scalarized is None

    specs = (
        ObjectiveSpec("gain", "m", "1", "maximize", "objective", weight=2.0),
        ObjectiveSpec("cost", "m", "1", "minimize", "objective", weight=3.0),
    )
    row = {"gain": ValueMeasurement(5.0), "cost": ValueMeasurement(1.0)}
    record = compute_objective_scores(ObjectiveSet(specs), {"a": row})
    assert record.candidate("a").scalarized == 7.0


def test_hypervolume_is_that_of_the_feasible_first_front():
    record = _record()
    assert record.hypervolume.method == "exact"
    assert record.hypervolume.standard_error == 0.0
    assert record.hypervolume.contributing_points == 3
    # Staircase: 40 wide at 0.6, 25 wide up to 0.85, 10 wide up to 0.98.
    assert record.hypervolume.value == pytest.approx(40 * 0.6 + 25 * 0.25 + 10 * 0.13)

    section = _section()
    del section["reference_point"]
    assert _record(section).hypervolume is None


def test_hypervolume_above_three_objectives_records_its_seed_and_error():
    objective_set = _simple_set(
        *("maximize",) * 4,
        reference_point={f"x{i}": 0.0 for i in range(4)},
        seed=5,
        hypervolume_samples=500,
    )
    rows = {"a": (1, 2, 3, 4), "b": (4, 3, 2, 1), "c": (2, 2, 2, 2)}
    record = compute_objective_scores(objective_set, {k: _around(*v) for k, v in rows.items()})
    expected = hypervolume(list(rows.values()), [0] * 4, ("maximize",) * 4, samples=500, seed=5)
    assert record.hypervolume == expected
    assert (expected.method, expected.seed, expected.samples) == ("monte_carlo", 5, 500)
    assert expected.standard_error > 0.0
    assert ObjectiveScoreRecord.from_record(record.to_record()) == record


def test_each_method_uses_the_matching_interval_function():
    clusters = ((9, 5, 7), (10, 10, 10))
    first, second = [1, 1, 1, 0, 1, 0], [0, 1, 0, 0, 1, 1]
    cases = {
        "wilson": (CountMeasurement(21, 30), wilson_interval(21, 30, confidence=0.9)),
        "clopper_pearson": (
            CountMeasurement(21, 30),
            clopper_pearson_interval(21, 30, confidence=0.9),
        ),
        "cluster_bootstrap": (
            ClusterMeasurement(*clusters),
            cluster_bootstrap_interval(*clusters, seed=3, confidence=0.9, resamples=200),
        ),
        "clustered_wilson": (
            ClusterMeasurement(*clusters),
            clustered_wilson_interval(*clusters, confidence=0.9),
        ),
        "paired_difference": (
            PairedMeasurement(first, second),
            paired_success_difference(first, second, confidence=0.9),
        ),
    }
    specs = tuple(
        ObjectiveSpec(
            method,
            "m",
            "fraction",
            "maximize",
            "objective",
            UncertaintySpec(method, ("site",) if method.startswith("cluster") else ()),
        )
        for method in cases
    )
    objective_set = ObjectiveSet(specs, confidence=0.9, seed=3, resamples=200)
    record = compute_objective_scores(
        objective_set, {"a": {method: measured for method, (measured, _) in cases.items()}}
    )
    for method, (_, expected) in cases.items():
        got = record.candidate("a").estimate(method)
        assert (got.value, got.lower, got.upper, got.samples, got.clusters) == (
            expected.estimate,
            expected.lower,
            expected.upper,
            expected.trials,
            getattr(expected, "clusters", None),
        )
    assert ObjectiveScoreRecord.from_record(record.to_record()) == record


def test_too_few_clusters_is_an_insufficient_sample():
    rule = UncertaintySpec("clustered_wilson", ("site",), min_clusters=3)
    spec = ObjectiveSpec("x", "m", "fraction", "maximize", "objective", rule)
    record = compute_objective_scores(
        ObjectiveSet((spec,)),
        {
            "two": {"x": ClusterMeasurement((50, 50), (50, 50))},
            "three": {"x": ClusterMeasurement((5, 6, 7), (10, 10, 10))},
        },
    )
    assert record.candidate("two").insufficient == ("x",)
    assert record.order == ("three",)


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        ({"extra": ValueMeasurement(1.0)}, "unknown keys: 'extra'"),
        ({"throughput": 12.0}, "takes a ValueMeasurement, got float"),
        ({"success_rate": ValueMeasurement(0.9)}, "takes a CountMeasurement"),
        ({"success_rate": CountMeasurement(5, 4)}, "success_rate: successes must be"),
        ({"success_rate": CountMeasurement(5.0, 10)}, "must be integers"),
        ({"throughput": ValueMeasurement(math.nan)}, "must be finite"),
        ({"throughput": ValueMeasurement(None)}, "must be a number"),
        ({"throughput": ValueMeasurement(1.0, 0.5, 1.5)}, "an interval is not accepted"),
        ({"throughput": ValueMeasurement(1.0, samples=0)}, "samples"),
        ({"throughput": ValueMeasurement(1.0, clusters=2)}, "declares no cluster_by"),
        ({"throughput": ValueMeasurement(1.0, fidelity_level="bench")}, "fidelity level"),
    ],
)
def test_a_bad_measurement_is_refused(changes, match):
    row = _row(150, 5.0) | changes
    _refused(OBJECTIVE_MEASUREMENT_INVALID, lambda: _record(candidates={"a": row}), match)


def test_missing_measurements_and_bad_candidate_maps_are_refused():
    objective_set = ObjectiveSet.from_dict(_section())
    row = _row(150, 5.0)
    del row["energy"]
    for candidates, match in [
        ({"a": row}, "missing: energy"),
        ({}, "candidates are needed"),
        ([], "must map identifiers"),
        ({"": _row(1, 1.0)}, "candidate id"),
        ({1: _row(1, 1.0)}, "candidate id"),
    ]:
        _refused(
            OBJECTIVE_MEASUREMENT_INVALID,
            lambda candidates=candidates: compute_objective_scores(objective_set, candidates),
            match,
        )


@pytest.mark.parametrize(
    "measured",
    [
        ValueMeasurement(1.0),
        ValueMeasurement(1.0, lower=0.5),
        ValueMeasurement(1.0, 1.1, 1.5),
        ValueMeasurement(1.0, 1.5, 0.5),
    ],
)
def test_a_supplied_interval_must_be_whole_and_hold_the_value(measured):
    _refused(
        OBJECTIVE_MEASUREMENT_INVALID,
        lambda: compute_objective_scores(_simple_set("maximize"), {"a": {"x0": measured}}),
    )


def test_a_measurement_must_come_from_the_locked_fidelity_level():
    spec = ObjectiveSpec("x", "m", "1", "maximize", "objective", fidelity_level="bench")
    objective_set = ObjectiveSet((spec,))
    good = {"a": {"x": ValueMeasurement(1.0, fidelity_level="bench")}}
    assert compute_objective_scores(objective_set, good).order == ("a",)
    bad = {"a": {"x": ValueMeasurement(1.0)}}
    _refused(
        OBJECTIVE_MEASUREMENT_INVALID,
        lambda: compute_objective_scores(objective_set, bad),
        "'bench'",
    )


# --- uncertainty --------------------------------------------------------------------------


def test_close_front_members_are_flagged():
    objective_set = _simple_set("maximize", "maximize")
    rows = {"a": _around(1.0, 1.1, half=0.2), "b": _around(1.1, 1.0, half=0.2)}
    flags = compute_objective_scores(objective_set, rows).uncertainty
    assert flags.overlapping_front == ("a", "b")
    assert flags.robust_front == ()
    assert flags.possible_front == ("a", "b")
    assert flags.assumed_exact == ()
    assert not flags.front_settled


def test_a_dominated_candidate_may_still_belong_on_the_front():
    objective_set = _simple_set("maximize", "minimize")
    rows = {"best": _around(2.0, 1.0, half=0.3), "near": _around(1.9, 1.1, half=0.3)}
    record = compute_objective_scores(objective_set, rows)
    assert record.fronts == (("best",), ("near",))
    assert record.uncertainty.possible_front == ("best", "near")
    assert record.uncertainty.robust_front == ()
    assert record.uncertainty.overlapping_front == ()


def test_a_well_separated_front_is_settled():
    objective_set = _simple_set("maximize", "minimize")
    rows = {
        "a": _around(10.0, 10.0, half=0.1),
        "b": _around(1.0, 1.0, half=0.1),
        "worse": _around(1.0, 20.0, half=0.1),
    }
    flags = compute_objective_scores(objective_set, rows).uncertainty
    assert flags.robust_front == flags.possible_front == ("a", "b")
    assert flags.overlapping_front == ()
    assert flags.front_settled


def test_the_flags_agree_with_every_corner_of_the_intervals():
    """Brute force: front membership over all corner choices, against the closed form."""
    rng = random.Random(4)
    objective_set = _simple_set("maximize", "minimize")
    for _ in range(40):
        rows = {
            name: {
                f"x{j}": ValueMeasurement(v, v - rng.randint(0, 2), v + rng.randint(0, 2))
                for j, v in enumerate((rng.randint(0, 5), rng.randint(0, 5)))
            }
            for name in "abc"
        }
        corners = [
            itertools.product(*((m.lower, m.upper) for m in row.values())) for row in rows.values()
        ]
        seen = []
        for choice in itertools.product(*corners):
            gains = [(x, -y) for x, y in choice]
            seen.append(
                {
                    name
                    for name, g in zip("abc", gains, strict=True)
                    if not any(h != g and h[0] >= g[0] and h[1] >= g[1] for h in gains)
                }
            )
        flags = compute_objective_scores(objective_set, rows).uncertainty
        assert set(flags.robust_front) == set.intersection(*seen)
        assert set(flags.possible_front) == set.union(*seen)


def test_values_without_a_usable_interval_are_named():
    assert _record().uncertainty.assumed_exact == ("throughput",)
    assert not _record().uncertainty.front_settled
    # Identical clusters make the bootstrap interval collapse, which is not certainty.
    rule = UncertaintySpec("cluster_bootstrap", ("site",))
    spec = ObjectiveSpec("x", "m", "fraction", "maximize", "objective", rule)
    record = compute_objective_scores(
        ObjectiveSet((spec,), seed=1), {"a": {"x": ClusterMeasurement((5, 5), (10, 10))}}
    )
    assert record.candidate("a").estimate("x").lower == 0.5
    assert record.uncertainty.assumed_exact == ("x",)
    assert not record.uncertainty.front_settled


def test_a_constraint_interval_across_the_bound_is_flagged():
    record = _record(candidates={"pass": _row(150, 5.0, faults=16), "fail": _row(150, 5.0, 24)})
    assert record.candidate("pass").feasible
    assert not record.candidate("fail").feasible
    for item in record.candidates:
        assert item.uncertain_constraints == ("fault_rate",)
    assert _record().candidate("balanced").uncertain_constraints == ()


# --- the record ---------------------------------------------------------------------------


def test_the_record_round_trips_through_json():
    record = _record(plan_digest="ab" * 32)
    stored = json.loads(json.dumps(record.to_record(), allow_nan=False))
    assert stored["schema"] == OBJECTIVE_SCORE_SCHEMA
    assert stored["version"] == 1
    assert stored["objective_set_digest"] == record.objective_set.digest
    back = ObjectiveScoreRecord.from_record(stored)
    assert back == record
    assert back.canonical_bytes() == record.canonical_bytes()


def test_the_record_digest_covers_everything_but_itself():
    record = _record()
    stored = record.to_record()
    digest = stored.pop("digest")
    body = json.dumps(stored, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    assert record.canonical_bytes() == body
    assert record.digest == digest == hashlib.sha256(body).hexdigest()
    assert _record(plan_digest="ab" * 32).digest != digest


def test_the_record_does_not_depend_on_input_order():
    base = _record().canonical_bytes()
    rng = random.Random(0)
    # Equal candidates too, whose tie only the identifier can break.
    tied = _candidates() | {"balanced_copy": _row(170, 25.0)}
    tied_base = _record(candidates=tied).canonical_bytes()
    for _ in range(5):
        section = _section()
        rng.shuffle(section["specs"])
        for candidates, expected in ((_candidates(), base), (tied, tied_base)):
            items = list(candidates.items())
            rng.shuffle(items)
            shuffled = {name: dict(reversed(row.items())) for name, row in items}
            assert _record(section, shuffled).canonical_bytes() == expected


def _tampered(change):
    stored = _record().to_record()
    change(stored)
    return stored


def _resign(stored):
    """Give a changed record a digest that matches it."""
    body = {key: value for key, value in stored.items() if key != "digest"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    stored["digest"] = hashlib.sha256(encoded).hexdigest()


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.update(surprise=1),
        lambda r: r.pop("fronts"),
        lambda r: r.update(schema="other"),
        lambda r: r.update(version=2),
        lambda r: r.update(version=True),
        lambda r: r.update(objective_set_digest="0" * 64),
        lambda r: r.update(plan_digest="nope"),
        lambda r: r.update(candidates={}),
        lambda r: r["candidates"].append(copy.deepcopy(r["candidates"][0])),
        lambda r: r["candidates"].reverse(),
        lambda r: r["candidates"][-1].update(feasible=True, violations=[], rank=0),
        lambda r: r["candidates"][0].update(rank=1),
        lambda r: r["candidates"][0].update(crowding_distance=math.nan),
        lambda r: r["candidates"][0]["estimates"].pop("energy"),
        lambda r: r["candidates"][0]["estimates"]["throughput"].update(value=1000.0),
        lambda r: r["candidates"][0]["estimates"]["success_rate"].update(lower=None),
        lambda r: r["candidates"][0]["estimates"]["success_rate"].update(upper=1.5),
        lambda r: r["candidates"][0]["estimates"]["success_rate"].update(samples=None),
        lambda r: r["fronts"][0].reverse(),
        lambda r: r["hypervolume"].update(value=1e6),
        lambda r: r["uncertainty"].update(front_settled=True),
    ],
)
def test_a_record_that_contradicts_itself_is_refused(change):
    stored = _tampered(change)
    _resign(stored)
    _refused(OBJECTIVE_RECORD_INVALID, lambda: ObjectiveScoreRecord.from_record(stored))


def test_a_record_with_a_wrong_digest_or_set_is_refused():
    stored = _tampered(lambda r: r.update(digest="0" * 64))
    _refused(OBJECTIVE_RECORD_INVALID, lambda: ObjectiveScoreRecord.from_record(stored), "digest")
    stored = _tampered(lambda r: r["objective_set"].update(confidence=2.0))
    _refused(OBJECTIVE_SET_INVALID, lambda: ObjectiveScoreRecord.from_record(stored))
    _refused(OBJECTIVE_RECORD_INVALID, lambda: ObjectiveScoreRecord.from_record(None))


# --- dispatch -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extension",
    [None, {}, [], "objective_set", {"scoring": {"bps_per_turn": 1.0}}, {"objective_set": None}],
)
def test_without_an_objective_set_the_existing_path_is_selected(extension):
    assert select_score_kind(extension) == "gate"


def test_an_objective_set_section_selects_objectives():
    assert select_score_kind({"objective_set": _section()}) == "objectives"
    # A malformed section is still an objective set, so reading it is what refuses it.
    assert select_score_kind({"objective_set": {}}) == "objectives"


def test_an_objective_set_cannot_switch_off_a_gate():
    both = {"objective_set": _section(), "scoring": {"bps_per_turn": 1.0}}
    _refused(SCORE_KIND_AMBIGUOUS, lambda: select_score_kind(both))


def test_the_example_in_the_guide_runs_and_prints_what_it_says(capsys):
    guide = Path(__file__).parents[1] / "docs" / "multi-objective-scoring.md"
    text = guide.read_text(encoding="utf-8")
    code = re.search(r"```python\n(.*?)```", text, re.DOTALL)[1]
    expected = re.search(r"```text\n(.*?)```", text, re.DOTALL)[1]
    exec(compile(code, str(guide), "exec"), {})
    assert capsys.readouterr().out == expected
