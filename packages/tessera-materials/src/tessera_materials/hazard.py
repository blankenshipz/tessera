"""Fail-closed hazard and restricted-substance gate for synthesis proposals.

Call ``require_passing_hazard_screen`` before any synthesis proposal. A screen that is missing,
unreadable, malformed, unversioned, expired, for another subject or policy, or not passing is
refused with a code. A passing record is also recomputed from the policy, so an edited outcome
does not get through.

The package ships no substance list: the instance supplies a versioned policy from a source it
trusts and the plan pins it by digest. A pass means only that no rule of that policy matched. It
is not a safety assessment and does not replace the receiving laboratory's own review.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, StringConstraints, ValidationError, model_validator

from tessera_control.research_models import StrictResearchRequest

from .types import MaterialsRefused, Name, Sha256, Text
from .vocabulary import ELEMENT_SYMBOLS

HAZARD_SCREEN_MISSING = "materials_hazard_screen_missing"
HAZARD_SCREEN_UNREADABLE = "materials_hazard_screen_unreadable"
HAZARD_SCREEN_MALFORMED = "materials_hazard_screen_malformed"
HAZARD_SCREEN_UNVERSIONED = "materials_hazard_screen_unversioned"
HAZARD_SCREEN_EXPIRED = "materials_hazard_screen_expired"
HAZARD_SCREEN_NOT_YET_VALID = "materials_hazard_screen_not_yet_valid"
HAZARD_SCREEN_POLICY_MISMATCH = "materials_hazard_screen_policy_mismatch"
HAZARD_SCREEN_SUBJECT_MISMATCH = "materials_hazard_screen_subject_mismatch"
HAZARD_SCREEN_FAILED = "materials_hazard_screen_failed"
HAZARD_SCREEN_NOT_REPRODUCED = "materials_hazard_screen_not_reproduced"
HAZARD_RESTRICTED_SUBSTANCE = "materials_hazard_restricted_substance"

_INSTANT = "%Y-%m-%dT%H:%M:%SZ"
MAX_SCREEN_BYTES = 1_000_000


class HazardScreenRefused(MaterialsRefused):
    """The gate blocks the synthesis proposal."""


def _real_instant(value: str) -> str:
    _parse(value)
    return value


def _parse(value: str) -> datetime:
    return datetime.strptime(value, _INSTANT).replace(tzinfo=UTC)


def _element(value: str) -> str:
    if value not in ELEMENT_SYMBOLS:
        raise ValueError(f"{value!r} is not an element symbol")
    return value


Instant = Annotated[
    str,
    StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"),
    AfterValidator(_real_instant),
]
Element = Annotated[str, AfterValidator(_element)]
# A substance identifier such as a registry number or structure key; compared without case.
Identifier = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=400)
]


class HazardRule(StrictResearchRequest):
    """One rule. ``elements`` match when all are present; ``identifiers`` when any is.

    ``restricted`` blocks as a restricted substance. ``review`` blocks as a failed screen: it
    needs a new policy version or another candidate, not an override here.
    """

    rule_id: Name
    match: Literal["elements", "identifiers"]
    elements: Annotated[list[Element], Field(max_length=20)] = []  # noqa: RUF012
    identifiers: Annotated[list[Identifier], Field(max_length=100_000)] = []  # noqa: RUF012
    effect: Literal["restricted", "review"]
    reason: Text

    @model_validator(mode="after")
    def _one_kind(self) -> HazardRule:
        used, other = (
            (self.elements, self.identifiers)
            if self.match == "elements"
            else (self.identifiers, self.elements)
        )
        if not used or other:
            raise ValueError(f"rule {self.rule_id} must list {self.match} and nothing else")
        return self


class HazardScreenPolicy(StrictResearchRequest):
    policy_id: Name
    policy_version: Name
    source: Text
    issued_at: Instant
    expires_at: Instant
    # How long one screen stays valid, never past the policy's own expiry.
    screen_valid_days: Annotated[int, Field(ge=1, le=365)]
    rules: Annotated[list[HazardRule], Field(min_length=1, max_length=10_000)]

    @model_validator(mode="after")
    def _coherent(self) -> HazardScreenPolicy:
        if self.issued_at >= self.expires_at:
            raise ValueError("issued_at must be before expires_at")
        ids = [rule.rule_id for rule in self.rules]
        if len(set(ids)) != len(ids):
            raise ValueError("rule ids must be unique")
        return self

    def canonical_bytes(self) -> bytes:
        """The file to store and deliver; its sha256 is ``digest``."""
        return json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


class HazardSubject(StrictResearchRequest):
    """What a synthesis proposal would handle: the target and every precursor and expected
    by-product, by element and by identifier."""

    candidate_id: Name
    elements: Annotated[list[Element], Field(min_length=1, max_length=118)]
    identifiers: Annotated[list[Identifier], Field(max_length=1_000)] = []  # noqa: RUF012

    @property
    def digest(self) -> str:
        payload = {
            "candidate_id": self.candidate_id,
            "elements": sorted(set(self.elements)),
            "identifiers": sorted(set(self.identifiers)),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(encoded.encode()).hexdigest()


class HazardFinding(StrictResearchRequest):
    rule_id: Name
    effect: Literal["restricted", "review", "unevaluable"]
    reason: Text


class HazardScreenResult(StrictResearchRequest):
    """The record attached to a synthesis proposal."""

    schema_version: Literal["1"] = "1"
    candidate_id: Name
    subject_digest: Sha256
    policy_id: Name
    policy_version: Name
    policy_digest: Sha256
    screened_at: Instant
    expires_at: Instant
    outcome: Literal["passed", "failed", "restricted", "inconclusive"]
    findings: list[HazardFinding]

    @model_validator(mode="after")
    def _outcome_agrees(self) -> HazardScreenResult:
        if self.outcome != _outcome(self.findings):
            raise ValueError("outcome does not agree with the findings")
        if self.screened_at >= self.expires_at:
            raise ValueError("screened_at must be before expires_at")
        return self


def _outcome(findings: list[HazardFinding]) -> str:
    effects = {item.effect for item in findings}
    for effect, outcome in (
        ("restricted", "restricted"),
        ("review", "failed"),
        ("unevaluable", "inconclusive"),
    ):
        if effect in effects:
            return outcome
    return "passed"


def _utc(now: datetime | None) -> datetime:
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(UTC).replace(microsecond=0)


def evaluate_hazard_screen(
    subject: HazardSubject, policy: HazardScreenPolicy, *, now: datetime | None = None
) -> HazardScreenResult:
    """Apply every rule. An identifier rule cannot be applied to a subject that lists no
    identifiers; that is ``inconclusive``, which blocks like any other non-pass."""
    at = _utc(now)
    if at < _parse(policy.issued_at):
        raise HazardScreenRefused(HAZARD_SCREEN_NOT_YET_VALID, "the policy is not in force yet")
    if at >= _parse(policy.expires_at):
        raise HazardScreenRefused(HAZARD_SCREEN_EXPIRED, "the policy has expired")
    elements, identifiers = set(subject.elements), set(subject.identifiers)
    findings = []
    for rule in policy.rules:
        if rule.match == "elements":
            effect = rule.effect if elements.issuperset(rule.elements) else None
        elif not identifiers:
            effect = "unevaluable"
        else:
            effect = None if identifiers.isdisjoint(rule.identifiers) else rule.effect
        if effect is not None:
            findings.append(HazardFinding(rule_id=rule.rule_id, effect=effect, reason=rule.reason))
    expires = min(at + timedelta(days=policy.screen_valid_days), _parse(policy.expires_at))
    return HazardScreenResult(
        candidate_id=subject.candidate_id,
        subject_digest=subject.digest,
        policy_id=policy.policy_id,
        policy_version=policy.policy_version,
        policy_digest=policy.digest,
        screened_at=at.strftime(_INSTANT),
        expires_at=expires.strftime(_INSTANT),
        outcome=_outcome(findings),
        findings=findings,
    )


def _read(screen: Any) -> HazardScreenResult:
    if screen is None or (isinstance(screen, str | bytes) and not screen.strip()):
        raise HazardScreenRefused(HAZARD_SCREEN_MISSING, "no hazard screen is attached")
    if isinstance(screen, HazardScreenResult):
        # Validated again: a copy can carry changes that no validator saw.
        screen = screen.model_dump(mode="json", warnings=False)
    elif isinstance(screen, str | bytes):
        if len(screen) > MAX_SCREEN_BYTES:
            raise HazardScreenRefused(HAZARD_SCREEN_UNREADABLE, "the hazard screen is too large")
        try:
            screen = json.loads(screen)
        except (ValueError, RecursionError):
            raise HazardScreenRefused(
                HAZARD_SCREEN_UNREADABLE, "the hazard screen is not JSON"
            ) from None
    if not isinstance(screen, Mapping):
        raise HazardScreenRefused(HAZARD_SCREEN_UNREADABLE, "the hazard screen is not an object")
    for key in ("schema_version", "policy_version", "policy_digest"):
        if screen.get(key) in (None, ""):
            raise HazardScreenRefused(HAZARD_SCREEN_UNVERSIONED, f"the hazard screen has no {key}")
    try:
        return HazardScreenResult.model_validate(dict(screen))
    except ValidationError as error:
        first = error.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in first["loc"]) or "screen"
        raise HazardScreenRefused(
            HAZARD_SCREEN_MALFORMED, f"{where}: {first['msg']}"[:400]
        ) from None


def require_passing_hazard_screen(
    screen: Any,
    *,
    subject: HazardSubject,
    policy: HazardScreenPolicy,
    policy_digest: str,
    now: datetime | None = None,
) -> HazardScreenResult:
    """Return the validated screen, or raise ``HazardScreenRefused``.

    ``screen`` is a result, its JSON form, or None. ``policy_digest`` is the digest the locked
    plan pins; a screen or policy under any other digest is refused.
    """
    result = _read(screen)
    if policy.digest != policy_digest or (
        result.policy_id,
        result.policy_version,
        result.policy_digest,
    ) != (policy.policy_id, policy.policy_version, policy_digest):
        raise HazardScreenRefused(
            HAZARD_SCREEN_POLICY_MISMATCH, "the screen was not made under the pinned policy"
        )
    if (result.candidate_id, result.subject_digest) != (subject.candidate_id, subject.digest):
        raise HazardScreenRefused(
            HAZARD_SCREEN_SUBJECT_MISMATCH, "the screen covers another candidate or composition"
        )
    at = _utc(now)
    if at < _parse(result.screened_at):
        raise HazardScreenRefused(HAZARD_SCREEN_NOT_YET_VALID, "the screen is dated in the future")
    if at >= min(_parse(result.expires_at), _parse(policy.expires_at)):
        raise HazardScreenRefused(
            HAZARD_SCREEN_EXPIRED, f"the screen expired at {result.expires_at}"
        )
    if result.outcome != "passed":
        rules = ", ".join(item.rule_id for item in result.findings)[:200]
        code = (
            HAZARD_RESTRICTED_SUBSTANCE if result.outcome == "restricted" else HAZARD_SCREEN_FAILED
        )
        raise HazardScreenRefused(code, f"outcome {result.outcome}: {rules}")
    if evaluate_hazard_screen(subject, policy, now=_parse(result.screened_at)) != result:
        raise HazardScreenRefused(
            HAZARD_SCREEN_NOT_REPRODUCED, "applying the pinned policy gives another result"
        )
    return result
