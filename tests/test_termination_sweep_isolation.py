"""The termination sweep holds a grant for good only on evidence that is wrong, not on evidence
it could not read, and one bad grant never stops the others. Fake Docker and channel only."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_termination_evidence_reconcile import FakeDocker

from tessera_worker import termination_evidence as te
from tessera_worker.control_channel import ControlChannelError

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
JOURNAL = "runtime-observations.sqlite3"


class Channel:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict, str]] = []
        self.error: Exception | None = None

    def post(self, path, body, key):
        self.posts.append((path, body, key))
        if self.error is not None:
            raise self.error
        return {}


class Bench:
    """A few ended grants on disk, a clock the test moves, and the real sweep."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "grants"
        self.docker = FakeDocker()
        self.channel = Channel()
        self.now = 0.0
        self.sweeper = te.TerminationEvidenceSweep(
            self.channel,
            run=lambda arguments: self.docker(arguments),
            clock=lambda: self.now,
            wall_clock=lambda: NOW + timedelta(seconds=self.now),
            poll_seconds=1.0,
        )

    def grant(self, name: str, *, reports: bool = True) -> Path:
        """A grant whose container is gone; with ``reports``, control accepted its identity."""
        grant_dir = self.root / name
        runtime = grant_dir / "workspace" / "runtime"
        runtime.mkdir(parents=True)
        operation = hashlib.sha256(name.encode()).hexdigest()[:32]
        package = {
            "lease_id": f"lease_{name}",
            "epoch": 2,
            "operation_id": operation,
            "plan_digest": "a" * 64,
        }
        (runtime / "runtime.json").write_text(json.dumps({"control": {"package": package}}))
        self.journal(grant_dir, [f"container-{name}"] if reports else [])
        return grant_dir

    @staticmethod
    def journal(grant_dir: Path, provider_ids: list) -> None:
        runtime = grant_dir / "workspace" / "runtime"
        operation = json.loads((runtime / "runtime.json").read_text())["control"]["package"]
        connection = sqlite3.connect(runtime / JOURNAL)
        connection.execute(
            """CREATE TABLE reports (operation_id TEXT, provider_id TEXT, completed INTEGER,
            observed_state TEXT, termination_confirmed INTEGER)"""
        )
        connection.executemany(
            "INSERT INTO reports VALUES (?, ?, 1, 'running', 0)",
            [(operation["operation_id"], provider_id) for provider_id in provider_ids],
        )
        connection.commit()
        connection.close()

    def sweep(self, *grant_dirs: Path) -> dict[str, tuple[str, str]]:
        results = self.sweeper.sweep(grant_dirs)
        return {item["grant_id"]: (item["status"], item["reason"]) for item in results}

    def pass_backoff(self) -> None:
        self.now += te.BACKOFF_MAX_SECONDS + 1


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path)


def _runtime(grant_dir: Path) -> Path:
    return grant_dir / "workspace" / "runtime"


def _marker(grant_dir: Path) -> dict:
    return json.loads((grant_dir / te.MARKER).read_text())


def _identity(grant_dir: Path) -> te.Identity:
    return te.load_identity(_runtime(grant_dir))


def _fail_descriptor_open(monkeypatch, error: OSError) -> None:
    real = os.open

    def failing(path, *args, **kwargs):
        if str(path).endswith("runtime.json"):
            raise error
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", failing)


REPORTED = ("reported", "container_absent")


# -- unreadable now: retried -------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EACCES, "denied"),
        OSError(errno.EIO, "io"),
        FileNotFoundError(errno.ENOENT, "gone"),
    ],
    ids=["permission", "io", "missing"],
)
def test_an_unreadable_descriptor_backs_off_and_is_read_again(bench, monkeypatch, error):
    grant = bench.grant("a")
    with monkeypatch.context() as patch:
        _fail_descriptor_open(patch, error)
        assert bench.sweep(grant) == {"a": ("held", "descriptor_unreadable")}
        marker = _marker(grant)
        assert marker["final"] is False and marker["error"] == type(error).__name__
        assert not te.settled(grant)
        assert bench.sweep(grant) == {}  # backed off, not re-read at once
    bench.pass_backoff()
    assert bench.sweep(grant) == {"a": REPORTED}
    assert te.settled(grant)


def test_an_old_final_unreadable_marker_no_longer_holds_the_grant(bench):
    grant = bench.grant("a")
    (grant / te.MARKER).write_text(
        json.dumps({"status": "held", "reason": "descriptor_unreadable", "final": True})
    )
    assert not te.settled(grant)
    assert bench.sweep(grant) == {"a": REPORTED}


def test_a_missing_journal_is_held_until_it_returns(bench):
    grant = bench.grant("a")
    journal = _runtime(grant) / JOURNAL
    journal.rename(journal.with_suffix(".away"))
    assert bench.sweep(grant) == {"a": ("held", "journal_missing")}
    assert _marker(grant)["final"] is False and bench.channel.posts == []
    journal.with_suffix(".away").rename(journal)
    bench.pass_backoff()
    assert bench.sweep(grant) == {"a": REPORTED}


