"""Pure contracts for a budgeted, multi-round adaptive search series.

A campaign series is a locked envelope around successive search waves. An
acquisition stage, running elsewhere in a pinned container, proposes the next wave.
This module checks that proposal against the envelope and decides when the series
must stop. It verifies bounds and provenance, never optimizer mathematics, and it
neither launches work nor grants approval.

Rounds are numbered from zero and settle in order, so the next admissible round
index always equals the number of settled rounds.

No round, campaign or stage ever waits for an external oracle. The campaign that drafts a
request ends; the request itself is the wait; a later campaign pins the settlement artifact
as an ordinary input. An :class:`ExternalOracleLink` on the settled round records that chain.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from fractions import Fraction
from types import MappingProxyType
from typing import Any

from pydantic import ValidationError

from .campaign_models import WAVE_LABEL_PATTERN
from .campaign_wave import ExpandWave, WaveArm, expand_wave
from .digest_values import (
    NON_FINITE,
    NON_STRING_KEY,
    DigestValueError,
    contract_digest,
    decimal_string,
    tagged_value,
)
from .external_oracles import OracleSettlementArtifact

_DIGEST = re.compile(r"[0-9a-f]{64}")
_WAVE_LABEL = re.compile(WAVE_LABEL_PATTERN)
_MAX_TEXT_LENGTH = 200

CategoricalValue = str | int | bool


@dataclass(frozen=True)
class ValidationIssue:
    """One reason a proposal was refused, located as precisely as possible."""

    code: str
    message: str
    candidate_id: str | None = None
    parameter: str | None = None


class CampaignSeriesValidationError(ValueError):
    """A malformed series contract or a proposal outside its locked envelope."""

    def __init__(self, code: str, message: str, issues: tuple[ValidationIssue, ...] = ()) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.issues = issues or (ValidationIssue(code, message),)

    @property
    def reason_codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(issue.code for issue in self.issues))


class ObjectiveDirection(StrEnum):
    MAXIMIZE = "maximize"
    MINIMIZE = "minimize"


class ParameterKind(StrEnum):
    CONTINUOUS = "continuous"
    INTEGER = "integer"
    CATEGORICAL = "categorical"


class StopReason(StrEnum):
    MAX_ROUNDS_REACHED = "max_rounds_reached"
    TOTAL_BUDGET_EXHAUSTED = "total_budget_exhausted"
    WALL_CLOCK_CAP_REACHED = "wall_clock_cap_reached"
    TARGET_REACHED = "target_reached"
    CALIBRATION_FAILURE = "calibration_failure"
    DIMINISHING_RETURNS_PATIENCE = "diminishing_returns_patience"


class HistoryFlagCode(StrEnum):
    """A settled round that did not follow the locked plan, kept as an audit fact."""

    ROUND_SPEND_EXCEEDED_CAP = "round_spend_exceeded_cap"
    ROUND_CANDIDATES_EXCEEDED_CAP = "round_candidates_exceeded_cap"
    HISTORY_ACQUISITION_METHOD_VIOLATION = "history_acquisition_method_violation"
    ROUND_NOT_BOUND_TO_PLAN = "round_not_bound_to_plan"
    ROUND_SETTLEMENT_INCOMPLETE = "round_settlement_incomplete"


class SettlementState(StrEnum):
    """The closed states in which an external request has a settlement artifact."""

    SETTLED = "settled"
    CANCELED = "canceled"
    FAILED = "failed"


class FallbackReason(StrEnum):
    """Why the next round must use the locked non-adaptive method."""

    CALIBRATION_NOT_ESTABLISHED = "calibration_not_established"
    CALIBRATION_NOT_MEASURED = "calibration_not_measured"
    CALIBRATION_BELOW_MINIMUM = "calibration_below_minimum"


def _require_text(name: str, value: object) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > _MAX_TEXT_LENGTH
        or not value.isprintable()
    ):
        raise CampaignSeriesValidationError(
            "invalid_text", f"{name} must be trimmed, printable, non-empty text."
        )


def _require_digest(name: str, value: object) -> None:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise CampaignSeriesValidationError(
            "invalid_digest", f"{name} must be a lowercase hexadecimal SHA-256 digest."
        )


def _require_int(name: str, value: object, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise CampaignSeriesValidationError(
            "invalid_integer", f"{name} must be an integer of at least {minimum}."
        )


def _require_bool(name: str, value: object) -> None:
    if not isinstance(value, bool):
        raise CampaignSeriesValidationError("invalid_boolean", f"{name} must be a boolean.")


def _require_instance(name: str, value: object, expected: type) -> None:
    if not isinstance(value, expected):
        raise CampaignSeriesValidationError(
            "invalid_type", f"{name} must be a {expected.__name__}."
        )


def _require_tuple(name: str, value: object, item_type: type) -> None:
    if not isinstance(value, tuple) or not all(isinstance(item, item_type) for item in value):
        raise CampaignSeriesValidationError(
            "invalid_type", f"{name} must be a tuple of {item_type.__name__} values."
        )


def _finite_float(name: str, value: object) -> float:
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        try:
            converted = float(value)
        except OverflowError:
            converted = math.inf
        if math.isfinite(converted):
            # Adding positive zero turns -0.0 into 0.0, so equal values share a digest.
            return converted + 0.0
    raise CampaignSeriesValidationError("invalid_number", f"{name} must be a finite number.")


def _coverage(name: str, value: object) -> float:
    converted = _finite_float(name, value)
    if not 0.0 <= converted <= 1.0:
        raise CampaignSeriesValidationError(
            "invalid_coverage", f"{name} must be between zero and one."
        )
    return converted


_PARAMETER_CODES = {
    NON_FINITE: "non_finite_parameter",
    NON_STRING_KEY: "non_string_parameter_name",
}


def _canonical_parameters(parameters: Mapping[str, Any]) -> Any:
    """Return the digested form of a candidate's parameters, checked at every depth."""
    try:
        return tagged_value(parameters)
    except DigestValueError as error:
        raise CampaignSeriesValidationError(
            _PARAMETER_CODES.get(error.code, "invalid_parameter_type"),
            f"Candidate parameters have no canonical form: {error}",
        ) from error
    except RecursionError as error:
        raise CampaignSeriesValidationError(
            "invalid_parameter_type", "Candidate parameters are nested too deeply."
        ) from error


def _checked_digest(payload: dict[str, Any], code: str) -> str:
    """Digest a payload, converting values JSON cannot write into a typed error."""
    try:
        return contract_digest(payload)
    except (TypeError, ValueError, RecursionError) as error:
        raise CampaignSeriesValidationError(
            code, "A value has no canonical JSON form, such as an integer with too many digits."
        ) from error


