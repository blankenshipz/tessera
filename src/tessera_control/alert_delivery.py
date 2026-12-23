"""Send new, worsened and cleared ``/operator/health`` alerts to a command or webhook, once.

``python -m tessera_control.alert_delivery --config FILE`` is a oneshot for a timer. It is off
until the operator writes a config with ``"enabled": true``. It runs outside the control
service, so control itself gains no egress. The config (owned by you or root, not writable by
others) names its secrets by reference only::

    {"enabled": true,
     "control_url": "http://localhost:8765",
     "owner_header_file": "/etc/tessera/credentials/owner.header",
     "state_file": "/var/lib/tessera/alert-delivery/state.json",
     "webhook_url_file": "/etc/tessera/credentials/alert-webhook-url"}

Exactly one sink: ``webhook_url_file``, ``webhook_url_env`` (a variable name) or ``command`` (an
argv list, run without a shell, the JSON on stdin). Alerts are compared by ``(code, subject)``
with the state file, which is replaced only after the sink accepted the message: delivery is at
least once, and a repeat after a crash carries the same ``delivery_id``.

If health cannot be read, nothing is reported as cleared; the job itself raises
``operator_health_unreadable``. Exit codes: 0 done or disabled, 1 health unreadable or delivery
failed (tried again next run), 2 configuration refused."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .deploy_services import _default_opener

SCHEMA = "tessera.alert-delivery.v1"
STATE_SCHEMA = "tessera.alert-delivery-state.v1"
UNREADABLE = "operator_health_unreadable"
SEVERITIES = {"info": 0, "warning": 1, "critical": 2}
MAX_ALERTS = 500
MAX_CONFIG_BYTES = 16 * 1024
MAX_STATE_BYTES = 512 * 1024
MAX_HEALTH_BYTES = 8 * 1024 * 1024
MAX_URL_BYTES = 4096
SINK_TIMEOUT_SECONDS = 30
_CODE = re.compile(r"[a-z][a-z0-9_]{0,127}")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_SINKS = ("command", "webhook_url_file", "webhook_url_env")
_KEYS = {"enabled", "control_url", "owner_header_file", "state_file", *_SINKS}

Key = tuple[str, str]
Alerts = dict[Key, dict[str, Any]]


class ConfigRefused(Exception):
    """A closed code; never a path, URL or secret."""


class HealthUnreadable(Exception):
    """A closed code for why the health document gave no usable alert list."""


class DeliveryFailed(Exception):
    """A closed code; never the webhook URL or the sink's output."""


# -- bounded files ----------------------------------------------------------------------------


def _read(path: Path, limit: int, accept: Callable[[os.stat_result], bool] | None = None) -> bytes:
    """A regular file, never through a symlink. ``OSError``, or ``ValueError`` if it is refused."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or (accept is not None and not accept(info)):
            raise ValueError("unsafe file")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized file")
    return data


def _trusted(info: os.stat_result) -> bool:
    """The config can name a command: only this user or root may have written it."""
    return info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o022


def _absolute(value: Any, code: str) -> Path:
    if not isinstance(value, str) or "\0" in value or not os.path.isabs(value):
        raise ConfigRefused(code)
    return Path(value)


# -- configuration ----------------------------------------------------------------------------


def load_config(path: Path) -> dict[str, Any] | None:
    """The checked config, or ``None`` while delivery is off (no file, or not enabled)."""
    try:
        doc = json.loads(_read(path, MAX_CONFIG_BYTES, _trusted))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise ConfigRefused("config_unreadable_or_unsafe") from None
    if not isinstance(doc, dict) or set(doc) - _KEYS:
        raise ConfigRefused("config_unknown_or_malformed_keys")
    if doc.get("enabled", False) is not True:
        if doc.get("enabled", False) is not False:
            raise ConfigRefused("config_enabled_not_boolean")
        return None
    if sum(key in doc for key in _SINKS) != 1:
        raise ConfigRefused("config_needs_exactly_one_sink")
    _absolute(doc.get("state_file"), "config_state_file_invalid")
    if "command" in doc:
        argv = doc["command"]
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(a, str) and "\0" not in a for a in argv)
        ):
            raise ConfigRefused("config_command_invalid")
        _absolute(argv[0], "config_command_invalid")
    if "webhook_url_file" in doc:
        _absolute(doc["webhook_url_file"], "config_webhook_reference_invalid")
    if "webhook_url_env" in doc and not (
        isinstance(doc["webhook_url_env"], str) and _ENV_NAME.fullmatch(doc["webhook_url_env"])
    ):
        raise ConfigRefused("config_webhook_reference_invalid")
    return doc


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_webhook_url(url: str) -> str:
    """https, or plain http to this host only; no user info in the URL."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        _ = parts.port
    except ValueError:
        raise ConfigRefused("webhook_url_invalid") from None
    if not host or not url.isascii() or any(c.isspace() or not c.isprintable() for c in url):
        raise ConfigRefused("webhook_url_invalid")
    if parts.username or parts.password:
        raise ConfigRefused("webhook_url_invalid")
    if parts.scheme != "https" and not (parts.scheme == "http" and _loopback(host)):
        raise ConfigRefused("webhook_url_not_https")
    return url


