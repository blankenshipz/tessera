"""Neutral multi-objective scores: hard constraints first, then Pareto rank.

An :class:`ObjectiveSet` is fixed before any candidate is measured. It names what is measured,
in which unit, which direction is better, the hard limits, how uncertainty is estimated, and
optionally a reference point and weights. Its digest is the SHA-256 of its canonical JSON, so
changing any of those makes a different set.

:func:`compute_objective_scores` turns measurements into an :class:`ObjectiveScoreRecord`:

1. Every measurement becomes an estimate, with the interval method its spec locks.
2. A candidate that breaks a constraint, or has too small a sample, gets no rank.
3. The others are ranked by Pareto dominance of their point estimates.
4. The hypervolume of the first front is computed when a reference point is locked.
5. The record says how far the front depends on treating those estimates as exact.

Weights only produce an extra ``scalarized`` value. They never change a rank.

This module sits beside the existing gate score and does not touch it. :func:`select_score_kind`
answers ``"gate"`` for every plan extension without an ``objective_set`` section; experiment
validation calls it, so a plan with both kinds of score is neither proposed nor locked. Nothing
scores a campaign from an ``objective_set`` yet, so ``plan_enforcement`` refuses a locked plan that
sets one. Records are plain JSON values; nothing here stores them.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from tessera_stats.binomial import (
    clopper_pearson_interval,
    cluster_bootstrap_interval,
    clustered_wilson_interval,
    paired_success_difference,
    wilson_interval,
)
from tessera_stats.pareto import (
    Comparator,
    ConstraintSpec,
    Direction,
    HypervolumeResult,
    constraint_violations,
    hypervolume,
    rank_candidates,
)

Role = Literal["objective", "constraint", "report_only"]
IntervalMethod = Literal[
    "none",
    "supplied",
    "wilson",
    "clopper_pearson",
    "cluster_bootstrap",
    "clustered_wilson",
    "paired_difference",
]
ScoreKind = Literal["gate", "objectives"]

OBJECTIVE_SET_SCHEMA = "tessera.objective_set.v1"
OBJECTIVE_SCORE_SCHEMA = "tessera.objective_score.v1"
OBJECTIVE_SCORE_VERSION = 1

# The plan extension keys that select a kind of score.
OBJECTIVE_SET_KEY = "objective_set"
GATE_SCORING_KEY = "scoring"

OBJECTIVE_SET_INVALID = "objective_set_invalid"
OBJECTIVE_MEASUREMENT_INVALID = "objective_measurement_invalid"
OBJECTIVE_RECORD_INVALID = "objective_record_invalid"
SCORE_KIND_AMBIGUOUS = "score_kind_ambiguous"

DIRECTIONS = ("minimize", "maximize")
ROLES = ("objective", "constraint", "report_only")
_COUNT_METHODS = ("wilson", "clopper_pearson")
_CLUSTER_METHODS = ("cluster_bootstrap", "clustered_wilson")
INTERVAL_METHODS = (
    "none",
    "supplied",
    *_COUNT_METHODS,
    *_CLUSTER_METHODS,
    "paired_difference",
)
# The values a method can produce. A bound outside them is a unit mistake, such as a percentage.
_METHOD_RANGE = {
    **dict.fromkeys(_COUNT_METHODS + _CLUSTER_METHODS, (0.0, 1.0)),
    "paired_difference": (-1.0, 1.0),
}
_COMPARATOR: dict[str, Comparator] = {"minimize": "<=", "maximize": ">="}

MAX_SPECS = 32
MAX_CANDIDATES = 2_000
MAX_RESAMPLES = 1_000_000
MAX_TEXT = 200
# Above this many objectives the hypervolume is a seeded Monte Carlo estimate.
MAX_EXACT_OBJECTIVES = 3

_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,63}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class ObjectiveScoreRefused(ValueError):  # noqa: N818 - condition name
    """An objective set, measurement or record that cannot be scored as given."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def _canonical(value: Any) -> bytes:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return encoded.encode("utf-8")


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _number(value: Any, label: str, code: str) -> float:
    """A finite float. ``-0.0`` becomes ``0.0``, so equal numbers have equal bytes."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ObjectiveScoreRefused(code, f"{label} must be a number, got {value!r}")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise ObjectiveScoreRefused(code, f"{label} must be finite")
    return number + 0.0


def _integer(value: Any, label: str, code: str, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ObjectiveScoreRefused(
            code, f"{label} must be an integer of at least {minimum}, got {value!r}"
        )
    if maximum is not None and value > maximum:
        raise ObjectiveScoreRefused(code, f"{label} must be at most {maximum}, got {value}")
    return value


def _text(value: Any, label: str, code: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or len(value) > MAX_TEXT
        or not value.isprintable()
    ):
        raise ObjectiveScoreRefused(
            code,
            f"{label} must be 1 to {MAX_TEXT} printable characters without surrounding spaces, "
            f"got {value!r}",
        )
    return value


def _identifier(value: Any, label: str, code: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ObjectiveScoreRefused(
            code,
            f"{label} must be a lowercase identifier (letters, digits, underscores), got {value!r}",
        )
    return value


def _choice(value: Any, label: str, code: str, allowed: tuple[str, ...]) -> None:
    if not isinstance(value, str) or value not in allowed:
        raise ObjectiveScoreRefused(
            code, f"{label} must be one of {', '.join(allowed)}, got {value!r}"
        )


def _object(
    value: Any, label: str, code: str, required: Iterable[str], optional: Iterable[str] = ()
) -> dict[str, Any]:
    """A plain copy of an object with every ``required`` key and no unknown one."""
    if not isinstance(value, Mapping):
        raise ObjectiveScoreRefused(code, f"{label} must be an object")
    required = set(required)
    unknown = [key for key in value if key not in required and key not in set(optional)]
    if unknown:
        names = ", ".join(sorted(repr(key) for key in unknown))
        raise ObjectiveScoreRefused(code, f"{label} has unknown keys: {names}")
    missing = sorted(required - set(value))
    if missing:
        raise ObjectiveScoreRefused(code, f"{label} is missing: {', '.join(missing)}")
    return dict(value)


def _array(value: Any, label: str, code: str) -> list[Any]:
    if not isinstance(value, list | tuple):
        raise ObjectiveScoreRefused(code, f"{label} must be a list")
    return list(value)


@dataclass(frozen=True)
class UncertaintySpec:
    """How the interval of one metric is made, and the smallest sample that counts.

    ``"none"`` records a bare value. ``"supplied"`` takes an interval the caller computed at the
    set's confidence level. The other methods are computed here from trial outcomes.
    ``cluster_by`` names what the clusters are; the clustered methods need it.
    """

    method: IntervalMethod = "none"
    cluster_by: tuple[str, ...] = ()
    min_samples: int | None = None
    min_clusters: int | None = None

    def __post_init__(self) -> None:
        code = OBJECTIVE_SET_INVALID
        _choice(self.method, "uncertainty.method", code, INTERVAL_METHODS)
        keys = [
            _identifier(key, "uncertainty.cluster_by entry", code)
            for key in _array(self.cluster_by, "uncertainty.cluster_by", code)
        ]
        if len(set(keys)) != len(keys):
            raise ObjectiveScoreRefused(code, "uncertainty.cluster_by repeats a key")
        object.__setattr__(self, "cluster_by", tuple(sorted(keys)))
        if self.method in _CLUSTER_METHODS and not keys:
            raise ObjectiveScoreRefused(code, f"method {self.method!r} needs cluster_by")
        if keys and self.method not in (*_CLUSTER_METHODS, "supplied"):
            raise ObjectiveScoreRefused(code, f"method {self.method!r} would ignore cluster_by")
        if self.min_samples is not None:
            _integer(self.min_samples, "uncertainty.min_samples", code, 1)
        if self.min_clusters is not None:
            _integer(self.min_clusters, "uncertainty.min_clusters", code, 1)
            if not keys:
                raise ObjectiveScoreRefused(code, "uncertainty.min_clusters needs cluster_by")

    @classmethod
    def from_dict(cls, value: Any) -> UncertaintySpec:
        optional = ("cluster_by", "min_samples", "min_clusters")
        return cls(**_object(value, "uncertainty", OBJECTIVE_SET_INVALID, ("method",), optional))

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"method": self.method}
        if self.cluster_by:
            out["cluster_by"] = list(self.cluster_by)
        if self.min_samples is not None:
            out["min_samples"] = self.min_samples
        if self.min_clusters is not None:
            out["min_clusters"] = self.min_clusters
        return out


@dataclass(frozen=True)
class ObjectiveSpec:
    """One measured quantity and the part it plays.

    - ``objective``: ranked. It may carry a ``weight`` for the scalarized value.
    - ``constraint``: a hard limit. It needs a ``bound``. ``comparator`` follows from the
      direction (``minimize`` is ``<=``, ``maximize`` is ``>=``) and may be stated, but not
      contradicted. A value exactly on the bound passes.
    - ``report_only``: recorded, and has no effect on feasibility or rank.

    ``fidelity_level`` names the level of evidence that counts; a measurement must declare it.
    """

    name: str
    metric: str
    unit: str
    direction: Direction
    role: Role
    uncertainty: UncertaintySpec = field(default_factory=UncertaintySpec)
    fidelity_level: str | None = None
    bound: float | None = None
    comparator: Comparator | None = None
    weight: float | None = None

    def __post_init__(self) -> None:
        code = OBJECTIVE_SET_INVALID
        _identifier(self.name, "name", code)
        _text(self.metric, f"{self.name}.metric", code)
        _text(self.unit, f"{self.name}.unit", code)
        _choice(self.direction, f"{self.name}.direction", code, DIRECTIONS)
        _choice(self.role, f"{self.name}.role", code, ROLES)
        if not isinstance(self.uncertainty, UncertaintySpec):
            raise ObjectiveScoreRefused(code, f"{self.name}.uncertainty must be an UncertaintySpec")
        if self.fidelity_level is not None:
            _identifier(self.fidelity_level, f"{self.name}.fidelity_level", code)
        if self.role == "constraint":
            self._check_limit()
        elif self.bound is not None or self.comparator is not None:
            raise ObjectiveScoreRefused(
                code, f"{self.name}: only a constraint takes a bound or comparator"
            )
        if self.weight is not None:
            if self.role != "objective":
                raise ObjectiveScoreRefused(code, f"{self.name}: only an objective takes a weight")
            weight = _number(self.weight, f"{self.name}.weight", code)
            if weight <= 0.0:
                raise ObjectiveScoreRefused(code, f"{self.name}.weight must be positive")
            object.__setattr__(self, "weight", weight)

    def _check_limit(self) -> None:
        code = OBJECTIVE_SET_INVALID
        if self.bound is None:
            raise ObjectiveScoreRefused(code, f"{self.name}: a constraint needs a bound")
        bound = _number(self.bound, f"{self.name}.bound", code)
        low, high = _METHOD_RANGE.get(self.uncertainty.method, (-math.inf, math.inf))
        if not low <= bound <= high:
            raise ObjectiveScoreRefused(
                code,
                f"{self.name}.bound {bound} is outside [{low}, {high}], the range of "
                f"{self.uncertainty.method!r} estimates",
            )
        expected = _COMPARATOR[self.direction]
        if self.comparator is not None and self.comparator != expected:
            raise ObjectiveScoreRefused(
                code,
                f"{self.name}: direction {self.direction!r} needs comparator {expected!r}, "
                f"got {self.comparator!r}",
            )
        object.__setattr__(self, "bound", bound)
        object.__setattr__(self, "comparator", expected)

    @classmethod
    def from_dict(cls, value: Any) -> ObjectiveSpec:
        fields = _object(
            value,
            "an objective spec",
            OBJECTIVE_SET_INVALID,
            ("name", "metric", "unit", "direction", "role"),
            ("uncertainty", "fidelity_level", "bound", "comparator", "weight"),
        )
        if "uncertainty" in fields:
            fields["uncertainty"] = UncertaintySpec.from_dict(fields["uncertainty"])
        return cls(**fields)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "metric": self.metric,
            "unit": self.unit,
            "direction": self.direction,
            "role": self.role,
            "uncertainty": self.uncertainty.as_dict(),
        }
        for key in ("fidelity_level", "bound", "comparator", "weight"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        return out

    def limit(self) -> ConstraintSpec:
        """This constraint in the form ``tessera_stats.pareto`` applies."""
        if self.bound is None or self.comparator is None:
            raise ObjectiveScoreRefused(OBJECTIVE_SET_INVALID, f"{self.name} is not a constraint")
        return ConstraintSpec(self.name, self.comparator, self.bound)


@dataclass(frozen=True)
class ObjectiveSet:
    """The locked definition of a multi-objective score.

    ``specs`` are kept sorted by name, because their order means nothing. ``reference_point``
    has one value per objective, in that objective's unit; without it no hypervolume is computed.
    ``seed`` drives the cluster bootstrap and the Monte Carlo hypervolume, and is required when
    either is used. Either every objective has a weight or none has.
    """

    specs: tuple[ObjectiveSpec, ...]
    confidence: float = 0.95
    # Given as a mapping or as pairs; kept as pairs sorted by name.
    reference_point: Mapping[str, float] | tuple[tuple[str, float], ...] | None = None
    seed: int | None = None
    resamples: int = 2_000
    hypervolume_samples: int = 20_000

    def __post_init__(self) -> None:
        code = OBJECTIVE_SET_INVALID
        specs = _array(self.specs, "specs", code)
        if not all(isinstance(spec, ObjectiveSpec) for spec in specs):
            raise ObjectiveScoreRefused(code, "every entry of specs must be an ObjectiveSpec")
        if len(specs) > MAX_SPECS:
            raise ObjectiveScoreRefused(code, f"at most {MAX_SPECS} specs are allowed")
        if len({spec.name for spec in specs}) != len(specs):
            raise ObjectiveScoreRefused(code, "spec names must be unique")
        object.__setattr__(self, "specs", tuple(sorted(specs, key=lambda spec: spec.name)))
        if not self.objectives:
            raise ObjectiveScoreRefused(code, "at least one spec must have role 'objective'")
        if len({spec.weight is None for spec in self.objectives}) > 1:
            raise ObjectiveScoreRefused(code, "give every objective a weight, or none")
        confidence = _number(self.confidence, "confidence", code)
        if not 0.5 < confidence < 1.0:
            raise ObjectiveScoreRefused(code, "confidence must be in (0.5, 1)")
        object.__setattr__(self, "confidence", confidence)
        self._check_reference()
        _integer(self.resamples, "resamples", code, 100, MAX_RESAMPLES)
        _integer(self.hypervolume_samples, "hypervolume_samples", code, 100, MAX_RESAMPLES)
        if self.seed is not None:
            _integer(self.seed, "seed", code, 0)
        elif self.samples_hypervolume or any(
            spec.uncertainty.method == "cluster_bootstrap" for spec in self.specs
        ):
            raise ObjectiveScoreRefused(
                code,
                "a seed is needed for a cluster bootstrap, or for the hypervolume of more than "
                f"{MAX_EXACT_OBJECTIVES} objectives",
            )

    def _check_reference(self) -> None:
        if self.reference_point is None:
            return
        code = OBJECTIVE_SET_INVALID
        try:
            given = dict(self.reference_point)
        except (TypeError, ValueError):
            raise ObjectiveScoreRefused(
                code, "reference_point must map objective names to numbers"
            ) from None
        names = [spec.name for spec in self.objectives]
        _object(given, "reference_point", code, names)
        object.__setattr__(
            self,
            "reference_point",
            tuple((name, _number(given[name], f"reference_point.{name}", code)) for name in names),
        )

    def _with_role(self, role: Role) -> tuple[ObjectiveSpec, ...]:
        return tuple(spec for spec in self.specs if spec.role == role)

    @property
    def objectives(self) -> tuple[ObjectiveSpec, ...]:
        return self._with_role("objective")

    @property
    def constraints(self) -> tuple[ObjectiveSpec, ...]:
        return self._with_role("constraint")

    @property
    def report_only(self) -> tuple[ObjectiveSpec, ...]:
        return self._with_role("report_only")

    @property
    def samples_hypervolume(self) -> bool:
        """Whether the hypervolume is a Monte Carlo estimate rather than exact."""
        return self.reference_point is not None and len(self.objectives) > MAX_EXACT_OBJECTIVES

    @classmethod
    def from_dict(cls, value: Any) -> ObjectiveSet:
        """Read a plan's ``objective_set`` section. Unknown keys are refused."""
        code = OBJECTIVE_SET_INVALID
        fields = _object(
            value,
            "the objective set",
            code,
            ("schema", "specs"),
            ("confidence", "reference_point", "seed", "resamples", "hypervolume_samples"),
        )
        if fields.pop("schema") != OBJECTIVE_SET_SCHEMA:
            raise ObjectiveScoreRefused(code, f"schema must be {OBJECTIVE_SET_SCHEMA!r}")
        if not isinstance(fields.get("reference_point"), Mapping | None):
            raise ObjectiveScoreRefused(code, "reference_point must be an object or null")
        specs = _array(fields.pop("specs"), "specs", code)
        return cls(specs=tuple(ObjectiveSpec.from_dict(spec) for spec in specs), **fields)

    def as_dict(self) -> dict[str, Any]:
        """The canonical form, with every default written out."""
        reference = self.reference_point
        return {
            "schema": OBJECTIVE_SET_SCHEMA,
            "specs": [spec.as_dict() for spec in self.specs],
            "confidence": self.confidence,
            "reference_point": None if reference is None else dict(reference),
            "seed": self.seed,
            "resamples": self.resamples,
            "hypervolume_samples": self.hypervolume_samples,
        }

    def canonical_bytes(self) -> bytes:
        return _canonical(self.as_dict())

    @property
    def digest(self) -> str:
        """SHA-256 of :meth:`canonical_bytes`, in hex."""
        return _sha256(self.as_dict())


