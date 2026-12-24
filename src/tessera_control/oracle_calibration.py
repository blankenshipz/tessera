"""Calibration records that say where, and until when, an oracle may be relied on.

A calibration belongs to one project and binds one oracle version to a measured
quantity, a reference set, its observed error and a validity domain. Admission fails
closed: a missing, expired, revoked or out-of-domain calibration blocks use of the
oracle, and so does not saying which point to check.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    FiniteFloat,
    model_validator,
)

from tessera_control.oracle_journal import (
    Digest,
    FrozenDict,
    Identifier,
    OracleJournal,
    Prose,
    UtcTimestamp,
    attach_journal,
    format_utc,
    is_finite_number,
    parse_utc,
    require_unicode,
    resolve_now,
    sha256_digest,
)

LABELS_KEY = "labels"


class OracleCalibrationStatus(StrEnum):
    VALID = "valid"
    EXPIRED = "expired"
    REVOKED = "revoked"
    OUT_OF_DOMAIN = "out_of_domain"


# Spelled out so that each documented code can be found in the source.
_STATUS_CODES = {
    OracleCalibrationStatus.VALID: "calibration_valid",
    OracleCalibrationStatus.EXPIRED: "calibration_expired",
    OracleCalibrationStatus.REVOKED: "calibration_revoked",
    OracleCalibrationStatus.OUT_OF_DOMAIN: "calibration_out_of_domain",
}


def _finite(value: Any) -> Any:
    if not is_finite_number(value):
        raise ValueError("Value must be a finite number.")
    return value


def _scalar(value: Any) -> Any:
    if isinstance(value, str):
        return require_unicode(value)
    is_number = isinstance(value, int | float) and not isinstance(value, bool)
    return _finite(value) if is_number else value


FiniteNumber = Annotated[float, BeforeValidator(_finite)]
Scalar = Annotated[bool | int | FiniteFloat | str, BeforeValidator(_scalar)]


def _same(left: Any, right: Any) -> bool:
    # Python treats True == 1; a categorical value must not.
    return isinstance(left, bool) == isinstance(right, bool) and left == right


def _kind(value: Any) -> str | None:
    """Name a value's kind, or None for null, containers and non-finite numbers."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "text"
    return "number" if is_finite_number(value) else None


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NumericBounds(_Model):
    """Inclusive bounds. Either side may be open, but not both."""

    min: FiniteNumber | None = None
    max: FiniteNumber | None = None

    @model_validator(mode="before")
    @classmethod
    def _from_pair(cls, value: Any) -> Any:
        if isinstance(value, list | tuple):
            if len(value) != 2:
                raise ValueError("Numeric bounds need exactly a minimum and a maximum.")
            return {"min": value[0], "max": value[1]}
        return value

    @model_validator(mode="after")
    def _ordered(self) -> NumericBounds:
        if self.min is None and self.max is None:
            raise ValueError("Numeric bounds need a minimum or a maximum.")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("Numeric bounds must have min <= max.")
        return self

    def contains(self, value: float) -> bool:
        return (self.min is None or value >= self.min) and (self.max is None or value <= self.max)


Choices = Annotated[tuple[Scalar, ...], Field(min_length=1)]
BoundsMap = Annotated[dict[Identifier, NumericBounds], AfterValidator(FrozenDict)]
ChoicesMap = Annotated[dict[Identifier, Choices], AfterValidator(FrozenDict)]


