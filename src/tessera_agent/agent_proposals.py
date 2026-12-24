"""The human-visible, append-only log of an agent's experiment proposals.

Every campaign an agent previews through ``tessera_submit_campaign`` becomes a proposal: one
identity per (agent, run, request), and one row per state it reaches. Rows are never updated or
deleted (the reasoning store's triggers refuse it); a proposal's state is its latest row. A
proposal records what the owner needs to read it without the database: the agent, the run, the
hypothesis in plain words (the campaign's name), what it tests (its stages), the request and
spec digests, the estimated cost (the campaign's cap: what the platform reserves) and GPU
hours (an upper bound from the stages' durations), the data scopes it reads, and, once
submitted, the campaign id and any receipts.

States: ``proposed`` (previewed), ``submitted`` (a real campaign exists), ``refused`` (by the
agent policy, the platform, or the owner), ``approved``, ``running``, ``finished``, ``failed``,
``withdrawn``. ``export`` renders one plain-text line per proposal as markdown or JSONL.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tessera_control.tool_registry_models import canonical_json_bytes, sha256_hex

from .remote_reasoning_store import ReasoningStore

STATES = (
    "proposed",
    "submitted",
    "refused",
    "approved",
    "running",
    "finished",
    "failed",
    "withdrawn",
)
TERMINAL = frozenset({"refused", "finished", "failed", "withdrawn"})
# A campaign that may still spend: it counts against the agent's concurrency limit.
LIVE = frozenset({"submitted", "approved", "running"})
# A campaign whose cap the platform reserved at some point: it counts against compute caps.
# A ``withdrawn`` campaign (stopped or cancelled) counts too once it was submitted: what it
# reserved or spent before it stopped is not given back to the agent's caps.
CHARGED = frozenset({"submitted", "approved", "running", "finished", "failed"})
_NEXT: dict[str | None, frozenset[str]] = {
    None: frozenset({"proposed", "refused"}),
    "proposed": frozenset({"submitted", "refused", "withdrawn"}),
    "submitted": frozenset({"approved", "running", "refused", "failed", "finished", "withdrawn"}),
    "approved": frozenset({"running", "failed", "finished", "withdrawn"}),
    "running": frozenset({"finished", "failed", "withdrawn"}),
    # A proposal the agent policy or the platform refused may be proposed again (same request,
    # same run) once the reason is gone, e.g. a live campaign finished: it is checked afresh.
    "refused": frozenset({"proposed"}),
}
_AGENT = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


# How many ``atomic`` blocks are open on each connection. A connection takes neither attributes nor
# weak references; it is held here only while a block is open.
_ATOMIC_DEPTH: dict[sqlite3.Connection, int] = {}


@contextmanager
def atomic(db: sqlite3.Connection) -> Iterator[None]:
    """One transaction on the store's connection. Inside another ``atomic`` block it joins that
    transaction, so writes of the proposal log and of the host's book commit, or roll back,
    together. A transaction no ``atomic`` block opened is never joined, since nothing here would
    commit it: ``BEGIN`` then raises ``sqlite3.OperationalError``."""
    depth = _ATOMIC_DEPTH.get(db, 0)
    joined = depth > 0 and db.in_transaction
    if not joined:
        db.execute("BEGIN IMMEDIATE")
    _ATOMIC_DEPTH[db] = depth + 1
    try:
        yield
        if not joined:
            db.commit()
    except BaseException:
        if not joined:
            db.rollback()
        raise
    finally:
        if depth:
            _ATOMIC_DEPTH[db] = depth
        else:
            del _ATOMIC_DEPTH[db]


def charged(proposal: Mapping[str, Any]) -> bool:
    """True when a proposal counts against the agent's compute caps: a charged state, or a
    withdrawn campaign that reached ``submitted`` (fail closed: stopping never refunds)."""
    state = proposal.get("state")
    if state in CHARGED:
        return True
    return state == "withdrawn" and any(
        h.get("state") == "submitted" for h in proposal.get("history") or ()
    )


def valid_agent_name(name: Any) -> bool:
    return isinstance(name, str) and bool(_AGENT.fullmatch(name))


def proposal_id(agent: str, run_id: str | None, request_sha256: str) -> str:
    return "prop_" + sha256_hex(f"{agent}|{run_id}|{request_sha256}".encode())[:24]


def _walk(value: Any) -> Iterable[tuple[str, Any]]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key), item
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


def data_scopes(arguments: Any) -> list[str]:
    """Every sha256 digest and snapshot/artifact id a campaign request names (sorted)."""
    found: set[str] = set()
    for key, item in _walk(arguments):
        if isinstance(item, str) and (
            _HEX64.fullmatch(item) or (key.endswith("_id") and key != "worker_principal_id")
        ):
            found.add(item)
    return sorted(found)


def describe_request(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The plain-words fields of a ``tessera_submit_campaign`` request. Never raises: a field
    that does not read is absent (the cost is then unknown, which the policy refuses)."""
    spec = arguments.get("spec") if isinstance(arguments, Mapping) else None
    spec = spec if isinstance(spec, Mapping) else {}
    stages = [s for s in spec.get("stages") or () if isinstance(s, Mapping)]
    cap = spec.get("budget_cap_cents")
    seconds = [
        s.get("max_duration_seconds") or (s.get("budget") or {}).get("max_duration_seconds")
        for s in stages
    ]
    seconds = [v for v in seconds if type(v) is int and v > 0]
    return {
        "hypothesis": str(spec.get("name") or "")[:200],
        "tests": [str(s.get("key"))[:80] for s in stages if s.get("key")],
        "request_sha256": sha256_hex(canonical_json_bytes(dict(arguments or {}))),
        "est_cost_cents": cap if type(cap) is int and cap >= 0 else None,
        "est_gpu_hours": round(sum(seconds) / 3600, 3) if seconds else None,
        "data_scopes": data_scopes(arguments),
    }