@dataclass(frozen=True)
class ValueMeasurement:
    """A value computed elsewhere, for the methods ``"none"`` and ``"supplied"``."""

    value: float
    lower: float | None = None
    upper: float | None = None
    samples: int | None = None
    clusters: int | None = None
    fidelity_level: str | None = None


@dataclass(frozen=True)
class CountMeasurement:
    """Successes out of independent trials, for ``"wilson"`` and ``"clopper_pearson"``."""

    successes: int
    trials: int
    fidelity_level: str | None = None


@dataclass(frozen=True)
class ClusterMeasurement:
    """Successes and trials per cluster, for the clustered methods."""

    successes: Sequence[int]
    trials: Sequence[int]
    fidelity_level: str | None = None


@dataclass(frozen=True)
class PairedMeasurement:
    """Outcomes of a candidate and a baseline on the same trials, for ``"paired_difference"``.

    The estimate is the candidate's success rate minus the baseline's.
    """

    outcomes: Sequence[bool | int]
    baseline: Sequence[bool | int]
    fidelity_level: str | None = None


Measurement = ValueMeasurement | CountMeasurement | ClusterMeasurement | PairedMeasurement

_MEASUREMENT_TYPE: dict[str, type] = {
    "none": ValueMeasurement,
    "supplied": ValueMeasurement,
    **dict.fromkeys(_COUNT_METHODS, CountMeasurement),
    **dict.fromkeys(_CLUSTER_METHODS, ClusterMeasurement),
    "paired_difference": PairedMeasurement,
}


