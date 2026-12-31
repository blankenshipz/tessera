"""Trading data builds decided under an owner-signed delegation.

Two stores take part. The control database records the decision (``delegated_data_decisions``)
and the Trading plugin's data log applies it, so a decision is made in three steps:

1. **Intent.** In one control transaction: the delegation and its trading data rule, the
   involvement level, the self-approval rule, the caps and the restore hold are checked, and the
   decision is recorded as ``intended``. A proposal the rule does not cover is recorded as
   ``escalated`` instead and stays with the owner. A proposal has one such record, ever: once
   escalated, only the owner decides it.
2. **Apply.** The data log runs the build under the decision's id. It applies an id at most once,
   checks the restore hold itself, and never runs again a build that stopped part way.
3. **Settle.** What the data log shows becomes the record's ``apply_state``: ``applied`` (the
   build ran; its own status says whether it succeeded), ``unknown`` (it stopped part way),
   ``not_applied`` (the proposal was settled another way first) or ``abandoned``.

A crash between two steps leaves the record ``intended``. The same request sent again, or the
owner's ``reconcile``, then finishes it from what the data log shows. A build that never reached
the data log is checked against the delegation and the level once more; if they no longer cover it
the intent is closed in the data log first, so that no late application can follow, and the
proposal waits for the owner.

Only a proposed build can be decided here. Policy approvals and review resolutions stay with the
owner, and a kind this module does not know is refused without a record. Nothing here concerns
orders. This module knows the data log only through ``TradingDataLog``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import ValidationError

from .approval_trust import decision_provenance
from .delegated_decisions import DelegatedDecisionStore, Digest, _acting, _invalid
from .delegation_rules import (
    DELEGABLE_TRADING_KINDS,
    OWNER_ONLY_TRADING_KINDS,
    TRADING_KIND_UNKNOWN,
    evaluate_trading_data,
)
from .delegation_terms import Identifier, _Strict
from .involvement import HANDS_ON, decision_level
from .self_approval import (
    RUN_HEADER,
    RUN_ROOT_HEADER,
    agent_run,
    proposal_self_approval_code,
)
from .store import (
    LOCAL_ORG_ID,
    Conflict,
    Forbidden,
    StoreError,
    _connect,
    _parse_utc,
    canonical_digest,
    utc_now,
)
from .trading_plugins import control_state_held

_LOG = logging.getLogger(__name__)

DECIDE_SCOPE = "data:decide_delegated"
COMMAND = "run_build"
DECIDED_EVENT = "trading_data.delegated_decision"
SETTLED_EVENT = "trading_data.delegated_decision_settled"
MAX_RECONCILED = 200

ApplyState = Literal["not_reached", "running", "applied", "unknown", "not_applied", "abandoned"]
# The states that settle a record. The other two leave it ``intended``.
SETTLED = ("applied", "unknown", "not_applied", "abandoned")


class DelegatedDataDecision(_Strict):
    delegation_id: Identifier
    expected_digest: Digest


@dataclass(frozen=True)
class TradingDataFacts:
    """One proposal as the data log records it: never what a caller says about it."""

    proposal_id: str
    digest: str
    kind: str
    status: str
    proposed_by: str | None
    proposed_in: Mapping[str, Any] | None = None  # the proposing agent run, when it was one
    connectors: tuple[str, ...] = ()
    max_bytes: int | None = None
    cost_cents: int = 0
    policy_digest: str | None = None

    def rule_facts(self) -> dict[str, Any]:
        return {
            "connectors": self.connectors,
            "max_bytes": self.max_bytes,
            "cost_cents": self.cost_cents,
            "policy_digest": self.policy_digest,
        }


@dataclass(frozen=True)
class DataOutcome:
    """What the data log shows for a decision id. ``code`` and ``detail`` say why it is not
    applied; ``result`` is the build's recorded result."""

    state: ApplyState
    code: str | None = None
    detail: str | None = None
    result: dict[str, Any] = field(default_factory=dict)


class TradingDataLog(Protocol):
    """The data log's side, implemented by the plugin. ``decision`` is the recorded row plus the
    ``policy_digest`` it was judged under."""

    def facts(self, proposal_id: str) -> TradingDataFacts: ...

    def outcome(self, decision: Mapping[str, Any]) -> DataOutcome: ...

    def apply(self, decision: Mapping[str, Any]) -> DataOutcome:
        """Apply it, at most once per ``decision_id``. ``not_reached`` when it could not start."""

    def abandon(self, decision: Mapping[str, Any], reason: str) -> DataOutcome:
        """Close the id so that it can never be applied, unless it already was."""


