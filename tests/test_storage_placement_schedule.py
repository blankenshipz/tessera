"""``tessera storage placement-run``: bounded, locked, resumable, with a private receipt.

The backend is the local S3 stand-in over a loopback socket, as in test_stage_output_storage."""

# ruff: noqa: F811
from __future__ import annotations

import configparser
import fcntl
import hashlib
import json
import os
import shlex
import sqlite3
import stat
from pathlib import Path

import pytest
from platform_storage_fixture import (
    R2_PLACEHOLDER_HOST,
    R2_PROFILE,
    R2_SECRET_REFS,
    r2_config,
    r2_state,
    standin_registry,
)
from s3_standin import Fault, s3_standin  # noqa: F401
from test_stage_output_storage import _add_label, _refs, _seed

from tessera_control import (
    maintenance_lock,
    stage_output_storage,
    storage_cli,
    storage_placement_run,
)
from tessera_control.cli import parser
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.stage_output_storage import place_stage_outputs
from tessera_control.storage_placement_run import (
    DIRECTORY,
    MAX_STOPS,
    cursor_path,
    placement_run,
)
from tessera_control.storage_publish import StoragePublisher
from tessera_control.store import initialize_state

UNITS = Path(__file__).resolve().parents[1] / "deploy" / "systemd"
UNIT = "tessera-stage-output-placement"


@pytest.fixture
def world(tmp_path, s3_standin):
    state = r2_state(tmp_path, s3_standin)
    return state, s3_standin, standin_registry(state, s3_standin)


def _run(world, **over):
    state, _standin, registry = world
    return placement_run(state, registry=registry, **over)


def _receipts(state: Path) -> list[Path]:
    return sorted((state / DIRECTORY / "receipts").glob("*.json"))


def _cli(state: Path, *extra: str, registry=None) -> int:
    arguments = parser().parse_args(["storage", "placement-run", "--state-dir", str(state), *extra])
    return storage_cli.run(arguments, registry=registry)


def test_a_run_places_verifies_and_leaves_a_private_receipt(world, capsys):
    state, standin, registry = world
    _seed(state, {"left": b"one", "right": b"two"}, campaign="camp-secret", stage="train-step")
    assert _cli(state, registry=registry) == 0
    printed = capsys.readouterr().out
    receipt = json.loads(printed)
    assert receipt["status"] == "complete" and receipt["exit_code"] == 0
    assert receipt["counts"] == {"verified": 2} and receipt["batches"] == 1
    assert receipt["scanned"] == receipt["attempted"] == 2 and receipt["index_exhausted"]
    assert receipt["started_at"] <= receipt["finished_at"]
    refs = _refs(state)
    assert {(r["state"], r["verify_level"]) for r in refs} == {("active", "sha256")}
    assert len(standin.keys()) == 2
    [path] = _receipts(state)
    assert json.loads(path.read_text()) == receipt
    for item in (state / DIRECTORY).rglob("*"):
        expected = 0o700 if item.is_dir() else 0o600
        assert stat.S_IMODE(item.stat().st_mode) == expected, item
    assert stat.S_IMODE((state / DIRECTORY).stat().st_mode) == 0o700
    text = printed + "".join(p.read_text() for p in (state / DIRECTORY).rglob("*.json"))
    for private in (
        standin.endpoint,
        standin.bucket,
        standin.access_key_id,
        standin.secret,
        R2_PLACEHOLDER_HOST,
        *R2_SECRET_REFS,
        *standin.signatures_seen(),
        *(r["object_key"] for r in refs),
        *(r["tenant_namespace"] for r in refs),
        "garage",
        "http",
        "camp-secret",
        "train-step",
        str(state),
    ):
        assert private not in text
    sent = len(standin.requests)
    assert _run(world)["counts"] == {} and len(standin.requests) == sent  # idempotent


