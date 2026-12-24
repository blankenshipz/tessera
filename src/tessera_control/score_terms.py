"""A gate score reads its pre-registered terms from the locked plan (ADR 0341).

The cost, the kill threshold, the evidence class and the annualisation of a gate score are
pre-registered quantities, so a caller may not choose them at scoring time. A campaign pinned
to a research module reads them from the ``scoring`` object of that module's extension in the
locked plan experiment the module's instance config names (``experiment_ref``). A request may
repeat a value, but a value that differs from the plan is refused; one it omits is filled from
the plan. The returns must be the campaign's own output: the receipt (verified against its
stored digest) must list an output whose sha256 is the digest of the canonical JSON of the
returns (``periods_digest``).

Domain-neutral: the module decides what the terms are (its extension model validates them);
core reads the six base terms and the optional ones it knows. ``scoring.unscored: true`` marks
a plan that takes no score at all (no gate stage, no gate or diagnostic score, no holdout
claim); the marker is plan content, so a digest is unscored for ever or never.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from .plan_enforcement import plan_enforcement_problem
from .scoring_harness import (
    SCORE_SLICE_NOT_SPENT,
    SERIES_KINDS,
    STRESS_REQUIREMENTS,
    TURNOVER_FACTORS,
    CapacityTerm,
    ConcentrationTerm,
    CostBucket,
    CostContract,
    DieboldMarianoCriterion,
    GateCriterion,
    GateTerms,
    PlannedTestCriterion,
    StatisticCriterion,
    StressTerm,
)

SCORING_KEY = "scoring"
# No ``live``: a gate score needs a clock-sealed run, which does not exist yet (GB-m4).
PLAN_EVIDENCE_CLASSES = ("replay", "revised")

SCORING_TERMS_MISSING = "scoring_terms_missing"
SCORE_TERMS_DIFFER = "score_terms_differ_from_plan"
SCORE_OUTPUT_UNBOUND = "score_output_unbound"
CAMPAIGN_REQUIRED = "campaign_required"
CAMPAIGN_NOT_IN_PROGRAM = "campaign_not_in_program"
SCORE_PLAN_MISMATCH = "score_plan_mismatch"
SCORE_PINNED_INPUT_MISSING = "score_pinned_input_missing"
SCORE_SERIES_INCOMPLETE = "score_series_incomplete"
SCORE_SERIES_UNPLANNED = "score_series_unplanned"
SCORE_EVIDENCE_MISSING = "score_evidence_missing"
SCORE_EVIDENCE_UNPLANNED = "score_evidence_unplanned"
SCORE_EVIDENCE_UNBOUND = "score_evidence_unbound"
SCORE_EVIDENCE_MISALIGNED = "score_evidence_misaligned"
SCORE_DECLARATION_MISSING = "score_declaration_missing"
SCORE_DECLARATION_UNBOUND = "score_declaration_unbound"
SCORE_DECLARATION_RULE_MISMATCH = "score_declaration_rule_mismatch"
SCORE_DECLARATION_BASIS_MISMATCH = "score_declaration_basis_mismatch"
SCORE_INPUT_INVALID = "score_input_invalid"
SCORE_STAGE_NOT_PLANNED = "score_stage_not_planned"
SCORE_STAGE_PARTIAL = "score_stage_partial"
SCORE_PLAN_UNSCORED = "score_plan_unscored"
# A gate compute or record before the plan's prerequisite diagnostics are stored (ADR 0344).
SCORE_PREREQUISITE_MISSING = "score_prerequisite_missing"
SCORE_PREREQUISITE_FAILED = "score_prerequisite_failed"
# The plan's ``scoring.cost`` does not imply its ``bps_per_turn``.
TURNOVER_COST_MISMATCH = "turnover_cost_mismatch"
# A diagnostic that would be the gate score under another name.
DIAGNOSTIC_MATCHES_GATE = "diagnostic_matches_gate_output"
# The scoring keys that describe a score, so an unscored plan may set none of them.
UNSCORED_EXCLUDES = (
    "gate_stage",
    "gate_output",
    "series",
    "criteria",
    "declarations",
    "diagnostics",
    "prerequisites",
    "cost",
    "stress",
    "capacity",
    "min_dsr_probability",
    "effective_trials",
    "concentration",
)


class ScoreTermsRefused(ValueError):  # noqa: N818 - condition name
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


# The kinds of declaration file a plan may demand from every gate stage.
TRIAL_COUNT = "trial_count"
DECLARATION_KINDS = ("row_exclusion", TRIAL_COUNT)
# Caps on the optional plan lists; a module's plan format may be stricter, never looser.
MAX_CRITERIA = 8
MAX_DECLARATIONS = 8
MAX_DIAGNOSTICS = 32
MAX_PREREQUISITES = 8
MAX_STRESS = 4
MAX_COST_BUCKETS = 32
MAX_PERIOD_MULTIPLIERS = 200
MAX_LOOKS = 32
MAX_COUNT = 1_000_000
MAX_BPS = 100_000.0
MAX_MULTIPLIER = 1000.0
# Relative tolerance between ``bps_per_turn`` and the value the quoted cost implies.
COST_TOLERANCE = 1e-9
_SIDES_PER_QUOTE = {"per_side": 1.0, "round_trip": 2.0}
_TURNOVER_BASES = ("previous_target", "drifted_pre_trade")
_YEAR = re.compile(r"[0-9]{4}")
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True)
class PlanDeclaration:
    """A declaration file the plan demands from every gate stage (``scoring.declarations``)."""

    name: str
    kind: str
    rule_id: str
    basis: str | None = None
    # ``trial_count`` only: the most configurations a stage may say it tried.
    max_configurations: int | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "kind": self.kind, "rule_id": self.rule_id}
        if self.basis is not None:
            out["basis"] = self.basis
        if self.max_configurations is not None:
            out["max_configurations"] = self.max_configurations
        return out


@dataclass(frozen=True)
class EffectiveTrials:
    """How the deflated Sharpe's trial count is set (``scoring.effective_trials``).
    ``declared_min`` is a floor on the ledger's count; it can never lower it."""

    basis: str
    declared_min: int | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"basis": self.basis}
        if self.declared_min is not None:
            out["declared_min"] = self.declared_min
        return out


@dataclass(frozen=True)
class PlanDiagnostic:
    """A diagnostic the plan declares in advance (``scoring.diagnostics``). ``series`` is
    ``None`` when the plan leaves it unset."""

    label: str
    bps_per_turn: float
    series: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"label": self.label, "bps_per_turn": self.bps_per_turn}
        if self.series is not None:
            out["series"] = self.series
        return out


@dataclass(frozen=True)
class PlanPrerequisite:
    """A planned diagnostic that must be stored before a gate compute or record
    (``scoring.prerequisites``, ADR 0344): the diagnostic ``label``, the campaign stage and
    output path its returns must come from, and the optional pass condition on its result's
    ``detects_edge`` (``None``: it only has to be stored)."""

    label: str
    stage: str
    output: str
    detects_edge: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"label": self.label, "stage": self.stage, "output": self.output}
        if self.detects_edge is not None:
            out["detects_edge"] = self.detects_edge
        return out


def _series_names(criteria: tuple[GateCriterion, ...], gate_terms: GateTerms) -> tuple[str, ...]:
    names: list[str] = []
    for item in criteria:
        names.append(item.name)
        if isinstance(item, DieboldMarianoCriterion):
            names.append(item.loss_b)
    return tuple(dict.fromkeys((*names, *gate_terms.series_names())))


def _criterion_dict(criterion: GateCriterion) -> dict[str, Any]:
    if not isinstance(criterion, StatisticCriterion):
        return criterion.as_dict()
    out: dict[str, Any] = {
        "name": criterion.name,
        "statistic": criterion.statistic,
        "level": float(criterion.level),
        "kill_when": criterion.kill_when,
        "threshold": float(criterion.threshold),
    }
    if criterion.block_size is not None:
        out["block_size"] = criterion.block_size
    return out


@dataclass(frozen=True)
class PlanScoringTerms:
    bps_per_turn: float
    kill_threshold: float
    evidence_class: str
    periods_per_year: int
    n_resamples: int
    seed: int
    experiment_id: str
    plan_digest: str
    # Optional plan terms; the defaults are what a plan that does not set them means.
    series: str = "absolute"
    criteria: tuple[GateCriterion, ...] = ()
    declarations: tuple[PlanDeclaration, ...] = ()
    diagnostics: tuple[PlanDiagnostic, ...] = ()
    # Planned diagnostics a gate compute or record requires first (ADR 0344).
    prerequisites: tuple[PlanPrerequisite, ...] = ()
    # The stage whose output must be the returns; ``None`` means any gate stage.
    gate_stage: str | None = None
    # The output path on the scored stage that must hold the returns; ``None`` means any output.
    gate_output: str | None = None
    # ``scoring.unscored: true``: the plan takes no score, ever.
    unscored: bool = False
    # ``cost``, ``stress``, ``capacity``, ``min_dsr_probability`` and ``concentration``.
    gate_terms: GateTerms = field(default_factory=GateTerms)
    effective_trials: EffectiveTrials | None = None

    def alpha_slices(self) -> tuple[str, ...]:
        """The error-budget slices the criteria spend, in plan order."""
        return tuple(
            item.alpha_slice for item in self.criteria if not isinstance(item, StatisticCriterion)
        )

    def series_names(self) -> tuple[str, ...]:
        """Every evidence series a gate score must bind, each once: the criteria's in plan
        order, then the gate terms'."""
        return _series_names(self.criteria, self.gate_terms)

    def trial_floor(self, counted: int) -> int:
        """``counted`` trials, raised to the plan's ``declared_min`` when it declares one."""
        floor = None if self.effective_trials is None else self.effective_trials.declared_min
        return counted if floor is None else max(counted, floor)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "bps_per_turn": self.bps_per_turn,
            "kill_threshold": self.kill_threshold,
            "evidence_class": self.evidence_class,
            "periods_per_year": self.periods_per_year,
            "n_resamples": self.n_resamples,
            "seed": self.seed,
            "experiment_id": self.experiment_id,
            "plan_digest": self.plan_digest,
        }
        # Only non-default terms appear, so a plan without them reads exactly as before.
        if self.series != "absolute":
            out["series"] = self.series
        if self.criteria:
            out["criteria"] = [_criterion_dict(item) for item in self.criteria]
        if self.declarations:
            out["declarations"] = [item.as_dict() for item in self.declarations]
        if self.diagnostics:
            out["diagnostics"] = [item.as_dict() for item in self.diagnostics]
        if self.prerequisites:
            out["prerequisites"] = [item.as_dict() for item in self.prerequisites]
        if self.gate_stage is not None:
            out["gate_stage"] = self.gate_stage
        if self.gate_output is not None:
            out["gate_output"] = self.gate_output
        if self.unscored:
            out["unscored"] = True
        out |= self.gate_terms.as_dict()
        if self.effective_trials is not None:
            out["effective_trials"] = self.effective_trials.as_dict()
        return out


