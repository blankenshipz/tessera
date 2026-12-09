"""Bounded, redacted tail of a stage's stdout/stderr, kept as a diagnostic record only.

A stage that exits non-zero with nothing in custody explaining why is not diagnosable. This
module turns the last bytes a stage wrote (one stream, or a provider's combined container log)
into a record an operator can read later:

* at most :data:`MAX_TAIL_BYTES` (64 KiB) of text, the newest bytes kept;
* every line scrubbed of secret-, token-, credential-, identity-, host- and home-path-shaped
  text (the same rules as ``salad_container_log``, without its 200-character line cap) and
  reduced to printable ASCII;
* marked ``evidence: false`` and ``counted_as_output: false``: the record is never a receipt
  field, never a measurement source and never an output. It may hold whatever the workload
  printed, so it is ``untrusted`` and nothing may branch on its text;
* when nothing could be captured, a closed ``reason`` token (:data:`REASONS`) instead of text.

Nothing here raises: malformed input yields an ``unavailable`` record.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from .salad_container_log import redact_text

SCHEMA = "tessera.stage-output-diagnostic.v1"
MAX_TAIL_BYTES = 64 * 1024
# A single line longer than this is cut (a progress bar without newlines, a dumped tensor).
MAX_LINE_CHARS = 2000
# Bytes scanned from the end of the raw input before redaction (redaction can only shrink or
# keep a line's length, apart from the short "[redacted]" marker, so 2x is ample).
_SCAN_BYTES = 2 * MAX_TAIL_BYTES
STREAMS = frozenset({"stdout", "stderr", "combined"})
SOURCES = frozenset({"salad_container_log", "local_container", "live_check_child"})
# Closed reasons a stream has no text recorded.
REASONS = frozenset(
    {
        "not_captured",  # the launcher has no path to the stream (e.g. an image that drops it)
        "no_trusted_log_source",
        "log_quota_exhausted",  # the provider's daily log-query limit
        "provider_unavailable",  # the provider's log read failed or timed out
        "credential_unavailable",  # no usable provider credential at read time
        "malformed_response",  # the provider's log answer was not the documented shape
        "container_gone",  # the container was removed before its log was read
        "read_failed",  # any other failure; the read's own closed diagnostics are logged
        "data_class_sealed",  # a holdout or sealed run: its output is never read or stored
    }
)
_KEYS = {
    "schema",
    "evidence",
    "counted_as_output",
    "untrusted",
    "source",
    "stream",
    "outcome",
    "bytes_seen",
    "truncated",
    "text",
    "sha256",
}
_UNAVAILABLE_KEYS = {"schema", "evidence", "counted_as_output", "source", "stream", "outcome"}
_UNAVAILABLE_KEYS |= {"reason"}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _ascii(line: str) -> str:
    return "".join(" " if c == "\t" else c if " " <= c <= "~" else "?" for c in line)


def redact_tail(data: bytes | str | None, max_bytes: int = MAX_TAIL_BYTES) -> tuple[str, bool]:
    """The redacted text of the newest ``max_bytes`` of ``data`` and whether anything was cut.

    The cut is made after redaction and on a line boundary, so a secret split by the cut is
    never left half-unredacted at the top of the tail."""
    if data is None:
        return "", False
    raw = data.encode("utf-8", "replace") if isinstance(data, str) else bytes(data)
    truncated = len(raw) > _SCAN_BYTES
    raw = raw[-_SCAN_BYTES:]
    lines = raw.decode("utf-8", "replace").splitlines()
    if truncated and lines:
        lines.pop(0)  # the first line was cut mid-way by the scan window
    kept: list[str] = []
    for line in lines:
        text = _ascii(line[: MAX_LINE_CHARS * 2])
        if len(text) > MAX_LINE_CHARS:
            text, truncated = text[:MAX_LINE_CHARS], True
        kept.append(redact_text(text).rstrip())
    # Keep the newest whole lines whose joined text fits ``max_bytes`` (ASCII: 1 char = 1 byte).
    tail: list[str] = []
    size = -1  # no newline before the first kept line
    for line in reversed(kept):
        if size + len(line) + 1 > max_bytes:
            truncated = True
            break
        tail.append(line)
        size += len(line) + 1
    return "\n".join(reversed(tail)), truncated


def diagnostic_record(
    source: str, stream: str, data: bytes | str | None, *, bytes_seen: int | None = None
) -> dict[str, Any]:
    """A closed diagnostic record of one stream's tail (``read`` or ``empty``)."""
    try:
        if source not in SOURCES or stream not in STREAMS:
            return unavailable_record("local_container", "combined", "read_failed")
        text, truncated = redact_tail(data)
        if bytes_seen is None:
            bytes_seen = 0 if data is None else len(data)
        return {
            "schema": SCHEMA,
            "evidence": False,
            "counted_as_output": False,
            "untrusted": True,
            "source": source,
            "stream": stream,
            "outcome": "read" if text.strip() else "empty",
            "bytes_seen": max(0, int(bytes_seen)),
            "truncated": bool(truncated),
            "text": text if text.strip() else "",
            "sha256": _digest(text if text.strip() else ""),
        }
    except Exception:
        return unavailable_record(
            source if source in SOURCES else "local_container",
            stream if stream in STREAMS else "combined",
            "read_failed",
        )


