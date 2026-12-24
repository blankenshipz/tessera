"""Preview and commit for mutating agent tools (ADR 0201).

``preview`` evaluates a call the way the commit would (validation and every guardrail) and
writes nothing except one expiring ``agent_tool_previews`` row. It returns
``{preview_digest, effect_summary, refusal, as_of_cursor, expires_at}``. A refused preview gets
no digest and cannot be committed.

``commit`` needs that digest and an idempotency key. It refuses ``preview_required`` (no live
preview by this principal for this tool), ``preview_expired``, ``preview_mismatch`` (other
arguments) and ``preview_stale`` (the recomputed effect differs: the state moved under the
preview), then re-runs every guardrail (a guardrail that now refuses refuses the commit with
its own code) and performs the effect through the tool's ordinary path. The key is looked up
before anything about the preview is judged: a commit replayed with the same key returns the
first result without re-evaluating anything, also once the preview expired or was purged. A
refusal is given only after a second look at the key, so a re-send that overlaps its own first
request is answered with that request's result and never with a refusal it caused itself. While
the preview is bound to the key and has no result yet, the answer is a 503 with the code
``commit_in_progress``: send the same key again. It ends ``COMMIT_GRACE`` after the preview's
expiry, for a request that died with its process.

Nothing here approves anything. The campaign adapter submits through the ordinary
``submit_campaign`` path, which grants nothing; a person, or the delegated approval agent
within its caps, still approves the digest.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from pydantic import ValidationError

from .agent_tool_cursor import decode_cursor, encode_cursor, org_head
from .store import Forbidden, NotFound, StoreError, _connect, canonical_digest
from .tool_registry import Refusal, ToolRefused
from .tool_registry_models import canonical_json_bytes, sha256_hex

PREVIEW_TTL = timedelta(minutes=15)
# How long past its preview's expiry a commit that began in time may still be at work.
COMMIT_GRACE = timedelta(minutes=10)
COMMIT_IN_PROGRESS = "commit_in_progress"
_USED_DETAIL = (
    "That preview was already committed under another idempotency key; replay that key, "
    "or preview again later."
)


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def refusal_from_error(error: Exception) -> Refusal:
    """A stable code for an underlying store refusal; its detail is kept unchanged."""
    code = getattr(error, "code", None)
    if isinstance(code, str) and code:
        return Refusal(code, str(error))
    if isinstance(error, ValidationError):
        return Refusal("invalid_request", "Invalid request.")
    if isinstance(error, Forbidden):
        return Refusal("forbidden", str(error))
    if isinstance(error, NotFound):
        return Refusal("not_found", str(error))
    from .store import Conflict

    if isinstance(error, Conflict):
        return Refusal("conflict", str(error))
    return Refusal("invalid", str(error))


@dataclass(frozen=True)
class Evaluation:
    """What a commit would do now: a canonical effect, a summary for the model, or a refusal."""

    effect: Mapping[str, Any] | None
    summary: str
    refusal: Refusal | None = None


@dataclass(frozen=True)
class CallContext:
    principal: dict[str, Any]
    project_id: str
    database_path: Any
    run_id: str | None = None
    services: Mapping[str, Any] = field(default_factory=dict)
    # The root of the calling run's agent-run tree (the loop's ``X-Tessera-Agent-Run-Root``).
    root_run_id: str | None = None

    @property
    def agent_run(self) -> dict[str, str] | None:
        """The run identity a loop commit records on what it creates (``self_approval``)."""
        if self.run_id is None:
            return None
        return {"run_id": self.run_id, "root_run_id": self.root_run_id or self.run_id}

    def connect(self) -> sqlite3.Connection:
        return _connect(self.database_path)


class PreviewAdapter(Protocol):
    name: str

    def evaluate(self, ctx: CallContext, arguments: Mapping[str, Any]) -> Evaluation: ...

    def already_committed(self, ctx: CallContext, key: str) -> bool: ...

    def commit(
        self, ctx: CallContext, arguments: Mapping[str, Any], key: str
    ) -> tuple[int, dict[str, Any]]: ...


def _digest(value: Any) -> str:
    return sha256_hex(canonical_json_bytes(value))


def preview_digest(name: str, ctx: CallContext, arguments_digest: str, effect_digest: str) -> str:
    return _digest(
        {
            "tool": name,
            "arguments_sha256": arguments_digest,
            "effect_sha256": effect_digest,
            "principal_id": ctx.principal["id"],
            "org_id": ctx.principal["org_id"],
            "project_id": ctx.project_id,
            "run_id": ctx.run_id,
        }
    )


def _arguments(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, Mapping):
        raise ToolRefused("invalid_request", "Tool arguments must be a JSON object.")
    return dict(arguments)


def preview(
    adapter: PreviewAdapter,
    ctx: CallContext,
    arguments: Mapping[str, Any],
    as_of_cursor: str | None = None,
) -> dict[str, Any]:
    args = _arguments(arguments)
    # A preview is evaluated against the current state and echoes the cursor it ran at. A cursor
    # the caller read at is accepted only if this store issued it; a state that moved since is
    # caught at commit by the effect digest (preview_stale), not by trusting the old cursor.
    connection = ctx.connect()
    try:
        head = org_head(connection, ctx.principal["org_id"])
    finally:
        connection.close()
    if as_of_cursor is not None:
        seen = decode_cursor(as_of_cursor)
        if seen is None or seen > head:
            raise ToolRefused("cursor_unavailable", "That cursor is not one this store issued.")
    evaluation = adapter.evaluate(ctx, args)
    cursor = encode_cursor(head)
    if evaluation.refusal is not None or evaluation.effect is None:
        refusal = evaluation.refusal or Refusal("invalid", "The tool has no effect to commit.")
        return {
            "preview_digest": None,
            "effect_summary": evaluation.summary,
            "refusal": refusal.as_dict(),
            "as_of_cursor": cursor,
            "expires_at": None,
        }
    arguments_digest = _digest(args)
    effect_digest = _digest(dict(evaluation.effect))
    digest = preview_digest(adapter.name, ctx, arguments_digest, effect_digest)
    now = _now()
    expires = _stamp(now + PREVIEW_TTL)
    settled = _settled_previews(adapter, ctx, now)
    connection = ctx.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        # A bound preview without a known result is kept for ``COMMIT_GRACE``: its commit may
        # still be at work, and a re-send must be told so.
        connection.execute(
            "DELETE FROM agent_tool_previews WHERE expires_at < ? "
            "AND (committed_key IS NULL OR expires_at < ?)",
            (_stamp(now), _stamp(now - COMMIT_GRACE)),
        )
        connection.executemany(
            "DELETE FROM agent_tool_previews WHERE preview_digest=?", [(d,) for d in settled]
        )
        used = connection.execute(
            "SELECT 1 FROM agent_tool_previews "
            "WHERE preview_digest=? AND committed_key IS NOT NULL",
            (digest,),
        ).fetchone()
        if used is not None:
            # A used digest stays used: re-previewing must not re-open it.
            connection.execute("COMMIT")
            return {
                "preview_digest": None,
                "effect_summary": evaluation.summary,
                "refusal": Refusal("preview_used", _USED_DETAIL).as_dict(),
                "as_of_cursor": cursor,
                "expires_at": None,
            }
        connection.execute(
            """INSERT OR REPLACE INTO agent_tool_previews (preview_digest, org_id, project_id,
            principal_id, tool_name, arguments_digest, effect_digest, as_of_cursor, run_id,
            created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                digest,
                ctx.principal["org_id"],
                ctx.project_id,
                ctx.principal["id"],
                adapter.name,
                arguments_digest,
                effect_digest,
                cursor,
                ctx.run_id,
                _stamp(now),
                expires,
            ),
        )
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    return {
        "preview_digest": digest,
        "effect_summary": evaluation.summary,
        "refusal": None,
        "as_of_cursor": cursor,
        "expires_at": expires,
    }