_REFERENCE_KEYS = ("reference_return", "reference_scale")


def _canonical(value: Any) -> bytes:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return encoded.encode("utf-8")


def periods_bytes(periods: list[Mapping[str, Any]]) -> bytes:
    """The canonical bytes of a returns list: each row's ``period``, ``gross_return`` and
    ``turnover`` only, the two numbers as floats (so ``0`` is written ``0.0``, as the score API
    parses it), as JSON with sorted keys, compact separators and ASCII escapes. A campaign stage
    that produces the returns writes its output file as exactly these bytes (GB-m1).

    When every row also carries ``reference_return`` and ``reference_scale`` (a
    reference-adjusted series), both are written as floats too (five keys). When no row carries
    either, the bytes are exactly the three-key form. A key whose value is ``None`` counts as
    absent. Rows that mix the two forms, or carry one reference key without the other, are
    refused with ``ValueError``."""
    present = [tuple(item.get(key) is not None for key in _REFERENCE_KEYS) for item in periods]
    with_reference = any(any(flags) for flags in present)
    if with_reference and not all(all(flags) for flags in present):
        raise ValueError(
            "every period must carry both reference_return and reference_scale, or neither"
        )
    rows = []
    for item in periods:
        row = {
            "period": str(item["period"]),
            "gross_return": float(item["gross_return"]),
            "turnover": float(item["turnover"]),
        }
        if with_reference:
            row["reference_return"] = float(item["reference_return"])
            row["reference_scale"] = float(item["reference_scale"])
        rows.append(row)
    return _canonical(rows)


def check_series(periods: list[Mapping[str, Any]], plan: PlanScoringTerms) -> None:
    """Refuse returns whose form is not the plan's series. A plan that scores a reference
    series needs both reference fields on every period (``score_series_incomplete``); an
    absolute plan refuses periods that carry either (``score_series_unplanned``), so a reference
    leg is never silently ignored. A ``None`` value counts as absent."""
    carried = [
        tuple(isinstance(row, Mapping) and row.get(key) is not None for key in _REFERENCE_KEYS)
        for row in periods
    ]
    if plan.series == "absolute":
        if any(any(flags) for flags in carried):
            raise ScoreTermsRefused(
                SCORE_SERIES_UNPLANNED,
                "the periods carry a reference leg, but the locked plan scores the absolute series",
            )
        return
    if not carried or not all(all(flags) for flags in carried):
        raise ScoreTermsRefused(
            SCORE_SERIES_INCOMPLETE,
            f"the locked plan scores the {plan.series} series: every period needs "
            "reference_return and reference_scale",
        )


def periods_digest(periods: list[Mapping[str, Any]]) -> str:
    """sha256 of ``periods_bytes``: the digest a gate score's returns output must carry."""
    return hashlib.sha256(periods_bytes(periods)).hexdigest()


def series_bytes(name: str, rows: list[Mapping[str, Any]]) -> bytes:
    """The canonical bytes of a named per-period evidence series:
    ``{"name": ..., "rows": [{"period": str, "value": float}, ...]}`` with sorted keys, compact
    separators and ASCII escapes. The name is inside the bytes, so one file cannot serve two
    criteria. Only ``period`` and ``value`` of each row are written."""
    if not isinstance(name, str) or not name:
        raise ValueError("a series needs a non-empty name")
    body = {
        "name": name,
        "rows": [{"period": str(item["period"]), "value": float(item["value"])} for item in rows],
    }
    return _canonical(body)


def series_digest(name: str, rows: list[Mapping[str, Any]]) -> str:
    """sha256 of ``series_bytes``: the digest an evidence series output must carry."""
    return hashlib.sha256(series_bytes(name, rows)).hexdigest()


DECLARATION_VERSION = "tessera-stage-declaration-v1"
_DECLARATION_STRINGS = ("version", "kind", "name", "rule_id", "stage_key")
_DECLARATION_COUNTS = ("candidate_rows", "excluded_rows")
_DECLARATION_DIGESTS = ("excluded_digest",)
_DECLARATION_OPTIONAL_DIGESTS = ("basis_digest",)
_DECLARATION_KEYS = frozenset(
    _DECLARATION_STRINGS
    + _DECLARATION_COUNTS
    + _DECLARATION_DIGESTS
    + _DECLARATION_OPTIONAL_DIGESTS
)
# A ``trial_count`` declaration's own keys, in place of the row counts and digests.
_TRIAL_COUNTS = ("configurations_tried",)
_TRIAL_DIGESTS = ("configurations_digest",)
_TRIAL_KEYS = frozenset(_DECLARATION_STRINGS + _TRIAL_COUNTS + _TRIAL_DIGESTS)
_HEX = frozenset("0123456789abcdef")


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def declaration_bytes(declaration: Mapping[str, Any]) -> bytes:
    """The canonical bytes of a stage declaration (a gate stage's output file): exactly the keys
    ``version``, ``kind``, ``name``, ``rule_id``, ``stage_key``, ``candidate_rows``,
    ``excluded_rows``, ``excluded_digest`` and the optional ``basis_digest`` (omitted when
    absent or ``None``), as JSON with sorted keys, compact separators and ASCII escapes. Counts
    stay integers. ``stage_key`` is inside the bytes, so one stage's file cannot stand for
    another. An unknown or missing key, another version, a non-string text field, a count that
    is not a non-negative integer, or a malformed digest is refused with ``ValueError``.

    A ``trial_count`` declaration has ``configurations_tried`` (at least 1) and
    ``configurations_digest`` (sha256 of the sorted configuration list) in place of the row
    counts and digests. Both are what the stage's code says it tried, not an observation."""
    if not isinstance(declaration, Mapping):
        raise ValueError("a declaration must be an object")
    trials = declaration.get("kind") == TRIAL_COUNT
    allowed = _TRIAL_KEYS if trials else _DECLARATION_KEYS
    unknown = sorted(str(key) for key in declaration if key not in allowed)
    if unknown:
        raise ValueError(f"a declaration has unknown keys: {unknown}")
    body: dict[str, Any] = {}
    for key in _DECLARATION_STRINGS:
        value = declaration.get(key)
        if not isinstance(value, str) or not value:
            raise ValueError(f"declaration {key} must be a non-empty string")
        body[key] = value
    if body["version"] != DECLARATION_VERSION:
        raise ValueError(f"declaration version must be {DECLARATION_VERSION}")
    for key in _TRIAL_COUNTS if trials else _DECLARATION_COUNTS:
        value = declaration.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < int(trials):
            raise ValueError(
                f"declaration {key} must be a {'positive' if trials else 'non-negative'} integer"
            )
        body[key] = value
    for key in _TRIAL_DIGESTS if trials else _DECLARATION_DIGESTS:
        value = declaration.get(key)
        if not _is_digest(value):
            raise ValueError(f"declaration {key} must be a 64-hex sha256")
        body[key] = value
    for key in () if trials else _DECLARATION_OPTIONAL_DIGESTS:
        value = declaration.get(key)
        if value is None:
            continue
        if not _is_digest(value):
            raise ValueError(f"declaration {key} must be a 64-hex sha256")
        body[key] = value
    return _canonical(body)


def declaration_digest(declaration: Mapping[str, Any]) -> str:
    """sha256 of ``declaration_bytes``: the digest a stage's declaration output must carry."""
    return hashlib.sha256(declaration_bytes(declaration)).hexdigest()


def _output_digests(attempt: Mapping[str, Any]) -> set[str]:
    found: set[str] = set()
    for item in attempt.get("io") or ():
        if isinstance(item, Mapping) and item.get("direction") == "output":
            digest = item.get("sha256")
            if isinstance(digest, str):
                found.add(digest)
    return found