def unavailable_record(source: str, stream: str, reason: str) -> dict[str, Any]:
    """A closed record saying why a stream has no text (an unknown reason is ``read_failed``)."""
    return {
        "schema": SCHEMA,
        "evidence": False,
        "counted_as_output": False,
        "source": source if source in SOURCES else "local_container",
        "stream": stream if stream in STREAMS else "combined",
        "outcome": "unavailable",
        "reason": reason if reason in REASONS else "read_failed",
    }


def closed_diagnostic(value: Any) -> dict[str, Any] | None:
    """The value if it has exactly the closed shape and bounds, else None."""
    try:
        if not isinstance(value, dict) or value.get("schema") != SCHEMA:
            return None
        if value.get("evidence") is not False or value.get("counted_as_output") is not False:
            return None
        if value.get("source") not in SOURCES or value.get("stream") not in STREAMS:
            return None
        if value.get("outcome") == "unavailable":
            if set(value) != _UNAVAILABLE_KEYS or value["reason"] not in REASONS:
                return None
            return dict(value)
        if set(value) != _KEYS or value["outcome"] not in {"read", "empty"}:
            return None
        text = value["text"]
        if value["untrusted"] is not True or type(value["truncated"]) is not bool:
            return None
        if type(value["bytes_seen"]) is not int or value["bytes_seen"] < 0:
            return None
        if type(text) is not str or len(text) > MAX_TAIL_BYTES:
            return None
        if not all(" " <= c <= "~" or c == "\n" for c in text):
            return None
        if (value["outcome"] == "empty") != (text == ""):
            return None
        if value["sha256"] != _digest(text):
            return None
        return dict(value)
    except Exception:
        return None


_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}")


def write_diagnostic(directory: Path, name: str, records: list[dict[str, Any]]) -> Path | None:
    """Write closed records as one owner-only JSON file ``<directory>/<name>.json``.

    Returns the path, or None when nothing valid was given or the write failed (a diagnostic
    never fails the stage it describes). Records that are not the closed shape are dropped."""
    try:
        if not _NAME.fullmatch(name):
            return None
        closed = [c for c in (closed_diagnostic(r) for r in records) if c is not None]
        if not closed:
            return None
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / f"{name}.json"
        temporary = directory / f".{name}.json.tmp"
        body = json.dumps(
            {"schema": SCHEMA, "evidence": False, "records": closed},
            sort_keys=True,
            separators=(",", ":"),
        )
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            handle.write(body)
        os.replace(temporary, path)
        return path
    except Exception:
        return None


def summary(record: Any) -> str:
    """One closed log line about a record (outcome, stream, size or reason); never its text."""
    closed = closed_diagnostic(record)
    if closed is None:
        return "stage output: invalid"
    if closed["outcome"] == "unavailable":
        return f"stage output {closed['stream']}: unavailable ({closed['reason']})"
    return (
        f"stage output {closed['stream']}: {closed['outcome']} bytes_seen={closed['bytes_seen']}"
        f" kept={len(closed['text'])} truncated={str(closed['truncated']).lower()}"
        f" sha256={closed['sha256'][:12]}"
    )