@dataclass(frozen=True)
class ParameterBound:
    """The complete set of values one search parameter may take.

    Continuous and integer ranges are inclusive. Categorical matching also compares
    types, so ``True`` never satisfies an allowed value of ``1``.
    """

    name: str
    kind: ParameterKind
    minimum: float | int | None = None
    maximum: float | int | None = None
    allowed_values: tuple[CategoricalValue, ...] = ()
    required: bool = True

    def __post_init__(self) -> None:
        _require_text("Parameter name", self.name)
        _require_bool("Parameter required flag", self.required)
        try:
            object.__setattr__(self, "kind", ParameterKind(self.kind))
        except ValueError as error:
            raise CampaignSeriesValidationError(
                "invalid_parameter_kind", f"Parameter {self.name!r} has an unknown kind."
            ) from error
        if self.kind is ParameterKind.CATEGORICAL:
            self._check_categorical()
        else:
            self._check_range()

    def _check_categorical(self) -> None:
        if self.minimum is not None or self.maximum is not None:
            raise CampaignSeriesValidationError(
                "invalid_parameter_bound", "A categorical parameter cannot declare a range."
            )
        if (
            not isinstance(self.allowed_values, tuple)
            or not self.allowed_values
            or not all(isinstance(value, (str, int)) for value in self.allowed_values)
        ):
            raise CampaignSeriesValidationError(
                "invalid_parameter_bound",
                "A categorical parameter needs a tuple of string, integer or boolean values.",
            )
        typed = {(type(value), value) for value in self.allowed_values}
        if len(typed) != len(self.allowed_values):
            raise CampaignSeriesValidationError(
                "invalid_parameter_bound", "Categorical allowed values must be unique."
            )

    def _check_range(self) -> None:
        if self.allowed_values != ():
            raise CampaignSeriesValidationError(
                "invalid_parameter_bound", "A ranged parameter cannot declare allowed values."
            )
        if self.kind is ParameterKind.CONTINUOUS:
            # Normalize so that bounds written as 1 and 1.0 have the same digest.
            object.__setattr__(self, "minimum", _finite_float("Minimum", self.minimum))
            object.__setattr__(self, "maximum", _finite_float("Maximum", self.maximum))
        elif any(
            isinstance(bound, bool) or not isinstance(bound, int)
            for bound in (self.minimum, self.maximum)
        ):
            raise CampaignSeriesValidationError(
                "invalid_parameter_bound", "Integer parameter bounds must be integers."
            )
        if self.minimum > self.maximum:
            raise CampaignSeriesValidationError(
                "invalid_parameter_bound", "A parameter minimum cannot exceed its maximum."
            )

    def violation(self, value: object) -> tuple[str, str] | None:
        """Return a reason code and message when ``value`` is outside this bound."""
        if self.kind is ParameterKind.CATEGORICAL:
            if any(type(value) is type(item) and value == item for item in self.allowed_values):
                return None
            return "invalid_categorical_value", "Value is not one of the allowed values."
        if isinstance(value, bool):
            return "invalid_parameter_type", "A boolean is not a numeric value."
        if self.kind is ParameterKind.INTEGER:
            if not isinstance(value, int):
                return "invalid_parameter_type", "Value must be an integer."
        elif not isinstance(value, (int, float)):
            return "invalid_parameter_type", "Value must be a number."
        elif isinstance(value, float) and not math.isfinite(value):
            return "non_finite_parameter", "Value must be finite."
        if not self.minimum <= value <= self.maximum:
            return "parameter_out_of_range", "Value is outside the declared range."
        return None

    def to_payload(self) -> dict[str, Any]:
        minimum: Any = self.minimum
        maximum: Any = self.maximum
        if self.kind is ParameterKind.CONTINUOUS:
            minimum, maximum = decimal_string(minimum), decimal_string(maximum)
        return {
            "name": self.name,
            "kind": self.kind.value,
            "minimum": minimum,
            "maximum": maximum,
            # Sorted by type and text, because True and 1 compare equal.
            "allowed_values": sorted(
                self.allowed_values, key=lambda value: (type(value).__name__, value)
            ),
            "required": self.required,
        }


@dataclass(frozen=True)
class SearchSpaceSpec:
    """Declared parameters, candidate source and requestable oracle levels."""

    parameters: tuple[ParameterBound, ...]
    candidate_source: str
    allowed_oracle_levels: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_tuple("Search parameters", self.parameters, ParameterBound)
        _require_text("Candidate source", self.candidate_source)
        _require_tuple("Allowed oracle levels", self.allowed_oracle_levels, str)
        for level in self.allowed_oracle_levels:
            _require_text("Oracle level", level)
        names = {bound.name for bound in self.parameters}
        if not names or len(names) != len(self.parameters):
            raise CampaignSeriesValidationError(
                "invalid_search_space", "Search parameters must be non-empty and uniquely named."
            )
        levels = set(self.allowed_oracle_levels)
        if not levels or len(levels) != len(self.allowed_oracle_levels):
            raise CampaignSeriesValidationError(
                "invalid_search_space", "Allowed oracle levels must be non-empty and unique."
            )

    def candidate_issues(self, candidate: CandidateProposal) -> tuple[ValidationIssue, ...]:
        """Report every way a candidate falls outside the declared space."""
        issues: list[ValidationIssue] = []
        bounds = {bound.name: bound for bound in self.parameters}
        if not all(isinstance(name, str) for name in candidate.parameters):
            issues.append(
                ValidationIssue(
                    "non_string_parameter_name",
                    "Parameter names must be strings.",
                    candidate.candidate_id,
                )
            )
        unknown = candidate.parameters.keys() - bounds.keys()
        for name in sorted(name for name in unknown if isinstance(name, str)):
            issues.append(
                ValidationIssue(
                    "unknown_parameter",
                    "Parameter is not declared in the search space.",
                    candidate.candidate_id,
                    name,
                )
            )
        for name, bound in sorted(bounds.items()):
            if name not in candidate.parameters:
                if bound.required:
                    issues.append(
                        ValidationIssue(
                            "missing_required_parameter",
                            "Required parameter is absent.",
                            candidate.candidate_id,
                            name,
                        )
                    )
                continue
            violation = bound.violation(candidate.parameters[name])
            if violation is not None:
                issues.append(ValidationIssue(*violation, candidate.candidate_id, name))
        if candidate.requested_oracle_level not in self.allowed_oracle_levels:
            issues.append(
                ValidationIssue(
                    "oracle_level_not_allowed",
                    "Requested oracle level is not allowed by the series.",
                    candidate.candidate_id,
                )
            )
        return tuple(issues)

    def to_payload(self) -> dict[str, Any]:
        return {
            "parameters": [
                bound.to_payload() for bound in sorted(self.parameters, key=lambda item: item.name)
            ],
            "candidate_source": self.candidate_source,
            "allowed_oracle_levels": sorted(self.allowed_oracle_levels),
        }


