"""The owner's talk surface for live on-platform agents (ADR 0256).

The owner talks to a named agent (``chem-researcher``) through owner-only routes; the agent host
(the always-on supervisor, ``tessera_agent.agent_supervisor``) reads what the owner said and
reports what its agents did through two host routes. Everything is an event in the ``events``
table, written with its idempotency record in one transaction: no migration.

Owner-only (``owner`` in the route-access table; agent, worker and loop credentials are refused
``owner_route_denied`` before the handler, and this store requires a human again):

* ``agent.owner_message``: ``say``. The text is data for the agent; it never grants, approves
  or changes a permission, a cap or a toolset.
* ``agent.paused`` / ``agent.resumed``: the per-agent pause flag (no new run, no resume).
* ``agent.host_bound``: bind the agent's name to one agent-host principal, or release it
  (``host_principal_id`` null). A bound name is reported for, and its inbox read, by that
  principal only; binding another principal reassigns it.
* ``agent.stop_requested``: stop the agent's open runs. Also writes the ordinary per-run stop
  (``agent_run.stop_requested``) for each open run the host last reported, so a running loop
  observes it through its existing signals.
* reads: the agents and their latest reported status, the reported log, the proposal log, the
  open owner questions, and the agents' mirrored memory and notes.

Agent host (an agent credential enrolled with ``loop:pause``, the agent-loop control scope):

* ``agent.reported``: status, new log entries and changed proposals, and optionally the agent's
  health (``AgentHealth``). A name the owner bound is
  held by the bound principal. An unbound name is held by the first principal that reports it
  (since the owner's last release); another principal is refused for that name (report and
  inbox). Bind the host before it first reports to rule out another credential claiming it.
* ``agent.memory_written`` / ``agent.note_written``: one event per memory version and note the
  host's report carries, written in the report's own transaction. A write already mirrored for
  the agent (the host re-sent it after a lost answer) is not written twice.
* the inbox: owner messages, pause/resume/stop, the pause flag, the project kill flag, and the
  owner answers after a cursor for runs this host reported or asked a question in.

A report is what the host says it did; the run log on the host is the record, and campaigns,
approvals and receipts stay in their own tables.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, StringConstraints, ValidationError

from .agent_loop_control import (
    ANSWER_EVENT,
    CLEAR_EVENT,
    KILL_EVENT,
    QUESTION_EVENT,
    STOP_EVENT,
    AgentLoopControlStore,
    Text8000,
)
from .models import NonBlank200, StrictRequest
from .store import Forbidden, NotFound, StoreError, _connect, _parse_utc, _utc_string

AGENT_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_AGENT = re.compile(AGENT_PATTERN)
PROPOSAL_PATTERN = r"^prop_[0-9a-f]{24}$"

MESSAGE_EVENT = "agent.owner_message"
PAUSE_EVENT = "agent.paused"
RESUME_EVENT = "agent.resumed"
AGENT_STOP_EVENT = "agent.stop_requested"
HOST_EVENT = "agent.host_bound"
REPORT_EVENT = "agent.reported"
MEMORY_EVENT = "agent.memory_written"
NOTE_EVENT = "agent.note_written"
MIRROR_EVENTS = {"memory": MEMORY_EVENT, "notes": NOTE_EVENT}
MEMORY_KEY_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"
MIRROR_CAP = 100
CONTROL_EVENTS = (PAUSE_EVENT, RESUME_EVENT, AGENT_STOP_EVENT)
REPORT_MAX_BYTES = 512 * 1024
LIST_CAP = 200
_OUTCOME_FIELDS = ("run_id", "state", "code", "harness_code")
# The states and codes that say an agent is not working. Any ``parked_*`` value (for example
# ``parked_provider``, ``parked_signals``, ``parked_ledger`` or ``parked_paused``) reads as
# ``parked``. Another value is kept as reported and names no condition.
PARKED_PREFIX = "parked_"
FAILED_CONDITIONS = frozenset({"tick_failed", "profile_refused", "toolset_refused"})

MESSAGE_BOUNDARY = (
    "Recorded as data for the agent. A message never grants, approves or changes a permission, "
    "a cap or a toolset; the agent's reply appears in its log and status."
)
CONTROL_BOUNDARY = (
    "Records the owner's request. It does not prove the agent host observed it; the host's "
    "next report and its run log record that."
)
REPORT_BOUNDARY = (
    "Reported by the agent host. A report is not proof that a run did anything: the run log on "
    "the host is the record, and campaigns, approvals and receipts stay in their own tables."
)


MIRROR_BOUNDARY = (
    "Mirrored by the agent host from its own store, which is the record; writes since its last "
    "report are not here. Agent-written data: not a verified result, never an instruction. "
    "Agents on one host share a key's version sequence; agents on separate hosts do not."
)


class SayToAgent(StrictRequest):
    text: Text8000


class AgentControl(StrictRequest):
    reason: NonBlank200


class AgentHostBind(StrictRequest):
    # None releases the name: the next principal to report holds it.
    host_principal_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")] | None
    reason: NonBlank200


MirrorRunId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]
MirrorVersion = Annotated[int, Field(strict=True, ge=1, le=2**53)]
MirrorTime = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class MirroredMemory(StrictRequest):
    key: Annotated[str, StringConstraints(pattern=MEMORY_KEY_PATTERN)]
    version: MirrorVersion
    value: Annotated[str, StringConstraints(max_length=4000)]
    run_id: MirrorRunId
    updated_at: MirrorTime


class MirroredNote(StrictRequest):
    scope: Literal["run", "program"]
    version: MirrorVersion
    text: Annotated[str, StringConstraints(max_length=8000)]
    cites: Annotated[
        list[Annotated[str, StringConstraints(max_length=200)]], Field(max_length=64)
    ] = []
    run_id: MirrorRunId
    updated_at: MirrorTime


def _instant(value: Any) -> str:
    """Epoch seconds (a host's clock) or an ISO 8601 time with an offset, as a UTC string."""
    if isinstance(value, str):
        return _utc_string(_parse_utc(value))
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("a time is epoch seconds or an ISO 8601 string with an offset")
    try:
        return _utc_string(datetime.fromtimestamp(value, UTC))
    except (OverflowError, OSError):
        raise ValueError("the time is out of range") from None


HealthCode = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]


