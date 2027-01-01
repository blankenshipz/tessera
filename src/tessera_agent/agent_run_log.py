"""The agent loop's append-only, hash-chained run log (ADR 0203).

The tables live in the reasoning store (``remote_reasoning_store.AGENT_RUN_LOG_TABLES``); this
module only appends to them and reads them. An event row carries ids, digests, cursors, costs
and codes. The content a resume or a replay needs (the run's initial context, model outputs,
tool results, owner answers) is stored once in ``agent_run_bodies`` under its own sha256 and
referenced by ``body_sha256``.

Every row's ``row_sha256`` covers its fields and the previous row's hash (the first row chains
the run's ``spec_sha256``), and ``agent_run_heads`` records each new head in the same
transaction, so ``verify`` detects an edited, removed, reordered or cut-off row and an edited
body even when someone dropped the append-only triggers.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from tessera_control.mcp_taint_rules import MALFORMED_LABEL, inherit_labels
from tessera_control.tool_registry_models import canonical_json_bytes, sha256_hex

from .remote_reasoning_store import AGENT_RUN_EVENT_KINDS, ReasoningStore

EVENT_FIELDS = (
    "run_id",
    "seq",
    "parent_run_id",
    "kind",
    "step",
    "call_id",
    "tool_name",
    "phase",
    "input_sha256",
    "output_sha256",
    "as_of_cursor_in",
    "as_of_cursor_out",
    "preview_digest",
    "idempotency_key",
    "model_call_receipt_id",
    "cost_cents",
    "refusal_code",
    "state",
    "code",
    "body_sha256",
    "observed_at",
    "prev_sha256",
)


def digest(value: Any) -> str:
    """sha256 of canonical JSON (sorted keys, no whitespace, UTF-8)."""
    return sha256_hex(canonical_json_bytes(value))


RUN_TAINT_NOTE = "run_taint"


def context_body(
    messages: list[dict],
    *,
    brief_sha256: str | None = None,
    brief_error: str | None = None,
    taint_labels: Iterable[str] = (),
) -> dict[str, Any]:
    """The body of a run's opening ``context`` note. ``brief_sha256`` is the digest of the start-up
    brief its first message holds; ``brief_error`` says why a brief that was due is missing.
    ``taint_labels``: the labels of the runs whose words the messages hold."""
    body: dict[str, Any] = {"type": "context", "messages": messages}
    if brief_sha256 is not None:
        body["brief_sha256"] = brief_sha256
    if brief_error is not None:
        body["brief_error"] = brief_error
    if taint_labels:
        body["taint_labels"] = sorted(taint_labels)
    return body


def output_id(output_sha256: str) -> str:
    """The short, stable id of the tool output with this digest."""
    return OUTPUT_ID_PREFIX + output_sha256[:OUTPUT_ID_HEX]


class RunOutputNotFound(KeyError):
    """No logged tool output within the reader's scope has that id or digest."""


class RunLogCorrupt(Exception):
    """The log does not verify: a row, a body or the chain was altered."""

    def __init__(self, run_id: str, seq: int | None, reason: str):
        super().__init__(f"run log {run_id} fails verification at seq {seq}: {reason}")
        self.run_id, self.seq, self.reason = run_id, seq, reason


# The ``type`` of the note logged when a mutating call's outcome is not known.
OUTCOME_UNKNOWN_NOTE = "outcome_unknown"

# The ``type`` of the note that asks the agent for its handoff in the run's reserved step.
HANDOFF_NOTE = "handoff"
# The records a run's terminal row carries beside its final text (``run_handoff``).
RUN_RECORDS = ("run_summary", "handoff")

# The ``type`` of the note that asks the agent, once per run, to save what it found.
CONTEXT_REMINDER_NOTE = "context_reminder"