@dataclass(frozen=True)
class AcquisitionConfig:
    """Locked adaptive method and the non-adaptive method that replaces it.

    ``uncertainty_calibrated`` states whether out-of-sample calibration evidence was
    already accepted when the series was locked. It governs only the first round;
    later rounds depend on the coverage measured by the latest settled round.

    ``fallback_code_digest`` may be omitted when the code identified by
    ``code_digest`` implements both methods.
    """

    method_id: str
    code_digest: str
    objective_set_digest: str
    exploration_setting: float
    uncertainty_calibrated: bool
    min_calibration_coverage: float
    fallback_method_id: str
    fallback_code_digest: str | None = None

    def __post_init__(self) -> None:
        _require_text("Acquisition method ID", self.method_id)
        _require_digest("Acquisition code digest", self.code_digest)
        _require_digest("Objective set digest", self.objective_set_digest)
        object.__setattr__(
            self,
            "exploration_setting",
            _finite_float("Exploration setting", self.exploration_setting),
        )
        _require_bool("Uncertainty calibrated flag", self.uncertainty_calibrated)
        object.__setattr__(
            self,
            "min_calibration_coverage",
            _coverage("Minimum calibration coverage", self.min_calibration_coverage),
        )
        if self.min_calibration_coverage == 0.0:
            raise CampaignSeriesValidationError(
                "invalid_coverage", "Minimum calibration coverage must be greater than zero."
            )
        _require_text("Fallback method ID", self.fallback_method_id)
        if self.fallback_method_id == self.method_id:
            raise CampaignSeriesValidationError(
                "invalid_fallback_method", "The fallback must differ from the adaptive method."
            )
        if self.fallback_code_digest is not None:
            _require_digest("Fallback code digest", self.fallback_code_digest)

    def required_method(self, *, use_fallback: bool) -> tuple[str, str]:
        """Return the only method ID and code digest admissible for a round."""
        if use_fallback:
            return self.fallback_method_id, self.fallback_code_digest or self.code_digest
        return self.method_id, self.code_digest

    def to_payload(self) -> dict[str, Any]:
        return {
            "method_id": self.method_id,
            "code_digest": self.code_digest,
            "objective_set_digest": self.objective_set_digest,
            "exploration_setting": decimal_string(self.exploration_setting),
            "uncertainty_calibrated": self.uncertainty_calibrated,
            "min_calibration_coverage": decimal_string(self.min_calibration_coverage),
            "fallback_method_id": self.fallback_method_id,
            "fallback_code_digest": self.fallback_code_digest or self.code_digest,
        }


@dataclass(frozen=True)
class SeriesLimits:
    """Hard caps on rounds, candidates, spend and elapsed time."""

    max_rounds: int
    max_candidates_per_round: int
    max_spend_cents_per_round: int
    max_total_spend_cents: int
    max_wall_clock_seconds: int

    def __post_init__(self) -> None:
        for name, value in self.to_payload().items():
            _require_int(name, value, minimum=1)
        if self.max_spend_cents_per_round > self.max_total_spend_cents:
            raise CampaignSeriesValidationError(
                "invalid_limits", "The per-round spend cap cannot exceed the total spend cap."
            )

    def to_payload(self) -> dict[str, Any]:
        return {
            "max_rounds": self.max_rounds,
            "max_candidates_per_round": self.max_candidates_per_round,
            "max_spend_cents_per_round": self.max_spend_cents_per_round,
            "max_total_spend_cents": self.max_total_spend_cents,
            "max_wall_clock_seconds": self.max_wall_clock_seconds,
        }


@dataclass(frozen=True)
class StoppingPolicy:
    """Scientific stopping conditions, applied in addition to the hard limits."""

    patience_rounds: int
    min_improvement_delta: float
    target_metric_value: float | None = None
    stop_on_calibration_failure: bool = True

    def __post_init__(self) -> None:
        _require_int("Patience rounds", self.patience_rounds, minimum=1)
        delta = _finite_float("Minimum improvement", self.min_improvement_delta)
        if delta < 0:
            raise CampaignSeriesValidationError(
                "invalid_number", "Minimum improvement cannot be negative."
            )
        object.__setattr__(self, "min_improvement_delta", delta)
        if self.target_metric_value is not None:
            object.__setattr__(
                self,
                "target_metric_value",
                _finite_float("Target metric value", self.target_metric_value),
            )
        _require_bool("Stop on calibration failure flag", self.stop_on_calibration_failure)

    def to_payload(self) -> dict[str, Any]:
        return {
            "patience_rounds": self.patience_rounds,
            "min_improvement_delta": decimal_string(self.min_improvement_delta),
            "target_metric_value": (
                None
                if self.target_metric_value is None
                else decimal_string(self.target_metric_value)
            ),
            "stop_on_calibration_failure": self.stop_on_calibration_failure,
        }


@dataclass(frozen=True)
class CampaignSeriesSpec:
    """Locked envelope that every wave of an adaptive search must stay within."""

    series_id: str
    objective_name: str
    objective_direction: ObjectiveDirection
    search_space: SearchSpaceSpec
    acquisition: AcquisitionConfig
    limits: SeriesLimits
    stopping: StoppingPolicy

    def __post_init__(self) -> None:
        _require_text("Series ID", self.series_id)
        _require_text("Objective name", self.objective_name)
        try:
            object.__setattr__(
                self, "objective_direction", ObjectiveDirection(self.objective_direction)
            )
        except ValueError as error:
            raise CampaignSeriesValidationError(
                "invalid_objective_direction", "Objective direction must be maximize or minimize."
            ) from error
        _require_instance("Search space", self.search_space, SearchSpaceSpec)
        _require_instance("Acquisition", self.acquisition, AcquisitionConfig)
        _require_instance("Limits", self.limits, SeriesLimits)
        _require_instance("Stopping policy", self.stopping, StoppingPolicy)

    def to_payload(self) -> dict[str, Any]:
        return {
            "version": 1,
            "series_id": self.series_id,
            "objective_name": self.objective_name,
            "objective_direction": self.objective_direction.value,
            "search_space": self.search_space.to_payload(),
            "acquisition": self.acquisition.to_payload(),
            "limits": self.limits.to_payload(),
            "stopping": self.stopping.to_payload(),
        }

    def canonical_digest(self) -> str:
        """Identify the envelope independently of parameter declaration order."""
        return _checked_digest(self.to_payload(), "invalid_canonical_value")

    @property
    def plan_digest(self) -> str:
        return self.canonical_digest()


