"""A run receipt's hashed payload and exit code agree with what control records.

The payload digest covers the payload only, so a v1 payload that says exit 1 under a column
that says exit 0 used to be stored as evidence of both. Refusals here are 409s that write
nothing; receipts a real worker builds, and payloads that state fewer facts, are unaffected.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_campaign_exited_resolve import _admit
from test_campaign_exited_resolve import _world as _campaign_world
from test_execution_run_receipts import (
    _EXPECTED,
    DB,
    _assert_refused,
    _observed_fixture,
    _report_unresolved,
    _run_body,
)

from tessera_control.artifacts import ArtifactStore
from tessera_control.execution_run_receipts import MISMATCH, ExecutionRunReceiptStore
from tessera_control.store import Conflict, _connect, canonical_digest
from tessera_worker.control_channel import ControlChannelError
from tessera_worker.run_receipt import RECEIPT_SCHEMA, TerminalFacts, build_run_receipt


def _worker_body(state: Path, grant, lease, *, exit_code: int = 3) -> dict:
    """The body the worker's own builder makes for this operation."""
    with closing(_connect(state / DB)) as connection:
        row = connection.execute(
            "SELECT * FROM execution_grants WHERE id=?", (grant["id"],)
        ).fetchone()
        plan, _ = ArtifactStore._plan(connection, row)
    shape = _run_body(lease)
    expected = _EXPECTED[lease["id"]]
    return build_run_receipt(
        lease_id=lease["id"],
        epoch=lease["epoch"],
        operation_id=expected["operation_id"],
        plan_digest=expected["plan_digest"],
        image="python@sha256:" + "a" * 64,
        argv=plan["execution_spec"]["argv"],
        network_profile="none",
        facts=TerminalFacts(
            "container-abc", exit_code, shape["started_at"], shape["finished_at"], None
        ),
        control_manifest_digest=expected["output_digest"],
        sealed_manifest_digest="5" * 64,  # the worker's local seal is not control's digest
        memory_bytes=1024,
    )


def _with_payload(body: dict, **facts) -> dict:
    """The body with payload facts replaced and the payload honestly re-hashed."""
    payload = body["receipt_payload"] | facts
    return body | {"receipt_payload": payload, "receipt_digest": canonical_digest(payload)}


def _confirm_exit(state: Path, worker, grant, lease, code: int) -> None:
    """Control's event for a confirmed exit that carried an exit code."""
    with closing(_connect(state / DB)) as connection:
        ExecutionRunReceiptStore._event(
            connection,
            worker,
            grant["project_id"],
            grant["task_id"],
            "execution.observation_reported",
            lease["epoch"],
            {
                "operation_id": _EXPECTED[lease["id"]]["operation_id"],
                "observed_state": "exited",
                "termination_confirmed": True,
                "exit_code": code,
            },
        )


def test_a_v1_payload_that_contradicts_the_receipt_is_refused(tmp_path: Path) -> None:
    state, _, worker, grant, lease, checkpoint = _observed_fixture(tmp_path)
    body = _worker_body(state, grant, lease)
    later = (datetime.fromisoformat(body["started_at"]) + timedelta(seconds=1)).isoformat()
    for facts in (
        {"exit_code": 0},
        {"exit_code": "3"},
        {"exit_code": None},
        {"argv_digest": "9" * 64},
        {"container_id": "container-other"},
        {"adapter_version": "docker-local-cpu-v2"},
        {"lease_id": "lease_other"},
        {"epoch": lease["epoch"] + 1},
        {"started_at": later},
        {"finished_at": later},
        {"started_at": body["started_at"].replace("+00:00", "")},
        {"finished_at": "not a time"},
        {"finished_at": 0},
    ):
        _assert_refused(state, worker, grant, checkpoint, _with_payload(body, **facts))
    # ``true`` equals 1 in Python; it is still not an exit code.
    one = _worker_body(state, grant, lease, exit_code=1)
    _assert_refused(state, worker, grant, checkpoint, _with_payload(one, exit_code=True))
    assert _report_unresolved(state, worker, grant, checkpoint, body)[0] == 201