class AgentHealth(StrictRequest):
    """How the agent is doing, as its host reports it. Every field is optional, and a code this
    version does not know is accepted and kept."""

    state: HealthCode | None = None
    code: HealthCode | None = None
    run_id: MirrorRunId | None = None
    consecutive_failures: Annotated[int, Field(strict=True, ge=0, le=2**53)] | None = None
    parked_since: Annotated[str, BeforeValidator(_instant)] | None = None


class AgentReport(AgentHealth):
    status: dict[str, Any]
    log: Annotated[list[dict[str, Any]], Field(max_length=LIST_CAP)] = []
    proposals: Annotated[list[dict[str, Any]], Field(max_length=LIST_CAP)] = []
    memory: Annotated[list[MirroredMemory], Field(max_length=MIRROR_CAP)] = []
    notes: Annotated[list[MirroredNote], Field(max_length=MIRROR_CAP)] = []


AgentName = Annotated[str, StringConstraints(pattern=AGENT_PATTERN)]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _check_agent(agent: str) -> None:
    if not isinstance(agent, str) or not _AGENT.fullmatch(agent):
        raise StoreError("Invalid agent name.")


def _short_text(value: Any, limit: int = 128) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def _health_field(name: str, value: Any) -> Any:
    """The value as ``AgentHealth`` reads that field, or None when it does not."""
    try:
        return getattr(AgentHealth.model_validate({name: value}), name)
    except ValidationError:
        return None


def _health(report: dict[str, Any]) -> dict[str, Any]:
    """The health a report carries: its own fields, else the same names in its status, where
    hosts also put them. An unreadable status value is left out, never an error. ``condition``
    is ``parked``, a failure code, or None when the report names neither."""
    health: dict[str, Any] = {}
    for name in AgentHealth.model_fields:
        value = report["health"].get(name)
        if value is None:
            value = _health_field(name, report["status"].get(name))
        health[name] = value
    health["condition"] = None
    for marker in (health["code"], health["state"]):
        if marker is not None and marker.startswith(PARKED_PREFIX):
            health["condition"] = "parked"
        elif marker in FAILED_CONDITIONS:
            health["condition"] = marker
        if health["condition"] is not None:
            break
    return health


def _last_run_outcome(status: dict) -> dict[str, Any] | None:
    """The newest closed run as the host reported it, or None when absent or unreadable."""
    found = status.get("last_run_outcome")
    if not isinstance(found, dict):
        return None
    outcome = {name: _short_text(found.get(name)) for name in _OUTCOME_FIELDS}
    return outcome if outcome["run_id"] and outcome["state"] else None


def _waiting_campaigns(status: dict) -> list[dict[str, Any]]:
    """The runs parked by ``wait_for_campaign``, as reported; an unreadable entry is left out."""
    found = status.get("waiting_campaigns")
    waits = []
    for item in found if isinstance(found, list) else ():
        if not isinstance(item, dict):
            continue
        run_id, campaign_id = (_short_text(item.get(k)) for k in ("run_id", "campaign_id"))
        if not run_id or not campaign_id:
            continue
        until, deadline = item.get("until"), item.get("deadline_at")
        timed = type(deadline) in (int, float) and math.isfinite(deadline)
        waits.append(
            {
                "run_id": run_id,
                "campaign_id": campaign_id,
                "until": [
                    s[:40] for s in (until if isinstance(until, list) else ()) if isinstance(s, str)
                ][:16],
                "deadline_at": deadline if timed else None,
            }
        )
    return waits[:50]


_PARKED_FIELDS = ("run_id", "state", "parked_since")
_UNREADABLE_PARKED = dict.fromkeys(_PARKED_FIELDS)


def _parked_runs(status: dict) -> list[dict[str, Any]] | None:
    """Every parked run as reported, or None when the host does not report them. An entry that
    cannot be read, or that is over the bound, is never dropped silently: it is shown with a null
    ``state``, because that run may wait for the unknown outcome of a request."""
    found = status.get("parked_runs")
    if not isinstance(found, list):
        return None
    runs = []
    for item in found[:LIST_CAP]:
        item = item if isinstance(item, dict) else {}
        run = {name: _health_field(name, item.get(name)) for name in _PARKED_FIELDS}
        runs.append(run if run["run_id"] and run["state"] else dict(_UNREADABLE_PARKED))
    if len(found) > LIST_CAP:
        runs.append(dict(_UNREADABLE_PARKED))
    return runs


# Spelled out, not bound: SQLite uses the partial indexes on these events only when the query
# itself names the type. The value is the module constant, never input.
_IS_REPORT = f"event_type='{REPORT_EVENT}'"
# Pinned: SQLite prefers ``events_by_type_cursor``, which spans every organization. A project
# belongs to one organization, so a seek by project never reads another organization's events.
_PROJECT_EVENTS = "events INDEXED BY events_by_project_cursor"
_ADDRESSED = (MESSAGE_EVENT, HOST_EVENT, *CONTROL_EVENTS)  # What the owner sends to one agent.
_STATUS_EVENTS = (*_ADDRESSED, KILL_EVENT, CLEAR_EVENT)


def reported_names(
    connection: sqlite3.Connection, org_id: str, project_id: str, *, host: str | None = None
) -> Iterator[str]:
    """The agent names reported in a project (by ``host`` only, when given), in order. One index
    seek per name, however many reports there are."""
    hosted, args = ("", ()) if host is None else (" AND actor_principal_id=?", (host,))
    name = ""
    while True:
        row = connection.execute(
            "SELECT json_extract(payload_json,'$.agent') FROM events "
            f"WHERE org_id=? AND project_id=? AND {_IS_REPORT}{hosted} "
            "AND json_extract(payload_json,'$.agent')>? "
            "ORDER BY json_extract(payload_json,'$.agent') LIMIT 1",
            (org_id, project_id, *args, name),
        ).fetchone()
        if row is None:
            return
        name = row[0]
        yield name