class DomainExclusion(_Model):
    """A known-bad region inside otherwise valid bounds.

    All stated parameter conditions must hold for the exclusion to match. When
    labels are given, the point must also carry at least one of them. A parameter that
    is missing or has no usable value is unknown, and cannot rule the exclusion out.
    Neither can a value that differs in kind (boolean, number or text) from any listed
    choice: ``1`` may be another spelling of ``True``, not evidence against it.
    """

    reason: Prose
    values: ChoicesMap = Field(default_factory=FrozenDict)
    ranges: BoundsMap = Field(default_factory=FrozenDict)
    labels: tuple[Identifier, ...] = ()

    @model_validator(mode="after")
    def _has_criterion(self) -> DomainExclusion:
        if not (self.values or self.ranges or self.labels):
            raise ValueError("An exclusion needs parameter values, ranges or labels.")
        if LABELS_KEY in self.values or LABELS_KEY in self.ranges:
            raise ValueError(f"'{LABELS_KEY}' is reserved for point labels.")
        return self

    def evaluate(self, point: Mapping[str, Any], labels: tuple[str, ...]) -> str | None:
        """Return why the point is excluded, or None when the exclusion is ruled out."""
        if self.labels and not set(self.labels) & set(labels):
            return None
        unknown = []
        for name, choices in self.values.items():
            value = point.get(name)
            if any(_same(value, choice) for choice in choices):
                continue
            if any(_kind(value) != _kind(choice) for choice in choices):
                unknown.append(name)
            else:
                return None
        for name, bounds in self.ranges.items():
            if not is_finite_number(point.get(name)):
                unknown.append(name)
            elif not bounds.contains(point[name]):
                return None
        if unknown:
            return (
                "exclusion cannot be ruled out without a comparable value for "
                f"{', '.join(unknown)}: {self.reason}"
            )
        return f"point matches an exclusion: {self.reason}"


class ValidityDomain(_Model):
    """Where a calibration applies.

    Constrained parameters must be present in a point. If any exclusion uses labels,
    the point must state its labels, even as an empty list. Parameters the domain
    does not mention are not checked.
    """

    numeric_bounds: BoundsMap = Field(default_factory=FrozenDict)
    categorical_values: ChoicesMap = Field(default_factory=FrozenDict)
    exclusions: tuple[DomainExclusion, ...] = ()

    @model_validator(mode="after")
    def _distinct_parameters(self) -> ValidityDomain:
        if set(self.numeric_bounds) & set(self.categorical_values):
            raise ValueError("A parameter cannot be both numeric and categorical.")
        if LABELS_KEY in self.numeric_bounds or LABELS_KEY in self.categorical_values:
            raise ValueError(f"'{LABELS_KEY}' is reserved for point labels.")
        return self

    def evaluate_point(self, point: Mapping[str, Any]) -> tuple[bool, str | None]:
        """Return whether the point is inside the domain, and why not if it is not."""
        labels = point.get(LABELS_KEY, ())
        if isinstance(labels, str):
            labels = (labels,)
        if not isinstance(labels, list | tuple | set | frozenset) or any(
            not isinstance(label, str) for label in labels
        ):
            return False, "point labels must be text"
        for name, bounds in self.numeric_bounds.items():
            if name not in point:
                return False, f"parameter {name} is missing"
            if not is_finite_number(point[name]):
                return False, f"parameter {name} is not a finite number"
            if not bounds.contains(point[name]):
                return False, f"parameter {name} is outside its calibrated bounds"
        for name, choices in self.categorical_values.items():
            if name not in point:
                return False, f"parameter {name} is missing"
            if not any(_same(point[name], choice) for choice in choices):
                return False, f"parameter {name} is not a calibrated category"
        if LABELS_KEY not in point and any(exclusion.labels for exclusion in self.exclusions):
            return False, "labels are missing, so a label exclusion cannot be ruled out"
        for exclusion in self.exclusions:
            reason = exclusion.evaluate(point, tuple(labels))
            if reason is not None:
                return False, reason
        return True, None


class OracleCalibrationRecord(_Model):
    calibration_id: Identifier
    project_id: Identifier
    oracle_id: Identifier
    oracle_version: Identifier
    quantity: Identifier
    reference_set_digest: Digest
    error_metrics: Annotated[
        dict[Identifier, FiniteNumber], Field(min_length=1), AfterValidator(FrozenDict)
    ]
    validity_domain: ValidityDomain
    issued_at: UtcTimestamp
    expires_at: UtcTimestamp
    revoked_at: UtcTimestamp | None = None
    revocation_reason: Prose | None = None
    synthetic: bool = True

    @model_validator(mode="after")
    def _consistent(self) -> OracleCalibrationRecord:
        if parse_utc(self.expires_at) <= parse_utc(self.issued_at):
            raise ValueError("expires_at must be after issued_at.")
        if (self.revoked_at is None) != (self.revocation_reason is None):
            raise ValueError("revoked_at and revocation_reason must be set together.")
        return self

    def record_digest(self) -> str:
        """Digest of every field, so revocation changes it."""
        return sha256_digest(self.model_dump(mode="json"))

    def evaluate_status(
        self,
        now: str | datetime | None = None,
        query_point: Mapping[str, Any] | None = None,
    ) -> tuple[OracleCalibrationStatus, str]:
        """Check revocation, then expiry, then domain. Without a point, skip the bounds."""
        current = resolve_now(now)
        if self.revoked_at is not None:
            return (
                OracleCalibrationStatus.REVOKED,
                f"calibration was revoked at {self.revoked_at}: {self.revocation_reason}",
            )
        if current >= parse_utc(self.expires_at):
            return OracleCalibrationStatus.EXPIRED, f"calibration expired at {self.expires_at}"
        if current < parse_utc(self.issued_at):
            return (
                OracleCalibrationStatus.OUT_OF_DOMAIN,
                f"calibration is not in effect until {self.issued_at}",
            )
        if query_point is not None:
            inside, reason = self.validity_domain.evaluate_point(query_point)
            if not inside:
                return OracleCalibrationStatus.OUT_OF_DOMAIN, reason or "point is out of domain"
        return OracleCalibrationStatus.VALID, "calibration is valid"


