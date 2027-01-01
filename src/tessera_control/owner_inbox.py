"""The owner's inbox: everything that waits for the owner, in one list.

The inbox is a projection. Each item is computed on every read from the record that waits for a
decision (a campaign, a question, a proposal, a request), so an item disappears as soon as that
record is settled, whatever route settled it. ``owner_inbox_state`` holds only how the owner
marked an item: acknowledged, snoozed or closed. It never approves or grants anything.

Deciding an item runs the record's existing owner command as the calling owner. That command's
own authorization, events and refusals (self-approval refusals included) all apply. The inbox
adds three things inside that same write transaction, so none of them can race the decision:
the item must still be open, it must still be what the owner looked at (``subject_digest`` and
``expected_revision``), and the first answer to an idempotency key is recorded for replay.

Two records have no owner command that closes them without granting: an agent authority request
the owner refuses, and a review request the owner has dealt with. For those the closure row is
the record of the refusal or review. It takes nothing away from the record's own routes.

Proposals of an installed Trading plugin live in files outside the control database. They are
read and decided through the ``OwnerDecisionSource`` the plugin contributes, so the plugin's
checks apply, but the decision and the inbox's replay record are not one transaction: after a
crash between the two, a retry is refused as ``item_already_settled`` instead of replaying the
first answer.

Titles are composed here and never quote a record. Names and text that an agent or a campaign's
submitter wrote are repeated only under ``agent_text``, with their author. That includes what an
owner decision request says it is about, unless it names a campaign of its project. ``cost_cents``
of such a request is that campaign's budget cap or null: a figure the requester only claims is
``agent_text.claimed_cost_cents``, with ``cost_is_claimed`` true, and a claim above the cap sets
``claimed_cost_exceeds_cap``. ``risk`` and ``cost_cents`` are server-owned: the risk implied by
that cap, and the cap, or ``low`` and null. The requester's own risk and cost stay claims in
``agent_text``. The list is ordered by risk before anything else, so neither a claim nor a deadline
the requester chose lifts a request above an item of higher risk. ``subject_digest`` of such a
request is computed here from the stored request; the digest the requester sent is
``agent_text.claimed_subject_digest``.

A request about an MCP call exists only for the root owner and for the person who must approve that
call (``Store._hidden_requests``), as the call's approval does in the MCP connector hub.

A proposed version of a private plan (an experiment with a module extension) exists only for the
instance owner (``PlanRefView``): for anyone else, its proposer included, no read counts it and no
route finds it.

A request that says what its agent does ``on_timeout`` lapses undecided at its deadline. Reads hide
it from that moment; the next use of the inbox, or the next request in its project, records it as
``expired`` with an event (``_expire_lapsed``).

After that the asking agent may ask to go on without an answer (``take_decision_fallback``). The
server decides from ``SAFE_FALLBACKS``, a fixed list of actions that spend nothing and change
nothing, and only for the action the request declared. A fallback answers nothing for the owner.
"""

from __future__ import annotations

import base64
import binascii
import copy
import json
import logging
import sqlite3
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field, StringConstraints, ValidationError, field_validator

from .agent_loop_control import ANSWER_EVENT, QUESTION_EVENT, IdStr, Text8000
from .agent_talk import AgentName, AgentTalkStore, reported_names
from .approval_trust import decision_provenance, require_decision_actor
from .campaign_gates import GATEABLE_STATUSES
from .campaign_models import (
    TERMINAL_CAMPAIGN,
    ApproveCampaign,
    CancelCampaign,
    approve_payload,
)
from .campaign_stuck import DETECTED as STUCK_DETECTED_EVENT
from .delegated_decisions import _UNSETTLED_CAMPAIGN_DECISION
from .migrations import LOCAL_ORG_ID
from .models import NonBlank200, NonBlank4000, StrictRequest
from .module_config_visibility import (
    WITHHELD_KEY,
    config_is_owner_only,
    reader_is_owner,
    visible_record,
)
from .plan_ref_visibility import PlanRefView
from .store import (
    Conflict,
    Forbidden,
    NotFound,
    Store,
    StoreError,
    _connect,
    _parse_utc,
    _utc_string,
    bounded_lock_wait,
    canonical_digest,
    utc_now,
)

if TYPE_CHECKING:
    from .trading_plugins import OwnerDecisionSource

_LOG = logging.getLogger(__name__)

KINDS = (
    "campaign_approval",
    "gate_decision",
    "agent_question",
    "decision_request",
    "authority_request",
    "experiment_or_module_change",
    "research_review",
    "trading_data_decision",
    "stuck_campaign",
)
STATES = ("open", "acknowledged", "snoozed", "closed")
RISKS = ("low", "medium", "high", "critical")
MAX_LISTED = 200
# On an owner decision request, what the asking agent says it will do at the deadline. The
# value is the agent's declaration: at the deadline the request itself only lapses, undecided,
# and moves to ``expired``. Nothing here ever approves.
TIMEOUT_FALLBACKS = ("wait", "stop", "continue_without")
# What each of them lets the agent do once the server has verified it: nothing here spends,
# submits, approves or changes a policy, and an action that is not listed is refused.
SAFE_FALLBACKS: Mapping[str, Mapping[str, Any]] = MappingProxyType(
    {
        name: MappingProxyType(
            {"effect": effect, "may_spend": False, "may_change_state": False, "grants": False}
        )
        for name, effect in (
            ("wait", "stay_parked"),
            ("stop", "end_run"),
            ("continue_without", "read_only"),
        )
    }
)
assert tuple(SAFE_FALLBACKS) == TIMEOUT_FALLBACKS
# Open owner decision requests an agent may have at once, per project: by the principal that
# asked, by the agent it named, and by the run it named (counted per asker, because the run id is
# the asker's own word). The owner's own requests are not capped.
MAX_OPEN_REQUESTS_PER_ASKER = 20
MAX_OPEN_REQUESTS_PER_AGENT = 20
MAX_OPEN_REQUESTS_PER_RUN = 10
REQUESTED_EVENT = "owner_decision.requested"
RESOLVED_EVENT = "owner_decision.resolved"
EXPIRED_EVENT = "owner_decision.expired"
FALLBACK_EVENT = "owner_decision.fallback_taken"
CLOSED_EVENT = "owner_inbox.item_closed"
# How long a read may wait for the write lock to record lapsed requests before it goes on without.
SWEEP_LOCK_WAIT_SECONDS = 0.25
REQUEST_BOUNDARY = (
    "Records a question for the owner and the owner's answer. Neither grants, approves or "
    "changes a permission, a campaign or a cap."
)
_AWAITING_APPROVAL = ("submitted", "paused_delegation_lapsed")

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class InboxRefused(Conflict):
    """A refusal with a stable code: nothing was decided."""

    coded_refusal = True  # the API adds ``code`` to the 409 body

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code


class DecideItem(StrictRequest):
    """``subject_digest`` and ``expected_revision`` are the ones of the item the owner read."""

    action: Slug
    subject_digest: Annotated[str, Field(min_length=1, max_length=200)]
    expected_revision: Annotated[int, Field(strict=True, ge=0)]
    message: Text8000 | None = None
    # ``steer`` only: which agent to write to, when the item does not name one.
    agent: AgentName | None = None
    # Extra fields of the record's own command, such as ``grant_id`` or ``accept_impact``.
    options: dict[str, Any] = Field(default_factory=dict)


class OwnerDecisionRequest(StrictRequest):
    subject_kind: NonBlank200
    subject_id: NonBlank200
    subject_digest: NonBlank200
    title: NonBlank200
    question: NonBlank4000
    reasons: Annotated[list[Reason], Field(max_length=32)] = Field(default_factory=list)
    recommended_action: Slug | None = None
    recommended_by: NonBlank200 | None = None
    risk: Literal["low", "medium", "high", "critical"]
    cost_cents: Annotated[int, Field(strict=True, ge=0, le=2**53)] | None = None
    deadline: NonBlank200 | None = None
    on_timeout: Literal["wait", "stop", "continue_without"] | None = None
    context_digests: Annotated[list[Digest], Field(max_length=64)] = Field(default_factory=list)
    agent: AgentName | None = None
    run_id: IdStr | None = None

    @field_validator("deadline")
    @classmethod
    def _utc_deadline(cls, value: str | None) -> str | None:
        return None if value is None else _utc_string(_parse_utc(value))


class TakeFallback(StrictRequest):
    """What the agent wants to do because nobody decided. Any slug is accepted here so that an
    unsafe one is refused with its own code."""

    action: Slug


def _validated(model: type[StrictRequest], payload: Any) -> Any:
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        raise _invalid(error) from None


def _invalid(error: ValidationError) -> StoreError:
    first = error.errors()[0] if error.errors() else {}
    location = ".".join(str(part) for part in first.get("loc", ()))[:200]
    return StoreError(f"Invalid request: {location}: {str(first.get('msg', ''))[:200]}")


# -- item ids and helpers ----------------------------------------------------------------------


def _json_rows(
    connection: sqlite3.Connection, columns: str, rest: str, args: Any = ()
) -> list[list[Any]]:
    """The rows of ``SELECT columns rest``, fetched as one JSON text. For the queries that fetch
    many rows on every list read: with many threads reading at once, fetching row by row costs
    many times more. Text, integers and NULL come back as a plain fetch gives them; SQLite can
    round a REAL. It refuses a BLOB here, and it nests an array or object that ``json_extract``
    returns, unless ``||''`` makes it plain text (a CAST does not).
    The rows come in no particular order: a caller that needs one sorts them."""
    sql = f"SELECT json_group_array(json_array({columns})) {rest}"
    return json.loads(connection.execute(sql, args).fetchone()[0])


def item_id_for(kind: str, source_record_id: str) -> str:
    """The one id an item can have: its kind and the id of the record it stands for."""
    return f"{kind}:{source_record_id}"


def _split(item_id: str) -> tuple[str, str]:
    kind, _, source_id = item_id.partition(":") if isinstance(item_id, str) else ("", "", "")
    if kind not in KINDS or not source_id or len(item_id) > 600:
        raise NotFound("Inbox item was not found.")
    return kind, source_id


def _cost_risk(cents: int | None) -> str:
    if not cents or cents < 500:
        return "low"
    return "medium" if cents < 2500 else "high"


def _higher(*risks: str) -> str:
    return max(risks, key=RISKS.index)


def _at(value: str | None) -> float | None:
    return None if value is None else _parse_utc(value).timestamp()


def _past(value: str | None, now: datetime) -> bool:
    """Whether a recorded expiry has passed. An unreadable one keeps the item listed."""
    try:
        return value is not None and _parse_utc(value) <= now
    except (TypeError, ValueError):
        return False