_SCOPE_SQL = "preview_digest=? AND org_id=? AND principal_id=? AND project_id=? AND tool_name=?"


def _settled_previews(adapter: PreviewAdapter, ctx: CallContext, now: datetime) -> list[str]:
    """This caller's expired previews for the tool whose commit has its result: of no more use."""
    connection = ctx.connect()
    try:
        rows = connection.execute(
            "SELECT preview_digest, committed_key FROM agent_tool_previews WHERE expires_at < ? "
            "AND committed_key IS NOT NULL AND org_id=? AND principal_id=? AND project_id=? "
            "AND tool_name=?",
            (
                _stamp(now),
                ctx.principal["org_id"],
                ctx.principal["id"],
                ctx.project_id,
                adapter.name,
            ),
        ).fetchall()
    finally:
        connection.close()
    return [r["preview_digest"] for r in rows if adapter.already_committed(ctx, r["committed_key"])]


def _in_progress(adapter: PreviewAdapter, ctx: CallContext, digest: str | None, key: str) -> bool:
    """Whether the preview is bound to this very key and its commit may still be at work."""
    connection = ctx.connect()
    try:
        row = connection.execute(
            f"SELECT expires_at FROM agent_tool_previews WHERE {_SCOPE_SQL} AND committed_key=?",
            (
                digest,
                ctx.principal["org_id"],
                ctx.principal["id"],
                ctx.project_id,
                adapter.name,
                key,
            ),
        ).fetchone()
    finally:
        connection.close()
    return row is not None and row["expires_at"] >= _stamp(_now() - COMMIT_GRACE)


