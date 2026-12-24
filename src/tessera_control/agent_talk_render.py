"""Plain-terminal text for ``tessera agent`` (ADR 0256): pure helpers, no I/O.

Everything an agent reports is untrusted data. It is printed on one line with escape sequences
and control characters removed, so it can neither drive the terminal nor forge a line. Hints
name flags and commands only, never a token, a header file's path or a response body.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

STALE_SECONDS = 180

_ESCAPES = re.compile(
    # OSC, DCS, SOS, PM and APC strings with their payload, up to BEL or ST.
    r"(?:\x1b[\]PX^_]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x80-\x9f]*(?:\x07|\x1b\\|\x9c)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b[ -/]*[0-~]"  # any other escape, or the introducer of an unterminated one
)
_LINE_BREAKS = re.compile(r"\r\n|[\r\n\v\f\x85\u2028\u2029]")
_BLANKS = re.compile(r"[\t\r\n\v\f\x85\u2028\u2029]+")
# C0/C1 controls, bidirectional overrides (they reorder a line) and lone surrogates (they
# cannot be encoded, so printing one would raise).
_CONTROLS = re.compile(
    r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069\u061c\u200b-\u200d\ufeff\ud800-\udfff]"
)


def sanitize_terminal_text(text: str, *, allow_newlines: bool = False) -> str:
    """``text`` without escape sequences or control characters. Tabs become spaces, and so do
    line breaks unless ``allow_newlines`` keeps them (as ``\\n``)."""
    text = _ESCAPES.sub("", text)
    if allow_newlines:
        text = _LINE_BREAKS.sub("\n", text).replace("\t", " ")
    else:
        text = _BLANKS.sub(" ", text)
    return _CONTROLS.sub("", text)


def sanitize_values(value: Any) -> Any:
    """A copy of a JSON value with every string in it sanitized to one line."""
    if isinstance(value, str):
        return sanitize_terminal_text(value)
    if isinstance(value, Mapping):
        return {key: sanitize_values(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_values(item) for item in value]
    return value


# -- error hints ------------------------------------------------------------------------------
_STATUS_HINTS = {
    401: "the credential was not accepted; check the owner header (--owner-header): "
    "its token may be expired, revoked or wrong",
    403: "check this credential's permissions and its access to the project (--project-id)",
    404: "nothing here has that id; verify --project-id and the agent name, run ID or proposal ID "
    "(try: tessera agent list)",
    409: "state conflict (for example already paused, stopped, answered or bound); "
    "read it again with: tessera agent status AGENT",
    422: "invalid request parameters: the control service rejected a field; "
    "check the required fields, digest and ID formats",
    429: "too many requests; wait before retrying",
}
_STATUS_HINTS[400] = _STATUS_HINTS[422]
_OWNER_ROUTE_HINT = (
    "this is an owner-only route: use an owner credential (--owner-header), not an agent credential"
)
# A write also carries the automation label, which is refused first for a non-owner credential.
_NOT_OWNER_CODES = frozenset({"owner_route_denied", "automation_label_not_owner"})
_UNAVAILABLE_HINT = (
    "control plane unavailable or restarting; retry shortly "
    "(repeat a write only with the same --idempotency-key)"
)
_TIMEOUT_HINT = (
    "timed out; check --control-url and that the control plane is running and responsive"
)
_CONNECTION_HINT = "cannot connect; check --control-url and that the control plane is running"
_UNREADABLE_HINT = (
    "unexpected response; check that --control-url points at the Tessera control plane"
)


def _error_code(body: Any) -> str | None:
    if not isinstance(body, Mapping):
        return None
    detail = body.get("detail")
    nested = detail.get("code") if isinstance(detail, Mapping) else detail
    code = body.get("code") or nested
    return code if isinstance(code, str) else None


def _exception_hint(exc: Exception) -> str:
    # ``kind`` is the class a ReviewError gives a transport failure.
    kind = getattr(exc, "kind", None)
    if kind == "timeout" or isinstance(exc, TimeoutError):
        return _TIMEOUT_HINT
    return _UNREADABLE_HINT if kind == "bad_body" else _CONNECTION_HINT


def error_hint(status: int | None, body: Any, *, exc: Exception | None = None) -> str:
    """What the operator can do about a failed call. Always fixed text: neither the body nor
    the exception's message is ever quoted."""
    if exc is not None:
        return _exception_hint(exc)
    if status == 403 and _error_code(body) in _NOT_OWNER_CODES:
        return _OWNER_ROUTE_HINT
    if status in (502, 503, 504):
        return _UNAVAILABLE_HINT
    if status in _STATUS_HINTS:
        return _STATUS_HINTS[status]
    if status is not None and status >= 500:
        return "control plane internal error; check the control plane's own log"
    return _UNREADABLE_HINT