@dataclass(frozen=True)
class CandidateProposal:
    """One proposed candidate.

    Parameter values come from an untrusted stage and are checked only against a
    search space, so that every problem can be reported together.
    """

    candidate_id: str
    parameters: Mapping[str, Any] = field(hash=False)
    requested_oracle_level: str
    estimated_cost_cents: int

    def __post_init__(self) -> None:
        _require_text("Candidate ID", self.candidate_id)
        _require_instance("Candidate parameters", self.parameters, Mapping)
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))
        _require_text("Requested oracle level", self.requested_oracle_level)
        _require_int("Estimated cost", self.estimated_cost_cents, minimum=0)

    def to_payload(self) -> dict[str, Any]:
        """Return the digested form, refusing parameters that have none."""
        return {
            "candidate_id": self.candidate_id,
            "parameters": _canonical_parameters(self.parameters),
            "requested_oracle_level": self.requested_oracle_level,
            "estimated_cost_cents": self.estimated_cost_cents,
        }


@dataclass(frozen=True)
class AcquisitionProposal:
    """Next wave proposed by an acquisition stage; a request, not an approval."""

    proposal_id: str
    series_id: str
    round_index: int
    acquisition_method_id: str
    acquisition_code_digest: str
    input_visible_digests: tuple[str, ...]
    candidates: tuple[CandidateProposal, ...]
    proposed_at_epoch_s: int

    def __post_init__(self) -> None:
        _require_text("Proposal ID", self.proposal_id)
        _require_text("Series ID", self.series_id)
        _require_int("Round index", self.round_index, minimum=0)
        _require_text("Acquisition method ID", self.acquisition_method_id)
        _require_digest("Acquisition code digest", self.acquisition_code_digest)
        _require_tuple("Visible input digests", self.input_visible_digests, str)
        for digest in self.input_visible_digests:
            _require_digest("Visible input digest", digest)
        _require_tuple("Candidates", self.candidates, CandidateProposal)
        _require_int("Proposal time", self.proposed_at_epoch_s, minimum=0)

    @property
    def estimated_cost_cents(self) -> int:
        return sum(candidate.estimated_cost_cents for candidate in self.candidates)

    def proposal_digest(self) -> str:
        """Digest the proposal, refusing values with no canonical JSON form.

        Candidates and inputs are sets, so the order in which they are listed is ignored.
        """
        # The content digest orders repeated candidate IDs, which validation refuses.
        candidates = sorted(
            (candidate.to_payload() for candidate in self.candidates),
            key=lambda item: (
                item["candidate_id"],
                _checked_digest(item, "invalid_parameter_type"),
            ),
        )
        return _checked_digest(
            {
                "version": 1,
                "proposal_id": self.proposal_id,
                "series_id": self.series_id,
                "round_index": self.round_index,
                "acquisition_method_id": self.acquisition_method_id,
                "acquisition_code_digest": self.acquisition_code_digest,
                "input_visible_digests": sorted(self.input_visible_digests),
                "candidates": candidates,
                "proposed_at_epoch_s": self.proposed_at_epoch_s,
            },
            "invalid_parameter_type",
        )


@dataclass(frozen=True)
class ExternalOracleLink:
    """How one round got results from an oracle that Tessera cannot run itself.

    The drafting campaign ended and its receipt names the request. The request waited on its
    own. The scoring campaign then pinned the settlement artifact as an ordinary input. Only a
    closed request has an artifact, so an open one cannot be described here.

    ``scoring_input_digests`` are the inputs the scoring campaign pinned.
    ``settled_cost_cents`` is the request's actual cost, already part of the round's spend.
    Build a link with :meth:`from_settlement`, which reads the facts from the artifact.
    """

    drafting_campaign_id: str
    drafting_receipt_digest: str
    request_id: str
    request_digest: str
    protocol_digest: str
    settlement_state: SettlementState
    settlement_artifact_digest: str
    missing_item_ids: tuple[str, ...]
    synthetic: bool
    scoring_campaign_id: str
    scoring_receipt_digest: str
    scoring_input_digests: tuple[str, ...]
    settled_cost_cents: int

    def __post_init__(self) -> None:
        for name in ("drafting_campaign_id", "request_id", "scoring_campaign_id"):
            _require_text(name, getattr(self, name))
        for name in (
            "drafting_receipt_digest",
            "request_digest",
            "protocol_digest",
            "settlement_artifact_digest",
            "scoring_receipt_digest",
        ):
            _require_digest(name, getattr(self, name))
        try:
            object.__setattr__(self, "settlement_state", SettlementState(self.settlement_state))
        except ValueError as error:
            raise CampaignSeriesValidationError(
                "settlement_not_final", "Only a closed external request can settle a round."
            ) from error
        _require_tuple("Missing item IDs", self.missing_item_ids, str)
        for item_id in self.missing_item_ids:
            _require_text("Missing item ID", item_id)
        _require_bool("Synthetic flag", self.synthetic)
        _require_tuple("Scoring input digests", self.scoring_input_digests, str)
        for digest in self.scoring_input_digests:
            _require_digest("Scoring input digest", digest)
        _require_int("Settled cost", self.settled_cost_cents, minimum=0)
        self._check_chain()

    def _check_chain(self) -> None:
        if len(set(self.missing_item_ids)) != len(self.missing_item_ids):
            raise CampaignSeriesValidationError(
                "settlement_items_mismatch", "Missing item IDs must be unique."
            )
        if (self.settlement_state is SettlementState.SETTLED) == bool(self.missing_item_ids):
            raise CampaignSeriesValidationError(
                "settlement_items_mismatch",
                "A settled request has no missing items, and one the owner closed must list them.",
            )
        if (
            self.drafting_campaign_id == self.scoring_campaign_id
            or self.drafting_receipt_digest == self.scoring_receipt_digest
        ):
            raise CampaignSeriesValidationError(
                "scoring_campaign_not_separate",
                "The campaign that drafted a request ends before another one scores its result.",
            )
        if self.settlement_artifact_digest not in self.scoring_input_digests:
            raise CampaignSeriesValidationError(
                "settlement_not_pinned",
                "The scoring campaign did not pin the request's settlement artifact.",
            )

    @classmethod
    def from_settlement(
        cls,
        artifact: OracleSettlementArtifact,
        *,
        drafting_campaign_id: str,
        drafting_receipt_digest: str,
        scoring_campaign_id: str,
        scoring_receipt_digest: str,
        scoring_input_digests: tuple[str, ...],
        settled_cost_cents: int,
    ) -> ExternalOracleLink:
        """Link two campaigns through a settlement artifact, whose digest is recomputed."""
        _require_instance("Settlement artifact", artifact, OracleSettlementArtifact)
        return cls(
            drafting_campaign_id=drafting_campaign_id,
            drafting_receipt_digest=drafting_receipt_digest,
            request_id=artifact.request_id,
            request_digest=artifact.request_digest,
            protocol_digest=artifact.protocol_digest,
            settlement_state=SettlementState(artifact.state),
            settlement_artifact_digest=artifact.artifact_digest(),
            missing_item_ids=tuple(artifact.missing_items),
            synthetic=artifact.synthetic,
            scoring_campaign_id=scoring_campaign_id,
            scoring_receipt_digest=scoring_receipt_digest,
            scoring_input_digests=scoring_input_digests,
            settled_cost_cents=settled_cost_cents,
        )


