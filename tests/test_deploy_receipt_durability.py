"""Deploy writes survive a power loss and a request's receipts stay one chain across a crash."""

from __future__ import annotations

import json
import os
import stat
from datetime import timedelta

import pytest
from test_deploy_request import RELEASE, T0, World

from tessera_control import deploy_check, deploy_request
from tessera_control.cli import main
from tessera_control.deploy_request import Blocker, RequestRefused


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


class Crash(BaseException):
    """The process died here: nothing in the code under test may catch it."""


def crash_on_save(monkeypatch, action):
    """Run ``action`` and die between the receipt write and the record save."""

    def dead(*_args):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(deploy_request, "_save", dead)
        with pytest.raises(Crash):
            action()


def receipt_dir(world):
    return deploy_request.requests_dir(world.state) / "receipts"


def assert_linear(world, request_id, events):
    receipts = world.receipts(request_id)
    assert [r["event"] for r in receipts] == events
    assert [r["seq"] for r in receipts] == list(range(1, len(events) + 1))
    previous = None
    for receipt in receipts:
        assert receipt["previous_receipt_sha256"] == previous
        previous = receipt["receipt_sha256"]
    record = world.record(request_id)
    assert (record["receipts"], record["last_receipt_sha256"]) == (len(events), previous)


# -- directory fsync ---------------------------------------------------------------------------


def test_the_directory_is_synced_after_the_rename(tmp_path, monkeypatch):
    log = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(descriptor):
        info = os.fstat(descriptor)
        log.append(("dir" if stat.S_ISDIR(info.st_mode) else "file", info.st_ino))
        real_fsync(descriptor)

    def replace(source, target):
        log.append(("replace", os.stat(source).st_ino))
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    path = tmp_path / "x.json"
    deploy_check.write_private_json(path, {"a": 1})
    inode = path.stat().st_ino
    assert log == [("file", inode), ("replace", inode), ("dir", tmp_path.stat().st_ino)]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def fail_directory_sync(patch):
    real = os.fsync

    def fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory sync failed")
        real(descriptor)

    patch.setattr(os, "fsync", fsync)


def test_a_failed_directory_sync_is_raised_and_leaks_nothing(tmp_path, monkeypatch):
    before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
    with monkeypatch.context() as patch:
        fail_directory_sync(patch)
        with pytest.raises(OSError, match="directory sync failed"):
            deploy_check.write_private_json(tmp_path / "x.json", {"a": 1})
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]  # in place, no temporary file
    if before is not None:
        assert len(os.listdir("/proc/self/fd")) == before


def test_a_failed_rename_keeps_its_own_error(tmp_path, monkeypatch):
    def replace(*_args):
        raise PermissionError("rename refused")

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(PermissionError, match="rename refused"):
        deploy_check.write_private_json(tmp_path / "x.json", {})
    assert list(tmp_path.iterdir()) == []


def test_no_upgrade_starts_when_the_firing_mark_may_not_be_durable(world, monkeypatch):
    request = world.create()
    with monkeypatch.context() as patch:
        fail_directory_sync(patch)
        with pytest.raises(OSError, match="directory sync failed"):
            world.tick()
    assert world.upgrades == []
    assert world.tick()["reason"] == "fire_interrupted"
    assert world.upgrades == []
    assert_linear(world, request["request_id"], ["requested", "fire", "fire_failed"])


# -- receipts written ahead of the record ------------------------------------------------------


def test_an_orphan_fire_receipt_is_never_fired_again(world, monkeypatch):
    request = world.create()
    crash_on_save(monkeypatch, world.tick)
    assert world.record(request["request_id"])["status"] == "pending"
    outcome = world.tick()
    assert outcome == {
        "outcome": "failed",
        "request_id": request["request_id"],
        "reason": "fire_interrupted",
    }
    assert world.tick()["outcome"] == "idle"
    assert world.upgrades == []
    assert_linear(world, request["request_id"], ["requested", "fire", "fire_failed"])


def test_a_firing_mark_lost_after_the_upgrade_ran_does_not_fire_twice(world):
    request = world.create()
    path = deploy_request.requests_dir(world.state) / f"{request['request_id']}.json"
    pending = path.read_bytes()

    def die_mid_upgrade(plan):
        world.upgrade(plan)
        raise Crash

    with pytest.raises(Crash):
        world.tick(upgrade=die_mid_upgrade)
    path.write_bytes(pending)  # the power loss undid the rename of the record
    assert world.tick()["reason"] == "fire_interrupted"
    assert world.upgrades == [RELEASE]
    assert_linear(world, request["request_id"], ["requested", "fire", "fire_failed"])