def check_evidence_series(
    plan: PlanScoringTerms,
    periods: list[Mapping[str, Any]],
    evidence: Mapping[str, Any] | None,
    producer: Mapping[str, Any],
) -> dict[str, str]:
    """Bind each evidence series the plan reads (its criteria's, cost legs' and capacity's;
    ``PlanScoringTerms.series_names``) to the attempt that produced the returns.

    Returns ``{series name: series digest}``, in that order. Every planned series is needed
    (``score_evidence_missing``); a series the plan does not declare, including any series
    under a plan that reads none, is refused
    (``score_evidence_unplanned``); each series' periods must be exactly the returns' periods,
    in order (``score_evidence_misaligned``); and its ``series_digest`` must be an output of
    ``producer``, the attempt whose output is the returns (``score_evidence_unbound``). The name
    is inside the digested bytes, so one file cannot serve two criteria. A value that is not a
    finite number is ``score_input_invalid``."""
    submitted = dict(evidence or {})
    planned = plan.series_names()
    unplanned = sorted(str(name) for name in submitted if name not in planned)
    if unplanned:
        raise ScoreTermsRefused(
            SCORE_EVIDENCE_UNPLANNED,
            f"the locked plan reads no evidence series {unplanned}",
        )
    missing = [name for name in planned if name not in submitted]
    if missing:
        raise ScoreTermsRefused(
            SCORE_EVIDENCE_MISSING,
            f"the locked plan's evidence series {missing} were not submitted",
        )
    expected = [str(row["period"]) for row in periods]
    outputs = _output_digests(producer)
    found: dict[str, str] = {}
    for name in planned:
        rows = submitted[name]
        if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
            raise ScoreTermsRefused("score_input_invalid", f"evidence series {name!r} is malformed")
        for row in rows:
            value = row.get("value")
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
            ):
                raise ScoreTermsRefused(
                    "score_input_invalid",
                    f"evidence series {name!r} has a value that is not a finite number",
                )
        if [str(row.get("period")) for row in rows] != expected:
            raise ScoreTermsRefused(
                SCORE_EVIDENCE_MISALIGNED,
                f"evidence series {name!r} does not have exactly the returns' periods, in order",
            )
        digest = series_digest(name, rows)
        if digest not in outputs:
            raise ScoreTermsRefused(
                SCORE_EVIDENCE_UNBOUND,
                f"evidence series {name!r} is not an output of the attempt that produced the "
                "returns",
            )
        found[name] = digest
    return found


def _final_succeeded_outputs(
    receipt: Mapping[str, Any], stage_key: str
) -> tuple[set[str] | None, str]:
    """The output digests of ``stage_key``'s final attempt, or ``(None, reason)`` when the
    receipt records no attempt for the stage or its final attempt did not succeed."""
    for stage in receipt.get("stages") or ():
        if not isinstance(stage, Mapping) or stage.get("stage_key") != stage_key:
            continue
        attempts = [item for item in stage.get("attempts") or () if isinstance(item, Mapping)]
        if not attempts:
            break
        final = attempts[-1]
        if final.get("status") != "succeeded":
            return None, f"its final attempt has status {final.get('status')!r}"
        return _output_digests(final), ""
    return None, "the receipt records no attempt for it"