def test_unconfigured_does_nothing_and_exits_zero(tmp_path, s3_standin, capsys):
    bare = tmp_path / "bare"
    initialize_state(bare)
    _seed(bare, {"result": b"bytes"})
    state = r2_state(tmp_path, s3_standin, r2_config(placement={"dated_cut": R2_PROFILE}))
    _seed(state, {"result": b"bytes"})
    for secret in (state / "storage-backend-secrets").iterdir():
        secret.unlink()  # none is read
    for directory in (bare, state):
        assert _cli(directory) == 0
        assert json.loads(capsys.readouterr().out)["configured"] is False
        assert not (directory / DIRECTORY).exists()
    assert s3_standin.requests == []


def test_an_overlapping_run_or_offline_maintenance_skips(world):
    state, standin, _ = world
    _seed(state, {"result": b"bytes"})
    (state / DIRECTORY).mkdir(mode=0o700)
    descriptor = os.open(state / DIRECTORY / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        busy = _run(world)
    finally:
        os.close(descriptor)
    with maintenance_lock.exclusive(state):
        maintenance = _run(world)
    for receipt, reason in ((busy, "run_busy"), (maintenance, "maintenance_busy")):
        assert (receipt["status"], receipt["reason"]) == ("skipped", reason)
        assert receipt["exit_code"] == 0 and receipt["batches"] == 0
    assert standin.requests == [] and _refs(state) == []
    assert _run(world)["counts"] == {"verified": 1}  # both locks were released


def test_a_held_restore_never_writes_to_the_bucket(world):
    state, standin, _ = world
    _seed(state, {"result": b"bytes"})
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        connection.execute(
            "UPDATE control_recovery SET state='held_restore', restore_id='r', "
            "source_backup_digest=?, event_watermark=0, restored_at='t'",
            ("a" * 64,),
        )
    receipt = _run(world)
    assert (receipt["status"], receipt["reason"]) == ("skipped", "held_restore")
    assert standin.requests == []


def test_batches_are_bounded_and_the_next_run_continues(world):
    state, _, _ = world
    _seed(state, {f"o{i}": b"output %d" % i for i in range(5)})
    first = _run(world, limit=1, max_batches=2)
    assert first["batches"] == 2 and first["counts"] == {"verified": 2}
    assert first["cursor_before"] is None and first["cursor_after"]
    assert not first["index_exhausted"]
    second = _run(world, limit=2, max_batches=1)
    assert second["cursor_before"] == first["cursor_after"]
    assert second["counts"] == {"verified": 2}
    third = _run(world, limit=2, max_batches=5)
    assert third["counts"] == {"verified": 1} and third["index_exhausted"]
    assert third["cursor_after"] is None and len(_refs(state)) == 5


def test_no_new_batch_starts_after_the_time_budget(world):
    state, _, _ = world
    _seed(state, {f"o{i}": b"output %d" % i for i in range(3)})
    ticks = iter([0.0, storage_placement_run.MAX_SECONDS + 1.0])
    receipt = _run(world, limit=1, clock=lambda: next(ticks))
    assert receipt["batches"] == 1 and receipt["cursor_after"]


def test_cursors_are_separate_per_org_and_profile_and_a_bad_one_restarts(world):
    state, _, _ = world
    paths = {cursor_path(state, o, p) for o in ("a", "b") for p in ("x", "y")}
    assert len(paths) == 4
    _seed(state, {"result": b"bytes"})
    path = cursor_path(state, "org_local", R2_PROFILE)
    path.parent.mkdir(mode=0o700)
    for bad in ("not json", '{"cursor": "no separator"}', '{"cursor": 7}', "[]"):
        path.write_text(bad)
        receipt = _run(world)
        assert receipt["cursor_before"] is None and receipt["exit_code"] == 0


def _index_last(state: Path, campaign: str) -> None:
    """Date a campaign's seeded rows after all others. The table is append-only, so its triggers
    are lifted and restored verbatim in one transaction."""
    listing = (
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
        "AND tbl_name='campaign_stage_io' ORDER BY name"
    )
    connection = sqlite3.connect(state / "tessera.sqlite3", isolation_level=None)
    try:
        triggers = connection.execute(listing).fetchall()
        assert {"campaign_stage_io_no_delete", "campaign_stage_io_no_update"} <= {
            name for name, _ in triggers
        }
        connection.execute("BEGIN IMMEDIATE")
        for name, _ in triggers:
            connection.execute(f'DROP TRIGGER "{name}"')
        moved = connection.execute(
            "UPDATE campaign_stage_io SET created_at='2026-12-22T00:00:00.000000Z' "
            "WHERE campaign_id=?",
            (campaign,),
        )
        assert moved.rowcount > 0
        for _, sql in triggers:
            connection.execute(sql)
        connection.execute("COMMIT")
        assert connection.execute(listing).fetchall() == triggers
    finally:
        connection.close()


def test_rows_that_cannot_be_placed_do_not_starve_later_runs(world):
    state, _, _ = world
    _seed(state, {f"o{i}": b"licensed %d" % i for i in range(25)}, labels=["vendor-x"])
    _seed(state, {"free": b"placeable"}, campaign="camp-2")
    _index_last(state, "camp-2")
    first = _run(world, limit=1, max_batches=1)  # the scan cap is 20 rows
    assert first["starved"] and first["scanned"] == 20 and first["attempted"] == 0
    assert first["scan_capped_batches"] == 1 and first["exit_code"] == 0
    second = _run(world, limit=1, max_batches=1)
    assert second["counts"] == {"held_local": 5, "verified": 1} and not second["starved"]


def test_a_stopped_run_exits_nonzero_and_retries_the_same_output(world):
    state, standin, registry = world
    _seed(state, {"a": b"first", "b": b"second"})
    standin.inject(Fault("GET", status=503, code="ServiceUnavailable"))
    assert _cli(state, registry=registry) == 1
    receipt = json.loads(_receipts(state)[-1].read_text())
    assert receipt["status"] == "stopped" and receipt["exit_code"] == 1
    assert receipt["counts"] == {"failed": 1} and receipt["cursor_after"] is None
    assert receipt["codes"]["ServiceUnavailable"] == 1
    assert _run(world)["counts"] == {"verified": 2}


def _saved(state: Path) -> dict:
    return json.loads(cursor_path(state, "org_local", R2_PROFILE).read_text())


def _row_cursor(state: Path, name: str) -> str:
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        [row] = connection.execute(
            "SELECT created_at || '|' || id FROM campaign_stage_io WHERE name=?", (name,)
        ).fetchall()
    return row[0]


def _always_fail(monkeypatch, standin, method: str, content: bytes) -> None:
    """Answer 503 to every ``method`` request for the object holding ``content``, only that one."""
    real = standin.dispatch

    def dispatch(verb, key, bucket, params, headers, all_headers, body, resource):
        stored = standin.objects.get(key)
        held = body if verb == "PUT" else stored.body if stored else None
        if verb == method and held == content:
            return standin.error(503, "ServiceUnavailable", "injected failure", resource)
        return real(verb, key, bucket, params, headers, all_headers, body, resource)

    monkeypatch.setattr(standin, "dispatch", dispatch)


@pytest.mark.parametrize("method", ["PUT", "GET"])
def test_an_output_that_always_stops_the_run_does_not_starve_the_rest(world, monkeypatch, method):
    state, standin, _ = world
    _seed(state, {"a": b"first", "b": b"second", "c": b"third"})
    _always_fail(monkeypatch, standin, method, b"first")
    bad = _row_cursor(state, "a")
    for stops in range(1, MAX_STOPS):
        receipt = _run(world)
        assert (receipt["status"], receipt["reason"]) == ("stopped", "server")
        assert receipt["cursor_after"] is None and receipt["skipped_after_stops"] == 0
        assert _saved(state) == {"cursor": None, "stopped_at": bad, "stops": stops, "version": 1}
    last = _run(world)
    assert last["status"] == "stopped" and last["exit_code"] == 1  # still a stopped run
    assert last["counts"] == {"failed": 1} and last["skipped_after_stops"] == 1
    assert last["cursor_after"] == bad
    assert _saved(state) == {"cursor": bad, "stopped_at": None, "stops": 0, "version": 1}
    behind = _run(world)  # "a" would still fail
    assert behind["counts"] == {"verified": 2} and behind["index_exhausted"]
    assert behind["cursor_before"] == bad and behind["skipped_after_stops"] == 0
    verified = {r["logical_name"] for r in _refs(state) if r["verify_level"] == "sha256"}
    assert verified == {hashlib.sha256(c).hexdigest() for c in (b"second", b"third")}
    wrapped = _run(world)  # the skipped output is tried again, and counted from one
    assert wrapped["status"] == "stopped" and wrapped["counts"] == {"failed": 1}
    assert _saved(state)["stops"] == 1
    monkeypatch.undo()
    assert _run(world)["counts"] == {"verified": 1}


def test_stops_count_per_output_and_a_clean_batch_clears_them(world):
    state, standin, _ = world
    _seed(state, {"a": b"first", "b": b"second"})
    for _ in range(MAX_STOPS - 1):
        standin.inject(Fault("PUT", status=500, code="InternalError"))
        assert _run(world)["status"] == "stopped"
    # "a" is placed now; "b" stops for the first time.
    receipt = _run_with_fault_after_first_put(world)
    assert receipt["counts"] == {"failed": 1, "verified": 1}
    assert receipt["skipped_after_stops"] == 0 and receipt["cursor_after"] == _row_cursor(
        state, "a"
    )
    assert (_saved(state)["stopped_at"], _saved(state)["stops"]) == (_row_cursor(state, "b"), 1)
    assert _run(world)["counts"] == {"verified": 1}
    assert _saved(state) == {"cursor": None, "stopped_at": None, "stops": 0, "version": 1}


def _run_with_fault_after_first_put(world):
    standin = world[1]
    real = standin.take_fault
    puts = []

    def take_fault(op):
        if op == "PUT":
            puts.append(op)
            if len(puts) == 2:
                return Fault("PUT", status=500, code="InternalError")
        return real(op)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(standin, "take_fault", take_fault)
        return _run(world)


def test_systematic_stops_never_skip_an_output(world, monkeypatch):
    state, standin, _ = world
    _seed(state, {"a": b"first", "b": b"second"})
    standin.inject(Fault("PUT", status=500, code="InternalError"))
    assert _run(world)["reason"] == "server"
    counted = _saved(state)
    assert counted["stops"] == 1
    for _ in range(MAX_STOPS + 1):
        standin.inject(Fault("HEAD", strip_meta=True))
        receipt = _run(world)
        assert (receipt["status"], receipt["reason"]) == ("stopped", "unconfirmed")
        assert receipt["skipped_after_stops"] == 0 and _saved(state) == counted

    def busy(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    # Busy inside the publish (the stop names a row) and busy in discovery (it does not).
    for target, name in ((StoragePublisher, "publish"), (stage_output_storage, "classify")):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, busy)
            for _ in range(MAX_STOPS + 1):
                receipt = _run(world)
                assert (receipt["status"], receipt["reason"]) == ("stopped", "busy")
                assert receipt["skipped_after_stops"] == 0 and _saved(state) == counted
    assert _run(world)["counts"] == {"verified": 2}


def test_cursor_files_old_and_damaged(world):
    state, _, _ = world
    _seed(state, {"a": b"first", "b": b"second"})
    row = _row_cursor(state, "a")
    path = cursor_path(state, "org_local", R2_PROFILE)
    path.parent.mkdir(mode=0o700)
    path.write_text(json.dumps({"cursor": row, "version": 1}))  # written before the counter
    receipt = _run(world)
    assert receipt["cursor_before"] == row and receipt["counts"] == {"verified": 1}
    for stopped_at, stops in (
        (7, 1),
        ("no separator", 1),
        (row, "2"),
        (row, True),
        (row, 0),
        (row, -1),
        (row, MAX_STOPS),
        (None, 1),
    ):
        path.write_text(json.dumps({"cursor": row, "stopped_at": stopped_at, "stops": stops}))
        assert _run(world)["cursor_before"] is None


def test_a_failed_output_is_retried_after_the_index_wraps(world):
    state, standin, _ = world
    _seed(state, {"a": b"first", "b": b"second"})
    standin.inject(Fault("PUT", status=403, code="AccessDenied"))
    receipt = _run(world)
    assert (receipt["status"], receipt["reason"]) == ("failed", "failing_outcomes")
    assert receipt["counts"] == {"failed": 1, "verified": 1} and receipt["exit_code"] == 1
    assert _run(world)["counts"] == {"verified": 1}


def test_a_licensed_violation_fails_the_run_and_is_counted_once(world):
    state, _, _ = world
    _seed(state, {f"o{i}": b"placed %d" % i for i in range(2)})
    assert _run(world)["exit_code"] == 0
    _add_label(state, "camp-1", "a", "vendor-x")
    _seed(state, {f"n{i}": b"new %d" % i for i in range(3)}, campaign="camp-2")
    receipt = _run(world, limit=1)
    assert receipt["batches"] > 1 and receipt["exit_code"] == 1
    assert receipt["counts"] == {"placed_licensed_violation": 2, "verified": 3}


@pytest.mark.parametrize("page", [2, 1000])
def test_the_violation_cap_counts_violations_not_placed_rows(world, monkeypatch, page):
    """The licensed outputs sort behind more unlicensed placed rows than the cap: a cap on the
    placed rows would report nothing at all."""
    state, _, registry = world
    monkeypatch.setattr(stage_output_storage, "MAX_VIOLATIONS", 2)
    monkeypatch.setattr(stage_output_storage, "VIOLATION_PAGE", page)
    _seed(state, {f"o{i}": b"unlicensed %d" % i for i in range(5)})
    for campaign, count in (("camp-2", 2), ("camp-3", 1)):
        outputs = {f"o{i}": f"{campaign} {i}".encode() for i in range(count)}
        _seed(state, outputs, campaign=campaign)
        _index_last(state, campaign)
    clean = _run(world)
    assert clean["counts"] == {"verified": 8} and clean["exit_code"] == 0
    assert clean["violations_truncated"] is False

    def listed(dry_run):
        report = place_stage_outputs(state, registry=registry, dry_run=dry_run)
        assert {o["outcome"] for o in report["outcomes"]} <= {"placed_licensed_violation"}
        assert report["counts"].get("placed_licensed_violation", 0) == len(report["outcomes"])
        campaigns = [o["campaign_id"] for o in report["outcomes"]]
        return campaigns, report.get("violations_truncated", False)

    assert listed(False) == listed(True) == ([], False)
    _add_label(state, "camp-2", "a", "vendor-x")  # exactly the cap: complete
    assert listed(False) == listed(True) == (["camp-2", "camp-2"], False)
    receipt = _run(world)
    assert receipt["counts"] == {"placed_licensed_violation": 2} and receipt["exit_code"] == 1
    assert receipt["violations_truncated"] is False
    _add_label(state, "camp-3", "a", "vendor-x")  # one more than the cap
    for dry_run in (False, True):
        campaigns, truncated = listed(dry_run)
        assert len(campaigns) == 2 and truncated is True
    receipt = _run(world)
    assert receipt["violations_truncated"] is True and receipt["exit_code"] == 1
    assert receipt["counts"] == {"placed_licensed_violation": 2}


def test_a_chunked_output_reads_as_local_corrupt_today(world):
    """Known limit (docs/platform-storage.md): a large output keeps an empty ``content`` and its
    bytes in the chunk store, which placement does not read."""
    state, standin, _ = world
    _seed(state, {"big": b"kept in the chunk store"}, stored={"big": b""})
    receipt = _run(world)
    assert receipt["counts"] == {"local_corrupt": 1} and receipt["exit_code"] == 1
    assert standin.requests == []


def test_unusable_inputs_end_with_a_fixed_reason(world, tmp_path, s3_standin, monkeypatch):
    state, _, registry = world
    _seed(state, {"result": b"bytes"})
    secret = "https://bucket.example/leak"

    def broken(error):
        def run_batch(self, *, limit, cursor):
            raise error

        monkeypatch.setattr(storage_placement_run.StageOutputPlacementJob, "run_batch", run_batch)
        receipt = _run(world)
        assert receipt["status"] == "failed" and receipt["exit_code"] == 1
        assert secret not in _receipts(state)[-1].read_text()
        return receipt["reason"]

    assert broken(sqlite3.DatabaseError(secret)) == "database_unusable"
    assert broken(RuntimeError(secret)) == "unexpected_RuntimeError"
    assert broken(OSError(secret)) == "state_dir_unusable"
    monkeypatch.undo()
    (state / "storage-backends.json").write_text('{"version": 1, "bucket": "leak"}')
    receipt = placement_run(state)
    assert receipt["reason"] == "config_invalid" and receipt["exit_code"] == 1
    assert "leak" not in json.dumps(receipt)


def test_a_killed_run_leaves_a_running_receipt(world, monkeypatch):
    state, _, _ = world

    def killed(self, *, limit, cursor):
        raise KeyboardInterrupt

    monkeypatch.setattr(storage_placement_run.StageOutputPlacementJob, "run_batch", killed)
    with pytest.raises(KeyboardInterrupt):
        _run(world)
    [path] = _receipts(state)
    receipt = json.loads(path.read_text())
    assert receipt["status"] == "running" and receipt["exit_code"] is None


def test_without_a_writable_receipt_nothing_is_placed(world, monkeypatch):
    state, standin, _ = world
    _seed(state, {"result": b"bytes"})

    def full(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr(storage_placement_run, "_write_receipt", full)
    receipt = _run(world)
    assert receipt["status"] == "failed" and receipt["exit_code"] == 1
    assert receipt["reason"] == "receipt_unwritable" and standin.requests == []


def test_receipts_are_rotated_and_bounds_are_checked(world, monkeypatch, capsys):
    state, _, registry = world
    monkeypatch.setattr(storage_placement_run, "RECEIPT_KEEP", 2)
    last = [_run(world)["started_at"] for _ in range(4)][-2:]
    assert [json.loads(p.read_text())["started_at"] for p in _receipts(state)] == last
    for extra in (("--limit", "0"), ("--max-batches", "0"), ("--max-batches", "101")):
        assert _cli(state, *extra, registry=registry) == 2
    assert capsys.readouterr().out == "" and len(_receipts(state)) == 2


def test_no_schema_change():
    assert LATEST_SCHEMA_VERSION == 104


# -- the example units ---------------------------------------------------------------------------


def _unit(name: str) -> configparser.ConfigParser:
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read(UNITS / name, encoding="utf-8")
    return unit


def test_the_example_units_are_consistent_and_opt_in():
    service, timer = _unit(f"{UNIT}.service"), _unit(f"{UNIT}.timer")
    assert set(service.sections()) == {"Unit", "Service"}  # no [Install]
    assert set(timer.sections()) == {"Unit", "Timer", "Install"}
    assert timer["Timer"]["Unit"] == f"{UNIT}.service"
    assert timer["Install"]["WantedBy"] == "timers.target"
    assert UNIT not in (UNITS / "tessera.target").read_text()
    assert service["Unit"]["ConditionPathExists"] == "/etc/tessera/stage-output-placement.admitted"
    body = service["Service"]
    assert body["Type"] == "oneshot" and body["ProtectSystem"] == "strict"
    assert body["NoNewPrivileges"] == body["PrivateTmp"] == body["ProtectHome"] == "yes"
    for name in (f"{UNIT}.service", f"{UNIT}.timer"):
        assert "backup format 3" in " ".join((UNITS / name).read_text().split())
    words = shlex.split(body["ExecStart"])
    assert words[1:3] == ["-m", "tessera_control.cli"]
    arguments = parser().parse_args(words[3:])  # the real command line
    assert arguments.storage_action == "placement-run"
    assert str(arguments.state_dir) == body["ReadWritePaths"]
