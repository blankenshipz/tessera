"""Read-only liveness of the agent services, from the health files they write.

One reader for two shapes: the common ``tessera.service-health.v1`` file (``state``,
``last_loop_at``) and the delegated approver's own ``health.json`` (``kind``
``delegated_approver``, ``state``, ``tick_at``; ADR 0353). Reads are bounded, never follow a
symlink and never raise. Control learns the paths only from the operator-owned
``service-health.json`` in its state directory::

    {"services": {"approver": {"path": "/var/lib/tessera-approver/health.json",
                               "max_age_seconds": 120},
                  "reasoning": false}}

``false`` declares that this host does not run the service, which is the only way to silence it:
a known service the file does not mention, and a missing file, raise
``service_health_unconfigured``. No path and no file content other than closed codes and numbers
is returned."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .deploy_services import HEALTH_SCHEMA, _read_health_file

CONFIG_FILE = "service-health.json"  # operator-owned, inside the state directory
APPROVER_KIND = "delegated_approver"
UNCONFIGURED = "service_health_unconfigured"
GUARDIAN = "salad-guardian"  # its paths stay in guardian-health.json; only ``false`` goes here
DEFAULT_MAX_AGE_SECONDS = 3600.0
# Per-service defaults, the same as in deploy/systemd/tessera-health-check.
DEFAULT_MAX_AGES = {"approver": 120.0}
MAX_AGE_LIMIT_SECONDS = 86400.0

# Service (its unit is ``tessera-<service>.service``) -> alert code.
STALE_CODES = {
    "agents": "agent_host_stale",
    "approver": "approver_stale",
    "reasoning": "reasoning_stale",
    "a2a-peer": "a2a_peer_stale",
}
# A finished run is this service's normal end, so its last ``stopped`` never goes stale.
ONE_SHOT = frozenset({"reasoning"})


def number(value: Any) -> float | int | None:
    """A finite, plausible JSON number (never a bool), or ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if -1e15 < value < 1e15 else None


def text(value: Any, limit: int = 128) -> str | None:
    return value[:limit] if isinstance(value, str) and value.isprintable() else None


def read_document(path: str | os.PathLike[str]) -> tuple[Any, dict[str, Any] | None]:
    """``(document, None)``, or ``(None, problem)`` with a closed ``status``; never raises."""
    try:
        return _read_health_file(os.fspath(path)), None
    except FileNotFoundError:
        return None, {"status": "missing"}
    except Exception as error:  # noqa: BLE001 - every failure is a reported status
        kind = "malformed" if isinstance(error, (ValueError, RecursionError)) else "unreadable"
        return None, {"status": kind, "error_class": type(error).__name__}


def _normalize(doc: Any) -> tuple[str | None, float | int, str | None, bool] | None:
    """``(state, written at, reason, running)`` from either shape, or ``None``."""
    if not isinstance(doc, dict):
        return None
    state = text(doc.get("state"), 32)
    if doc.get("schema") == HEALTH_SCHEMA:
        written, reason = number(doc.get("last_loop_at")), text(doc.get("degraded_reason"))
        running = state == "running"
    elif "schema" not in doc and doc.get("kind") == APPROVER_KIND:
        written, reason = number(doc.get("tick_at")), text(doc.get("code"))
        running = state == "ok"
    else:
        return None
    return None if written is None else (state, written, reason, running)


def file_status(
    path: str | os.PathLike[str],
    max_age: float,
    *,
    one_shot: bool = False,
    now: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """One file's report. ``status`` is ``healthy``, ``finished`` (a one-shot service that ended),
    ``stale``, ``not_running``, ``missing``, ``unreadable`` or ``malformed``."""
    doc, problem = read_document(path)
    if problem is not None:
        return {**problem, "max_age_seconds": max_age}
    found = _normalize(doc)
    if found is None:
        return {"status": "malformed", "max_age_seconds": max_age, "reason": "unexpected_shape"}
    state, written, reason, running = found
    age = now() - written
    if one_shot and state == "stopped":
        status = "finished"
    elif abs(age) > max_age:  # a time far in the future proves nothing either
        status = "stale"
    else:
        status = "healthy" if running else "not_running"
    report = {
        "status": status,
        "state": state,
        "age_seconds": round(age, 1),
        "max_age_seconds": max_age,
    }
    return report if reason is None else {**report, "reason": reason}


def _entry(name: str, value: Any, now: Callable[[], float]) -> dict[str, Any]:
    if value is False:
        return {"status": "not_deployed"}
    invalid = {"status": "config_invalid"}
    if not isinstance(value, dict) or set(value) - {"path", "max_age_seconds"}:
        return invalid
    path = value.get("path")
    default = DEFAULT_MAX_AGES.get(name, DEFAULT_MAX_AGE_SECONDS)
    age = number(value.get("max_age_seconds", default))
    if not isinstance(path, str) or "\0" in path or not os.path.isabs(path):
        return invalid
    if age is None or not 0 < age <= MAX_AGE_LIMIT_SECONDS:
        return invalid
    return file_status(path, float(age), one_shot=name in ONE_SHOT, now=now)


def liveness(state_dir: Path, *, now: Callable[[], float] = time.time) -> dict[str, Any]:
    """The configured services' reports; never raises. ``status`` is ``not_configured``,
    ``config_invalid`` or ``configured`` (then ``services`` has one report per known service)."""
    doc, problem = read_document(Path(state_dir) / CONFIG_FILE)
    if problem is not None:
        missing = problem["status"] == "missing"
        return {"status": "not_configured" if missing else "config_invalid"}
    services = doc.get("services") if isinstance(doc, dict) and set(doc) == {"services"} else None
    if (
        not isinstance(services, dict)
        or set(services) - {*STALE_CODES, GUARDIAN}
        or services.get(GUARDIAN, False) is not False
    ):
        return {"status": "config_invalid"}  # a misspelled name must not pass silently
    report: dict[str, Any] = {
        "status": "configured",
        "services": {
            name: _entry(name, services[name], now)
            if name in services
            else {"status": "not_configured"}
            for name in STALE_CODES
        },
    }
    if GUARDIAN in services:
        report["guardian_not_deployed"] = True
    return report


def unconfigured_alert(subject: str, severity: str = "warning") -> dict[str, str]:
    return {"code": UNCONFIGURED, "severity": severity, "subject": subject}


def alerts(report: dict[str, Any]) -> list[dict[str, str]]:
    """Alerts for one ``liveness`` report. A ``*_stale`` alert means "not known to be working":
    ``status`` on it says why. A fresh file that says the service is degraded or paused is a
    warning; everything that leaves the service's state unknown is critical."""
    if report["status"] != "configured":
        invalid = report["status"] == "config_invalid"
        return [unconfigured_alert("agent-services", "critical" if invalid else "warning")]
    found: list[dict[str, str]] = []
    for name, entry in report["services"].items():
        status = entry["status"]
        if status in ("healthy", "finished", "not_deployed"):
            continue
        if status in ("not_configured", "config_invalid"):
            severity = "warning" if status == "not_configured" else "critical"
            found.append(unconfigured_alert(name, severity))
            continue
        found.append(
            {
                "code": STALE_CODES[name],
                "severity": "warning" if status == "not_running" else "critical",
                "subject": name,
                "status": status,
            }
        )
    return found


__all__ = ["CONFIG_FILE", "STALE_CODES", "UNCONFIGURED", "alerts", "file_status", "liveness"]