def _bind_key(ctx: CallContext, scope: tuple[Any, ...], key: str) -> None:
    """Atomically bind the preview to one idempotency key; another key's binding refuses."""
    connection = ctx.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        updated = connection.execute(
            f"UPDATE agent_tool_previews SET committed_key=? WHERE {_SCOPE_SQL} "
            "AND (committed_key IS NULL OR committed_key=?)",
            (key, *scope, key),
        ).rowcount
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    if updated != 1:
        raise ToolRefused("preview_used", _USED_DETAIL)


def _release_key(ctx: CallContext, scope: tuple[Any, ...], key: str) -> None:
    connection = ctx.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            f"UPDATE agent_tool_previews SET committed_key=NULL WHERE {_SCOPE_SQL} "
            "AND committed_key=?",
            (*scope, key),
        )
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def commit(
    adapter: PreviewAdapter,
    ctx: CallContext,
    arguments: Mapping[str, Any],
    preview_digest_value: str | None,
    idempotency_key: str | None,
) -> dict[str, Any]:
    args = _arguments(arguments)
    if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
        raise ToolRefused("invalid_request", "A valid idempotency key is required.")

    def replayed() -> dict[str, Any]:
        # A replay returns the first result; the underlying path checks the request matches.
        status, response = adapter.commit(ctx, args, idempotency_key)
        return {
            "status": status,
            "result": response,
            "replayed": True,
            "preview_digest": preview_digest_value,
        }

    if adapter.already_committed(ctx, idempotency_key):
        return replayed()
    try:
        scope = _admit(adapter, ctx, args, preview_digest_value, idempotency_key)
    except ToolRefused:
        # The binding is read before the key: a request that ends in between is then found.
        busy = _in_progress(adapter, ctx, preview_digest_value, idempotency_key)
        # The first request under this key may have committed since the lookup above.
        if adapter.already_committed(ctx, idempotency_key):
            return replayed()
        if busy:
            return {
                "status": 503,
                "detail": "The first request under this key is still in progress; send it again.",
                "code": COMMIT_IN_PROGRESS,
            }
        raise
    try:
        status, response = adapter.commit(ctx, args, idempotency_key)
    except BaseException:
        if not adapter.already_committed(ctx, idempotency_key):
            _release_key(ctx, scope, idempotency_key)
        raise
    return {
        "status": status,
        "result": response,
        "replayed": False,
        "preview_digest": preview_digest_value,
    }


