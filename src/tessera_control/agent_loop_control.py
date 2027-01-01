"""Recorded requests to pause the operator's standing agent loop (ADR 0089).

The loop's local kill switch is a marker file the operator's machine reads. This store adds the
platform record: one ``agent_loop.paused`` event, written in the same transaction as the
idempotency record. It changes nothing else (no loop state, campaign, job or gate) and it is a
request record only; it does not prove the loop saw the marker and is not a model-call receipt.

Authorization: recording a pause and listing recorded pauses both accept a human or an agent
credential enrolled with ``loop:pause`` in the project. Every other credential (workers,
agents without the action, agents of another project) is refused, and the project is looked up
inside the caller's tenant, so a foreign project reads as not found.
"""

import hashlib
import json
import logging
import re
from typing import Annotated

from pydantic import Field, StringConstraints

from .agent_research import AgentResearchStore
from .models import NonBlank200, StrictRequest
from .store import Conflict, Forbidden, NotFound, _connect, canonical_digest

_LOG = logging.getLogger(__name__)

EVENT_TYPE = "agent_loop.paused"
SCOPE = "local_kill_switch_request"
BOUNDARY = (
    "Records that a pause was requested. It does not prove the operator's loop saw the marker "
    "and is not a model-call receipt."
)
LIST_CAP = 200


ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,128}$"
_ID = re.compile(ID_PATTERN)
Text8000 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
IdStr = Annotated[str, StringConstraints(pattern=ID_PATTERN)]

STOP_EVENT = "agent_run.stop_requested"
KILL_EVENT = "agent_loop.killed"
CLEAR_EVENT = "agent_loop.kill_cleared"
# The owner's per-agent pause flag, written by ``agent_talk`` (which imports this module).
AGENT_PAUSE_EVENT = "agent.paused"
AGENT_RESUME_EVENT = "agent.resumed"
# The agent host's report: the persisted record of which agent a run belongs to.
AGENT_REPORT_EVENT = "agent.reported"
QUESTION_EVENT = "agent_run.owner_question"
ANSWER_EVENT = "agent_run.owner_answer"
STOP_BOUNDARY = (
    "Records a request to stop this run. It does not prove the run observed it; the run log "
    "records observation separately."
)
KILL_BOUNDARY = (
    "Records a project-wide kill request covering every agent run of the project. It does not "
    "prove any run observed it; the run log records observation separately."
)
CLEAR_BOUNDARY = (
    "Records that the project kill flag was cleared. The operator's local marker file is "
    "removed separately; this does not restart any run."
)
QUESTION_BOUNDARY = (
    "Records a question for the project owner. It is not an approval request and grants nothing."
)
ANSWER_BOUNDARY = "Records the owner's answer as data. An answer is never a grant or an approval."
SIGNALS_BOUNDARY = (
    "Recorded requests and answers only. Reading them does not prove a run acted on them."
)


class PauseAgentLoop(StrictRequest):
    reason: NonBlank200


class StopAgentRun(StrictRequest):
    reason: NonBlank200


class AskOwner(StrictRequest):
    question_id: IdStr
    question: Text8000
    options: Annotated[list[Text8000], Field(max_length=8)] | None = None


class AnswerOwnerQuestion(StrictRequest):
    answer: Text8000


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _check_id(value, name):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"{name} is invalid.")