class _Stores:
    """The stores that own the records. ``given`` are the caller's configured instances: the
    API must pass its own, because some carry deployment settings (review tiers, separation of
    duties). A missing one is built with the class defaults."""

    def __init__(self, store: Any, given: Mapping[str, Any] | None):
        self.state_dir = store.database_path.parent
        self.database_path = store.database_path
        self._built = dict(given or {})

    def __getitem__(self, name: str) -> Any:
        if name not in self._built:
            self._built[name] = self._build(name)
        return self._built[name]

    def _build(self, name: str) -> Any:
        if name == "talk":
            return AgentTalkStore(self.state_dir)
        if name == "campaigns":
            from .campaign_store import CampaignStore

            return CampaignStore(self.state_dir)
        if name == "authority":
            from .agent_authority import AgentAuthorityStore

            return AgentAuthorityStore(self.state_dir)
        if name == "interactions":
            from .interaction import InteractionStore

            return InteractionStore(Store(self.state_dir))
        if name == "experiments":
            from .research_experiment_commands import ResearchExperimentStore

            return ResearchExperimentStore(self.state_dir)
        if name == "modules":
            from .research_module_commands import ResearchModuleStore

            return ResearchModuleStore(self.state_dir)
        if name == "reviews":
            from .review_jobs import ReviewJobStore

            return ReviewJobStore(self.state_dir)
        if name == "data":
            from .trading_plugins import open_research_data

            return open_research_data(self.state_dir)
        raise KeyError(name)


