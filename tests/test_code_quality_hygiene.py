"""Failed opens release what they opened; broad handlers keep their contract and leave a trace."""

from __future__ import annotations

import errno
import logging
import os
import socket
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from tessera_control import (
    address_family,
    campaign_metric_backfill,
    code_review_runner,
    control_stall,
    db_compact,
    db_idempotency_trim,
    recovery,
    salad_custody,
    salad_group_cleanup,
    salad_guardian,
    storage_retention_backups,
    store,
)
from tessera_control.guardian_record_reader import GuardianReaderSet, HttpsGuardianRecordReader
from tessera_control.salad_presend import HostResourceError, ResolveError
from tessera_control.salad_safety_service import SaladSafetyService, open_with_retry


@pytest.fixture
def opened(monkeypatch):
    """Every connection opened from here on; a statement containing ``fail_on`` raises."""
    real = sqlite3.connect
    state = SimpleNamespace(connections=[], fail_on=None)

    class Recording(sqlite3.Connection):
        def _check(self, sql):
            if state.fail_on is not None and state.fail_on in sql:
                raise sqlite3.OperationalError("disk I/O error")

        def execute(self, sql, *args):
            self._check(sql)
            return super().execute(sql, *args)

        def executescript(self, sql):
            self._check(sql)
            return super().executescript(sql)

    def connect(*args, **kwargs):
        connection = real(*args, factory=Recording, **kwargs)
        state.connections.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect)
    return state


def assert_all_closed(connections):
    assert connections
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.total_changes  # noqa: B018 - refused only by a closed connection


@pytest.fixture
def private_dir(tmp_path):
    tmp_path.chmod(0o700)
    return tmp_path


# -- failed opens ----------------------------------------------------------------------------


@pytest.mark.parametrize("pragma", ["trusted_schema", "synchronous", "journal_mode"])
def test_private_database_closes_its_connection_when_a_pragma_fails(private_dir, opened, pragma):
    opened.fail_on = pragma
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        salad_custody.private_database(private_dir / "custody.db")
    assert_all_closed(opened.connections)


@pytest.mark.parametrize("statement", ["CREATE TABLE", "PRAGMA table_info", "user_version=1"])
def test_custody_closes_its_connection_when_the_schema_step_fails(private_dir, opened, statement):
    opened.fail_on = statement
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        salad_custody.SaladCustody(private_dir / "custody.db")
    assert_all_closed(opened.connections)
    opened.fail_on = None  # the interrupted open is unstamped and is completed by the next one
    custody = salad_custody.SaladCustody(private_dir / "custody.db")
    assert custody.db.execute("PRAGMA user_version").fetchone() == (1,)
    custody.db.close()


@pytest.mark.parametrize(
    "module, helper, fail_on",
    [
        (store, "_connect", "journal_size_limit"),
        (db_compact, "_open", "busy_timeout"),
        (campaign_metric_backfill, "open_read_only", "query_only"),
        (salad_group_cleanup, "open_readonly", "query_only"),
    ],
)
def test_open_helpers_close_their_connection_when_setup_fails(
    tmp_path, opened, module, helper, fail_on
):
    path = tmp_path / "control.db"
    sqlite3.connect(path).close()
    opened.fail_on = fail_on
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        getattr(module, helper)(path)
    assert_all_closed(opened.connections)


def test_the_trim_snapshot_closes_its_connection_when_setup_fails(tmp_path, opened):
    sqlite3.connect(tmp_path / recovery.BACKUP_DATABASE).close()
    opened.fail_on = "query_only"
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        db_idempotency_trim._snapshot(tmp_path)
    assert_all_closed(opened.connections)


def test_a_backup_closes_its_source_when_the_destination_cannot_open(tmp_path, opened, monkeypatch):
    sqlite3.connect(tmp_path / store.DATABASE_NAME).close()

    def refuse(_path):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(recovery, "_connect", refuse)
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        recovery._write_bundle(tmp_path, tmp_path)
    assert len(opened.connections) == 2
    assert_all_closed(opened.connections)