@dataclass(frozen=True)
class SeriesRound:
    """Settled facts for one round.

    ``best_metric_value`` is absent when the round produced no usable measurement.
    ``calibration_coverage`` is measured on data the acquisition model was not fitted
    to, and is absent when it was not measured.

    ``series_plan_digest`` names the locked plan the round ran under. A round bound to
    another plan is rejected; a round without a binding is flagged in the history.

    ``best_metric_level`` is the oracle level that measured the best metric, and is required
    with it. ``wave_label`` names the campaign wave the round ran as. ``external_oracle``
    links the round's campaigns through an external request, when it used one. A round is
    recorded only once it has settled, so there is no waiting state.
    """

    round_index: int
    proposal_digest: str
    experiments_locked: int
    campaigns_run: int
    candidates_considered: int
    spend_cents: int
    wall_clock_seconds: int
    best_metric_value: float | None
    calibration_coverage: float | None
    used_fallback_acquisition: bool
    settled_at_epoch_s: int
    series_plan_digest: str | None = None
    best_metric_level: str | None = None
    wave_label: str | None = None
    external_oracle: ExternalOracleLink | None = None

    def __post_init__(self) -> None:
        _require_digest("Proposal digest", self.proposal_digest)
        if self.series_plan_digest is not None:
            _require_digest("Series plan digest", self.series_plan_digest)
        for name in (
            "round_index",
            "experiments_locked",
            "campaigns_run",
            "candidates_considered",
            "spend_cents",
            "wall_clock_seconds",
            "settled_at_epoch_s",
        ):
            _require_int(name, getattr(self, name), minimum=0)
        if self.best_metric_value is not None:
            object.__setattr__(
                self,
                "best_metric_value",
                _finite_float("Best metric value", self.best_metric_value),
            )
        if self.calibration_coverage is not None:
            object.__setattr__(
                self,
                "calibration_coverage",
                _coverage("Calibration coverage", self.calibration_coverage),
            )
        _require_bool("Fallback acquisition flag", self.used_fallback_acquisition)
        if self.best_metric_level is not None:
            _require_text("Best metric level", self.best_metric_level)
        if (self.best_metric_value is None) != (self.best_metric_level is None):
            raise CampaignSeriesValidationError(
                "metric_level_mismatch", "A best metric and its oracle level go together."
            )
        if self.wave_label is not None and (
            not isinstance(self.wave_label, str) or _WAVE_LABEL.fullmatch(self.wave_label) is None
        ):
            raise CampaignSeriesValidationError(
                "invalid_wave_label", "The wave label is not one a campaign wave can have."
            )
        if self.external_oracle is not None:
            self._check_external_oracle(self.external_oracle)

    def _check_external_oracle(self, link: ExternalOracleLink) -> None:
        _require_instance("External oracle link", link, ExternalOracleLink)
        if self.campaigns_run < 2:
            raise CampaignSeriesValidationError(
                "external_round_accounting",
                "A round with an external request ran a drafting and a scoring campaign.",
            )
        if link.settled_cost_cents > self.spend_cents:
            raise CampaignSeriesValidationError(
                "external_round_accounting",
                "The round's spend must include the external request's settled cost.",
            )


@dataclass(frozen=True)
class AttemptAccounting:
    """Cumulative attempts that must accompany any best-of-many result."""

    experiments_locked: int = 0
    campaigns_run: int = 0
    candidates_considered: int = 0

    def __post_init__(self) -> None:
        _require_int("Experiments locked", self.experiments_locked, minimum=0)
        _require_int("Campaigns run", self.campaigns_run, minimum=0)
        _require_int("Candidates considered", self.candidates_considered, minimum=0)

    @classmethod
    def from_rounds(cls, rounds: Sequence[SeriesRound]) -> AttemptAccounting:
        return cls(
            experiments_locked=sum(item.experiments_locked for item in rounds),
            campaigns_run=sum(item.campaigns_run for item in rounds),
            candidates_considered=sum(item.candidates_considered for item in rounds),
        )


@dataclass(frozen=True)
class HistoryFlag:
    """One way a settled round departed from the locked plan."""

    code: HistoryFlagCode
    round_index: int
    message: str


@dataclass(frozen=True)
class StoppingDecision:
    """Every triggered stop reason and what remains of the locked envelope.

    Remaining amounts never go below zero; ``total_spend_cents`` retains the actual
    spend even when it exceeds the cap. ``history_flags`` reports settled rounds that
    broke the plan. The flags neither stop the series nor change the recorded facts.
    """

    plan_digest: str

    should_stop: bool
    reasons: tuple[StopReason, ...]
    total_spend_cents: int
    remaining_budget_cents: int
    remaining_rounds: int
    remaining_wall_clock_seconds: int
    best_metric_value: float | None
    attempt_accounting: AttemptAccounting
    next_round_requires_fallback: bool
    fallback_reason: FallbackReason | None
    history_flags: tuple[HistoryFlag, ...]


