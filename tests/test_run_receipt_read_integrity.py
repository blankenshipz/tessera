"""A stored run receipt is returned only when it still agrees with its digest and columns.

The rows are append-only, so each test edits one behind the trigger. A caller who may not see
the receipt gets the same 404 whether or not it is intact.
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_artifact_disposition_authority import _other_tenant_headers
from test_execution_run_receipts import (
    DB,
    _observed_fixture,
    _owner_token,
    _report_unresolved,
    _run_body,
)
from test_run_receipt_payload_binding import _worker_body

from tessera_control.api import create_app
from tessera_control.execution_run_receipt_api import router as run_receipt_router
from tessera_control.execution_run_receipts import ExecutionRunReceiptStore
from tessera_control.store import Conflict, _connect, canonical_digest

CODE = "run_receipt_digest_mismatch"
SENTINEL = "tampered-sentinel-51c2"


def _set(state: Path, **columns) -> None:
    """Rewrite columns of the only stored run receipt behind its append-only trigger."""
    with closing(_connect(state / DB)) as connection:
        connection.execute("DROP TRIGGER execution_run_receipts_append_only_update")
        names = ", ".join(f"{name}=?" for name in columns)
        connection.execute(f"UPDATE execution_run_receipts SET {names}", tuple(columns.values()))


def _payload_text(body: dict, **facts) -> str:
    payload = body["receipt_payload"] | facts
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _resealed(body: dict) -> dict:
    text = _payload_text(body, exit_code=0, note=SENTINEL)
    return {"receipt_payload_json": text, "receipt_digest": canonical_digest(json.loads(text))}


TAMPERS = {
    "payload": lambda body: {"receipt_payload_json": _payload_text(body, note=SENTINEL)},
    "digest": lambda body: {"receipt_digest": "0" * 64},
    "not-json": lambda body: {"receipt_payload_json": "{" + SENTINEL},
    "not-an-object": lambda body: {"receipt_payload_json": "[]"},
    "exit-column": lambda body: {"exit_code": 0},
    "provider-column": lambda body: {"provider_id": "container-other"},
    "finished-column": lambda body: {"finished_at": "2999-01-01T00:00:00Z"},
    "resealed-payload": _resealed,
}


def _assert_closed(error: pytest.ExceptionInfo) -> None:
    assert getattr(error.value, "code", None) == CODE
    assert CODE in str(error.value) and SENTINEL not in str(error.value)


@pytest.mark.parametrize("tamper", TAMPERS)
def test_a_tampered_receipt_is_refused_on_read_and_on_replay(tmp_path: Path, tamper) -> None:
    state, owner, worker, grant, lease, checkpoint = _observed_fixture(tmp_path)
    body = _worker_body(state, grant, lease)
    _report_unresolved(state, worker, grant, checkpoint, body)
    store = ExecutionRunReceiptStore(state)
    assert store.get_run_receipt(owner, checkpoint["operation_id"])["exit_code"] == 3
    # Provider identity is checked against the operation as well; the row alone is edited here.
    _set(state, **TAMPERS[tamper](body))
    with pytest.raises(Conflict) as error:
        store.get_run_receipt(owner, checkpoint["operation_id"])
    _assert_closed(error)
    with pytest.raises(Conflict) as error:
        _report_unresolved(state, worker, grant, checkpoint, body, "again")
    _assert_closed(error)


def test_a_schemaless_payload_is_rehashed_but_not_interpreted(tmp_path: Path) -> None:
    state, owner, worker, grant, lease, checkpoint = _observed_fixture(tmp_path)
    body = _run_body(lease, payload_overrides={"exit_code": 9})
    _report_unresolved(state, worker, grant, checkpoint, body)
    store = ExecutionRunReceiptStore(state)
    read = store.get_run_receipt(owner, checkpoint["operation_id"])
    assert read["exit_code"] == 3 and read["receipt_payload"]["exit_code"] == 9
    _set(state, receipt_payload_json=_payload_text(body, note=SENTINEL))
    with pytest.raises(Conflict) as error:
        store.get_run_receipt(owner, checkpoint["operation_id"])
    _assert_closed(error)


def test_only_a_caller_who_may_read_the_receipt_learns_that_it_is_broken(tmp_path: Path) -> None:
    state, _, worker, grant, lease, checkpoint = _observed_fixture(tmp_path)
    body = _worker_body(state, grant, lease)
    _report_unresolved(state, worker, grant, checkpoint, body)
    _set(state, receipt_payload_json=_payload_text(body, note=SENTINEL))
    app = create_app(state)
    app.include_router(run_receipt_router)
    client = TestClient(app)
    path = f"/external-operations/{checkpoint['operation_id']}/run-receipt"
    owner = client.get(path, headers={"Authorization": f"Bearer {_owner_token(state)}"})
    assert owner.status_code == 409
    assert CODE in owner.text and SENTINEL not in owner.text
    other = _other_tenant_headers(state)
    hidden = client.get(path, headers=other)
    absent = client.get(f"/external-operations/{'0' * 32}/run-receipt", headers=other)
    assert hidden.status_code == absent.status_code == 404
    assert hidden.json() == absent.json()