@dataclass(frozen=True)
class ObjectiveEstimate:
    """A value in its spec's unit, with an optional interval and sample counts."""

    value: float
    lower: float | None = None
    upper: float | None = None
    samples: int | None = None
    clusters: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "lower": self.lower,
            "upper": self.upper,
            "samples": self.samples,
            "clusters": self.clusters,
        }

    @property
    def has_width(self) -> bool:
        """Whether an interval of non-zero width says how uncertain the value is."""
        return self.lower is not None and self.upper is not None and self.lower < self.upper

    @property
    def span(self) -> tuple[float, float]:
        """The interval, widened to hold the value; the bare value when there is none.

        A percentile bootstrap interval can miss its own estimate.
        """
        if self.lower is None or self.upper is None:
            return self.value, self.value
        return min(self.lower, self.value), max(self.upper, self.value)


@dataclass(frozen=True)
class CandidateScore:
    """One candidate's estimates, feasibility and place in the ranking.

    ``rank`` is ``None`` when ``violations`` is not empty, or when an objective or constraint is
    in ``insufficient`` (its sample is below the locked minimum). ``boundary`` marks a ranked
    candidate at an extreme of its front: its crowding distance is infinite, which JSON cannot
    hold, so ``crowding_distance`` is ``None``. ``uncertain_constraints`` are those whose
    interval reaches both sides of the bound. ``scalarized`` is set for ranked candidates only.
    """

    candidate_id: str
    feasible: bool
    violations: tuple[str, ...]
    uncertain_constraints: tuple[str, ...]
    insufficient: tuple[str, ...]
    rank: int | None
    crowding_distance: float | None
    boundary: bool
    scalarized: float | None
    estimates: tuple[tuple[str, ObjectiveEstimate], ...]

    def estimate(self, name: str) -> ObjectiveEstimate:
        """The estimate of one spec, by name."""
        return dict(self.estimates)[name]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.candidate_id,
            "feasible": self.feasible,
            "violations": list(self.violations),
            "uncertain_constraints": list(self.uncertain_constraints),
            "insufficient": list(self.insufficient),
            "rank": self.rank,
            "crowding_distance": self.crowding_distance,
            "boundary": self.boundary,
            "scalarized": self.scalarized,
            "estimates": {name: item.as_dict() for name, item in self.estimates},
        }