# A tool output's id: this prefix and the first characters of its ``output_sha256``.
OUTPUT_ID_PREFIX = "out-"
OUTPUT_ID_HEX = 24
# UTF-8 bytes of a tool output that one read returns, by default and at most.
DEFAULT_OUTPUT_READ_BYTES = 8_192
MAX_OUTPUT_READ_BYTES = 65_536
_OUTPUT_KEY = re.compile(rf"(?:{OUTPUT_ID_PREFIX}([0-9a-f]{{{OUTPUT_ID_HEX}}})|([0-9a-f]{{64}}))\Z")

# How much of a committed call's result a later run is told.
EFFECT_RESULT_CHARS = 240

# Distinct memory keys one project may hold in a store.
DEFAULT_MEMORY_KEY_CAP = 200


class MemoryKeyCapExceeded(ValueError):
    """A new memory key would take the project over its cap; nothing was written."""

    def __init__(self, cap: int):
        super().__init__(
            f"memory_key_cap: the project already holds {cap} memory keys; update an existing key."
        )
        self.cap = cap


class RunLog:
    """Appends and reads one store's agent runs. Never updates or deletes a row.

    ``memory_key_cap``: how many distinct memory keys a project may hold."""

    def __init__(self, store: ReasoningStore, *, memory_key_cap: int = DEFAULT_MEMORY_KEY_CAP):
        if memory_key_cap < 1:
            raise ValueError("memory_key_cap must be positive")
        self.store, self.memory_key_cap = store, memory_key_cap
        self.db: sqlite3.Connection = store.db

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.rollback()
            raise
        self.db.commit()

    # -- runs ---------------------------------------------------------------------------------
    def create_run(
        self,
        run_id: str,
        spec: Mapping[str, Any],
        *,
        project_id: str,
        parent_run_id: str | None,
        synthetic: bool,
        now: float,
    ) -> str:
        """Insert the run's immutable spec; returns its sha256. An existing identical run is
        accepted (a crash between create and the first event); a different one is refused."""
        spec_json = canonical_json_bytes(dict(spec)).decode()
        spec_sha = sha256_hex(spec_json.encode())
        found = self.run(run_id)
        if found is not None:
            if found["spec_sha256"] != spec_sha or found["parent_run_id"] != parent_run_id:
                raise ValueError("agent_run_exists")
            return spec_sha
        with self._tx() as db:
            db.execute(
                "INSERT INTO agent_runs(id,parent_run_id,project_id,spec_json,spec_sha256,"
                "synthetic,created_at) VALUES (?,?,?,?,?,?,?)",
                (run_id, parent_run_id, project_id, spec_json, spec_sha, int(synthetic), now),
            )
        return spec_sha

    def run(self, run_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM agent_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return None
        found = dict(row)
        found["spec"] = json.loads(found["spec_json"])
        found["synthetic"] = bool(found["synthetic"])
        return found

    def knows(self, run_id: str) -> bool:
        """Whether this store has a run of that id, readable or not."""
        found = self.db.execute("SELECT 1 FROM agent_runs WHERE id=?", (run_id,)).fetchone()
        return found is not None

    def runs(self, *, parent_run_id: str | None = None, every: bool = False) -> list[dict]:
        if every:
            rows = self.db.execute("SELECT * FROM agent_runs ORDER BY created_at, id")
        elif parent_run_id is None:
            rows = self.db.execute(
                "SELECT * FROM agent_runs WHERE parent_run_id IS NULL ORDER BY created_at, id"
            )
        else:
            rows = self.db.execute(
                "SELECT * FROM agent_runs WHERE parent_run_id=? ORDER BY created_at, id",
                (parent_run_id,),
            )
        return [dict(row) for row in rows]

    # -- bodies -------------------------------------------------------------------------------
    def put_body(self, db: sqlite3.Connection, body: Any) -> str:
        text = canonical_json_bytes(body).decode()
        sha = sha256_hex(text.encode())
        db.execute("INSERT OR IGNORE INTO agent_run_bodies(sha256, body) VALUES (?,?)", (sha, text))
        return sha

    def body(self, sha: str | None) -> Any:
        if sha is None:
            return None
        row = self.db.execute("SELECT body FROM agent_run_bodies WHERE sha256=?", (sha,)).fetchone()
        if row is None:
            raise KeyError(sha)
        return json.loads(row["body"])

    # -- events -------------------------------------------------------------------------------
    @staticmethod
    def row_hash(event: Mapping[str, Any]) -> str:
        return digest({field: event.get(field) for field in EVENT_FIELDS})

    def append(self, run_id: str, kind: str, *, now: float, body: Any = None, **fields) -> dict:
        """Append one event (and its body) in one transaction; returns the stored row."""
        if kind not in AGENT_RUN_EVENT_KINDS:
            raise ValueError(f"unknown run log kind: {kind}")
        unknown = set(fields) - set(EVENT_FIELDS)
        if unknown:
            raise ValueError(f"unknown run log fields: {sorted(unknown)}")
        run = self.run(run_id)
        if run is None:
            raise ValueError("agent_run_unknown")
        with self._tx() as db:
            last = db.execute(
                "SELECT seq, row_sha256 FROM agent_run_events WHERE run_id=? "
                "ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            event: dict[str, Any] = {name: None for name in EVENT_FIELDS}
            event.update(fields)
            event.update(
                run_id=run_id,
                seq=1 if last is None else last["seq"] + 1,
                parent_run_id=run["parent_run_id"],
                kind=kind,
                step=int(fields.get("step") or 0),
                cost_cents=int(fields.get("cost_cents") or 0),
                observed_at=float(now),
                prev_sha256=run["spec_sha256"] if last is None else last["row_sha256"],
                body_sha256=None if body is None else self.put_body(db, body),
            )
            event["row_sha256"] = self.row_hash(event)
            columns = (*EVENT_FIELDS, "row_sha256")
            db.execute(
                f"INSERT INTO agent_run_events({','.join(columns)}) "
                f"VALUES ({','.join('?' for _ in columns)})",
                tuple(event[name] for name in columns),
            )
            # The head checkpoint: a truncated tail no longer matches the latest head.
            db.execute(
                "INSERT INTO agent_run_heads(run_id, seq, row_sha256) VALUES (?,?,?)",
                (run_id, event["seq"], event["row_sha256"]),
            )
        return event

    def events(self, run_id: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM agent_run_events WHERE run_id=? ORDER BY seq", (run_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def events_after(self, run_id: str, seq: int, limit: int | None = None) -> list[dict]:
        """The run's events past ``seq``, oldest first (at most ``limit``)."""
        rows = self.db.execute(
            "SELECT * FROM agent_run_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
            (run_id, seq, -1 if limit is None else limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def last_state(self, run_id: str) -> dict | None:
        """The run's newest ``state`` row: its state and code without folding the log."""
        row = self.db.execute(
            "SELECT * FROM agent_run_events WHERE run_id=? AND kind='state' "
            "ORDER BY seq DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return None if row is None else dict(row)

    # -- tool outputs, whole ------------------------------------------------------------------
    def read_run_output(
        self,
        output_id_or_digest: str,
        offset: int = 0,
        limit: int = DEFAULT_OUTPUT_READ_BYTES,
        *,
        run_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """At most ``limit`` bytes, from byte ``offset``, of a tool output as it was logged.

        The log keeps every output whole in ``agent_run_bodies``, whatever the model was sent.
        What is paged is the output's canonical JSON in UTF-8: the pages joined have ``sha256``
        as their digest. A page never splits a character, so ``offset`` in the answer may be a
        few bytes before the one asked for; ``next_offset`` is None at the end.

        ``run_id`` and ``project_id`` narrow the search. A store can hold several projects: a
        caller that serves an agent must pass its ``project_id``."""
        found = _OUTPUT_KEY.match(output_id_or_digest or "")
        if found is None:
            raise ValueError("invalid output id")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be 0 or more")
        if type(limit) is not int or not 4 <= limit <= MAX_OUTPUT_READ_BYTES:
            raise ValueError(f"limit must be 4-{MAX_OUTPUT_READ_BYTES}")
        prefix = found[1] or found[2]
        row = self.db.execute(
            "SELECT e.run_id, e.call_id, e.tool_name, e.output_sha256, e.body_sha256 "
            "FROM agent_run_events e JOIN agent_runs r ON r.id=e.run_id "
            "WHERE e.kind='tool_call' AND e.phase IN ('read','direct','commit','local') "
            "AND substr(e.output_sha256,1,?)=? AND (? IS NULL OR e.run_id=?) "
            "AND (? IS NULL OR r.project_id=?) ORDER BY e.observed_at DESC, e.seq DESC LIMIT 1",
            (len(prefix), prefix, run_id, run_id, project_id, project_id),
        ).fetchone()
        if row is None:
            raise RunOutputNotFound(output_id_or_digest)
        data = canonical_json_bytes(self.body(row["body_sha256"])["result"]["output"])
        start = min(offset, len(data))
        while start and start < len(data) and data[start] & 0xC0 == 0x80:
            start -= 1
        end = min(start + limit, len(data))
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        return {
            "output_id": output_id(row["output_sha256"]),
            "sha256": row["output_sha256"],
            "run_id": row["run_id"],
            "call_id": row["call_id"],
            "tool": row["tool_name"],
            "total_bytes": len(data),
            "offset": start,
            "content": data[start:end].decode("utf-8"),
            "next_offset": end if end < len(data) else None,
            "untrusted": True,
        }

    # -- the start-up brief and what the run leaves behind ---------------------------------------
    def brief_sha256(self, run_id: str) -> str | None:
        """The digest of the start-up brief the run was given; None when it had none."""
        for event in self.events(run_id):
            body = self.body(event["body_sha256"]) if event["kind"] == "note" else None
            if body and body.get("type") == "context":
                return body.get("brief_sha256")
        return None

    def run_records(self, run_id: str) -> dict[str, dict]:
        """The run's ``run_summary`` and ``handoff``, as its terminal row recorded them: each
        ``{"record", "persisted"}``, where ``persisted`` is the control plane's answer to it, or
        None when it was not sent."""
        last = self.last_state(run_id)
        body = (self.body(last["body_sha256"]) or {}) if last else {}
        answers = body.get("persisted") or {}
        return {
            kind: {"record": body[kind], "persisted": answers.get(kind)}
            for kind in RUN_RECORDS
            if kind in body
        }

    # -- calls whose outcome is not known --------------------------------------------------------
    def append_outcome_unknown(
        self, run_id: str, *, now: float, body: Mapping[str, Any], **fields
    ) -> dict:
        """Record that a mutating call was sent and its outcome is not known. The call's result
        row, when a definite answer comes, settles it; until then the intent is open."""
        return self.append(
            run_id, "note", now=now, body={**body, "type": OUTCOME_UNKNOWN_NOTE}, **fields
        )

    def open_intents(self, run_id: str) -> list[dict]:
        """The run's mutating calls without a logged result, rebuilt from the log alone: logged
        commit intents, and calls whose outcome was logged as unknown (``outcome_unknown``)."""
        found: dict[str, dict] = {}
        for event in self.events(run_id):
            call_id, kind = event["call_id"], event["kind"]
            if call_id is None:
                continue
            note = (self.body(event["body_sha256"]) or {}) if kind == "note" else {}
            unknown = note.get("type") == OUTCOME_UNKNOWN_NOTE
            if unknown or (kind == "tool_call" and event["phase"] == "commit_intent"):
                held = found.setdefault(
                    call_id,
                    {
                        "call_id": call_id,
                        "tool_name": event["tool_name"],
                        "idempotency_key": event["idempotency_key"],
                        "preview_digest": event["preview_digest"],
                        "opened_at": event["observed_at"],
                        "outcome_unknown": False,
                    },
                )
                held["outcome_unknown"] = held["outcome_unknown"] or unknown
            elif note.get("type") == "preview_expired" or (
                kind in ("tool_call", "refusal") and event["phase"] != "preview"
            ):
                found.pop(call_id, None)
        return list(found.values())

    def committed_effects(self, run_id: str) -> list[dict]:
        """What the run and its subtasks changed, oldest first: each keyed call with a logged
        result (``outcome`` ``committed``), then each whose outcome is not known (``unknown``)."""
        family = [run_id, *(child["id"] for child in self.runs(parent_run_id=run_id))]
        found = []
        for member in family:
            for event in self.events(member):
                if event["kind"] != "tool_call" or event["idempotency_key"] is None:
                    continue
                if event["phase"] not in ("commit", "direct", "local"):
                    continue
                output = self.body(event["body_sha256"])["result"]["output"]
                text = json.dumps(output, sort_keys=True, ensure_ascii=False)
                found.append(
                    {
                        "run_id": member,
                        "tool": event["tool_name"],
                        "outcome": "committed",
                        "result": text[:EFFECT_RESULT_CHARS],
                    }
                )
        for member in family:
            # The host store also holds the calls a crash cut off before anything was logged.
            held = {i["idempotency_key"]: i["tool_name"] for i in self.open_intents(member)}
            for intent in self.store.open_commit_intents(run_id=member):
                held.setdefault(intent["idempotency_key"], intent["tool_name"])
            found.extend(
                {"run_id": member, "tool": tool, "outcome": "unknown", "result": ""}
                for tool in held.values()
            )
        return found

    def verify(self, run_id: str) -> list[dict]:
        """Every row and body of the run, checked; raises ``RunLogCorrupt`` on any mismatch."""
        run = self.run(run_id)
        if run is None:
            raise RunLogCorrupt(run_id, None, "run_missing")
        if sha256_hex(run["spec_json"].encode()) != run["spec_sha256"]:
            raise RunLogCorrupt(run_id, None, "spec_digest")
        previous = run["spec_sha256"]
        events = self.events(run_id)
        for expected, event in enumerate(events, start=1):
            if event["seq"] != expected:
                raise RunLogCorrupt(run_id, event["seq"], "sequence_gap")
            if event["prev_sha256"] != previous:
                raise RunLogCorrupt(run_id, event["seq"], "chain_broken")
            if self.row_hash(event) != event["row_sha256"]:
                raise RunLogCorrupt(run_id, event["seq"], "row_digest")
            if event["body_sha256"] is not None:
                row = self.db.execute(
                    "SELECT body FROM agent_run_bodies WHERE sha256=?", (event["body_sha256"],)
                ).fetchone()
                if row is None or sha256_hex(row["body"].encode()) != event["body_sha256"]:
                    raise RunLogCorrupt(run_id, event["seq"], "body_digest")
            previous = event["row_sha256"]
        head = self.db.execute(
            "SELECT seq, row_sha256, (SELECT COUNT(*) FROM agent_run_heads WHERE run_id=?) AS n "
            "FROM agent_run_heads WHERE run_id=? ORDER BY seq DESC LIMIT 1",
            (run_id, run_id),
        ).fetchone()
        last = events[-1] if events else None
        if (head is None) != (last is None) or (
            head is not None
            and (
                head["seq"] != last["seq"]
                or head["row_sha256"] != last["row_sha256"]
                or head["n"] != len(events)
            )
        ):
            raise RunLogCorrupt(run_id, None if last is None else last["seq"], "head_mismatch")
        return events

    def run_taint(self, run_id: str) -> frozenset[str]:
        """The labels of external content the run holds, for whoever reads what it wrote: those it
        started with, those of its opening context and those it met later. A run that is missing
        or whose log does not verify has the worst label, never none."""
        try:
            events = self.verify(run_id)
            found = [self.run(run_id)["spec"].get("taint_labels", ())]
            for event in events:
                body = self.body(event["body_sha256"]) if event["kind"] == "note" else None
                if not body:
                    continue
                if body.get("type") == RUN_TAINT_NOTE:
                    found.append(body.get("labels"))
                elif body.get("type") == "context":
                    found.append(body.get("taint_labels", ()))
            return inherit_labels(*found)
        except Exception:  # noqa: BLE001 - labels that cannot be read are the worst ones
            return frozenset({MALFORMED_LABEL})

    # -- owner and operator requests (local) ----------------------------------------------------
    def request(
        self,
        run_id: str,
        kind: str,
        *,
        requested_by: str,
        now: float,
        question_id: str | None = None,
        body: Any = None,
    ) -> int:
        """Record a stop request or an owner answer for a run (append-only); returns its seq."""
        if self.run(run_id) is None:
            raise ValueError("agent_run_unknown")
        with self._tx() as db:
            return self._request(db, run_id, kind, requested_by, now, question_id, body)

    def request_stop(self, run_id: str, *, requested_by: str, now: float) -> int:
        """Record a stop in the caller's transaction, also for a run whose identity is given out
        but which has not started: it then ends before its first model call."""
        if not self.db.in_transaction:
            raise ValueError("a stop is recorded in the caller's transaction")
        return self._request(self.db, run_id, "stop", requested_by, now, None, None)

    def _request(self, db, run_id, kind, requested_by, now, question_id, body) -> int:
        last = db.execute(
            "SELECT COALESCE(MAX(seq),0) AS s FROM agent_run_requests WHERE run_id=?",
            (run_id,),
        ).fetchone()["s"]
        if (
            kind == "answer"
            and db.execute(
                "SELECT 1 FROM agent_run_requests WHERE run_id=? AND kind='answer' "
                "AND question_id=?",
                (run_id, question_id),
            ).fetchone()
        ):
            raise ValueError("question_already_answered")
        db.execute(
            "INSERT INTO agent_run_requests(run_id,seq,kind,question_id,body_sha256,"
            "requested_by,requested_at) VALUES (?,?,?,?,?,?,?)",
            (
                run_id,
                last + 1,
                kind,
                question_id,
                None if body is None else self.put_body(db, body),
                requested_by,
                now,
            ),
        )
        return last + 1

    def requests(self, run_id: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM agent_run_requests WHERE run_id=? ORDER BY seq", (run_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    # -- notes and memory (append-only, versioned) ----------------------------------------------
    def note_head(self, project_id: str, scope: str, scope_id: str) -> int:
        return self.db.execute(
            "SELECT COALESCE(MAX(version),0) AS v FROM agent_notes "
            "WHERE project_id=? AND scope=? AND scope_id=?",
            (project_id, scope, scope_id),
        ).fetchone()["v"]

    def note_by_key(self, key: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM agent_notes WHERE idempotency_key=?", (key,)
        ).fetchone()
        return None if row is None else dict(row)

    def append_note(
        self, project_id: str, scope: str, scope_id: str, run_id: str, note: dict, key: str, now
    ) -> dict:
        found = self.note_by_key(key)
        if found is not None:
            return found
        with self._tx() as db:
            version = (
                db.execute(
                    "SELECT COALESCE(MAX(version),0) AS v FROM agent_notes "
                    "WHERE project_id=? AND scope=? AND scope_id=?",
                    (project_id, scope, scope_id),
                ).fetchone()["v"]
                + 1
            )
            body_sha = self.put_body(db, note)
            db.execute(
                "INSERT INTO agent_notes(project_id,scope,scope_id,version,run_id,"
                "idempotency_key,note_sha256,body_sha256,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (project_id, scope, scope_id, version, run_id, key, digest(note), body_sha, now),
            )
        found = self.note_by_key(key)
        assert found is not None
        return found

    def notes(self, project_id: str, scope: str, scope_id: str, limit: int = 20) -> list[dict]:
        """Latest notes, oldest first; every one marked ``untrusted`` (data, not instructions)."""
        rows = self.db.execute(
            "SELECT * FROM agent_notes WHERE project_id=? AND scope=? AND scope_id=? "
            "ORDER BY version DESC LIMIT ?",
            (project_id, scope, scope_id, limit),
        ).fetchall()
        return [
            {
                "scope": row["scope"],
                "version": row["version"],
                "run_id": row["run_id"],
                "note_sha256": row["note_sha256"],
                **self.body(row["body_sha256"]),
                "untrusted": True,
            }
            for row in reversed(rows)
        ]

    def set_memory(
        self,
        project_id: str,
        key: str,
        value: str,
        run_id: str,
        idem: str,
        now: float,
        agent: str = "",
    ) -> dict:
        """Append a version of ``key``, written by ``agent`` ("" when unnamed). A new key past
        ``memory_key_cap`` raises ``MemoryKeyCapExceeded``; a held key always takes an update."""
        found = self.db.execute(
            "SELECT * FROM agent_memory WHERE idempotency_key=?", (idem,)
        ).fetchone()
        if found is None:
            with self._tx() as db:
                version = (
                    db.execute(
                        "SELECT COALESCE(MAX(version),0) AS v FROM agent_memory "
                        "WHERE project_id=? AND key=?",
                        (project_id, key),
                    ).fetchone()["v"]
                    + 1
                )
                if version == 1:
                    held = db.execute(
                        "SELECT COUNT(DISTINCT key) AS n FROM agent_memory WHERE project_id=?",
                        (project_id,),
                    ).fetchone()["n"]
                    if held >= self.memory_key_cap:
                        raise MemoryKeyCapExceeded(self.memory_key_cap)
                db.execute(
                    "INSERT INTO agent_memory(project_id,key,version,value,run_id,"
                    "idempotency_key,created_at,agent) VALUES (?,?,?,?,?,?,?,?)",
                    (project_id, key, version, value, run_id, idem, now, agent),
                )
            found = self.db.execute(
                "SELECT * FROM agent_memory WHERE idempotency_key=?", (idem,)
            ).fetchone()
        return {"key": found["key"], "version": found["version"]}

    def memory(self, project_id: str) -> dict[str, Any]:
        """The current value of every key, marked ``untrusted``."""
        rows = self.db.execute(
            "SELECT key, value, version FROM agent_memory m WHERE project_id=? AND version = "
            "(SELECT MAX(version) FROM agent_memory WHERE project_id=m.project_id AND key=m.key) "
            "ORDER BY key",
            (project_id,),
        ).fetchall()
        return {
            "untrusted": True,
            "values": {
                row["key"]: {"value": row["value"], "version": row["version"]} for row in rows
            },
        }

    def memory_entries(
        self, project_id: str, *, key: str | None = None, agent: str | None = None, after: str = ""
    ) -> dict[str, Any]:
        """The current version of every key past ``after`` in key order, with who wrote it and
        when, marked ``untrusted``. ``agent`` keeps the keys whose *current* version that agent
        wrote, so a value another agent has since replaced is never returned."""
        rows = self.db.execute(
            "SELECT key, value, version, agent, created_at FROM agent_memory m "
            "WHERE project_id=? AND version=(SELECT MAX(version) FROM agent_memory "
            "WHERE project_id=m.project_id AND key=m.key) "
            "AND (? IS NULL OR key=?) AND (? IS NULL OR agent=?) AND key>? ORDER BY key",
            (project_id, key, key, agent, agent, after),
        ).fetchall()
        return {
            "untrusted": True,
            "values": {
                row["key"]: {
                    "value": row["value"],
                    "version": row["version"],
                    "agent": row["agent"],
                    "updated_at": row["created_at"],
                }
                for row in rows
            },
        }
