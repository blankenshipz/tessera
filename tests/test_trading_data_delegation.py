"""Trading data builds decided under an owner-signed rule: what it covers, and crashes between
the control database and the security master's own log.

Synthetic data only: the vendor library is written to ``tmp_path`` and nothing touches the
network. The real app, stores and plugin routes are used. A vendor fetch adds one line to a record
file, so the number of builds that ran is counted, not inferred.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from pydantic import ValidationError
from secmaster_fixture import VENDOR_AT, Clock, write_library
from tessera_trading_securitymaster import (
    EDGAR_CONNECTOR_ID,
    VENDOR_CONNECTOR_ID,
    SecmasterService,
    VendorLifecycleConnector,
    restore_hold_active,
)
from tessera_trading_securitymaster import service as service_module
from tessera_trading_securitymaster._scope import REVIEW_CONNECTOR_ID
from tessera_trading_securitymaster.api import PREFIX, build_router
from tessera_trading_securitymaster.delegated import DelegatedDataLog
from tessera_trading_securitymaster.policy import DEFAULT_POLICY
from test_approval_delegations import later, terms
from test_involvement_levels import set_level

from tessera_control import research_modules
from tessera_control.api import create_app
from tessera_control.approval_delegations import ApprovalDelegationCommands
from tessera_control.connector_kit import ConnectorLimits
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.delegation_guidance import known_codes
from tessera_control.delegation_rules import evaluate_trading_data_rule
from tessera_control.delegation_terms import DelegationTerms, TradingDataRule
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.research_data_config import write_private
from tessera_control.store import Conflict, Forbidden, canonical_digest
from tessera_control.trading_data_delegation import (
    DECIDE_SCOPE,
    TradingDataDelegationStore,
    TradingDataFacts,
    TradingDataRefused,
)

MB = 1_000_000


def rule(**over):
    return {
        "kinds": ["build"],
        "connectors": [VENDOR_CONNECTOR_ID],
        "max_bytes": MB,
        "max_cost_cents": 0,
        "policy_digests": [DEFAULT_POLICY.digest],
    } | over


class Crash(BaseException):
    """The process dying: nothing between here and the test may handle it."""


class CountingVendor(VendorLifecycleConnector):
    def __init__(self, library, record, during):
        super().__init__(local_root=library)
        self._record, self._during = record, during

    def fetch(self, request, context):
        with self._record.open("a") as handle:
            handle.write("fetch\n")
        self._during()
        yield from super().fetch(request, context)


class World:
    def __init__(self, tmp_path: Path):
        self.env = Env(tmp_path)
        self.project = self.env.project["id"]
        self.data, self.library = tmp_path / "data", tmp_path / "library"
        self.record = tmp_path / "fetches"
        write_library(self.library)
        self.during = lambda: None
        self.owner = self.env.human("person")
        self.proposer = self.env.agent(["data:propose", "data:read"], "proposer")
        self.decider = self.env.agent([DECIDE_SCOPE, "data:read"], "decider")
        self.service = SecmasterService(
            LocalDatedDataStorage(self.data),
            settings=lambda _cid: {},
            clock=Clock(VENDOR_AT),
            connector_factory=self.connector,
            restore_hold=lambda: restore_hold_active(self.env.state / "tessera.sqlite3"),
        )
        self.log = DelegatedDataLog(self.service)
        self.control = TradingDataDelegationStore(self.env.state)

    def connector(self, _cid, _settings):
        return CountingVendor(self.library, self.record, lambda: self.during())

    def sign(self, signed=None, **over):
        """A delegation; ``signed=False`` leaves the trading data rule out."""
        body = terms(**over)
        if signed is not False:
            body["trading_data_rule"] = signed or rule()
        payload = {"terms": body, "expires_at": later()}
        _, made = ApprovalDelegationCommands(self.env.state).create_approval_delegation(
            self.owner, self.project, secrets.token_hex(8), canonical_digest(payload), payload
        )
        return made

    def propose(self, kind="build", body=None, by=None, **over):
        body = body or {"vendor": {}, "max_bytes": MB}
        return self.service.propose(kind, body, by=by or self.proposer["id"], **over)

    def decide(self, proposal, delegation, *, key=None, run=None, actor=None):
        body = {"delegation_id": delegation["id"], "expected_digest": proposal["digest"]}
        return self.control.decide(
            actor or self.decider,
            proposal["id"],
            key or secrets.token_hex(8),
            body,
            log=self.log,
            run=run,
        )

    def escalated(self, proposal, delegation, **over):
        with pytest.raises(TradingDataRefused) as refused:
            self.decide(proposal, delegation, **over)
        (row,) = self.rows(proposal)
        assert (row["outcome"], row["apply_state"]) == ("escalated", "not_applied")
        assert json.loads(row["reasons"])["reasons"] == refused.value.reasons
        assert set(refused.value.reasons) <= set(known_codes())
        assert self.fetches() == 0
        assert self.service.proposal(proposal["id"])["status"] == "proposed"
        return refused.value.reasons

    def reconcile(self):
        return self.control.reconcile(self.owner, log=self.log)["decisions"]

    def rows(self, proposal=None):
        rows = self.env.query("SELECT * FROM delegated_data_decisions ORDER BY rowid")
        return [dict(r) for r in rows if proposal is None or r["proposal_id"] == proposal["id"]]

    def fetches(self):
        return len(self.record.read_text().splitlines()) if self.record.exists() else 0

    def journal(self, event):
        path = self.data / "custody" / REVIEW_CONNECTOR_ID / "proposals.jsonl"
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        return [line for line in lines if line["event"] == event]

    def hold(self, state="held_restore"):
        self.env.execute("UPDATE control_recovery SET state=? WHERE singleton=1", state)

    def applied_once(self, proposal):
        (row,) = self.rows(proposal)
        assert (row["outcome"], row["apply_state"]) == ("approved", "applied")
        (claim,), (decided,) = self.journal("build_claimed"), self.journal("decided")
        assert claim["decision_id"] == decided["decision_id"] == row["decision_id"]
        assert self.fetches() == 1
        assert self.service.proposal(proposal["id"])["status"] == "succeeded"


@pytest.fixture(autouse=True)
def _trading_on(monkeypatch):
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


# -- inside the rule --------------------------------------------------------------------------


def test_a_covered_build_is_applied_once_and_a_retry_changes_nothing(w):
    delegation, proposal = w.sign(), w.propose()
    first = w.decide(proposal, delegation, key="k")
    assert (first["apply_state"], first["result"]["status"]) == ("applied", "succeeded")
    assert first["effective_level"] == "escalation"
    assert w.decide(proposal, delegation, key="k") == first  # the same request
    assert w.decide(proposal, delegation, key="other") == first  # and under a new key
    w.applied_once(proposal)
    stored = w.service.proposal(proposal["id"])
    assert (stored["decided_by"], stored["delegation_id"]) == (w.decider["id"], delegation["id"])
    events = [e["payload"] for e in w.env.events("trading_data.delegated_decision")]
    assert [(e["outcome"], e["decision_class"]) for e in events] == [
        ("approved", "owner_delegated")
    ]
    assert len(w.env.events("trading_data.delegated_decision_settled")) == 1
    assert w.reconcile() == []
    listed = ApprovalDelegationCommands(w.env.state).get_approval_delegation(
        w.owner, delegation["id"]
    )
    assert [d["apply_state"] for d in listed["data_decisions"]] == ["applied"]
    assert listed["usage"]["approvals"] == 1
    assert LATEST_SCHEMA_VERSION >= 104


def test_a_build_over_its_declared_bytes_stops_and_is_recorded_as_failed(w):
    delegation, proposal = w.sign(), w.propose(body={"vendor": {}, "max_bytes": 10})
    decided = w.decide(proposal, delegation)
    assert decided["result"]["status"] == "failed"
    assert decided["result"]["logs"][VENDOR_CONNECTOR_ID] == "halted"
    assert len(w.service.storage.log(VENDOR_CONNECTOR_ID)) == 0
    assert w.service.proposal(proposal["id"])["status"] == "failed"


# -- outside the rule -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("signed", "body", "reason"),
    [
        (False, None, "no_trading_data_rule"),
        ({"connectors": [EDGAR_CONNECTOR_ID]}, None, "trading_data_connector_not_allowed"),
        (
            {},
            {"vendor": {}, "edgar": {"ciks": [1]}, "max_bytes": MB},
            "trading_data_connector_not_allowed",
        ),
        ({}, {"vendor": {}, "max_bytes": MB + 1}, "trading_data_bytes_exceeded"),
        ({}, {"vendor": {}}, "trading_data_bytes_undeclared"),
        ({"policy_digests": ["0" * 64]}, None, "trading_data_policy_not_allowed"),
    ],
)
def test_a_build_outside_the_rule_waits_for_the_owner(w, signed, body, reason):
    delegation = w.sign(signed if signed is False else rule(**signed))
    proposal = w.propose(body=body)
    assert w.escalated(proposal, delegation) == [reason]
    # Asking again, under a wider rule too, changes nothing: it is the owner's now.
    assert w.escalated(proposal, delegation) == [reason]
    with pytest.raises(Conflict, match="already_decided"):
        w.decide(proposal, w.sign(rule(connectors=[VENDOR_CONNECTOR_ID, EDGAR_CONNECTOR_ID])))
    ran = w.service.run_build({}, by="owner", proposal=(proposal["id"], proposal["digest"]))
    assert ran["status"] in ("succeeded", "failed")


def test_cost_is_limited_per_build_and_counts_toward_the_delegation(w, monkeypatch):
    class Paid(VendorLifecycleConnector):
        limits = ConnectorLimits(cost_cents_per_run=6)

    monkeypatch.setitem(service_module.SOURCE_CLASSES, VENDOR_CONNECTOR_ID, Paid)
    assert w.escalated(w.propose(), w.sign(rule(max_cost_cents=5))) == [
        "trading_data_cost_exceeded"
    ]
    paid = w.sign(rule(max_cost_cents=6), budget_ceiling_cents=10, per_run_cap_cents=10)
    assert w.decide(w.propose(), paid)["apply_state"] == "applied"
    with pytest.raises(TradingDataRefused) as refused:
        w.decide(w.propose(), paid)
    assert refused.value.reasons == ["ceiling_exceeded"]
    once = w.sign(rule(max_cost_cents=6), max_approvals=1)
    w.decide(w.propose(), once)
    with pytest.raises(TradingDataRefused) as refused:
        w.decide(w.propose(), once)
    assert "max_approvals_reached" in refused.value.reasons


@pytest.mark.parametrize("kind", ["live_order", "place_order", "execution", "", "Build"])
def test_an_unknown_or_order_kind_is_refused_and_never_defaulted(w, kind):
    delegation = w.sign()
    with pytest.raises(ValidationError):
        TradingDataRule.model_validate(rule(kinds=[kind]))
    signed = DelegationTerms.model_validate(terms(trading_data_rule=rule()))
    assert evaluate_trading_data_rule(signed, kind) == ["trading_data_kind_unknown"]
    with pytest.raises(service_module.SecmasterError, match="proposal_invalid"):
        w.propose(kind)

    class Unknown(DelegatedDataLog):
        def facts(self, proposal_id):
            return TradingDataFacts(proposal_id, "a" * 64, kind, "proposed", w.proposer["id"])

        def apply(self, decision):
            raise AssertionError("an unknown kind was applied")

    w.log = Unknown(w.service)
    with pytest.raises(Conflict, match="trading_data_kind_unknown"):
        w.decide({"id": "smp_" + "0" * 32, "digest": "a" * 64}, delegation)
    assert w.rows() == [] and w.fetches() == 0


# -- what always stays with the owner -----------------------------------------------------------


@pytest.mark.parametrize("level", [None, "escalation", "autonomous"])
def test_policies_and_resolutions_stay_with_the_owner_at_every_level(w, level):
    for kind in ("policy", "resolution"):
        with pytest.raises(ValidationError):
            TradingDataRule.model_validate(rule(kinds=[kind]))
        with pytest.raises(ValidationError):
            TradingDataRule.model_validate(rule(kinds=["build", kind]))
    delegation = w.sign()
    if level is not None:
        set_level(w.env.state, w.owner, w.project, level)
    policy = w.propose("policy", {"policy_id": "choice", "performance_return": -0.5})
    values = {"item_id": "rv_" + "0" * 16, "values": {"reason": "voluntary"}}
    for proposal in (policy, w.propose("resolution", values)):
        assert w.escalated(proposal, delegation) == ["trading_data_kind_owner_only"]
    assert w.service.approved_policies() == []


def test_hands_on_escalates_and_autonomous_grants_nothing_more(w):
    delegation = w.sign()
    set_level(w.env.state, w.owner, w.project, "hands_on")
    held = w.propose()
    assert w.escalated(held, delegation) == ["involvement_hands_on"]
    assert w.rows(held)[0]["effective_level"] == "hands_on"
    set_level(w.env.state, w.owner, w.project, "autonomous")
    wide = w.propose(body={"vendor": {}, "max_bytes": MB + 1})
    assert w.escalated(wide, delegation) == ["trading_data_bytes_exceeded"]
    assert w.decide(w.propose(), delegation)["effective_level"] == "autonomous"


def test_an_agent_setting_of_the_proposer_or_the_decider_applies(w):
    delegation = w.sign()
    set_level(w.env.state, w.owner, w.project, "autonomous")
    set_level(w.env.state, w.owner, w.project, "hands_on", "agent", "unnamed")
    assert w.escalated(w.propose(), delegation) == ["involvement_hands_on"]


def test_a_revoked_delegation_covers_nothing(w):
    delegation, proposal = w.sign(), w.propose()
    revoke(w, delegation)
    assert "delegation_revoked" in w.escalated(proposal, delegation)


def revoke(w, delegation):
    body = {"expected_revision": 1}
    ApprovalDelegationCommands(w.env.state).revoke_approval_delegation(
        w.owner, delegation["id"], secrets.token_hex(8), canonical_digest(body), body
    )


# -- self-approval ------------------------------------------------------------------------------


def test_no_agent_decides_what_it_or_its_run_tree_proposed(w):
    delegation = w.sign()
    assert w.escalated(w.propose(by=w.decider["id"]), delegation) == ["self_approval"]
    tree = {"run_id": "run-1", "root_run_id": "root"}

    def proposed(run=tree):
        return w.propose(agent_run=run)

    same = {"run_id": "run-2", "root_run_id": "root"}
    assert w.escalated(proposed(), delegation, run=same) == ["self_approval"]
    unknown = ["self_approval_undeterminable"]
    assert w.escalated(proposed(), delegation) == unknown
    assert w.escalated(proposed({"invalid": "x"}), delegation, run=same) == unknown
    other = {"run_id": "run-3", "root_run_id": "other"}
    assert w.decide(proposed(), delegation, run=other)["apply_state"] == "applied"


# -- crashes ------------------------------------------------------------------------------------


def crash(*_args, **_kwargs):
    raise Crash


def interrupted(w, monkeypatch, target, name, **over):
    """A decision whose process dies when it calls ``target.name``."""
    delegation, proposal = w.sign(), w.propose()
    with monkeypatch.context() as patch:
        patch.setattr(target, name, crash)
        with pytest.raises(Crash):
            w.decide(proposal, delegation, key="first", **over)
    assert w.rows(proposal)[0]["apply_state"] == "intended"
    return delegation, proposal


@pytest.mark.parametrize("finish", ["reconcile", "same_key", "new_key"])
@pytest.mark.parametrize("where", ["before_apply", "before_settle"])
def test_a_crash_between_the_stores_ends_in_exactly_one_decision(w, monkeypatch, where, finish):
    target, name = (w.log, "apply") if where == "before_apply" else (w.control, "_settle")
    delegation, proposal = interrupted(w, monkeypatch, target, name)
    assert w.fetches() == (0 if where == "before_apply" else 1)
    if finish == "reconcile":
        (report,) = w.reconcile()
        assert (report["proposal_id"], report["apply_state"]) == (proposal["id"], "applied")
    else:
        key = "first" if finish == "same_key" else "second"
        assert w.decide(proposal, delegation, key=key)["apply_state"] == "applied"
    w.applied_once(proposal)
    assert w.reconcile() == []
    w.decide(proposal, delegation, key="again")
    w.applied_once(proposal)


def test_a_build_that_died_part_way_is_reported_and_not_run_again(w, monkeypatch):
    delegation, proposal = w.sign(), w.propose()
    w.during = crash
    monkeypatch.setattr(w.service, "_record_unknown", crash)  # it dies without a word
    with pytest.raises(Crash):
        w.decide(proposal, delegation)
    monkeypatch.undo()
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))
    w.during = lambda: None
    (report,) = w.reconcile()
    assert (report["apply_state"], report["code"]) == ("unknown", "outcome_unknown")
    with pytest.raises(Conflict, match="outcome_unknown"):
        w.decide(proposal, delegation)
    assert w.reconcile() == [] and w.fetches() == 1
    assert w.service.proposal(proposal["id"])["status"] == "outcome_unknown"


@pytest.mark.parametrize("key", ["first", "second"])
def test_a_settled_decision_the_data_log_lost_is_reported_and_not_run_again(w, key):
    """The data log alone was put back to before the build; control still has it as applied."""
    delegation, proposal = w.sign(), w.propose()
    journal = w.data / "custody" / REVIEW_CONNECTOR_ID / "proposals.jsonl"
    before = journal.read_bytes()
    w.decide(proposal, delegation, key="first")
    journal.write_bytes(before)
    assert w.service.proposal(proposal["id"])["status"] == "proposed"
    with pytest.raises(Conflict, match="outcome_unknown: .*recorded as applied"):
        w.decide(proposal, delegation, key=key)
    assert w.fetches() == 1 and w.rows(proposal)[0]["apply_state"] == "applied"
    assert w.reconcile() == []


@pytest.mark.parametrize("change", ["revoked", "hands_on"])
def test_an_unapplied_intent_that_is_no_longer_covered_is_closed_for_good(w, monkeypatch, change):
    delegation, proposal = interrupted(w, monkeypatch, w.log, "apply")
    if change == "revoked":
        revoke(w, delegation)
    else:
        set_level(w.env.state, w.owner, w.project, "hands_on")
    (report,) = w.reconcile()
    assert report["apply_state"] == "abandoned"
    # The first process may still be alive and arrive late: the data log refuses it.
    row = w.rows(proposal)[0] | {"policy_digest": DEFAULT_POLICY.digest}
    assert w.log.apply(row).state == "abandoned"
    assert w.fetches() == 0 and w.service.proposal(proposal["id"])["status"] == "proposed"


def test_a_used_up_count_does_not_close_the_intent_it_was_spent_on(w, monkeypatch):
    delegation, proposal = w.sign(max_approvals=1), w.propose()
    with monkeypatch.context() as patch:
        patch.setattr(w.log, "apply", crash)
        with pytest.raises(Crash):
            w.decide(proposal, delegation)
    assert [r["apply_state"] for r in w.reconcile()] == ["applied"]
    w.applied_once(proposal)


def test_the_owner_settling_the_proposal_first_wins(w, monkeypatch):
    _, proposal = interrupted(w, monkeypatch, w.log, "apply")
    w.service.reject(proposal["id"], proposal["digest"], by="owner")
    (report,) = w.reconcile()
    assert (report["apply_state"], report["code"]) == ("not_applied", "proposal_not_pending")
    assert w.fetches() == 0


def test_a_policy_approved_after_the_intent_stops_the_build(w, monkeypatch):
    delegation, proposal = w.sign(), w.propose()
    judged = w.log.facts

    def then_approved(proposal_id):
        facts = judged(proposal_id)
        content = {"policy_id": "newer", "performance_return": -0.5}
        w.service.approve_policy(by="owner", content=content)
        return facts

    monkeypatch.setattr(w.log, "facts", then_approved)
    with pytest.raises(Conflict, match="not_applied.*delegated_policy_changed"):
        w.decide(proposal, delegation)
    assert w.rows(proposal)[0]["apply_state"] == "abandoned" and w.fetches() == 0


def test_a_running_build_is_left_alone(w):
    delegation, proposal = w.sign(), w.propose()
    seen = []

    def meanwhile():
        seen.extend(w.reconcile())
        with pytest.raises(Conflict, match="build_in_progress"):
            w.decide(proposal, delegation)

    w.during = meanwhile
    assert w.decide(proposal, delegation)["apply_state"] == "applied"
    assert [(r["apply_state"], r["code"]) for r in seen] == [("intended", "build_in_progress")]
    w.applied_once(proposal)


# -- restore hold -------------------------------------------------------------------------------


def test_a_restore_hold_refuses_the_decision_and_the_reconciler(w, monkeypatch):
    delegation, waiting = w.sign(), w.propose()
    w.hold()
    with pytest.raises(Forbidden, match="held after restore"):
        w.decide(waiting, delegation)
    assert w.rows() == [] and w.fetches() == 0
    w.hold("active")

    # A hold that starts between the two stores: the data log refuses, and the intent waits.
    apply = w.log.apply
    monkeypatch.setattr(w.log, "apply", lambda decision: (w.hold(), apply(decision))[1])
    with pytest.raises(Conflict, match="restore_hold"):
        w.decide(waiting, delegation)
    with pytest.raises(Forbidden, match="held after restore"):
        w.reconcile()
    assert w.rows(waiting)[0]["apply_state"] == "intended" and w.fetches() == 0
    monkeypatch.setattr(w.log, "apply", apply)
    w.hold("active")
    assert [r["apply_state"] for r in w.reconcile()] == ["applied"]
    w.applied_once(waiting)


# -- who may ask, and the routes ----------------------------------------------------------------


def test_only_the_scope_decides_and_only_the_owner_reconciles(w):
    delegation, proposal = w.sign(), w.propose()
    campaigns = w.env.agent(["campaign:decide_delegated"], "campaigns")
    for actor in (w.proposer, campaigns, w.owner):
        with pytest.raises(Forbidden):
            w.decide(proposal, delegation, actor=actor)
    with pytest.raises(Forbidden):
        w.control.reconcile(w.decider, log=w.log)
    with pytest.raises(Conflict, match="proposal_digest_stale"):
        w.decide(proposal | {"digest": "0" * 64}, delegation)
    assert w.rows() == [] and w.fetches() == 0


def test_the_rule_is_absent_from_older_terms_and_within_the_run_cap():
    assert "trading_data_rule" not in DelegationTerms.model_validate(terms()).model_dump()
    with pytest.raises(ValidationError, match="per_run_cap_cents"):
        DelegationTerms.model_validate(terms(trading_data_rule=rule(max_cost_cents=21)))


def test_the_routes_decide_escalate_and_reconcile(w, monkeypatch):
    config = {
        "data_root": str(w.data),
        "connectors": {VENDOR_CONNECTOR_ID: {"settings": {}}},
    }
    write_private(w.env.state / "research-data.json", json.dumps(config))
    monkeypatch.setattr(service_module, "_default_factory", w.connector)
    app = create_app(w.env.state)
    if not any(getattr(r, "path", "").startswith(PREFIX) for r in app.routes):
        app.include_router(build_router())
    client = TestClient(app, raise_server_exceptions=False)

    def post(who, path, body=None, **headers):
        head = {
            "Authorization": f"Bearer synthetic-{who}-token-" + "x" * 30,
            "Idempotency-Key": secrets.token_hex(8),
            **headers,
        }
        if who != "person":
            head["X-Agent-Destination"] = "planner.local"
        return client.post(PREFIX + path, json=body, headers=head)

    delegation = w.sign()
    run = {"X-Tessera-Agent-Run": "a", "X-Tessera-Agent-Run-Root": "root"}

    def proposed(**body):
        made = post("proposer", "/builds", {"vendor": {}, **body}, **run)
        assert made.status_code == 201, made.text
        return made.json()

    def decide(proposal, who="decider", root="other"):
        body = {"delegation_id": delegation["id"], "expected_digest": proposal["digest"]}
        path = f"/proposals/{proposal['id']}/delegated-decision"
        headers = {"X-Tessera-Agent-Run": "b", "X-Tessera-Agent-Run-Root": root}
        return post(who, path, body, **headers)

    ran = decide(proposed(max_bytes=MB))
    assert ran.status_code == 200 and ran.json()["apply_state"] == "applied", ran.text
    for proposal, root, reason in (
        (proposed(), "other", "trading_data_bytes_undeclared"),
        (proposed(max_bytes=MB), "root", "self_approval"),
    ):
        refused = decide(proposal, root=root)
        assert (refused.status_code, refused.json()["code"]) == (409, "outside_delegation")
        assert reason in refused.json()["detail"]
    assert decide(proposed(max_bytes=MB), who="proposer").status_code == 403
    path = "/delegated-decisions/reconcile"
    assert post("decider", path).json()["code"] == "owner_route_denied"
    answer = post("person", path)
    assert answer.status_code == 200 and answer.json()["decisions"] == [], answer.text
