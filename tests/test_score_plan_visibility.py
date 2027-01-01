"""Who sees the private plan a gate score or gate compute names: the instance owner only. Everyone
else gets the same record without the plan's id and digest. Everything is synthetic."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import uuid

import pytest
from test_attempt_ledger_api import _agent, _post
from test_score_binding import WINNING, Bound, _clean_modules  # noqa: F401 - fixture
from test_trading_owner_visibility import _approver, _child_of, _person, _session

from tessera_control import plan_ref_visibility, research_module_commands
from tessera_control.attempt_ledger_commands import _DIGESTED
from tessera_control.plan_ref_visibility import PlanRefView
from tessera_control.score_terms import periods_digest
from tessera_control.store import Conflict, NotFound, canonical_digest

HIDDEN = {"plan_digest": None, "experiment_id": None, "plan_ref_withheld": True}


class World(Bound):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        self.receipt_outputs = [periods_digest(WINNING)]
        self.plan_id, self.digest = self.env.synthetic_config["experiment_ref"].split("@", 1)
        self.shown = {"plan_digest": self.digest, "experiment_id": self.plan_id}
        self.base = f"/attempt-programs/{self.program}"
        self.body = {"periods": WINNING, "campaign_id": self.campaign}
        self.root = {"Authorization": self.owner["Authorization"]}

    def compute(self, headers):
        return self.client.post(f"{self.base}/scores/compute", headers=headers, json=self.body)

    def record(self, headers, key):
        return _post(self.client, f"{self.base}/scores", self.body, headers, key)

    def reads(self, headers, score_id):
        """The list, the detail and the compute list, each a 200."""
        answers = [
            self.client.get(self.base + path, headers=headers)
            for path in ("/scores", f"/scores/{score_id}", "/score-computes")
        ]
        assert [answer.status_code for answer in answers] == [200, 200, 200]
        return answers

    def sql(self, statement, *args):
        with contextlib.closing(sqlite3.connect(self.env.state / "tessera.sqlite3")) as connection:
            with connection:
                return connection.execute(statement, args).fetchall()

    def stored(self):
        return [
            self.sql(f"SELECT * FROM {table} ORDER BY rowid")  # noqa: S608 - fixed names
            for table in (
                "research_attempt_program_scores",
                "research_attempt_score_computes",
                "experiment_definition_versions",
                "idempotency",
            )
        ]

    def no_plan(self, *answers):
        for answer in answers:
            assert self.plan_id not in answer.text and self.digest not in answer.text


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _assert_visible(world, headers, score_id):
    listed, detail, computes = world.reads(headers, score_id)
    assert all(score["binding"] == world.shown for score in listed.json()["scores"])
    assert detail.json()["binding"] == world.shown
    assert all(row["plan_digest"] == world.digest for row in computes.json()["computes"])
    assert "plan_ref_withheld" not in listed.text + detail.text + computes.text
    return listed, detail, computes


def _assert_withheld(world, headers, score_id):
    answers = listed, detail, computes = world.reads(headers, score_id)
    world.no_plan(*answers)
    assert listed.json()["scores"] and computes.json()["computes"]
    assert all(score["binding"] == HIDDEN for score in listed.json()["scores"])
    assert detail.json()["binding"] == HIDDEN
    for row in computes.json()["computes"]:
        assert row["plan_digest"] is None and row["plan_ref_withheld"] is True
    return answers


def test_only_the_owner_reads_the_plan_of_a_score_or_compute(world):
    assert world.compute(world.proposer).status_code == 200
    score_id = world.record(world.proposer, "g1").json()["id"]
    before = world.stored()
    session = _session(world.client, world.owner)
    full = _assert_visible(world, world.root, score_id)  # root owner, without a label
    _assert_visible(world, session, score_id)
    person, approver = _person(world.client, world.owner), _approver(world.env)
    others = {
        "person": person,
        "labelled person": person | {"X-Tessera-Automation": "desktop-owner"},
        "agent": world.proposer,
        "read-only agent": _agent(world.env, ["experiments:read"], "reader"),
        "approver": approver,
        "below the approver": _child_of(world.env, world.client.app.state.store, approver),
    }
    for headers in others.values():
        reduced = _assert_withheld(world, headers, score_id)
        # Everything but the plan reference is the owner's answer, the stored digest included.
        for mine, theirs in zip(full[0].json()["scores"], reduced[0].json()["scores"], strict=True):
            assert theirs | {"binding": None} == mine | {"binding": None}
        for mine, theirs in zip(
            full[2].json()["computes"], reduced[2].json()["computes"], strict=True
        ):
            assert theirs.pop("plan_ref_withheld") is True
            assert theirs | {"plan_digest": world.digest} == mine
    after = world.stored()
    assert after[:3] == before[:3]  # the credentials above wrote only idempotency rows
    detail = full[1].json()
    assert detail["result_digest"] == canonical_digest({name: detail[name] for name in _DIGESTED})


@pytest.mark.parametrize("who", ["root", "session", "person", "agent"])
def test_compute_create_and_replay_answers(world, who):
    headers = {
        "root": lambda: world.root,
        "session": lambda: _session(world.client, world.owner),
        "person": lambda: _person(world.client, world.owner),
        "agent": lambda: world.proposer,
    }[who]()
    expected = world.shown if who in {"root", "session"} else HIDDEN
    computed = world.compute(headers)
    created = world.record(headers, "same-key")
    stored = world.stored()
    replayed = world.record(headers, "same-key")
    assert [a.status_code for a in (computed, created, replayed)] == [200, 201, 201]
    for answer in (computed, created, replayed):
        assert answer.json()["binding"] == expected
        if expected is HIDDEN:
            world.no_plan(answer)
    assert replayed.json() == created.json() and world.stored() == stored
    # The stored score and the stored response keep the plan, whoever recorded it.
    (row,) = world.sql("SELECT result_json FROM research_attempt_program_scores")
    assert json.loads(row[0])["binding"] == world.shown
    (row,) = world.sql("SELECT response_json FROM idempotency WHERE path LIKE '%/scores'")
    assert json.loads(row[0])["binding"] == world.shown
    assert computed.json()["result_digest"] == created.json()["result_digest"]


def test_a_smoke_approver_can_neither_compute_nor_record(world):
    approver = _approver(world.env)
    for answer in (world.compute(approver), world.record(approver, "a1")):
        assert answer.status_code == 403
        world.no_plan(answer)


@pytest.mark.parametrize("outcome", [sqlite3.OperationalError("gone"), NotFound("gone"), 1, "yes"])
def test_a_failed_or_inexact_owner_lookup_reveals_nothing(world, monkeypatch, outcome):
    score_id = world.record(world.proposer, "g1").json()["id"]
    assert world.compute(world.proposer).status_code == 200

    def lookup(_connection, _live):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(research_module_commands, "owner_reader", lookup)
    _assert_withheld(world, world.root, score_id)
    computed, created = world.compute(world.root), world.record(world.root, "g2")
    assert (computed.status_code, created.status_code) == (200, 201)  # committed, so answered
    for answer in (computed, created):
        assert answer.json()["binding"] == HIDDEN
        world.no_plan(answer)


def test_an_unreadable_or_missing_plan_is_withheld_but_not_from_the_owner(world, monkeypatch):
    score_id = world.record(world.proposer, "g1").json()["id"]
    assert world.compute(world.proposer).status_code == 200

    def unreadable(_connection, _experiment_id):
        raise ValueError("synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(plan_ref_visibility, "experiment_versions", unreadable)
        _assert_withheld(world, world.proposer, score_id)
        _assert_visible(world, world.root, score_id)
    monkeypatch.setattr(plan_ref_visibility, "experiment_versions", lambda _c, _e: [])
    _assert_withheld(world, world.proposer, score_id)


def _public_plan(world):
    """A locked experiment without a module extension, and a score and compute bound to it. A
    gate score needs a module's plan, so the rows are copied from a real one."""
    content = {"kind": "plan", "title": "An ordinary experiment"}
    plan_id, digest = "rexp_" + uuid.uuid4().hex, canonical_digest(content)
    world.sql(
        "INSERT INTO experiment_definitions (id, kind, title, org_id, created_at, created_by) "
        "VALUES (?, 'plan', 'An ordinary experiment', 'org_local', 't', 'test')",
        plan_id,
    )
    world.sql(
        """INSERT INTO experiment_definition_versions
        (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
         created_at, created_by, created_org_id, decided_at, decided_by)
        VALUES (?, ?, 1, 'locked', ?, ?, ?, 't', 'test', 'org_local', 't', 'test')""",
        *("rexver_" + uuid.uuid4().hex, plan_id, json.dumps(content), digest, digest),
    )
    score_id, compute_id = "rscore_" + uuid.uuid4().hex, "rcompute_" + uuid.uuid4().hex
    for table, changes in (
        (
            "research_attempt_program_scores",
            {
                "id": score_id,
                "seq": 2,
                "result_json": json.dumps(
                    json.loads(
                        world.sql("SELECT result_json FROM research_attempt_program_scores")[0][0]
                    )
                    | {"binding": {"plan_digest": digest, "experiment_id": plan_id}}
                ),
            },
        ),
        ("research_attempt_score_computes", {"id": compute_id, "plan_digest": digest}),
    ):
        names = [row[1] for row in world.sql(f"PRAGMA table_info({table})")]
        row = dict(zip(names, world.sql(f"SELECT * FROM {table}")[0], strict=True)) | changes  # noqa: S608
        marks = ",".join("?" * len(names))
        world.sql(f"INSERT INTO {table} VALUES ({marks})", *row.values())  # noqa: S608
    return plan_id, digest, score_id, compute_id


