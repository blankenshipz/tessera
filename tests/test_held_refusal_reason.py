"""Every held bookkeeping refusal records why: a closed code and a bounded, redacted message on
its held and needs-operator events and the runner's log (ADR 0262). Real stores and runner on
temporary state, fake worker; no provider."""

from __future__ import annotations

import logging
import os

import pytest
from campaign_runner_harness import dump
from test_verified_bookkeeping_refusal import _refuse, _tick_held, _world

from tessera_control import campaign_bookkeeping_hold as bookkeeping
from tessera_control import campaign_held_reason as reasons
from tessera_control.experiments import ExperimentStore
from tessera_control.store import Conflict, StoreError, _connect

# -- the code and the message ----------------------------------------------------------------


def test_a_known_store_refusal_gets_its_own_code_and_sentence():
    error = Conflict("Output has no eligible active retained placement.")
    assert reasons.held_reason(error) == {
        "refusal_code": "no_eligible_retained_placement",
        "refusal_message": "Output has no eligible active retained placement.",
    }
    assert reasons.refusal_code(Conflict("Experiment attempt revision is no longer current.")) == (
        "stale_revision"
    )


def test_an_unknown_refusal_falls_back_to_its_class():
    assert reasons.refusal_code(Conflict("something new")) == "conflict"
    assert reasons.refusal_code(StoreError("x")) == "store_error"
    assert reasons.refusal_code(KeyError("x")) == "refused"

FAKE_HOME = os.path.join(os.sep, "home", "someone")


def test_secrets_ids_and_home_paths_are_redacted_and_the_message_is_bounded():
    error = Conflict(
        f"Refused for token=abcdef0123456789 at {FAKE_HOME}/state with "
        "artifact_5e9d2de4c0ffee00112233445566 " + "x " * 300
    )
    message = reasons.held_reason(error)["refusal_message"]
    assert len(message) <= reasons.MAX_MESSAGE_CHARS
    for leaked in ("abcdef0123456789", "someone", "5e9d2de4c0ffee00112233445566"):
        assert leaked not in message
    assert reasons.closed_reason("conflict", message) is not None


@pytest.mark.parametrize(
    "text",
    [
        "UPDATE campaign_stage_attempts SET status='x' WHERE id=1",
        "sqlite3.IntegrityError: UNIQUE constraint failed: events.id",
        'Traceback (most recent call last): File "/srv/app/store.py", line 3',
        "no such column: payload_json",
    ],
)
def test_sql_tracebacks_and_database_errors_are_never_kept(text):
    reason = reasons.held_reason(StoreError(text))
    assert reason == {
        "refusal_code": "store_error",
        "refusal_message": reasons.FIXED["store_error"],
    }


def test_a_closed_reason_refuses_unknown_codes_and_unbounded_text():
    assert reasons.closed_reason("made_up", "x") is None
    assert reasons.closed_reason("conflict", "x" * (reasons.MAX_MESSAGE_CHARS + 1)) is None
    assert reasons.closed_reason("conflict", "tab\there") is None


# -- through the runner ----------------------------------------------------------------------


def test_a_held_derive_records_its_code_and_message_on_events_and_in_the_log(
    tmp_path, monkeypatch, caplog
):
    # A revision conflict stays a bookkeeping hold. (Since ADR 0259 a bare "no eligible active
    # retained placement" refusal for an otherwise ineligible output is recorded as not recorded,
    # so it no longer exercises the held path.)
    STALE = "Experiment attempt revision is no longer current."
    expected = reasons.held_reason(Conflict(STALE))
    world, cid, clock = _world(tmp_path)
    original = ExperimentStore.derive_output_measurement
    calls: list[int] = []

    def refusing(self, principal, *args, **kwargs):
        from tessera_control.campaign_delegation import CAMPAIGN_DELEGATION_KEY

        if CAMPAIGN_DELEGATION_KEY in principal:
            calls.append(1)
            raise Conflict(STALE)
        return original(self, principal, *args, **kwargs)

    monkeypatch.setattr(ExperimentStore, "derive_output_measurement", refusing)
    caplog.set_level(logging.WARNING, logger="tessera_control.campaign_steps")
    _tick_held(world, cid, clock, "derive_measurement", bookkeeping.HELD_REPLAY_LIMIT)
    for _ in range(3):
        clock.now += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
        world.runner.tick()
    held = [e["payload"] for e in world.events_of(bookkeeping.HELD_EVENT)]
    assert held, dump(world, cid)
    for payload in held:
        assert payload["step"] == "derive_measurement"
        assert payload["refusal_code"] == expected["refusal_code"] == "stale_revision"
        assert payload["refusal_message"] == expected["refusal_message"]
    needs = [e["payload"] for e in world.events_of(bookkeeping.NEEDS_OPERATOR_EVENT)]
    assert needs and needs[0]["refusal_code"] == "stale_revision"
    logged = [r.getMessage() for r in caplog.records if "bookkeeping step held" in r.getMessage()]
    assert logged and "code=stale_revision" in logged[-1]

    # A status reader can name the reason of each held step from the events alone.
    campaign = world.env.query("SELECT project_id FROM campaigns WHERE id=?", cid)[0]
    connection = _connect(world.env.store.database_path)
    try:
        found = reasons.latest_held_reasons(connection, campaign["project_id"], cid)
    finally:
        connection.close()
    assert found[("s1", 1, "derive_measurement")]["refusal_code"] == (
        "stale_revision"
    )


def test_a_held_store_error_with_sql_text_records_only_the_fixed_sentence(tmp_path, monkeypatch):
    world, cid, clock = _world(tmp_path)
    _refuse(monkeypatch, "link_artifacts", times=None, error=StoreError)
    _tick_held(world, cid, clock, "link_artifacts", 1)
    held = [e["payload"] for e in world.events_of(bookkeeping.HELD_EVENT)]
    assert held and held[0]["refusal_code"] == "store_error"
    # The synthetic refusal text is a plain sentence, so it is kept (redacted, bounded).
    assert held[0]["refusal_message"] == "synthetic link_artifacts refusal"