def check_declarations(
    plan: PlanScoringTerms,
    receipt: Mapping[str, Any],
    gate_stage_keys: frozenset[str] | set[str],
    submitted: list[Mapping[str, Any]] | None,
    pinned: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Bind the plan's ``scoring.declarations`` to every gate stage's output (section 4).

    Every plan declaration needs one submitted declaration per gate stage of the stored spec,
    not only the producing one (``score_declaration_missing``); its ``declaration_digest`` must
    be an output of that stage's final succeeded attempt (``score_declaration_unbound``; the
    ``stage_key`` is inside the bytes, so one stage's file cannot stand for another); its
    ``kind`` and ``rule_id`` must be the plan's (``score_declaration_rule_mismatch``); and when
    the plan names a ``basis`` its ``basis_digest`` must be the module's pinned digest of that
    name (``score_declaration_basis_mismatch``, also when the module pins no such input). A
    malformed declaration, ``excluded_rows > candidate_rows``, a duplicate, a declaration the
    plan does not ask for or one for a stage that is not a gate stage is
    ``score_input_invalid``.

    The scoring route passes ``feeding_stage_keys``: the gate stages and every stage feeding
    one through stage inputs, so "gate stage" here covers those upstream stages too.

    A ``trial_count`` declaration above the plan's ``max_configurations`` is
    ``score_declaration_rule_mismatch``.

    Returns ``[{name, stage_key, digest, rule_id, candidate_rows, excluded_rows}]`` (a
    ``trial_count`` has ``configurations_tried`` and ``configurations_digest`` in place of the
    rows) in plan order, then stage key order; empty when the plan declares nothing. This proves
    the files were output and are consistent with the plan, not that the rows were in fact left
    out."""
    items = list(submitted or ())
    planned = {item.name: item for item in plan.declarations}
    if items and not planned:
        raise ScoreTermsRefused(
            SCORE_INPUT_INVALID, "the locked plan declares no stage declarations"
        )
    by_key: dict[tuple[str, str], tuple[Mapping[str, Any], str]] = {}
    for item in items:
        try:
            digest = declaration_digest(item)
        except ValueError as error:
            raise ScoreTermsRefused(SCORE_INPUT_INVALID, str(error)) from None
        name, stage_key = item["name"], item["stage_key"]
        if item["kind"] != TRIAL_COUNT and item["excluded_rows"] > item["candidate_rows"]:
            raise ScoreTermsRefused(
                SCORE_INPUT_INVALID,
                f"declaration {name!r} of stage {stage_key!r} excludes more rows than it had "
                "candidates",
            )
        if name not in planned:
            raise ScoreTermsRefused(
                SCORE_INPUT_INVALID, f"the locked plan declares no declaration {name!r}"
            )
        if stage_key not in gate_stage_keys:
            raise ScoreTermsRefused(
                SCORE_INPUT_INVALID,
                f"declaration {name!r} names stage {stage_key!r}, which is not a gate stage",
            )
        if (name, stage_key) in by_key:
            raise ScoreTermsRefused(
                SCORE_INPUT_INVALID,
                f"declaration {name!r} of stage {stage_key!r} is submitted twice",
            )
        by_key[(name, stage_key)] = (item, digest)
    found: list[dict[str, Any]] = []
    for declared in plan.declarations:
        for stage_key in sorted(gate_stage_keys):
            entry = by_key.get((declared.name, stage_key))
            if entry is None:
                raise ScoreTermsRefused(
                    SCORE_DECLARATION_MISSING,
                    f"gate stage {stage_key!r} has no declaration {declared.name!r}",
                )
            item, digest = entry
            outputs, reason = _final_succeeded_outputs(receipt, stage_key)
            if outputs is None or digest not in outputs:
                raise ScoreTermsRefused(
                    SCORE_DECLARATION_UNBOUND,
                    f"declaration {declared.name!r} is not an output of gate stage "
                    f"{stage_key!r}'s final succeeded attempt" + (f" ({reason})" if reason else ""),
                )
            if item["kind"] != declared.kind or item["rule_id"] != declared.rule_id:
                raise ScoreTermsRefused(
                    SCORE_DECLARATION_RULE_MISMATCH,
                    f"declaration {declared.name!r} of stage {stage_key!r} names another kind "
                    "or rule than the locked plan",
                )
            if declared.basis is not None:
                expected = pinned.get(declared.basis)
                if expected is None or item.get("basis_digest") != expected:
                    raise ScoreTermsRefused(
                        SCORE_DECLARATION_BASIS_MISMATCH,
                        f"declaration {declared.name!r} of stage {stage_key!r} was not read "
                        f"from the plan's pinned input {declared.basis!r}",
                    )
            bound = {
                "name": declared.name,
                "stage_key": stage_key,
                "digest": digest,
                "rule_id": declared.rule_id,
            }
            if declared.kind == TRIAL_COUNT:
                most = declared.max_configurations
                if most is not None and item["configurations_tried"] > most:
                    raise ScoreTermsRefused(
                        SCORE_DECLARATION_RULE_MISMATCH,
                        f"declaration {declared.name!r} of stage {stage_key!r} tried "
                        f"{item['configurations_tried']} configurations; the locked plan "
                        f"allows {most}",
                    )
                keys = (*_TRIAL_COUNTS, *_TRIAL_DIGESTS)
            else:
                keys = _DECLARATION_COUNTS
            found.append(bound | {key: item[key] for key in keys})
    # Refuses here too, so a contradictory count never reaches a score.
    declared_extra_trials(found)
    return found


def declared_extra_trials(declarations: list[dict[str, Any]]) -> int:
    """The trials the bound ``trial_count`` declarations add to *N*: ``configurations_tried``
    less 1 (the run itself is already counted) over the distinct ``(name,
    configurations_digest)`` pairs, so fifteen folds of one twelve-way sweep add 11. Two
    stages that name one configuration list but count it differently are
    ``score_input_invalid``."""
    tried: dict[tuple[str, str], int] = {}
    for item in declarations:
        if "configurations_tried" not in item:
            continue
        key = (item["name"], item["configurations_digest"])
        if tried.setdefault(key, item["configurations_tried"]) != item["configurations_tried"]:
            raise ScoreTermsRefused(
                SCORE_INPUT_INVALID,
                f"declaration {item['name']!r} counts one configuration list as both "
                f"{tried[key]} and {item['configurations_tried']}",
            )
    return sum(count - 1 for count in tried.values())


def gate_stage_keys(spec: Any) -> frozenset[str]:
    """The keys of a parsed campaign spec's gate stages (``experimental_inputs.is_gate_stage``)."""
    from .experimental_inputs import is_gate_stage

    return frozenset(
        stage.key for stage in getattr(spec, "stages", None) or () if is_gate_stage(spec, stage)
    )


def feeding_stage_keys(spec: Any, keys: frozenset[str] | set[str]) -> frozenset[str]:
    """``keys`` and every stage of ``spec`` that feeds one of them through any chain of stage
    inputs (the upstream walk ``availability._fold_bounds`` makes; review F2-M2).

    Used only for the pinned-input (C4) and stage-declaration (C5) checks, so a stage that does
    the fitting cannot escape them by carrying no ``gate_evidence``. A stage input naming a
    stage the spec lacks adds nothing."""
    by_key = {stage.key: stage for stage in getattr(spec, "stages", None) or ()}
    found: set[str] = set()
    stack = list(keys)
    while stack:
        key = stack.pop()
        if key in found:
            continue
        found.add(key)
        for item in getattr(by_key.get(key), "inputs", None) or ():
            upstream = getattr(item, "stage", None)
            if getattr(item, "kind", None) == "stage" and upstream in by_key:
                stack.append(upstream)
    return frozenset(found)


def producing_attempt(
    receipt: Mapping[str, Any], digest: str, gate_stage_keys: frozenset[str] | set[str]
) -> tuple[str, Mapping[str, Any]]:
    """The (stage key, attempt) whose output is ``digest``, for a gate score (R-2).

    Accepted only when the receipt succeeded, the output belongs to the stage's final attempt,
    that attempt succeeded, and the stage is a gate stage of the campaign spec. Otherwise
    ``score_output_unbound``, naming the first condition that failed."""
    if receipt.get("status") != "succeeded":
        raise ScoreTermsRefused(
            SCORE_OUTPUT_UNBOUND,
            f"the campaign's receipt has status {receipt.get('status')!r}, not 'succeeded'",
        )
    reasons: list[str] = []
    for stage in receipt.get("stages") or ():
        if not isinstance(stage, Mapping):
            continue
        attempts = [item for item in stage.get("attempts") or () if isinstance(item, Mapping)]
        key = stage.get("stage_key")
        for index, attempt in enumerate(attempts):
            if digest not in _output_digests(attempt):
                continue
            if index != len(attempts) - 1:
                reasons.append(f"stage {key!r}: the output is from a superseded attempt")
            elif attempt.get("status") != "succeeded":
                reasons.append(
                    f"stage {key!r}: the producing attempt has status {attempt.get('status')!r}"
                )
            elif key not in gate_stage_keys:
                reasons.append(f"stage {key!r} is not a gate stage of the campaign")
            else:
                return key, attempt
    raise ScoreTermsRefused(
        SCORE_OUTPUT_UNBOUND,
        "; ".join(reasons)
        if reasons
        else "the returns are not an output of the campaign's verified receipt",
    )


def check_scored_stage(stage_key: Any, plan: PlanScoringTerms) -> None:
    """When the locked plan names its scored stage (``scoring.gate_stage``), the returns must
    come from that stage; any other gate stage is ``score_stage_not_planned`` (R2). A plan
    that names no stage leaves any gate stage scoreable, as before."""
    if plan.gate_stage is None:
        return
    if stage_key != plan.gate_stage:
        raise ScoreTermsRefused(
            SCORE_STAGE_NOT_PLANNED,
            f"the returns are an output of stage {stage_key!r}, but the locked plan scores "
            f"stage {plan.gate_stage!r}",
        )


def check_scored_output(
    stage_key: Any, attempt: Mapping[str, Any], digest: str, plan: PlanScoringTerms
) -> None:
    """When the locked plan names its returns output (``scoring.gate_output``), the returns
    must be the scored attempt's output recorded at that path; another output of the same
    stage, or a stage with no output there, is ``score_output_unbound`` (review H6). A plan
    that names no output leaves any output of the scored stage scoreable, as before."""
    if plan.gate_output is None:
        return
    at_path = [
        item
        for item in attempt.get("io") or ()
        if isinstance(item, Mapping)
        and item.get("direction") == "output"
        and item.get("path") == plan.gate_output
    ]
    if not at_path:
        raise ScoreTermsRefused(
            SCORE_OUTPUT_UNBOUND,
            f"stage {stage_key!r} has no output at the locked plan's gate_output "
            f"{plan.gate_output!r}",
        )
    if all(item.get("sha256") != digest for item in at_path):
        raise ScoreTermsRefused(
            SCORE_OUTPUT_UNBOUND,
            f"the returns are an output of stage {stage_key!r}, but not its output at the "
            f"locked plan's gate_output {plan.gate_output!r}",
        )


def check_scored_stage_folds(
    connection, module_id: str | None, spec: Any, stage_key: Any
) -> list[dict[str, str]] | None:
    """When the campaign's module declares a split policy, the scored stage's fold locks must
    test exactly the plan's declared test years (R2 rule 2): a single fold's stage in a
    multi-year plan, a stage without ``gate_evidence``, a policy that cannot be read or a lock
    that cannot be verified is ``score_stage_partial``. A module without a ``split_policy``
    hook is not checked.

    Returns ``[{"lock_id", "membership_digest"}]`` in listed order for a stage that names a
    lock set (``split_lock_ids``), else ``None``."""
    from .research_modules import get_module
    from .research_split_checks import declared_split_policy, fold_years

    try:
        target = get_module(module_id).target
    except Exception:  # noqa: BLE001 - an unregistered module cannot be checked: fail closed
        raise ScoreTermsRefused(
            SCORE_STAGE_PARTIAL, f"module {module_id!r} is not registered"
        ) from None
    if not callable(getattr(target, "split_policy", None)):
        return None
    stage = next(
        (item for item in getattr(spec, "stages", None) or () if item.key == stage_key), None
    )
    gate = getattr(stage, "gate_evidence", None)
    if gate is None:
        raise ScoreTermsRefused(
            SCORE_STAGE_PARTIAL,
            f"stage {stage_key!r} names no fold locks (no gate_evidence), so it covers no "
            "declared test year",
        )
    try:
        lock_ids = tuple(gate.lock_ids)
        policy = declared_split_policy(connection, module_id)
        declared = sorted({int(year) for year in policy["test_years"]})
        covered = sorted(fold_years(connection, lock_ids))
    except sqlite3.OperationalError:
        # A locked or broken database is an operational failure, not a partial stage.
        raise
    except Exception as error:  # noqa: BLE001 - an unreadable policy or lock fails closed
        raise ScoreTermsRefused(
            SCORE_STAGE_PARTIAL,
            f"the fold years of stage {stage_key!r} cannot be verified: {str(error)[:200]}",
        ) from None
    if covered != declared:
        raise ScoreTermsRefused(
            SCORE_STAGE_PARTIAL,
            f"stage {stage_key!r} covers test years {covered}, but the plan declares {declared}",
        )
    if getattr(gate, "split_lock_ids", None) is None:
        return None
    locks: list[dict[str, str]] = []
    for lock_id in lock_ids:
        row = connection.execute(
            "SELECT membership_digest FROM gate_split_locks WHERE id=?", (lock_id,)
        ).fetchone()
        if row is None:  # pragma: no cover - fold_years verified every lock above
            raise ScoreTermsRefused(SCORE_STAGE_PARTIAL, f"split lock {lock_id} is missing")
        locks.append({"lock_id": lock_id, "membership_digest": row[0]})
    return locks


def bound_anywhere(receipt: Mapping[str, Any], digest: str) -> bool:
    """Whether ``digest`` is an output of the final, succeeded attempt of any stage of a
    succeeded receipt. Information for a diagnostic score (``source_bound``), never a gate:
    anything malformed or unfinished is ``False``."""
    if not isinstance(receipt, Mapping) or receipt.get("status") != "succeeded":
        return False
    for stage in receipt.get("stages") or ():
        if not isinstance(stage, Mapping):
            continue
        attempts = [item for item in stage.get("attempts") or () if isinstance(item, Mapping)]
        if not attempts:
            continue
        final = attempts[-1]
        if final.get("status") == "succeeded" and digest in _output_digests(final):
            return True
    return False


def bound_sources(receipt: Mapping[str, Any], digest: str) -> list[tuple[str, str]]:
    """``(stage key, output path)`` for each output of the final, succeeded attempt of any
    stage of a succeeded receipt whose sha256 is ``digest``, in receipt order (the condition
    ``bound_anywhere`` reads). An output without a string path is skipped."""
    if not isinstance(receipt, Mapping) or receipt.get("status") != "succeeded":
        return []
    found: list[tuple[str, str]] = []
    for stage in receipt.get("stages") or ():
        if not isinstance(stage, Mapping) or not isinstance(stage.get("stage_key"), str):
            continue
        attempts = [item for item in stage.get("attempts") or () if isinstance(item, Mapping)]
        if not attempts or attempts[-1].get("status") != "succeeded":
            continue
        for item in attempts[-1].get("io") or ():
            if (
                isinstance(item, Mapping)
                and item.get("direction") == "output"
                and item.get("sha256") == digest
                and isinstance(item.get("path"), str)
            ):
                found.append((stage["stage_key"], item["path"]))
    return found


def diagnostic_source(
    receipt: Mapping[str, Any], digest: str, prerequisite: PlanPrerequisite | None
) -> tuple[str | None, str | None]:
    """The ``(source_stage, source_output)`` a diagnostic records when its plan declares
    prerequisites (ADR 0344): the prerequisite's own stage and path when the returns are bound
    there, else the first place they are bound, else ``(None, None)``. Information that the
    prerequisite check compares exactly; it never widens what satisfies a prerequisite."""
    sources = bound_sources(receipt, digest)
    if prerequisite is not None and (prerequisite.stage, prerequisite.output) in sources:
        return prerequisite.stage, prerequisite.output
    if sources:
        return sources[0]
    return None, None


def diagnostic_gate_match(
    receipt: Mapping[str, Any],
    digest: str,
    gate_stage_keys: frozenset[str] | set[str],
    plan: PlanScoringTerms,
    *,
    bps_per_turn: float,
    series: str,
    planned: bool,
    prerequisite: PlanPrerequisite | None,
) -> str | None:
    """The gate stage whose scoreable output a diagnostic would score in the plan's own series,
    else ``None``. Such a diagnostic shows the gate score, or one next to it, without a compute
    record.

    Cost does not matter: a slightly different one gives a slightly different number, from which
    the gate's follows. Neither does another seed, resample count, threshold or annualisation.
    Only a diagnostic the locked plan itself declares (``planned``) may read the gate's output
    at a cost of its own, since that look was registered; at the gate's own cost it may not. A
    planned prerequisite read from its own stage and output is not a match, unless that is the
    gate's output itself."""
    if series != plan.series:
        return None
    if planned and not math.isclose(
        bps_per_turn, plan.bps_per_turn, rel_tol=COST_TOLERANCE, abs_tol=0.0
    ):
        return None
    for stage in receipt.get("stages") or () if receipt.get("status") == "succeeded" else ():
        if not isinstance(stage, Mapping):
            continue
        key = stage.get("stage_key")
        if key not in gate_stage_keys or plan.gate_stage not in (None, key):
            continue
        outputs, _ = _final_succeeded_outputs(receipt, key)
        if outputs is None or digest not in outputs:
            continue
        paths = [path for found, path in bound_sources(receipt, digest) if found == key]
        if plan.gate_output is not None and plan.gate_output not in paths:
            continue
        own = (prerequisite.stage, prerequisite.output) if planned and prerequisite else None
        if (
            own is not None
            and own != (plan.gate_stage, plan.gate_output)
            and own in bound_sources(receipt, digest)
        ):
            continue
        return key
    return None


def prerequisite_refusal(
    prerequisite: PlanPrerequisite, latest: Mapping[str, Any] | None
) -> ScoreTermsRefused | None:
    """The refusal for one prerequisite given the latest stored diagnostic that matches it
    (``None`` when none is stored): ``score_prerequisite_missing`` without one,
    ``score_prerequisite_failed`` when its result's ``detects_edge`` differs from the plan's
    pass condition, else ``None``."""
    where = f"stage {prerequisite.stage!r} output {prerequisite.output!r}"
    if latest is None:
        return ScoreTermsRefused(
            SCORE_PREREQUISITE_MISSING,
            f"the locked plan requires a stored planned diagnostic {prerequisite.label!r} of "
            f"this run, bound to {where}, before a gate score",
        )
    if prerequisite.detects_edge is None:
        return None
    result = latest.get("result")
    observed = result.get("detects_edge") if isinstance(result, Mapping) else None
    if observed is not prerequisite.detects_edge:
        return ScoreTermsRefused(
            SCORE_PREREQUISITE_FAILED,
            f"the latest stored diagnostic {prerequisite.label!r} ({where}) has detects_edge "
            f"{observed!r}; the locked plan requires {prerequisite.detects_edge!r}",
        )
    return None


def _input_digests(attempt: Mapping[str, Any]) -> set[str]:
    found: set[str] = set()
    for item in attempt.get("io") or ():
        if isinstance(item, Mapping) and item.get("direction") == "input":
            digest = item.get("sha256")
            if isinstance(digest, str):
                found.add(digest)
    return found


def plan_pinned_inputs(connection, module_id: str) -> dict[str, str]:
    """The input digests the module's locked plan pins for its gate stage (D-7).

    Read through the module's optional ``gate_pinned_inputs(config, *, resolve)`` hook, over
    the locked plan its config names (like ``split_policy``). A module without the hook pins
    nothing. A hook that fails, or returns anything but name -> sha256 pairs, fails closed."""
    from .research_experiments import locked_experiment_extension
    from .research_module_state import get_state
    from .research_modules import get_module

    try:
        target = get_module(module_id).target
    except Exception:  # noqa: BLE001 - an unregistered module cannot vouch for its pins
        raise ScoreTermsRefused(
            SCORE_PINNED_INPUT_MISSING, f"module {module_id} is not registered"
        ) from None
    hook = getattr(target, "gate_pinned_inputs", None)
    if not callable(hook):
        return {}
    config = (get_state(connection, module_id) or {}).get("config") or {}

    def resolve(experiment_id: str, content_digest: str, namespace: str) -> dict[str, Any]:
        return locked_experiment_extension(connection, experiment_id, content_digest, namespace)

    try:
        pinned = hook(config, resolve=resolve)
    except Exception as error:  # noqa: BLE001 - any failure to read the plan fails closed
        raise ScoreTermsRefused(
            SCORE_PINNED_INPUT_MISSING,
            f"the module's pinned inputs cannot be read: {str(error)[:200]}",
        ) from None
    if not isinstance(pinned, Mapping) or not all(
        isinstance(name, str)
        and isinstance(digest, str)
        and len(digest) == 64
        and all(char in "0123456789abcdef" for char in digest)
        for name, digest in pinned.items()
    ):
        raise ScoreTermsRefused(
            SCORE_PINNED_INPUT_MISSING, "the module's pinned inputs are not name -> sha256 pairs"
        )
    return dict(pinned)


def check_pinned_inputs(attempt: Mapping[str, Any], pinned: Mapping[str, str]) -> None:
    """Refuse a gate score unless the producing attempt received every pinned digest as an
    input (D-7). This proves the pinned file was delivered to the attempt, not that the
    stage's code applied it."""
    received = _input_digests(attempt)
    missing = sorted(name for name, digest in pinned.items() if digest not in received)
    if missing:
        raise ScoreTermsRefused(
            SCORE_PINNED_INPUT_MISSING,
            "the producing gate attempt did not receive the plan's pinned input(s): "
            + ", ".join(missing),
        )


def check_pinned_inputs_all(
    receipt: Mapping[str, Any],
    gate_stage_keys: frozenset[str] | set[str],
    pinned: Mapping[str, str],
    *,
    producer_exempt_outside: frozenset[str] | set[str] | None = None,
) -> None:
    """Refuse a gate score unless every gate stage's final attempt succeeded and received
    every pinned digest as an input (spec 24.5).

    When ``producer_exempt_outside`` is given (the true gate stages), a stage outside it whose
    final succeeded attempt output a pinned digest produced that pin, so it owes no delivery of
    that pin (review F2-fix1: the upstream stage writing the pinned policy). It still owes every
    other pin; a gate stage is never exempt.

    A gate stage the receipt does not record, a final attempt that did not succeed, or a
    missing pin fails closed with ``score_pinned_input_missing`` naming the stage and pins.
    Like ``check_pinned_inputs``, this proves delivery, not that the stage applied the file.
    The scoring route passes ``feeding_stage_keys``, so stages feeding a gate stage are bound
    too."""
    if not pinned:
        return
    stages: dict[Any, Mapping[str, Any]] = {}
    for stage in receipt.get("stages") or ():
        if isinstance(stage, Mapping):
            stages[stage.get("stage_key")] = stage
    for key in sorted(gate_stage_keys):
        stage = stages.get(key)
        attempts = [
            item for item in ((stage or {}).get("attempts") or ()) if isinstance(item, Mapping)
        ]
        if not attempts:
            raise ScoreTermsRefused(
                SCORE_PINNED_INPUT_MISSING,
                f"gate stage {key!r} has no attempt in the receipt, so it did not receive the "
                "plan's pinned input(s): " + ", ".join(sorted(pinned)),
            )
        final = attempts[-1]
        if final.get("status") != "succeeded":
            raise ScoreTermsRefused(
                SCORE_PINNED_INPUT_MISSING,
                f"gate stage {key!r}'s final attempt has status {final.get('status')!r}, so "
                "its receipt of the plan's pinned input(s) does not count: "
                + ", ".join(sorted(pinned)),
            )
        received = _input_digests(final)
        if producer_exempt_outside is not None and key not in producer_exempt_outside:
            received |= _output_digests(final)
        missing = sorted(name for name, digest in pinned.items() if digest not in received)
        if missing:
            raise ScoreTermsRefused(
                SCORE_PINNED_INPUT_MISSING,
                f"gate stage {key!r}'s final attempt did not receive the plan's pinned "
                "input(s): " + ", ".join(missing),
            )


def check_receipt_plan(connection, module_id: str, receipt: Mapping[str, Any], plan) -> None:
    """Refuse a gate score unless the receipt ran under the plan it is scored against (R-1).

    The receipt's ``config_digest`` must equal the module's current config digest (the config
    whose ``experiment_ref`` named ``plan``); a receipt without one is refused, never treated as
    matching. The receipt must also carry its ``experiments`` bindings, one of which must be the
    plan's own plan binding (``role == "plan"``, same experiment id and content digest: admission
    requires a binding's role to equal the experiment's kind, so a plan is never bound as
    ``gate``), and none may name another version of that plan. A receipt without the section is
    refused, never treated as binding the plan (review m-3)."""
    from .research_module_state import get_state

    current = (get_state(connection, module_id) or {}).get("config_digest")
    recorded = receipt.get("config_digest")
    if not isinstance(recorded, str) or not recorded:
        raise ScoreTermsRefused(
            SCORE_PLAN_MISMATCH, "the campaign's receipt names no module config digest"
        )
    if not isinstance(current, str) or recorded != current:
        raise ScoreTermsRefused(
            SCORE_PLAN_MISMATCH,
            "the campaign ran under a module config other than the one that binds the plan",
        )
    if "experiments" not in receipt:
        raise ScoreTermsRefused(
            SCORE_PLAN_MISMATCH, "the campaign's receipt carries no experiment bindings"
        )
    bindings = receipt.get("experiments")
    if not isinstance(bindings, list) or not any(
        isinstance(item, Mapping)
        and item.get("role") == "plan"
        and item.get("experiment_id") == plan.experiment_id
        and item.get("content_digest") == plan.plan_digest
        for item in bindings
    ):
        raise ScoreTermsRefused(
            SCORE_PLAN_MISMATCH, "the campaign's receipt does not bind the plan"
        )
    # The spec may not also bind another version of the same plan (GB-M1).
    if any(
        isinstance(item, Mapping)
        and item.get("experiment_id") == plan.experiment_id
        and item.get("content_digest") != plan.plan_digest
        for item in bindings
    ):
        raise ScoreTermsRefused(
            SCORE_PLAN_MISMATCH,
            "the campaign's spec also bound a version of the plan other than the locked one",
        )


def _integer(value: Any, name: str, minimum: int, maximum: int | None) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or (maximum is not None and value > maximum)
    ):
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING, f"the plan's scoring.{name} is missing or invalid"
        )
    return value