def test_an_orphan_waiting_receipt_is_continued(world, monkeypatch):
    request = world.create()
    world.blockers = [Blocker("route.in_flight:salad:running", "x")]
    crash_on_save(monkeypatch, world.tick)
    assert world.tick()["outcome"] == "waiting"  # the same blockers: no second receipt
    assert_linear(world, request["request_id"], ["requested", "waiting"])
    world.blockers = []
    assert world.tick()["outcome"] == "fired"
    assert world.upgrades == [RELEASE]
    assert_linear(world, request["request_id"], ["requested", "waiting", "fire", "fired"])


def test_several_orphans_are_adopted_in_order(world, monkeypatch):
    request = world.create()
    crash_on_save(monkeypatch, world.tick)
    real_save = deploy_request._save
    saves = []

    def second_save_dies(*args):
        saves.append(args)
        raise Crash

    # Die again on the save of the adoption, then between the final receipt and its record.
    crash_on_save(monkeypatch, world.tick)
    with monkeypatch.context() as patch:
        patch.setattr(
            deploy_request, "_save", lambda *a: second_save_dies(*a) if saves else saves.append(a)
        )
        with pytest.raises(Crash):
            world.tick()
    assert deploy_request._save is real_save
    assert world.record(request["request_id"])["receipts"] == 1
    assert world.tick()["reason"] == "fire_interrupted"
    assert world.upgrades == []
    assert_linear(world, request["request_id"], ["requested", "fire", "fire_failed"])


def test_a_finished_upgrade_keeps_its_result(world, monkeypatch):
    request = world.create()
    real_save, saves = deploy_request._save, []

    def second_save_dies(*args):
        if saves:
            raise Crash
        saves.append(1)
        real_save(*args)

    with monkeypatch.context() as patch:
        patch.setattr(deploy_request, "_save", second_save_dies)
        with pytest.raises(Crash):
            world.tick()
    assert world.record(request["request_id"])["status"] == "firing"
    assert world.tick()["outcome"] == "fired"
    record = world.record(request["request_id"])
    assert (record["status"], record["reason"]) == ("fired", "deployed")
    assert record["fire"]["result"] == "ok" and record["fire"]["deploy_receipt_sha256"]
    assert world.upgrades == [RELEASE]
    assert_linear(world, request["request_id"], ["requested", "fire", "fired"])


@pytest.mark.parametrize("next_command", ["tick", "cancel", "create"])
def test_an_interrupted_cancel_is_completed_not_fired(world, monkeypatch, next_command):
    request_id = world.create()["request_id"]

    def cancel():
        return deploy_request.cancel(world.state, request_id, by="operator", now=T0)

    crash_on_save(monkeypatch, cancel)
    if next_command == "tick":
        assert world.tick()["outcome"] == "cancelled"
    elif next_command == "cancel":
        assert cancel()["status"] == "cancelled"
    else:
        assert world.create()["request_id"] != request_id
    assert world.record(request_id)["status"] == "cancelled"
    assert world.upgrades == []
    assert_linear(world, request_id, ["requested", "cancelled"])


def test_an_interrupted_refusal_keeps_its_reason(world, monkeypatch):
    request = world.create(ttl_hours=1)
    late = T0 + timedelta(hours=2)
    crash_on_save(monkeypatch, lambda: world.tick(now=late))
    assert world.tick(now=late)["outcome"] == "expired"
    assert world.record(request["request_id"])["reason"] == "expired"
    assert_linear(world, request["request_id"], ["requested", "refused"])


def test_cancel_and_create_do_not_treat_an_orphan_fire_as_pending(world, monkeypatch):
    request_id = world.create()["request_id"]
    crash_on_save(monkeypatch, world.tick)
    with pytest.raises(RequestRefused, match="already open"):
        world.create()
    with pytest.raises(RequestRefused, match="only a pending one"):
        deploy_request.cancel(world.state, request_id, by="operator")
    assert world.tick()["reason"] == "fire_interrupted"
    assert world.upgrades == []
    assert_linear(world, request_id, ["requested", "fire", "fire_failed"])