class AgentLoopControlStore(AgentResearchStore):
    def _authorize(self, connection, actor, project_id):
        if actor["role"] == "agent":
            self._scope(connection, actor, "loop:pause")
        elif actor["role"] != "human":
            raise Forbidden("Only a human or an enrolled agent may control the agent loop.")
        self._project(connection, actor, project_id)

    @staticmethod
    def _record(cursor, recorded_at, principal_id, extra=None):
        return {
            "event": EVENT_TYPE,
            "cursor": cursor,
            "recorded_at": recorded_at,
            "principal_id": principal_id,
            "boundary": BOUNDARY,
            **(extra or {}),
        }

    def pause(self, principal, project_id, key, payload):
        body = self._body(PauseAgentLoop, payload)
        reason = body["reason"]

        def command(connection, actor):
            self._authorize(connection, actor, project_id)
            self._event(
                connection,
                actor,
                project_id,
                None,
                EVENT_TYPE,
                1,
                {
                    "project_id": project_id,
                    "principal_id": actor["id"],
                    "credential_id": actor["credential_id"],
                    "credential_kind": actor.get("kind"),
                    "reason_sha256": hashlib.sha256(reason.encode()).hexdigest(),
                    "reason": reason,
                    "scope": SCOPE,
                },
            )
            row = connection.execute(
                "SELECT cursor, created_at FROM events WHERE cursor=last_insert_rowid()"
            ).fetchone()
            return 201, self._record(row["cursor"], row["created_at"], actor["id"])

        return self._mutate(
            principal,
            key,
            "POST",
            f"/projects/{project_id}/agent-loop/pause",
            canonical_digest(body),
            command,
            replay_guard=lambda c, a, r: self._authorize(c, a, project_id),
        )

    def _owner_only(self, connection, actor, project_id):
        # Owner-only routes, classified `owner` in the route-access table; the route gate refuses
        # non-owner principals first and this human-role check stays as defence in depth.
        if actor["role"] != "human":
            raise Forbidden("Only the project owner (a human) may do this.")
        self._project(connection, actor, project_id)

    def _write(self, connection, actor, project_id, event_type, payload):
        self._event(
            connection,
            actor,
            project_id,
            None,
            event_type,
            1,
            {
                "project_id": project_id,
                "principal_id": actor["id"],
                "credential_id": actor["credential_id"],
                "credential_kind": actor.get("kind"),
                **payload,
            },
        )
        row = connection.execute(
            "SELECT cursor, created_at FROM events WHERE cursor=last_insert_rowid()"
        ).fetchone()
        return row["cursor"], row["created_at"]

    def _command(self, principal, project_id, key, path, body, guard, command):
        return self._mutate(
            principal,
            key,
            "POST",
            f"/projects/{project_id}{path}",
            canonical_digest(body),
            command,
            replay_guard=lambda c, a, r: guard(c, a, project_id),
        )

    def _reasoned(
        self, principal, project_id, key, payload, *, run_id, path, event, boundary, owner
    ):
        body = self._body(StopAgentRun, payload)
        reason = body["reason"]
        if run_id is not None:
            _check_id(run_id, "run_id")
        guard = self._owner_only if owner else self._authorize

        def command(connection, actor):
            guard(connection, actor, project_id)
            extra = {"run_id": run_id} if run_id is not None else {}
            cursor, at = self._write(
                connection,
                actor,
                project_id,
                event,
                {
                    **extra,
                    "reason": reason,
                    "reason_sha256": _sha(reason),
                    "scope": "agent_run_stop_request" if run_id is not None else event,
                },
            )
            return 201, {
                "event": event,
                "cursor": cursor,
                "recorded_at": at,
                "principal_id": actor["id"],
                **extra,
                "boundary": boundary,
            }

        return self._command(principal, project_id, key, path, body, guard, command)

    def stop_run(self, principal, project_id, run_id, key, payload):
        return self._reasoned(
            principal,
            project_id,
            key,
            payload,
            run_id=run_id,
            path=f"/agent-runs/{run_id}/stop",
            event=STOP_EVENT,
            boundary=STOP_BOUNDARY,
            owner=False,
        )

    def kill(self, principal, project_id, key, payload):
        return self._reasoned(
            principal,
            project_id,
            key,
            payload,
            run_id=None,
            path="/agent-loop/kill",
            event=KILL_EVENT,
            boundary=KILL_BOUNDARY,
            owner=True,
        )

    def clear_kill(self, principal, project_id, key, payload):
        return self._reasoned(
            principal,
            project_id,
            key,
            payload,
            run_id=None,
            path="/agent-loop/kill/clear",
            event=CLEAR_EVENT,
            boundary=CLEAR_BOUNDARY,
            owner=True,
        )

    @staticmethod
    def _find_question(connection, actor, project_id, run_id, question_id):
        return connection.execute(
            "SELECT cursor FROM events WHERE org_id=? AND project_id=? AND event_type=? "
            "AND json_extract(payload_json,'$.run_id')=? "
            "AND json_extract(payload_json,'$.question_id')=? ORDER BY cursor LIMIT 1",
            (actor["org_id"], project_id, QUESTION_EVENT, run_id, question_id),
        ).fetchone()

    def ask(self, principal, project_id, run_id, key, payload):
        body = self._body(AskOwner, payload)
        _check_id(run_id, "run_id")
        question_id = body["question_id"]
        options = body.get("options") or []

        def command(connection, actor):
            self._authorize(connection, actor, project_id)
            if self._find_question(connection, actor, project_id, run_id, question_id):
                raise Conflict("That question_id already exists for this run.")
            cursor, at = self._write(
                connection,
                actor,
                project_id,
                QUESTION_EVENT,
                {
                    "run_id": run_id,
                    "question_id": question_id,
                    "question": body["question"],
                    "question_sha256": _sha(body["question"]),
                    "options": options,
                    "scope": "agent_run_owner_question",
                },
            )
            return 201, {
                "event": QUESTION_EVENT,
                "cursor": cursor,
                "recorded_at": at,
                "principal_id": actor["id"],
                "run_id": run_id,
                "question_id": question_id,
                "boundary": QUESTION_BOUNDARY,
            }

        return self._command(
            principal, project_id, key, f"/agent-runs/{run_id}/questions", body,
            self._authorize, command,
        )  # fmt: skip

    def answer(self, principal, project_id, run_id, question_id, key, payload):
        body = self._body(AnswerOwnerQuestion, payload)
        _check_id(run_id, "run_id")
        _check_id(question_id, "question_id")
        text = body["answer"]

        def command(connection, actor):
            self._owner_only(connection, actor, project_id)
            if not self._find_question(connection, actor, project_id, run_id, question_id):
                raise NotFound("Question was not found.")
            done = connection.execute(
                "SELECT cursor FROM events WHERE org_id=? AND project_id=? AND event_type=? "
                "AND json_extract(payload_json,'$.run_id')=? "
                "AND json_extract(payload_json,'$.question_id')=? LIMIT 1",
                (actor["org_id"], project_id, ANSWER_EVENT, run_id, question_id),
            ).fetchone()
            if done:
                raise Conflict("That question was already answered.")
            cursor, at = self._write(
                connection,
                actor,
                project_id,
                ANSWER_EVENT,
                {
                    "run_id": run_id,
                    "question_id": question_id,
                    "answer": text,
                    "answer_sha256": _sha(text),
                    "scope": "agent_run_owner_answer",
                },
            )
            return 201, {
                "event": ANSWER_EVENT,
                "cursor": cursor,
                "recorded_at": at,
                "principal_id": actor["id"],
                "run_id": run_id,
                "question_id": question_id,
                "boundary": ANSWER_BOUNDARY,
            }

        return self._command(
            principal, project_id, key,
            f"/agent-runs/{run_id}/questions/{question_id}/answer", body,
            self._owner_only, command,
        )  # fmt: skip

    def _read(self, principal, project_id, run_id, reader):
        _check_id(run_id, "run_id")
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN")
            actor = self._actor(connection, principal)
            self._authorize(connection, actor, project_id)
            return reader(connection, actor)
        finally:
            connection.close()

    @staticmethod
    def _run_events(connection, actor, project_id, run_id, event_type, order="ASC", limit=None):
        return connection.execute(
            "SELECT cursor, created_at, actor_principal_id, payload_json FROM events "
            "WHERE org_id=? AND project_id=? AND event_type=? "
            "AND json_extract(payload_json,'$.run_id')=? "
            f"ORDER BY cursor {order} LIMIT ?",
            (actor["org_id"], project_id, event_type, run_id, limit or LIST_CAP),
        ).fetchall()

    def list_questions(self, principal, project_id, run_id):
        def reader(connection, actor):
            questions = self._run_events(
                connection, actor, project_id, run_id, QUESTION_EVENT, limit=LIST_CAP
            )
            answered = {
                json.loads(r["payload_json"])["question_id"]
                for r in self._run_events(
                    connection, actor, project_id, run_id, ANSWER_EVENT, limit=100000
                )
            }
            out = []
            for row in questions:
                payload = json.loads(row["payload_json"])
                out.append(
                    {
                        "run_id": run_id,
                        "question_id": payload["question_id"],
                        "question": payload["question"],
                        "options": payload.get("options", []),
                        "cursor": row["cursor"],
                        "recorded_at": row["created_at"],
                        "answered": payload["question_id"] in answered,
                    }
                )
            return {"questions": out}

        return self._read(principal, project_id, run_id, reader)

    @staticmethod
    def _reported_by(connection, actor, project_id, run_id, agents=None):
        """The agents (of ``agents``, or any) whose host reported the run as theirs: open in a
        report's status, or in its log."""
        marks = ",".join("?" for _ in agents or ())
        among = f"AND json_extract(r.payload_json,'$.agent') IN ({marks}) " if agents else ""
        rows = connection.execute(
            "SELECT DISTINCT json_extract(r.payload_json,'$.agent') FROM events r "
            "WHERE r.org_id=? AND r.project_id=? AND r.event_type=? "
            # A run id is plain ASCII, stored as it is: most reports are ruled out unparsed.
            f"AND instr(r.payload_json,?)>0 {among}AND ("
            "EXISTS (SELECT 1 FROM json_each(r.payload_json,'$.status.open_runs') o "
            "WHERE o.value=?) "
            "OR EXISTS (SELECT 1 FROM json_each(r.payload_json,'$.log') l "
            "WHERE json_extract(l.value,'$.run_id')=?))",
            (
                actor["org_id"],
                project_id,
                AGENT_REPORT_EVENT,
                f'"{run_id}"',
                *(agents or ()),
                run_id,
                run_id,
            ),
        )
        return {row[0] for row in rows}

    def _agents_of(self, connection, actor, project_id, run_id, among):
        """Those of the agents ``among`` that the run belongs to.

        The hosts' reports say whose run it is; a host reports a run before it starts it. Only a
        run that no report names is taken for the agent its identity starts with
        (``<agent>.<stamp>.w<n>``)."""
        if not among:
            return set()
        found = self._reported_by(connection, actor, project_id, run_id, among)
        named = run_id.split(".", 1)[0]
        if found or named not in among:
            return found
        return set() if self._reported_by(connection, actor, project_id, run_id) else {named}

    def _run_level(self, connection, actor, project_id, run_id) -> str:
        """The involvement level that applies to the run. ``hands_on``, the strictest, when it
        cannot be worked out: the stop, kill and answers beside it must be read whatever happens
        here."""
        from .involvement import HANDS_ON, run_level, set_agents  # it imports this module

        try:
            org_id = actor["org_id"]
            agents = self._agents_of(
                connection, actor, project_id, run_id, set_agents(connection, org_id, project_id)
            )
            # The host itself reads the signals of its runs.
            principals = [actor["id"]] if actor["role"] == "agent" else []
            return run_level(connection, org_id, project_id, agents=agents, principals=principals)
        except Exception:  # noqa: BLE001 - see above
            _LOG.warning("The involvement level of a run could not be read.", exc_info=True)
            return HANDS_ON

    def _run_pause(self, connection, actor, project_id, run_id):
        """The pause in effect for the run's agent, or None. If several agents reported the run,
        a pause of any holds."""
        latest = connection.execute(
            "SELECT json_extract(payload_json,'$.agent') AS agent, MAX(cursor) AS cursor, "
            "created_at, actor_principal_id, event_type FROM events "
            "WHERE org_id=? AND project_id=? AND event_type IN (?, ?) GROUP BY agent",
            (actor["org_id"], project_id, AGENT_PAUSE_EVENT, AGENT_RESUME_EVENT),
        )
        paused = {row["agent"]: row for row in latest if row["event_type"] == AGENT_PAUSE_EVENT}
        if not paused:
            return None
        found = self._agents_of(connection, actor, project_id, run_id, tuple(paused))
        return max((paused[agent] for agent in found), key=lambda r: r["cursor"], default=None)

    def signals(self, principal, project_id, run_id):
        def reader(connection, actor):
            def mark(row):
                return {
                    "cursor": row["cursor"],
                    "recorded_at": row["created_at"],
                    "principal_id": row["actor_principal_id"],
                }

            stop = self._run_events(connection, actor, project_id, run_id, STOP_EVENT, limit=1)
            kills = connection.execute(
                "SELECT cursor, created_at, actor_principal_id, event_type FROM events "
                "WHERE org_id=? AND project_id=? AND event_type IN (?, ?) "
                "ORDER BY cursor DESC LIMIT 1",
                (actor["org_id"], project_id, KILL_EVENT, CLEAR_EVENT),
            ).fetchone()
            pause = self._run_pause(connection, actor, project_id, run_id)
            kill = mark(kills) if kills and kills["event_type"] == KILL_EVENT else None
            answers = []
            for row in self._run_events(
                connection, actor, project_id, run_id, ANSWER_EVENT, limit=LIST_CAP
            ):
                payload = json.loads(row["payload_json"])
                answers.append(
                    {
                        "question_id": payload["question_id"],
                        "answer": payload["answer"],
                        **mark(row),
                    }
                )
            head = connection.execute(
                "SELECT COALESCE(MAX(cursor),0) AS h FROM events WHERE org_id=? AND project_id=?",
                (actor["org_id"], project_id),
            ).fetchone()
            return {
                "run_id": run_id,
                "stop": mark(stop[0]) if stop else None,
                "kill": kill,
                "answers": answers,
                # Present only while the run's agent is paused.
                **({"pause": mark(pause)} if pause is not None else {}),
                "involvement_level": self._run_level(connection, actor, project_id, run_id),
                "head": head["h"],
                "boundary": SIGNALS_BOUNDARY,
            }

        return self._read(principal, project_id, run_id, reader)

    def list_pauses(self, principal, project_id, offset=0, limit=100):
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN")
            actor = self._actor(connection, principal)
            self._authorize(connection, actor, project_id)
            rows = connection.execute(
                "SELECT cursor, created_at, actor_principal_id, payload_json FROM events "
                "WHERE org_id=? AND project_id=? AND event_type=? "
                "ORDER BY cursor DESC LIMIT ? OFFSET ?",
                (actor["org_id"], project_id, EVENT_TYPE, min(limit, LIST_CAP), offset),
            ).fetchall()
            return [
                self._record(
                    row["cursor"],
                    row["created_at"],
                    row["actor_principal_id"],
                    {
                        k: v
                        for k, v in json.loads(row["payload_json"]).items()
                        if k != "principal_id"
                    },
                )
                for row in rows
            ]
        finally:
            connection.close()