def test_a_missing_journal_does_not_hide_an_exited_container(bench):
    grant = bench.grant("a")
    (_runtime(grant) / JOURNAL).unlink()
    bench.docker.add(_identity(grant), "container-a", "exited", 3)
    assert bench.sweep(grant) == {"a": ("reported", "container_exited")}
    assert bench.channel.posts[0][1]["exit_code"] == 3


def test_a_locked_journal_is_retried(bench, monkeypatch):
    grant = bench.grant("a")
    with monkeypatch.context() as patch:

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        patch.setattr(sqlite3, "connect", locked)
        assert bench.sweep(grant) == {"a": ("held", "journal_unreadable")}
    marker = _marker(grant)
    assert marker["final"] is False and marker["error"] == "OperationalError"
    bench.pass_backoff()
    assert bench.sweep(grant) == {"a": REPORTED}


def test_a_journal_without_its_table_is_not_called_malformed(bench):
    grant = bench.grant("a")
    (_runtime(grant) / JOURNAL).write_bytes(b"")
    assert bench.sweep(grant) == {"a": ("held", "journal_unreadable")}
    assert _marker(grant)["final"] is False


# -- malformed: final --------------------------------------------------------------------------


def _link(path: Path) -> None:
    target = path.with_suffix(".target")
    path.rename(target)
    path.symlink_to(target)


def _directory(path: Path) -> None:
    path.unlink()
    path.mkdir()


@pytest.mark.parametrize(
    "spoil",
    [
        _link,
        _directory,
        lambda path: path.write_text("{"),
        lambda path: path.write_bytes(b"\xff\xfe\x00"),
        lambda path: path.write_text("[]"),
        lambda path: path.write_text(json.dumps({"control": {"package": {"lease_id": "x"}}})),
        lambda path: path.write_text(path.read_text().replace('"epoch": 2', '"epoch": "2"')),
        lambda path: path.write_bytes(b" " * (te.MAX_DESCRIPTOR_BYTES + 1)),
    ],
    ids=["symlink", "directory", "json", "encoding", "shape", "fields", "type", "size"],
)
def test_a_malformed_descriptor_is_final(bench, spoil):
    grant = bench.grant("a")
    spoil(_runtime(grant) / "runtime.json")
    assert bench.sweep(grant) == {"a": ("held", "descriptor_malformed")}
    assert _marker(grant)["final"] is True and te.settled(grant)
    bench.pass_backoff()
    assert bench.sweep(grant) == {}
    assert te.read_identity(_runtime(grant)) is None


@pytest.mark.parametrize(
    "spoil",
    [_link, _directory, lambda path: path.write_bytes(b"not a database " * 200)],
    ids=["symlink", "directory", "content"],
)
def test_a_malformed_journal_is_final(bench, spoil):
    grant = bench.grant("a")
    spoil(_runtime(grant) / JOURNAL)
    assert bench.sweep(grant) == {"a": ("held", "journal_malformed")}
    assert _marker(grant)["final"] is True and te.settled(grant)
    assert bench.docker.calls == [] and bench.channel.posts == []


def test_a_journal_with_a_non_text_identity_is_malformed(bench):
    grant = bench.grant("a")
    (_runtime(grant) / JOURNAL).unlink()
    bench.journal(grant, [b"\x00\x01"])
    assert bench.sweep(grant) == {"a": ("held", "journal_malformed")}


def test_a_readable_journal_without_an_identity_stays_final(bench):
    grant = bench.grant("a", reports=False)
    assert bench.sweep(grant) == {"a": ("held", "container_identity_unrecorded")}
    assert _marker(grant)["final"] is True and te.settled(grant)


# -- one grant does not stop the others --------------------------------------------------------


def test_a_raising_grant_is_held_and_the_rest_are_reported(bench):
    grants = [bench.grant(name) for name in "abc"]
    docker, broken = bench.docker, _identity(grants[1]).container_name

    def raising(arguments):
        if arguments[3] in {"container-b", broken}:
            raise RuntimeError("private detail")
        return docker(arguments)

    bench.docker = raising
    assert bench.sweep(*grants) == {
        "a": REPORTED,
        "b": ("held", "check_failed"),
        "c": REPORTED,
    }
    marker = _marker(grants[1])
    assert marker["final"] is False and marker["error"] == "RuntimeError"
    assert "private detail" not in json.dumps(marker)
    assert bench.sweep(*grants) == {}  # b backs off
    bench.docker = docker
    bench.pass_backoff()
    assert bench.sweep(*grants) == {"b": REPORTED}


def test_an_unwritable_marker_holds_only_its_grant_and_still_backs_off(bench, monkeypatch):
    first, second = bench.grant("a", reports=False), bench.grant("b")
    real = te._write_private

    def failing(directory, name, document):
        if directory == first:
            raise OSError(errno.ENOSPC, "full")
        real(directory, name, document)

    monkeypatch.setattr(te, "_write_private", failing)
    assert bench.sweep(first, second) == {"a": ("held", "check_failed"), "b": REPORTED}
    assert bench.sweep(first, second) == {}