class ProposalLog:
    """Appends and reads proposals in one reasoning store. Never updates or deletes."""

    def __init__(self, store: ReasoningStore):
        self.db = store.db

    def _rows(self, pid: str) -> list[dict]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT * FROM agent_proposals WHERE proposal_id=? ORDER BY seq", (pid,)
            )
        ]

    def record(
        self,
        *,
        agent: str,
        project_id: str,
        run_id: str | None,
        state: str,
        now: float,
        request: Mapping[str, Any] | None = None,
        pid: str | None = None,
        **fields: Any,
    ) -> dict:
        """Append ``state`` for a proposal (``pid``, or the identity of ``request``). The same
        state twice in a row is a no-op (idempotent); a move the state machine does not allow
        raises ValueError. Returns the proposal's current view."""
        if not valid_agent_name(agent) or state not in STATES:
            raise ValueError("invalid proposal record")
        described = describe_request(request) if request is not None else {}
        if pid is None:
            if request is None:
                raise ValueError("a new proposal needs its request")
            pid = proposal_id(agent, run_id, described["request_sha256"])
        with atomic(self.db):
            rows = self._rows(pid)
            current = rows[-1]["state"] if rows else None
            if rows and (rows[0]["agent"], rows[0]["project_id"]) != (agent, project_id):
                raise ValueError("proposal belongs to another agent")
            if current == state:
                return self.show(pid)
            if state not in _NEXT.get(current, frozenset()):
                raise ValueError(f"proposal cannot move from {current} to {state}")
            record = {**(described if not rows else {}), **{k: v for k, v in fields.items()}}
            self.db.execute(
                "INSERT INTO agent_proposals(proposal_id,seq,agent,project_id,run_id,state,"
                "record_json,observed_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    pid,
                    len(rows) + 1,
                    agent,
                    project_id,
                    run_id,
                    state,
                    canonical_json_bytes(record).decode(),
                    now,
                ),
            )
        return self.show(pid)

    def annotate(self, pid: str, *, now: float, **fields: Any) -> dict:
        """Append facts to a proposal without moving its state (e.g. the campaign width the
        agent host wrote). Append-only like every other row."""
        with atomic(self.db):
            rows = self._rows(pid)
            if not rows:
                raise ValueError("unknown proposal")
            last = rows[-1]
            self.db.execute(
                "INSERT INTO agent_proposals(proposal_id,seq,agent,project_id,run_id,state,"
                "record_json,observed_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    pid,
                    len(rows) + 1,
                    last["agent"],
                    last["project_id"],
                    last["run_id"],
                    last["state"],
                    canonical_json_bytes(dict(fields)).decode(),
                    now,
                ),
            )
        return self.show(pid)

    def show(self, pid: str) -> dict | None:
        rows = self._rows(pid)
        if not rows:
            return None
        merged: dict[str, Any] = {}
        history = []
        for row in rows:
            record = json.loads(row["record_json"])
            merged.update(record)
            history.append(
                {"seq": row["seq"], "state": row["state"], "at": row["observed_at"], **record}
            )
        first, last = rows[0], rows[-1]
        submitted = next((r["observed_at"] for r in rows if r["state"] == "submitted"), None)
        return {
            **merged,
            "proposal_id": pid,
            "agent": first["agent"],
            "project_id": first["project_id"],
            "run_id": first["run_id"],
            "state": last["state"],
            "created_at": first["observed_at"],
            "updated_at": last["observed_at"],
            "submitted_at": submitted,
            "history": history,
        }

    def list(self, *, agent: str | None = None, state: str | None = None) -> list[dict]:
        sql = "SELECT DISTINCT proposal_id FROM agent_proposals"
        args: tuple = ()
        if agent is not None:
            sql += " WHERE agent=?"
            args = (agent,)
        found = [self.show(row[0]) for row in self.db.execute(sql + " ORDER BY rowid", args)]
        found = [p for p in found if p is not None]
        found.sort(key=lambda p: (p["created_at"], p["proposal_id"]))
        return [p for p in found if state is None or p["state"] == state]

    def by_campaign(self, campaign_id: str) -> dict | None:
        for proposal in self.list():
            if proposal.get("campaign_id") == campaign_id:
                return proposal
        return None