def _admit(
    adapter: PreviewAdapter,
    ctx: CallContext,
    args: dict[str, Any],
    preview_digest_value: str | None,
    idempotency_key: str,
) -> tuple[Any, ...]:
    """Every check of a commit whose key has no result yet, then the key's binding to the
    preview; returns the preview's scope. Raises ``ToolRefused``."""
    if not isinstance(preview_digest_value, str) or not preview_digest_value:
        raise ToolRefused("preview_required", "Preview this call first and commit its digest.")
    connection = ctx.connect()
    try:
        row = connection.execute(
            """SELECT * FROM agent_tool_previews WHERE preview_digest=? AND org_id=?
            AND principal_id=? AND project_id=? AND tool_name=?""",
            (
                preview_digest_value,
                ctx.principal["org_id"],
                ctx.principal["id"],
                ctx.project_id,
                adapter.name,
            ),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise ToolRefused("preview_required", "No preview with that digest; preview first.")
    if row["expires_at"] < _stamp(_now()):
        raise ToolRefused("preview_expired", "That preview expired; preview again.")
    if row["arguments_digest"] != _digest(args) or row["run_id"] != ctx.run_id:
        raise ToolRefused("preview_mismatch", "The arguments differ from the previewed call.")
    # Every guardrail again, now: a refusal that appeared since the preview refuses the commit.
    evaluation = adapter.evaluate(ctx, args)
    if evaluation.refusal is not None:
        raise ToolRefused(evaluation.refusal.code, evaluation.refusal.detail)
    if evaluation.effect is None or _digest(dict(evaluation.effect)) != row["effect_digest"]:
        raise ToolRefused(
            "preview_stale", "The state changed since the preview; preview again to see the effect."
        )
    scope = (
        preview_digest_value,
        ctx.principal["org_id"],
        ctx.principal["id"],
        ctx.project_id,
        adapter.name,
    )
    _bind_key(ctx, scope, idempotency_key)
    return scope


# -- reference adapter 1: create a campaign proposal (the ordinary submit) ----------------------


def _project_headroom(connection: sqlite3.Connection, project_id: str) -> int | None:
    """Cents the operator's project limit still admits, or None when no limit is set. Reads
    the existing limit row; it changes nothing about how limits are kept or checked."""
    row = connection.execute(
        """SELECT monetary_limit_cents, held_cents, settled_cents
        FROM execution_project_limits WHERE project_id=?""",
        (project_id,),
    ).fetchone()
    if row is None:
        return None
    return int(row["monetary_limit_cents"]) - int(row["held_cents"]) - int(row["settled_cents"])


class SubmitCampaignAdapter:
    """``tessera_submit_campaign``: preview is the submit dry-run plus the project budget
    headroom; commit is ``CampaignStore.submit_campaign`` with the caller's key."""

    name = "tessera_submit_campaign"

    def __init__(self, campaigns: Any):
        self.campaigns = campaigns

    @staticmethod
    def _payload(arguments: Mapping[str, Any]) -> dict[str, Any]:
        from .campaign_models import SubmitCampaign
        from .campaign_salad_retry_default import request_payload

        # ADR 0270: keeps an explicit retry 0 through the store's re-parse.
        return request_payload(SubmitCampaign.model_validate(dict(arguments)))

    def evaluate(self, ctx: CallContext, arguments: Mapping[str, Any]) -> Evaluation:
        try:
            payload = self._payload(arguments)
            checked = self.campaigns.validate_campaign_spec(ctx.principal, ctx.project_id, payload)
        except (StoreError, ValidationError) as error:
            refusal = refusal_from_error(error)
            return Evaluation(None, "The campaign would be refused.", refusal)
        cap = int(checked["budget_cap_cents"])
        connection = ctx.connect()
        try:
            headroom = _project_headroom(connection, ctx.project_id)
        finally:
            connection.close()
        if headroom is not None and cap > headroom:
            return Evaluation(
                None,
                "The campaign's cap exceeds the project's remaining budget.",
                Refusal(
                    "budget_exceeded",
                    f"The campaign cap ({cap} cents) exceeds the project's remaining limit "
                    f"({max(headroom, 0)} cents).",
                ),
            )
        effect = {"request_sha256": canonical_digest(payload), "validation": checked}
        summary = (
            f"Submits a campaign proposal with spec digest {checked['spec_digest']} and a cap of "
            f"{cap} cents over {len(checked.get('stage_order', []))} stage(s). It grants nothing: "
            "a person, or a delegation within its caps, still approves this digest."
        )
        return Evaluation(effect, summary)

    def already_committed(self, ctx: CallContext, key: str) -> bool:
        connection = ctx.connect()
        try:
            row = connection.execute(
                """SELECT 1 FROM idempotency WHERE principal_id=? AND org_id=?
                AND idempotency_key=? AND method='POST' AND path=?""",
                (
                    ctx.principal["id"],
                    ctx.principal["org_id"],
                    key,
                    f"/projects/{ctx.project_id}/campaigns",
                ),
            ).fetchone()
        finally:
            connection.close()
        return row is not None

    def commit(
        self, ctx: CallContext, arguments: Mapping[str, Any], key: str
    ) -> tuple[int, dict[str, Any]]:
        payload = self._payload(arguments)
        return self.campaigns.submit_campaign(
            ctx.principal,
            ctx.project_id,
            key,
            canonical_digest(payload),
            payload,
            agent_run=ctx.agent_run,
        )


# -- reference adapter 2: write_note (the loop runtime supplies the note store) -----------------


class NoteSink(Protocol):
    """The run-scoped note store the loop runtime mounts. ``commit`` must be idempotent on key."""

    def head(self, ctx: CallContext, scope: str) -> str: ...

    def committed(self, ctx: CallContext, key: str) -> bool: ...

    def append(
        self, ctx: CallContext, note: Mapping[str, Any], key: str
    ) -> tuple[int, dict[str, Any]]: ...


class WriteNoteAdapter:
    """``write_note``: preview validates the note and names the note version it would follow;
    commit appends it. A note written by someone else in between makes the preview stale."""

    name = "write_note"

    def __init__(self, sink: NoteSink):
        self.sink = sink

    @staticmethod
    def _note(arguments: Mapping[str, Any]) -> dict[str, Any] | Refusal:
        scope, text, cites = (
            arguments.get("scope"),
            arguments.get("text"),
            arguments.get("cites", []),
        )
        if set(arguments) - {"scope", "text", "cites"}:
            return Refusal("invalid_request", "Unknown note fields.")
        if scope not in ("run", "program"):
            return Refusal("invalid_request", "scope must be run or program.")
        if not isinstance(text, str) or not 1 <= len(text) <= 8000:
            return Refusal("invalid_request", "text must be 1-8000 characters.")
        if (
            not isinstance(cites, list)
            or len(cites) > 64
            or not all(isinstance(c, str) and 1 <= len(c) <= 200 for c in cites)
        ):
            return Refusal("invalid_request", "cites must be at most 64 digest strings.")
        return {"scope": scope, "text": text, "cites": sorted(set(cites))}

    def evaluate(self, ctx: CallContext, arguments: Mapping[str, Any]) -> Evaluation:
        note = self._note(arguments)
        if isinstance(note, Refusal):
            return Evaluation(None, "The note would be refused.", note)
        if note["scope"] == "run" and ctx.run_id is None:
            return Evaluation(None, "", Refusal("invalid_request", "A run note needs a run."))
        follows = self.sink.head(ctx, note["scope"])
        effect = {"note_sha256": _digest(note), "follows": follows, "scope": note["scope"]}
        summary = f"Appends a {note['scope']} note ({len(note['text'])} characters, "
        summary += f"{len(note['cites'])} citation(s)) after version {follows}."
        return Evaluation(effect, summary)

    def already_committed(self, ctx: CallContext, key: str) -> bool:
        return self.sink.committed(ctx, key)

    def commit(
        self, ctx: CallContext, arguments: Mapping[str, Any], key: str
    ) -> tuple[int, dict[str, Any]]:
        note = self._note(arguments)
        if isinstance(note, Refusal):
            raise ToolRefused(note.code, note.detail)
        return self.sink.append(ctx, note, key)


AdapterFactory = Callable[[Any], PreviewAdapter | None]