def _edited(path, **change):
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))


@pytest.mark.parametrize("damage", ["edited", "truncated", "symlink", "gap", "fork"])
@pytest.mark.parametrize(
    ("event", "reason"), [("waiting", "receipt_chain_broken"), ("fire", "fire_interrupted")]
)
def test_orphans_that_cannot_be_continued_end_the_request(
    world, monkeypatch, damage, event, reason
):
    request_id = world.create()["request_id"]
    good = world.record(request_id)["last_receipt_sha256"]
    if event == "waiting":
        world.blockers = [Blocker("x", "x")]
    crash_on_save(monkeypatch, world.tick)
    [orphan] = receipt_dir(world).glob(f"{request_id}-00002-*.json")
    highest = 2
    if damage == "edited":
        _edited(orphan, at="2020-01-01T00:00:00Z")
    elif damage == "truncated":
        orphan.write_bytes(orphan.read_bytes()[:40])
    elif damage == "symlink":
        orphan.rename(world.root / "moved.json")
        orphan.symlink_to(world.root / "moved.json")
    elif damage == "gap":
        orphan.rename(orphan.with_name(orphan.name.replace("-00002-", "-00007-")))
        highest = 7
    else:
        world.blockers = [Blocker("y", "y")]
        record = world.record(request_id)
        deploy_request._receipt(receipt_dir(world).parent, record, "waiting", T0)
    world.blockers = []
    outcome = world.tick()
    assert (outcome["outcome"], outcome["reason"]) == ("failed", reason)
    assert world.tick()["outcome"] == "idle"
    assert world.upgrades == []
    last = world.receipts(request_id)[-1]
    assert (last["event"], last["seq"]) == ("fire_failed", highest + 1)
    if damage != "fork":  # one branch of a fork is itself intact and may be the last good link
        assert last["previous_receipt_sha256"] == good


def test_a_counted_fire_receipt_on_a_pending_request_is_not_fired(world):
    """What the forked chains of earlier releases could leave: the fire's number was reused."""
    request_id = world.create()["request_id"]
    record = world.record(request_id)
    folder = deploy_request.requests_dir(world.state)
    deploy_request._receipt(folder, {**record, "status": "firing"}, "fire", T0)
    deploy_request._receipt(folder, record, "waiting", T0, blockers=[])
    deploy_request._save(folder, record, T0)
    assert world.tick()["reason"] == "fire_interrupted"
    assert world.upgrades == []


# -- the trust file ----------------------------------------------------------------------------


def _deploy_check(capsys, *arguments):
    code = main(["deploy-check", "--format", "json", *map(str, arguments)])
    captured = capsys.readouterr()
    checks = json.loads(captured.out)["checks"] if captured.out else []
    return code, {item["id"]: item["status"] for item in checks}, captured.err


def test_the_cli_reports_the_provider_trust_file(tmp_path, capsys):
    from tessera_control.campaign_providers import PROVIDERS_FILE_SCHEMA
    from tessera_control.provider_trust import SCHEMA

    providers, trust = tmp_path / "providers.json", tmp_path / "trust.json"
    providers.write_text(json.dumps({"schema": PROVIDERS_FILE_SCHEMA}))
    trust.write_text(json.dumps({"schema": SCHEMA, "providers": {}}))
    for path in (providers, trust):
        path.chmod(0o600)
    _, found, _ = _deploy_check(capsys, "--providers-file", providers)
    assert "providers.trust" not in found
    code, found, _ = _deploy_check(capsys, "--providers-file", providers, "--trust-file", trust)
    assert (code, found["providers.trust"]) == (0, "ok")
    trust.write_text("{}")
    code, found, _ = _deploy_check(capsys, "--providers-file", providers, "--trust-file", trust)
    assert (code, found["providers.trust"]) == (1, "fail")


def test_a_trust_file_that_would_not_be_checked_is_refused(tmp_path, capsys):
    code, _, error = _deploy_check(capsys, "--trust-file", tmp_path / "trust.json")
    assert code == 2 and "--providers-file" in error
    code, _, error = _deploy_check(
        capsys, "--providers-file", tmp_path / "p.json", "--trust-file", "trust.json"
    )
    assert code == 2 and "absolute" in error
