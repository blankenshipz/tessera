"""Experimental data is never gate evidence (adversarial review F-B4).

A label ending in ``licensed_labels.EXPERIMENTAL_LABEL_SUFFIX`` marks data whose producer is not yet
fit for research (the experimental security master). A stage that is gate evidence (it carries
``gate_evidence``, a gate experiment binding names it, or it is the holdout stage of a
plan-sealed snapshot) is refused if any of its inputs carries
such a label, directly or through lineage; a lineage that cannot be read is refused too (an
input that merely has no label is not).
Diagnostic and exploratory stages are not affected. Called in ``CampaignStore.check_stage_inputs``
right after the licensed-data gate, so it runs at submit, approve and reserve.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import license_labels
from .campaign_store import Conflict
from .licensed_labels import is_experimental_label

EXPERIMENTAL_INPUT_REFUSED = "experimental_input_refused"


class ExperimentalInputRefused(Conflict):
    code = EXPERIMENTAL_INPUT_REFUSED

    def __init__(self, message: str, labels: list[str]) -> None:
        super().__init__(f"{EXPERIMENTAL_INPUT_REFUSED}: {message}")
        self.labels = sorted(labels)


def is_gate_stage(spec: Any, stage: Any, connection: sqlite3.Connection | None = None) -> bool:
    """Whether the stage is gate evidence. Whether a holdout is plan-sealed is known only from
    the locked plans, so that case needs ``connection``; the callers without one (scoring and
    the split checks) ask only about walk-forward gate stages. Unreadable plan seals count the
    holdout stage as gate evidence (fail closed)."""
    if getattr(stage, "gate_evidence", None) is not None:
        return True
    for binding in getattr(spec, "experiments", None) or ():
        if getattr(binding, "role", None) == "gate" and stage.key in (
            getattr(binding, "stage_keys", None) or ()
        ):
            return True
    if connection is None:
        return False
    from .campaign_holdout import reads_plan_sealed_holdout

    return reads_plan_sealed_holdout(connection, stage)


def _experimental(labels: set[str]) -> list[str]:
    return sorted({name for name in map(_bare, labels) if is_experimental_label(name)})


def _bare(label: str) -> str:
    return label.removeprefix("declared:")


def require_stage_not_experimental(
    connection: sqlite3.Connection, stage: Any, spec: Any, scope: tuple[str, str] | None
) -> None:
    if spec is None or not is_gate_stage(spec, stage, connection):
        return
    from .licensed_inputs import _snapshot_labeller

    found: set[str] = set()
    unreadable = False
    for source in stage.inputs:
        if source.kind == "snapshot":
            found |= set(_snapshot_labeller(connection, source.snapshot_id))
    if scope is not None:
        try:
            by_input = license_labels.effective_labels(
                connection,
                spec,
                stage.key,
                org_id=scope[0],
                project_id=scope[1],
                snapshot_labeller=_snapshot_labeller,
            )
            for labels in by_input.values():
                found |= set(labels)
        except sqlite3.OperationalError:
            raise  # busy or locked: transient, the caller retries
        except Exception:  # noqa: BLE001 - unreadable lineage fails closed, never open
            unreadable = True
    bad = _experimental(found)
    if unreadable:
        bad = [*bad, license_labels.UNKNOWN_LINEAGE]
    if bad:
        raise ExperimentalInputRefused(
            f"stage {stage.key!r} is gate evidence but reads experimental or unattributable data "
            f"(labels {bad}); experimental data is never gate evidence",
            bad,
        )


__all__ = [
    "EXPERIMENTAL_INPUT_REFUSED",
    "ExperimentalInputRefused",
    "is_gate_stage",
    "require_stage_not_experimental",
]