@dataclass(frozen=True)
class ValidationResult:
    """Outcome of checking one proposal against one exact plan.

    ``proposal_digest`` is present only when valid. ``cost_floor_digest`` identifies
    the control plane's price floors, and is absent when none were enforced.
    """

    plan_digest: str
    cost_floor_digest: str | None
    valid: bool
    issues: tuple[ValidationIssue, ...]
    proposal_digest: str | None
    estimated_cost_cents: int
    uses_fallback_acquisition: bool
    fallback_reason: FallbackReason | None
    history_flags: tuple[HistoryFlag, ...]

    @property
    def reason_codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(issue.code for issue in self.issues))

    def raise_for_issues(self) -> None:
        if self.issues:
            raise CampaignSeriesValidationError(
                self.issues[0].code,
                f"Proposal refused with {len(self.issues)} issue(s): {self.issues[0].message}",
                self.issues,
            )


def required_fallback_reason(
    spec: CampaignSeriesSpec, rounds: Sequence[SeriesRound]
) -> FallbackReason | None:
    """Return why the next round must be non-adaptive, or None when adaptive is earned.

    A missing measurement on the latest settled round is treated as unproven: an older
    passing measurement does not describe the current acquisition model.
    """
    if not rounds:
        if spec.acquisition.uncertainty_calibrated:
            return None
        return FallbackReason.CALIBRATION_NOT_ESTABLISHED
    coverage = rounds[-1].calibration_coverage
    if coverage is None:
        return FallbackReason.CALIBRATION_NOT_MEASURED
    if coverage < spec.acquisition.min_calibration_coverage:
        return FallbackReason.CALIBRATION_BELOW_MINIMUM
    return None


def _gain(direction: ObjectiveDirection, value: float, reference: float) -> Fraction:
    """Improvement in exact decimal terms, so 0.3 improves on 0.2 by exactly 0.1."""
    difference = Fraction(repr(value)) - Fraction(repr(reference))
    return difference if direction is ObjectiveDirection.MAXIMIZE else -difference


def _longest_stale_run(spec: CampaignSeriesSpec, rounds: Sequence[SeriesRound]) -> int:
    """Return the longest run of consecutive rounds without a sufficient improvement.

    The longest run is used, not the latest, so a round settled after the series had to stop
    can never make it admissible again.

    The reference moves only on a sufficient improvement, so several small gains can
    together count as one. The first measurement sets the reference, and a round with
    no measurement counts as no improvement.
    """
    minimum = Fraction(repr(spec.stopping.min_improvement_delta))
    reference: float | None = None
    stale = longest = 0
    for item in rounds:
        value = item.best_metric_value
        if value is not None:
            gain = None if reference is None else _gain(spec.objective_direction, value, reference)
            if gain is None or (gain > 0 and gain >= minimum):
                reference = value
                stale = 0
                continue
        stale += 1
        longest = max(longest, stale)
    return longest


def _require_settled_sequence(
    spec: CampaignSeriesSpec, rounds: Sequence[SeriesRound], plan_digest: str
) -> None:
    levels: set[str] = set()
    for expected, item in enumerate(rounds):
        _require_instance("Settled round", item, SeriesRound)
        if item.round_index != expected:
            raise CampaignSeriesValidationError(
                "round_sequence_invalid",
                "Settled rounds must be ordered and contiguous from round zero.",
            )
        if expected and item.settled_at_epoch_s < rounds[expected - 1].settled_at_epoch_s:
            raise CampaignSeriesValidationError(
                "round_sequence_invalid", f"Round {expected} settled before the round it follows."
            )
        if item.series_plan_digest not in (None, plan_digest):
            raise CampaignSeriesValidationError(
                "round_plan_mismatch", f"Round {expected} was settled under a different plan."
            )
        if item.best_metric_level is not None:
            levels.add(item.best_metric_level)
    if not levels <= set(spec.search_space.allowed_oracle_levels):
        raise CampaignSeriesValidationError(
            "oracle_level_not_allowed", "A round was measured at a level the series does not allow."
        )
    if len(levels) > 1:
        raise CampaignSeriesValidationError(
            "fidelity_mixed", "Best metrics from different oracle levels cannot be compared."
        )
    _require_distinct_evidence(rounds)


def _require_distinct_evidence(rounds: Sequence[SeriesRound]) -> None:
    """Refuse a history that counts one proposal, wave, request or campaign twice."""
    links = [item.external_oracle for item in rounds if item.external_oracle is not None]
    for code, values in (
        ("round_proposal_reused", [item.proposal_digest for item in rounds]),
        ("round_wave_reused", [item.wave_label for item in rounds if item.wave_label is not None]),
        ("external_request_reused", [link.request_id for link in links]),
        ("external_request_reused", [link.request_digest for link in links]),
        ("settlement_artifact_reused", [link.settlement_artifact_digest for link in links]),
        (
            "round_campaign_reused",
            [
                campaign_id
                for link in links
                for campaign_id in (link.drafting_campaign_id, link.scoring_campaign_id)
            ],
        ),
    ):
        if len(set(values)) != len(values):
            raise CampaignSeriesValidationError(code, "Two settled rounds name the same evidence.")


def _history_flags(
    spec: CampaignSeriesSpec, rounds: Sequence[SeriesRound]
) -> tuple[HistoryFlag, ...]:
    """Recheck each settled round against the limits and method that applied to it."""
    limits = spec.limits
    flags: list[HistoryFlag] = []

    def flag(code: HistoryFlagCode, message: str) -> None:
        flags.append(HistoryFlag(code, index, message))

    for index, item in enumerate(rounds):
        if item.spend_cents > limits.max_spend_cents_per_round:
            flag(
                HistoryFlagCode.ROUND_SPEND_EXCEEDED_CAP,
                "Recorded spend exceeds the per-round spend cap.",
            )
        if item.candidates_considered > limits.max_candidates_per_round:
            flag(
                HistoryFlagCode.ROUND_CANDIDATES_EXCEEDED_CAP,
                "Recorded candidates exceed the per-round candidate limit.",
            )
        needs_fallback = required_fallback_reason(spec, rounds[:index]) is not None
        if item.used_fallback_acquisition is not needs_fallback:
            required = "fallback" if needs_fallback else "adaptive"
            flag(
                HistoryFlagCode.HISTORY_ACQUISITION_METHOD_VIOLATION,
                f"The {required} method was required but not used.",
            )
        if item.series_plan_digest is None:
            flag(
                HistoryFlagCode.ROUND_NOT_BOUND_TO_PLAN,
                "The round does not name the plan it ran under.",
            )
        if item.external_oracle is not None and item.external_oracle.missing_item_ids:
            missing = len(item.external_oracle.missing_item_ids)
            flag(
                HistoryFlagCode.ROUND_SETTLEMENT_INCOMPLETE,
                f"The external request closed with {missing} item(s) missing.",
            )
    return tuple(flags)


