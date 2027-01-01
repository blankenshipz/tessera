"""Who sees the private plan a holdout claim names: the instance owner only. Everyone else gets
the same claim, and the same receipt, without it. Everything is synthetic (``CardWorld``)."""

from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_attempt_ledger_api import _agent
from test_holdout_admission_exemption import card  # noqa: F401 - fixture
from test_trading_owner_visibility import _approver, _child_of, _person, _session

from tessera_control import plan_ref_visibility, research_module_commands
from tessera_control.api import create_app
from tessera_control.campaign_receipt_reader import load_receipt
from tessera_control.plan_ref_visibility import PlanRefView, visible_claims
from tessera_control.store import NotFound, canonical_digest

REFS = ("experiment_id", "plan_digest", "gate_card_digest")
TABLES = ("campaign_holdout_claims", "campaign_receipts", "experiment_definition_versions")


class World:
    def __init__(self, card):  # noqa: F811
        self.card, self.env = card, card.env
        self.campaign = card.scored()
        self.client = TestClient(create_app(self.env.state), raise_server_exceptions=False)
        name, value = (self.env.state / "owner.header").read_text().strip().split(": ", 1)
        self.root = {name: value}
        self.owner = {**self.root, "X-Tessera-Automation": "desktop-owner"}
        self.statistic = json.loads(card.claims()[0]["statistic_json"])
        self.refs = [self.statistic[key] for key in REFS]
        assert self.refs[:2] == list(card.ref)

    def agent(self, label="reader"):
        self.env._actors.pop(label, None)  # the shared world's database was restored since
        headers = _agent(self.env, ["campaign:read"], label)
        # An agent reads its own campaigns only: make this one the submitter.
        live = self.client.app.state.store.authenticate(
            headers["Authorization"].removeprefix("Bearer ")
        )
        self.env.execute(
            "UPDATE campaigns SET submitted_by_principal_id=? WHERE id=?", live["id"], self.campaign
        )
        return headers

    def reads(self, headers):
        """``{read: (answer, its claim)}`` of every route that embeds the claim."""
        found = {}
        for name, path, pick in (
            (
                "project",
                f"/projects/{self.env.project['id']}/holdout-claims",
                lambda body: body["claims"],
            ),
            (
                "stages",
                f"/campaigns/{self.campaign}/holdout",
                lambda body: [stage["claim"] for stage in body["evaluation_stages"]],
            ),
            ("campaign", f"/campaigns/{self.campaign}", lambda body: body["holdout_claims"]),
            (
                "receipt",
                f"/campaigns/{self.campaign}/receipt",
                lambda body: body["receipt"]["holdout_claims"],
            ),
        ):
            answer = self.client.get(path, headers=headers)
            assert answer.status_code == 200, answer.text
            (claim,) = pick(answer.json())
            found[name] = (answer, claim)
        return found

    def stored(self):
        return [
            [tuple(row) for row in self.env.query(f"SELECT * FROM {table} ORDER BY rowid")]  # noqa: S608
            for table in TABLES
        ]


@pytest.fixture
def world(card):  # noqa: F811
    return World(card)


def _assert_visible(world, headers):
    found = world.reads(headers)
    for answer, claim in found.values():
        assert claim["statistic"] == world.statistic
        assert "plan_ref_withheld" not in answer.text
    body = found["receipt"][0].json()
    assert canonical_digest(body["receipt"]) == body["receipt_digest"]
    assert load_receipt(body).digest_verified
    return found


def _assert_withheld(world, headers):
    found = world.reads(headers)
    for name, (answer, claim) in found.items():
        hidden = {**dict.fromkeys(REFS), "plan_ref_withheld": True}
        assert claim["statistic"] == {**world.statistic, **hidden}
        # The campaign's own submitted spec binds the plan; only its claim is filtered here.
        text = json.dumps(claim) if name == "campaign" else answer.text
        assert not [ref for ref in world.refs if ref in text], name
    body = found["receipt"][0].json()
    assert body["receipt"]["plan_ref_withheld"] is True
    receipt = load_receipt(body)  # a reduced receipt, not a tampered one
    assert receipt.is_redacted and not receipt.digest_verified
    return found