@dataclass(frozen=True)
class FrontUncertainty:
    """How far the first front depends on treating estimates as exact.

    Let every objective of every ranked candidate vary within its own interval:

    - ``robust_front`` stays on the first front whatever the values are.
    - ``possible_front`` is on the first front for at least one choice of values.

    So ``robust_front`` ⊆ first front ⊆ ``possible_front``. Intervals are per objective, so this
    is not a joint confidence statement. ``overlapping_front`` lists first-front members whose
    intervals overlap those of another member on every objective.

    ``assumed_exact`` names the objectives and constraints for which some candidate has no
    interval, or one of zero width. ``front_settled`` is true only if that list is empty, the
    three fronts agree, no constraint is uncertain and no candidate was left out for its sample.
    """

    robust_front: tuple[str, ...]
    possible_front: tuple[str, ...]
    overlapping_front: tuple[str, ...]
    assumed_exact: tuple[str, ...]
    front_settled: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "robust_front": list(self.robust_front),
            "possible_front": list(self.possible_front),
            "overlapping_front": list(self.overlapping_front),
            "assumed_exact": list(self.assumed_exact),
            "front_settled": self.front_settled,
        }


@dataclass(frozen=True)
class ObjectiveScoreRecord:
    """The result of scoring, as made by :func:`compute_objective_scores`.

    ``candidates`` are sorted by identifier. ``fronts`` lists identifiers best front first; within
    a front, by crowding distance descending and then by identifier.
    """

    objective_set: ObjectiveSet
    plan_digest: str | None
    candidates: tuple[CandidateScore, ...]
    fronts: tuple[tuple[str, ...], ...]
    hypervolume: HypervolumeResult | None
    uncertainty: FrontUncertainty

    @property
    def order(self) -> tuple[str, ...]:
        """Every ranked candidate, best first."""
        return tuple(name for front in self.fronts for name in front)

    def candidate(self, candidate_id: str) -> CandidateScore:
        """One candidate's score, by identifier."""
        return {item.candidate_id: item for item in self.candidates}[candidate_id]

    def _body(self) -> dict[str, Any]:
        volume = self.hypervolume
        return {
            "schema": OBJECTIVE_SCORE_SCHEMA,
            "version": OBJECTIVE_SCORE_VERSION,
            "objective_set": self.objective_set.as_dict(),
            "objective_set_digest": self.objective_set.digest,
            "plan_digest": self.plan_digest,
            "candidates": [item.as_dict() for item in self.candidates],
            "fronts": [list(front) for front in self.fronts],
            "hypervolume": None
            if volume is None
            else {
                "value": volume.value,
                "standard_error": volume.standard_error,
                "method": volume.method,
                "contributing_points": volume.contributing_points,
                "samples": volume.samples,
                "seed": volume.seed,
            },
            "uncertainty": self.uncertainty.as_dict(),
        }

    def canonical_bytes(self) -> bytes:
        """The canonical JSON the digest covers: the record without its ``digest`` key."""
        return _canonical(self._body())

    @property
    def digest(self) -> str:
        """SHA-256 of :meth:`canonical_bytes`, in hex."""
        return _sha256(self._body())

    def to_record(self) -> dict[str, Any]:
        """The record as JSON values, with its ``digest``."""
        body = self._body()
        return {**body, "digest": _sha256(body)}

    @classmethod
    def from_record(cls, value: Any) -> ObjectiveScoreRecord:
        """Read a record back, refusing one that does not follow from its own estimates.

        Feasibility, ranks, flags and an exact hypervolume are recomputed from the recorded
        estimates and must match. A Monte Carlo hypervolume is only checked for its settings,
        because repeating it is slow. The estimates themselves cannot be checked here: the
        record does not hold the measurements behind them.
        """
        code = OBJECTIVE_RECORD_INVALID
        body = _object(value, "the record", code, _RECORD_KEYS)
        digest = body.pop("digest")
        if body["schema"] != OBJECTIVE_SCORE_SCHEMA or body["version"] != OBJECTIVE_SCORE_VERSION:
            raise ObjectiveScoreRefused(
                code,
                f"expected schema {OBJECTIVE_SCORE_SCHEMA!r} version {OBJECTIVE_SCORE_VERSION}",
            )
        objective_set = ObjectiveSet.from_dict(body["objective_set"])
        estimates: dict[str, dict[str, ObjectiveEstimate]] = {}
        for row in _array(body["candidates"], "candidates", code):
            fields = _object(row, "a candidate", code, _CANDIDATE_KEYS)
            candidate_id = _text(fields["id"], "a candidate id", code)
            if candidate_id in estimates:
                raise ObjectiveScoreRefused(code, f"candidate {candidate_id!r} appears twice")
            names = [spec.name for spec in objective_set.specs]
            label = f"estimates of {candidate_id!r}"
            given = _object(fields["estimates"], label, code, names)
            estimates[candidate_id] = {
                spec.name: _checked_estimate(
                    spec,
                    _object(given[spec.name], f"{label}: {spec.name}", code, _ESTIMATE_KEYS),
                    f"{label}: {spec.name}",
                    code,
                )
                for spec in objective_set.specs
            }
        sampled = None
        if objective_set.samples_hypervolume:
            sampled = _recorded_volume(body["hypervolume"], objective_set)
        try:
            rebuilt = _assemble(objective_set, estimates, body["plan_digest"], sampled)
            same = _canonical(body) == rebuilt.canonical_bytes()
        except ObjectiveScoreRefused as error:
            raise ObjectiveScoreRefused(code, str(error)) from error
        except (TypeError, ValueError, RecursionError):
            raise ObjectiveScoreRefused(code, "the record is not canonical JSON") from None
        if not same:
            raise ObjectiveScoreRefused(
                code, "the record does not match the scores its own estimates give"
            )
        if digest != rebuilt.digest:
            raise ObjectiveScoreRefused(code, "the digest does not match the record")
        return rebuilt