def evaluate_series_stopping(
    spec: CampaignSeriesSpec,
    rounds: Sequence[SeriesRound],
    *,
    elapsed_wall_clock_seconds: int,
) -> StoppingDecision:
    """Report every triggered stop reason for the settled rounds.

    Rounds run in sequence, so elapsed time is never taken to be less than their
    recorded total. A calibration failure is an adaptive round whose measured coverage
    fell below the locked minimum; low coverage during a fallback round only keeps the
    series on the fallback method. Settled rounds that broke the plan are flagged.
    """
    _require_int("Elapsed wall clock", elapsed_wall_clock_seconds, minimum=0)
    plan_digest = spec.plan_digest
    _require_settled_sequence(spec, rounds, plan_digest)
    limits, stopping = spec.limits, spec.stopping
    maximize = spec.objective_direction is ObjectiveDirection.MAXIMIZE

    spend = sum(item.spend_cents for item in rounds)
    elapsed = max(elapsed_wall_clock_seconds, sum(item.wall_clock_seconds for item in rounds))
    metrics = [item.best_metric_value for item in rounds if item.best_metric_value is not None]
    best = (max(metrics) if maximize else min(metrics)) if metrics else None

    reasons: list[StopReason] = []
    if len(rounds) >= limits.max_rounds:
        reasons.append(StopReason.MAX_ROUNDS_REACHED)
    if spend >= limits.max_total_spend_cents:
        reasons.append(StopReason.TOTAL_BUDGET_EXHAUSTED)
    if elapsed >= limits.max_wall_clock_seconds:
        reasons.append(StopReason.WALL_CLOCK_CAP_REACHED)
    target = stopping.target_metric_value
    if best is not None and target is not None:
        if best >= target if maximize else best <= target:
            reasons.append(StopReason.TARGET_REACHED)
    if stopping.stop_on_calibration_failure and any(
        not item.used_fallback_acquisition
        and item.calibration_coverage is not None
        and item.calibration_coverage < spec.acquisition.min_calibration_coverage
        for item in rounds
    ):
        reasons.append(StopReason.CALIBRATION_FAILURE)
    if _longest_stale_run(spec, rounds) >= stopping.patience_rounds:
        reasons.append(StopReason.DIMINISHING_RETURNS_PATIENCE)

    fallback_reason = required_fallback_reason(spec, rounds)
    return StoppingDecision(
        plan_digest=plan_digest,
        should_stop=bool(reasons),
        reasons=tuple(reasons),
        total_spend_cents=spend,
        remaining_budget_cents=max(0, limits.max_total_spend_cents - spend),
        remaining_rounds=max(0, limits.max_rounds - len(rounds)),
        remaining_wall_clock_seconds=max(0, limits.max_wall_clock_seconds - elapsed),
        best_metric_value=best,
        attempt_accounting=AttemptAccounting.from_rounds(rounds),
        next_round_requires_fallback=fallback_reason is not None,
        fallback_reason=fallback_reason,
        history_flags=_history_flags(spec, rounds),
    )


def _checked_cost_floors(
    spec: CampaignSeriesSpec, floors: Mapping[str, int] | None
) -> tuple[dict[str, int], str | None]:
    """Copy the price floors and digest them, requiring one for every allowed level."""
    if floors is None:
        return {}, None
    _require_instance("Oracle level cost floors", floors, Mapping)
    checked = dict(floors)
    for level, cents in checked.items():
        _require_text("Cost floor oracle level", level)
        _require_int("Oracle level cost floor", cents, minimum=0)
    missing = sorted(set(spec.search_space.allowed_oracle_levels) - checked.keys())
    if missing:
        raise CampaignSeriesValidationError(
            "cost_floor_missing", f"No cost floor was supplied for: {', '.join(missing)}."
        )
    payload = {"version": 1, "oracle_level_min_cost_cents": checked}
    return checked, _checked_digest(payload, "invalid_canonical_value")