@pytest.mark.parametrize("kind", ["raising", "remote"])
def test_a_full_sweep_of_stuck_grants_lets_the_next_one_through(bench, kind):
    stuck = [bench.grant(f"a{index}") for index in range(te.MAX_PER_SWEEP)]
    good = bench.grant("z")
    if kind == "remote":
        for grant in stuck:
            (_runtime(grant) / "provider-dispatch.sqlite3").touch()
        expected = ("skipped", "remote_provider")
    else:
        for grant in stuck:
            (grant / te.INTENT).mkdir()  # cannot be unlinked as a file
        expected = ("held", "check_failed")
    assert bench.sweep(*stuck, good) == {grant.name: expected for grant in stuck}
    assert bench.sweep(*stuck, good) == {"z": REPORTED}


# -- saved intents -----------------------------------------------------------------------------


def _saved_intent(grant_dir: Path, **payload) -> dict:
    identity = _identity(grant_dir)
    return {
        "operation_id": identity.operation_id,
        "key": "saved-key",
        "payload": {
            "lease_id": identity.lease_id,
            "expected_epoch": identity.epoch,
            "operation_id": identity.operation_id,
            "observed_state": "exited",
            "observed_at": "2025-01-01T00:00:00+00:00",
            "provider_id": f"container-{grant_dir.name}",
            "termination_confirmed": True,
            "exit_code": 9,
        }
        | payload,
    }


def _write_intent(grant_dir: Path, intent) -> None:
    (grant_dir / te.INTENT).write_text(json.dumps(intent))


def _without(intent: dict, name: str) -> dict:
    return {key: value for key, value in intent.items() if key != name}


@pytest.mark.parametrize("basis", ["exit_code", "absent"])
def test_a_valid_saved_intent_is_replayed_unchanged(bench, basis):
    grant = bench.grant("a")
    intent = _saved_intent(grant)
    if basis == "absent":
        del intent["payload"]["exit_code"]
        intent["payload"]["termination_evidence"] = te.CONTAINER_ABSENT
    _write_intent(grant, intent)
    assert bench.sweep(grant)["a"][0] == "reported"
    assert bench.channel.posts == [(te.OBSERVATION_PATH, intent["payload"], "saved-key")]
    assert bench.docker.calls == []


@pytest.mark.parametrize(
    "change",
    [
        lambda intent: _without(intent, "payload"),
        lambda intent: _without(intent, "key"),
        lambda intent: intent | {"key": 7},
        lambda intent: intent | {"payload": []},
        lambda intent: intent | {"operation_id": "f" * 32},
        lambda intent: [intent],
    ],
    ids=["no-payload", "no-key", "key-type", "payload-type", "operation", "not-a-dict"],
)
def test_a_malformed_saved_intent_is_observed_again(bench, change):
    grant = bench.grant("a")
    _write_intent(grant, change(_saved_intent(grant)))
    assert bench.sweep(grant) == {"a": REPORTED}
    ((_, payload, key),) = bench.channel.posts
    assert payload["observed_at"] == NOW.isoformat() and key != "saved-key"


@pytest.mark.parametrize(
    "payload",
    [
        {"lease_id": "lease_other"},
        {"expected_epoch": 1},
        {"expected_epoch": 2.0},
        {"operation_id": "f" * 32},
        {"observed_state": "running"},
        {"termination_confirmed": 1},
        {"provider_id": None},
        {"observed_at": "yesterday"},
        {"exit_code": None},
        {"exit_code": True},
        {"termination_evidence": te.CONTAINER_ABSENT},
        {"termination_evidence": "provider_group_stopped"},
    ],
    ids=lambda payload: "-".join(f"{key}={value}" for key, value in payload.items()),
)
def test_a_mismatched_saved_payload_is_never_posted(bench, payload):
    grant = bench.grant("a")
    _write_intent(grant, _saved_intent(grant, **payload))
    bench.docker.add(_identity(grant), "container-a", "running", 0, running=True)
    assert bench.sweep(grant) == {"a": ("held", "container_may_run")}
    assert bench.channel.posts == [] and not (grant / te.INTENT).exists()


def test_a_lost_reply_replays_the_same_payload_and_key(bench):
    grant = bench.grant("a")
    bench.channel.error = ControlChannelError("no reply")
    assert bench.sweep(grant) == {"a": ("held", "delivery_pending")}
    bench.channel.error = None
    bench.pass_backoff()
    assert bench.sweep(grant) == {"a": REPORTED}
    assert bench.channel.posts[0] == bench.channel.posts[1]


def test_a_marker_failure_after_delivery_replays_the_same_key(bench, monkeypatch):
    grant = bench.grant("a")
    real = te._write_private

    def failing(directory, name, document):
        if name == te.MARKER:
            raise OSError(errno.ENOSPC, "full")
        real(directory, name, document)

    with monkeypatch.context() as patch:
        patch.setattr(te, "_write_private", failing)
        assert bench.sweep(grant) == {"a": ("held", "check_failed")}
    bench.pass_backoff()
    assert bench.sweep(grant) == {"a": REPORTED}
    assert bench.channel.posts[0] == bench.channel.posts[1]
    assert not (grant / te.INTENT).exists()