def test_a_plan_without_a_module_extension_stays_visible(world):
    assert world.compute(world.proposer).status_code == 200
    world.record(world.proposer, "g1")
    plan_id, digest, score_id, compute_id = _public_plan(world)
    shown = {"plan_digest": digest, "experiment_id": plan_id}
    for headers in (world.proposer, _person(world.client, world.owner), world.root):
        listed, detail, computes = world.reads(headers, score_id)
        assert detail.json()["binding"] == shown
        scores = {score["id"]: score["binding"] for score in listed.json()["scores"]}
        assert scores.pop(score_id) == shown
        private = world.shown if headers is world.root else HIDDEN
        assert list(scores.values()) == [private]
        rows = {row["id"]: row for row in computes.json()["computes"]}
        assert rows[compute_id]["plan_digest"] == digest
        assert "plan_ref_withheld" not in rows[compute_id]


def test_filtering_returns_a_copy_and_keeps_the_rest_of_the_binding(world):
    score = {"binding": {**world.shown, "stage_key": "gate"}, "result_digest": "d" * 64}
    row = {"plan_digest": world.digest, "id": "c"}
    view = PlanRefView(None, None)  # nothing can be looked up
    assert view.score(score) == {**score, "binding": {**HIDDEN, "stage_key": "gate"}}
    assert view.compute_record(row) == {"plan_digest": None, "id": "c", "plan_ref_withheld": True}
    assert score["binding"]["plan_digest"] == world.digest and row["plan_digest"] == world.digest
    diagnostic = {"binding": None}
    assert view.score(diagnostic) is diagnostic


