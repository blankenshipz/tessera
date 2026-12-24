"""The locked promotion rule. Nothing here chooses a promotion; it only applies the rule.

A candidate that misses a threshold gets a decision with ``advance`` false. A request the rule
does not permit at all raises ``CascadeRefused``. The whole chain of outputs is checked and
evaluated again each time, so an earlier decision is never taken on trust. An owner release
permits physical work on a candidate that already meets the rule; it cannot replace the rule.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import StrictBool, model_validator
from tessera_materials import (
    HazardScreenPolicy,
    HazardScreenRefused,
    HazardSubject,
    require_passing_hazard_screen,
)
from tessera_materials.hazard import Instant
from tessera_materials.types import Name, Sha256, Text
from tessera_materials_structures.errors import coded

from .contracts import StageOutput, ValidityResult, check_output
from .errors import (
    FINAL_LEVEL,
    HAZARD_UNSCREENED,
    LEVEL_NOT_PASSED,
    LEVEL_SKIPPED,
    OUTPUT_REPEATED,
    OWNER_RELEASE_EXPIRED,
    OWNER_RELEASE_MISMATCH,
    OWNER_RELEASE_REQUIRED,
    RULE_MALFORMED,
    STAGE_OUTPUT_INVALID,
    STAGE_OUTPUT_MISMATCH,
    THRESHOLD_NOT_MET,
    UNLOCKED_PROMOTION,
    CascadeRefused,
    validated,
)
from .spec import (
    FINAL_LEVEL_NUMBER,
    LEVELS,
    CascadeRecord,
    CascadeSpec,
    Level,
    RiskRecord,
    load_cascade_spec,
)


class OwnerRelease(CascadeRecord):
    """The owner's decision to let one candidate go to physical work.

    It names the exact level 3 output, so it does not carry over to a later rerun. This record
    does not authenticate anyone: the instance must establish that ``released_by`` is the owner.
    """

    release_id: Name
    role: Literal["owner"]
    released_by: Name
    candidate_id: Name
    spec_digest: Sha256
    output_digest: Sha256
    released_at: Instant
    expires_at: Instant

    @model_validator(mode="after")
    def _ordered(self) -> OwnerRelease:
        if self.released_at >= self.expires_at:
            raise coded(OWNER_RELEASE_MISMATCH, "released_at must be before expires_at")
        return self


@dataclass(frozen=True)
class HazardEvidence:
    """A screen with what is needed to reproduce it. The subject must cover the target and
    every precursor and expected by-product."""

    screen: Any
    subject: HazardSubject
    policy: HazardScreenPolicy


class DecisionReason(CascadeRecord):
    code: Name
    detail: Text


class PromotionDecision(CascadeRecord):
    """What the rule says about one candidate at one level, and the risks that go with it."""

    schema_version: Literal["1"] = "1"
    spec_digest: Sha256
    rule_digest: Sha256
    candidate_id: Name
    from_level: Level
    to_level: Level
    advance: StrictBool
    reasons: tuple[DecisionReason, ...]
    output_digest: Sha256
    next_structure_digest: Sha256
    risks: tuple[RiskRecord, ...]
    risk_flags: tuple[str, ...]
    owner_release_digest: Sha256 | None = None

    @model_validator(mode="after")
    def _coherent(self) -> PromotionDecision:
        if self.to_level != self.from_level + 1:
            raise coded(LEVEL_SKIPPED, "a decision covers one step")
        if self.advance == bool(self.reasons):
            raise coded(UNLOCKED_PROMOTION, "advance does not agree with the reasons")
        released = self.owner_release_digest is not None
        if released != (self.advance and self.to_level == FINAL_LEVEL_NUMBER):
            raise coded(OWNER_RELEASE_REQUIRED, "only physical work takes, and needs, a release")
        return self


def _reasons(spec: CascadeSpec, output: StageOutput) -> tuple[DecisionReason, ...]:
    """Why the locked rule of the output's own level does not let the candidate advance."""
    found = [
        DecisionReason(code=code, detail=f"level {output.level} {output.outcome}")
        for code in output.codes
    ]
    rule = spec.stages[output.level].promotion
    if rule is None:
        raise CascadeRefused(FINAL_LEVEL, f"level {output.level} has no promotion rule")
    metrics = output.metrics
    if output.outcome != "failed":
        found += [
            DecisionReason(
                code=THRESHOLD_NOT_MET,
                detail=f"{item.metric} {metrics[item.metric]:.6g} is not"
                f" {item.comparison} {item.bound:.6g} {item.unit}",
            )
            for item in rule.thresholds
            if not item.met_by(metrics[item.metric])
        ]
    return tuple(found)