class TradingDataRefused(Conflict):
    """The delegation does not cover this proposal: nothing ran and the owner decides."""

    code = "outside_delegation"

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = list(reasons)
        super().__init__(
            "outside_delegation: " + ", ".join(self.reasons) + "; the proposal waits for the "
            "owner (nothing was run)"
        )


def _document(row: Mapping[str, Any]) -> dict[str, Any]:
    recorded = json.loads(row["reasons"])
    return {
        "decision_id": row["decision_id"],
        "delegation_id": row["delegation_id"],
        "proposal_id": row["proposal_id"],
        "proposal_digest": row["proposal_digest"],
        "kind": row["kind"],
        "outcome": row["outcome"],
        "reasons": recorded["reasons"],
        "effective_level": row["effective_level"],
        "apply_state": row["apply_state"],
        "principal_id": row["principal_id"],
        "created_at": row["created_at"],
        "applied_at": row["applied_at"],
    }


class TradingDataDelegationStore(DelegatedDecisionStore):
    # -- who ---------------------------------------------------------------------------------

    def _require_data_decider(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot make delegated decisions.")
        if live["org_id"] != LOCAL_ORG_ID:
            raise Forbidden("Trading data belongs to the instance organization.")
        if live["role"] == "human":
            raise Forbidden(
                "A person decides a trading data proposal directly; the delegated path is for an "
                f"enrolled {DECIDE_SCOPE} caller."
            )
        self._scope(connection, live, DECIDE_SCOPE)

    def _require_reconciler(self, connection, live) -> None:
        self._require_human_signer(connection, live)
        if live["org_id"] != LOCAL_ORG_ID:
            raise Forbidden("Trading data belongs to the instance organization.")

    def _check(self, principal, require) -> dict[str, Any]:
        """The live caller, before anything is read from the data log."""
        connection = _connect(self.database_path)
        try:
            live = self._actor(connection, principal)
            require(connection, live)
            return live
        finally:
            connection.close()

    # -- decide ------------------------------------------------------------------------------

    def decide(
        self,
        principal: dict[str, Any],
        proposal_id: str,
        key: str,
        payload: Mapping[str, Any],
        *,
        log: TradingDataLog,
        run: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Decide one proposal under a delegation and run it. ``run``: the caller's run identity
        from its headers (``self_approval``)."""
        try:
            body = DelegatedDataDecision.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None
        self._check(principal, self._require_data_decider)
        facts = log.facts(proposal_id)
        recorded, fresh = self._intend(principal, key, body, facts, run)
        if recorded["outcome"] == "escalated":
            raise TradingDataRefused(recorded["reasons"])
        outcome = self._finish(principal, recorded, facts, log, fresh=fresh)
        return self._answer(recorded, outcome)

    def _intend(self, principal, key, body, facts, run) -> tuple[dict[str, Any], bool]:
        """The decision's record, and whether this call made it."""
        made: list[str] = []

        def command(connection, live):
            self._require_data_decider(connection, live)
            delegation = self._visible(connection, live, body.delegation_id)
            if facts.digest != body.expected_digest:
                raise Conflict("proposal_digest_stale: expected_digest does not match")
            row = connection.execute(
                "SELECT * FROM delegated_data_decisions WHERE org_id=? AND proposal_id=? "
                "AND proposal_digest=?",
                (live["org_id"], facts.proposal_id, facts.digest),
            ).fetchone()
            if row is not None:
                if (row["delegation_id"], row["principal_id"]) != (delegation["id"], live["id"]):
                    raise Conflict(
                        "already_decided: another delegated request already named this proposal; "
                        "it is finished by its own caller or by the owner"
                    )
                return 200, _document(row)
            if facts.kind not in DELEGABLE_TRADING_KINDS | OWNER_ONLY_TRADING_KINDS:
                # Not a question for the owner either: nobody can approve what is not known.
                raise Conflict(f"{TRADING_KIND_UNKNOWN}: no decision exists for this kind")
            if facts.status != "proposed":
                raise Conflict(f"proposal_not_pending: the proposal is {facts.status}")
            row = self._record(connection, live, delegation, facts, run)
            made.append(row["decision_id"])
            return 200, _document(row)

        path = f"/trading-data/proposals/{facts.proposal_id}/delegated-decision"
        digest = canonical_digest({"proposal_id": facts.proposal_id, **body.model_dump()})
        _, recorded = self._mutate(principal, key, "POST", path, digest, command)
        return recorded, bool(made)

    def _record(self, connection, live, delegation, facts, run) -> dict[str, Any]:
        """Evaluate and insert the one record of this proposal (caller's transaction)."""
        principals = (facts.proposed_by, live["id"])
        now = utc_now()
        evaluation = evaluate_trading_data(
            connection,
            delegation,
            facts.kind,
            facts.rule_facts(),
            now=_parse_utc(now),
            principals=principals,
        )
        reasons = list(evaluation.reasons)
        code = proposal_self_approval_code(facts.proposed_by, facts.proposed_in, live, run)
        if code is not None:
            reasons.append(code)
        try:
            level = decision_level(connection, live["org_id"], delegation["project_id"], principals)
        except sqlite3.Error:  # the evaluation has already refused it as unknown
            level = HANDS_ON
        approved = not reasons
        row = {
            "decision_id": "ddata_" + uuid.uuid4().hex,
            "org_id": live["org_id"],
            "project_id": delegation["project_id"],
            "delegation_id": delegation["id"],
            "proposal_id": facts.proposal_id,
            "proposal_digest": facts.digest,
            "command": COMMAND,
            "kind": facts.kind,
            "request_digest": canonical_digest(
                {
                    "command": COMMAND,
                    "delegation_id": delegation["id"],
                    "facts": {**facts.rule_facts(), "connectors": list(facts.connectors)},
                    "proposal_digest": facts.digest,
                    "proposal_id": facts.proposal_id,
                }
            ),
            "terms_digest": delegation["terms_digest"],
            "effective_level": level,
            "outcome": "approved" if approved else "escalated",
            # The declared cost is kept beside the reasons: the delegation's ceiling sums it.
            "reasons": json.dumps(
                {"cost_cents": facts.cost_cents if approved else 0, "reasons": reasons},
                separators=(",", ":"),
                sort_keys=True,
            ),
            "apply_state": "intended" if approved else "not_applied",
            "principal_id": live["id"],
            "run_id": (run or {}).get("run_id"),
            "created_at": now,
            "applied_at": None,
        }
        connection.execute(
            f"INSERT INTO delegated_data_decisions ({', '.join(row)}) "
            f"VALUES ({', '.join(f':{name}' for name in row)})",
            row,
        )
        acting = _acting(live, delegation) if approved else live
        self._event(
            connection,
            acting,
            delegation["project_id"],
            None,
            DECIDED_EVENT,
            1,
            {
                "decision_id": row["decision_id"],
                "delegation_id": delegation["id"],
                "proposal_id": facts.proposal_id,
                "proposal_digest": facts.digest,
                "kind": facts.kind,
                "outcome": row["outcome"],
                "reasons": reasons,
                "effective_level": level,
                **decision_provenance(acting),
            },
        )
        return row

    # -- apply and settle --------------------------------------------------------------------

    def _finish(self, principal, recorded, facts, log, *, fresh: bool) -> DataOutcome:
        """Apply an approved record that has not been applied, and settle it from what the data
        log then shows. A record that is not ``fresh`` was left by an earlier call. One that is
        already settled is never applied again, even when the data log no longer shows it."""
        decision = {**recorded, "policy_digest": facts.policy_digest}
        outcome = log.outcome(decision)
        if outcome.state == "not_reached":
            settled = self._apply_state(recorded["decision_id"])
            if settled != "intended":
                return DataOutcome(
                    "not_reached",
                    "outcome_unknown",
                    f"the decision is recorded as {settled} but the data log does not show it, as "
                    "after a restore of the data log alone; nothing was run",
                )
            reasons = [] if fresh else self._still_covered(recorded, facts)
            if reasons:
                outcome = log.abandon(decision, ",".join(reasons))
            else:
                outcome = log.apply(decision)
        if outcome.state in SETTLED:
            self._settle(principal, recorded["decision_id"], outcome)
        return outcome

    def _apply_state(self, decision_id: str) -> str:
        """The record as it is now; an idempotent answer may carry an older one."""
        connection = _connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT apply_state FROM delegated_data_decisions WHERE decision_id=?",
                (decision_id,),
            ).fetchone()
        finally:
            connection.close()
        return "missing" if row is None else row["apply_state"]

    def _still_covered(self, recorded, facts) -> list[str]:
        """Why an intent left by an interrupted call may no longer be applied."""
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN")
            delegation = connection.execute(
                "SELECT * FROM approval_delegations WHERE id=?", (recorded["delegation_id"],)
            ).fetchone()
            return list(
                evaluate_trading_data(
                    connection,
                    delegation,
                    facts.kind,
                    facts.rule_facts(),
                    now=_parse_utc(utc_now()),
                    principals=(facts.proposed_by, recorded["principal_id"]),
                    recorded=True,
                ).reasons
            )
        finally:
            connection.close()

    def _settle(self, principal, decision_id: str, outcome: DataOutcome) -> None:
        """Record the outcome once; a record that is already settled is left as it is."""

        def command(connection, live):
            row = connection.execute(
                "SELECT * FROM delegated_data_decisions WHERE decision_id=? AND org_id=?",
                (decision_id, live["org_id"]),
            ).fetchone()
            if row["apply_state"] != "intended":
                return 200, {"apply_state": row["apply_state"]}
            connection.execute(
                "UPDATE delegated_data_decisions SET apply_state=?, applied_at=? "
                "WHERE decision_id=?",
                (outcome.state, utc_now() if outcome.state == "applied" else None, decision_id),
            )
            self._event(
                connection,
                live,
                row["project_id"],
                None,
                SETTLED_EVENT,
                2,
                {
                    "decision_id": decision_id,
                    "delegation_id": row["delegation_id"],
                    "proposal_id": row["proposal_id"],
                    "apply_state": outcome.state,
                    "code": outcome.code,
                },
            )
            return 200, {"apply_state": outcome.state}

        path = f"/trading-data/delegated-decisions/{decision_id}/settle"
        digest = canonical_digest({"decision_id": decision_id, "apply_state": outcome.state})
        self._mutate(principal, "settle-" + uuid.uuid4().hex, "POST", path, digest, command)

    @staticmethod
    def _answer(recorded, outcome: DataOutcome) -> dict[str, Any]:
        if outcome.state == "applied":
            names = ("decision_id", "delegation_id", "proposal_id", "effective_level")
            return {
                **{name: recorded[name] for name in names},
                "apply_state": "applied",
                "result": outcome.result,
            }
        code = {
            "running": "build_in_progress",
            "unknown": "outcome_unknown",
            "not_applied": "not_applied",
            "abandoned": "not_applied",
        }.get(outcome.state) or outcome.code
        raise Conflict(f"{code}: {outcome.detail or 'the build could not be started'}")

    # -- reconcile ---------------------------------------------------------------------------

    def reconcile(self, principal: dict[str, Any], *, log: TradingDataLog) -> dict[str, Any]:
        """The owner finishes every decision an interrupted call left ``intended``, oldest first,
        and gets a report of each. One that cannot be settled now stays and says why."""
        live = self._check(principal, self._require_reconciler)
        if control_state_held(self.database_path):
            raise Forbidden("Control state is held after restore; mutations are disabled.")
        connection = _connect(self.database_path)
        try:
            rows = [
                _document(row)
                for row in connection.execute(
                    "SELECT * FROM delegated_data_decisions WHERE org_id=? "
                    "AND apply_state='intended' ORDER BY created_at, decision_id LIMIT ?",
                    (live["org_id"], MAX_RECONCILED),
                )
            ]
        finally:
            connection.close()
        reports = []
        for recorded in rows:
            try:
                facts = log.facts(recorded["proposal_id"])
                outcome = self._finish(principal, recorded, facts, log, fresh=False)
            except StoreError as error:
                outcome = DataOutcome("not_reached", "refused", str(error))
            except Exception as error:  # noqa: BLE001 - one bad record must not hide the others
                _LOG.warning(
                    "Decision %s was not reconciled.", recorded["decision_id"], exc_info=True
                )
                outcome = DataOutcome("not_reached", "error", type(error).__name__)
            settled = outcome.state in SETTLED
            reports.append(
                {
                    "decision_id": recorded["decision_id"],
                    "proposal_id": recorded["proposal_id"],
                    "apply_state": outcome.state if settled else "intended",
                    "code": "build_in_progress" if outcome.state == "running" else outcome.code,
                    "detail": outcome.detail,
                    "result": outcome.result,
                }
            )
        return {"decisions": reports}


__all__ = [
    "DECIDE_SCOPE",
    "RUN_HEADER",
    "RUN_ROOT_HEADER",
    "DataOutcome",
    "DelegatedDataDecision",
    "TradingDataDelegationStore",
    "TradingDataFacts",
    "TradingDataLog",
    "TradingDataRefused",
    "agent_run",
]
