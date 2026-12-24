"""The acting step's turns (ADR 0295 addendum): settled findings take none of the 20 places, and
findings that wait for a person never hide a newer one.

Findings are rows in a real store; ``plan`` and the sanctioned command are doubles except in the
last test, which runs both for real."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_stuck import World, ts
from test_campaign_stuck_act import _actions, _pass, _reconcilable, _unknown_finding

from tessera_control import campaign_stuck
from tessera_control import campaign_stuck_act as act
from tessera_control.store import _connect

CODE = "stale_execution_lease"


def _insert(sql, org_id, project_id, campaign_id, subject, seconds_ago) -> str:
    fid = campaign_stuck.finding_id(campaign_id, CODE, subject)
    sql(
        """INSERT INTO campaign_stuck_findings (id, org_id, project_id, campaign_id, stage_key,
        code, subject, suggested_action, status, occurrences, first_seen_at, last_seen_at,
        evidence_json, receipt_sha256) VALUES (?,?,?,?,'s1',?,?,?,'open',1,?,?,?,?)""",
        fid, org_id, project_id, campaign_id, CODE, subject, campaign_stuck.CODES[CODE],
        ts(seconds_ago), ts(seconds_ago), json.dumps({"attempt_id": subject}), "0" * 64,
    )  # fmt: skip
    return fid


class Turns:
    """A store of synthetic findings; ``actionable`` ones plan an action, the rest ``other``."""

    def __init__(self, tmp_path, monkeypatch):
        self.world = World(tmp_path)
        self.actionable: set[str] = set()
        self.other = (act.REFUSED, "create_claimed")
        self.planned: list[str] = []
        self.requested: list[str] = []
        self.raising: set[str] = set()
        owner = self.world.env.owner
        principal = {"id": owner["id"], "org_id": owner["org_id"]}
        monkeypatch.setattr(act, "plan", self._plan)
        monkeypatch.setattr(act, "_owner_principal", lambda *a: (principal, owner["id"]))

    def _plan(self, connection, finding, retryable):
        self.planned.append(finding["id"])
        if finding["id"] in self.actionable:
            return act._Plan(act.UNCLAIMED, act.WOULD_ACT, attempt_id=finding["subject"])
        outcome, reason = self.other
        return act._Plan(None, outcome, reason, attempt_id=finding["subject"])

    def reconcile_unclaimed_attempts(self, principal, campaign_id, key, digest, body, **kw):
        fid = key.split(":")[1]
        if fid in self.raising:
            raise RuntimeError("database is locked")
        self.requested.append(fid)
        return 200, {"requested": [fid]}

    def add(self, count: int, *, oldest: int, name: str = "old") -> list[str]:
        """``count`` findings, one second apart, the first seen ``oldest`` seconds ago."""
        w = self.world
        return [
            _insert(w.sql, w.org, w.project, w.campaign, f"{name}-{n}", oldest - n)
            for n in range(count)
        ]

    def record(self, fids, mode, outcome, result) -> None:
        connection = _connect(self.world.db_path)
        try:
            for finding in act._open_findings(connection):
                if finding["id"] in fids:
                    plan_ = act._Plan(act.UNCLAIMED, outcome)
                    actor = self.world.env.owner["id"]
                    act._record(connection, finding, actor, mode, plan_, outcome, None, result)
        finally:
            connection.close()

    def run(self, mode="on", limit=2) -> tuple[dict[str, int], list[str]]:
        """One pass: its summary and the findings it evaluated, in order."""
        self.planned = []
        summary = act.act_once(self.world.db_path, act.ActSettings(mode, limit), self, None)
        assert len(self.planned) <= act.MAX_EVALUATED
        return summary, self.planned


@pytest.fixture
def turns(tmp_path, monkeypatch):
    return Turns(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    "other", [(act.REFUSED, "create_claimed"), (act.RECORD_ONLY, act.RETRYABLE_NEEDS_PERSON)]
)
def test_a_newer_finding_is_reached_past_many_that_need_a_person(turns, other):
    turns.other = other
    old = turns.add(45, oldest=9000)
    (new,) = turns.add(1, oldest=100, name="new")
    turns.actionable = {new}
    first, evaluated = turns.run()
    assert evaluated == old[:20] and first[other[0]] == 20
    assert turns.run()[1] == old[20:40]
    third, evaluated = turns.run()
    assert evaluated == [*old[40:], new, *old[:14]]  # wrapped around to fill the places
    assert third["acted"] == 1 and turns.requested == [new]


def test_findings_that_need_a_person_are_evaluated_again_and_recorded_once(turns):
    old = turns.add(45, oldest=9000)
    seen: list[str] = []
    for _ in range(9):  # 180 turns over 45 findings: exactly four each
        seen += turns.run()[1]
    assert {fid: seen.count(fid) for fid in old} == dict.fromkeys(old, 4)
    assert len(turns.world.events(act.ACTION_EVENT)) == 45
    # What the step finds later is still noticed, once per reason.
    turns.other = (act.RECORD_ONLY, act.RETRYABLE_NEEDS_PERSON)
    assert sum(turns.run()[0][act.RECORD_ONLY] for _ in range(6)) == 45


@pytest.mark.parametrize(
    ("mode", "outcome", "result", "skipped"),
    [
        ("on", act.ACTED, {}, 0),
        ("on", act.REFUSED, {"refused_by": act.BY_COMMAND}, 45),
        ("dry-run", act.WOULD_ACT, {}, 0),
    ],
)
def test_settled_findings_take_no_place(turns, monkeypatch, mode, outcome, result, skipped):
    old = turns.add(45, oldest=9000)
    turns.record(set(old), mode, outcome, result)
    (new,) = turns.add(1, oldest=100, name="new")
    turns.actionable = {*old, new}
    reads = []
    real = act._recorded
    monkeypatch.setattr(
        act, "_recorded", lambda c, batch, *a: reads.append(len(batch)) or real(c, batch, *a)
    )
    summary, evaluated = turns.run(mode)
    assert evaluated == [new]
    assert summary[act.WOULD_ACT if mode == "dry-run" else act.ACTED] == 1
    assert summary["skipped"] == skipped
    assert reads == [20, 20, 6]  # batched, never one read per finding


def test_a_dry_run_preview_does_not_settle_a_finding_for_on(turns):
    (fid,) = turns.add(1, oldest=100)
    turns.actionable = {fid}
    assert turns.run("dry-run")[0]["would_act"] == 1
    assert turns.run("dry-run")[1] == []
    assert turns.run("on")[0]["acted"] == 1


def test_a_new_occurrence_is_no_longer_settled(turns):
    (fid,) = turns.add(1, oldest=100)
    turns.record({fid}, "on", act.REFUSED, {"refused_by": act.BY_COMMAND})
    assert turns.run()[1] == []
    turns.world.sql("UPDATE campaign_stuck_findings SET occurrences=2 WHERE id=?", fid)
    assert turns.run()[1] == [fid]


def test_capped_findings_have_the_next_passes_first_turns(turns):
    fids = turns.add(30, oldest=9000)
    turns.actionable = set(fids)
    for n in range(15):
        summary, evaluated = turns.run(limit=2)
        assert summary["acted"] == 2 and evaluated[:2] == fids[2 * n : 2 * n + 2]
    assert turns.requested == fids  # oldest first, each once
    assert turns.run()[1] == []


def test_an_action_that_raises_does_not_hold_the_first_turn(turns):
    first, second = turns.add(2, oldest=9000)
    turns.actionable = {first, second}
    turns.raising = {first}
    with pytest.raises(RuntimeError):
        turns.run(limit=1)
    summary, evaluated = turns.run(limit=1)
    assert summary["acted"] == 1 and evaluated[0] == second
    assert turns.requested == [second]


def test_a_real_action_is_reached_past_older_findings(tmp_path, monkeypatch):
    """The real plan and command: 25 older findings name no known attempt and stay record-only."""
    world = _reconcilable(tmp_path, monkeypatch)
    finding = _unknown_finding(world)
    for n in range(25):
        _insert(
            world.env.execute, finding["org_id"], finding["project_id"], finding["campaign_id"],
            f"gone-{n}", 9000 - n,
        )  # fmt: skip
    first = _pass(world)
    assert (first["acted"], first["record_only"]) == (0, 20)
    second = _pass(world)
    assert (second["acted"], second["record_only"]) == (1, 5)
    (acted,) = [a for a in _actions(world) if a["outcome"] == "acted"]
    assert acted["finding_id"] == finding["id"]