def _number(value: Any, name: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ScoreTermsRefused(SCORING_TERMS_MISSING, f"the plan's scoring.{name} is not a number")
    if minimum is not None and value < minimum:
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING, f"the plan's scoring.{name} is below {minimum}"
        )
    return float(value)


def _invalid(key: str) -> ScoreTermsRefused:
    return ScoreTermsRefused(SCORING_TERMS_MISSING, f"the plan's scoring.{key} is invalid")


def _entries(
    terms: Mapping[str, Any], key: str, cap: int, allowed: frozenset[str], required: frozenset[str]
) -> list[Mapping[str, Any]] | None:
    """The plan's optional list ``key``: absent gives ``None``; otherwise a list of 1 to ``cap``
    objects with only ``allowed`` keys and every ``required`` key, else refused."""
    if key not in terms:
        return None
    value = terms[key]
    if not isinstance(value, list) or not 1 <= len(value) <= cap:
        raise _invalid(key)
    for item in value:
        if not isinstance(item, Mapping) or not required <= set(item) <= allowed:
            raise _invalid(key)
    return value


def _identifier(value: Any, key: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise _invalid(key)
    return value


def _finite(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise _invalid(key)
    return float(value)


def _distinct(names: list[str], key: str) -> None:
    if len(set(names)) != len(names):
        raise _invalid(key)


def _plan_series(terms: Mapping[str, Any]) -> str:
    if "series" not in terms:
        return "absolute"
    value = terms["series"]
    if (
        not isinstance(value, Mapping)
        or set(value) != {"kind"}
        or value["kind"] not in SERIES_KINDS
    ):
        raise _invalid("series")
    return value["kind"]


def _plan_gate_stage(terms: Mapping[str, Any]) -> str | None:
    """The optional ``scoring.gate_stage``: absent means any gate stage; present, it must be a
    campaign stage key (the campaign ``Key`` pattern), else the plan's terms are invalid."""
    from .campaign_models import KEY_PATTERN

    if "gate_stage" not in terms:
        return None
    value = terms["gate_stage"]
    if not isinstance(value, str) or re.fullmatch(KEY_PATTERN, value) is None:
        raise _invalid("gate_stage")
    return value


def scoring_marks_unscored(terms: Any) -> bool:
    """Whether a raw ``scoring`` object marks its plan unscored (exactly JSON ``true``). Reads
    nothing else, so a refusal keyed on it does not depend on the other terms parsing."""
    return isinstance(terms, Mapping) and terms.get("unscored") is True


def receipt_binds_unscored_plan(connection, receipt: Mapping[str, Any]) -> bool:
    """Whether any ``role: plan`` binding on ``receipt`` names a stored plan version (any
    status, superseded included) whose extension's ``scoring`` marks it unscored. The marker is
    digested content, so a run under that digest never scores, whatever the module's plan is
    now. Unreadable stored content is skipped; the current-plan rule still stands."""
    bindings = receipt.get("experiments")
    if not isinstance(bindings, list):
        return False
    for item in bindings:
        if not isinstance(item, Mapping) or item.get("role") != "plan":
            continue
        rows = connection.execute(
            "SELECT content_json FROM experiment_definition_versions "
            "WHERE experiment_id=? AND content_digest=?",
            (item.get("experiment_id"), item.get("content_digest")),
        ).fetchall()
        for row in rows:
            try:
                extensions = json.loads(row["content_json"]).get("extensions") or {}
            except (TypeError, ValueError, AttributeError):
                continue
            if isinstance(extensions, Mapping) and any(
                isinstance(extension, Mapping)
                and scoring_marks_unscored(extension.get(SCORING_KEY))
                for extension in extensions.values()
            ):
                return True
    return False


def _plan_unscored(terms: Mapping[str, Any]) -> bool:
    """The optional ``scoring.unscored``: absent means a scored plan; present, it must be
    ``true`` and stand beside none of the keys that describe a score, else the plan's terms
    are invalid (one plan, one encoding, one digest)."""
    if "unscored" not in terms:
        return False
    if terms["unscored"] is not True or any(key in terms for key in UNSCORED_EXCLUDES):
        raise _invalid("unscored")
    return True


def _plan_gate_output(terms: Mapping[str, Any]) -> str | None:
    """The optional ``scoring.gate_output``: absent means any output of the scored stage;
    present, it must be a relative POSIX path with no empty, ``.`` or ``..`` segment and no
    leading or trailing whitespace. ``check_scored_output`` compares it exactly with the
    recorded (declared) output path, which may in principle carry edge whitespace; a plan path
    with it would refuse every score or bind a path that only looks like another, so it is
    invalid. ``plan_scoring_terms`` also requires ``gate_stage`` beside it."""
    from .campaign_models import folder_path_problem

    if "gate_output" not in terms:
        return None
    value = terms["gate_output"]
    if (
        not isinstance(value, str)
        or len(value) > 4000
        or value != value.strip()
        or folder_path_problem(value) is not None
    ):
        raise _invalid("gate_output")
    return value


_MEAN_KEYS = frozenset({"name", "statistic", "level", "kill_when", "threshold"})
_PLANNED_TEST_KEYS = frozenset({"name", "statistic", "alpha_slice", "look_sizes", "spending"})
_LOSS_TEST_KEYS = frozenset({"name", "statistic", "loss_b", "horizon", "alpha_slice"})
# statistic -> (required keys, optional keys); the kinds of ``scoring.criteria`` entry.
_CRITERION_KEYS = {
    "mean": (_MEAN_KEYS, frozenset({"block_size"})),
    "planned_test": (_PLANNED_TEST_KEYS, frozenset({"margin", "hac_lags"})),
    "diebold_mariano": (_LOSS_TEST_KEYS, frozenset()),
}


def _plan_criterion(item: Mapping[str, Any], key: str) -> GateCriterion:
    """One criterion, by its ``statistic``. The criterion types refuse a value outside their
    range with ``ValueError``; the caller reads that as an invalid plan."""
    statistic = item["statistic"]
    required, optional = _CRITERION_KEYS[statistic]
    if not required <= set(item) <= required | optional:
        raise _invalid(key)
    name = _identifier(item["name"], key)
    if statistic == "mean":
        return StatisticCriterion(
            name=name,
            statistic=statistic,
            level=_finite(item["level"], key),
            block_size=item.get("block_size"),
            kill_when=item["kill_when"],
            threshold=_finite(item["threshold"], key),
        )
    alpha_slice = _identifier(item["alpha_slice"], key)
    if statistic == "diebold_mariano":
        return DieboldMarianoCriterion(
            name=name,
            loss_b=_identifier(item["loss_b"], key),
            horizon=_count(item["horizon"], key, maximum=10_000),
            alpha_slice=alpha_slice,
        )
    sizes = item["look_sizes"]
    if not isinstance(sizes, list) or not 1 <= len(sizes) <= MAX_LOOKS:
        raise _invalid(key)
    return PlannedTestCriterion(
        name=name,
        alpha_slice=alpha_slice,
        look_sizes=tuple(_count(size, key) for size in sizes),
        spending=item["spending"],
        margin=_finite(item.get("margin", 0.0), key),
        hac_lags=item.get("hac_lags"),
    )


def _plan_criteria(terms: Mapping[str, Any]) -> tuple[GateCriterion, ...]:
    key = "criteria"
    entries = _entries(
        terms,
        key,
        MAX_CRITERIA,
        frozenset().union(*(need | more for need, more in _CRITERION_KEYS.values())),
        frozenset({"name", "statistic"}),
    )
    if entries is None:
        return ()
    criteria = []
    for item in entries:
        try:
            criteria.append(_plan_criterion(item, key))
        except (ValueError, KeyError, TypeError):
            # An unknown statistic (or an unhashable one) is a KeyError (or TypeError).
            raise _invalid(key) from None
    _distinct([item.name for item in criteria], key)
    # A slice is spent once, so two tests may not share its alpha.
    _distinct(
        [item.alpha_slice for item in criteria if not isinstance(item, StatisticCriterion)], key
    )
    return tuple(criteria)


def _count(value: Any, key: str, *, maximum: int = MAX_COUNT) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise _invalid(key)
    return value


def _ranged(value: Any, key: str, low: float, high: float, *, above: bool = False) -> float:
    """A finite number in ``[low, high]``, or ``(low, high]`` with ``above``."""
    number = _finite(value, key)
    if number > high or number < low or (above and number == low):
        raise _invalid(key)
    return number


def _object(
    value: Any, key: str, required: frozenset[str], optional: frozenset[str] = frozenset()
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not required <= set(value) <= required | optional:
        raise _invalid(key)
    return value


def _choice(value: Any, key: str, allowed: Any) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise _invalid(key)
    return value


def _multipliers(value: Any, key: str, name: re.Pattern[str], cap: int):
    """An optional ``{name: multiplier}`` object as sorted pairs; ``None`` is unset."""
    if value is None:
        return ()
    if not isinstance(value, Mapping) or not 1 <= len(value) <= cap:
        raise _invalid(key)
    if not all(isinstance(item, str) and name.fullmatch(item) for item in value):
        raise _invalid(key)
    return tuple(
        (item, _ranged(value[item], key, 0.0, MAX_MULTIPLIER, above=True)) for item in sorted(value)
    )


def _plan_cost(terms: Mapping[str, Any], bps_per_turn: float) -> CostContract | None:
    """The optional ``scoring.cost`` (as in the Trading plan format). Its quoted cost, basis and
    convention must imply ``bps_per_turn``, else ``turnover_cost_mismatch``: a half-sum turn is
    two traded sides, so 10 bps per side is 20 bps per turn."""
    key = "cost"
    if terms.get(key) is None:
        return None
    value = _object(
        terms[key],
        key,
        frozenset({"quoted_bps", "basis", "convention", "turnover_basis", "legs"}),
        frozenset({"buckets", "period_multipliers"}),
    )
    legs = _object(value["legs"], key, frozenset({"buys", "sells"}))
    buckets = value.get("buckets")
    if buckets is not None and (
        not isinstance(buckets, list) or not 1 <= len(buckets) <= MAX_COST_BUCKETS
    ):
        raise _invalid(key)
    parsed = [_object(item, key, frozenset({"id", "bps_per_side"})) for item in (buckets or ())]
    cost = CostContract(
        quoted_bps=_ranged(value["quoted_bps"], key, 0.0, MAX_BPS),
        basis=_choice(value["basis"], key, _SIDES_PER_QUOTE),
        convention=_choice(value["convention"], key, TURNOVER_FACTORS),
        turnover_basis=_choice(value["turnover_basis"], key, _TURNOVER_BASES),
        buys=_identifier(legs["buys"], key),
        sells=_identifier(legs["sells"], key),
        buckets=tuple(
            CostBucket(
                id=_identifier(item["id"], key),
                bps_per_side=_ranged(item["bps_per_side"], key, 0.0, MAX_BPS),
            )
            for item in parsed
        ),
        period_multipliers=_multipliers(
            value.get("period_multipliers"), key, _YEAR, MAX_PERIOD_MULTIPLIERS
        ),
    )
    _distinct([cost.buys, cost.sells], key)
    _distinct([item.id for item in cost.buckets], key)
    per_side = cost.quoted_bps / _SIDES_PER_QUOTE[cost.basis]
    implied = per_side / TURNOVER_FACTORS[cost.convention]
    if not math.isclose(bps_per_turn, implied, rel_tol=COST_TOLERANCE, abs_tol=0.0):
        raise ScoreTermsRefused(
            TURNOVER_COST_MISMATCH,
            f"the plan's {cost.quoted_bps:g} bps {cost.basis} with {cost.convention} turnover "
            f"requires scoring.bps_per_turn {implied:g}, not {bps_per_turn:g}",
        )
    return cost


def _plan_stress(terms: Mapping[str, Any], cost: CostContract | None) -> tuple[StressTerm, ...]:
    """The optional ``scoring.stress``: 1 to 4 scenarios priced from the cost contract's bound
    legs, so it needs ``scoring.cost``. A bucket multiplier names a bucket of it."""
    key = "stress"
    if terms.get(key) is None:
        return ()
    entries = _entries(
        terms,
        key,
        MAX_STRESS,
        frozenset({"label", "required", "all_multiplier", "bucket_multiplier"}),
        frozenset({"label", "required"}),
    )
    if cost is None:
        raise _invalid(key)
    buckets = {item.id for item in cost.buckets}
    stress = []
    for item in entries or ():
        every = item.get("all_multiplier")
        by_bucket = _multipliers(item.get("bucket_multiplier"), key, _IDENTIFIER, MAX_COST_BUCKETS)
        if (every is None and not by_bucket) or not {name for name, _ in by_bucket} <= buckets:
            raise _invalid(key)
        stress.append(
            StressTerm(
                label=_identifier(item["label"], key),
                required=_choice(item["required"], key, STRESS_REQUIREMENTS),
                all_multiplier=(
                    None if every is None else _ranged(every, key, 0.0, MAX_MULTIPLIER, above=True)
                ),
                bucket_multiplier=by_bucket,
            )
        )
    _distinct([item.label for item in stress], key)
    # Every leg must be a series name of its own that a request can carry.
    legs = [cost.buys, cost.sells]
    for bucket in cost.buckets:
        legs += cost.bucket_legs(bucket.id)
    for name in legs:
        _identifier(name, key)
    _distinct(legs, key)
    return tuple(stress)


def _plan_capacity(terms: Mapping[str, Any]) -> CapacityTerm | None:
    key = "capacity"
    if terms.get(key) is None:
        return None
    value = _object(
        terms[key],
        key,
        frozenset(
            {"min_capital_usd", "max_participation_rate", "adv_sessions", "breach_fraction_max"}
        ),
    )
    return CapacityTerm(
        min_capital_usd=_ranged(value["min_capital_usd"], key, 0.0, math.inf, above=True),
        max_participation_rate=_ranged(value["max_participation_rate"], key, 0.0, 1.0, above=True),
        adv_sessions=_count(value["adv_sessions"], key, maximum=10_000),
        breach_fraction_max=_ranged(value["breach_fraction_max"], key, 0.0, 1.0),
    )


def _plan_min_dsr(terms: Mapping[str, Any]) -> float | None:
    """The optional ``scoring.min_dsr_probability``. The deflated Sharpe is a probability, so
    "deflated Sharpe above 0" is always true; a bar is a probability of at least a half."""
    key = "min_dsr_probability"
    return None if terms.get(key) is None else _ranged(terms[key], key, 0.5, 1.0)


def _plan_effective_trials(terms: Mapping[str, Any]) -> EffectiveTrials | None:
    key = "effective_trials"
    if terms.get(key) is None:
        return None
    value = _object(terms[key], key, frozenset({"basis"}), frozenset({"declared_min"}))
    basis = _choice(value["basis"], key, ("ledger", "ledger_or_declared_min"))
    declared = value.get("declared_min")
    if (declared is not None) != (basis == "ledger_or_declared_min"):
        raise _invalid(key)
    return EffectiveTrials(basis, None if declared is None else _count(declared, key))


def _plan_concentration(terms: Mapping[str, Any]) -> ConcentrationTerm | None:
    key = "concentration"
    if terms.get(key) is None:
        return None
    value = _object(terms[key], key, frozenset({"group", "max_share", "min_positive_groups"}))
    return ConcentrationTerm(
        group=_choice(value["group"], key, ("calendar_year",)),
        max_share=_ranged(value["max_share"], key, 0.0, 1.0, above=True),
        min_positive_groups=_count(value["min_positive_groups"], key, maximum=200),
    )


def _plan_gate_terms(terms: Mapping[str, Any], bps_per_turn: float) -> GateTerms:
    """The optional gate terms. An explicit null is unset, as in ``plan_enforcement``."""
    cost = _plan_cost(terms, bps_per_turn)
    return GateTerms(
        cost=cost,
        stress=_plan_stress(terms, cost),
        capacity=_plan_capacity(terms),
        min_dsr_probability=_plan_min_dsr(terms),
        concentration=_plan_concentration(terms),
    )


def evidence_series_names(scoring: Mapping[str, Any]) -> tuple[str, ...]:
    """The evidence series a gate score under a plan's raw ``scoring`` object must bind, in
    order: what the stage that writes the returns has to output beside them."""
    bps = _number(scoring.get("bps_per_turn"), "bps_per_turn", minimum=0.0)
    return _series_names(_plan_criteria(scoring), _plan_gate_terms(scoring, bps))


def _plan_declarations(terms: Mapping[str, Any]) -> tuple[PlanDeclaration, ...]:
    key = "declarations"
    entries = _entries(
        terms,
        key,
        MAX_DECLARATIONS,
        frozenset({"name", "kind", "rule_id", "basis", "max_configurations"}),
        frozenset({"name", "kind", "rule_id"}),
    )
    if entries is None:
        return ()
    declarations = []
    for item in entries:
        rule_id = item["rule_id"]
        basis = item.get("basis")
        most = item.get("max_configurations")
        if (
            item["kind"] not in DECLARATION_KINDS
            # Each optional key belongs to one kind.
            or (basis if item["kind"] == TRIAL_COUNT else most) is not None
            or not isinstance(rule_id, str)
            or not 1 <= len(rule_id) <= 200
        ):
            raise _invalid(key)
        declarations.append(
            PlanDeclaration(
                name=_identifier(item["name"], key),
                kind=item["kind"],
                rule_id=rule_id,
                basis=None if basis is None else _identifier(basis, key),
                max_configurations=None if most is None else _count(most, key),
            )
        )
    _distinct([item.name for item in declarations], key)
    return tuple(declarations)


def _plan_diagnostics(terms: Mapping[str, Any]) -> tuple[PlanDiagnostic, ...]:
    key = "diagnostics"
    entries = _entries(
        terms,
        key,
        MAX_DIAGNOSTICS,
        frozenset({"label", "bps_per_turn", "series"}),
        frozenset({"label", "bps_per_turn"}),
    )
    if entries is None:
        return ()
    diagnostics = []
    for item in entries:
        label = _identifier(item["label"], key)
        bps = _finite(item["bps_per_turn"], key)
        series = item.get("series")
        # ``gate`` would make a diagnostic read like the gate score (section 5).
        if label == "gate" or bps < 0 or (series is not None and series not in SERIES_KINDS):
            raise _invalid(key)
        diagnostics.append(PlanDiagnostic(label=label, bps_per_turn=bps, series=series))
    _distinct([item.label for item in diagnostics], key)
    return tuple(diagnostics)


def _plan_output_path(value: Any, key: str) -> str:
    """A plan output path: the rules ``scoring.gate_output`` follows (relative POSIX path, no
    empty, ``.`` or ``..`` segment, no edge whitespace), else the plan's terms are invalid."""
    from .campaign_models import folder_path_problem

    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4000
        or value != value.strip()
        or folder_path_problem(value) is not None
    ):
        raise _invalid(key)
    return value


def _plan_prerequisites(
    terms: Mapping[str, Any], diagnostics: tuple[PlanDiagnostic, ...]
) -> tuple[PlanPrerequisite, ...]:
    """The optional ``scoring.prerequisites`` (ADR 0344): 1 to 8 objects ``{label, stage,
    output, detects_edge?}``. ``label`` names one of the plan's ``scoring.diagnostics`` (each at
    most once), ``stage`` a campaign stage key and ``output`` an output path on it;
    ``detects_edge``, when present, is a boolean. Anything else fails closed as
    ``scoring_terms_missing``."""
    from .campaign_models import KEY_PATTERN

    key = "prerequisites"
    entries = _entries(
        terms,
        key,
        MAX_PREREQUISITES,
        frozenset({"label", "stage", "output", "detects_edge"}),
        frozenset({"label", "stage", "output"}),
    )
    if entries is None:
        return ()
    planned = {item.label for item in diagnostics}
    prerequisites = []
    for item in entries:
        label = _identifier(item["label"], key)
        stage = item["stage"]
        detects_edge = item.get("detects_edge")
        if (
            label not in planned
            or not isinstance(stage, str)
            or re.fullmatch(KEY_PATTERN, stage) is None
            or (detects_edge is not None and not isinstance(detects_edge, bool))
        ):
            raise _invalid(key)
        prerequisites.append(
            PlanPrerequisite(
                label=label,
                stage=stage,
                output=_plan_output_path(item["output"], key),
                detects_edge=detects_edge,
            )
        )
    _distinct([item.label for item in prerequisites], key)
    return tuple(prerequisites)


def plan_scoring_object(connection, module_id: str | None) -> tuple[str, str, Mapping[str, Any]]:
    """The experiment id, digest and raw ``scoring`` object of ``module_id``'s current locked
    plan; refused as ``plan_scoring_terms`` documents."""
    from .research_experiments import check_experiment_binding
    from .research_module_state import get_state
    from .research_modules import module_namespace
    from .store import Conflict

    if not module_id:
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING,
            "a gate score needs a campaign pinned to a research module whose locked plan "
            "declares scoring terms",
        )
    config = (get_state(connection, module_id) or {}).get("config") or {}
    ref = config.get("experiment_ref") if isinstance(config, Mapping) else None
    if not isinstance(ref, str) or "@" not in ref:
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING, f"module {module_id} has no locked plan in its config"
        )
    experiment_id, digest = ref.split("@", 1)
    try:
        version = check_experiment_binding(connection, experiment_id, digest)
        extensions = json.loads(version["content_json"]).get("extensions") or {}
    except (Conflict, ValueError, TypeError) as error:
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING, f"the module's locked plan cannot be read: {error}"
        ) from None
    extension = extensions.get(module_namespace(module_id))
    terms = extension.get(SCORING_KEY) if isinstance(extension, Mapping) else None
    if not isinstance(terms, Mapping):
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING, f"the locked plan of {module_id} declares no scoring terms"
        )
    return experiment_id, digest, terms