def _caller(world, who):
    return {
        "root owner": lambda: world.root,
        "owner session": lambda: _session(world.client, world.owner),
        "person": lambda: _person(world.client, world.owner),
        "agent": world.agent,
        "approver": lambda: _approver(world.env),
        "below the approver": lambda: _child_of(
            world.env, world.client.app.state.store, _approver(world.env)
        ),
    }[who]()


@pytest.mark.parametrize("who", ["root owner", "owner session"])
def test_the_owner_reads_the_plan_of_a_claim(world, who):
    _assert_visible(world, _caller(world, who))


@pytest.mark.parametrize("who", ["person", "agent", "approver", "below the approver"])
def test_nobody_else_reads_the_plan_of_a_claim(world, who):
    headers = _caller(world, who)
    before = world.stored()
    full, reduced = _assert_visible(world, world.root), _assert_withheld(world, headers)
    assert world.stored() == before
    for name in full:
        mine, theirs = full[name][1], reduced[name][1]
        assert theirs | {"statistic": None} == mine | {"statistic": None}
    mine, theirs = (found["receipt"][0].json() for found in (full, reduced))
    assert theirs["receipt_digest"] == mine["receipt_digest"]
    (bound,) = theirs["receipt"]["experiments"]
    assert bound["experiment_id"] is None and bound["content_digest"] is None
    assert bound["role"] == mine["receipt"]["experiments"][0]["role"] == "plan"


@pytest.mark.parametrize("outcome", [sqlite3.OperationalError("gone"), NotFound("gone"), 1, "yes"])
def test_a_failed_or_inexact_owner_lookup_reveals_nothing(world, monkeypatch, outcome):
    def lookup(_connection, _live):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(research_module_commands, "owner_reader", lookup)
    _assert_withheld(world, world.root)


def test_an_unreadable_plan_is_withheld_but_not_from_the_owner(world, monkeypatch):
    def unreadable(_connection, _experiment_id):
        raise ValueError("synthetic")

    person = _person(world.client, world.owner)
    monkeypatch.setattr(plan_ref_visibility, "experiment_versions", unreadable)
    _assert_withheld(world, person)
    _assert_visible(world, world.root)


def test_a_plan_without_a_module_extension_stays_visible(world, monkeypatch):
    from tessera_control import research_experiment_commands

    person = _person(world.client, world.owner)
    monkeypatch.setattr(research_experiment_commands, "_has_extension", lambda _c, _e: False)
    _assert_visible(world, person)


def test_filtering_copies_and_finds_duplicated_references():
    plan, digest, gate = "rexp_" + "a" * 32, "b" * 64, "c" * 64
    statistic = {
        "experiment_id": plan,
        "plan_digest": digest,
        "gate_card_digest": gate,
        "value": 2.0,
        "frozen_candidates": {
            "model": [{"campaign_id": "campaign_1", "digest": "d" * 64, "plan": digest}],
            "other": [f"{plan}@{digest}"],
        },
    }
    claim = {"claim_id": "c1", "statistic": statistic}
    receipt = {"holdout_claims": [claim], "experiments": [{"experiment_id": plan, "version": 1}]}
    before = copy.deepcopy(receipt)
    view = PlanRefView(None, None)  # nothing can be looked up
    shown = view.receipt(receipt)
    assert view.holdout_claim(claim) == shown["holdout_claims"][0]
    assert not [ref for ref in (plan, digest, gate) if ref in json.dumps(shown)]
    assert shown["holdout_claims"][0]["statistic"]["frozen_candidates"] == {
        "model": [{"campaign_id": "campaign_1", "digest": "d" * 64, "plan": None}],
        "other": ["[withheld]@[withheld]"],
    }
    assert shown["experiments"] == [{"experiment_id": None, "version": 1}]
    assert receipt == before
    plain = [{"claim_id": "c2"}]  # a claim without a typed statistic names no plan
    assert visible_claims(None, {}, plain) is plain
    untyped = {"holdout_claims": plain}
    assert view.receipt(untyped) is untyped


def _insert_plan(world, plan, version, content, digest):
    world.env.execute(
        "INSERT OR IGNORE INTO experiment_definitions "
        "(id, kind, title, org_id, created_at, created_by) "
        "VALUES (?, 'plan', 'Synthetic', 'org_local', 't', 'test')",
        plan,
    )
    world.env.execute(
        """INSERT INTO experiment_definition_versions
        (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
         created_at, created_by, created_org_id, decided_at, decided_by)
        VALUES (?, ?, ?, 'locked', ?, ?, ?, 't', 'test', 'org_local', 't', 'test')""",
        *("rexver_" + digest[:32], plan, version, json.dumps(content), digest, digest),
    )


