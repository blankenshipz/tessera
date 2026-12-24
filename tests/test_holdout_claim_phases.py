"""The phases of a holdout claim: reserved, released, then scored, spent or voided.

A claim is ``voided`` only on proof that nothing was released; any doubt spends it. Synthetic
fixtures only (``CardWorld``)."""

from __future__ import annotations

import json
import sqlite3

import pytest
from campaign_runner_harness import dump
from test_holdout_admission_exemption import AS_OF, card  # noqa: F401 (card is a fixture)
from test_holdout_prestart_claim import _end_transient, _hold_at_grant, _stop_reason

from tessera_control import campaign_holdout as holdout
from tessera_control import campaign_receipts
from tessera_control import campaign_runner as cr
from tessera_control.campaign_models import normalize, parse_spec


class Crash(BaseException):
    """The runner process dies here."""


def _attempt(card) -> dict:  # noqa: F811
    (row,) = card.world.attempts(card.campaign)
    return dict(row)


def _claim(card) -> dict:  # noqa: F811
    (row,) = card.claims()
    return row


def _reserved(card) -> None:  # noqa: F811
    """The claim is open and the attempt waits before its release."""
    if "reserved" not in card.saved:
        campaign = card.approved()

        def wait(*_args):
            raise cr._Waiting

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cr.CampaignRunner, "_ensure_release", wait)
            card.world.tick_until(lambda: bool(card.claims()), worker=False)
        card.save("reserved", campaign=campaign)
    card.campaign = card.restore("reserved")["campaign"]
    assert _claim(card)["status"] == "opened" and _claim(card)["released_at"] is None