@dataclass
class _Query:
    """One read: the live owner, and the one project it is limited to (None: every project)."""

    connection: sqlite3.Connection
    principal: dict[str, Any]  # as presented, for stores that authenticate it themselves
    actor: dict[str, Any]
    stores: _Stores
    now: datetime
    project_id: str | None = None
    # False leaves ``agent`` out of the items: it is display only, so a check made while
    # holding the write lock does not look it up.
    with_agents: bool = True
    # What a source could not read while it still gives its other items: (whose part, the error).
    problems: list[tuple[str | None, Exception]] = field(default_factory=list)
    _memo: dict[Any, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.project_id = self.project_id or self.actor["project_id"]

    def rows(self, select: str, alias: str, more: str = "", *args: Any) -> list[sqlite3.Row]:
        """``select`` limited to the owner's organization and project; ``more`` narrows it."""
        return self.connection.execute(*self._limited(select, alias, more, args)).fetchall()

    def json_rows(
        self, columns: str, table: str, alias: str, more: str = "", *args: Any
    ) -> list[list[Any]]:
        """``columns`` of the rows that ``rows`` would give, through ``_json_rows``."""
        rest, values = self._limited(f"FROM {table} {alias}", alias, more, args)
        return _json_rows(self.connection, columns, rest, values)

    def _limited(
        self, select: str, alias: str, more: str, args: tuple[Any, ...]
    ) -> tuple[str, tuple[Any, ...]]:
        where, values = f" WHERE {alias}.org_id=?", [self.actor["org_id"]]
        if self.project_id is not None:
            where += f" AND {alias}.project_id=?"
            values.append(self.project_id)
        return select + where + more, (*values, *args)

    def instance_wide(self) -> bool:
        """Modules, experiments and trading data belong to the instance's organization."""
        return self.actor["org_id"] == LOCAL_ORG_ID

    def memo(self, key: Any, compute: Callable[[], Any]) -> Any:
        if key not in self._memo:
            self._memo[key] = compute()
        return self._memo[key]

    def reads_as_owner(self) -> bool:
        """Whether owner-only module config may be shown: an enrolled person uses the inbox too."""
        return self.memo(
            "reads_as_owner", lambda: reader_is_owner(self.stores["data"], self.principal)
        )

    def agent_of(self, project_id: str | None, principal_id: str | None) -> str | None:
        """The one agent name this principal has reported for in the project, if exactly one."""

        def load() -> list[str]:
            names = reported_names(
                self.connection, self.actor["org_id"], project_id, host=principal_id
            )
            return list(islice(names, 2))  # a second name already makes it ambiguous

        if project_id is None or principal_id is None or not self.with_agents:
            return None
        found = self.memo(("agent", project_id, principal_id), load)
        return found[0] if len(found) == 1 else None

    def closed_here(self, item_id: str, digest: str | None = None) -> bool:
        """Whether the owner closed the item; with ``digest``, only as it was with that digest."""
        row = self.connection.execute(
            "SELECT closed_digest FROM owner_inbox_state WHERE org_id=? AND item_id=? "
            "AND closed_at IS NOT NULL",
            (self.actor["org_id"], item_id),
        ).fetchone()
        return row is not None and digest in (None, row["closed_digest"])


def _item(
    kind: str,
    source_id: str,
    *,
    is_open: bool,
    project_id: str | None,
    subject: tuple[str, str],
    digest: str,
    revision: int,
    title: str,
    created_at: str,
    actions: tuple[str, ...],
    reasons: list[str] | None = None,
    recommended: tuple[str | None, str | None] = (None, None),
    risk: str = "low",
    cost_cents: int | None = None,
    deadline: str | None = None,
    on_timeout: str | None = None,
    agent: str | None = None,
    author: str | None = None,
    text: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    if project_id is not None:
        actions = (*actions, "steer")
    return {
        "item_id": item_id_for(kind, source_id),
        "kind": kind,
        "project_id": project_id,
        "subject": {"kind": subject[0], "id": subject[1]},
        "subject_digest": digest,
        "revision": revision,
        "title": title[:300],
        "reasons": [reason for reason in reasons or [] if reason],
        "recommended_action": recommended[0],
        "recommended_by": recommended[1],
        "risk": risk,
        "cost_cents": cost_cents,
        "deadline": deadline,
        "on_timeout": on_timeout,
        "state": "open" if is_open else "closed",
        "allowed_actions": list(actions) if is_open else [],
        "created_at": created_at,
        "agent": agent,
        "agent_text": (
            {"untrusted": True, "author_principal_id": author, "author_agent": agent, **text}
            if text
            else None
        ),
        "_data": data or {},
        # The run whose words these are: a reader takes on its labels of external content.
        **({"run_id": run_id} if run_id else {}),
    }


# -- the sources -------------------------------------------------------------------------------
#
# ``find(query, None)`` yields every open item. ``find(query, source_id)`` yields that one item
# whether or not it is still open, or nothing when the owner's organization has no such record.


def _escalations(q: _Query, campaign_id: str, kind: str) -> list[sqlite3.Row]:
    return q.connection.execute(
        "SELECT d.* FROM delegated_decisions d WHERE d.org_id=? AND d.campaign_id=? "
        f"AND d.kind=? AND d.outcome='escalated'{_UNSETTLED_CAMPAIGN_DECISION} "
        "ORDER BY d.created_at, d.id",
        (q.actor["org_id"], campaign_id, kind),
    ).fetchall()


def _codes(rows: list[sqlite3.Row]) -> list[str]:
    return list(dict.fromkeys(code for row in rows for code in (row["reason"] or "").split(",")))


def _newest(*times: str) -> str:
    return max(times, key=_parse_utc)


def _campaign_name(campaign: sqlite3.Row) -> str:
    return str(json.loads(campaign["spec_json"]).get("name") or campaign["id"])


def _campaign_approvals(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    marks = ",".join("?" for _ in _AWAITING_APPROVAL)
    more, args = (f" AND c.status IN ({marks})", _AWAITING_APPROVAL)
    if ident is not None:
        more, args = " AND c.id=?", (ident,)
    for row in q.rows("SELECT c.* FROM campaigns c", "c", more, *args):
        lapsed = row["status"] == "paused_delegation_lapsed"
        waiting_since = row["updated_at"] if lapsed else row["created_at"]
        asked = _escalations(q, row["id"], "approval")
        yield _item(
            "campaign_approval",
            row["id"],
            is_open=row["status"] in _AWAITING_APPROVAL,
            project_id=row["project_id"],
            subject=("campaign", row["id"]),
            digest=row["spec_digest"],
            revision=row["revision"],
            title="Approve campaign again" if lapsed else "Approve campaign",
            created_at=waiting_since,
            actions=("approve", "cancel"),
            reasons=[
                "approval_lapsed" if lapsed else "awaiting_approval",
                *_codes(asked),
            ],
            risk=_cost_risk(row["budget_cap_cents"]),
            cost_cents=row["budget_cap_cents"],
            agent=q.agent_of(row["project_id"], row["submitted_by_principal_id"]),
            author=row["submitted_by_principal_id"],
            text={"campaign_name": _campaign_name(row)},
            data={"raised_at": _newest(waiting_since, *(each["created_at"] for each in asked))},
        )


def _act_campaign(d: _Decision, item: dict, body: DecideItem) -> None:
    campaigns, campaign_id = d.bound("campaigns"), item["subject"]["id"]
    if body.action == "approve":
        payload = approve_payload(
            ApproveCampaign.model_validate(
                {
                    **body.options,
                    "expected_revision": body.expected_revision,
                    "expected_spec_digest": body.subject_digest,
                }
            )
        )
        command = campaigns.approve_campaign
    else:
        payload = CancelCampaign(
            expected_revision=body.expected_revision,
            reason=(body.message or "cancelled by the owner from the inbox")[:1000],
        ).model_dump(mode="json")
        command = campaigns.cancel_campaign
    command(d.principal, campaign_id, d.key, canonical_digest(payload), payload)


def _gate_decisions(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    """One item per campaign: a gate decision answers every escalation made before it."""
    more, args = " AND d.kind='gate' AND d.outcome='escalated'", ()
    if ident is not None:
        more, args = more + " AND d.campaign_id=?", (ident,)
    for (campaign_id,) in q.rows(
        "SELECT DISTINCT d.campaign_id FROM delegated_decisions d", "d", more, *args
    ):
        asked = _escalations(q, campaign_id, "gate")
        if not asked and ident is None:
            continue
        campaign = q.connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (campaign_id,)
        ).fetchone()
        rules = sorted({row["rule_name"] for row in asked if row["rule_name"]})
        finished = campaign["status"] in GATEABLE_STATUSES
        yield _item(
            "gate_decision",
            campaign_id,
            is_open=bool(asked),
            project_id=campaign["project_id"],
            subject=("campaign", campaign_id),
            digest=campaign["spec_digest"],
            revision=campaign["revision"],
            title="Decide the gate of a campaign",
            created_at=asked[0]["created_at"] if asked else campaign["created_at"],
            # The gate command refuses a campaign that has not finished.
            actions=("go", "no_go") if finished else (),
            reasons=[*_codes(asked), *(f"rule:{name}" for name in rules)],
            risk="medium",
            agent=q.agent_of(campaign["project_id"], campaign["submitted_by_principal_id"]),
            author=campaign["submitted_by_principal_id"],
            text={"campaign_name": _campaign_name(campaign)},
            data={"raised_at": _newest(*(row["created_at"] for row in asked)) if asked else None},
        )


def _act_gate(d: _Decision, item: dict, body: DecideItem) -> None:
    payload = {
        "expected_revision": body.expected_revision,
        "decision": body.action,
        "note": (body.message or "decided by the owner from the inbox")[:1000],
    }
    d.bound("campaigns").record_gate_decision(
        d.principal, item["subject"]["id"], d.key, canonical_digest(payload), payload
    )


def _agent_questions(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    """A question's id is ``project~run~question``: none of the three can contain ``~``."""
    # The two event names are module constants, never input.
    answered = (
        "EXISTS (SELECT 1 FROM events a WHERE a.org_id=e.org_id AND a.project_id=e.project_id "
        f"AND a.event_type='{ANSWER_EVENT}' "
        "AND json_extract(a.payload_json,'$.run_id')=json_extract(e.payload_json,'$.run_id') "
        "AND json_extract(a.payload_json,'$.question_id')"
        "=json_extract(e.payload_json,'$.question_id'))"
    )
    more, args = f" AND e.event_type=? AND NOT {answered}", (QUESTION_EVENT,)
    if ident is not None:
        parts = ident.split("~")
        if len(parts) != 3:
            return
        more = (
            " AND e.event_type=? AND e.project_id=? "
            "AND json_extract(e.payload_json,'$.run_id')=? "
            "AND json_extract(e.payload_json,'$.question_id')=?"
        )
        args = (QUESTION_EVENT, *parts)
    projects: dict[str, list[sqlite3.Row]] = {}
    for row in q.rows(f"SELECT e.*, {answered} AS answered FROM events e", "e", more, *args):
        projects.setdefault(row["project_id"], []).append(row)
    for project_id, rows in projects.items():
        ended = q.stores["talk"]._ended_questions(q.connection, q.actor, project_id, rows)
        for row in rows:
            is_open = not row["answered"] and row["cursor"] not in ended
            if not is_open and ident is None:
                continue
            asked = json.loads(row["payload_json"])
            run_id, question_id = asked["run_id"], asked["question_id"]
            yield _item(
                "agent_question",
                f"{project_id}~{run_id}~{question_id}",
                is_open=is_open,
                project_id=project_id,
                subject=("agent_run", run_id),
                digest=asked.get("question_sha256") or canonical_digest(asked["question"]),
                revision=1,
                title="Answer an agent's question",
                created_at=row["created_at"],
                actions=("answer",),
                reasons=["awaiting_answer"],
                agent=q.agent_of(project_id, row["actor_principal_id"]),
                author=row["actor_principal_id"],
                text={"question": asked["question"], "options": asked.get("options") or []},
                data={"run_id": run_id, "question_id": question_id},
                run_id=run_id,
            )


def _message(body: DecideItem) -> str:
    if body.message is None:
        raise StoreError(f"Invalid request: message: {body.action} needs a message.")
    return body.message


def _rationale(body: DecideItem, default: str) -> str:
    return body.message or default


def _act_question(d: _Decision, item: dict, body: DecideItem) -> None:
    d.bound("talk").answer(
        d.principal,
        item["project_id"],
        item["_data"]["run_id"],
        item["_data"]["question_id"],
        d.key,
        {"answer": _message(body)},
    )


_REQUEST_ACTIONS = ("approve", "reject", "answer")
# What the requester asked, which no later write changes.
_REQUEST_FIELDS = (
    "request_id",
    "org_id",
    "project_id",
    "agent",
    "run_id",
    "subject_kind",
    "subject_id",
    "subject_digest",
    "title",
    "question",
    "reasons_json",
    "recommended_action",
    "recommended_by",
    "risk",
    "cost_cents",
    "deadline",
    "on_timeout",
    "context_digests_json",
    "created_at",
)
_REQUEST_COLUMNS = ", ".join(f"r.{name}" for name in (*_REQUEST_FIELDS, "state", "revision"))


def _lapsed_requests(
    connection: sqlite3.Connection, org_id: str, project_id: str | None, now: datetime
) -> list[sqlite3.Row]:
    """Requests still recorded as open whose deadline ended them."""
    where, args = "", ()
    if project_id is not None:
        where, args = " AND project_id=?", (project_id,)
    # The text comparison only narrows (a second of slack covers how fractions are written).
    rows = connection.execute(
        "SELECT * FROM owner_decision_requests WHERE org_id=? AND state='open' "
        f"AND deadline<=? AND on_timeout IS NOT NULL{where} ORDER BY deadline, request_id",
        (org_id, _utc_string(now + timedelta(seconds=1)), *args),
    ).fetchall()
    return [row for row in rows if _past(row["deadline"], now)]


def _control_active(connection: sqlite3.Connection) -> bool:
    """Whether control may write: not while restored state is held."""
    recovery = connection.execute("SELECT state FROM control_recovery WHERE singleton=1").fetchone()
    return recovery is not None and recovery["state"] == "active"


def _sweep_due(connection: sqlite3.Connection, actor: dict[str, Any]) -> bool:
    """Whether ``_sweep`` would find something to record, asked in the caller's read snapshot.
    Best effort like the sweep itself: a failure never reaches the caller."""
    try:
        return _control_active(connection) and bool(
            _lapsed_requests(connection, actor["org_id"], actor["project_id"], datetime.now(UTC))
        )
    except sqlite3.Error:
        _LOG.info("Lapsed owner decision requests were not looked up.", exc_info=True)
        return False


def _expire_lapsed(
    connection: sqlite3.Connection, actor: dict[str, Any], project_id: str | None
) -> None:
    """Record lapsed requests as ``expired``, in the caller's write transaction. Nobody decided
    them: the resolution stays empty, and the event's actor is only whose call noticed it."""
    for row in _lapsed_requests(connection, actor["org_id"], project_id, datetime.now(UTC)):
        revision = row["revision"] + 1
        connection.execute(
            "UPDATE owner_decision_requests SET state='expired', revision=?, updated_at=? "
            "WHERE request_id=? AND state='open'",
            (revision, utc_now(), row["request_id"]),
        )
        AgentTalkStore._event(
            connection, actor, row["project_id"], None, EXPIRED_EVENT, revision,
            {
                "request_id": row["request_id"],
                "cause": "deadline_passed",
                "deadline": row["deadline"],
                "on_timeout": row["on_timeout"],
            },
        )  # fmt: skip


def _sweep(store: Any, principal: dict[str, Any]) -> None:
    """Record what lapsed within the owner's reach, in a transaction of its own. Best effort:
    lapsed requests are hidden and refused without it, so a failure never reaches the caller. It
    writes nothing while restored state is held. ``Store._mutate`` is not used because it would
    record a denial for a read that was allowed."""
    from .smoke_credentials import check_route

    try:
        with bounded_lock_wait(SWEEP_LOCK_WAIT_SECONDS):
            with _reading(store, principal) as (connection, actor):
                if not _sweep_due(connection, actor):
                    return
            connection = _connect(store.database_path)
            try:
                connection.execute("BEGIN IMMEDIATE")
                actor = store._live_principal(connection, principal)
                _require_owner(actor)
                check_route(connection, actor, "POST", "/inbox/expire-lapsed")
                if not _control_active(connection):
                    return
                _expire_lapsed(connection, actor, actor["project_id"])
                connection.execute("COMMIT")
            finally:
                connection.close()  # rolls back what was not committed
    except (StoreError, sqlite3.Error):
        _LOG.info("Lapsed owner decision requests were not recorded yet.", exc_info=True)


# ``$.request_id`` as a plain fetch of ``json_extract`` gives it, for ``_json_rows``. ``->>`` would
# do, but needs SQLite 3.38.
_EVENT_REQUEST_ID = (
    "CASE WHEN json_type(payload_json,'$.request_id') IN ('array','object') "
    "THEN json_extract(payload_json,'$.request_id')||'' "
    "ELSE json_extract(payload_json,'$.request_id') END"
)


def _request_authors(q: _Query) -> dict[tuple[str, Any], str] | None:
    """Who made each request, by project and request id, from one pass over the request events.
    The first event of a request names its author. None when an event holds malformed JSON: that
    fails the whole pass, but only the lookups (``_request_author``) that reach the event."""

    def load() -> dict[tuple[str, Any], str] | None:
        # Unary ``+`` keeps the planner on ``events_by_type_cursor`` (this event type only)
        # instead of a walk over every event of the project.
        where, args = "event_type=? AND +org_id=?", [REQUESTED_EVENT, q.actor["org_id"]]
        if q.project_id is not None:
            where += " AND +project_id=?"
            args.append(q.project_id)
        try:
            rows = _json_rows(
                q.connection,
                f"cursor, project_id, {_EVENT_REQUEST_ID}, actor_principal_id",
                f"FROM events WHERE {where}",
                args,
            )
        except sqlite3.OperationalError as error:
            if "malformed JSON" not in str(error):
                raise
            _LOG.warning("An owner decision request event holds malformed JSON.")
            return None
        rows.sort(key=lambda row: row[0])  # by cursor, which is unique
        authors: dict[tuple[str, Any], str] = {}
        for _, project_id, request_id, author in rows:
            authors.setdefault((project_id, request_id), author)
        return authors

    return q.memo("request_authors", load)


def _request_author(q: _Query, row: Mapping[str, Any]) -> str | None:
    """Who made this one request. It reads no event after the one that names the author."""
    author = q.connection.execute(
        "SELECT actor_principal_id FROM events WHERE org_id=? AND project_id=? "
        "AND event_type=? AND json_extract(payload_json,'$.request_id')=? LIMIT 1",
        (row["org_id"], row["project_id"], REQUESTED_EVENT, row["request_id"]),
    ).fetchone()
    return author[0] if author else None


def _owner_requests(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    hidden, reader = Store._hidden_requests(q.actor)
    more, args = " AND r.state='open'", ()
    if ident is not None:
        more, args = " AND r.request_id=?", (ident,)
    more += f" AND NOT {hidden}"
    for *asked, state, revision in q.json_rows(
        _REQUEST_COLUMNS, "owner_decision_requests", "r", more, *args, *reader
    ):
        row = dict(zip(_REQUEST_FIELDS, asked, strict=True))
        lapsed = row["on_timeout"] is not None and _past(row["deadline"], q.now)
        is_open = state == "open" and not lapsed
        if not is_open and ident is None:
            continue
        authors = _request_authors(q) if ident is None else None
        if authors is None:
            author = _request_author(q, row)
        else:
            author = authors.get((row["project_id"], row["request_id"]))
        # What the request says it is about is shown as fact only for a campaign found here.
        subject = ("owner_decision_request", row["request_id"])
        claimed, digest_differs = row["cost_cents"], False
        server_cap = None
        if row["subject_kind"] == "campaign":
            campaign = q.connection.execute(
                "SELECT budget_cap_cents, spec_digest FROM campaigns "
                "WHERE id=? AND org_id=? AND project_id=?",
                (row["subject_id"], row["org_id"], row["project_id"]),
            ).fetchone()
            if campaign is not None:
                subject = ("campaign", row["subject_id"])
                server_cap = campaign["budget_cap_cents"]
                digest_differs = row["subject_digest"] != campaign["spec_digest"]
        advised = row["recommended_action"]
        actions = _REQUEST_ACTIONS
        if advised and advised not in (*actions, "steer"):
            actions = (*actions, advised)
        yield _item(
            "decision_request",
            row["request_id"],
            is_open=is_open,
            project_id=row["project_id"],
            subject=subject,
            digest=canonical_digest(row),
            revision=revision,
            title="Decide an owner request",
            created_at=row["created_at"],
            actions=actions,
            reasons=["decision_requested"],
            recommended=(advised, row["recommended_by"]),
            # Server-owned: only what the platform knows about the named campaign.
            risk=_cost_risk(server_cap),
            cost_cents=server_cap,
            deadline=row["deadline"],
            on_timeout=row["on_timeout"],
            agent=row["agent"],
            author=author,
            text={
                "title": row["title"],
                "question": row["question"],
                "subject_kind": row["subject_kind"],
                "subject_id": row["subject_id"],
                "claimed_subject_digest": row["subject_digest"],
                "claimed_digest_differs_from_campaign": digest_differs,
                "on_timeout": row["on_timeout"],
                "reasons": json.loads(row["reasons_json"]),
                "context_digests": json.loads(row["context_digests_json"]),
                "run_id": row["run_id"],
                "claimed_risk": row["risk"],
                "claimed_cost_cents": claimed,
                "cost_is_claimed": server_cap is None and claimed is not None,
                "claimed_cost_exceeds_cap": (
                    None not in (server_cap, claimed) and claimed > server_cap
                ),
                "server_risk": _cost_risk(server_cap),
                "server_cost_cents": server_cap,
            },
        )


def _act_owner_request(d: _Decision, item: dict, body: DecideItem) -> None:
    request_id = item["item_id"].partition(":")[2]
    if body.action == "answer":
        _message(body)

    def command(connection: sqlite3.Connection, actor: dict[str, Any]) -> tuple[int, dict]:
        now, revision = utc_now(), body.expected_revision + 1
        changed = connection.execute(
            "UPDATE owner_decision_requests SET state='resolved', resolution_action=?, "
            "resolution_message=?, resolved_by=?, resolved_at=?, revision=?, updated_at=? "
            "WHERE request_id=? AND org_id=? AND state='open' AND revision=?",
            (body.action, body.message, actor["id"], now, revision, now,
             request_id, actor["org_id"], body.expected_revision),
        ).rowcount  # fmt: skip
        if changed != 1:
            raise InboxRefused("item_changed", "the request changed; read it again.")
        resolution = {
            "request_id": request_id,
            "action": body.action,
            "message": body.message,
            "subject_digest": item["subject_digest"],
            "claimed_subject_digest": item["agent_text"]["claimed_subject_digest"],
        }
        AgentTalkStore._event(
            connection, actor, item["project_id"], None, RESOLVED_EVENT, revision,
            {**resolution, **decision_provenance(actor)},
        )  # fmt: skip
        return 200, {
            **resolution,
            "state": "resolved",
            "revision": revision,
            "resolved_by": actor["id"],
            "resolved_at": now,
            "boundary": REQUEST_BOUNDARY,
        }

    d.run(command)


def settle_linked_request(
    connection: sqlite3.Connection, actor: dict[str, Any], request_id: str, message: str
) -> None:
    """Close an open request because the record it asked about was decided elsewhere, in that
    decision's own transaction. The decision is the other record's; this only answers it."""
    row = connection.execute(
        "SELECT * FROM owner_decision_requests WHERE request_id=? AND org_id=? AND state='open'",
        (request_id, actor["org_id"]),
    ).fetchone()
    if row is None:
        return
    now, revision = utc_now(), row["revision"] + 1
    connection.execute(
        "UPDATE owner_decision_requests SET state='resolved', resolution_action='answer', "
        "resolution_message=?, resolved_by=?, resolved_at=?, revision=?, updated_at=? "
        "WHERE request_id=?",
        (message, actor["id"], now, revision, now, request_id),
    )
    AgentTalkStore._event(
        connection, actor, row["project_id"], None, RESOLVED_EVENT, revision,
        {
            "request_id": request_id,
            "action": "answer",
            "message": message,
            "claimed_subject_digest": row["subject_digest"],
            **decision_provenance(actor),
        },
    )  # fmt: skip


def _decision_requests(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    more, args = " AND r.status='pending'", ()
    if ident is not None:
        more, args = " AND r.id=?", (ident,)
    for row in q.rows("SELECT r.* FROM decision_requests r", "r", more, *args):
        is_open = row["status"] == "pending" and not _past(row["expires_at"], q.now)
        if not is_open and ident is None:
            continue
        yield _item(
            "decision_request",
            row["id"],
            is_open=is_open,
            project_id=row["project_id"],
            subject=("task", row["task_id"]) if row["task_id"] else ("decision", row["id"]),
            digest=row["scope_digest"],
            revision=row["revision"],
            title=f"Decide a {row['kind']} request",
            created_at=row["created_at"],
            actions=("approve", "reject"),
            reasons=[f"{row['kind']}_decision_requested"],
            risk="medium" if row["kind"] == "direction" else "high",
            deadline=row["expires_at"],
            on_timeout="wait",
            agent=q.agent_of(row["project_id"], row["requester_principal_id"]),
            author=row["requester_principal_id"],
            text={"scope": json.loads(row["scope_json"])},
        )


def _act_decision_request(d: _Decision, item: dict, body: DecideItem) -> None:
    d.bound("interactions").resolve_decision(
        d.principal,
        d.key,
        item["item_id"].partition(":")[2],
        body.expected_revision,
        body.action,
        body.message,
    )


def _authority_requests(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    granted = "EXISTS (SELECT 1 FROM agent_authority_grants g WHERE g.request_id=r.id)"
    more, args = f" AND NOT {granted}", ()
    if ident is not None:
        more, args = " AND r.id=?", (ident,)
    for row in q.rows(
        f"SELECT r.*, {granted} AS granted FROM agent_authority_requests r", "r", more, *args
    ):
        bounds = json.loads(row["bounds_json"])
        is_open = not (
            row["granted"]
            or _past(bounds["expires_at"], q.now)
            or q.closed_here(item_id_for("authority_request", row["id"]))
        )
        if not is_open and ident is None:
            continue
        yield _item(
            "authority_request",
            row["id"],
            is_open=is_open,
            project_id=row["project_id"],
            subject=("credential", row["credential_id"]),
            digest=canonical_digest(bounds),
            revision=1,
            title="Grant or refuse an agent's request for authority",
            created_at=row["created_at"],
            actions=("approve", "reject"),
            reasons=["authority_requested"],
            risk=_higher("medium", _cost_risk(bounds["budget_cents"])),
            cost_cents=bounds["budget_cents"],
            deadline=bounds["expires_at"],
            on_timeout="wait",
            agent=q.agent_of(row["project_id"], row["actor_id"]),
            author=row["actor_id"],
            text={"bounds": bounds},
        )


def _act_authority(d: _Decision, item: dict, body: DecideItem) -> None:
    if body.action == "reject":
        d.close(item, body)
        return
    d.bound("authority").issue_grant(
        d.principal,
        item["project_id"],
        d.key,
        {
            "bounds": item["agent_text"]["bounds"],
            "request_id": item["item_id"].partition(":")[2],
        },
    )


def _proposer_project(q: _Query, credential_id: str | None) -> str | None:
    """The project the proposing credential is limited to; None for an instance-wide one."""
    row = q.connection.execute(
        "SELECT project_id FROM credentials WHERE id=?", (credential_id,)
    ).fetchone()
    return None if row is None else row["project_id"]


def _escalation_codes(q: _Query, table: str, column: str, record_id: str) -> list[str]:
    rows = q.connection.execute(
        f"SELECT reason FROM {table} WHERE org_id=? AND {column}=? AND outcome='escalated' "
        "ORDER BY rowid",
        (q.actor["org_id"], record_id),
    ).fetchall()
    return _codes(rows)


def _experiment_versions(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    if not q.instance_wide():
        return
    for row in q.connection.execute(
        "SELECT v.*, d.kind AS experiment_kind, d.title AS experiment_title "
        "FROM experiment_definition_versions v "
        "JOIN experiment_definitions d ON d.id=v.experiment_id WHERE v.created_org_id=? AND "
        + ("v.status='proposed'" if ident is None else "v.id=?"),
        (q.actor["org_id"], *(() if ident is None else (ident,))),
    ).fetchall():
        # Left out here, before anything is counted, paged, marked, decided or replayed.
        if q.memo("plan_refs", lambda: PlanRefView(q.connection, q.actor)).hides(
            row["experiment_id"]
        ):
            continue
        project_id = _proposer_project(q, row["created_credential_id"])
        yield _item(
            "experiment_or_module_change",
            row["id"],
            is_open=row["status"] == "proposed",
            project_id=project_id,
            subject=("experiment_version", row["id"]),
            digest=row["content_digest"],
            revision=row["version"],
            title=f"Lock version {row['version']} of a {row['experiment_kind']} experiment",
            created_at=row["created_at"],
            actions=("lock", "reject"),
            reasons=[
                "amends_locked_version" if row["amends_version"] else "awaiting_lock",
                *_escalation_codes(
                    q, "experiment_definition_delegated_decisions", "version_id", row["id"]
                ),
            ],
            risk="high" if row["amends_version"] else "medium",
            agent=q.agent_of(project_id, row["created_by"]),
            author=row["created_by"],
            text={"title": row["experiment_title"], "reason": row["reason"]},
            data={"record": "experiment"},
        )


def _module_proposals(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    if not q.instance_wide():
        return
    for row in q.connection.execute(
        "SELECT * FROM research_module_proposals WHERE created_org_id=? AND "
        + ("status='proposed'" if ident is None else "id=?"),
        (q.actor["org_id"], *(() if ident is None else (ident,))),
    ).fetchall():
        project_id = _proposer_project(q, row["created_credential_id"])
        shown = visible_record(
            {"module_id": row["module_id"], "config": json.loads(row["config_json"])},
            owner=config_is_owner_only(row["module_id"]) and q.reads_as_owner(),
        )
        yield _item(
            "experiment_or_module_change",
            row["id"],
            is_open=row["status"] == "proposed",
            project_id=project_id,
            subject=("research_module", row["module_id"]),
            digest=row["proposal_digest"],
            revision=row["expected_revision"],
            title=f"{row['action'].capitalize()} research module {row['module_id']}",
            created_at=row["created_at"],
            actions=("approve", "reject"),
            reasons=[
                "awaiting_approval",
                *_escalation_codes(
                    q, "research_module_delegated_decisions", "proposal_id", row["id"]
                ),
            ],
            risk="medium",
            agent=q.agent_of(project_id, row["created_by"]),
            author=row["created_by"],
            text={name: shown[name] for name in ("config", WITHHELD_KEY) if name in shown},
            data={"record": "module"},
        )


def _act_change(d: _Decision, item: dict, body: DecideItem) -> None:
    from .research_experiment_api import DecideVersion
    from .research_module_api import DecideProposal

    name, model, digest = (
        ("modules", DecideProposal, "expected_proposal_digest")
        if item["_data"]["record"] == "module"
        else ("experiments", DecideVersion, "expected_content_digest")
    )
    payload = model.model_validate(
        {**body.options, digest: body.subject_digest, "rationale": body.message}
    ).model_dump(mode="json")
    store = d.bound(name)
    command = {
        "approve": getattr(store, "approve", None),
        "lock": getattr(store, "lock", None),
        "reject": store.reject,
    }[body.action]
    command(d.principal, d.key, item["item_id"].partition(":")[2], payload)


def _research_records(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    more, args = " AND r.kind IN ('proposal','review-request')", ()
    if ident is not None:
        more, args = more + " AND r.id=?", (ident,)
    for row in q.rows("SELECT r.* FROM agent_research_records r", "r", more, *args):
        review = row["kind"] == "review-request"
        if review:
            is_open = not q.closed_here(item_id_for("research_review", row["id"]))
        else:
            is_open = (
                q.connection.execute(
                    "SELECT 1 FROM agent_research_promotions WHERE proposal_id=?", (row["id"],)
                ).fetchone()
                is None
                and q.stores["reviews"]._decline_event(q.connection, row["project_id"], row["id"])
                is None
            )
        if not is_open and ident is None:
            continue
        payload = json.loads(row["payload_json"])
        subject = (
            (payload["subject_type"], payload["subject_id"])
            if review
            else ("research_proposal", row["id"])
        )
        yield _item(
            "research_review",
            row["id"],
            is_open=is_open,
            project_id=row["project_id"],
            subject=subject,
            digest=row["digest"],
            revision=1,
            title=(
                f"Review an agent's {payload['subject_type']}"
                if review
                else f"Decide a proposed {payload['proposal']['kind']}"
            ),
            created_at=row["created_at"],
            actions=("reviewed",) if review else ("approve", "reject"),
            reasons=["review_requested" if review else "awaiting_decision"],
            agent=q.agent_of(row["project_id"], row["actor_id"]),
            author=row["actor_id"],
            text={"reason": payload["reason"]} if review else {"proposal": payload["proposal"]},
            data={"record": row["kind"]},
        )


def _act_research(d: _Decision, item: dict, body: DecideItem) -> None:
    if body.action == "reviewed":
        d.close(item, body)
        return
    payload: dict[str, Any] = {
        "expected_revision": body.expected_revision,
        "expected_digest": body.subject_digest,
    }
    research, record_id = d.bound("reviews"), item["item_id"].partition(":")[2]
    if body.action == "approve":
        research.promote(d.principal, record_id, d.key, payload)
    else:
        payload["rationale"] = _rationale(body, "declined by the owner from the inbox")
        research.decline(d.principal, record_id, d.key, payload)


def _tier_approvals(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    more, args = " AND j.state='awaiting_approval'", ()
    if ident is not None:
        more, args = " AND j.id=?", (ident,)
    for row in q.rows("SELECT j.* FROM review_jobs j", "j", more, *args):
        yield _item(
            "research_review",
            row["id"],
            is_open=row["state"] == "awaiting_approval",
            project_id=row["project_id"],
            subject=("review_job", row["id"]),
            digest=row["digest"],
            revision=row["revision"],
            title=f"Approve tier {row['tier']} for a {row['kind'].replace('_', ' ')}",
            created_at=row["created_at"],
            actions=("approve",),
            reasons=["tier_approval_required"],
            risk=_cost_risk(row["budget_cents"]),
            cost_cents=row["budget_cents"],
            agent=q.agent_of(row["project_id"], row["actor_id"]),
            author=row["actor_id"],
            text={"title": row["title"]},
        )


def _act_tier(d: _Decision, item: dict, body: DecideItem) -> None:
    payload = {
        **body.options,
        "expected_revision": body.expected_revision,
        "rationale": _rationale(body, "approved by the owner from the inbox"),
    }
    d.bound("reviews").approve_tier(d.principal, item["subject"]["id"], d.key, payload)


def _delegation_left(q: _Query, proposal: dict[str, Any]) -> list[str]:
    """Why a delegated request left this proposal to the owner, or that one was interrupted."""
    row = q.connection.execute(
        "SELECT outcome, reasons, apply_state FROM delegated_data_decisions "
        "WHERE org_id=? AND proposal_id=? AND proposal_digest=?",
        (q.actor["org_id"], proposal["id"], proposal["digest"]),
    ).fetchone()
    if row is None:
        return []
    if row["outcome"] == "escalated":
        return list(json.loads(row["reasons"])["reasons"])
    state = "interrupted" if row["apply_state"] == "intended" else row["apply_state"]
    return [f"delegated_decision_{state}"]


def _trading_decisions(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    """What each Trading plugin contributes. One that fails is a problem of this read and hides
    only its own proposals."""
    from .trading_plugins import owner_decision_sources, trading_enabled

    if not q.instance_wide() or not trading_enabled():
        return
    sources, problems = owner_decision_sources()
    q.problems += [(None, StoreError(problem)) for problem in problems]
    listed: list[tuple[OwnerDecisionSource, list[dict[str, Any]]]] = []
    uses: Counter[str] = Counter()
    for source in sources:
        try:
            proposals = source.proposals(actor=q.principal, store=q.stores["data"])
            uses += Counter(proposal["id"] for proposal in proposals)
        except Exception as error:  # noqa: BLE001 - one plugin must not hide the others
            if isinstance(error, Conflict) and str(error).startswith("data_not_configured"):
                continue  # the operator set up no research data, so there is nothing to decide
            q.problems.append((source.label, error))
            continue
        listed.append((source, proposals))
    for source, proposals in listed:
        # An item id does not name its plugin, so a shared id could decide the wrong proposal.
        own = [proposal for proposal in proposals if uses[proposal["id"]] == 1]
        if len(own) != len(proposals):
            error = Conflict("proposal_id_not_unique: proposals that share an id are withheld.")
            q.problems.append((source.label, error))
        try:
            items = list(_trading_proposals(q, ident, source, own))
        except Exception as error:  # noqa: BLE001 - as above
            q.problems.append((source.label, error))
            continue
        yield from items


def _trading_proposals(
    q: _Query, ident: str | None, source: OwnerDecisionSource, proposals: list[dict[str, Any]]
) -> Iterator[dict[str, Any]]:
    for proposal in proposals:
        # A proposal whose build or decision stopped with an unknown outcome still waits for
        # the owner: it stays listed, with its reconciliation and no decision to take.
        unknown = proposal["status"] == "outcome_unknown"
        waiting = proposal["status"] == "proposed" or unknown
        item_id = item_id_for("trading_data_decision", proposal["id"])
        digest = proposal["digest"]
        if unknown:
            # What the owner closes is this outcome. A later unknown outcome of the same proposal
            # has another reconciliation, so it is another digest and is listed again.
            digest = canonical_digest(
                {"digest": digest, "reconciliation": proposal.get("reconciliation")}
            )
        is_open = waiting and not (unknown and q.closed_here(item_id, digest))
        if proposal["id"] != ident if ident is not None else not is_open:
            continue
        item = _item(
            "trading_data_decision",
            proposal["id"],
            is_open=is_open,
            project_id=None,
            subject=(f"{source.subject_prefix}_{proposal['kind']}", proposal["id"]),
            digest=digest,
            revision=1,
            title=f"Decide a {source.label} {proposal['kind']} proposal",
            created_at=proposal["proposed_at"],
            actions=("close",) if unknown else ("approve", "reject"),
            reasons=["outcome_unknown"]
            if unknown
            else ["awaiting_approval", *_delegation_left(q, proposal)],
            risk="high" if unknown else "medium",
            author=proposal["proposed_by"],
            text={"body": proposal["body"], "rationale": proposal.get("rationale")},
            data={"record": proposal["kind"], "unknown": unknown, "source": source},
        )
        if unknown:
            item["decision_state"] = "outcome_unknown"
            item["reconciliation"] = proposal.get("reconciliation")
        yield item


def _act_trading(d: _Decision, item: dict, body: DecideItem) -> None:
    """The plugin writes its own files, and a build can run long: never hold the write lock."""
    if item["_data"].get("unknown"):
        if body.action != "close":
            raise InboxRefused(
                "action_not_allowed",
                "this proposal's outcome is unknown; it can only be closed.",
            )
        d.close(item, body)
        return
    if body.message is not None and len(body.message) > 500:
        raise StoreError("Invalid request: message: at most 500 characters here.")
    if d.replayed:
        d.run(lambda connection, actor: (200, {}))  # answers the recorded response
        return
    source = item["_data"]["source"]
    decided = (source.approve if body.action == "approve" else source.reject)(
        kind=item["_data"]["record"],
        proposal_id=item["subject"]["id"],
        expected_digest=body.subject_digest,
        rationale=body.message,
        actor=d.principal,
        key=d.key,
        store=d.stores["data"],
    )
    # Already applied: only the replay record is left to write.
    d.run(lambda connection, actor: (200, decided), check=False)


def _last_raised(q: _Query, findings: list[sqlite3.Row]) -> str | None:
    """When the newest of these findings was raised. A finding that reopens keeps its
    ``first_seen_at``; only its detection event has the later time."""
    if not findings:
        return None

    def load() -> dict[str, str]:
        rows = q.connection.execute(
            "SELECT json_extract(payload_json,'$.finding_id') AS finding_id, created_at "
            "FROM events WHERE event_type=? AND org_id=? ORDER BY cursor",
            (STUCK_DETECTED_EVENT, q.actor["org_id"]),
        )
        return {row["finding_id"]: row["created_at"] for row in rows}  # the last one wins

    detected = q.memo("stuck_detected", load)
    times = [found["first_seen_at"] for found in findings]
    times += [detected[found["id"]] for found in findings if found["id"] in detected]
    return _newest(*times)


def _stuck_campaigns(q: _Query, ident: str | None) -> Iterator[dict[str, Any]]:
    """One item per campaign with an unresolved finding; acknowledging one resolves nothing."""
    more, args = "", ()
    if ident is not None:
        more, args = " AND c.id=?", (ident,)
    else:
        more = (
            " AND EXISTS (SELECT 1 FROM campaign_stuck_findings f "
            "WHERE f.campaign_id=c.id AND f.status<>'resolved')"
        )
    for row in q.rows("SELECT c.* FROM campaigns c", "c", more, *args):
        findings = q.connection.execute(
            "SELECT * FROM campaign_stuck_findings WHERE campaign_id=? AND org_id=? "
            "ORDER BY first_seen_at, id",
            (row["id"], row["org_id"]),
        ).fetchall()
        if not findings:
            continue
        current = [found for found in findings if found["status"] != "resolved"]
        ending = row["status"] == "cancel_requested" or row["status"] in TERMINAL_CAMPAIGN
        is_open = bool(current) and not ending
        if not is_open and ident is None:
            continue
        reasons = [f"{found['code']}: {found['suggested_action']}" for found in current]
        yield _item(
            "stuck_campaign",
            row["id"],
            is_open=is_open,
            project_id=row["project_id"],
            subject=("campaign", row["id"]),
            digest=row["spec_digest"],
            revision=row["revision"],
            title="Stuck campaign",
            created_at=(current or findings)[0]["first_seen_at"],
            actions=("cancel",),
            reasons=list(dict.fromkeys(reasons)),
            risk=_higher("medium", _cost_risk(row["budget_cap_cents"])),
            cost_cents=row["budget_cap_cents"],
            agent=q.agent_of(row["project_id"], row["submitted_by_principal_id"]),
            author=row["submitted_by_principal_id"],
            text={"campaign_name": _campaign_name(row)},
            data={"raised_at": _last_raised(q, current)},
        )


@dataclass(frozen=True)
class _Source:
    name: str
    kind: str
    find: Callable[[_Query, str | None], Iterator[dict[str, Any]]]
    act: Callable[[_Decision, dict, DecideItem], None]


# One entry per record type, so a failure hides only the records it is about.
SOURCES = (
    _Source("campaigns", "campaign_approval", _campaign_approvals, _act_campaign),
    _Source("gates", "gate_decision", _gate_decisions, _act_gate),
    _Source("agent_questions", "agent_question", _agent_questions, _act_question),
    _Source("owner_requests", "decision_request", _owner_requests, _act_owner_request),
    _Source("decision_requests", "decision_request", _decision_requests, _act_decision_request),
    _Source("authority_requests", "authority_request", _authority_requests, _act_authority),
    _Source("experiments", "experiment_or_module_change", _experiment_versions, _act_change),
    _Source("modules", "experiment_or_module_change", _module_proposals, _act_change),
    _Source("research_records", "research_review", _research_records, _act_research),
    _Source("review_tiers", "research_review", _tier_approvals, _act_tier),
    # The name is public: clients read it in the list of sources that failed.
    _Source("security_master", "trading_data_decision", _trading_decisions, _act_trading),
    _Source("stuck_campaigns", "stuck_campaign", _stuck_campaigns, _act_campaign),
)


# -- reading -----------------------------------------------------------------------------------


def _require_owner(actor: dict[str, Any]) -> None:
    if actor["role"] != "human":
        raise Forbidden("Only the owner may use the inbox.")
    require_decision_actor(actor, forbidden=Forbidden)


@contextmanager
def _reading(store: Any, principal: dict[str, Any]) -> Iterator[tuple[Any, dict[str, Any]]]:
    """One read snapshot with the live owner."""
    connection = _connect(store.database_path)
    try:
        connection.execute("BEGIN")
        actor = store._live_principal(connection, principal)
        _require_owner(actor)
        yield connection, actor
    finally:
        connection.close()


def _find(q: _Query, item_id: str) -> tuple[_Source, dict[str, Any]]:
    """The item, open or closed. Another organization's or project's item is not found."""
    kind, source_id = _split(item_id)
    for source in SOURCES:
        if source.kind != kind:
            continue
        for item in source.find(q, source_id):
            if q.project_id is None or item["project_id"] == q.project_id:
                return source, item
    if q.problems:  # it may be among what could not be read, so it is not known to be missing
        raise q.problems[0][1]
    raise NotFound("Inbox item was not found.")


def _outdated(mark: Mapping[str, Any] | sqlite3.Row, item: dict[str, Any]) -> bool:
    """Whether the mark was made before the item began to wait. A record that asks again, such
    as a campaign whose approval lapsed, has the same item id but is a new item to look at.
    ``raised_at`` is set when an item can gain a new reason while ``created_at`` stays."""
    try:
        raised = item["_data"].get("raised_at") or item["created_at"]
        return _parse_utc(mark["updated_at"]) < _parse_utc(raised)
    except (AttributeError, TypeError, ValueError):
        return False


def _view(item: dict[str, Any], marks: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """The item as the owner sees it: with the owner's marks, without internal data."""
    mark = marks.get(item["item_id"])
    if mark is not None and _outdated(mark, item):
        mark = None
    acknowledged = mark["acknowledged_at"] if mark else None
    snoozed = mark["snoozed_until"] if mark else None
    if snoozed is not None and _past(snoozed, now):
        snoozed = None
    state = item["state"]
    if state == "open":
        state = "snoozed" if snoozed else "acknowledged" if acknowledged else "open"
    return {
        **{name: value for name, value in item.items() if name != "_data"},
        "state": state,
        "overdue": item["state"] == "open" and _past(item["deadline"], now),
        "acknowledged_at": acknowledged,
        "snoozed_until": snoozed,
    }


def _marks(connection: sqlite3.Connection, org_id: str) -> dict[str, dict[str, Any]]:
    """What ``_view`` and ``_outdated`` read of each mark, by item id."""
    return {
        item_id: {
            "acknowledged_at": acknowledged_at,
            "snoozed_until": snoozed_until,
            "updated_at": updated_at,
        }
        for item_id, acknowledged_at, snoozed_until, updated_at in _json_rows(
            connection,
            "item_id, acknowledged_at, snoozed_until, updated_at",
            "FROM owner_inbox_state WHERE org_id=?",
            (org_id,),
        )
    }


_NO_DEADLINE = 1e15  # sorts after every date


def _sort_key(item: dict[str, Any]) -> tuple[int, int, float, float, str]:
    def instant(value: str | None) -> float:
        try:
            found = _at(value)
        except (TypeError, ValueError):
            found = None
        return _NO_DEADLINE if found is None else found

    # Risk comes first because it is the platform's. ``overdue`` and ``deadline`` can come from the
    # requester, so they only order items of the same risk.
    return (
        -min(RISKS.index(item["risk"]), RISKS.index("high")),  # high and critical rank alike
        0 if item["overdue"] else 1,
        instant(item["deadline"]),
        instant(item["created_at"]),
        item["item_id"],
    )


def _encode_cursor(item: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(_sort_key(item)).encode()).decode()


def _decode_cursor(cursor: str) -> tuple[Any, ...]:
    try:
        key = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
    except (binascii.Error, UnicodeError, ValueError, RecursionError):
        key = None
    if (
        not isinstance(key, list)
        or len(key) != 5
        or any(type(part) not in (int, float) for part in key[:4])
        or not isinstance(key[4], str)
    ):
        raise StoreError("Invalid request: cursor.")
    return tuple(key)


def _unavailable(source: _Source, problems: list[tuple[str | None, Exception]]) -> dict[str, str]:
    """One entry for the source, whatever the number of its problems: clients read its name."""
    details = []
    for part, error in problems:
        _LOG.warning("Inbox source %s failed.", source.name, exc_info=error)
        detail = str(error) if isinstance(error, StoreError) else type(error).__name__
        details.append(f"{part}: {detail}" if part else detail)
    return {
        "source": source.name,
        "code": str(getattr(problems[0][1], "code", None) or "source_unavailable"),
        "detail": " ".join(details)[:300],
    }


def _read_items(
    store: Any,
    principal: dict[str, Any],
    project_id: str | None,
    kind: str | None,
    stores: _Stores,
    *,
    sweep: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]] | None:
    """Every open item and the sources that failed, from one snapshot. None, with ``sweep``, when
    lapsed requests are to be recorded first."""
    now = datetime.now(UTC)
    items: list[dict[str, Any]] = []
    unavailable: list[dict[str, str]] = []
    with _reading(store, principal) as (connection, actor):
        if sweep and _sweep_due(connection, actor):
            return None
        if project_id is not None:
            store._project(connection, actor, project_id)
        q = _Query(connection, principal, actor, stores, now, project_id)
        marks = _marks(connection, actor["org_id"])
        for source in SOURCES:
            if kind is not None and source.kind != kind:
                continue
            q.problems, found = [], []
            try:
                found = [_view(item, marks, now) for item in source.find(q, None)]
            except Exception as error:  # noqa: BLE001 - one source must not hide the others
                q.problems.append((None, error))
            if q.problems:
                unavailable.append(_unavailable(source, q.problems))
            items += [
                item for item in found if q.project_id is None or item["project_id"] == q.project_id
            ]
    return items, unavailable


def list_inbox(
    store: Any,
    principal: dict[str, Any],
    project_id: str | None = None,
    *,
    kind: str | None = None,
    state: str | None = None,
    include_snoozed: bool = False,
    include_acknowledged: bool = True,
    cursor: str | None = None,
    limit: int = 50,
    stores: Mapping[str, Any] | None = None,
    sweep: bool = True,
) -> dict[str, Any]:
    """What waits for the owner, most pressing first. ``counts`` cover every item the filters
    match, not only this page. A source that fails is named in ``sources_unavailable``; its
    items, or those of the part that failed, are missing from the list and the counts.
    Settled items are never listed.
    ``sweep=False`` leaves lapsed requests for a later call to record: the list is the same."""
    if kind is not None and kind not in KINDS:
        raise StoreError(f"kind must be one of: {', '.join(KINDS)}.")
    if state is not None and state not in STATES[:3]:
        raise StoreError(f"state must be one of: {', '.join(STATES[:3])}.")
    if type(limit) is not int or not 1 <= limit <= MAX_LISTED:
        raise StoreError(f"limit must be between 1 and {MAX_LISTED}.")
    after = None if cursor is None else _decode_cursor(cursor)
    given = _Stores(store, stores)
    found = _read_items(store, principal, project_id, kind, given, sweep=sweep)
    if found is None:
        # Only now that the snapshot is closed: the sweep could not commit while it is open.
        _sweep(store, principal)
        found = _read_items(store, principal, project_id, kind, given, sweep=False)
    assert found is not None
    items, unavailable = found

    def wanted(item: dict[str, Any]) -> bool:
        if state is not None:
            return item["state"] == state
        return (include_snoozed or item["state"] != "snoozed") and (
            include_acknowledged or item["state"] != "acknowledged"
        )

    items = sorted((item for item in items if wanted(item)), key=_sort_key)
    by_kind = {name: 0 for name in KINDS}
    for item in items:
        by_kind[item["kind"]] += 1
    rest = items if after is None else [item for item in items if _sort_key(item) > after]
    page = rest[:limit]
    return {
        "items": page,
        "next_cursor": _encode_cursor(page[-1]) if len(rest) > limit else None,
        "counts": {
            "total": len(items),
            "overdue": sum(item["overdue"] for item in items),
            "by_kind": by_kind,
        },
        "sources_unavailable": unavailable,
    }


# -- the owner's marks -------------------------------------------------------------------------


def _mark(store, principal, item_id, verb, columns, stores) -> dict[str, Any]:
    """Set the owner's view of an open item. Repeating it is harmless, so it takes no key."""

    def command(connection: sqlite3.Connection, actor: dict[str, Any]) -> tuple[int, dict]:
        _require_owner(actor)
        now = datetime.now(UTC)
        q = _Query(connection, principal, actor, _Stores(store, stores), now)
        _, item = _find(q, item_id)
        if item["state"] == "closed":
            raise InboxRefused("item_already_settled", "nothing is left to mark on this item.")
        values = {**columns(actor), "updated_at": utc_now()}
        earlier = connection.execute(
            "SELECT * FROM owner_inbox_state WHERE org_id=? AND item_id=?",
            (actor["org_id"], item_id),
        ).fetchone()
        if earlier is not None and _outdated(earlier, item):
            # The new ``updated_at`` must not bring an outdated mark back.
            marked = ("acknowledged_at", "acknowledged_by", "snoozed_until", "snoozed_by")
            values = {**dict.fromkeys(marked), **values}
        names = ", ".join(values)
        updates = ", ".join(f"{name}=excluded.{name}" for name in values)
        connection.execute(
            f"INSERT INTO owner_inbox_state (org_id, item_id, {names}) "
            f"VALUES (?, ?, {', '.join('?' for _ in values)}) "
            f"ON CONFLICT(org_id, item_id) DO UPDATE SET {updates}",
            (actor["org_id"], item_id, *values.values()),
        )
        return 200, _view(item, _marks(connection, actor["org_id"]), now)

    _sweep(store, principal)
    path = f"/inbox/{item_id}/{verb}"
    return store._mutate(
        principal, f"inbox-{uuid.uuid4().hex}", "POST", path, canonical_digest({}), command
    )[1]


def acknowledge_item(
    store: Any,
    principal: dict[str, Any],
    item_id: str,
    *,
    stores: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Mark the item seen. Decides nothing."""
    return _mark(
        store,
        principal,
        item_id,
        "acknowledge",
        lambda actor: {"acknowledged_at": utc_now(), "acknowledged_by": actor["id"]},
        stores,
    )


def snooze_item(
    store: Any,
    principal: dict[str, Any],
    item_id: str,
    snoozed_until: str,
    *,
    stores: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Leave the item out of the default list until a later time. Decides nothing, and a
    deadline on the record still runs."""
    try:
        until = _parse_utc(snoozed_until)
    except (TypeError, ValueError, AttributeError):
        raise StoreError("snoozed_until must be an ISO 8601 time with an offset.") from None
    if until <= datetime.now(UTC):
        raise StoreError("snoozed_until must be in the future.")
    return _mark(
        store,
        principal,
        item_id,
        "snooze",
        lambda actor: {"snoozed_until": _utc_string(until), "snoozed_by": actor["id"]},
        stores,
    )


# -- deciding ----------------------------------------------------------------------------------


class _Decision:
    """One decision. ``bound(name)`` is the store that owns the record, with its write
    transaction extended: the inbox's checks run first in it, and the answer is stored under
    the inbox's own idempotency key and path. The record's command is otherwise unchanged."""

    def __init__(self, store, principal, item_id, body, key, stores: _Stores):
        self.store, self.principal, self.item_id = store, principal, item_id
        self.body, self.key, self.stores = body, key, stores
        self.path = f"/inbox/{item_id}/decide"
        self.digest = canonical_digest(body.model_dump(mode="json"))
        self.replayed = False
        self.answer: tuple[int, dict[str, Any]] | None = None

    def check(self, connection: sqlite3.Connection, actor: dict[str, Any]) -> None:
        q = _Query(
            connection, self.principal, actor, self.stores, datetime.now(UTC), with_agents=False
        )
        _, item = _find(q, self.item_id)
        if item["state"] == "closed":
            raise InboxRefused(
                "item_already_settled", "this was already settled; nothing was done."
            )
        if (item["subject_digest"], item["revision"]) != (
            self.body.subject_digest,
            self.body.expected_revision,
        ):
            raise InboxRefused("item_changed", "this changed since you read it; read it again.")
        if self.body.action not in item["allowed_actions"]:
            allowed = ", ".join(item["allowed_actions"]) or "none"
            raise InboxRefused("action_not_allowed", f"the actions of this item are: {allowed}.")

    def run(self, command: Callable[..., tuple[int, Any]], *, check: bool = True) -> None:
        self._through(self.store, command, check=check)

    def _through(self, owner: Any, command: Any, *, check: bool = True, guard: Any = None) -> Any:
        def checked(connection: sqlite3.Connection, actor: dict[str, Any]) -> tuple[int, dict]:
            _require_owner(actor)
            if check:
                self.check(connection, actor)
            status, result = command(connection, actor)
            return status, {
                "item_id": self.item_id,
                "action": self.body.action,
                "settled": self.body.action != "steer",
                "result": result,
            }

        def replay(connection: sqlite3.Connection, actor: dict[str, Any], response: dict) -> None:
            _require_owner(actor)
            if guard is not None:
                guard(connection, actor, response["result"])

        self.answer = owner._mutate(
            self.principal, self.key, "POST", self.path, self.digest, checked, replay_guard=replay
        )
        return self.answer[0], self.answer[1]["result"]

    def bound(self, name: str) -> Any:
        owner = self.stores[name]

        def mutate(principal, key, method, path, digest, command, *, replay_guard=None):
            return self._through(owner, command, guard=replay_guard)

        bound = copy.copy(owner)
        bound._mutate = mutate
        return bound

    def close(self, item: dict[str, Any], body: DecideItem) -> None:
        """Record the owner's refusal or review of a record that has no command for it."""

        def command(connection: sqlite3.Connection, actor: dict[str, Any]) -> tuple[int, dict]:
            now = utc_now()
            reason = body.message or body.action
            connection.execute(
                # Closing ends the earlier marks: they must not hide the item if it opens again.
                "INSERT INTO owner_inbox_state (org_id, item_id, closed_at, closed_by, "
                "closed_reason, closed_digest, updated_at) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(org_id, item_id) DO UPDATE SET acknowledged_at=NULL, "
                "acknowledged_by=NULL, snoozed_until=NULL, snoozed_by=NULL, "
                "closed_at=excluded.closed_at, closed_by=excluded.closed_by, "
                "closed_reason=excluded.closed_reason, closed_digest=excluded.closed_digest, "
                "updated_at=excluded.updated_at",
                (actor["org_id"], self.item_id, now, actor["id"], reason,
                 item["subject_digest"], now),
            )  # fmt: skip
            closed = {"item_id": self.item_id, "action": body.action, "reason": reason}
            # An instance-wide item (a Trading plugin's proposal) belongs to no project, and an
            # event needs one: its closure is recorded in ``owner_inbox_state`` only.
            if item["project_id"] is not None:
                self.store._event(
                    connection, actor, item["project_id"], None, CLOSED_EVENT, item["revision"],
                    {**closed, "subject_digest": item["subject_digest"],
                     **decision_provenance(actor)},
                )  # fmt: skip
            return 200, {**closed, "closed_at": now}

        self.run(command)


def _steer(d: _Decision, item: dict[str, Any], body: DecideItem) -> None:
    agent = body.agent or item["agent"]
    if agent is None:
        raise StoreError("Invalid request: agent: name the agent to write to.")
    d.bound("talk").say(d.principal, item["project_id"], agent, d.key, {"text": _message(body)})


def decide_item(
    store: Any,
    principal: dict[str, Any],
    item_id: str,
    body: DecideItem | Mapping[str, Any],
    idempotency_key: str,
    *,
    stores: Mapping[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run the record's own command as the calling owner, or (``steer``) write to its agent."""
    if not isinstance(body, DecideItem):
        body = _validated(DecideItem, body)
    d = _Decision(store, principal, item_id, body, idempotency_key, _Stores(store, stores))
    _sweep(store, principal)
    with _reading(store, principal) as (connection, actor):
        recovery = connection.execute(
            "SELECT state FROM control_recovery WHERE singleton=1"
        ).fetchone()
        if recovery is None or recovery["state"] != "active":
            raise Forbidden("Control state is held after restore; mutations are disabled.")
        q = _Query(connection, principal, actor, d.stores, datetime.now(UTC))
        source, item = _find(q, item_id)
        module_change = item["_data"].get("record") == "module"
        owner = module_change and q.reads_as_owner()
        d.replayed = (
            connection.execute(
                "SELECT 1 FROM idempotency WHERE principal_id=? AND org_id=? "
                "AND idempotency_key=? AND method='POST' AND path=?",
                (actor["id"], actor["org_id"], idempotency_key, d.path),
            ).fetchone()
            is not None
        )
        # A used key is answered, or refused for another body, by the write path.
        if not d.replayed:
            d.check(connection, actor)  # repeated inside the write transaction
    try:
        (_steer if body.action == "steer" else source.act)(d, item, body)
    except ValidationError as error:
        raise _invalid(error) from None
    if d.answer is None:
        raise StoreError("The decision was not recorded.")
    status, answer = d.answer
    if module_change:  # a replay is the full response that was recorded
        answer = {**answer, "result": visible_record(answer["result"], owner=owner)}
    return status, answer


def _check_request_quota(
    connection: sqlite3.Connection,
    actor: dict[str, Any],
    project_id: str,
    body: OwnerDecisionRequest,
) -> None:
    """Refuse an agent's new request while it already has too many open ones in the project.
    The caller has just recorded the lapsed ones as expired, so they do not count."""
    checks = [("requested_by=?", (actor["id"],), MAX_OPEN_REQUESTS_PER_ASKER, "asker")]
    if body.agent is not None:
        checks.append(("agent=?", (body.agent,), MAX_OPEN_REQUESTS_PER_AGENT, "agent"))
    if body.run_id is not None:
        # Per asker: nothing checks whose run it is, so one agent could fill another's quota.
        mine = (actor["id"], body.run_id)
        checks.append(("requested_by=? AND run_id=?", mine, MAX_OPEN_REQUESTS_PER_RUN, "run"))
    for condition, values, limit, label in checks:
        open_now = connection.execute(
            "SELECT count(*) FROM owner_decision_requests "
            f"WHERE org_id=? AND project_id=? AND state='open' AND {condition}",
            (actor["org_id"], project_id, *values),
        ).fetchone()[0]
        if open_now >= limit:
            raise InboxRefused(
                "decision_request_quota_exceeded",
                f"this {label} already has {open_now} open owner decision requests in this "
                f"project (limit {limit}); wait for the owner to decide some.",
            )


# -- asking the owner --------------------------------------------------------------------------


def create_owner_decision_request(
    store: Any,
    principal: dict[str, Any],
    project_id: str,
    body: OwnerDecisionRequest | Mapping[str, Any],
    idempotency_key: str,
    *,
    stores: Mapping[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Put a structured question to the owner. For the owner, or an agent that may ask the
    owner questions in this project; an agent may name only an agent it hosts."""
    if not isinstance(body, OwnerDecisionRequest):
        body = _validated(OwnerDecisionRequest, body)
    talk = _Stores(store, stores)["talk"]
    asked = body.model_dump(mode="json")
    holder_ahead = talk._holder_ahead(principal, project_id, body.agent)

    def command(connection: sqlite3.Connection, actor: dict[str, Any]) -> tuple[int, dict]:
        talk._authorize(connection, actor, project_id)
        if (
            actor["role"] == "agent"
            and body.agent is not None
            and talk._holder(connection, actor, project_id, body.agent, ahead=holder_ahead)
            != actor["id"]
        ):
            raise Forbidden("This credential does not host that agent.")
        if _past(body.deadline, datetime.now(UTC)):
            raise StoreError("Invalid request: deadline: it must be in the future.")
        if body.on_timeout is not None and body.deadline is None:
            raise StoreError("Invalid request: on_timeout: it needs a deadline.")
        _expire_lapsed(connection, actor, project_id)
        if actor["role"] == "agent":
            _check_request_quota(connection, actor, project_id, body)
        now = utc_now()
        server_cap = None
        if body.subject_kind == "campaign":
            campaign = connection.execute(
                "SELECT budget_cap_cents FROM campaigns WHERE id=? AND org_id=? AND project_id=?",
                (body.subject_id, actor["org_id"], project_id),
            ).fetchone()
            if campaign is not None:
                server_cap = campaign["budget_cap_cents"]
        # An agent's advice is its own, whoever it names.
        advisor = actor["id"] if actor["role"] == "agent" else body.recommended_by or actor["id"]
        row = {
            "request_id": "owner_request_" + uuid.uuid4().hex,
            "org_id": actor["org_id"],
            "project_id": project_id,
            **{
                name: value
                for name, value in asked.items()
                if name not in {"reasons", "context_digests", "recommended_by"}
            },
            "recommended_by": advisor if body.recommended_action else None,
            "reasons_json": json.dumps(asked["reasons"]),
            "context_digests_json": json.dumps(asked["context_digests"]),
            "state": "open",
            "revision": 1,
            "created_at": now,
            "updated_at": now,
            "requested_by": actor["id"],
            "server_cost_cents": server_cap,
            "server_risk": _cost_risk(server_cap),
        }
        connection.execute(
            f"INSERT INTO owner_decision_requests ({', '.join(row)}) "
            f"VALUES ({', '.join(':' + name for name in row)})",
            row,
        )
        talk._event(
            connection, actor, project_id, None, REQUESTED_EVENT, 1,
            {
                "request_id": row["request_id"],
                "subject_kind": body.subject_kind,
                "subject_id": body.subject_id,
                "subject_digest": body.subject_digest,
                "principal_id": actor["id"],
            },
        )  # fmt: skip
        return 201, {
            "request_id": row["request_id"],
            "item_id": item_id_for("decision_request", row["request_id"]),
            "project_id": project_id,
            **asked,
            "recommended_by": row["recommended_by"],
            "state": "open",
            "revision": 1,
            "created_at": now,
            "authority_effect": "none",
            "boundary": REQUEST_BOUNDARY,
        }

    return talk._mutate(
        principal,
        idempotency_key,
        "POST",
        f"/projects/{project_id}/owner-decision-requests",
        canonical_digest(asked),
        command,
        replay_guard=lambda c, a, r: talk._authorize(c, a, project_id),
    )


def _own_request(
    connection: sqlite3.Connection, actor: dict[str, Any], project_id: str, request_id: str
) -> sqlite3.Row:
    """The request, for a person who may see it or the agent that made it; to anyone else it does
    not exist."""
    hidden, reader = ("(0)", ()) if actor["role"] == "agent" else Store._hidden_requests(actor)
    row = connection.execute(
        "SELECT r.* FROM owner_decision_requests r "
        f"WHERE r.request_id=? AND r.org_id=? AND r.project_id=? AND NOT {hidden}",
        (request_id, actor["org_id"], project_id, *reader),
    ).fetchone()
    if row is None or (actor["role"] == "agent" and row["requested_by"] != actor["id"]):
        raise NotFound("Owner decision request was not found.")
    return row


def read_owner_decision_request(
    store: Any,
    principal: dict[str, Any],
    project_id: str,
    request_id: str,
    *,
    stores: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Where a request stands, for its asker or the owner. Writes nothing: a request that lapsed
    reads as ``expired`` before that is recorded. The owner's answer is data, not a grant."""
    talk = _Stores(store, stores)["talk"]
    connection = _connect(store.database_path)
    try:
        connection.execute("BEGIN")
        actor = talk._actor(connection, principal)
        talk._authorize(connection, actor, project_id)
        row = _own_request(connection, actor, project_id, request_id)
    finally:
        connection.close()
    lapsed = row["on_timeout"] is not None and _past(row["deadline"], datetime.now(UTC))
    return {
        "request_id": request_id,
        "item_id": item_id_for("decision_request", request_id),
        "project_id": project_id,
        "state": "expired" if row["state"] == "open" and lapsed else row["state"],
        "deadline": row["deadline"],
        "on_timeout": row["on_timeout"],
        "resolution_action": row["resolution_action"],
        "resolution_message": row["resolution_message"],
        "resolved_at": row["resolved_at"],
        "boundary": REQUEST_BOUNDARY,
    }


def take_decision_fallback(
    store: Any,
    principal: dict[str, Any],
    project_id: str,
    request_id: str,
    body: TakeFallback | Mapping[str, Any],
    idempotency_key: str,
    *,
    stores: Mapping[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Verify that the asker may go on with ``action`` now that the deadline passed undecided.

    Refused, with nothing written, when the action is not in ``SAFE_FALLBACKS``, is not the one
    the request declared, or the request is decided or still open. The answer comes from the
    server's list alone; it is recorded once, for the owner to see, and grants nothing."""
    if not isinstance(body, TakeFallback):
        body = _validated(TakeFallback, body)
    talk = _Stores(store, stores)["talk"]
    action = body.action

    def command(connection: sqlite3.Connection, actor: dict[str, Any]) -> tuple[int, dict]:
        talk._authorize(connection, actor, project_id)
        row = _own_request(connection, actor, project_id, request_id)
        if action not in SAFE_FALLBACKS:
            raise InboxRefused(
                "fallback_not_allowed",
                f"only {', '.join(SAFE_FALLBACKS)} may follow a deadline; wait for the owner.",
            )
        if row["on_timeout"] != action:
            raise InboxRefused(
                "fallback_not_declared", "the request did not declare this fallback."
            )
        if row["state"] not in ("open", "expired"):
            raise InboxRefused("item_already_settled", "the request was settled; read it again.")
        if row["state"] == "open" and not _past(row["deadline"], datetime.now(UTC)):
            raise InboxRefused(
                "decision_deadline_not_reached", "the owner may still decide the request."
            )
        _expire_lapsed(connection, actor, project_id)
        row = _own_request(connection, actor, project_id, request_id)
        fallback = {"action": action, **SAFE_FALLBACKS[action]}
        taken = connection.execute(
            "SELECT 1 FROM events WHERE org_id=? AND project_id=? AND event_type=? "
            "AND json_extract(payload_json,'$.request_id')=? LIMIT 1",
            (actor["org_id"], project_id, FALLBACK_EVENT, request_id),
        ).fetchone()
        if taken is None:
            talk._event(
                connection, actor, project_id, None, FALLBACK_EVENT, row["revision"],
                {"request_id": request_id, "deadline": row["deadline"], "fallback": fallback},
            )  # fmt: skip
        return 200, {
            "request_id": request_id,
            "project_id": project_id,
            "state": row["state"],
            "deadline": row["deadline"],
            "fallback": fallback,
            "boundary": REQUEST_BOUNDARY,
        }

    return talk._mutate(
        principal,
        idempotency_key,
        "POST",
        f"/projects/{project_id}/owner-decision-requests/{request_id}/fallback",
        canonical_digest(body.model_dump(mode="json")),
        command,
        replay_guard=lambda c, a, r: talk._authorize(c, a, project_id),
    )


__all__ = [
    "KINDS",
    "MAX_LISTED",
    "SAFE_FALLBACKS",
    "SOURCES",
    "STATES",
    "DecideItem",
    "InboxRefused",
    "OwnerDecisionRequest",
    "TakeFallback",
    "acknowledge_item",
    "create_owner_decision_request",
    "decide_item",
    "item_id_for",
    "list_inbox",
    "read_owner_decision_request",
    "snooze_item",
    "take_decision_fallback",
]