_RECORD_KEYS = (
    "schema",
    "version",
    "objective_set",
    "objective_set_digest",
    "plan_digest",
    "candidates",
    "fronts",
    "hypervolume",
    "uncertainty",
    "digest",
)
_CANDIDATE_KEYS = (
    "id",
    "feasible",
    "violations",
    "uncertain_constraints",
    "insufficient",
    "rank",
    "crowding_distance",
    "boundary",
    "scalarized",
    "estimates",
)
_ESTIMATE_KEYS = ("value", "lower", "upper", "samples", "clusters")
_VOLUME_KEYS = (
    "value",
    "standard_error",
    "method",
    "contributing_points",
    "samples",
    "seed",
)


def select_score_kind(plan_extension: Any) -> ScoreKind:
    """Which score a plan extension asks for.

    ``"objectives"`` only when it has an ``objective_set`` section; anything else is ``"gate"``,
    the existing path, which does its own validation. A ``None`` section counts as absent. An
    extension with both sections is refused, so that adding an objective set can never switch
    off a gate. The section itself is validated by :meth:`ObjectiveSet.from_dict`.
    """
    if not isinstance(plan_extension, Mapping) or plan_extension.get(OBJECTIVE_SET_KEY) is None:
        return "gate"
    if plan_extension.get(GATE_SCORING_KEY) is not None:
        raise ObjectiveScoreRefused(
            SCORE_KIND_AMBIGUOUS,
            f"the plan extension has both {OBJECTIVE_SET_KEY!r} and {GATE_SCORING_KEY!r}",
        )
    return "objectives"