# -- field helpers ----------------------------------------------------------------------------
def _text(value: Any, missing: str = "-") -> str:
    if value is None or value == "":
        return missing
    return sanitize_terminal_text(str(value))


def _words(value: Any) -> str:
    """A string or a list of strings as one phrase; empty when there is nothing to say."""
    items = value if isinstance(value, list) else [value]
    return ", ".join(_text(item) for item in items if item)


def _records(value: Any) -> list[Mapping]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _reported(found: Mapping, name: str) -> Any:
    """A field of the summary, else of the host's own status (``status AGENT`` only)."""
    if found.get(name) is not None:
        return found[name]
    status = found.get("status")
    return status.get(name) if isinstance(status, Mapping) else None


def _cents(value: Any) -> str:
    return "n/a" if value is None else f"{_text(value)}c"


def _epoch(value: Any, missing: str) -> str:
    try:
        return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return missing


def _age_seconds(reported_at: Any, now: datetime) -> float | None:
    try:
        at = datetime.fromisoformat(reported_at)
    except (TypeError, ValueError):
        return None
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return max(0.0, (now - at).total_seconds())


def _duration(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = ((days, "d"), (hours, "h"), (minutes, "m"), (rest, "s"))
    return " ".join([f"{n}{unit}" for n, unit in parts if n][:2]) or "0s"


# -- log --------------------------------------------------------------------------------------
def log_line(entry: Mapping) -> str:
    stamp = _epoch(entry.get("at") or 0, "unknown time")
    return (
        f"{stamp} {_text(entry.get('run_id'))} #{_text(entry.get('seq'))} "
        f"{_text(entry.get('line'))}"
    )


# -- status -----------------------------------------------------------------------------------
def _outcome_failed(outcome: Any) -> bool:
    return isinstance(outcome, Mapping) and (
        bool(outcome.get("harness_code")) or outcome.get("state") in ("failed", "budget_exhausted")
    )


def _pause_line(found: Mapping) -> str | None:
    if not found.get("paused") or found.get("state") != "running":
        return None
    return (
        "  paused: pause requested; the active run is winding down "
        "or the host has not observed it yet"
    )


def _host_line(found: Mapping) -> str:
    bound, reporter = found.get("bound_host_principal_id"), found.get("host_principal_id")
    line = f"  host: bound to {_text(bound)}" if bound else "  host: not bound"
    if reporter and reporter != bound:
        line += f" (last report from {_text(reporter)})"
    return line


def _outcome_line(outcome: Any) -> str | None:
    if not isinstance(outcome, Mapping):
        return None
    line = f"  last run: {_text(outcome.get('run_id'))} {_text(outcome.get('state'), 'unknown')}"
    if outcome.get("code"):
        line += f" ({_text(outcome['code'])})"
    if outcome.get("harness_code"):
        line += f" [{_text(outcome['harness_code'])}]: cut short by the harness, not a result"
    return line


def _campaign_line(wait: Mapping) -> str:
    line = (
        f"  waiting on campaign: {_text(wait.get('campaign_id'))} (run {_text(wait.get('run_id'))})"
    )
    until = _words(wait.get("until"))
    if until:
        line += f" until {until}"
    if wait.get("deadline_at") is not None:
        line += f", deadline {_epoch(wait['deadline_at'], 'unknown')}"
    return line


def _question_line(question: Mapping) -> str:
    return (
        f"  waiting: run {_text(question.get('run_id'))} "
        f"question {_text(question.get('question_id'))}: {_text(question.get('question'))}"
    )


def _reported_line(found: Mapping, age: float | None) -> str:
    reported_at = found.get("reported_at")
    if not reported_at:
        return "  reported at: never reported — check agent name or host binding"
    line = f"  reported at: {_text(reported_at)}"
    if age is None:
        return line
    line += f" ({_duration(age)} ago)"
    return f"{line} STALE" if age > STALE_SECONDS else line


def _optional_lines(found: Mapping) -> list[str]:
    """Lines for what the host reported; nothing for a field it did not."""
    lines = [_question_line(q) for q in _records(found.get("waiting_questions"))]
    lines += [_campaign_line(w) for w in _records(_reported(found, "waiting_campaigns"))]
    outcome = _outcome_line(_reported(found, "last_run_outcome"))
    if outcome:
        lines.append(outcome)
    for label, name in (("pending wake", "pending_wake"), ("watchdog", "watchdog")):
        words = _words(_reported(found, name))
        if words:
            lines.append(f"  {label}: {words}")
    if found.get("last_reply"):
        lines.append(f"  last reply: {_text(found['last_reply'])}")
    actions = found.get("actions")
    actions = [a for a in actions if isinstance(a, str)] if isinstance(actions, list) else []
    if actions:
        # ADR 0281: what the agent did to its own campaigns, in plain words (refusals too).
        lines.append("  actions I took:")
        lines += [f"    - {_text(action)}" for action in actions]
    return lines


def _argument(value: Any) -> str:
    """An agent-supplied ID, quoted so that pasting the suggested command runs nothing else."""
    return shlex.quote(_text(value))


def next_step(found: Mapping, age: float | None) -> str | None:
    """The one most useful thing to do now, or None when nothing needs the owner."""
    agent = _argument(found.get("agent"))
    if not found.get("reported_at"):
        if found.get("bound_host_principal_id"):
            return "check that the bound agent host is running; it has not reported yet"
        return f"bind a host: tessera agent host {agent} --principal-id PRINCIPAL_ID"
    if age is not None and age > STALE_SECONDS:
        return "check that the agent host is running; this status may be out of date"
    if found.get("killed"):
        return "the project's kill switch is on; no agent runs until the owner clears it"
    questions = _records(found.get("waiting_questions"))
    if questions:
        run_id, question_id = (_argument(questions[0].get(k)) for k in ("run_id", "question_id"))
        return f"answer the question: tessera agent answer {run_id} {question_id} TEXT"
    if found.get("paused"):
        return f"lift the pause when ready: tessera agent resume {agent}"
    outcome = _reported(found, "last_run_outcome")
    if _outcome_failed(outcome):
        run_id = _argument(outcome.get("run_id"))
        return f"check the log: tessera agent log {agent} --run {run_id} --tail 20"
    if found.get("open_proposals"):
        return f"review the proposals: tessera agent proposals --agent {agent}"
    return None


def status_text(found: Mapping, *, now: datetime | None = None) -> str:
    """One agent's status, for ``tessera agent status`` and each agent of ``list``."""
    age = _age_seconds(found.get("reported_at"), now or datetime.now(UTC))
    flags = [flag for flag in ("paused", "killed") if found.get(flag)]
    lines = [
        f"{_text(found.get('agent'))}: {_text(found.get('state'), 'unknown')}"
        + (f" [{', '.join(flags)}]" if flags else ""),
        _pause_line(found),
        f"  current run: {_text(found.get('current_run'))}",
        f"  spend today: model {_cents(found.get('model_cents_today'))}, "
        f"compute {_cents(found.get('compute_cents_today'))}",
        f"  open proposals: {_text(found.get('open_proposals'), 'unknown')}",
        f"  messages not yet read: {_text(found.get('messages_not_yet_read'), 'unknown')}",
        *_optional_lines(found),
        _host_line(found),
        _reported_line(found, age),
    ]
    step = next_step(found, age)
    if step:
        lines.append(f"  next: {step}")
    return "\n".join(line for line in lines if line is not None)


def list_text(agents: list[Mapping], *, now: datetime | None = None) -> str:
    return "\n".join(status_text(found, now=now) for found in agents) or "no agents"


__all__ = [
    "STALE_SECONDS",
    "error_hint",
    "list_text",
    "log_line",
    "next_step",
    "sanitize_terminal_text",
    "sanitize_values",
    "status_text",
]
