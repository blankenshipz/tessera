"""The guardian's container-log read keeps a redacted, bounded diagnostic and names why a read
failed (ADR 0262). Fakes only: no provider, no network, no credentials."""

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

from test_salad_nonzero_exit import _Guardian, _Service

from tessera_control.salad_container_log import (
    container_output_diagnostic,
    summarize_container_log,
    unavailable,
)
from tessera_control.salad_exit_watch import container_log_failure_reason
from tessera_control.salad_safety_service import ProviderUnknown
from tessera_control.stage_output_diagnostic import (
    MAX_TAIL_BYTES,
    closed_diagnostic,
    diagnostic_record,
    unavailable_record,
)

FAKE_HOME = os.path.join(os.sep, "home", "someone")
SECRETS = [
    "api_key=abcd1234efgh5678",
    "Authorization: Bearer abc.def.ghijklmnop",
    "sk-live0123456789abcdef",
    f"{FAKE_HOME}/private/run.py",
    "password is hunter2",
]


def _items(lines):
    """A provider page of log entries, newest first (as the API answers)."""
    return [{"text_log": line} for line in reversed(lines)]


# -- the record ----------------------------------------------------------------------------


def test_the_diagnostic_redacts_secret_token_and_path_shapes():
    record = container_output_diagnostic(_items(["start", *SECRETS, "Traceback: boom"]))
    assert closed_diagnostic(record) == record
    assert record["evidence"] is False and record["counted_as_output"] is False
    assert record["untrusted"] is True and record["stream"] == "combined"
    text = record["text"]
    for leaked in ("abcd1234efgh5678", "ghijklmnop", "sk-live", "someone", "hunter2"):
        assert leaked not in text
    assert text.splitlines()[0] == "start" and text.splitlines()[-1] == "Traceback: boom"


def test_the_diagnostic_is_bounded_to_64_kib_and_keeps_the_newest_lines():
    lines = [f"step {i:06d} loss 0.5" for i in range(20000)]  # ~400 KiB
    record = diagnostic_record("salad_container_log", "combined", "\n".join(lines))
    assert len(record["text"]) <= MAX_TAIL_BYTES
    assert record["truncated"] is True and record["bytes_seen"] > MAX_TAIL_BYTES
    assert record["text"].splitlines()[-1] == lines[-1]
    assert closed_diagnostic(record) == record
    # A forged or oversized record is not the closed shape.
    assert closed_diagnostic(dict(record, text=record["text"] + "x")) is None
    assert closed_diagnostic(dict(record, evidence=True)) is None


def test_a_malformed_page_is_a_closed_reason_never_an_exception():
    assert container_output_diagnostic({"items": 1})["reason"] == "malformed_response"
    assert container_output_diagnostic([])["outcome"] == "empty"


def test_failure_reasons_are_closed_tokens():
    assert container_log_failure_reason(ProviderUnknown(None, "rate_limited")) == (
        "log_quota_exhausted"
    )
    assert container_log_failure_reason(ProviderUnknown("provider_unavailable")) == (
        "provider_unavailable"
    )
    assert container_log_failure_reason(TimeoutError()) == "provider_unavailable"
    assert container_log_failure_reason(ValueError("credential_unavailable")) == (
        "credential_unavailable"
    )
    assert container_log_failure_reason(ProviderUnknown("malformed_response")) == (
        "malformed_response"
    )
    assert container_log_failure_reason(ProviderUnknown("group_gone")) == "container_gone"
    assert container_log_failure_reason(KeyError("x")) == "read_failed"


# -- the guardian's read -------------------------------------------------------------------


def _watch(tmp_path, answers):
    """A service whose ``read_logs`` sends answer from ``answers`` (an exception is raised)."""
    service = _Service(_Guardian(), [])
    service._diagnostics_dir = tmp_path / "diagnostics"
    sends, sleeps, kept = [], [], []

    def send(row, action, provider_id):
        sends.append(action)
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return SimpleNamespace(observation=answer)

    service._bounded_send = send
    service._container_log_sleep = sleeps.append
    service.guardian.claim_container_log_read = lambda op: True
    service.guardian.record_container_log = lambda op, value: kept.append(value)
    service.db.execute = lambda *a, **k: SimpleNamespace(fetchone=lambda: None)
    return service, sends, sleeps, kept


