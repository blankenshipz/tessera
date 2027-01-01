"""Third-party MCP tools behind the preview/commit protocol of the agent tools.

An agent host never talks to an external MCP server. It previews and commits a call here, and only
the broker process, which holds the sealed secrets, connects outside.

``evaluate`` decides (``mcp_grant_rules.evaluate_call`` over records read in one snapshot of the
database). Unlike other adapters' it may write: it asks a person for an approval that is missing,
and records a refusal. ``commit`` decides again and then:

1. writes the call's intent, where the store checks the grant, quota, tool pin and approval once
   more and uses the approval up, all in one transaction;
2. sends the call through the broker, once;
3. records how it ended, with the taint its result brings to the run.

A call that may have been sent and has no definite answer is ``outcome_unknown``. It is never sent
again here, whatever the tool's idempotency mode: the broker cannot pass a key or run a probe, so
such a call waits for the owner. The same idempotency key answers from the record.

``sync_connector`` compares a server with its approved snapshot, and ``mount_connector`` offers the
approved tools beside the platform's manifest, which it never changes.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from . import mcp_grant_rules as rules
from .agent_loop_control import STOP_EVENT
from .agent_talk import AgentTalkStore, reported_names
from .agent_tool_preview import CallContext, Evaluation, _project_headroom
from .campaign_models import TERMINAL_CAMPAIGN
from .involvement import LEVELS, resolve_involvement
from .mcp_args_preview import arguments_preview
from .mcp_broker_client import BrokerFailure, McpBrokerWire
from .mcp_connector_store import (
    DRIFT_REASON,
    MAX_RESULT_BYTES,
    McpConnectorStore,
    McpRefused,
    _snapshot_of,
)
from .mcp_effects import CONNECTOR_QUARANTINED, INVALID_RECORD, EffectClass, Outcome
from .mcp_idempotency import (
    APPROVAL_DENIED,
    CUSTODY_UNAVAILABLE,
    OUTCOME_UNKNOWN_NEEDS_OWNER,
    REFUSAL_CODES,
    TOOL_CALL_UNCERTAIN,
    CallEvent,
    CallState,
    transition,
)
from .mcp_taint_rules import IDENTIFIER
from .owner_inbox import create_owner_decision_request
from .store import MCP_CALL_SUBJECT, Conflict, StoreError, _parse_utc
from .tool_registry import Refusal, ToolRefused, ToolRegistry
from .tool_registry_loader import ManifestRefused, check_module_manifest
from .tool_registry_models import (
    CURRENT_MANIFEST_VERSION,
    ManifestDocument,
    canonical_json_bytes,
    sha256_hex,
)

APPROVAL_LIFETIME = timedelta(hours=24)
# Longer than the broker can take: an intent this old was left by a process that died.
STALE_INTENT = timedelta(minutes=15)
ARGUMENT_VALIDATION_FAILED = "argument_validation_failed"
NOT_SENT = "not_sent"
_CHECKED_ARGUMENTS = 256
# Definite only because the server itself answered that it refused.
_DEFINITE_FAILURES = frozenset({"upstream_rpc_error", "upstream_http_error"})
# Faults of this host. They say nothing about the server, so they never degrade its connector.
_LOCAL_FAILURES = frozenset(
    {
        "broker_unavailable",
        "broker_answer_lost",
        CUSTODY_UNAVAILABLE,
        "egress_denied",
        "endpoint_not_allowlisted",
        "internal_error",
        "invalid_endpoint",
        "invalid_name",
        "invalid_request",
        "name_collision",
        "name_conflicts_sealed_policy",
    }
)
_CALL_STATES = {
    "intent": CallState.INTENT_RECORDED,
    "succeeded": CallState.SUCCEEDED,
    "failed_definite": CallState.FAILED_DEFINITE,
    "outcome_unknown": CallState.PARKED,
    "refused": CallState.REFUSED,
}


# -- what a run is ----------------------------------------------------------------------------


@dataclass(frozen=True)
class RunContext:
    """What the control plane knows of a run. ``on_behalf_of`` is set only for a run that a person
    woke, and only from what the server itself verified: it decides whose connection may be used."""

    guards: rules.Guards
    project_involvement: str
    agent_involvement: str
    campaign_involvement: str = rules.NO_CAMPAIGN
    wake_source: str = rules.WakeSource.SCHEDULE.value
    on_behalf_of: str | None = None


RunContextReader = Callable[[Any, Mapping[str, Any], str, str, str], RunContext]


class RecordedRunContext:
    """The run's context from the control records.

    They do not say that a person woke a run, so every run counts as unattended: it uses a
    personal connection only for reads, under a grant that allows unattended use."""

    def __init__(self, state_dir: Any) -> None:
        self._talk = AgentTalkStore(state_dir)

    def __call__(self, connection, actor, project_id, run_id, run_root_id) -> RunContext:
        talk, tree = self._talk, tuple(dict.fromkeys((run_id, run_root_id)))
        scope = (connection, actor, project_id)
        headroom = _project_headroom(connection, project_id)
        guards = rules.Guards(
            killed=talk._killed(*scope),
            stopped=any(bool(talk._run_events(*scope, run, STOP_EVENT, limit=1)) for run in tree),
            paused=any(talk._run_pause(*scope, run) is not None for run in tree),
            over_budget=headroom is not None and headroom <= 0,
        )

        def level(**where: str) -> str:
            return resolve_involvement(connection, actor["org_id"], project_id, **where)[
                "effective_level"
            ]

        def lowest(levels: list[str]) -> str:
            return min(levels, key=LEVELS.__getitem__)

        project = level()
        agents = set().union(*(talk._reported_by(*scope, run) for run in tree))
        if not agents:
            # Nothing says which of its agents this is, so the most involved setting counts.
            agents = set(reported_names(connection, actor["org_id"], project_id, host=actor["id"]))
        campaigns = connection.execute(
            "SELECT id, EXISTS (SELECT 1 FROM involvement_settings s WHERE s.org_id=c.org_id "
            "AND s.project_id=c.project_id AND s.scope_kind='campaign' AND s.scope_id=c.id) "
            "AS has_level FROM campaigns c WHERE org_id=? AND project_id=? "
            "AND submitted_by_principal_id=? "
            f"AND status NOT IN ({','.join('?' for _ in TERMINAL_CAMPAIGN)})",
            (actor["org_id"], project_id, actor["id"], *sorted(TERMINAL_CAMPAIGN)),
        ).fetchall()
        return RunContext(
            guards,
            project_involvement=project,
            agent_involvement=lowest([project, *(level(agent=name) for name in agents)]),
            campaign_involvement=lowest(
                [project, *(level(campaign_id=row["id"]) for row in campaigns if row["has_level"])]
            )
            if campaigns
            else rules.NO_CAMPAIGN,
        )


# -- one call ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ApprovalRefusal(Refusal):
    """``approval_required`` with the record a person decides."""

    approval_id: str = ""
    owner_decision_request_id: str | None = None
    expires_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            **super().as_dict(),
            "approval_id": self.approval_id,
            "owner_decision_request_id": self.owner_decision_request_id,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class _Call:
    principal: dict[str, Any]
    project_id: str
    tool: str
    arguments: dict[str, Any]
    args_sha256: str
    run_id: str
    run_root_id: str


@dataclass(frozen=True)
class _Ruling:
    """One decision. ``approval`` is the approved, unused record the call may use up, and
    ``must_ask`` says that a person has not been asked yet."""

    records: Mapping[str, Any]
    refusal: Refusal | None = None
    candidate: Mapping[str, Any] | None = None
    effect: EffectClass | None = None
    decision: rules.Decision | None = None
    approval: Mapping[str, Any] | None = None
    must_ask: bool = False


def _digest_key(prefix: str, *parts: Any) -> str:
    return f"{prefix}-{sha256_hex(canonical_json_bytes(list(parts)))}"


def _secret_health(connector: Mapping[str, Any], link: Mapping[str, Any]) -> str:
    if connector["auth_mode"] == "none":
        return "ok"
    if link["secret_version"] is None:
        return "missing"
    expires = link["secret_expires_at"]
    return "ok" if expires is None or _parse_utc(expires) > datetime.now(UTC) else "expired"


class CallInProgress(ToolRefused):
    """The first request under this key has not recorded its end. Ask again under the same key."""


class McpBrokerAdapter:
    """The preview/commit adapter of one exposed tool; ``for_tool`` gives the one of another.

    ``destination_data_classes`` says which data classes each enrolled model destination may
    receive. A destination that is not in it receives nothing, so every call is refused."""

    def __init__(
        self,
        name: str,
        store: McpConnectorStore,
        broker: McpBrokerWire,
        *,
        destination_data_classes: Mapping[str, frozenset[str]] | None = None,
        run_context: RunContextReader | None = None,
        inbox_stores: Mapping[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.store = store
        self.broker = broker
        self._destinations = dict(destination_data_classes or {})
        self._run_context = run_context or RecordedRunContext(store.database_path.parent)
        self._inbox_stores = inbox_stores
        self._valid_arguments: dict[tuple[str, str], None] = {}

    def for_tool(self, name: str) -> McpBrokerAdapter:
        found = copy.copy(self)
        found.name = name
        return found

    # -- the protocol
    def evaluate(self, ctx: CallContext, arguments: Mapping[str, Any]) -> Evaluation:
        call, problem = self._identify(ctx, arguments)
        if call is None:
            self._audit_refusal(ctx, problem)
            return Evaluation(None, f"{self.name} was refused.", problem)
        ruling = self._rule(call)
        refusal = ruling.refusal
        if refusal is None or ruling.must_ask:
            refusal = self._argument_problem(call, ruling)
            if refusal is None and ruling.must_ask:
                refusal = self._ask(call, ruling)
        if refusal is not None:
            self._ledger_refusal(call, ruling, refusal)
            return Evaluation(None, f"{self.name} was refused; nothing was sent.", refusal)
        records, grant, link = self._parts(ruling)
        return Evaluation(
            {
                "tool": call.tool,
                "args_sha256": call.args_sha256,
                "grant_id": grant.grant_id,
                "connection_id": link["connection_id"],
                "snapshot_id": records["tool"]["snapshot_id"],
                "tool_sha256": records["tool"]["tool_sha256"],
                "effect_class": ruling.effect.value,
                "approval_id": None if ruling.approval is None else ruling.approval["approval_id"],
                # The same read may be made again: it is another call, not a used preview.
                "earlier_calls": len(records["earlier"]),
            },
            f"Call {call.tool} on {records['connector']['display_name']} "
            f"({'a personal' if link['owner_principal_id'] else 'the service'} connection, "
            f"{ruling.effect.value}). Its answer is untrusted external content.",
        )

    def already_committed(self, ctx: CallContext, key: str) -> bool:
        return self.store.key_recorded(ctx.principal, ctx.project_id, key)

    def commit(
        self, ctx: CallContext, arguments: Mapping[str, Any], key: str
    ) -> tuple[int, dict[str, Any]]:
        call, problem = self._identify(ctx, arguments)
        if call is None:
            self._audit_refusal(ctx, problem)
            raise ToolRefused(problem.code, problem.detail)
        scope = (call.principal, call.project_id, key)
        recorded = self.store.recorded_call(*scope, call.tool, call.args_sha256)
        if recorded is not None:
            return self._replay(call, recorded)
        ruling = self._rule(call)
        if ruling.refusal is not None:
            self._refuse(call, ruling, ruling.refusal)
        records, grant, _ = self._parts(ruling)
        request = self._call_request(call, ruling)  # everything local that can fail, first
        try:
            answer = self.store.record_call_intent(*scope, {
                "run_id": call.run_id,
                "run_root_id": call.run_root_id,
                "grant_id": grant.grant_id,
                "exposed_name": call.tool,
                "args_sha256": call.args_sha256,
                "effect_class": ruling.effect.value,
                "snapshot_id": records["tool"]["snapshot_id"],
                "tool_sha256": records["tool"]["tool_sha256"],
                "on_behalf_of_principal_id": records["run"].on_behalf_of,
                "approval_id": None if ruling.approval is None else ruling.approval["approval_id"],
            })[1]  # fmt: skip
        except McpRefused as error:  # it changed since it was read
            self._refuse(call, ruling, Refusal(error.code, str(error)))
        if answer["replayed"]:
            return self._replay(call, answer["call"])
        return self._send(call, records, answer["call"]["call_id"], request)

    # -- deciding
    def _identify(self, ctx: CallContext, arguments: Any) -> tuple[_Call | None, Refusal | None]:
        root = ctx.root_run_id or ctx.run_id
        for ident in (ctx.run_id, root):
            if not isinstance(ident, str) or IDENTIFIER.fullmatch(ident) is None:
                return None, Refusal(INVALID_RECORD, "An external call must name its agent run.")
        try:
            data = canonical_json_bytes(dict(arguments))
        except (TypeError, ValueError, RecursionError):
            return None, Refusal(ARGUMENT_VALIDATION_FAILED, "The arguments are not plain JSON.")
        return _Call(
            ctx.principal, ctx.project_id, self.name, json.loads(data),
            hashlib.sha256(data).hexdigest(), ctx.run_id, root,
        ), None  # fmt: skip

    def _rule(self, call: _Call) -> _Ruling:
        """Decide the call from the records. Writes nothing."""
        records = self.store.call_records(
            call.principal, call.project_id, call.tool, run_id=call.run_id,
            run_root_id=call.run_root_id, args_sha256=call.args_sha256,
            run_context=lambda connection, actor: self._run_context(
                connection, actor, call.project_id, call.run_id, call.run_root_id
            ),
        )  # fmt: skip
        if not records["candidates"]:
            return _Ruling(records, Refusal(rules.NO_GRANT, "No grant covers this tool here."))
        found = []
        for candidate in records["candidates"]:
            facts = self._facts(call, records, candidate)
            decision = rules.evaluate_call(facts)
            personal = candidate["connection"]["owner_principal_id"] is not None
            found.append((-decision.outcome.rank, personal, len(found), decision, facts, candidate))
        *_, decision, facts, candidate = min(found, key=lambda item: item[:3])
        effect = rules._effect_of(facts.tool, facts.connection)
        ruling = _Ruling(records, None, candidate, effect, decision)
        if decision.outcome is Outcome.REFUSE:
            code = decision.refusal_code or INVALID_RECORD
            return replace(ruling, refusal=Refusal(code, "; ".join(decision.reasons)))
        problem = self._pin_problem(records) or self._uncertain_twin(records, effect)
        if problem is not None:
            return replace(ruling, refusal=problem)
        if decision.outcome is Outcome.ALLOW:
            return ruling
        return self._with_approval(ruling)

    def _facts(self, call: _Call, records, candidate) -> rules.CallFacts:
        run: RunContext = records["run"]
        tool, connector, link = records["tool"], records["connector"], candidate["connection"]
        unlimited = EffectClass.DESTRUCTIVE_OR_FINANCIAL.value
        destination = records["presented_destination"]
        # Which tools a run and its parent were given is kept by the agent host, which refuses
        # others itself; the control plane has no record of it. Its own limit is the grant.
        pinned = frozenset({call.tool})
        subtask = call.run_root_id != call.run_id
        return rules.CallFacts(
            now=datetime.now(UTC),
            tool_name=call.tool,
            run=rules.RunFacts(
                org_id=records["org_id"],
                project_id=call.project_id,
                agent_principal_id=records["agent_id"],
                agent_scopes=records["scopes"],
                presented_destination=destination,
                enrolled_destination=records["enrolled_destination"],
                destination_data_classes=frozenset(self._destinations.get(destination, ())),
                pinned_tools=pinned,
                wake_source=run.wake_source,
                on_behalf_of_principal_id=run.on_behalf_of,
                project_involvement=run.project_involvement,
                campaign_involvement=run.campaign_involvement,
                agent_involvement=run.agent_involvement,
                taint_labels=records["labels"],
                guards=run.guards,
                subtask_depth=int(subtask),
                parent=rules.ParentAuthority(
                    pinned, unlimited, run.project_involvement, records["labels"]
                )
                if subtask
                else None,
            ),
            grant=candidate["grant"],
            connection=rules.Connection(
                connection_id=link["connection_id"],
                connector_id=link["connector_id"],
                org_id=link["org_id"],
                principal_kind=link["principal_kind"],
                owner_principal_id=link["owner_principal_id"],
                state=link["state"],
                secret_health=_secret_health(connector, link),
                # No limit of a credential is recorded yet. ``None`` is the strict answer: a
                # generic tool then counts as the most consequential class.
                structural_effect_limit=None,
            ),
            connector=rules.Connector(
                connector["connector_id"], connector["org_id"], connector["kind"],
                connector["state"], unlimited,
            ),
            tool=rules.ToolPolicy(
                connector_id=tool["connector_id"],
                exposed_name=tool["exposed_name"],
                tool_class=tool["effect_class"],
                effect_class=tool["effect_class"],
                generic=records["baseline"]["generic"],
                catalog_floor=records["baseline"]["catalog_floor"],
                max_effect_class=unlimited,
                approval_rule=tool["approval_rule"],
                data_class_out=tool["data_class_out"],
                enabled=bool(tool["enabled"]),
                quarantined=bool(tool["quarantined"]),
            ),
            calls_today=candidate["calls_today"],
            delegator_has_access=candidate["delegator_has_access"],
        )  # fmt: skip

    @staticmethod
    def _pinned_tool(records) -> dict[str, Any] | None:
        """The tool's declaration in the approved snapshot, if the policy is pinned to it."""
        policy, snapshot = records["tool"], records["snapshot"]
        if snapshot is None or policy["snapshot_id"] != snapshot["snapshot_id"]:
            return None
        for tool in json.loads(snapshot["tools_json"]):
            if tool["upstream_name"] == policy["upstream_name"]:
                return tool if tool["tool_sha256"] == policy["tool_sha256"] else None
        return None

    def _pin_problem(self, records) -> Refusal | None:
        if self._pinned_tool(records) is not None:
            return None
        return Refusal(CONNECTOR_QUARANTINED, "The tool is not pinned to the approved snapshot.")

    @staticmethod
    def _uncertain_twin(records, effect: EffectClass) -> Refusal | None:
        """The same write, already sent by this run tree, whose outcome nobody knows. Another key
        must not be a way to send it twice."""
        if effect is EffectClass.READ_ONLY:
            return None
        outcomes = {row["outcome"] for row in records["earlier"]}
        if "outcome_unknown" in outcomes:
            return Refusal(OUTCOME_UNKNOWN_NEEDS_OWNER, "The same call has an unknown outcome.")
        if "intent" in outcomes:
            return Refusal(TOOL_CALL_UNCERTAIN, "The same call is still in progress.")
        return None

    @staticmethod
    def _matching_approvals(ruling: _Ruling) -> list[Mapping[str, Any]]:
        """Approvals of exactly this call, newest first."""
        tool = ruling.records["tool"]
        wanted = {
            "connection_id": ruling.candidate["connection"]["connection_id"],
            "snapshot_id": tool["snapshot_id"],
            "tool_sha256": tool["tool_sha256"],
            "effect_class": ruling.effect.value,
        }
        return [
            row
            for row in ruling.records["approvals"]
            if all(row[name] == value for name, value in wanted.items())
        ]

    def _with_approval(self, ruling: _Ruling) -> _Ruling:
        for row in self._matching_approvals(ruling):
            if row["status"] == "approved":
                return replace(ruling, approval=row)
            if row["status"] == "pending":
                return replace(ruling, refusal=self._waiting(row, ruling))
            if row["status"] == "denied":
                detail = f"A person denied this call ({row['approval_id']})."
                return replace(ruling, refusal=Refusal(APPROVAL_DENIED, detail))
        return replace(
            ruling,
            must_ask=True,
            refusal=Refusal(
                rules.APPROVAL_REQUIRED, "A person must approve this exact call; preview it first."
            ),
        )

    @staticmethod
    def _waiting(row, ruling: _Ruling) -> ApprovalRefusal:
        reasons = "; ".join(ruling.decision.reasons)
        return ApprovalRefusal(
            rules.APPROVAL_REQUIRED,
            f"Approval {row['approval_id']} is pending until {row['expires_at']} ({reasons}). "
            "Nothing was sent.",
            row["approval_id"],
            row["owner_decision_request_id"],
            row["expires_at"],
        )

    @staticmethod
    def _parts(ruling: _Ruling):
        return ruling.records, ruling.candidate["grant"], ruling.candidate["connection"]

    # -- arguments and approvals
    def _argument_problem(self, call: _Call, ruling: _Ruling) -> Refusal | None:
        """Check the arguments against the pinned schema, so that nobody is asked to approve a
        call that cannot be made. The broker checks them again."""
        from tessera_mcp_broker.errors import ArgumentValidationFailed
        from tessera_mcp_broker.validation import validate_arguments_bounded

        tool = self._pinned_tool(ruling.records)
        known = (tool["tool_sha256"], call.args_sha256)
        if known in self._valid_arguments:
            return None
        try:
            asyncio.run(validate_arguments_bounded(tool["input_schema"], call.arguments))
        except ArgumentValidationFailed as error:
            about = f" {json.dumps(error.details, sort_keys=True)}" if error.details else ""
            return Refusal(ARGUMENT_VALIDATION_FAILED, f"{error.message}.{about}")
        while len(self._valid_arguments) >= _CHECKED_ARGUMENTS:
            self._valid_arguments.pop(next(iter(self._valid_arguments)), None)
        self._valid_arguments[known] = None
        return None

    def _ask(self, call: _Call, ruling: _Ruling) -> Refusal:
        """Ask a person for this exact call, once."""
        records, grant, link = self._parts(ruling)
        asked_before = len(self._matching_approvals(ruling))
        about = (call.run_id, call.tool, call.args_sha256, link["connection_id"],
                 records["tool"]["snapshot_id"], ruling.effect.value, asked_before)  # fmt: skip
        expires = (datetime.now(UTC) + APPROVAL_LIFETIME).isoformat()
        request_id = self._inbox_request(call, ruling, _digest_key("mcp-inbox", *about), expires)
        try:
            row = self.store.request_call_approval(
                call.principal, call.project_id, _digest_key("mcp-approval", *about),
                {
                    "run_id": call.run_id,
                    "run_root_id": call.run_root_id,
                    "grant_id": grant.grant_id,
                    "exposed_name": call.tool,
                    "args_sha256": call.args_sha256,
                    "args_preview": arguments_preview(call.arguments),
                    "effect_class": ruling.effect.value,
                    "expires_at": expires,
                    "owner_decision_request_id": request_id,
                },
            )[1]  # fmt: skip
        except McpRefused as error:
            return Refusal(error.code, str(error))
        except Conflict:
            # The same call asked at the same moment. Its request is the one that counts.
            again = self._rule(call)
            if again.must_ask or again.refusal is None:
                raise
            return again.refusal
        return self._waiting(row, ruling)

    def _inbox_request(self, call: _Call, ruling: _Ruling, key: str, expires: str) -> str | None:
        """Tell the owner's inbox, if this agent may. Deciding happens on the approval itself, so
        a request that cannot be made leaves only the reminder out."""
        records, _, link = self._parts(ruling)
        personal = link["owner_principal_id"] is not None
        risk = {EffectClass.READ_ONLY: "low", EffectClass.WRITE_IDEMPOTENT: "medium"}
        body = {
            "subject_kind": MCP_CALL_SUBJECT,
            "subject_id": call.tool,
            "subject_digest": call.args_sha256,
            "title": f"Approve one call of {call.tool}",
            "question": (
                f"An agent run wants to call {call.tool} on "
                f"{records['connector']['display_name']} ({ruling.effect.value}). "
                + ("Only the person whose connection it uses may approve it. " if personal else "")
                + "Decide it under the project's agent tool approvals, which show the arguments. "
                "An answer here approves nothing."
            ),
            "reasons": [reason[:200] for reason in ruling.decision.reasons],
            "risk": risk.get(ruling.effect, "high"),
            "deadline": expires,
            "run_id": call.run_id,
        }
        try:
            return create_owner_decision_request(
                self.store, call.principal, call.project_id, body, key, stores=self._inbox_stores
            )[1]["request_id"]
        except StoreError:  # no permission to ask, too many open questions, or asked just now
            return None

    # -- refusing
    def _refuse(self, call: _Call, ruling: _Ruling, refusal: Refusal) -> None:
        self._ledger_refusal(call, ruling, refusal)
        raise ToolRefused(refusal.code, refusal.detail)

    def _ledger_refusal(self, call: _Call, ruling: _Ruling, refusal: Refusal) -> None:
        """Record a refusal, once for each run, call and reason however often it is repeated."""
        records, candidate = ruling.records, ruling.candidate
        enrolled = records["enrolled_destination"]
        if (
            refusal.code not in REFUSAL_CODES
            or rules.MCP_SCOPE not in records["scopes"]
            or records["presented_destination"] != enrolled
        ):
            # The ledger takes only its own codes, and only from an agent that may call.
            self._denied(call.principal, call.project_id, {
                "run_id": call.run_id, "run_root_id": call.run_root_id, "tool_name": call.tool,
                "args_sha256": call.args_sha256, "refusal_code": refusal.code,
            })  # fmt: skip
            return
        body = {
            "run_id": call.run_id,
            "run_root_id": call.run_root_id,
            "exposed_name": call.tool,
            "refusal_code": refusal.code,
            "args_sha256": call.args_sha256,
            "grant_id": None if candidate is None else candidate["grant"].grant_id,
            "effect_class": None if ruling.effect is None else ruling.effect.value,
            "on_behalf_of_principal_id": records["run"].on_behalf_of,
        }
        key = _digest_key("mcp-refused", call.project_id, body)
        self.store.record_refused_call(call.principal, call.project_id, key, body)

    def _audit_refusal(self, ctx: CallContext, refusal: Refusal) -> None:
        about = {"tool_name": self.name, "refusal_code": refusal.code}
        self._denied(ctx.principal, ctx.project_id, about)

    def _denied(self, principal, project_id: str, about: dict[str, Any]) -> None:
        key = _digest_key("mcp-denied", project_id, about)
        self.store.record_denied_call(principal, project_id, key, about)

    # -- sending
    def _call_request(self, call: _Call, ruling: _Ruling) -> dict[str, Any]:
        records, _, link = self._parts(ruling)
        return {
            **_broker_source(records["connector"], link),
            "snapshot": _named_snapshot(records).as_dict(),
            "tool": call.tool,
            "arguments": call.arguments,
            "principal_kind": link["principal_kind"],
        }

    def _send(self, call: _Call, records, call_id: str, request) -> tuple[int, dict[str, Any]]:
        host = urlsplit(records["connector"]["endpoint_url"]).hostname
        try:
            answer = self.broker.request("call_tool", request)
            result, failed = _result_of(answer), answer["is_error"] is not False
        except BrokerFailure as failure:
            return self._failed(call, records, call_id, failure, host)
        except Exception:
            # Not known to be harmless, so never reported as such.
            return self._unknown(call, call_id, host)
        if failed:
            result["error"] = {"code": "tool_reported_error"}
        outcome = "failed_definite" if failed else "succeeded"
        return self._finish(call, call_id, outcome, result, host)

    def _failed(self, call, records, call_id, failure: BrokerFailure, host):
        if failure.request_sent:
            if failure.code not in _DEFINITE_FAILURES:
                return self._unknown(call, call_id, host)
            error = {"code": failure.code, "details": failure.details}
            return self._finish(call, call_id, "failed_definite", {"error": error}, host)
        if failure.code == "snapshot_drift_detected":
            self._stopped(call, call_id, CONNECTOR_QUARANTINED)
            _quarantine_drifted(
                self.store, call.principal, records["connector"]["connector_id"], call_id
            )
            raise ToolRefused(
                CONNECTOR_QUARANTINED,
                "The server no longer declares what was approved. Nothing was called, and the "
                "connector is quarantined until a person reviews the change.",
            )
        if failure.code == CUSTODY_UNAVAILABLE:
            self._stopped(call, call_id, CUSTODY_UNAVAILABLE)
            raise ToolRefused(CUSTODY_UNAVAILABLE, "The connection's secret cannot be opened.")
        error = {"code": failure.code, "message": failure.message, "effect": NOT_SENT}
        return self._finish(call, call_id, "failed_definite", {"error": error}, None)

    def _complete(self, call: _Call, call_id: str, **ended: Any) -> None:
        self.store.complete_call(call.principal, call.project_id, call_id, ended)

    def _stopped(self, call: _Call, call_id: str, code: str) -> None:
        self._complete(call, call_id, outcome="refused", refusal_code=code)

    def _finish(self, call, call_id, outcome, result, host) -> tuple[int, dict[str, Any]]:
        try:
            self._complete(call, call_id, outcome=outcome, result=result, egress_host=host)
        except StoreError as error:
            # The answer was not recorded, nor the taint it brings, so the run may not have it.
            raise ToolRefused(
                TOOL_CALL_UNCERTAIN, "The call was sent but its outcome could not be recorded."
            ) from error
        return 200, _answer(call_id, call.tool, outcome, result)

    def _unknown(self, call: _Call, call_id: str, host: str | None):
        try:
            self._complete(call, call_id, outcome="outcome_unknown", egress_host=host)
        except StoreError:
            pass  # it stays an intent, which is just as uncertain
        raise ToolRefused(
            TOOL_CALL_UNCERTAIN, "The call was sent and nothing says whether it took effect."
        )

    def _replay(self, call: _Call, row: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """The recorded end of a call under the same key. Nothing is ever sent again."""
        outcome = row["outcome"]
        begun = _parse_utc(row["started_at"])
        if outcome == "intent" and datetime.now(UTC) - begun > STALE_INTENT:
            try:
                self._complete(call, row["call_id"], outcome="outcome_unknown")
            except McpRefused:
                pass  # its own request has ended it after all; say so on the next replay
            else:
                outcome = "outcome_unknown"
        step = transition(row["idempotency_mode"], _CALL_STATES[outcome], CallEvent.REPLAY)
        if step.state in (CallState.SUCCEEDED, CallState.FAILED_DEFINITE):
            return 200, _answer(row["call_id"], row["tool_name"], outcome, row["result"] or {})
        if step.state is CallState.REFUSED:
            raise ToolRefused(row["refusal_code"], "This key's call was refused; nothing was sent.")
        kind = CallInProgress if outcome == "intent" else ToolRefused
        raise kind(
            step.code or TOOL_CALL_UNCERTAIN,
            f"Call {row['call_id']} may have taken effect; it is not sent again.",
        )


def _answer(call_id: str, tool: str, outcome: str, result: Mapping[str, Any]) -> dict[str, Any]:
    return {"call_id": call_id, "tool": tool, "outcome": outcome, **result}


def _result_of(answer: Mapping[str, Any]) -> dict[str, Any]:
    """What is kept and given to the run: the broker's wrapper, which marks the text untrusted,
    cut to what the ledger can hold."""
    payload = dict(answer["payload"])
    if payload["untrusted"] is not True or not isinstance(payload["content"], str):
        raise ValueError("the broker's result is malformed")
    result = {
        "result": payload,
        "truncated": bool(answer["truncated"]),
        "dropped_items": int(answer["dropped_items"]),
    }
    limit = MAX_RESULT_BYTES - 1024
    while (size := len(json.dumps(result))) > limit:
        # Escaping makes the stored text longer than the text itself, so cut and measure again.
        text = payload["content"]
        payload["content"] = text[: min(len(text) - 1, len(text) * limit // size)]
        result["truncated"] = True
    return result


# -- the broker's view of a connector ---------------------------------------------------------


def _broker_source(connector: Mapping[str, Any], link: Mapping[str, Any] | None) -> dict[str, Any]:
    """Which server, and which sealed secret by name."""
    from tessera_mcp_broker.envelope import SERVICE_OWNER

    secret = None
    if link is not None and link["secret_version"] is not None:
        secret = {
            "org_id": link["org_id"],
            "connection_id": link["connection_id"],
            "owner_principal_id": link["owner_principal_id"] or SERVICE_OWNER,
            "secret_version": link["secret_version"],
        }
    return {
        "connector": {
            "connector_id": connector["connector_id"],
            "connector": connector["slug"],
            "endpoint_url": connector["endpoint_url"],
            "egress_allowlist": json.loads(connector["egress_policy_json"]),
            "oauth_metadata_digest": connector["oauth_metadata_sha256"],
        },
        "secret_ref": secret,
    }


def _named_snapshot(source: Mapping[str, Any]) -> Any:
    """The approved snapshot under the names its policies gave. A tool that was held for its name
    may be called once a person has given it another."""
    snapshot, names = (
        _snapshot_of(source["snapshot"], source["connector"]["slug"]),
        source["policies"],
    )

    def named(tool: Any) -> Any:
        name = names.get(tool.upstream_name, tool.exposed_name)
        if name == tool.exposed_name:
            return tool
        status = "ok" if tool.status == "name_conflicts_sealed_policy" else tool.status
        return replace(tool, exposed_name=name, status=status, aliased=True)

    return replace(snapshot, tools=tuple(named(tool) for tool in snapshot.tools))


def _quarantine_drifted(store: McpConnectorStore, principal, connector_id: str, cause: str) -> None:
    body = {"state": "quarantined", "reason": DRIFT_REASON}
    try:
        store.move_connector(principal, connector_id, f"mcp-drift-{cause}", body)
    except McpRefused:
        pass  # already quarantined or revoked: it is not in use either way


# -- discovery --------------------------------------------------------------------------------


def sync_connector(
    store: McpConnectorStore,
    broker: McpBrokerWire,
    principal: dict[str, Any],
    connector_id: str,
    key: str,
    *,
    connection_id: str | None = None,
    before_admission: bool = False,
) -> dict[str, Any]:
    """Ask the server what it declares now, and record it for review if it is not what was
    approved.

    A changed or removed tool, or a change of the server itself, quarantines the whole connector
    in the transaction that records the new snapshot as ``pending_review``. A tool that was only
    added quarantines nothing: it cannot be called until a person approves it. A server that does
    not answer properly degrades the connector; a fault of this host does not. No tool is called.

    ``before_admission`` lets a person test a connector that nobody admitted yet. It stays as it
    is, and no agent can use it.
    """
    source = store.connector_source(principal, connector_id, connection_id)
    connector, link = source["connector"], source["connection"]
    unadmitted = before_admission and connector["state"] in ("draft", "pending_admission")
    if not unadmitted and connector["state"] not in ("active", "degraded", "quarantined"):
        raise McpRefused("connector_not_active", f"the connector is {connector['state']}.")
    if connector["auth_mode"] != "none" and (link is None or link["state"] != "active"):
        raise McpRefused("connection_not_active", "the connector has no connection in use.")
    if link is not None and _secret_health(connector, link) != "ok":
        raise McpRefused("connection_secret_unhealthy", "the connection's secret is not healthy.")
    pinned = None if source["snapshot"] is None else _named_snapshot(source).as_dict()
    started = datetime.now(UTC).isoformat()
    try:
        answer = broker.request(
            "capture_snapshot", {**_broker_source(connector, link), "pinned": pinned}
        )
        document = answer["snapshot"]
        version = document["protocol_version"]
    except BrokerFailure as failure:
        if failure.code not in _LOCAL_FAILURES:
            store.record_handshake(principal, connector_id, _digest_key("mcp-session", key), {
                "ok": False, "error_code": failure.code, "started_at": started,
            })  # fmt: skip
        return {
            "ok": False,
            "error_code": failure.code,
            "state": store.connector_source(principal, connector_id)["connector"]["state"],
            "snapshot": None,
        }
    # The snapshot first: a drifted connector must not become active because it answered.
    snapshot = store.record_snapshot(
        principal, connector_id, _digest_key("mcp-snapshot", key), document,
        quarantine_connector=True,
    )[1]  # fmt: skip
    after = store.record_handshake(principal, connector_id, _digest_key("mcp-session", key), {
        "ok": True, "protocol_version": version, "started_at": started,
    })[1]  # fmt: skip
    return {"ok": True, "error_code": None, "state": after["state"], "snapshot": snapshot}


# -- the manifest beside the platform's -------------------------------------------------------


def connector_manifest(offered: Mapping[str, Any]) -> ManifestDocument:
    """The module manifest ``mcp.<slug>`` of what ``McpConnectorStore.offered_tools`` returned.

    The path of an entry names the connector and the digest of the tool's declaration, so a run
    pinned to a tool that was approved again in another form is refused. ``meta.held`` lists the
    tools that are left out because the registry offers no agent a tool named for approving."""
    from tessera_mcp_broker.naming import module_id

    connector, snapshot = offered["connector"], offered["snapshot"]
    declared = {tool["upstream_name"]: tool for tool in json.loads(snapshot["tools_json"])}
    tools, descriptions, held = [], {}, []
    for policy in offered["policies"]:
        tool = declared[policy["upstream_name"]]
        name = policy["exposed_name"]
        if policy["tool_sha256"] != tool["tool_sha256"] or "approve" in name:
            held.append(name)
            continue
        descriptions[name] = tool["description"]
        tools.append({
            "name": name,
            "method": "LOCAL",
            "path": f"/mcp-connectors/{connector['connector_id']}/tools/{tool['tool_sha256']}",
            "permission": "propose",
            "loop_callable": True,
            "mcp_scope": rules.MCP_SCOPE,
            "input_schema": tool["input_schema"],
            # Reads as well: they go to a third party, count against a quota and bring taint.
            "mutates": True,
            "idempotent": True,
            "idempotency_key_required": True,
            "preview_commit": True,
            "refusal_codes": sorted({*REFUSAL_CODES, ARGUMENT_VALIDATION_FAILED}),
            "side_effects": f"Calls {connector['display_name']}, a third party.",
            "cost_class": policy["cost_class"],
            # A catalog connector may have personal connections, whose results are private.
            "data_class_out": "private"
            if connector["kind"] == "catalog"
            else policy["data_class_out"],
            "effect_class": "external_service",
        })  # fmt: skip
    return check_module_manifest(
        {
            "manifest_version": CURRENT_MANIFEST_VERSION,
            "module": module_id(connector["slug"]),
            "module_version": str(snapshot["seq"]),
            "meta": {
                "connector_id": connector["connector_id"],
                "snapshot_id": snapshot["snapshot_id"],
                "upstream_catalog_sha256": snapshot["upstream_catalog_sha256"],
                "descriptions": descriptions,
                "held": held,
            },
            "tools": tools,
        },
        connector=True,
    )


def mount_connector(
    registry: ToolRegistry, adapter: McpBrokerAdapter, offered: Mapping[str, Any]
) -> ManifestDocument:
    """Offer a connector's approved tools, replacing what was offered of it before. No entry of
    the platform or another module changes, and so no digest of them. Mounting grants nothing."""
    document = connector_manifest(offered)
    names = {entry.name for entry in document.tools}
    known = registry.specs()
    clash = sorted(n for n in names if n in known and known[n].entry.module != document.module)
    if clash:
        raise ManifestRefused("manifest_name_taken", f"Another module has {clash[0]}.")
    registry.withdraw_module(document.module)
    registry.register_manifest(document, handlers={name: adapter.for_tool(name) for name in names})
    return document


__all__ = [
    "ApprovalRefusal",
    "CallInProgress",
    "McpBrokerAdapter",
    "RecordedRunContext",
    "RunContext",
    "connector_manifest",
    "mount_connector",
    "sync_connector",
]
