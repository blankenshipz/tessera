"""A trim whose rows are committed does not fail because its receipt cannot be written."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_db_idempotency_trim import _backup, _finish, _rows
from test_db_idempotency_trim import route as route  # noqa: PLC0414 - the fixture

from tessera_control import db_idempotency_trim as trim
from tessera_control import storage_retention
from tessera_control.cli import main as cli_main
from tessera_control.store import StoreError


def _fail_after_the_temporary_file(directory: Path, name: str, _receipt) -> None:
    directory.mkdir(mode=0o700, exist_ok=True)
    (directory / f".{name}.tmp").write_text("{")
    raise PermissionError(13, "Permission denied", str(directory / name))


def test_receipt_failure_after_a_trim_is_reported_not_raised(
    route, tmp_path, monkeypatch, capsys
) -> None:
    _finish(route)
    bundle = _backup(route, tmp_path)
    before = _rows(route)
    monkeypatch.setattr(storage_retention, "_write_receipt", _fail_after_the_temporary_file)
    arguments = ["db", "trim-idempotency", "--state-dir", str(route.state_dir), "--apply"]
    monkeypatch.setattr("sys.argv", ["tessera", *arguments, "--backup", str(bundle)])
    assert cli_main() == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert result["status"] == "trimmed"
    assert result["rows_committed"] == route.legacy
    assert result["receipt_written"] is False
    assert result["receipt_error"] == "PermissionError"
    assert str(tmp_path) not in out
    assert _rows(route) != before
    assert list((route.state_dir / trim.RECEIPT_DIR).iterdir()) == []


def test_written_receipt_says_so(route, tmp_path) -> None:
    _finish(route)
    receipt = trim.trim_idempotency(
        route.state_dir, apply=True, backup=_backup(route, tmp_path), batch_bytes=1
    )
    assert receipt["receipt_written"] is True and "receipt_error" not in receipt
    [written] = (route.state_dir / trim.RECEIPT_DIR).iterdir()
    assert json.loads(written.read_text()) == receipt


@pytest.mark.parametrize("receipt_fails", [False, True])
def test_the_trims_own_error_is_the_one_raised(
    route, tmp_path, monkeypatch, receipt_fails: bool
) -> None:
    _finish(route)
    bundle = _backup(route, tmp_path)

    def broken(*_args):
        raise StoreError("Simulated trim failure.")

    monkeypatch.setattr(trim, "_held_in_backup", broken)
    if receipt_fails:
        monkeypatch.setattr(storage_retention, "_write_receipt", _fail_after_the_temporary_file)
    with pytest.raises(StoreError, match="Simulated trim failure"):
        trim.trim_idempotency(route.state_dir, apply=True, backup=bundle)
    written = list((route.state_dir / trim.RECEIPT_DIR).iterdir())
    if receipt_fails:
        assert written == []
    else:
        assert json.loads(written[0].read_text())["status"] == "failed"
