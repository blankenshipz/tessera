"""Read-only operator view of the Salad guardian's health file (ADR 0238 pass metrics).

The guardian writes ``tessera.service-health.v1`` only when started with ``--health-file``.
Control reads that file; the path comes from the operator-owned ``guardian-health.json`` in the
state directory (``{"path": ..., "max_age_seconds": ...}``). Both reads are bounded, never follow
a symlink and never raise. Anything but a fresh, running, well-formed file is reported as such and
raises an alert; this view is never ``healthy`` on a missing, stale or malformed file."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .deploy_services import HEALTH_SCHEMA
from .service_liveness import GUARDIAN, read_document, unconfigured_alert
from .service_liveness import number as _number

CONFIG_FILE = "guardian-health.json"  # operator-owned, inside the state directory
DEFAULT_MAX_AGE_SECONDS = 120.0

_PASS_FIELDS = {
    "max_pass_gap_seconds": "max_pass_gap_seconds",
    "last_pass_gap_seconds": "last_pass_gap_seconds",
    "admitted_pass_gap_seconds": "admitted_pass_gap_seconds",
    "passes_over_gap": "passes_over_gap",
    "frame_ticks_over_bound": "frame_ticks_over_bound",
    "max_frame_tick_seconds": "max_frame_tick_seconds",
    "frame_tick_bound_seconds": "frame_tick_bound_seconds",
    "open_frames": "open_frames",
}


def _config(state_dir: Path) -> tuple[str, float] | None:
    """(path, max age), or ``None`` when the operator configured no guardian health file."""
    doc, problem = read_document(state_dir / CONFIG_FILE)
    if problem is not None:
        if problem["status"] == "missing":
            return None
        raise ValueError("unusable config")
    target = doc["path"]
    if not isinstance(target, str) or not target or "\0" in target:
        raise ValueError("bad path")
    age = _number(doc.get("max_age_seconds", DEFAULT_MAX_AGE_SECONDS))
    if age is None or not 0 < age <= 86400:
        raise ValueError("bad max_age_seconds")
    return target, float(age)


def _report(status: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, **extra}


def guardian_status(state_dir: Path, *, now: Callable[[], float] = time.time) -> dict[str, Any]:
    """The guardian health projection. ``status`` is one of ``not_configured``, ``healthy``,
    ``stale``, ``not_running``, ``missing``, ``unreadable`` or ``malformed``; only ``healthy``
    is a fresh running file. No file path or file content other than the numbers is returned."""
    try:
        config = _config(Path(state_dir))
    except Exception:  # noqa: BLE001 - a bad config is reported, never raised
        return _report("malformed", reason="guardian_health_config_invalid")
    if config is None:
        return _report("not_configured")
    path, max_age = config
    doc, problem = read_document(path)
    if problem is not None:
        return {**problem, "max_age_seconds": max_age}
    if not isinstance(doc, dict) or doc.get("schema") != HEALTH_SCHEMA:
        return _report("malformed", max_age_seconds=max_age, reason="unexpected_schema")
    written = _number(doc.get("last_loop_at"))
    if written is None:
        return _report("malformed", max_age_seconds=max_age, reason="no_last_loop_at")
    age = now() - written
    passes = doc.get("guardian_passes")
    metrics: dict[str, Any] = {}
    if isinstance(passes, dict):
        for key in _PASS_FIELDS:
            value = _number(passes.get(key))
            metrics[key] = value
    else:
        metrics = dict.fromkeys(_PASS_FIELDS)
    state = doc.get("state")
    if abs(age) > max_age:
        status = "stale"
    elif state != "running":
        status = "not_running"
    else:
        status = "healthy"
    alert = doc.get("alert")
    return _report(
        status,
        state=state if isinstance(state, str) and state.isprintable() else None,
        age_seconds=round(age, 1),
        max_age_seconds=max_age,
        loops=_number(doc.get("loops")),
        consecutive_errors=_number(doc.get("consecutive_errors")),
        alert=alert if isinstance(alert, str) and alert.isprintable() else None,
        pass_metrics_reported=isinstance(passes, dict),
        **metrics,
    )


def alerts(report: dict[str, Any], *, warn_unconfigured: bool = False) -> list[dict[str, str]]:
    """Alerts for one report. With ``warn_unconfigured`` (what ``/operator/health`` passes unless
    the operator declared that no guardian runs here) a missing config is itself an alert."""
    status = report["status"]
    if status == "not_configured":
        return [unconfigured_alert(GUARDIAN)] if warn_unconfigured else []
    if status != "healthy":
        return [{"code": "guardian_health_unavailable", "severity": "critical"}]
    found: list[dict[str, str]] = []
    if not report.get("pass_metrics_reported"):
        found.append({"code": "guardian_pass_metrics_missing", "severity": "warning"})
    if report.get("passes_over_gap") or report.get("frame_ticks_over_bound"):
        found.append({"code": "guardian_pass_gap_over_admitted", "severity": "warning"})
    return found