# -- the guardian's owner lock ---------------------------------------------------------------


def _guardian(path):
    return salad_guardian.SaladGuardian(path, custody=None, observe=None, stop=None)


def test_a_locked_guardian_database_does_not_block_the_startup_retry(private_dir, opened):
    path = private_dir / "guardian.db"
    opened.fail_on = "UPDATE assignments"
    busy = sqlite3.OperationalError("database is locked")
    attempts = []

    def build():
        attempts.append(1)
        try:
            return _guardian(path)
        except sqlite3.OperationalError:
            raise busy from None

    def release(_seconds):
        opened.fail_on = None

    # Before the fix the second attempt raised ValueError("guardian_already_owned").
    guardian = open_with_retry(build, sleep=release)
    try:
        assert len(attempts) == 2
        assert_all_closed(opened.connections[:-1])
        with pytest.raises(ValueError, match="guardian_already_owned"):
            _guardian(path)  # a live owner still excludes any other
    finally:
        guardian.close()


def test_a_guardian_that_cannot_open_its_lock_file_closes_its_database(private_dir, opened):
    path = private_dir / "guardian.db"
    (private_dir / "guardian.db.lock").symlink_to(private_dir / "elsewhere")
    with pytest.raises(OSError):
        _guardian(path)
    assert_all_closed(opened.connections)


def test_a_partly_built_service_releases_the_guardian_owner_lock(private_dir, opened):
    path = private_dir / "guardian.db"
    service = SaladSafetyService.__new__(SaladSafetyService)
    service.guardian = _guardian(path)
    service.custody = salad_custody.SaladCustody(private_dir / "custody.db")
    service.db = salad_custody.private_database(private_dir / "service.db")
    service._close_partial()
    assert_all_closed(opened.connections)
    _guardian(path).close()


# -- connect_within --------------------------------------------------------------------------


def _assert_clean(error, stage, raised_in):
    assert error.presend_stage == stage
    assert error.__cause__ is None and error.__context__ is None
    names, frame = [], error.__traceback__
    while frame is not None:
        names.append(frame.tb_frame.f_code.co_name)
        frame = frame.tb_next
    assert names.count("connect_within") == 1  # re-raised in place, not raised a second time
    assert names[names.index("connect_within") + 1] == raised_in


@pytest.mark.parametrize(
    "failure",
    [ResolveError(socket.gaierror(socket.EAI_NONAME, "x")), TimeoutError("resolve_deadline")],
)
def test_a_resolve_failure_is_tagged_and_raised_as_itself(monkeypatch, failure):
    def failing_resolve(*_args):
        raise failure

    monkeypatch.setattr(address_family, "resolve", failing_resolve)
    with pytest.raises(type(failure)) as caught:
        address_family.connect_within("h", 443, 10.0, preference="auto", clock=lambda: 0.0)
    assert caught.value is failure
    _assert_clean(failure, "resolve", "failing_resolve")


def test_a_connect_failure_is_tagged_and_raised_as_itself(monkeypatch):
    failure = ConnectionRefusedError(errno.ECONNREFUSED, "refused")

    def factory(_family, _kind):
        raise failure

    address = (socket.AF_INET, ("192.0.2.1", 443))
    monkeypatch.setattr(address_family, "resolve", lambda *_args: [address])
    with pytest.raises(ConnectionRefusedError) as caught:
        address_family.connect_within(
            "h", 443, 10.0, preference="auto", clock=lambda: 0.0, socket_factory=factory
        )
    assert caught.value is failure
    assert failure.attempted_families == ("ipv4",)
    _assert_clean(failure, "connect", "race")