def _chain(spec: CascadeSpec, outputs: Sequence[Any], from_level: int) -> list[StageOutput]:
    """The candidate's outputs for levels 0 to ``from_level``, each following from the last."""
    by_level: dict[int, StageOutput] = {}
    for item in outputs:
        output = validated(StageOutput, item, STAGE_OUTPUT_INVALID)
        if output.level in by_level:
            raise CascadeRefused(OUTPUT_REPEATED, f"two outputs are given for level {output.level}")
        by_level[output.level] = output
    if any(level > from_level for level in by_level):
        raise CascadeRefused(STAGE_OUTPUT_MISMATCH, "an output above from_level is given")
    chain: list[StageOutput] = []
    for level in range(from_level + 1):
        output = by_level.get(level)
        if output is None:
            raise CascadeRefused(LEVEL_SKIPPED, f"the candidate has no level {level} output")
        check_output(spec, output)
        previous = chain[-1] if chain else None
        if previous is not None and output.candidate_id != previous.candidate_id:
            raise CascadeRefused(STAGE_OUTPUT_MISMATCH, "the outputs cover several candidates")
        if output.prior_output_digest != (previous.digest if previous else None):
            raise CascadeRefused(
                STAGE_OUTPUT_MISMATCH, f"level {level} does not follow from the level before it"
            )
        if previous is not None and output.structure_digest != previous.next_structure_digest:
            raise CascadeRefused(STAGE_OUTPUT_MISMATCH, f"level {level} used another structure")
        if level < from_level and (reasons := _reasons(spec, output)):
            raise CascadeRefused(LEVEL_NOT_PASSED, f"level {level}: {reasons[0].code}")
        chain.append(output)
    return chain


def _require_hazard_screen(
    spec: CascadeSpec, chain: list[StageOutput], hazard: HazardEvidence | None, now: datetime
) -> None:
    if hazard is None:
        raise CascadeRefused(HAZARD_UNSCREENED, "physical work needs a passing hazard screen")
    if hazard.subject.candidate_id != chain[0].candidate_id:
        raise CascadeRefused(HAZARD_UNSCREENED, "the hazard subject is another candidate")
    checked = chain[0].report.result
    needed = (
        set(checked.chemical_system.split("-")) if isinstance(checked, ValidityResult) else set()
    )
    missing = sorted(needed - set(hazard.subject.elements))
    if missing:
        raise CascadeRefused(HAZARD_UNSCREENED, f"the hazard subject omits {', '.join(missing)}")
    try:
        require_passing_hazard_screen(
            hazard.screen,
            subject=hazard.subject,
            policy=hazard.policy,
            policy_digest=spec.hazard_screen.policy_digest,
            now=now,
        )
    except HazardScreenRefused as error:
        raise CascadeRefused(HAZARD_UNSCREENED, str(error)) from error


def _require_owner_release(
    spec: CascadeSpec, output: StageOutput, release: Any, now: datetime
) -> OwnerRelease:
    if release is None:
        raise CascadeRefused(OWNER_RELEASE_REQUIRED, "physical work needs an owner release")
    release = validated(OwnerRelease, release, OWNER_RELEASE_REQUIRED)
    if (release.candidate_id, release.spec_digest, release.output_digest) != (
        output.candidate_id,
        spec.digest,
        output.digest,
    ):
        raise CascadeRefused(OWNER_RELEASE_MISMATCH, "the release covers other evidence")
    if now < datetime.fromisoformat(release.released_at):
        raise CascadeRefused(OWNER_RELEASE_MISMATCH, "the release is dated in the future")
    if now >= datetime.fromisoformat(release.expires_at):
        raise CascadeRefused(OWNER_RELEASE_EXPIRED, f"it expired at {release.expires_at}")
    return release