# A campaign's status (``campaign_models.CAMPAIGN_STATUSES``) as a proposal state.
_FROM_CAMPAIGN = {
    "running": "running",
    "paused_delegation_lapsed": "running",
    "stopping": "running",
    "cancel_requested": "running",
    "blocked": "running",
    "succeeded": "finished",
    "failed": "failed",
    "stopped": "withdrawn",
    "cancelled": "withdrawn",
}


def state_for_campaign(campaign: Mapping[str, Any]) -> str | None:
    """The proposal state a campaign view implies, or None when it implies no change."""
    status = campaign.get("status")
    if status == "submitted":
        return "approved" if campaign.get("approval") or campaign.get("approved_at") else None
    return _FROM_CAMPAIGN.get(status)


def _short(value: Any, limit: int) -> str | None:
    """One printable line of at most ``limit`` characters, or None when there is no text."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    return (text if len(text) <= limit else text[: limit - 1] + "…") or None


def campaign_outcome(view: Mapping[str, Any]) -> dict[str, Any]:
    """A campaign view in a few bounded facts: its status, its stop reason, the newest failure
    class and stage counts. A fact the view does not hold is absent."""
    out: dict[str, Any] = {"campaign_status": _short(view.get("status"), 40)}
    reason = _short(view.get("stop_reason"), 160)
    if reason:
        out["reason"] = reason
    attempts = view.get("attempts")
    for attempt in reversed(attempts if isinstance(attempts, list) else []):
        found = _short(attempt.get("failure_class"), 64) if isinstance(attempt, Mapping) else None
        if found:
            out["failure_class"] = found
            break
    stages = view.get("stages")
    stages = [s for s in stages if isinstance(s, Mapping)] if isinstance(stages, list) else []
    if stages:
        counts = Counter(s.get("status") for s in stages)
        out["stages"] = {
            "total": len(stages),
            "done": counts["succeeded"],
            "failed": counts["failed"],
        }
    return out


@dataclass(frozen=True)
class Moved:
    """One proposal ``follow`` moved: its new view, the wake reasons its campaign's transition
    gives and the compact item a wake carries."""

    proposal: dict
    state_changed: bool
    reasons: tuple[str, ...]
    item: dict[str, Any]


_ENDED = {
    "succeeded": "campaign_finished",
    "failed": "campaign_failed",
    "stopped": "campaign_stopped",
    "cancelled": "campaign_cancelled",
}


def sync(
    log: ProposalLog,
    read_campaign: Any,
    *,
    now: float,
    agent: str | None = None,
) -> list[dict]:
    """``follow``, returning only the proposals whose state changed."""
    moved = follow(log, read_campaign, now=now, agent=agent)
    return [m.proposal for m in moved if m.state_changed]


def follow(
    log: ProposalLog,
    read_campaign: Any,
    *,
    now: float,
    agent: str | None = None,
    on_moved: Callable[[Moved], None] | None = None,
) -> list[Moved]:
    """Move each open proposal along its campaign's status (``read_campaign(id) -> view``, or
    None when it cannot be read: the proposal is left as it is and still counts as live).
    Intermediate states are appended in order (``submitted`` -> ``approved`` -> ``running``),
    so the log reads as the campaign moved.

    A blocked campaign's proposal stays ``running``; entering or leaving ``blocked`` is
    recorded as an annotation (``campaign_status``), so each block is seen once, also across a
    restart. One proposal that cannot be recorded never hides the others' transitions.

    All rows of one proposal's move, and what ``on_moved`` writes to the same store (the wake it
    causes), are one transaction: if any of it fails nothing is recorded, and the next call sees
    the whole transition again."""
    moved = []
    for proposal in log.list(agent=agent):
        campaign_id = proposal.get("campaign_id")
        if proposal["state"] not in LIVE or not campaign_id:
            continue
        try:
            view = read_campaign(campaign_id)
        except Exception:  # noqa: BLE001 - unreadable: no change (fail closed: still live)
            view = None
        if not isinstance(view, Mapping):
            continue
        try:
            found = _advance(log, proposal, view, now, on_moved)
        except Exception:  # noqa: BLE001 - this proposal only; it stays as recorded
            continue
        if found is not None:
            moved.append(found)
    return moved


def _advance(
    log: ProposalLog,
    proposal: dict,
    view: Mapping[str, Any],
    now: float,
    on_moved: Callable[[Moved], None] | None = None,
) -> Moved | None:
    before, status = proposal["state"], view.get("status")
    if not isinstance(status, str):
        return None
    target = state_for_campaign(view)
    was_blocked = proposal.get("campaign_status") == "blocked"
    changed = target is not None and target != before
    if not changed and was_blocked == (status == "blocked"):
        return None
    with atomic(log.db):
        moved = _record_move(log, proposal, view, now, target if changed else None)
        if on_moved is not None:
            on_moved(moved)
    return moved


def _record_move(
    log: ProposalLog, proposal: dict, view: Mapping[str, Any], now: float, target: str | None
) -> Moved:
    """The rows and wake reasons of one move: to ``target``, or (None) into or out of a block."""
    before, status, changed = proposal["state"], view["status"], target is not None
    was_blocked = proposal.get("campaign_status") == "blocked"
    if changed:
        order = ["submitted", "approved", "running"]
        steps = [target]
        if target in order and order.index(target) > order.index(before):
            steps = order[order.index(before) + 1 : order.index(target) + 1]
        elif target in {"finished", "failed"} and before == "submitted":
            steps = ["approved", "running", target]
        elif target in {"finished", "failed"} and before == "approved":
            steps = ["running", target]
        for state in steps:
            found = log.record(
                agent=proposal["agent"],
                project_id=proposal["project_id"],
                run_id=proposal["run_id"],
                state=state,
                now=now,
                pid=proposal["proposal_id"],
                campaign_status=status,
            )
    else:
        found = log.annotate(proposal["proposal_id"], now=now, campaign_status=status)
    reasons = []
    if changed and status in _ENDED:
        reasons.append(_ENDED[status])
    elif changed and before == "submitted":
        reasons.append("campaign_approved")
    if status == "blocked" and not was_blocked:
        reasons.append("campaign_blocked")
    item = {
        "proposal_id": proposal["proposal_id"],
        "campaign_id": proposal.get("campaign_id"),
        "state": found["state"],
        **campaign_outcome(view),
    }
    return Moved(found, changed, tuple(reasons), item)


def _stamp(at: float | None) -> str:
    if at is None:
        return "-"
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def summary_line(proposal: Mapping[str, Any]) -> str:
    """One plain-text line a person can read without the database."""
    cost = proposal.get("est_cost_cents")
    gpu = proposal.get("est_gpu_hours")
    parts = [
        _stamp(proposal.get("created_at")),
        str(proposal.get("agent")),
        str(proposal.get("state")),
        str(proposal.get("proposal_id")),
        f'"{proposal.get("hypothesis") or "(no hypothesis)"}"',
        f"tests {','.join(proposal.get('tests') or ()) or '-'}",
        f"est {cost if cost is not None else '?'}c",
        f"gpu<= {gpu if gpu is not None else '?'}h",
        f"campaign {proposal.get('campaign_id') or '-'}",
    ]
    if proposal.get("code"):
        parts.append(f"code {proposal['code']}")
    return " | ".join(parts)


_EXPORT_FIELDS = (
    "proposal_id",
    "agent",
    "run_id",
    "state",
    "hypothesis",
    "tests",
    "request_sha256",
    "spec_digest",
    "est_cost_cents",
    "est_gpu_hours",
    "data_scopes",
    "campaign_id",
    "receipts",
    "code",
    "created_at",
    "updated_at",
)


def export(proposals: Iterable[Mapping[str, Any]], fmt: str) -> str:
    """``md``: a heading and one bullet per proposal; ``jsonl``: one object per line with a
    ``summary`` line and the record's plain fields (no bodies, no secrets)."""
    items = list(proposals)
    if fmt == "md":
        lines = ["# Agent proposals", ""]
        lines += [f"- {summary_line(p)}" for p in items] or ["- (none)"]
        return "\n".join(lines) + "\n"
    if fmt == "jsonl":
        return "".join(
            json.dumps(
                {"summary": summary_line(p), **{k: p.get(k) for k in _EXPORT_FIELDS}},
                sort_keys=True,
            )
            + "\n"
            for p in items
        )
    raise ValueError("export format is md or jsonl")


__all__ = [
    "CHARGED",
    "LIVE",
    "STATES",
    "TERMINAL",
    "Moved",
    "ProposalLog",
    "atomic",
    "campaign_outcome",
    "charged",
    "data_scopes",
    "describe_request",
    "export",
    "follow",
    "proposal_id",
    "state_for_campaign",
    "summary_line",
    "sync",
    "valid_agent_name",
]