def _webhook_url(config: dict[str, Any]) -> str:
    if "webhook_url_env" in config:
        url = os.environ.get(config["webhook_url_env"], "")
    else:
        from .agent_research_review import _manager_owner_header

        path = Path(config["webhook_url_file"])

        def private(info: os.stat_result) -> bool:
            own = info.st_uid == os.geteuid() and not info.st_mode & 0o077
            return own or _manager_owner_header(path, info)

        try:
            url = _read(path, MAX_URL_BYTES, private).decode("ascii")
        except (OSError, ValueError):
            raise ConfigRefused("webhook_url_file_unreadable_or_not_private") from None
    if not url.strip():
        raise ConfigRefused("webhook_url_missing")
    return check_webhook_url(url.strip())


# -- reading health ---------------------------------------------------------------------------


def fetch_health(control_url: str, owner_header: Path) -> Any:
    """``GET /operator/health`` from the local control service with the owner header file."""
    from .agent_research_review import (
        LocalTransport,
        ReviewError,
        control_origin,
        read_owner_header,
    )

    try:
        transport = LocalTransport(control_origin(control_url), read_owner_header(owner_header))
        headers = transport.request_headers()
    except (ReviewError, ValueError, OSError):
        raise ConfigRefused("control_url_or_owner_header_refused") from None
    request = urllib.request.Request(  # noqa: S310 - loopback http origin, checked above
        transport.origin + "/operator/health", headers=headers, method="GET"
    )
    try:
        with transport.opener.open(request, timeout=SINK_TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_HEALTH_BYTES + 1)
        if len(raw) > MAX_HEALTH_BYTES:
            raise ValueError("oversized")
        return json.loads(raw)
    except Exception as error:  # noqa: BLE001 - class name only; the request carries a secret
        raise HealthUnreadable(type(error).__name__) from None


def read_health_json(source: str) -> Any:
    try:
        if source == "-":
            raw = sys.stdin.buffer.read(MAX_HEALTH_BYTES + 1)
            if len(raw) > MAX_HEALTH_BYTES:
                raise ValueError("oversized")
        else:
            raw = _read(Path(source), MAX_HEALTH_BYTES)
        return json.loads(raw)
    except (OSError, ValueError, RecursionError) as error:
        raise HealthUnreadable(type(error).__name__) from None


def _label(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) and value.isprintable() else ""


def current_alerts(health: Any) -> Alerts:
    """Alerts by ``(code, subject)``, the worst severity of each. One unusable entry makes the
    whole document unreadable: skipping it would report a standing alert as cleared."""
    items = health.get("alerts") if isinstance(health, dict) else None
    if not isinstance(items, list) or len(items) > MAX_ALERTS:
        raise HealthUnreadable("no_usable_alert_list")
    found: Alerts = {}
    for item in items:
        code = item.get("code") if isinstance(item, dict) else None
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            raise HealthUnreadable("no_usable_alert_list")
        severity = item.get("severity")
        if not isinstance(severity, str) or severity not in SEVERITIES:
            severity = "warning"
        entry = {"code": code, "subject": _label(item.get("subject"), 128), "severity": severity}
        for key in ("status", "reason"):
            if _label(item.get(key), 128):
                entry[key] = _label(item.get(key), 128)
        key = (code, entry["subject"])
        if key not in found or SEVERITIES[severity] > SEVERITIES[found[key]["severity"]]:
            found[key] = entry
    return found