def plan_unscored(connection, module_id: str | None) -> bool:
    """Whether ``module_id``'s current locked plan marks ``scoring.unscored``. Any failure to
    read the plan means "not unscored", so the ordinary rules (which demand a gate stage) apply."""
    try:
        _, _, terms = plan_scoring_object(connection, module_id)
    except ScoreTermsRefused:
        return False
    return scoring_marks_unscored(terms)


def plan_scoring_terms(connection, module_id: str | None) -> PlanScoringTerms:
    """The locked plan's scoring terms for a campaign pinned to ``module_id``; refuses when the
    campaign names no module, the module's config binds no locked plan, the plan was superseded
    since, or its extension carries no ``scoring`` terms. A scored plan setting a term core does
    not enforce yet is refused too (``plan_enforcement``)."""
    experiment_id, digest, terms = plan_scoring_object(connection, module_id)
    evidence = terms.get("evidence_class")
    if evidence not in PLAN_EVIDENCE_CLASSES:
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING, "the plan's scoring.evidence_class is invalid"
        )
    per_year = terms.get("periods_per_year")
    if isinstance(per_year, bool) or not isinstance(per_year, int) or per_year < 1:
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING, "the plan's scoring.periods_per_year is invalid"
        )
    read = PlanScoringTerms(
        bps_per_turn=_number(terms.get("bps_per_turn"), "bps_per_turn", minimum=0.0),
        kill_threshold=_number(terms.get("kill_threshold"), "kill_threshold"),
        evidence_class=evidence,
        periods_per_year=per_year,
        # The bootstrap is pre-registered too, so a caller cannot search seeds (R-4).
        n_resamples=_integer(terms.get("n_resamples"), "n_resamples", 20, 5000),
        seed=_integer(terms.get("seed"), "seed", 0, None),
        experiment_id=experiment_id,
        plan_digest=digest,
        series=_plan_series(terms),
        criteria=_plan_criteria(terms),
        declarations=_plan_declarations(terms),
        diagnostics=_plan_diagnostics(terms),
        gate_stage=_plan_gate_stage(terms),
        gate_output=_plan_gate_output(terms),
        unscored=_plan_unscored(terms),
    )
    if read.gate_output is not None and read.gate_stage is None:
        # The plan model refuses this pairing; a stored plan carrying it fails closed, since
        # the path would otherwise bind on whichever gate stage matched first.
        raise ScoreTermsRefused(
            SCORING_TERMS_MISSING,
            "the plan's scoring.gate_output requires scoring.gate_stage, the stage whose "
            "output it names",
        )
    # Read after ``unscored``, so an unscored plan that sets it is refused as unscored first.
    read = replace(read, prerequisites=_plan_prerequisites(terms, read.diagnostics))
    if not read.unscored:
        read = replace(
            read,
            gate_terms=_plan_gate_terms(terms, read.bps_per_turn),
            effective_trials=_plan_effective_trials(terms),
        )
        # Last, for the same reason: terms no code applies yet must not look applied.
        problem = plan_enforcement_problem(connection, module_id)
        if problem is not None:
            raise ScoreTermsRefused(*problem)
    return read