def test_a_refusal_names_a_private_plan_to_the_owner_only(world):
    # The module's config still names the version that a newer lock has superseded.
    world.sql(
        """INSERT INTO experiment_definition_versions
        (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
         created_at, created_by, created_org_id, decided_at, decided_by)
        SELECT 'rexver_' || ?, experiment_id, 2, 'locked', content_json, ?, ?, created_at,
               created_by, created_org_id, decided_at, decided_by
        FROM experiment_definition_versions WHERE experiment_id=?""",
        *(uuid.uuid4().hex, "e" * 64, "e" * 64, world.plan_id),
    )
    for send in (world.compute, lambda headers: world.record(headers, "refused")):
        refused, full = send(world.proposer), send(world.root)
        assert refused.status_code == full.status_code == 409
        assert refused.json()["code"] == full.json()["code"] == "scoring_terms_missing"
        assert world.plan_id in full.json()["detail"]
        world.no_plan(refused)
        assert "[withheld]" in refused.json()["detail"]


def test_a_refusal_keeps_no_digest_of_a_private_plan(world):
    # The rows that _public_plan copies.
    assert world.compute(world.proposer).status_code == 200
    world.record(world.proposer, "g1")
    public_id, public_digest = _public_plan(world)[:2]
    other = "d" * 64  # no experiment's digest, such as a result_digest
    text = (
        f"{world.plan_id}@{world.digest}; {world.plan_id}@{other}; plan {world.digest}; "
        f"{public_id}@{public_digest}; {public_id}@{world.digest}; result {other}"
    )

    def refused(connection, live=None):
        error = Conflict(text)
        PlanRefView(connection, live).refusal(error)
        return str(error)

    with contextlib.closing(sqlite3.connect(world.env.state / "tessera.sqlite3")) as connection:
        connection.row_factory = sqlite3.Row
        assert refused(connection) == (
            "[withheld]; [withheld]; plan [withheld]; "
            f"{public_id}@{public_digest}; {public_id}@[withheld]; result {other}"
        )
        store = world.client.app.state.store
        owner = store.authenticate(world.root["Authorization"].removeprefix("Bearer "))
        assert refused(connection, owner) == text
    # Nothing can be looked up: every reference and digest goes.
    assert refused(None) == (
        "[withheld]; [withheld]; plan [withheld]; [withheld]; [withheld]; result [withheld]"
    )


def test_the_mcp_tools_pass_the_withheld_reference_on(world):
    """The MCP tools answer with the route's body: the client sends the agent's own credential."""
    from mcp_required import require_mcp

    require_mcp()
    from tessera_mcp.client import ControlClient

    score_id = world.record(world.proposer, "g1").json()["id"]
    assert world.compute(world.proposer).status_code == 200
    client = object.__new__(ControlClient)

    async def request(method, path, **options):
        answer = world.client.request(
            method, path, headers=world.proposer, params=options.get("params")
        )
        world.no_plan(answer)
        return answer.json()

    client._request = request
    listed = asyncio.run(client.list_attempt_scores(world.program))
    detail = asyncio.run(client.attempt_score_status(world.program, score_id))
    computes = asyncio.run(client.list_attempt_score_computes(world.program))
    assert [score["binding"] for score in listed["scores"]] == [HIDDEN]
    assert detail["binding"] == HIDDEN
    assert [row["plan_ref_withheld"] for row in computes["computes"]] == [True]