def _crashed(card) -> None:  # noqa: F811
    """The release committed, and the process died inside the transaction that binds it."""
    if "crashed" not in card.saved:
        _reserved(card)
        store = type(card.world.runner.store)
        original = store.record_runner_event

        def dying(self, connection, campaign, event_type, *args, **kwargs):
            if event_type == "campaign.holdout_released":
                raise Crash
            return original(self, connection, campaign, event_type, *args, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(store, "record_runner_event", dying)
            with pytest.raises(Crash):
                for _ in range(20):
                    card.world.runner.tick()
        card.save("crashed", campaign=card.campaign)
    card.campaign = card.restore("crashed")["campaign"]


def _released(card, monkeypatch) -> None:  # noqa: F811
    _reserved(card)
    _hold_at_grant(monkeypatch)
    card.world.tick_until(lambda: _claim(card)["released_at"] is not None, worker=False)


def _release_steps(card) -> list[str]:  # noqa: F811
    return [
        row["status"]
        for row in card.env.intents(card.campaign)
        if row["step"] == "release_snapshot"
    ]


def _cancelled(card) -> dict:  # noqa: F811
    card.world.cancel({"id": card.campaign})
    card.world.tick_all(card.campaign, worker=False)
    assert card.world.status(card.campaign) == "cancelled", dump(card.world, card.campaign)
    return _claim(card)


# -- reserved -> released ---------------------------------------------------------------------


def test_the_release_is_bound_and_stamped_with_its_event(card, monkeypatch):  # noqa: F811
    _released(card, monkeypatch)
    claim, attempt = _claim(card), _attempt(card)
    assert claim["status"] == "opened" and claim["released_attempt"] == attempt["attempt"] == 1
    assert attempt["release_id"] is not None and _release_steps(card) == ["done"]
    (event,) = card.world.events_of("campaign.holdout_released")
    expected = {
        "stage_key": "final",
        "claim_id": claim["id"],
        "attempt": 1,
        "release_id": attempt["release_id"],
    }
    assert expected.items() <= event["payload"].items()
    # Recorded once: later passes keep the first stamp and write no second event.
    for _ in range(3):
        card.world.runner.tick()
    assert _claim(card) == claim
    assert len(card.world.events_of("campaign.holdout_released")) == 1
    for change in ("released_at='2030-01-01T00:00:00Z'", "released_at=NULL, released_attempt=NULL"):
        with pytest.raises(sqlite3.IntegrityError):
            card.env.execute(f"UPDATE campaign_holdout_claims SET {change}")


def test_a_crash_between_the_release_and_the_stamp_binds_nothing_then_recovers(
    card,  # noqa: F811
    monkeypatch,
):
    _crashed(card)
    # The release committed; the attempt's release id, the stamp and the event did not, together.
    assert _release_steps(card) == ["done"]
    assert _attempt(card)["release_id"] is None and _claim(card)["released_at"] is None
    assert card.world.events_of("campaign.holdout_released") == []
    (release,) = card.env.query(
        "SELECT id FROM snapshot_releases WHERE rationale LIKE ?", f"%{card.campaign}%"
    )
    _hold_at_grant(monkeypatch)
    card.world.tick_until(lambda: _claim(card)["released_at"] is not None, worker=False)
    assert _attempt(card)["release_id"] == release["id"]  # the same release, not a second one
    assert _release_steps(card) == ["done"]
    assert len(card.world.events_of("campaign.holdout_released")) == 1


def test_a_reused_release_is_stamped_too(card, monkeypatch):  # noqa: F811
    """The third path: an older build recorded the release on the attempt but no stamp."""
    _reserved(card)
    seen: list[tuple] = []

    def waiting(self, ctx, stage, spec_stage, attempt):
        seen.append((ctx, stage, spec_stage, attempt))
        raise cr._Waiting

    monkeypatch.setattr(cr.CampaignRunner, "_issue_grant", waiting)
    with monkeypatch.context() as older:
        older.setattr(holdout, "stamp_release", lambda *_args: None)
        card.world.tick_until(lambda: bool(seen), worker=False)
    release = _attempt(card)["release_id"]
    assert release is not None and _claim(card)["released_at"] is None
    ctx, stage, spec_stage, _attempt_row = seen[-1]
    assert card.world.runner._ensure_release(ctx, stage, spec_stage, _attempt(card)) is True
    assert _attempt(card)["release_id"] == release and _release_steps(card) == ["done"]
    assert _claim(card)["released_attempt"] == 1


# -- the retry check --------------------------------------------------------------------------


def test_the_stamp_alone_or_the_release_step_alone_ends_the_retries(
    card,  # noqa: F811
    monkeypatch,
):
    def spent(case: str) -> None:
        card.world.tick_all(card.campaign, worker=False)
        reason = "stage_failed:final:holdout_spent:not_started"
        assert _stop_reason(card.world, card.campaign) == reason, case
        assert _attempt(card)["attempt"] == 1  # the only attempt
        claim = _claim(card)
        assert (claim["status"], claim["close_reason"]) == ("spent", "stage_failed"), case
        (event,) = card.world.events_of("campaign.holdout_spent")
        assert event["payload"]["claim_id"] == claim["id"] and "verdict" not in event["payload"]

    # Only the stamp: the attempt's release id was cleared and its step abandoned.
    _released(card, monkeypatch)
    _end_transient(card.world.runner, _attempt(card)["id"])
    card.env.execute("UPDATE campaign_stage_attempts SET release_id=NULL")
    card.env.execute(
        "UPDATE campaign_step_intents SET status='abandoned' WHERE step='release_snapshot'"
    )
    spent("stamp")
    # Only the completed step: the crash left no stamp.
    _crashed(card)
    with card.world.runner.store.runner_connection() as connection:
        connection.execute(
            "UPDATE campaign_stage_attempts SET status='failed_transient', "
            "failure_class='not_started', failure_detail='synthetic' WHERE id=?",
            (_attempt(card)["id"],),
        )
    spent("step")


# -- voided, or spent on any doubt ------------------------------------------------------------


def test_a_cancel_before_any_release_voids_the_claim_and_another_campaign_may_open(
    card,  # noqa: F811
):
    _reserved(card)
    void = _cancelled(card)
    assert void["status"] == "voided" and void["closed_at"] is not None
    assert void["released_at"] is None and void["metrics_json"] is None
    (event,) = card.world.events_of("campaign.holdout_voided")
    assert event["payload"]["claim_id"] == void["id"]
    assert card.world.events_of("campaign.holdout_spent") == []
    receipt = card.world.row(
        "SELECT receipt_json FROM campaign_receipts WHERE campaign_id=?", card.campaign
    )
    (listed,) = json.loads(receipt["receipt_json"])["holdout_claims"]
    assert listed["status"] == "voided" and "released_at" not in listed

    stage = normalize(parse_spec(card.spec())).stages[0]
    connection = card.connect()
    try:
        project, digest = card.env.project["id"], card.cut[1]
        scope = stage.holdout.claim_scope
        assert holdout.existing_claim(connection, project, digest, scope) is None
        assert holdout.existing_claim_any_scope(connection, digest, None) is None
        # Its own campaign cannot use the closed claim again.
        campaign = dict(
            connection.execute("SELECT * FROM campaigns WHERE id=?", (card.campaign,)).fetchone()
        )
        held, own = holdout.open_claim(connection, campaign, {}, stage, AS_OF)
        assert held is False and own["claim_id"] == void["id"]
    finally:
        connection.close()
    with pytest.raises(sqlite3.IntegrityError, match="closed holdout claim"):
        card.env.execute("UPDATE campaign_holdout_claims SET status='opened', closed_at=NULL")

    second = card.world.campaign(card.spec("second"))["id"]
    card.world.tick_all(second)
    assert card.world.status(second) == "succeeded", dump(card.world, second)
    by_campaign = {row["campaign_id"]: row for row in card.claims()}
    assert by_campaign[card.campaign] == void
    assert by_campaign[second]["status"] == "scored"


def test_a_voided_claim_does_not_block_a_copy_of_its_bytes(card):  # noqa: F811
    """``_claimed_copy``: a live claim on a snapshot holds its files' bytes under any other
    digest; a voided one does not. The live unique index follows the same rule."""
    from test_cut_manifest_reader import store_cut

    from tessera_control.campaign_models import SnapshotSource

    card.opened()
    files = {
        row["relative_path"]: bytes(row["content"])
        for row in card.env.query("SELECT * FROM snapshot_files WHERE snapshot_id=?", card.cut[0])
    }
    ident = store_cut(card.env, {**files, "note.txt": b"x"}, chunked=False)
    digest = card.world.row("SELECT digest FROM source_snapshots WHERE id=?", ident)["digest"]
    source = SnapshotSource(
        kind="snapshot", name="labels", snapshot_id=ident, digest=digest, data_class="public"
    )

    def copy() -> str | None:
        connection = card.connect()
        try:
            found = holdout._claimed_copy(connection, source, "campaign_other")
            return None if found is None else found["claim_id"]
        finally:
            connection.close()

    assert copy() == _claim(card)["id"]
    card.env.execute(
        "UPDATE campaign_holdout_claims SET status='voided', closed_at=?, close_reason='x'", AS_OF
    )
    assert copy() is None


def test_a_cancel_after_the_release_spends_the_claim(card, monkeypatch):  # noqa: F811
    _released(card, monkeypatch)
    assert _cancelled(card)["status"] == "spent"
    _crashed(card)  # released, but never stamped
    claim = _cancelled(card)
    assert claim["status"] == "spent" and claim["released_at"] is None


INTENT = """INSERT INTO campaign_step_intents (id, campaign_id, approval_id, stage_key, attempt,
    step, ordinal, principal_id, method, path, request_digest, idempotency_key, resources_json,
    status, created_at) SELECT 'intent_x', c.id, a.id, 'final', ?, ?, 77,
    a.approving_principal_id, 'POST', '/x', 'd', 'k', '{}', ?, ?
    FROM campaigns c JOIN campaign_approvals a ON a.campaign_id=c.id
    WHERE c.id=?"""


def test_any_doubt_about_a_release_spends(card):  # noqa: F811
    _reserved(card)
    attempt = "UPDATE campaign_stage_attempts SET {}='x' WHERE campaign_id=?"
    stamp = (
        "UPDATE campaign_holdout_claims SET released_at='x', released_attempt=1 WHERE campaign_id=?"
    )

    def step(status: str, number: int = 1, name: str = "release_snapshot") -> tuple:
        return INTENT, (number, name, status, AS_OF, card.campaign)

    cases = {
        "nothing": (None, "voided"),
        "failed step": (step("failed"), "voided"),
        "abandoned step": (step("abandoned"), "voided"),
        "another step": (step("done", name="issue_grant"), "voided"),
        "pending step": (step("pending"), "spent"),
        "done step": (step("done"), "spent"),
        "pending step of another attempt": (step("pending", 2), "spent"),
        "release id": ((attempt.format("release_id"), (card.campaign,)), "spent"),
        "grant id": ((attempt.format("grant_id"), (card.campaign,)), "spent"),
        "stamp": ((stamp, (card.campaign,)), "spent"),
    }
    connection = card.connect()
    try:
        connection.execute("PRAGMA foreign_keys=OFF")  # stand-in release and grant ids
        for case, (change, expected) in cases.items():
            connection.execute("BEGIN IMMEDIATE")
            if change is not None:
                assert connection.execute(*change).rowcount == 1, case
            (closed,) = holdout.spend_open_claims(connection, card.campaign, AS_OF)
            assert closed["status"] == expected, case
            assert holdout.spend_open_claims(connection, card.campaign, AS_OF) == []
            connection.rollback()
    finally:
        connection.close()


# -- the lineage-cycle event name --------------------------------------------------------------


def test_the_lineage_cycle_event_has_one_definition():
    """P3-4: the runner imports the receipt's name instead of defining it again."""
    from pathlib import Path

    assert cr.LINEAGE_CYCLE_EVENT is campaign_receipts.LINEAGE_CYCLE_EVENT
    assert "\nLINEAGE_CYCLE_EVENT =" not in Path(cr.__file__).read_text()
    assert "\nLINEAGE_CYCLE_EVENT =" in Path(campaign_receipts.__file__).read_text()
