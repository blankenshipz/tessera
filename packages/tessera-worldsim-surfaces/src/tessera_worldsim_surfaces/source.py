"""Where the REST and MCP surfaces read evidence from.

The host supplies the source. It must return only what the caller may see: these surfaces know
nothing about tenants or credentials.

Ids come from the caller, so their format is checked before the source is asked for anything.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from tessera_worldsim_eval import WorldSimEvaluationReport

from ._errors import ViewRefused
from .comparison import build_comparison_view
from .rollout import RolloutEvidence, build_rollout_evidence_view

REPORT_DIGEST_PATTERN = "^[0-9a-f]{64}$"
# Letters, digits, dot, underscore and hyphen. It starts with a letter or digit and never has two
# dots in a row. No lookahead, because not every JSON Schema validator supports it.
ROLLOUT_ID_PATTERN = r"^[A-Za-z0-9](\.?[A-Za-z0-9_-])*\.?$"
ROLLOUT_ID_MAX_LENGTH = 128


class EvidenceSource(Protocol):
    """Read-only lookups. Each returns None for something unknown or not visible.

    ``report`` is only called with 64 lowercase hex digits, and ``rollout`` only with an id that
    fits ``ROLLOUT_ID_PATTERN`` and ``ROLLOUT_ID_MAX_LENGTH``.
    """

    def report(self, report_digest: str) -> WorldSimEvaluationReport | Mapping[str, Any] | None: ...

    def rollout(self, rollout_id: str) -> RolloutEvidence | Mapping[str, Any] | None: ...


@dataclass(frozen=True)
class MappingSource:
    """Evidence already in memory: reports by digest, rollouts by the host's own id."""

    reports: Mapping[str, Any] = field(default_factory=dict)
    rollouts: Mapping[str, Any] = field(default_factory=dict)

    def report(self, report_digest: str) -> Any:
        return self.reports.get(report_digest)

    def rollout(self, rollout_id: str) -> Any:
        return self.rollouts.get(rollout_id)


def _fits(pattern: str, value: Any) -> bool:
    # ``fullmatch``, because ``$`` alone also matches before a final newline.
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def comparison_from(source: EvidenceSource, report_digests: Sequence[str]) -> dict[str, Any]:
    if len(report_digests) < 2:
        raise ViewRefused("comparison_needs_two_reports", "give at least two report digests")
    if not all(_fits(REPORT_DIGEST_PATTERN, digest) for digest in report_digests):
        raise ViewRefused("arguments_invalid", "a report digest is 64 lowercase hex digits")
    reports = []
    for digest in report_digests:
        report = source.report(digest)
        if report is None:
            raise ViewRefused("evidence_not_found", "a report was not found")
        reports.append(report)
    view = build_comparison_view(reports)
    shown = {row["report_digest"] for rows in view["model_classes"].values() for row in rows}
    if shown != set(report_digests):
        raise ViewRefused("evidence_digest_mismatch", "the source returned another report")
    return view


def rollout_from(source: EvidenceSource, rollout_id: str) -> dict[str, Any]:
    # The length is checked first, so the pattern only ever sees a short string.
    if (
        not isinstance(rollout_id, str)
        or len(rollout_id) > ROLLOUT_ID_MAX_LENGTH
        or not _fits(ROLLOUT_ID_PATTERN, rollout_id)
    ):
        raise ViewRefused(
            "arguments_invalid",
            "a rollout id is 1 to 128 letters, digits, '.', '_' or '-', starts with a letter or "
            "digit and has no '..'",
        )
    evidence = source.rollout(rollout_id)
    if evidence is None:
        raise ViewRefused("evidence_not_found", "the rollout was not found")
    return build_rollout_evidence_view(evidence) | {"rollout_id": rollout_id}