# -- state ------------------------------------------------------------------------------------


def load_state(path: Path) -> tuple[int, Alerts, bool]:
    """``(sequence, delivered alerts, reset)``. A malformed state starts empty (``reset``):
    standing alerts are sent again rather than lost. An unreadable one raises ``OSError``."""
    try:
        doc = json.loads(_read(path, MAX_STATE_BYTES))
        if doc["schema"] != STATE_SCHEMA or type(doc["sequence"]) is not int:
            raise ValueError("unexpected state")
        alerts: Alerts = {}
        for item in doc["alerts"]:
            code, subject, severity = item["code"], item["subject"], item["severity"]
            if not isinstance(code, str) or not isinstance(subject, str):
                raise ValueError("unexpected state")
            SEVERITIES[severity]  # KeyError if unknown
            alerts[code, subject] = {
                "code": code,
                "subject": subject,
                "severity": severity,
                "first_seen_at": str(item["first_seen_at"]),
            }
        return doc["sequence"], alerts, False
    except FileNotFoundError:
        return 0, {}, False
    except (ValueError, KeyError, TypeError, RecursionError):
        return 0, {}, True


def _rows(alerts: Alerts) -> list[dict[str, str]]:
    fields = ("code", "subject", "severity", "first_seen_at")
    return [{k: alerts[key][k] for k in fields} for key in sorted(alerts)]