def test_a_reduced_receipt_names_no_private_plan_in_any_version(world):
    private, public = {"extensions": {"trading": {}}}, {"title": "ordinary"}
    plan, other, open_plan = world.refs[0], "rexp_" + "1" * 32, "rexp_" + "2" * 32
    newer, unlisted, second, shown_digest = "a1" * 32, "a2" * 32, "a3" * 32, "a4" * 32
    _insert_plan(world, plan, 8, private, newer)
    _insert_plan(world, plan, 9, private, unlisted)
    _insert_plan(world, other, 1, private, second)
    _insert_plan(world, open_plan, 1, public, shown_digest)
    missing = ("rexp_" + "3" * 32, "a5" * 32)

    def entry(experiment_id, digest):
        return {
            "experiment_id": experiment_id,
            "content_digest": digest,
            "version": 1,
            "role": "plan",
        }

    hidden = [(plan, world.refs[1]), (plan, newer), (other, second), missing]
    receipt = {
        "holdout_claims": [{"claim_id": "c1", "statistic": world.statistic}],
        "experiments": [*(entry(*ref) for ref in hidden), entry(open_plan, shown_digest), plan],
        "note": f"{plan}@{unlisted} then {other}@{second}, {open_plan}@{shown_digest}",
    }
    before = copy.deepcopy(receipt)
    connection = sqlite3.connect(world.env.state / "tessera.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        shown = PlanRefView(connection, None).receipt(receipt)
    finally:
        connection.close()
    assert shown["experiments"] == [
        *[entry(None, None)] * 4,
        entry(open_plan, shown_digest),
        None,
    ]
    assert shown["note"] == (
        f"[withheld]@[withheld] then [withheld]@[withheld], {open_plan}@{shown_digest}"
    )
    assert receipt == before
    text = json.dumps(shown)
    assert not [ref for pair in hidden for ref in pair if ref in text]


@pytest.mark.parametrize(
    ("section", "expected"),
    [
        ({"rexp_x": 1}, None),
        ([], []),
        (
            [{"experiment_id": ["x"], "content_digest": "short", "role": "plan"}],
            [{"experiment_id": None, "content_digest": None, "role": "plan"}],
        ),
    ],
)
def test_a_malformed_experiments_section_is_not_shown(section, expected):
    claim = {"statistic": {"experiment_id": "rexp_" + "a" * 32, "plan_digest": "b" * 64}}
    receipt = {"holdout_claims": [claim], "experiments": section}
    assert PlanRefView(None, None).receipt(receipt)["experiments"] == expected


def test_the_plugin_reads_and_mcp_tools_pass_the_withheld_reference_on(world):
    from mcp_required import require_mcp

    from tessera_control.trading_plugins import GateRecordReads

    project = world.env.project["id"]
    partition = world.card.claims()[0]["partition_digest"]
    person = _person(world.client, world.owner)
    for headers, hidden in ((world.root, False), (person, True)):
        token = headers["Authorization"].removeprefix("Bearer ")
        reads = GateRecordReads(world.env.state, token)
        text = json.dumps([reads.claims(project, partition), reads.receipt(world.campaign)])
        assert [ref in text for ref in world.refs] == [not hidden] * 3

    require_mcp()
    from tessera_mcp.client import ControlClient

    agent = world.agent()
    client = object.__new__(ControlClient)
    client.config = SimpleNamespace(project_id=project)

    async def request(method, path, **options):
        answer = world.client.request(method, path, headers=agent, params=options.get("params"))
        assert answer.status_code == 200, answer.text
        return answer.json()

    client._request = request
    answers = [
        asyncio.run(client.holdout_claims(None)),
        asyncio.run(client.campaign_view(world.campaign, "holdout")),
        asyncio.run(client.campaign_receipt(world.campaign)),
    ]
    for answer in answers:
        text = json.dumps(answer)
        assert "plan_ref_withheld" in text
        assert not [ref for ref in world.refs if ref in text]
