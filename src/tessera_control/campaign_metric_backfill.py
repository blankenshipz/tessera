"""Read-only backfill check for ADR 0239: would an already-succeeded stage attempt still succeed?

Stored specs predate the metric-verification fields, so without an overlay the check uses the
default inference from the stored spec alone. An optional overlay (applied in memory only) adds
``required``/``minimum``/``maximum`` to stored metrics and ``completion`` checks to a stage.
Nothing here writes: it takes an open connection, reads rows, and returns a report."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .campaign_metric_verification import metric_problems
from .campaign_models import (
    CompletionCheck,
    MetricSpec,
    NormalStage,
    _Strict,
    metric_read_by,
    normalize,
    parse_spec_json,
)


class OverlayError(ValueError):
    """The overlay is not a valid, applicable overlay."""


class _MetricPatch(_Strict):
    required: bool | None = None
    minimum: float | None = None
    maximum: float | None = None


class _StagePatch(_Strict):
    metrics: dict[str, _MetricPatch] = {}
    completion: list[CompletionCheck] | None = None


def load_overlay(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as error:
        raise OverlayError(f"overlay could not be read as JSON: {error}") from None
    return parse_overlay(data)


def parse_overlay(data: Any) -> dict[str, _StagePatch]:
    if not isinstance(data, dict):
        raise OverlayError("overlay must be a JSON object keyed by stage key")
    patches: dict[str, _StagePatch] = {}
    for key, value in data.items():
        try:
            patches[str(key)] = _StagePatch.model_validate(value)
        except ValidationError as error:
            details = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['type']}" for e in error.errors()
            )
            raise OverlayError(f"overlay stage {key!r} is invalid: {details}"[:400]) from None
    return patches


def apply_patch(stage: NormalStage, patch: _StagePatch) -> NormalStage:
    """The stage with the overlay applied in memory; unknown metrics or bad ranges refuse."""
    declared = {metric.name: metric for metric in stage.metrics}
    unknown = sorted(set(patch.metrics) - set(declared))
    if unknown:
        raise OverlayError(f"overlay names metrics stage {stage.key} does not declare: {unknown}")
    metrics = []
    for metric in stage.metrics:
        change = patch.metrics.get(metric.name)
        if change is not None:
            fields = {**metric.model_dump(), **change.model_dump(exclude_none=True)}
            try:
                metric = MetricSpec.model_validate(fields)
            except ValidationError as error:
                raise OverlayError(f"overlay metric {metric.name} is invalid: {error}") from None
        metrics.append(metric)
    completion = stage.completion if patch.completion is None else tuple(patch.completion)
    for check in completion:
        for name in (check.metric, check.other):
            if name is not None and name not in declared:
                raise OverlayError(f"overlay completion check names unknown metric {name}")
    patched = dataclasses.replace(stage, metrics=tuple(metrics), completion=completion)
    for metric in patched.metrics:
        if metric.required is False and metric.name in metric_read_by(patched):
            raise OverlayError(f"overlay marks {metric.name} optional but the spec reads it")
    return patched


def verify_stored_attempts(
    connection: sqlite3.Connection,
    campaign_ids: list[str] | None = None,
    overlay: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Re-verify every succeeded attempt against the ADR 0239 predicate; change nothing.

    ``overlay`` is the result of ``parse_overlay`` (or ``None``)."""
    overlay = overlay or {}
    connection.row_factory = sqlite3.Row
    if campaign_ids:
        ids = list(dict.fromkeys(campaign_ids))
    else:
        ids = [
            row["campaign_id"]
            for row in connection.execute(
                "SELECT DISTINCT campaign_id FROM campaign_stage_attempts "
                "WHERE status='succeeded' ORDER BY campaign_id"
            )
        ]
    campaigns: list[dict[str, Any]] = []
    would_fail: list[dict[str, Any]] = []
    unreadable: list[dict[str, str]] = []
    used: set[str] = set()
    for campaign_id in ids:
        row = connection.execute(
            "SELECT spec_json FROM campaigns WHERE id=?", (campaign_id,)
        ).fetchone()
        if row is None:
            unreadable.append({"campaign_id": campaign_id, "reason": "campaign not found"})
            continue
        try:
            spec = normalize(parse_spec_json(row["spec_json"]))
        except (ValueError, KeyError) as error:
            unreadable.append(
                {
                    "campaign_id": campaign_id,
                    "reason": f"stored spec unreadable: {type(error).__name__}",
                }
            )
            continue
        stages: dict[str, dict[str, Any]] = {}
        attempts = connection.execute(
            "SELECT id, stage_key, attempt, measurements_json FROM campaign_stage_attempts "
            "WHERE campaign_id=? AND status='succeeded' ORDER BY stage_key, attempt",
            (campaign_id,),
        ).fetchall()
        for attempt in attempts:
            key = attempt["stage_key"]
            try:
                stage = spec.stage(key)
            except KeyError:
                unreadable.append(
                    {"campaign_id": campaign_id, "reason": f"stage {key} not in stored spec"}
                )
                continue
            if key in overlay:
                used.add(key)
                stage = apply_patch(stage, overlay[key])
            problems = metric_problems(stage, attempt["measurements_json"])
            stages.setdefault(key, {"checked": 0, "would_fail": 0})["checked"] += 1
            if problems:
                stages[key]["would_fail"] += 1
                would_fail.append(
                    {
                        "campaign_id": campaign_id,
                        "stage_key": key,
                        "attempt": attempt["attempt"],
                        "attempt_id": attempt["id"],
                        "problems": problems,
                    }
                )
        campaigns.append(
            {
                "campaign_id": campaign_id,
                "checked": sum(item["checked"] for item in stages.values()),
                "stages": stages,
            }
        )
    return {
        "read_only": True,
        "checked": sum(item["checked"] for item in campaigns),
        "would_fail_count": len(would_fail),
        "campaigns": campaigns,
        "would_fail": would_fail,
        "unreadable": unreadable,
        "unused_overlay_stages": sorted(set(overlay) - used),
    }


def open_read_only(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        Path(database).absolute().as_uri() + "?mode=ro", uri=True, timeout=1
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
    except BaseException:
        connection.close()
        raise
    return connection


def run_verify_metrics(arguments: Any) -> int:
    """CLI body: JSON on stdout; exit 0 nothing would fail, 1 otherwise (or on a refusal)."""
    import sys

    from .store import DATABASE_NAME

    try:
        overlay = load_overlay(arguments.overlay) if arguments.overlay else None
        connection = open_read_only(Path(arguments.state_dir) / DATABASE_NAME)
        try:
            report = verify_stored_attempts(connection, arguments.campaign, overlay)
        finally:
            connection.close()
    except (OverlayError, sqlite3.Error, OSError) as error:
        print(json.dumps({"error": str(error)[:300]}, sort_keys=True))
        print(f"campaign verify-metrics failed: {str(error)[:200]}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["would_fail_count"] or report["unreadable"] else 0