class CalibrationAdmissionDecision(_Model):
    """The outcome of one check.

    ``status`` is None when no matching record exists or its domain was not checked.
    """

    admitted: bool
    code: str
    reason: str
    evaluated_at: str
    status: OracleCalibrationStatus | None = None
    calibration_id: str | None = None
    record_digest: str | None = None
    synthetic: bool | None = None


class OracleCalibrationError(Exception):
    """A calibration operation was refused."""

    def __init__(
        self, code: str, message: str, decision: CalibrationAdmissionDecision | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.decision = decision


class OracleCalibrationRegistry:
    """Durable calibration records. Callers must authorize register and revoke.

    Every operation takes the caller's authenticated ``project_id``; ``register``
    takes it from the record. Another project's record is reported as missing.
    ``journal`` is an ``OracleJournal``, or a path for a JSONL one.
    """

    def __init__(self, journal: str | os.PathLike[str] | OracleJournal) -> None:
        # Keyed by (project, calibration ID).
        self._records: dict[tuple[str, str], OracleCalibrationRecord] = {}
        self._registered_digests: dict[tuple[str, str], str] = {}
        self._journal = attach_journal(
            journal, stream="oracle_calibrations", parse=self._parse, apply=self._apply
        )

    @staticmethod
    def _parse(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        if kind not in ("calibration_registered", "calibration_revoked"):
            raise ValueError(f"Unknown calibration event {kind}.")
        return {**payload, "record": OracleCalibrationRecord.model_validate(payload["record"])}

    def _apply(self, kind: str, payload: dict[str, Any]) -> None:
        record = payload["record"]
        scope = (record.project_id, record.calibration_id)
        if kind == "calibration_registered":
            self._registered_digests[scope] = record.record_digest()
        self._records[scope] = record

    def transaction(self) -> AbstractContextManager[None]:
        """Hold the registry steady while another store acts on its answer."""
        return self._journal.transaction()

    def register(self, record: OracleCalibrationRecord) -> OracleCalibrationRecord:
        """Register once. Repeating it returns the current record and never un-revokes."""
        # model_copy skips validation, and an invalid entry would block every reopen.
        record = OracleCalibrationRecord.model_validate(record.model_dump(warnings=False))
        scope = (record.project_id, record.calibration_id)
        if record.revoked_at is not None:
            raise OracleCalibrationError(
                "calibration_revoked", "Register a calibration before revoking it."
            )
        with self._journal.transaction():
            known = self._registered_digests.get(scope)
            if known is None:
                self._journal.append(
                    "calibration_registered", {"record": record.model_dump(mode="json")}
                )
            elif known != record.record_digest():
                raise OracleCalibrationError(
                    "calibration_conflict",
                    "This calibration ID is already registered with different content.",
                )
            return self._records[scope]

    def revoke(
        self,
        calibration_id: str,
        *,
        project_id: str,
        reason: str,
        now: str | datetime | None = None,
    ) -> OracleCalibrationRecord:
        """Revoke permanently. A repeat keeps the first time and reason."""
        with self._journal.transaction():
            record = self._records.get((project_id, calibration_id))
            if record is None:
                raise OracleCalibrationError("calibration_missing", "Calibration not found.")
            if record.revoked_at is None:
                revoked = OracleCalibrationRecord.model_validate(
                    {
                        **record.model_dump(mode="json"),
                        "revoked_at": format_utc(resolve_now(now)),
                        "revocation_reason": reason,
                    }
                )
                self._journal.append(
                    "calibration_revoked", {"record": revoked.model_dump(mode="json")}
                )
            return self._records[(project_id, calibration_id)]

    def get(self, calibration_id: str, *, project_id: str) -> OracleCalibrationRecord | None:
        with self._journal.transaction():
            return self._records.get((project_id, calibration_id))

    def list_records(
        self,
        *,
        project_id: str,
        oracle_id: str | None = None,
        oracle_version: str | None = None,
        quantity: str | None = None,
    ) -> tuple[OracleCalibrationRecord, ...]:
        """Return matching records in registration order."""
        with self._journal.transaction():
            return tuple(
                record
                for record in self._records.values()
                if record.project_id == project_id
                and oracle_id in (None, record.oracle_id)
                and oracle_version in (None, record.oracle_version)
                and quantity in (None, record.quantity)
            )

    def latest_for(
        self,
        oracle_id: str,
        *,
        project_id: str,
        oracle_version: str | None = None,
        quantity: str | None = None,
    ) -> OracleCalibrationRecord | None:
        """Return the newest matching record whatever its status.

        A revoked or expired newest record is not skipped in favor of an older one.
        """
        latest = None
        for record in self.list_records(
            project_id=project_id,
            oracle_id=oracle_id,
            oracle_version=oracle_version,
            quantity=quantity,
        ):
            if latest is None or parse_utc(record.issued_at) >= parse_utc(latest.issued_at):
                latest = record
        return latest

    def check_admission(
        self,
        *,
        project_id: str,
        calibration_id: str | None = None,
        oracle_id: str | None = None,
        oracle_version: str | None = None,
        quantity: str | None = None,
        query_point: Mapping[str, Any] | None = None,
        now: str | datetime | None = None,
    ) -> CalibrationAdmissionDecision:
        """Decide whether an oracle may be used, by calibration ID or newest match.

        Without a ``query_point`` the domain cannot be checked, so nothing is admitted.
        """
        if calibration_id is None and oracle_id is None:
            raise ValueError("Name a calibration or an oracle to check.")
        current = resolve_now(now)
        if calibration_id is not None:
            record = self.get(calibration_id, project_id=project_id)
        else:
            record = self.latest_for(
                oracle_id, project_id=project_id, oracle_version=oracle_version, quantity=quantity
            )
        if record is None:
            return CalibrationAdmissionDecision(
                admitted=False,
                code="calibration_missing",
                reason="no matching calibration is registered",
                evaluated_at=format_utc(current),
                calibration_id=calibration_id,
            )
        facts = {
            "evaluated_at": format_utc(current),
            "calibration_id": record.calibration_id,
            "record_digest": record.record_digest(),
            "synthetic": record.synthetic,
        }
        if (
            oracle_id not in (None, record.oracle_id)
            or oracle_version not in (None, record.oracle_version)
            or quantity not in (None, record.quantity)
        ):
            return CalibrationAdmissionDecision(
                admitted=False,
                code="calibration_mismatch",
                reason="calibration covers a different oracle, version or quantity",
                **facts,
            )
        status, reason = record.evaluate_status(current, query_point)
        if status is OracleCalibrationStatus.VALID and query_point is None:
            return CalibrationAdmissionDecision(
                admitted=False,
                code="domain_not_checked",
                reason="no query point was given, so the validity domain was not checked",
                **facts,
            )
        return CalibrationAdmissionDecision(
            admitted=status is OracleCalibrationStatus.VALID,
            code=_STATUS_CODES[status],
            reason=reason,
            status=status,
            **facts,
        )

    def require_valid_calibration(
        self, *, project_id: str, **criteria: Any
    ) -> OracleCalibrationRecord:
        """Return the calibration, or raise with the decision that refused it.

        Takes the same keyword arguments as ``check_admission``.
        """
        with self._journal.transaction():
            decision = self.check_admission(project_id=project_id, **criteria)
            if not decision.admitted:
                raise OracleCalibrationError(
                    decision.code, f"Calibration check failed: {decision.reason}.", decision
                )
            return self._records[(project_id, decision.calibration_id)]