def evaluate_promotion(
    spec: CascadeSpec,
    outputs: Sequence[StageOutput],
    *,
    from_level: int,
    to_level: int,
    locked_spec_digest: str,
    rule_digest: str,
    hazard: HazardEvidence | None = None,
    owner_release: OwnerRelease | None = None,
    now: datetime | None = None,
) -> PromotionDecision:
    """Apply the locked rule to one candidate.

    ``outputs`` holds the candidate's output for every level from 0 to ``from_level``.
    ``locked_spec_digest`` is the digest the locked plan pins. ``hazard`` and ``owner_release``
    are required, and only read, for a candidate that meets the rule for level 4.
    """
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    spec = load_cascade_spec(spec)
    if spec.digest != locked_spec_digest:
        raise CascadeRefused(UNLOCKED_PROMOTION, "the spec is not the one the plan locked")
    if type(from_level) is not int or type(to_level) is not int or from_level < 0:
        raise CascadeRefused(LEVEL_SKIPPED, "levels are whole numbers from 0")
    if from_level >= FINAL_LEVEL_NUMBER:
        raise CascadeRefused(FINAL_LEVEL, f"nothing follows level {FINAL_LEVEL_NUMBER}")
    if to_level != from_level + 1:
        raise CascadeRefused(LEVEL_SKIPPED, f"level {from_level} leads only to {from_level + 1}")
    stage = spec.stages[from_level]
    if stage.promotion is None or stage.promotion.digest != rule_digest:
        raise CascadeRefused(UNLOCKED_PROMOTION, "the rule is not the locked rule for this level")

    chain = _chain(spec, outputs, from_level)
    output = chain[-1]
    reasons = _reasons(spec, output)
    release = None
    if not reasons and to_level == FINAL_LEVEL_NUMBER:
        _require_hazard_screen(spec, chain, hazard, now)
        release = _require_owner_release(spec, output, owner_release, now)
    return PromotionDecision(
        spec_digest=spec.digest,
        rule_digest=rule_digest,
        candidate_id=output.candidate_id,
        from_level=from_level,
        to_level=to_level,
        advance=not reasons,
        reasons=reasons,
        output_digest=output.digest,
        next_structure_digest=output.next_structure_digest,
        risks=stage.risks,
        risk_flags=output.risk_flags,
        owner_release_digest=release.digest if release else None,
    )


def rank_candidates(spec: CascadeSpec, outputs: Sequence[StageOutput]) -> list[str]:
    """Candidate ids that meet one level's rule, best first by its ``rank_by`` metrics.

    Ties are broken by candidate id. This is an order for reading results; it promotes nothing.
    """
    spec = load_cascade_spec(spec)
    checked = [validated(StageOutput, item, STAGE_OUTPUT_INVALID) for item in outputs]
    if not checked:
        return []
    if len({item.level for item in checked}) != 1:
        raise CascadeRefused(STAGE_OUTPUT_MISMATCH, "candidates are ranked within one level")
    if len({item.candidate_id for item in checked}) != len(checked):
        raise CascadeRefused(OUTPUT_REPEATED, "a candidate has two outputs")
    rule = spec.stages[checked[0].level].promotion
    if rule is None or not rule.rank_by:
        raise CascadeRefused(RULE_MALFORMED, "the locked rule of this level has no rank_by")
    sides = LEVELS[checked[0].level].metrics
    kept = []
    for output in checked:
        check_output(spec, output)
        if not _reasons(spec, output):
            key = [
                output.metrics[name] if sides[name][1] == "le" else -output.metrics[name]
                for name in rule.rank_by
            ]
            kept.append((key, output.candidate_id))
    return [name for _, name in sorted(kept)]