def _as_built(state, grant, lease):
    return _worker_body(state, grant, lease)


def _other_offset(state, grant, lease):
    body = _worker_body(state, grant, lease)
    zone = timezone(timedelta(hours=5, minutes=30))
    started = datetime.fromisoformat(body["started_at"]).astimezone(zone).isoformat()
    return _with_payload(
        body, started_at=started, finished_at=body["finished_at"].replace("+00:00", "Z")
    )


def _partial(state, grant, lease):
    return _run_body(lease, payload_overrides={"schema": RECEIPT_SCHEMA, "exit_code": 3})


def _no_schema(state, grant, lease):
    return _run_body(lease, payload_overrides={"exit_code": 9})


def _other_schema(state, grant, lease):
    return _run_body(lease, payload_overrides={"schema": "someone.else.v1", "exit_code": 9})


@pytest.mark.parametrize("build", [_as_built, _other_offset, _partial, _no_schema, _other_schema])
def test_a_consistent_or_opaque_payload_is_accepted_replayed_and_read(tmp_path, build) -> None:
    state, owner, worker, grant, lease, checkpoint = _observed_fixture(tmp_path)
    body = build(state, grant, lease)
    status, receipt = _report_unresolved(state, worker, grant, checkpoint, body)
    assert status == 201 and receipt["receipt_payload"] == body["receipt_payload"]
    assert _report_unresolved(state, worker, grant, checkpoint, body, "again") == (200, receipt)
    read = ExecutionRunReceiptStore(state).get_run_receipt(owner, checkpoint["operation_id"])
    assert read == receipt


def test_a_receipt_must_repeat_the_confirmed_exit_code(tmp_path: Path) -> None:
    state, _, worker, grant, lease, checkpoint = _observed_fixture(tmp_path)
    _confirm_exit(state, worker, grant, lease, 137)
    # Refused whatever the payload's shape: the check is on the receipt's own exit code.
    _assert_refused(state, worker, grant, checkpoint, _worker_body(state, grant, lease))
    _assert_refused(state, worker, grant, checkpoint, _run_body(lease, exit_code=0))
    honest = _worker_body(state, grant, lease, exit_code=137)
    status, receipt = _report_unresolved(state, worker, grant, checkpoint, honest)
    assert status == 201 and receipt["exit_code"] == 137


def test_a_replay_is_checked_against_the_confirmed_exit_code_too(tmp_path: Path) -> None:
    state, _, worker, grant, lease, checkpoint = _observed_fixture(tmp_path)
    body = _worker_body(state, grant, lease)
    assert _report_unresolved(state, worker, grant, checkpoint, body)[0] == 201
    _confirm_exit(state, worker, grant, lease, 137)
    with pytest.raises(Conflict) as refused:
        _report_unresolved(state, worker, grant, checkpoint, body, "again")
    assert str(refused.value) == MISMATCH


@pytest.mark.parametrize("claimed", [137, 0])
def test_the_exit_a_worker_reported_binds_the_receipt_it_posts(tmp_path: Path, claimed) -> None:
    """The whole path: a real worker run that exits 137, then posts ``claimed`` as its code."""
    world, campaign = _campaign_world(tmp_path)
    world.default_scenario = (137, world.default_scenario[1])
    original = world.channel.post
    refused = []

    def post(path, body, key):
        if not path.endswith("/run-receipt"):
            return original(path, body, key)
        assert body["exit_code"] == body["receipt_payload"]["exit_code"] == 137
        body = _with_payload(body, exit_code=claimed) | {"exit_code": claimed}
        try:
            return original(path, body, key)
        except ConnectionError as error:
            refused.append(str(error))
            raise ControlChannelError("refused", status=409) from error

    world.channel.post = post
    _admit(world, campaign["id"])
    world.poller.run(max_cycles=1)
    stored = [row["exit_code"] for row in world.env.query("SELECT * FROM execution_run_receipts")]
    if claimed == 137:
        assert stored == [137] and not refused
    else:
        assert stored == [] and refused and "409" in refused[0] and MISMATCH in refused[0]