def test_an_earlier_stage_tag_and_an_explicit_cause_survive(monkeypatch):
    cause = ValueError("root")
    failure = OSError("wrapped")
    failure.presend_stage = "tls"

    def failing_resolve(*_args):
        raise failure from cause

    monkeypatch.setattr(address_family, "resolve", failing_resolve)
    with pytest.raises(OSError):
        address_family.connect_within("h", 443, 10.0, preference="auto", clock=lambda: 0.0)
    assert failure.presend_stage == "tls"
    assert failure.__cause__ is cause


def test_a_host_resource_failure_is_not_tagged(monkeypatch):
    failure = HostResourceError(RuntimeError("no thread"))

    def failing_resolve(*_args):
        raise failure

    monkeypatch.setattr(address_family, "resolve", failing_resolve)
    with pytest.raises(HostResourceError):
        address_family.connect_within("h", 443, 10.0, preference="auto", clock=lambda: 0.0)
    assert not hasattr(failure, "presend_stage")


# -- broad handlers --------------------------------------------------------------------------


def test_guardian_reads_stay_none_and_log_only_the_error_type(caplog):
    def refuse(_body):
        raise RuntimeError("token=secret")

    reader = HttpsGuardianRecordReader(SimpleNamespace(_call=refuse))
    reservation = "a" * 64
    with caplog.at_level(logging.DEBUG, logger="tessera_control.guardian_record_reader"):
        assert reader.read(reservation) is None
        assert reader.delete_settled_group(reservation) is None
        assert reader.read_final(reservation) is None
        assert reader.holds(reservation) is None
        readers = [SimpleNamespace(holds=refuse), SimpleNamespace(holds=refuse)]
        assert GuardianReaderSet(readers).owner(reservation) is None
    assert len(caplog.records) == 5
    assert all(record.levelno == logging.DEBUG for record in caplog.records)
    assert "RuntimeError" in caplog.text and "secret" not in caplog.text


def test_unreadable_stall_input_never_raises(caplog):
    with caplog.at_level(logging.DEBUG, logger="tessera_control.control_stall"):
        assert control_stall.note("x", 1.0) is None
        assert control_stall.note_monotonic("x", 1.0) is None
        assert control_stall.stalled_seconds("x", 1.0) == 0.0
    assert len(caplog.records) == 3


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired("child", 5), OSError("pipe"), ValueError("closed file")]
)
def test_a_killed_child_whose_pipes_do_not_drain_is_still_a_timeout(monkeypatch, error):
    failures = [subprocess.TimeoutExpired("child", 1), error]

    def communicate(*_args, **_kwargs):
        raise failures.pop(0)

    process = SimpleNamespace(communicate=communicate, returncode=None, pid=os.getpid())
    monkeypatch.setattr(code_review_runner.subprocess, "Popen", lambda *_a, **_k: process)
    monkeypatch.setattr(code_review_runner, "job_spec", lambda *_args: {})
    killed = []
    model = code_review_runner.SubprocessReviewModel.__new__(
        code_review_runner.SubprocessReviewModel
    )
    model.argv, model.timeout_seconds, model.credential_name = ["child"], 1, "key"
    monkeypatch.setattr(model, "_kill", killed.append, raising=False)
    outcome = model.run({}, 1)
    assert outcome == code_review_runner.ChildOutcome.vanished("child_timeout")
    assert killed == [process] and not failures


# -- the release check reads every bundle ----------------------------------------------------


def test_every_current_bundle_is_checked_even_after_one_fails(monkeypatch, tmp_path):
    def entry(name, day):
        return SimpleNamespace(path=name, ref=name, created_at=f"2026-12-{day:02}T00:00:00Z")

    entries = [entry("new", 20), entry("b", 10), entry("c", 9), entry("d", 8)]
    module = storage_retention_backups
    monkeypatch.setattr(module, "series_of", lambda _path: module.MAIN_SERIES)
    monkeypatch.setattr(module, "is_current_bundle", lambda _root, _entry: True)
    checked = []

    def check(item):
        checked.append(item.ref)
        return False

    assert module._current_beyond_floor(tmp_path, entries, {"new"}, check) == {}
    assert checked == ["b", "c", "d"]