def validate_acquisition_proposal(
    spec: CampaignSeriesSpec,
    proposal: AcquisitionProposal,
    *,
    settled_rounds: Sequence[SeriesRound],
    visible_result_digests: Collection[str] = (),
    elapsed_wall_clock_seconds: int,
    outstanding_request_digests: Collection[str],
    oracle_level_min_cost_cents: Mapping[str, int] | None,
) -> ValidationResult:
    """Check a proposed wave against the locked envelope and report every issue.

    ``visible_result_digests`` is the control plane's own list of results the
    acquisition stage was allowed to read. It is empty by default, so an input that
    the caller has not vouched for is refused. Only declared inputs can be checked: an
    undeclared read inside the acquisition container is invisible here.

    The other facts have no default, because assuming one would disable a check:

    - ``settled_rounds`` is the whole history, on which every cap depends.
    - ``elapsed_wall_clock_seconds`` drives the wall-clock cap. It includes any time an
      external request was open.
    - ``outstanding_request_digests`` names the series' external requests that are not
      closed. While there is one, its round has not settled, so nothing may be proposed.
    - ``oracle_level_min_cost_cents`` holds the control plane's own lowest price for each
      oracle level. Passing ``None`` states that there is none, and the budget checks then
      rely entirely on the proposer's cost estimates.
    """
    outstanding = frozenset(outstanding_request_digests)
    for digest in outstanding:
        _require_digest("Outstanding request digest", digest)
    cost_floors, cost_floor_digest = _checked_cost_floors(spec, oracle_level_min_cost_cents)
    decision = evaluate_series_stopping(
        spec, settled_rounds, elapsed_wall_clock_seconds=elapsed_wall_clock_seconds
    )
    limits = spec.limits
    issues: list[ValidationIssue] = []

    def refuse(code: str, message: str, candidate_id: str | None = None) -> None:
        issues.append(ValidationIssue(code, message, candidate_id))

    if proposal.series_id != spec.series_id:
        refuse("series_mismatch", "Proposal belongs to a different series.")
    if decision.should_stop:
        reasons = ", ".join(reason.value for reason in decision.reasons)
        refuse("series_stopped", f"The series must stop: {reasons}.")
    if outstanding:
        refuse(
            "external_request_outstanding",
            f"The current round still has {len(outstanding)} open external request(s).",
        )
    if proposal.round_index >= limits.max_rounds:
        refuse("round_index_out_of_range", "Round index exceeds the maximum number of rounds.")
    if proposal.round_index != len(settled_rounds):
        refuse("round_index_mismatch", f"The next round index is {len(settled_rounds)}.")

    method_id, code_digest = spec.acquisition.required_method(
        use_fallback=decision.next_round_requires_fallback
    )
    if proposal.acquisition_method_id != method_id:
        if decision.fallback_reason is not None:
            refuse(
                "fallback_acquisition_required",
                f"The fallback method is required: {decision.fallback_reason.value}.",
            )
        else:
            refuse("acquisition_method_mismatch", "Method is not the locked acquisition method.")
    if proposal.acquisition_code_digest != code_digest:
        refuse("acquisition_code_digest_mismatch", "Code digest is not the locked digest.")

    if len(set(proposal.input_visible_digests)) != len(proposal.input_visible_digests):
        refuse("duplicate_input_digest", "Input digests must be unique.")
    if not set(proposal.input_visible_digests) <= set(visible_result_digests):
        refuse("input_not_visible", "Proposal used an input that is not a visible result.")
    if (
        proposal.round_index > 0
        and not decision.next_round_requires_fallback
        and not proposal.input_visible_digests
    ):
        refuse("adaptive_inputs_required", "A later adaptive round must declare its inputs.")

    if not proposal.candidates:
        refuse("no_candidates", "A proposal needs at least one candidate.")
    if len(proposal.candidates) > limits.max_candidates_per_round:
        refuse("too_many_candidates", "Proposal exceeds the per-round candidate limit.")
    before_candidates = len(issues)
    seen: set[str] = set()
    for candidate in proposal.candidates:
        if candidate.candidate_id in seen:
            refuse("duplicate_candidate_id", "Candidate ID is repeated.", candidate.candidate_id)
        seen.add(candidate.candidate_id)
        issues.extend(spec.search_space.candidate_issues(candidate))
        floor = cost_floors.get(candidate.requested_oracle_level, 0)
        if candidate.estimated_cost_cents < floor:
            refuse(
                "estimated_cost_below_floor",
                "Estimated cost is below the control plane's minimum for the oracle level.",
                candidate.candidate_id,
            )
    # Reported by candidate, whatever order the proposal lists them in.
    issues[before_candidates:] = sorted(
        issues[before_candidates:],
        key=lambda issue: (
            issue.candidate_id or "",
            issue.parameter or "",
            issue.code,
            issue.message,
        ),
    )

    cost = proposal.estimated_cost_cents
    if cost > limits.max_spend_cents_per_round:
        refuse("round_budget_exceeded", "Estimated cost exceeds the per-round spend cap.")
    if cost > decision.remaining_budget_cents:
        refuse("total_budget_exceeded", "Estimated cost exceeds the remaining series budget.")

    return ValidationResult(
        plan_digest=decision.plan_digest,
        cost_floor_digest=cost_floor_digest,
        valid=not issues,
        issues=tuple(issues),
        proposal_digest=None if issues else proposal.proposal_digest(),
        estimated_cost_cents=cost,
        uses_fallback_acquisition=decision.next_round_requires_fallback,
        fallback_reason=decision.fallback_reason,
        history_flags=decision.history_flags,
    )


def require_valid_proposal(
    spec: CampaignSeriesSpec,
    proposal: AcquisitionProposal,
    *,
    settled_rounds: Sequence[SeriesRound],
    visible_result_digests: Collection[str] = (),
    elapsed_wall_clock_seconds: int,
    outstanding_request_digests: Collection[str],
    oracle_level_min_cost_cents: Mapping[str, int] | None,
) -> ValidationResult:
    """Validate a proposal and raise with every reason code when it is refused."""
    result = validate_acquisition_proposal(
        spec,
        proposal,
        settled_rounds=settled_rounds,
        visible_result_digests=visible_result_digests,
        elapsed_wall_clock_seconds=elapsed_wall_clock_seconds,
        outstanding_request_digests=outstanding_request_digests,
        oracle_level_min_cost_cents=oracle_level_min_cost_cents,
    )
    result.raise_for_issues()
    return result


def proposal_wave_request(
    spec: CampaignSeriesSpec,
    proposal: AcquisitionProposal,
    result: ValidationResult,
    *,
    template: Mapping[str, Any],
    wave_label: str,
    seeds: Sequence[int],
) -> ExpandWave:
    """Turn a validated proposal into the campaign-wave request that would run it.

    Each candidate becomes one arm: its ID is the arm name and its parameters fill the
    template. The wave's budget ceiling is the proposal's estimated cost. The request is
    checked with ``campaign_wave.expand_wave``, whose problems are raised together as
    ``wave_invalid``. Nothing is submitted, and submitting a wave still approves nothing.

    A wave has no field for an oracle level, so a proposal that mixes levels is refused
    instead of losing them. The template must be the one for the proposal's level.
    """
    if (
        not result.valid
        or result.plan_digest != spec.plan_digest
        or result.proposal_digest != proposal.proposal_digest()
    ):
        raise CampaignSeriesValidationError(
            "proposal_not_validated", "The result does not validate this proposal and plan."
        )
    if len({candidate.requested_oracle_level for candidate in proposal.candidates}) != 1:
        raise CampaignSeriesValidationError(
            "wave_mixes_oracle_levels", "One wave runs candidates of one oracle level."
        )
    continuous = {
        bound.name
        for bound in spec.search_space.parameters
        if bound.kind is ParameterKind.CONTINUOUS
    }
    try:
        body = ExpandWave(
            template=dict(template),
            wave_label=wave_label,
            arms=[
                WaveArm(
                    name=candidate.candidate_id,
                    # Candidates with one digest must render to one text, so 1 and 1.0 agree.
                    params={
                        name: _finite_float(name, value) if name in continuous else value
                        for name, value in sorted(candidate.parameters.items())
                    },
                )
                for candidate in sorted(proposal.candidates, key=lambda item: item.candidate_id)
            ],
            seeds=list(seeds),
            wave_budget_ceiling=proposal.estimated_cost_cents,
        )
    except ValidationError as error:
        raise CampaignSeriesValidationError(
            "wave_invalid",
            "The proposal does not fit a campaign wave.",
            tuple(
                ValidationIssue(
                    "wave_invalid",
                    f"{'.'.join(str(part) for part in found['loc'])}: {found['msg']}",
                )
                for found in error.errors(include_input=False, include_url=False)
            ),
        ) from error
    _, problems = expand_wave(body)
    if problems:
        raise CampaignSeriesValidationError(
            "wave_invalid",
            f"The wave has {len(problems)} problem(s): {problems[0]['message']}",
            tuple(
                ValidationIssue(problem["code"], problem["message"], problem.get("arm"))
                for problem in problems
            ),
        )
    return body