def save_state(path: Path, sequence: int, alerts: Alerts) -> None:
    """Replace the state atomically with a private file."""
    rows = _rows(alerts)
    fd, name = tempfile.mkstemp(prefix=".alert-state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"schema": STATE_SCHEMA, "sequence": sequence, "alerts": rows}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """One run at a time; also proves the state directory is writable before anything is sent."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(path.with_name(path.name + ".lock"), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


# -- transitions and delivery -----------------------------------------------------------------


def transitions(previous: Alerts, current: Alerts, at: str) -> tuple[list[dict[str, Any]], Alerts]:
    """``(events, next state)``: ``firing``, ``escalated`` and ``cleared``. A lower severity is
    recorded without a message, so a later rise is reported again."""
    events: list[dict[str, Any]] = []
    after: Alerts = {}
    for key in sorted(current):
        alert, old = current[key], previous.get(key)
        first = old["first_seen_at"] if old else at
        after[key] = {**alert, "first_seen_at": first}
        if old is None:
            events.append({"event": "firing", **after[key]})
        elif SEVERITIES[alert["severity"]] > SEVERITIES[old["severity"]]:
            events.append(
                {"event": "escalated", **after[key], "previous_severity": old["severity"]}
            )
    for key in sorted(set(previous) - set(current)):
        events.append({"event": "cleared", **previous[key]})
    return events, after


def message(events: list[dict[str, Any]], sequence: int, at: str) -> dict[str, Any]:
    identity = [[e["event"], e["code"], e["subject"], e["severity"]] for e in events]
    digest = hashlib.sha256(json.dumps([sequence, identity]).encode()).hexdigest()
    lines = [
        f"{e['event']}: {e['code']}"
        + (f" for {e['subject']}" if e["subject"] else "")
        + f" ({e['severity']})"
        for e in events
    ]
    return {
        "schema": SCHEMA,
        "delivery_id": digest[:32],
        "sent_at": at,
        "text": "Tessera alerts\n" + "\n".join(lines),
        "events": events,
    }


def post_webhook(url: str, body: bytes, opener: Any = None) -> None:
    """One POST: no redirect, no proxy from the environment, the reply body unread."""
    request = urllib.request.Request(  # noqa: S310 - scheme checked by check_webhook_url
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        active = opener if opener is not None else _default_opener()
        with active.open(request, timeout=SINK_TIMEOUT_SECONDS) as response:
            status = int(response.status)
    except Exception as error:  # noqa: BLE001 - class name only; the text could name the URL
        raise DeliveryFailed(f"webhook_{type(error).__name__}") from None
    if not 200 <= status < 300:
        raise DeliveryFailed("webhook_refused")


def run_command(argv: list[str], body: bytes) -> None:
    """The operator's program, without a shell and with only ``PATH``; its output is dropped."""
    try:
        done = subprocess.run(  # noqa: S603
            argv,
            input=body,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=SINK_TIMEOUT_SECONDS,
            check=False,
            env={"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")},
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DeliveryFailed(f"command_{type(error).__name__}") from None
    if done.returncode != 0:
        raise DeliveryFailed("command_failed")


def _sink(config: dict[str, Any], opener: Any) -> Callable[[bytes], None]:
    if "command" in config:
        return lambda body: run_command(config["command"], body)
    url = _webhook_url(config)  # resolved now, so a bad reference is refused before any read
    return lambda body: post_webhook(url, body, opener)


def deliver(
    config: dict[str, Any],
    read_health: Callable[[], Any],
    *,
    offline: bool = False,
    dry_run: bool = False,
    opener: Any = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[int, dict[str, Any]]:
    """One run; returns ``(exit code, printable summary)``."""
    sink = _sink(config, opener)
    path = Path(config["state_file"])
    at = now().isoformat()
    try:
        with _locked(path):
            sequence, previous, reset = load_state(path)
            problem = None
            try:
                current = current_alerts(read_health())
            except HealthUnreadable as error:
                problem = str(error)
                if offline:  # a bad input file says nothing about the platform
                    return 1, {"status": "health_unreadable", "reason": problem}
                current = {key: dict(value) for key, value in previous.items()}
                current[UNREADABLE, "control"] = {
                    "code": UNREADABLE,
                    "subject": "control",
                    "severity": "critical",
                    "reason": problem,
                }
            events, after = transitions(previous, current, at)
            summary: dict[str, Any] = {"status": "ok", "alerts": len(current)}
            summary["events"] = [[e["event"], e["code"], e["subject"]] for e in events]
            if reset:
                summary["state_reset"] = True
            if problem is not None:
                summary.update(status="health_unreadable", reason=problem)
            if dry_run:
                return int(problem is not None), {**summary, "dry_run": True}
            if events:
                sink(json.dumps(message(events, sequence, at), sort_keys=True).encode())
                sequence += 1
            if events or reset or _rows(after) != _rows(previous):
                save_state(path, sequence, after)
            return int(problem is not None), summary
    except DeliveryFailed as error:
        return 1, {"status": "delivery_failed", "reason": str(error)}
    except BlockingIOError:
        return 1, {"status": "already_running"}
    except OSError as error:
        return 1, {"status": "state_unavailable", "reason": type(error).__name__}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tessera_control.alert_delivery",
        description="Deliver new, worsened and cleared operator health alerts once.",
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--owner-header", type=Path, help="overrides owner_header_file")
    parser.add_argument(
        "--health-json", metavar="FILE", help="read the health document from FILE or - (stdin)"
    )
    parser.add_argument("--dry-run", action="store_true", help="send and record nothing")
    options = parser.parse_args(argv)
    try:
        config = load_config(options.config)
        if config is None:
            print(json.dumps({"status": "disabled"}))
            return 0
        if options.health_json is not None:
            source = options.health_json
            code, summary = deliver(
                config, lambda: read_health_json(source), offline=True, dry_run=options.dry_run
            )
        else:
            url = config.get("control_url", "http://localhost:8765")
            if not isinstance(url, str):
                raise ConfigRefused("control_url_or_owner_header_refused")
            header = options.owner_header or _absolute(
                config.get("owner_header_file"), "config_owner_header_invalid"
            )
            code, summary = deliver(
                config, lambda: fetch_health(url, header), dry_run=options.dry_run
            )
    except ConfigRefused as error:
        print(json.dumps({"status": "refused", "reason": str(error)}), file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