def spent_slice_alphas(
    plan: PlanScoringTerms, spent: Mapping[str, Mapping[str, Any]], campaign_id: str
) -> dict[str, float]:
    """``{slice label: alpha}`` for the plan's slice criteria, from ``spent`` (label -> the
    program's record of spending it for this campaign). A slice that was not spent, or was
    spent for another campaign, is ``score_slice_not_spent``: its alpha is not this run's."""
    alphas: dict[str, float] = {}
    for label in plan.alpha_slices():
        record = spent.get(label)
        if record is None:
            raise ScoreTermsRefused(
                SCORE_SLICE_NOT_SPENT,
                f"the locked plan tests at error-budget slice {label!r}, which the program has "
                f"not spent for campaign {campaign_id}",
            )
        alphas[label] = float(record["alpha"])
    return alphas


def resolve_terms(requested: Mapping[str, Any], plan: PlanScoringTerms) -> dict[str, Any]:
    """The plan's terms, after refusing any requested value that differs from them."""
    chosen = {
        "bps_per_turn": plan.bps_per_turn,
        "kill_threshold": plan.kill_threshold,
        "evidence_class": plan.evidence_class,
        "periods_per_year": plan.periods_per_year,
        "n_resamples": plan.n_resamples,
        "seed": plan.seed,
    }
    for key, value in chosen.items():
        asked = requested.get(key)
        if asked is not None and asked != value:
            raise ScoreTermsRefused(
                SCORE_TERMS_DIFFER,
                f"{key} {asked!r} differs from the locked plan's {value!r}; a gate score "
                "uses the pre-registered terms",
            )
    return chosen


