from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tessera_control import stage_output_diagnostic as diagnostic
from tessera_worker.cpu import CpuError, CpuObservation, CpuOperation, DockerCpuAdapter, LogReply
from tessera_worker.supervisor import CpuSupervisor, Lease

FAKE_HOME = os.path.join(os.sep, "home", "someone")
IMAGE = "python@sha256:" + "a" * 64
OPERATION = CpuOperation("b" * 32, IMAGE, ("python", "-c", "print(2)"), "c" * 64, 10)
SECRET_LINE = b"token=abcdef0123456789SECRET password=hunter2 key sk-ABCDEF0123456789abcdef"


def adapter_with(reader) -> DockerCpuAdapter:
    return DockerCpuAdapter(frozenset({IMAGE}), run=lambda argv: None, read_logs=reader)  # type: ignore[arg-type,return-value]


def reply(out: bytes = b"", err: bytes = b"", code: int = 0) -> LogReply:
    return LogReply(code, out, err, len(out), len(err))


def test_streams_are_kept_separately_and_never_evidence() -> None:
    calls: list[list[str]] = []

    def reader(argv):
        calls.append(list(argv))
        return reply(b"hello out\n", b"boom err\n")

    records = adapter_with(reader).stage_output(OPERATION)
    assert calls[0][0] == "logs" and "--tail" in calls[0]
    assert calls[0][-1] == OPERATION.container_name
    by_stream = {r["stream"]: r for r in records}
    assert by_stream["stdout"]["text"] == "hello out"
    assert by_stream["stderr"]["text"] == "boom err"
    for record in records:
        assert record["source"] == "local_container"
        assert record["evidence"] is False and record["counted_as_output"] is False
        assert diagnostic.closed_diagnostic(record) is not None


def test_secrets_and_home_paths_are_redacted_in_the_written_file(tmp_path: Path) -> None:
    err = SECRET_LINE + b"\nfile " + FAKE_HOME.encode() + b"/project/x.py failed\n"
    records = adapter_with(lambda argv: reply(b"", err)).stage_output(OPERATION)
    path = diagnostic.write_diagnostic(tmp_path / "d", "stage-output-x", records)
    assert path is not None
    body = path.read_text()
    for leaked in ("abcdef0123456789SECRET", "hunter2", "sk-ABCDEF0123456789", FAKE_HOME):
        assert leaked not in body
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_output_over_200_kib_is_bounded_to_64_kib_and_marked_truncated() -> None:
    big = b"".join(b"line %06d some filler text here\n" % i for i in range(8000))
    assert len(big) > 200 * 1024
    records = adapter_with(lambda argv: reply(big, b"")).stage_output(OPERATION)
    out = next(r for r in records if r["stream"] == "stdout")
    assert len(out["text"]) <= diagnostic.MAX_TAIL_BYTES
    assert out["truncated"] is True
    assert out["text"].endswith("line 007999 some filler text here")
    assert out["bytes_seen"] == len(big)


def test_container_gone_and_read_failure_are_closed_reasons() -> None:
    gone = adapter_with(lambda argv: reply(b"", b"Error: No such container: x\n", 1))
    assert {r["reason"] for r in gone.stage_output(OPERATION)} == {"container_gone"}
    failed = adapter_with(lambda argv: reply(b"", b"daemon unhappy\n", 1))
    assert {r["reason"] for r in failed.stage_output(OPERATION)} == {"read_failed"}

    def raising(argv):
        raise CpuError("Docker reply unavailable.")

    records = adapter_with(raising).stage_output(OPERATION)
    assert [r["stream"] for r in records] == ["stdout", "stderr"]
    assert {r["reason"] for r in records} == {"read_failed"}
    for record in records:
        assert record["evidence"] is False and record["counted_as_output"] is False


class ExitedAdapter:
    """A container that has already exited with a non-zero code."""

    def __init__(self, reader) -> None:
        self.events: list[str] = []
        self.reader = reader

    def observe(self, operation: CpuOperation) -> CpuObservation:
        self.events.append("observe")
        return CpuObservation("exited", "container", 3, True)

    def prepare(self, operation: CpuOperation) -> CpuObservation:
        return self.observe(operation)

    def stage_output(self, operation: CpuOperation) -> list[dict]:
        self.events.append("stage_output")
        return self.reader(operation)

    def remove(self, operation: CpuOperation) -> None:  # never called by the supervisor
        self.events.append("remove")


def run_reconcile(tmp_path: Path, adapter: ExitedAdapter):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    lease = Lease(
        "lease-1",
        OPERATION.operation_id,
        OPERATION.plan_digest,
        1,
        now + timedelta(minutes=5),
        1,
        "p",
    )
    journal = tmp_path / "journal"
    with CpuSupervisor(journal, adapter, lambda _: True, now=lambda: now) as supervisor:
        result = supervisor.drive_once(OPERATION, lease)
        supervisor.reconcile(OPERATION, lease)  # a repeat call must not read the log again
    return journal, result


def test_supervisor_reads_output_once_after_exit_and_records_a_private_file(
    tmp_path: Path,
) -> None:
    def reader(operation):
        return adapter_with(lambda argv: reply(b"fine\n", SECRET_LINE)).stage_output(operation)

    adapter = ExitedAdapter(reader)
    journal, result = run_reconcile(tmp_path, adapter)
    assert result.phase == "terminal" and result.reason == "observed_exited"
    assert adapter.events.count("stage_output") == 1
    assert "remove" not in adapter.events
    assert adapter.events.index("observe") < adapter.events.index("stage_output")
    path = journal / "diagnostics" / f"stage-output-{OPERATION.operation_id}.json"
    body = json.loads(path.read_text())
    assert body["evidence"] is False
    assert {r["stream"] for r in body["records"]} == {"stdout", "stderr"}
    assert "hunter2" not in path.read_text()


def test_capture_failure_does_not_change_the_stage_outcome(tmp_path: Path) -> None:
    def broken(operation):
        raise RuntimeError("log reader exploded")

    adapter = ExitedAdapter(broken)
    journal, result = run_reconcile(tmp_path, adapter)
    assert result.phase == "terminal" and result.reason == "observed_exited"
    assert result.observation.exit_code == 3
    assert not (journal / "diagnostics").exists()