def _finish(service):
    deadline = time.monotonic() + 5
    while not service._container_log_done and time.monotonic() < deadline:
        time.sleep(0.01)
    service._drain_container_logs()


def _answer(lines):
    items = _items(lines)
    return dict(
        container_log=summarize_container_log(items),
        container_output=container_output_diagnostic(items),
    )


def _written(tmp_path):
    path = tmp_path / "diagnostics" / "op.container_output.json"
    body = json.loads(path.read_text())
    assert body["evidence"] is False and path.stat().st_mode & 0o077 == 0
    return body["records"][0]


def test_a_read_keeps_the_tail_for_the_receipt_and_the_diagnostic_in_private(tmp_path):
    service, sends, sleeps, kept = _watch(tmp_path, [_answer(["boom", SECRETS[0]])])
    service._read_container_log(service.row)
    _finish(service)
    assert sends == ["read_logs"] and sleeps == []
    # The receipt's tail is unchanged: the closed 20-line shape, never the diagnostic.
    assert kept[0]["outcome"] == "read" and "evidence" not in kept[0]
    record = _written(tmp_path)
    assert record["outcome"] == "read" and "abcd1234efgh5678" not in record["text"]


def test_a_transient_failure_is_retried_once_and_names_its_reason(tmp_path):
    failure = ProviderUnknown("provider_unavailable", "timeout")
    service, sends, sleeps, kept = _watch(tmp_path, [failure, failure])
    service._read_container_log(service.row)
    _finish(service)
    assert sends == ["read_logs", "read_logs"] and sleeps == [60.0]
    assert kept == [unavailable("read_failed")]  # the receipt's closed token is unchanged
    assert _written(tmp_path) == unavailable_record(
        "salad_container_log", "combined", "provider_unavailable"
    )


def test_an_empty_answer_after_the_stop_is_read_again_once(tmp_path):
    service, sends, sleeps, kept = _watch(tmp_path, [_answer([]), _answer(["late line"])])
    service._read_container_log(service.row)
    _finish(service)
    assert sends == ["read_logs", "read_logs"] and sleeps == [60.0]
    assert kept[0]["lines"] == ["late line"]
    assert _written(tmp_path)["text"] == "late line"


def test_a_rate_limit_is_final_and_never_retried(tmp_path):
    service, sends, sleeps, kept = _watch(tmp_path, [ProviderUnknown(None, "rate_limited")])
    service._read_container_log(service.row)
    _finish(service)
    assert sends == ["read_logs"] and sleeps == []
    assert kept == [unavailable("log_quota_exhausted")]
    assert _written(tmp_path)["reason"] == "log_quota_exhausted"


def test_a_credential_failure_is_final_and_named(tmp_path):
    service, sends, sleeps, _kept = _watch(tmp_path, [ValueError("credential_unavailable")])
    service._read_container_log(service.row)
    _finish(service)
    assert sends == ["read_logs"] and sleeps == []
    assert _written(tmp_path)["reason"] == "credential_unavailable"


def test_a_sealed_run_never_writes_a_diagnostic_text(tmp_path):
    service, sends, _sleeps, kept = _watch(tmp_path, [])
    service.row = dict(service.row, data_class_sealed=1)
    service._read_container_log(service.row)
    service._drain_container_logs()
    assert sends == [] and kept == [unavailable("data_class_sealed")]
    assert not (tmp_path / "diagnostics").exists()


def test_sealed_after_the_read_began_writes_only_the_sealed_reason(tmp_path):
    service, _sends, _sleeps, kept = _watch(tmp_path, [_answer([SECRETS[2]])])
    service._operation_sealed = lambda operation: True
    service._read_container_log(service.row)
    _finish(service)
    assert kept == [unavailable("data_class_sealed")]
    assert _written(tmp_path)["reason"] == "data_class_sealed"