def compute_objective_scores(
    objective_set: ObjectiveSet,
    candidates: Mapping[str, Mapping[str, Measurement]],
    *,
    plan_digest: str | None = None,
) -> ObjectiveScoreRecord:
    """Score candidates against a locked objective set.

    ``candidates`` maps each identifier to one measurement per spec name, of the type the
    spec's interval method takes. Nothing may be missing or extra, so a gap cannot pass
    unnoticed. The order of either mapping has no effect.

    ``plan_digest`` optionally records which locked plan the set came from. It is kept on the
    record because a set inside a plan cannot contain that plan's digest.
    """
    code = OBJECTIVE_MEASUREMENT_INVALID
    if not isinstance(objective_set, ObjectiveSet):
        raise ObjectiveScoreRefused(OBJECTIVE_SET_INVALID, "an ObjectiveSet is required")
    if not isinstance(candidates, Mapping):
        raise ObjectiveScoreRefused(code, "candidates must map identifiers to measurements")
    names = [spec.name for spec in objective_set.specs]
    estimates: dict[str, dict[str, ObjectiveEstimate]] = {}
    for candidate_id, measured in candidates.items():
        label = f"candidate {_text(candidate_id, 'a candidate id', code)!r}"
        given = _object(measured, label, code, names)
        estimates[candidate_id] = {
            spec.name: _estimate(spec, given[spec.name], objective_set, f"{label}: {spec.name}")
            for spec in objective_set.specs
        }
    return _assemble(objective_set, estimates, plan_digest)


def _estimate(
    spec: ObjectiveSpec, measured: Any, objective_set: ObjectiveSet, label: str
) -> ObjectiveEstimate:
    """Apply the spec's locked interval method to one measurement."""
    code = OBJECTIVE_MEASUREMENT_INVALID
    method = spec.uncertainty.method
    expected = _MEASUREMENT_TYPE[method]
    if not isinstance(measured, expected):
        raise ObjectiveScoreRefused(
            code,
            f"{label}: method {method!r} takes a {expected.__name__}, "
            f"got {type(measured).__name__}",
        )
    if measured.fidelity_level != spec.fidelity_level:
        raise ObjectiveScoreRefused(
            code,
            f"{label}: the locked fidelity level is {spec.fidelity_level!r}, "
            f"got {measured.fidelity_level!r}",
        )
    if isinstance(measured, ValueMeasurement):
        fields = {key: getattr(measured, key) for key in _ESTIMATE_KEYS}
        return _checked_estimate(spec, fields, label, code)
    confidence = objective_set.confidence
    clusters = None
    try:
        if isinstance(measured, PairedMeasurement):
            result = paired_success_difference(
                measured.outcomes, measured.baseline, confidence=confidence
            )
        elif isinstance(measured, CountMeasurement):
            count_interval = wilson_interval if method == "wilson" else clopper_pearson_interval
            result = count_interval(measured.successes, measured.trials, confidence=confidence)
        else:
            if method == "clustered_wilson":
                result = clustered_wilson_interval(
                    measured.successes, measured.trials, confidence=confidence
                )
            else:
                assert objective_set.seed is not None
                result = cluster_bootstrap_interval(
                    measured.successes,
                    measured.trials,
                    seed=objective_set.seed,
                    confidence=confidence,
                    resamples=objective_set.resamples,
                )
            clusters = result.clusters
    except (TypeError, ValueError) as error:
        raise ObjectiveScoreRefused(code, f"{label}: {error}") from error
    fields = {
        "value": result.estimate,
        "lower": result.lower,
        "upper": result.upper,
        "samples": result.trials,
        "clusters": clusters,
    }
    return _checked_estimate(spec, fields, label, code)