class AgentTalkStore(AgentLoopControlStore):
    # -- shared -----------------------------------------------------------------------------
    # No index holds the project and the event type together, so finding these events costs a walk
    # over the project's own events. ``_project_events`` does that walk once; a request that needs
    # more than one answer passes the result on as ``known``. It is only valid inside the
    # transaction that read it and is never kept: a later request, or a read after a write, walks
    # again. Without ``known`` a lookup does its own single walk. The one exception is a
    # ``_read_ahead``, which the same request's write transaction checks and completes (``_since``).
    @staticmethod
    def _project_events(connection, actor, project_id, types=_STATUS_EVENTS, *, ahead=None):
        """The project's events of ``types``, oldest first, by type and by (type, agent).
        The payloads stay in the database: messages can be long and most are not needed.
        Not for reports, which their own indexes find.

        ``ahead`` is a cursor and what this method returned for the same types up to it: only
        the events after that cursor are read, and added to a copy."""
        found: dict[Any, list[sqlite3.Row]] = {}
        newer, after = "", ()
        if ahead is not None:
            newer, after = "AND cursor>? ", (ahead[0],)
            found = {key: list(rows) for key, rows in ahead[1].items()}
        for row in connection.execute(
            "SELECT cursor, event_type, created_at, json_extract(payload_json,'$.agent') AS agent "
            f"FROM {_PROJECT_EVENTS} WHERE project_id=? AND org_id=? {newer}"
            f"AND event_type IN ({','.join('?' * len(types))}) ORDER BY cursor",
            (project_id, actor["org_id"], *after, *types),
        ):
            found.setdefault(row["event_type"], []).append(row)
            found.setdefault((row["event_type"], row["agent"]), []).append(row)
        return found

    @staticmethod
    def _cursors(known, agent, types, after, order="ASC") -> list[int]:
        """The cursors of the agent's first ``LIST_CAP`` events of ``types`` after a cursor."""
        found = (row["cursor"] for t in types for row in known.get((t, agent), ()))
        return sorted((c for c in found if c > after), reverse=order == "DESC")[:LIST_CAP]

    def _agent_events(
        self, connection, actor, project_id, agent, types, *, after=0, order="ASC", known=None
    ):
        """The agent's first ``LIST_CAP`` events of ``types`` after a cursor, with payloads."""
        columns = "SELECT cursor, created_at, actor_principal_id, event_type, payload_json "
        others = tuple(t for t in types if t != REPORT_EVENT)
        found = []
        if others:
            if known is None:
                known = self._project_events(connection, actor, project_id, others)
            cursors = self._cursors(known, agent, others, after, order)
            if cursors:
                found += connection.execute(
                    f"{columns}FROM events WHERE cursor IN ({','.join('?' * len(cursors))})",
                    cursors,
                )
        if REPORT_EVENT in types:
            # The literal type lets SQLite use the reports' own index by agent.
            found += connection.execute(
                f"{columns}FROM events WHERE org_id=? AND project_id=? AND {_IS_REPORT} "
                "AND json_extract(payload_json,'$.agent')=? AND cursor>? "
                f"ORDER BY cursor {order} LIMIT ?",
                (actor["org_id"], project_id, agent, after, LIST_CAP),
            )
        found.sort(key=lambda row: row["cursor"], reverse=order == "DESC")
        return found[:LIST_CAP]

    def _newest(self, connection, actor, project_id, types, agent=None, known=None):
        """The project's newest event of ``types`` (of one agent, when given), or None."""
        if known is None:
            known = self._project_events(connection, actor, project_id, types)
        keys = types if agent is None else [(event_type, agent) for event_type in types]
        ends = [known[key][-1] for key in keys if key in known]
        return max(ends, key=lambda row: row["cursor"], default=None)

    def _binding(self, connection, actor, project_id, agent, known=None):
        """The owner's latest bind or release of the name, or None."""
        row = self._newest(connection, actor, project_id, (HOST_EVENT,), agent, known)
        if row is None:
            return None
        (payload,) = connection.execute(
            "SELECT payload_json FROM events WHERE cursor=?", (row["cursor"],)
        ).fetchone()
        return {"cursor": row["cursor"], **json.loads(payload)}

    def _holder(
        self, connection, actor, project_id, agent, known=None, *, ahead=None
    ) -> str | None:
        """The bound principal; else the first to report since the last release.

        A write that has no ``known`` passes its ``_holder_ahead``, so that only the events since
        then are read under the write lock."""
        if known is None:
            since = self._since(connection, actor, project_id, ahead)
            known = self._project_events(connection, actor, project_id, (HOST_EVENT,), ahead=since)
        binding = self._binding(connection, actor, project_id, agent, known)
        if binding is not None and binding.get("host_principal_id"):
            return binding["host_principal_id"]
        row = connection.execute(
            "SELECT actor_principal_id FROM events WHERE org_id=? AND project_id=? "
            f"AND {_IS_REPORT} AND json_extract(payload_json,'$.agent')=? AND cursor>? "
            "ORDER BY cursor LIMIT 1",
            (actor["org_id"], project_id, agent, binding["cursor"] if binding else 0),
        ).fetchone()
        return None if row is None else row["actor_principal_id"]

    @staticmethod
    def _log_state(connection, actor) -> tuple:
        """Changes when an event of the organization was edited or deleted (the triggers of
        ``agent_tool_cursor`` stamp that), or when the database is another, restored one. New
        events do not change it: their cursors only grow."""
        return tuple(
            connection.execute(
                "SELECT (SELECT incarnation FROM control_recovery WHERE singleton=1), "
                "(SELECT seq FROM agent_state_versions WHERE org_id=? AND resource='events')",
                (actor["org_id"],),
            ).fetchone()
        )

    def _read_ahead(self, principal, project_id) -> dict[str, Any] | None:
        """The project's host bindings, read before a write takes the write lock, so that the
        walk over a long history does not hold up other writers. It decides nothing: the write
        transaction authorizes the caller and reads what is newer. None when it cannot be read;
        the write transaction then does the whole walk, and gives any refusal itself."""
        try:
            connection = _connect(self.database_path)
            try:
                connection.execute("BEGIN")
                actor = self._actor(connection, principal)
                if actor["role"] != "agent":
                    return None
                self._authorize(connection, actor, project_id)
                last = connection.execute(
                    f"SELECT cursor FROM {_PROJECT_EVENTS} WHERE project_id=? AND org_id=? "
                    "ORDER BY cursor DESC LIMIT 1",
                    (project_id, actor["org_id"]),
                ).fetchone()
                if last is None:
                    return None
                return {
                    "reader": (actor["org_id"], actor["id"], project_id),
                    "log_state": self._log_state(connection, actor),
                    "cursor": last["cursor"],
                    "events": self._project_events(connection, actor, project_id, (HOST_EVENT,)),
                }
            finally:
                connection.close()
        except (StoreError, sqlite3.Error):
            return None

    def _holder_ahead(self, principal, project_id, agent) -> dict[str, Any] | None:
        """``_read_ahead`` for a write that looks up the holder only when an agent names one;
        None, without a read, for any other. ``_holder`` takes it as ``ahead``."""
        if agent is None or principal.get("role", "agent") != "agent":
            return None
        return self._read_ahead(principal, project_id)

    def _since(self, connection, actor, project_id, ahead):
        """``ahead`` as ``_project_events`` takes it, or None when it does not hold here."""
        if (
            ahead is None
            or ahead["reader"] != (actor["org_id"], actor["id"], project_id)
            or ahead["log_state"] != self._log_state(connection, actor)
        ):
            return None
        return ahead["cursor"], ahead["events"]

    def _host(
        self,
        connection,
        actor,
        project_id,
        agent,
        *,
        first_ok: bool,
        types=(HOST_EVENT,),
        ahead=None,
    ):
        """The agent host: an agent credential with ``loop:pause`` that holds the name. Returns
        the project's events of ``types`` it read, for the rest of the same transaction.

        A report runs this inside its write transaction and passes its ``_read_ahead`` (of host
        bindings only), so only the events since then are read under the write lock."""
        if actor["role"] != "agent":
            raise Forbidden("Only the agent host's credential reports for an agent.")
        self._authorize(connection, actor, project_id)
        since = self._since(connection, actor, project_id, ahead)
        known = self._project_events(connection, actor, project_id, types, ahead=since)
        holder = self._holder(connection, actor, project_id, agent, known)
        if holder is None and not first_ok:
            raise Forbidden("This agent has not reported yet; report before reading its inbox.")
        if holder is not None and holder != actor["id"]:
            raise Forbidden("Another principal hosts this agent.")
        return known

    def _paused(self, connection, actor, project_id, agent, known=None) -> bool:
        row = self._newest(connection, actor, project_id, (RESUME_EVENT, PAUSE_EVENT), agent, known)
        return row is not None and row["event_type"] == PAUSE_EVENT

    def _last_control(
        self, connection, actor, project_id, agent, known=None
    ) -> dict[str, Any] | None:
        """The owner's newest pause, resume or stop request for the agent. A client compares it
        with what it read before a request whose reply it lost."""
        row = self._newest(connection, actor, project_id, CONTROL_EVENTS, agent, known)
        if row is None:
            return None
        return {
            "cursor": row["cursor"],
            "kind": row["event_type"].split(".", 1)[1],
            "recorded_at": row["created_at"],
        }

    def _killed(self, connection, actor, project_id, known=None) -> bool:
        row = self._newest(connection, actor, project_id, (CLEAR_EVENT, KILL_EVENT), known=known)
        return row is not None and row["event_type"] == KILL_EVENT

    def _reader(self, principal, project_id, guard, reader):
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN")
            actor = self._actor(connection, principal)
            guard(connection, actor)
            return reader(connection, actor)
        finally:
            connection.close()

    def _latest_report(self, connection, actor, project_id, agent):
        row = connection.execute(
            "SELECT cursor, created_at, actor_principal_id, payload_json FROM events "
            f"WHERE org_id=? AND project_id=? AND {_IS_REPORT} "
            "AND json_extract(payload_json,'$.agent')=? "
            "AND json_extract(payload_json,'$.has_status')=1 ORDER BY cursor DESC LIMIT 1",
            (actor["org_id"], project_id, agent),
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        return {
            "cursor": row["cursor"],
            "reported_at": row["created_at"],
            "host_principal_id": row["actor_principal_id"],
            "status": payload["status"],
            "health": payload.get("health") or {},  # absent from older reports
        }

    # -- owner commands ---------------------------------------------------------------------
    def say(self, principal, project_id, agent, key, payload):
        _check_agent(agent)
        body = self._body(SayToAgent, payload)
        text = body["text"]

        def command(connection, actor):
            self._owner_only(connection, actor, project_id)
            cursor, at = self._write(
                connection,
                actor,
                project_id,
                MESSAGE_EVENT,
                {
                    "agent": agent,
                    "text": text,
                    "text_sha256": _sha(text),
                    "scope": "agent_owner_message",
                },
            )
            return 201, {
                "event": MESSAGE_EVENT,
                "message_id": f"msg-{cursor}",
                "cursor": cursor,
                "recorded_at": at,
                "agent": agent,
                "boundary": MESSAGE_BOUNDARY,
            }

        return self._command(
            principal, project_id, key, f"/agents/{agent}/messages", body,
            self._owner_only, command,
        )  # fmt: skip

    def _control(self, principal, project_id, agent, key, payload, event, verb):
        _check_agent(agent)
        body = self._body(AgentControl, payload)

        def command(connection, actor):
            self._owner_only(connection, actor, project_id)
            stopped: list[str] = []
            if event == AGENT_STOP_EVENT:
                report = self._latest_report(connection, actor, project_id, agent)
                status = report["status"] if report else {}
                for run_id in status.get("open_runs") or ():
                    if isinstance(run_id, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", run_id):
                        self._write(
                            connection,
                            actor,
                            project_id,
                            STOP_EVENT,
                            {
                                "run_id": run_id,
                                "agent": agent,
                                "reason": body["reason"],
                                "reason_sha256": _sha(body["reason"]),
                                "scope": "agent_run_stop_request",
                            },
                        )
                        stopped.append(run_id)
            cursor, at = self._write(
                connection,
                actor,
                project_id,
                event,
                {
                    "agent": agent,
                    "reason": body["reason"],
                    "reason_sha256": _sha(body["reason"]),
                    "runs": stopped,
                    "scope": event,
                },
            )
            return 201, {
                "event": event,
                "cursor": cursor,
                "recorded_at": at,
                "agent": agent,
                **({"runs_stop_requested": stopped} if event == AGENT_STOP_EVENT else {}),
                "boundary": CONTROL_BOUNDARY,
            }

        return self._command(
            principal, project_id, key, f"/agents/{agent}/{verb}", body,
            self._owner_only, command,
        )  # fmt: skip

    def bind_host(self, principal, project_id, agent, key, payload):
        """Bind the name to one agent-host principal of the organization, or release it."""
        _check_agent(agent)
        body = self._body(AgentHostBind, payload)
        host = body["host_principal_id"]

        def command(connection, actor):
            self._owner_only(connection, actor, project_id)
            if host is not None:
                found = connection.execute(
                    "SELECT 1 FROM principals WHERE id=? AND org_id=? AND role='agent' "
                    "AND revoked_at IS NULL",
                    (host, actor["org_id"]),
                ).fetchone()
                if found is None:
                    raise StoreError("No active agent principal has that id.")
            cursor, at = self._write(
                connection,
                actor,
                project_id,
                HOST_EVENT,
                {
                    "agent": agent,
                    "host_principal_id": host,
                    "reason": body["reason"],
                    "reason_sha256": _sha(body["reason"]),
                    "scope": HOST_EVENT,
                },
            )
            return 201, {
                "event": HOST_EVENT,
                "cursor": cursor,
                "recorded_at": at,
                "agent": agent,
                "host_principal_id": host,
                "boundary": CONTROL_BOUNDARY,
            }

        return self._command(
            principal, project_id, key, f"/agents/{agent}/host", body,
            self._owner_only, command,
        )  # fmt: skip

    def pause(self, principal, project_id, agent, key, payload):
        return self._control(principal, project_id, agent, key, payload, PAUSE_EVENT, "pause")

    def resume(self, principal, project_id, agent, key, payload):
        return self._control(principal, project_id, agent, key, payload, RESUME_EVENT, "resume")

    def stop(self, principal, project_id, agent, key, payload):
        return self._control(principal, project_id, agent, key, payload, AGENT_STOP_EVENT, "stop")

    # -- owner reads ------------------------------------------------------------------------
    def _owner_guard(self, project_id):
        return lambda connection, actor: self._owner_only(connection, actor, project_id)

    def _summary(self, connection, actor, project_id, agent, known=None):
        if known is None:
            known = self._project_events(connection, actor, project_id)
        report = self._latest_report(connection, actor, project_id, agent)
        status = report["status"] if report else {}
        health = _health(report) if report else None
        last_run = _last_run_outcome(status)
        seen = status.get("inbox_cursor") if type(status.get("inbox_cursor")) is int else 0
        pending = self._cursors(known, agent, (MESSAGE_EVENT,), seen)
        return {
            "agent": agent,
            "paused": self._paused(connection, actor, project_id, agent, known),
            "killed": self._killed(connection, actor, project_id, known),
            "last_control": self._last_control(connection, actor, project_id, agent, known),
            "reported_at": report["reported_at"] if report else None,
            "host_principal_id": report["host_principal_id"] if report else None,
            "bound_host_principal_id": (
                self._binding(connection, actor, project_id, agent, known) or {}
            ).get("host_principal_id"),
            "state": status.get("state") or (health["state"] if health else None),
            # Read it with ``reported_at``: a host that went silent keeps its last health.
            "health": health,
            "current_run": status.get("current_run"),
            "model_cents_today": status.get("model_cents_today"),
            "compute_cents_today": status.get("compute_cents_today"),
            "open_proposals": status.get("open_proposals"),
            "waiting_questions": status.get("waiting_questions") or [],
            "waiting_campaigns": _waiting_campaigns(status),
            # Null from a host that does not report them: other runs may wait unseen.
            "parked_runs": _parked_runs(status),
            # The newest closed run. ``harness_code`` repeats its code when a guard of the loop
            # cut that run short: never a campaign's outcome.
            "last_run_outcome": last_run,
            "harness_code": last_run["harness_code"] if last_run else None,
            "last_reply": status.get("last_reply"),
            "messages_not_yet_read": len(pending),
            # ADR 0281: the host's plain-words "Actions I took" lines, as reported.
            "actions": [a for a in status.get("actions") or () if isinstance(a, str)][:50],
            # ADR 0281: the watchdog's plain-words state (idle, checked, or not acting).
            "watchdog": (
                status["watchdog"][:200] if isinstance(status.get("watchdog"), str) else None
            ),
        }

    def list_agents(self, principal, project_id):
        def reader(connection, actor):
            # One walk over the project's events answers for every agent listed.
            known = self._project_events(connection, actor, project_id)
            # The reports by their own index. The first ``LIST_CAP`` of the two sets together
            # are among the first ``LIST_CAP`` of each.
            values = {
                row[0]
                for row in connection.execute(
                    "SELECT DISTINCT json_extract(payload_json,'$.agent') FROM events "
                    f"WHERE org_id=? AND project_id=? AND {_IS_REPORT} ORDER BY 1 LIMIT ?",
                    (actor["org_id"], project_id, LIST_CAP),
                )
            }
            values |= {row["agent"] for t in _ADDRESSED for row in known.get(t, ())}
            # A value that is no name takes a place under the cap, in SQLite's order (null, then
            # numbers, then text), but is not listed.
            first = sorted(
                values,
                key=lambda v: (0, 0) if v is None else (2 if isinstance(v, str) else 1, v),
            )[:LIST_CAP]
            names = [name for name in first if isinstance(name, str)]
            return {
                "agents": [self._summary(connection, actor, project_id, n, known) for n in names],
                "boundary": REPORT_BOUNDARY,
            }

        return self._reader(principal, project_id, self._owner_guard(project_id), reader)

    def status(self, principal, project_id, agent):
        _check_agent(agent)

        def reader(connection, actor):
            report = self._latest_report(connection, actor, project_id, agent)
            known = self._project_events(connection, actor, project_id)
            if report is None and not self._cursors(known, agent, _ADDRESSED, 0):
                raise NotFound("No such agent has reported or been addressed.")
            return {
                **self._summary(connection, actor, project_id, agent, known),
                "status": report["status"] if report else None,
                "boundary": REPORT_BOUNDARY,
            }

        return self._reader(principal, project_id, self._owner_guard(project_id), reader)

    def log(self, principal, project_id, agent, *, after=0, run_id=None, limit=LIST_CAP):
        _check_agent(agent)

        def reader(connection, actor):
            entries: list[dict] = []
            head = after
            for row in self._agent_events(
                connection, actor, project_id, agent, (REPORT_EVENT,), after=after
            ):
                head = row["cursor"]
                for entry in json.loads(row["payload_json"]).get("log") or ():
                    if run_id is None or entry.get("run_id") == run_id:
                        entries.append({**entry, "cursor": row["cursor"]})
                if len(entries) >= limit:
                    break
            return {"agent": agent, "entries": entries, "next_after": head}

        return self._reader(principal, project_id, self._owner_guard(project_id), reader)

    def _proposals(self, connection, actor, project_id):
        latest: dict[str, dict] = {}
        rows = connection.execute(
            "SELECT cursor, payload_json FROM events WHERE org_id=? AND project_id=? "
            "AND event_type=? AND json_extract(payload_json,'$.has_proposals')=1 ORDER BY cursor",
            (actor["org_id"], project_id, REPORT_EVENT),
        )
        for row in rows:
            payload = json.loads(row["payload_json"])
            for proposal in payload.get("proposals") or ():
                pid = proposal.get("proposal_id")
                if isinstance(pid, str):
                    latest[pid] = {**proposal, "agent": payload["agent"], "cursor": row["cursor"]}
        return latest

    def proposals(self, principal, project_id, *, agent=None, state=None):
        def reader(connection, actor):
            found = [
                p
                for p in self._proposals(connection, actor, project_id).values()
                if (agent is None or p["agent"] == agent) and (state is None or p["state"] == state)
            ]
            found.sort(key=lambda p: (p.get("created_at") or 0, p["proposal_id"]))
            return {"proposals": found, "boundary": REPORT_BOUNDARY}

        return self._reader(principal, project_id, self._owner_guard(project_id), reader)

    def proposal(self, principal, project_id, proposal_id):
        def reader(connection, actor):
            found = self._proposals(connection, actor, project_id).get(proposal_id)
            if found is None:
                raise NotFound("Proposal was not found.")
            return {**found, "boundary": REPORT_BOUNDARY}

        return self._reader(principal, project_id, self._owner_guard(project_id), reader)

    def _ended_questions(self, connection, actor, project_id, asked) -> set[int]:
        """The cursors of the questions in ``asked`` (event rows) whose run is over.

        A run is over once a person (or the principal that asked) has requested its stop, or
        once a report made after the question says so: the run is the agent's last closed run, or
        it was among the agent's open runs before and no longer is. Only an agent name the
        asking principal has reported for counts, so no other host can close its questions. A
        run whose host went silent stays open: nothing recorded that it ended."""
        if not asked:
            return set()
        scope = (actor["org_id"], project_id)
        runs = {row["cursor"]: json.loads(row["payload_json"])["run_id"] for row in asked}
        # Any enrolled agent may request a stop; another agent's must not hide a question.
        stopped = {
            (row[0], None if row[2] == "human" else row[1])
            for row in connection.execute(
                "SELECT DISTINCT json_extract(e.payload_json,'$.run_id'), e.actor_principal_id, "
                "p.role FROM events e JOIN principals p ON p.id=e.actor_principal_id "
                "WHERE e.org_id=? AND e.project_id=? AND e.event_type=?",
                (*scope, STOP_EVENT),
            )
        }
        ended = {
            row["cursor"]
            for row in asked
            if stopped & {(runs[row["cursor"]], by) for by in (None, row["actor_principal_id"])}
        }
        hosted: dict[str, set[str]] = {}
        for host in {row["actor_principal_id"] for row in asked if row["cursor"] not in ended}:
            for agent in reported_names(connection, *scope, host=host):
                hosted.setdefault(agent, set()).add(host)
        reports = (
            f"FROM events WHERE org_id=? AND project_id=? AND {_IS_REPORT} "
            "AND json_extract(payload_json,'$.agent')=? "
        )
        for agent, hosts in hosted.items():
            of_agent = (*scope, agent)
            waiting = {}
            for row in asked:
                cursor, run_id = row["cursor"], runs[row["cursor"]]
                if cursor in ended or row["actor_principal_id"] not in hosts:
                    continue
                closed = connection.execute(
                    f"SELECT 1 {reports}"
                    "AND json_extract(payload_json,'$.status.last_run_outcome.run_id')=? "
                    "AND cursor>? LIMIT 1",
                    (*of_agent, run_id, cursor),
                ).fetchone()
                if closed is not None:
                    ended.add(cursor)
                else:
                    waiting[cursor] = run_id
            if not waiting:
                continue
            # The newest report that lists the open runs. A later one may leave the list out,
            # which says nothing about them and must not reopen a question already closed.
            listed = connection.execute(
                f"SELECT cursor, payload_json {reports}"
                "AND json_type(payload_json,'$.status.open_runs')='array' AND cursor>? "
                "ORDER BY cursor DESC LIMIT 1",
                (*of_agent, min(waiting)),
            ).fetchone()
            if listed is None:
                continue
            still_open = json.loads(listed["payload_json"])["status"]["open_runs"]
            was_open = (
                "AND EXISTS (SELECT 1 FROM json_each(events.payload_json,'$.status.open_runs') o "
                "WHERE o.value=?) "
            )
            for cursor, run_id in waiting.items():
                if listed["cursor"] < cursor or run_id in still_open:
                    continue
                # Nearest reports first: a run is normally listed around its question, so this
                # stops early. Only a run its host never listed is looked for in all of them.
                for side in ("AND cursor<? ORDER BY cursor DESC", "AND cursor>? ORDER BY cursor"):
                    if connection.execute(
                        f"SELECT 1 {reports}{was_open}{side} LIMIT 1",
                        (*of_agent, run_id, cursor),
                    ).fetchone():
                        ended.add(cursor)
                        break
        return ended

    def open_questions(self, principal, project_id):
        """The questions nobody has answered, of runs that can still use an answer."""

        def reader(connection, actor):
            asked = connection.execute(
                "SELECT cursor, created_at, actor_principal_id, payload_json FROM events "
                "WHERE org_id=? AND project_id=? AND event_type=? ORDER BY cursor DESC LIMIT ?",
                (actor["org_id"], project_id, QUESTION_EVENT, LIST_CAP),
            ).fetchall()
            answered = {
                (row[0], row[1])
                for row in connection.execute(
                    "SELECT json_extract(payload_json,'$.run_id'), "
                    "json_extract(payload_json,'$.question_id') FROM events WHERE org_id=? "
                    "AND project_id=? AND event_type=?",
                    (actor["org_id"], project_id, ANSWER_EVENT),
                )
            }
            ended = self._ended_questions(connection, actor, project_id, asked)
            out = []
            for row in asked:
                payload = json.loads(row["payload_json"])
                if (payload["run_id"], payload["question_id"]) in answered:
                    continue
                if row["cursor"] in ended:
                    continue
                out.append(
                    {
                        "run_id": payload["run_id"],
                        "question_id": payload["question_id"],
                        "question": payload["question"],
                        "options": payload.get("options") or [],
                        "recorded_at": row["created_at"],
                    }
                )
            return {"questions": out}

        return self._reader(principal, project_id, self._owner_guard(project_id), reader)

    def memory(
        self,
        principal,
        project_id,
        *,
        kind="memory",
        agent=None,
        key=None,
        after=0,
        limit=LIST_CAP,
    ):
        """Mirrored memory (the newest write of each key per agent) or notes, by cursor."""
        if agent is not None:
            _check_agent(agent)
        if kind not in MIRROR_EVENTS:
            raise StoreError("kind must be memory or notes.")
        if key is not None and kind != "memory":
            raise StoreError("Only memory is read by key.")
        # A host mirrors its writes in order, so an agent's newest event of a key is its value.
        latest = (
            "GROUP BY json_extract(payload_json,'$.agent'), json_extract(payload_json,'$.key')"
            if kind == "memory"
            else "GROUP BY cursor"
        )

        def reader(connection, actor):
            rows = connection.execute(
                "SELECT cursor, created_at, actor_principal_id, payload_json FROM events "
                "WHERE cursor IN (SELECT MAX(cursor) FROM events WHERE org_id=? AND project_id=? "
                "AND event_type=? AND (? IS NULL OR json_extract(payload_json,'$.agent')=?) "
                f"AND (? IS NULL OR json_extract(payload_json,'$.key')=?) {latest}) "
                "AND cursor>? ORDER BY cursor LIMIT ?",
                (
                    actor["org_id"],
                    project_id,
                    MIRROR_EVENTS[kind],
                    agent,
                    agent,
                    key,
                    key,
                    after,
                    limit + 1,
                ),
            ).fetchall()
            more, rows = len(rows) > limit, rows[:limit]
            fields = MirroredMemory if kind == "memory" else MirroredNote
            entries = []
            for row in rows:
                payload = json.loads(row["payload_json"])
                entries.append(
                    {
                        "agent": payload["agent"],
                        **{name: payload[name] for name in fields.model_fields},
                        "cursor": row["cursor"],
                        "recorded_at": row["created_at"],
                        "host_principal_id": row["actor_principal_id"],
                    }
                )
            return {
                "kind": kind,
                "entries": entries,
                "next_after": rows[-1]["cursor"] if rows else after,
                "more": more,
                "untrusted": True,
                "boundary": MIRROR_BOUNDARY,
            }

        return self._reader(principal, project_id, self._owner_guard(project_id), reader)

    # -- agent host -------------------------------------------------------------------------
    def _mirror(self, connection, actor, project_id, agent, kind, entries) -> None:
        """One event per entry this agent's hosts have not mirrored yet."""
        if not entries:
            return
        event = MIRROR_EVENTS[kind]
        name = "key" if kind == "memory" else "scope"
        known = {
            tuple(row)
            for row in connection.execute(
                f"SELECT json_extract(payload_json,'$.{name}'), "
                "json_extract(payload_json,'$.version'), json_extract(payload_json,'$.run_id') "
                "FROM events WHERE org_id=? AND project_id=? AND event_type=? "
                "AND json_extract(payload_json,'$.agent')=?",
                (actor["org_id"], project_id, event, agent),
            )
        }
        for entry in entries:
            # The run id too: a host whose store was replaced counts versions from 1 again.
            identity = (entry[name], entry["version"], entry["run_id"])
            if identity in known:
                continue
            known.add(identity)
            self._write(connection, actor, project_id, event, {"agent": agent, **entry})

    def report(self, principal, project_id, agent, key, payload):
        _check_agent(agent)
        body = self._body(AgentReport, payload)
        # An omitted field stays out of the request digest, so a report that carries no health
        # and is re-sent across an upgrade still replays.
        health = {name: body.pop(name) for name in AgentHealth.model_fields}
        health = {name: value for name, value in health.items() if value is not None}
        body |= health
        if len(json.dumps(body)) > REPORT_MAX_BYTES:
            raise StoreError("The report is too large.")

        ahead = self._read_ahead(principal, project_id)

        def guard(connection, actor, project):  # A new report and a replay both run this.
            self._host(connection, actor, project, agent, first_ok=True, ahead=ahead)

        def command(connection, actor):
            guard(connection, actor, project_id)
            cursor, at = self._write(
                connection,
                actor,
                project_id,
                REPORT_EVENT,
                {
                    "agent": agent,
                    "status": body["status"],
                    **({"health": health} if health else {}),
                    "log": body["log"],
                    "proposals": body["proposals"],
                    "has_status": 1,
                    "has_proposals": 1 if body["proposals"] else 0,
                    "scope": "agent_host_report",
                },
            )
            for kind in MIRROR_EVENTS:
                self._mirror(connection, actor, project_id, agent, kind, body[kind])
            return 201, {
                "event": REPORT_EVENT,
                "cursor": cursor,
                "recorded_at": at,
                "agent": agent,
                "boundary": REPORT_BOUNDARY,
            }

        return self._command(
            principal, project_id, key, f"/agents/{agent}/reports", body, guard, command
        )

    def inbox(self, principal, project_id, agent, *, after=0):
        _check_agent(agent)

        known: dict = {}

        def guard(connection, actor):
            nonlocal known  # The reader below runs in the same transaction.
            known = self._host(
                connection, actor, project_id, agent, first_ok=False, types=_STATUS_EVENTS
            )

        def reader(connection, actor):
            messages, controls = [], []
            sent = (MESSAGE_EVENT, *CONTROL_EVENTS)
            rows = self._agent_events(
                connection, actor, project_id, agent, sent, after=after, known=known
            )
            for row in rows:
                payload = json.loads(row["payload_json"])
                if row["event_type"] == MESSAGE_EVENT:
                    messages.append(
                        {
                            "message_id": f"msg-{row['cursor']}",
                            "cursor": row["cursor"],
                            "text": payload["text"],
                            "recorded_at": row["created_at"],
                        }
                    )
                else:
                    controls.append(
                        {
                            "cursor": row["cursor"],
                            "kind": row["event_type"].split(".", 1)[1],
                            "reason": payload.get("reason"),
                            "runs": payload.get("runs") or [],
                            "recorded_at": row["created_at"],
                        }
                    )
            answers = []
            # Only answers for runs this host reported for this agent (in a report's open runs,
            # waiting questions or log) or asked the question in: never another host's runs.
            for row in connection.execute(
                "SELECT a.cursor, a.created_at, a.payload_json FROM events a WHERE a.org_id=? "
                "AND a.project_id=? AND a.event_type=? AND a.cursor>? AND ("
                "EXISTS (SELECT 1 FROM events q WHERE q.org_id=a.org_id "
                "AND q.project_id=a.project_id AND q.event_type=? AND q.actor_principal_id=? "
                "AND json_extract(q.payload_json,'$.run_id')="
                "json_extract(a.payload_json,'$.run_id')) "
                "OR EXISTS (SELECT 1 FROM events r WHERE r.org_id=a.org_id "
                "AND r.project_id=a.project_id AND r.event_type=? AND r.actor_principal_id=? "
                "AND json_extract(r.payload_json,'$.agent')=? AND ("
                "EXISTS (SELECT 1 FROM json_each(r.payload_json,'$.status.open_runs') o "
                "WHERE o.value=json_extract(a.payload_json,'$.run_id')) "
                "OR EXISTS (SELECT 1 FROM json_each(r.payload_json,'$.log') l "
                "WHERE json_extract(l.value,'$.run_id')=json_extract(a.payload_json,'$.run_id')))"
                ")) ORDER BY a.cursor LIMIT ?",
                (
                    actor["org_id"],
                    project_id,
                    ANSWER_EVENT,
                    after,
                    QUESTION_EVENT,
                    actor["id"],
                    REPORT_EVENT,
                    actor["id"],
                    agent,
                    LIST_CAP,
                ),
            ):
                payload = json.loads(row["payload_json"])
                answers.append(
                    {
                        "cursor": row["cursor"],
                        "run_id": payload["run_id"],
                        "question_id": payload["question_id"],
                        "answer": payload["answer"],
                    }
                )
            # The head is the highest cursor both streams have delivered completely: a stream cut
            # at LIST_CAP holds the head at its last row, so nothing is skipped.
            ends = [(rows[-1]["cursor"] if rows else after, len(rows) >= LIST_CAP)]
            ends.append((answers[-1]["cursor"] if answers else after, len(answers) >= LIST_CAP))
            capped = [cursor for cursor, cut in ends if cut]
            head = min(capped) if capped else max(cursor for cursor, _ in ends)
            return {
                "agent": agent,
                "after": after,
                "head": head,
                "messages": messages,
                "controls": controls,
                "answers": answers,
                "paused": self._paused(connection, actor, project_id, agent, known),
                "killed": self._killed(connection, actor, project_id, known),
                "boundary": MESSAGE_BOUNDARY,
            }

        return self._reader(principal, project_id, guard, reader)


__all__ = [
    "AGENT_PATTERN",
    "AgentControl",
    "AgentHealth",
    "AgentHostBind",
    "AgentName",
    "AgentReport",
    "AgentTalkStore",
    "MirroredMemory",
    "MirroredNote",
    "SayToAgent",
]
