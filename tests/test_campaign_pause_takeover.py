"""A person takes over an agent's pause (ADR 0061, ADR 0295 addendum); no other second pause."""

from __future__ import annotations

import pytest
from test_campaign_steering_controls import Steer

from tessera_control.store import Conflict, Forbidden, canonical_digest


def _steering(s: Steer) -> dict:
    return dict(s.world.row("SELECT * FROM campaign_steering WHERE campaign_id=?", s.cid))


def test_a_person_takes_over_an_agents_pause(tmp_path):
    s = Steer(tmp_path)
    s.call("pause_campaign", reason="agent looks")
    assert _steering(s)["paused_by_role"] == "agent"
    before = s.revision()
    taken = s.call("pause_campaign", actor=s.env.human(), reason="operator hold")
    assert taken == {"campaign_id": s.cid, "paused": True, "revision": before + 1}
    assert s.revision() == before + 1
    row = _steering(s)
    assert (row["paused"], row["paused_by_role"], row["paused_reason"]) == (
        1,
        "human",
        "operator hold",
    )
    assert row["pause_count"] == 1  # one continuous hold
    first, second = s.events("campaign.paused")
    assert "takeover" not in first["payload"]
    assert second["payload"] == {
        "campaign_id": s.cid,
        "reason": "operator hold",
        "paused_by_role": "human",
        "takeover": True,
        "previous_paused_by_role": "agent",
    }
    assert second["actor_principal_id"] == s.env.human()["id"]


def test_after_a_takeover_only_a_person_resumes(tmp_path):
    s = Steer(tmp_path)
    s.call("pause_campaign")
    s.call("pause_campaign", actor=s.env.human())
    with pytest.raises(Forbidden, match="person"):
        s.call("resume_campaign")
    assert _steering(s)["paused"] == 1
    s.call("resume_campaign", actor=s.env.human())
    assert _steering(s)["paused"] == 0
    # The agent may pause again afterwards, and that is a new, ordinary pause.
    s.call("pause_campaign")
    row = _steering(s)
    assert (row["paused_by_role"], row["pause_count"]) == ("agent", 2)
    assert "takeover" not in s.events("campaign.paused")[-1]["payload"]


@pytest.mark.parametrize(
    ("first", "second"), [("agent", "agent"), ("human", "human"), ("human", "agent")]
)
def test_every_other_second_pause_is_refused(tmp_path, first, second):
    s = Steer(tmp_path)
    actors = {"agent": s.agent, "human": s.env.human()}
    s.call("pause_campaign", actor=actors[first], reason="first")
    before, revision = _steering(s), s.revision()
    with pytest.raises(Conflict, match="already paused"):
        s.call("pause_campaign", actor=actors[second], reason="second")
    assert _steering(s) == before and s.revision() == revision
    assert len(s.events("campaign.paused")) == 1


def test_a_takeover_needs_the_current_revision(tmp_path):
    s = Steer(tmp_path)
    stale = s.revision()
    s.call("pause_campaign")
    body = {"expected_revision": stale, "reason": "late"}
    with pytest.raises(Conflict, match="revision"):
        s.env.store.pause_campaign(s.env.human(), s.cid, "late", canonical_digest(body), body)
    assert _steering(s)["paused_by_role"] == "agent"


def test_a_replayed_takeover_returns_the_same_answer_and_acts_once(tmp_path):
    s = Steer(tmp_path)
    s.call("pause_campaign")
    body = {"expected_revision": s.revision(), "reason": "operator hold"}
    digest, human = canonical_digest(body), s.env.human()
    first = s.env.store.pause_campaign(human, s.cid, "same-key", digest, body)
    second = s.env.store.pause_campaign(human, s.cid, "same-key", digest, body)
    assert first[0] == 200 and second == first
    assert len(s.events("campaign.paused")) == 2  # the agent's and one takeover
    assert s.revision() == first[1]["revision"]