def _checked_estimate(
    spec: ObjectiveSpec, fields: Mapping[str, Any], label: str, code: str
) -> ObjectiveEstimate:
    """An estimate whose shape is the one its spec's method gives."""
    method = spec.uncertainty.method
    value = _number(fields["value"], f"{label} value", code)
    lower, upper = fields["lower"], fields["upper"]
    if method == "none":
        if lower is not None or upper is not None:
            raise ObjectiveScoreRefused(
                code, f"{label}: the locked method is 'none', so an interval is not accepted"
            )
    else:
        lower = _number(lower, f"{label} lower", code)
        upper = _number(upper, f"{label} upper", code)
        # Only the bootstrap can legitimately miss its own estimate.
        ordered = lower <= upper if method == "cluster_bootstrap" else lower <= value <= upper
        if not ordered:
            raise ObjectiveScoreRefused(
                code, f"{label}: the interval [{lower}, {upper}] is invalid for value {value}"
            )
        low, high = _METHOD_RANGE.get(method, (-math.inf, math.inf))
        if not low <= min(lower, value) <= max(upper, value) <= high:
            raise ObjectiveScoreRefused(code, f"{label}: values must be in [{low}, {high}]")

    samples, clusters = fields["samples"], fields["clusters"]
    if samples is not None:
        _integer(samples, f"{label} samples", code, 1)
    elif method in _METHOD_RANGE or spec.uncertainty.min_samples is not None:
        raise ObjectiveScoreRefused(code, f"{label}: a sample count is required")
    if clusters is not None:
        if not spec.uncertainty.cluster_by:
            raise ObjectiveScoreRefused(code, f"{label}: the spec declares no cluster_by")
        _integer(clusters, f"{label} clusters", code, 1, samples)
    elif spec.uncertainty.cluster_by:
        raise ObjectiveScoreRefused(code, f"{label}: a cluster count is required")
    return ObjectiveEstimate(value, lower, upper, samples, clusters)


def _is_insufficient(spec: ObjectiveSpec, estimate: ObjectiveEstimate) -> bool:
    rule = spec.uncertainty
    return (rule.min_samples is not None and (estimate.samples or 0) < rule.min_samples) or (
        rule.min_clusters is not None and (estimate.clusters or 0) < rule.min_clusters
    )