def planned_diagnostic_terms(
    requested: Mapping[str, Any],
    requested_series: str | None,
    plan: PlanScoringTerms,
    diagnostic: PlanDiagnostic,
) -> tuple[dict[str, Any], str]:
    """A plan-declared diagnostic's terms and series: ``bps_per_turn`` and ``series`` from the
    diagnostic (``absolute`` when it sets none), every other term from the plan. A requested
    value that differs is refused (``score_terms_differ_from_plan``), so a caller cannot
    search a planned diagnostic's cost or seed."""
    chosen = {
        "bps_per_turn": diagnostic.bps_per_turn,
        "kill_threshold": plan.kill_threshold,
        "evidence_class": plan.evidence_class,
        "periods_per_year": plan.periods_per_year,
        "n_resamples": plan.n_resamples,
        "seed": plan.seed,
    }
    series = diagnostic.series or "absolute"
    for key, value in (*chosen.items(), ("series", series)):
        asked = requested_series if key == "series" else requested.get(key)
        if asked is not None and asked != value:
            raise ScoreTermsRefused(
                SCORE_TERMS_DIFFER,
                f"{key} {asked!r} differs from the locked plan's {value!r} for diagnostic "
                f"{diagnostic.label!r}; a planned diagnostic uses the pre-registered terms",
            )
    return chosen, series