def _assemble(
    objective_set: ObjectiveSet,
    estimates: Mapping[str, Mapping[str, ObjectiveEstimate]],
    plan_digest: Any,
    sampled_volume: HypervolumeResult | None = None,
) -> ObjectiveScoreRecord:
    """Everything that follows from the estimates. ``sampled_volume`` skips the Monte Carlo."""
    code = OBJECTIVE_MEASUREMENT_INVALID
    if plan_digest is not None and (
        not isinstance(plan_digest, str) or not _DIGEST.fullmatch(plan_digest)
    ):
        raise ObjectiveScoreRefused(code, "plan_digest must be a lowercase SHA-256 in hex")
    if not 1 <= len(estimates) <= MAX_CANDIDATES:
        raise ObjectiveScoreRefused(
            code, f"between 1 and {MAX_CANDIDATES} candidates are needed, got {len(estimates)}"
        )
    # Sorted, so that ties and random draws never depend on the caller's order.
    ids = sorted(estimates)
    objectives, constraints = objective_set.objectives, objective_set.constraints
    limits = [spec.limit() for spec in constraints]
    violations = dict(
        zip(
            ids,
            constraint_violations(
                [[estimates[i][spec.name].value for spec in constraints] for i in ids], limits
            ),
            strict=True,
        )
    )
    uncertain = {
        i: tuple(
            limit.name
            for limit in limits
            if len({limit.is_satisfied(end) for end in estimates[i][limit.name].span}) > 1
        )
        for i in ids
    }
    insufficient = {
        i: tuple(s.name for s in objective_set.specs if _is_insufficient(s, estimates[i][s.name]))
        for i in ids
    }
    reported = {spec.name for spec in objective_set.report_only}
    too_small = {i for i in ids if set(insufficient[i]) - reported}

    ranked = [i for i in ids if not violations[i] and i not in too_small]
    points = {i: [estimates[i][spec.name].value for spec in objectives] for i in ranked}
    directions = [spec.direction for spec in objectives]
    places: dict[str, tuple[int, float]] = {}
    fronts: tuple[tuple[str, ...], ...] = ()
    volume = sampled_volume
    try:
        if ranked:
            ranking = rank_candidates([points[i] for i in ranked], directions)
            fronts = tuple(tuple(ranked[k] for k in front) for front in ranking.fronts)
            for item in ranking.candidates:
                assert item.rank is not None and item.crowding_distance is not None
                places[ranked[item.index]] = (item.rank, item.crowding_distance)
        if volume is None and objective_set.reference_point is not None:
            volume = hypervolume(
                [points[i] for i in (fronts[0] if fronts else ())],
                [value for _, value in objective_set.reference_point],
                directions,
                method="monte_carlo" if objective_set.samples_hypervolume else "exact",
                samples=objective_set.hypervolume_samples,
                seed=objective_set.seed,
            )
    except ValueError as error:
        raise ObjectiveScoreRefused(code, str(error)) from error
    first = fronts[0] if fronts else ()
    if volume is not None and volume.contributing_points > len(first):
        raise ObjectiveScoreRefused(code, "more hypervolume points than first-front members")

    scores = []
    for i in ids:
        rank, crowding = places.get(i, (None, None))
        boundary = crowding is not None and math.isinf(crowding)
        scores.append(
            CandidateScore(
                candidate_id=i,
                feasible=not violations[i],
                violations=violations[i],
                uncertain_constraints=uncertain[i],
                insufficient=insufficient[i],
                rank=rank,
                crowding_distance=None if boundary else crowding,
                boundary=boundary,
                scalarized=None if rank is None else _scalarized(objectives, points[i]),
                estimates=tuple((s.name, estimates[i][s.name]) for s in objective_set.specs),
            )
        )
    assumed_exact = tuple(
        spec.name
        for spec in objective_set.specs
        if spec.role != "report_only" and not all(estimates[i][spec.name].has_width for i in ids)
    )
    return ObjectiveScoreRecord(
        objective_set=objective_set,
        plan_digest=plan_digest,
        candidates=tuple(scores),
        fronts=fronts,
        hypervolume=volume,
        uncertainty=_front_uncertainty(
            {i: [estimates[i][spec.name].span for spec in objectives] for i in ranked},
            directions,
            first,
            assumed_exact,
            others_settled=not too_small and not any(uncertain.values()),
        ),
    )


def _scalarized(objectives: Sequence[ObjectiveSpec], values: Sequence[float]) -> float | None:
    """``Σ weight · value``, with minimized values negated, so higher is better."""
    terms = []
    for spec, value in zip(objectives, values, strict=True):
        if spec.weight is None:
            return None
        terms.append(spec.weight * (value if spec.direction == "maximize" else -value))
    try:
        total = math.fsum(terms)
    except (OverflowError, ValueError):
        total = math.inf
    return _number(total, "the scalarized value", OBJECTIVE_MEASUREMENT_INVALID)


def _front_uncertainty(
    spans: Mapping[str, Sequence[tuple[float, float]]],
    directions: Sequence[Direction],
    first: Sequence[str],
    assumed_exact: tuple[str, ...],
    *,
    others_settled: bool,
) -> FrontUncertainty:
    """Compare the best and worst corner of each ranked candidate's box, as costs.

    ``j`` can dominate ``i`` for some values iff the best of ``j`` dominates the worst of ``i``,
    and must dominate it for all values iff the worst of ``j`` dominates the best of ``i``.
    """
    best: dict[str, tuple[float, ...]] = {}
    worst: dict[str, tuple[float, ...]] = {}
    for i, box in spans.items():
        costs = [
            (low, high) if direction == "minimize" else (-high, -low)
            for (low, high), direction in zip(box, directions, strict=True)
        ]
        best[i] = tuple(low for low, _ in costs)
        worst[i] = tuple(high for _, high in costs)

    robust = tuple(
        i for i in sorted(first) if not any(_beats(best[j], worst[i]) for j in best if j != i)
    )
    possible = tuple(
        i for i in sorted(best) if not any(_beats(worst[j], best[i]) for j in best if j != i)
    )
    overlapping = tuple(
        i
        for i in sorted(first)
        if any(
            _no_worse(best[i], worst[j]) and _no_worse(best[j], worst[i]) for j in first if j != i
        )
    )
    return FrontUncertainty(
        robust_front=robust,
        possible_front=possible,
        overlapping_front=overlapping,
        assumed_exact=assumed_exact,
        front_settled=others_settled and not assumed_exact and robust == possible,
    )


def _no_worse(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return all(x <= y for x, y in zip(a, b, strict=True))


def _beats(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return a != b and _no_worse(a, b)


def _recorded_volume(value: Any, objective_set: ObjectiveSet) -> HypervolumeResult:
    """A recorded Monte Carlo hypervolume, with the settings the objective set locks."""
    code = OBJECTIVE_RECORD_INVALID
    fields = _object(value, "hypervolume", code, _VOLUME_KEYS)
    volume = _number(fields["value"], "hypervolume value", code)
    error = _number(fields["standard_error"], "hypervolume standard_error", code)
    if volume < 0.0 or error < 0.0:
        raise ObjectiveScoreRefused(code, "hypervolume and its error must not be negative")
    return HypervolumeResult(
        value=volume,
        standard_error=error,
        method="monte_carlo",
        contributing_points=_integer(
            fields["contributing_points"], "hypervolume contributing_points", code, 0
        ),
        samples=objective_set.hypervolume_samples,
        seed=objective_set.seed,
    )
