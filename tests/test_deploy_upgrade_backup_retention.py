"""deploy-upgrade: older automatic backups are pruned after a healthy upgrade, never below two."""

from __future__ import annotations

import json
import os
import shutil
from datetime import timedelta

import pytest
from test_deploy_upgrade import Fakes, make_plan, run
from test_storage_retention_backups import NOW, make_bundle
from test_storage_retention_deploy_backups import make_snapshot
from test_storage_retention_transition import OLD, make_old

from tessera_control import deploy_backup_retention as retention
from tessera_control import deploy_upgrade, storage_retention
from tessera_control import storage_retention_backups as sb
from tessera_control.cli import main
from tessera_control.deploy_upgrade_plan import PlanError, load_plan
from tessera_control.storage_retention_models import POLICY_FILE
from tessera_control.store import initialize_state


@pytest.fixture
def deploy(tmp_path):
    plan, path, _state = make_plan(tmp_path, with_config=False, behind=False)
    return plan, path, tmp_path / "backups"


def corrupt(backup):
    with (backup / "snapshot.sqlite3").open("r+b") as handle:  # same size, flipped byte
        handle.seek(4096)
        byte = handle.read(1)
        handle.seek(4096)
        handle.write(bytes([byte[0] ^ 0xFF]))


def listing(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def names(rows):
    return [row["name"] for row in rows]


def set_keep(path, value):
    document = json.loads(path.read_text())
    document["keep_auto_backups"] = value
    path.write_text(json.dumps(document))


def make_full(root, age_days, *, n=None, auto=False, configs=True):
    """A full bundle under the name the deploy (or, with ``auto``, the scheduled pass) gives."""
    n = n or int(age_days * 100) + 1
    stamp = (NOW - timedelta(days=age_days)).strftime("%Y%m%dT%H%M%SZ")
    made = make_bundle(root, n, age_days)
    made = made.rename(root / f"backup-{'auto-' if auto else ''}{stamp}")
    if configs and not auto:
        companion = root / (made.name + "-configs")
        companion.mkdir(mode=0o700)
        (companion / "config-0.json").write_text("{}")
    return made


def write_policy(root, **values):
    document = {"backup_root": str(root), **values}
    (root.parent / "state" / POLICY_FILE).write_text(json.dumps(document))


def test_a_healthy_upgrade_keeps_the_newest_two_and_the_receipt_records_it(deploy):
    plan, _path, root = deploy
    oldest, old, newest = (make_full(root, days) for days in (30, 20, 10))
    size = sum(p.stat().st_size for p in oldest.rglob("*")) + 2  # and its config copy
    document = run(plan, Fakes(), execute=True)
    own = document["backup"]["name"]
    assert document["result"] == "ok" and "warnings" not in document
    receipt = json.loads(deploy_upgrade.write_receipt(plan, document).read_text())
    block = receipt["backup_retention"]
    assert block["keep"] == 2 and block["error"] is None
    assert block["examined"] == [own, newest.name, old.name, oldest.name]
    assert block["kept"] == [{"name": n, "verified": True} for n in (own, newest.name)]
    assert names(block["pruned"]) == [oldest.name, old.name]
    assert block["pruned"][0] == {
        "name": oldest.name,
        "bytes": size,
        "verified": True,
        "config_copies": "removed",
    }
    assert sorted(p.name for p in root.iterdir()) == sorted(
        [own, newest.name, newest.name + "-configs"]
    )


def test_two_backups_are_never_pruned(deploy):
    plan, _path, root = deploy
    only = make_full(root, 400)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert only.exists() and block["pruned"] == [] and len(block["kept"]) == 2


def test_the_plan_and_the_option_set_how_many_are_kept(deploy, monkeypatch):
    _plan, path, root = deploy
    made = [make_full(root, days, configs=False) for days in (40, 30, 20, 10)]
    set_keep(path, 4)
    block = run(load_plan(path), Fakes(), execute=False)["backup_retention"]
    assert names(block["would_prune"]) == [made[0].name]
    seen = {}

    def upgrade(_plan, **options):
        seen.update(options)
        raise ValueError("stop here")

    monkeypatch.setattr(deploy_upgrade, "run_upgrade", upgrade)
    main(["deploy-upgrade", "--plan", str(path), "--keep-auto-backups", "3"])
    assert seen["keep_auto_backups"] == 3


@pytest.mark.parametrize("value", [1, 0, -1, True, "2", None])
def test_keeping_fewer_than_two_is_refused(deploy, value):
    plan, path, root = deploy
    set_keep(path, value)
    with pytest.raises(PlanError, match="keep_auto_backups"):
        load_plan(path)
    if value is not None:  # None means the plan's own value
        fakes = Fakes()
        with pytest.raises(ValueError, match="at least 2"):
            run(plan, fakes, execute=True, keep_auto_backups=value)
        assert fakes.calls == [] and listing(root) == []


def test_the_option_refuses_fewer_than_two(deploy, capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["deploy-upgrade", "--plan", str(deploy[1]), "--keep-auto-backups", "1"])
    assert stopped.value.code == 2 and "at least 2" in capsys.readouterr().err


def test_a_dry_run_reports_and_deletes_nothing(deploy):
    plan, _path, root = deploy
    oldest, old, newest = (make_full(root, days) for days in (30, 20, 10))
    before = listing(root)
    document = run(plan, Fakes(), execute=False)
    block = document["backup_retention"]
    assert listing(root) == before
    # The backup the execute run takes fills one of the two places.
    assert block["mode"] == "dry-run" and block["expects_new_backup"] is True
    assert names(block["kept"]) == [newest.name] and "pruned" not in block
    assert names(block["would_prune"]) == [oldest.name, old.name]
    assert oldest.name in document["planned"][-2] and "receipt" in document["planned"][-1]
    executed = run(plan, Fakes(), execute=True)["backup_retention"]
    assert names(executed["pruned"]) == names(block["would_prune"])


def test_a_corrupt_backup_does_not_count_toward_the_floor(deploy):
    plan, _path, root = deploy
    old, broken = make_full(root, 20), make_full(root, 10)
    corrupt(broken)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert old.exists() and names([r for r in block["kept"] if r["verified"]])[1] == old.name
    # It changed just now, so it is not removed yet either.
    [row] = [r for r in block["kept"] if not r["verified"]]
    assert row["name"] == broken.name and row["reason"].startswith("unverified: ")
    assert broken.exists() and block["pruned"] == []


@pytest.mark.parametrize("restorable", [0, 1])
def test_a_corrupt_backup_goes_only_when_two_restorable_ones_remain(
    deploy, monkeypatch, restorable
):
    plan, _path, root = deploy
    monkeypatch.setattr(sb, "UNRESTORABLE_QUIET", timedelta(seconds=-60))
    broken = make_full(root, 30)
    corrupt(broken)
    for days in range(10, 10 + restorable):
        make_full(root, days)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    if restorable:
        [row] = block["pruned"]
        assert row["name"] == broken.name and row["verified"] is False
        assert not broken.exists() and not (root / (broken.name + "-configs")).exists()
    else:
        assert broken.exists() and block["pruned"] == []
        assert "fewer than 2 verified full" in block["kept"][-1]["reason"]


def test_scheduled_backups_are_automatic_and_everything_else_is_left_alone(deploy, tmp_path):
    plan, _path, root = deploy
    scheduled = make_bundle(root, 1, 90).rename(root / "backup-auto-20200101T000000Z")
    manual = [
        make_bundle(root, 2, 90),
        make_bundle(root, 3, 90).rename(root / "before-the-big-change"),
        make_bundle(root, 4, 90).rename(root / "backup-20200101T000000Z-mine"),
        make_bundle(root, 5, 90).rename(root / "backup-extra0-20200101T000000Z"),
        make_bundle(root, 6, 90).rename(root / ".backup-snapshot-20200101T000000Z.partial"),
    ]
    outside = make_bundle(tmp_path, 7, 90)
    link = root / "backup-20200102T000000Z"
    link.symlink_to(outside, target_is_directory=True)
    empty = root / "backup-20200103T000000Z"
    empty.mkdir()
    make_full(root, 10)
    before = {path: listing(path) for path in (*manual, outside)}
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert names(block["pruned"]) == [scheduled.name] and not scheduled.exists()
    assert {path: listing(path) for path in before} == before
    assert link.is_symlink() and empty.is_dir()
    reasons = {row["name"]: row["reason"] for row in block["skipped"]}
    assert set(reasons) == {p.name for p in manual} | {link.name, empty.name}
    assert reasons[link.name] == "symlink" and "extra state" in reasons[manual[3].name]


def test_a_checkpoint_is_not_a_restorable_backup(deploy):
    plan, _path, root = deploy
    old = make_full(root, 20)
    checkpoint = root / "backup-20200101T000000Z"
    state = root.parent / "current"
    initialize_state(state)
    deploy_upgrade.take_checkpoint(state, checkpoint)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert checkpoint.exists() and old.exists() and len(block["kept"]) == 2
    assert [r["reason"].split(":")[0] for r in block["skipped"]] == ["checkpoint"]


@pytest.mark.parametrize("failure", ["restart", "smoke"])
def test_a_failed_upgrade_prunes_nothing_and_its_resume_does(deploy, monkeypatch, failure):
    plan, _path, root = deploy
    old = [make_full(root, days) for days in (30, 20, 10)]
    fakes = Fakes(fail_restart="executor" if failure == "restart" else None)
    with monkeypatch.context() as patch:
        if failure == "smoke":
            real, calls = deploy_upgrade.preflight, []

            def failing_smoke(plan, **options):
                findings, blocking = real(plan, **options)
                calls.append(1)
                if len(calls) > 1:
                    findings.append(
                        deploy_upgrade.deploy_check.Finding("test.smoke", "state", "fail", "no")
                    )
                return findings, blocking

            patch.setattr(deploy_upgrade, "preflight", failing_smoke)
        document = run(plan, fakes, execute=True)
    step = "smoke" if failure == "smoke" else "restart:executor"
    assert document["failed_step"] == step and "backup_retention" not in document
    assert all(path.exists() for path in old)

    receipt = deploy_upgrade.write_receipt(plan, document)
    state = {"started": False}

    def runner(argv, timeout):
        state["started"] = True
        return 0, "ok"

    def probe(health, **_):
        up = state["started"] or failure == "smoke" or health.path.endswith("control")
        return up, "healthy" if up else "down"

    resumed = deploy_upgrade.resume_upgrade(
        plan, receipt, step, runner=runner, probe=probe, sleep=lambda _s: None
    )
    assert resumed["result"] == "ok", resumed["steps"]
    block = resumed["backup_retention"]
    assert names(block["kept"]) == [document["backup"]["name"], old[2].name]
    assert names(block["pruned"]) == [old[0].name, old[1].name]


def test_an_error_is_a_warning_and_the_upgrade_still_succeeds(deploy, monkeypatch):
    plan, _path, root = deploy
    old = [make_full(root, days) for days in (30, 20, 10)]

    def broken(*_a, **_k):
        raise PermissionError(13, "denied", str(root))

    monkeypatch.setattr(sb, "remove_tree", broken)
    document = run(plan, Fakes(), execute=True)
    block = document["backup_retention"]
    assert document["result"] == "ok" and document["failed_step"] is None
    assert block["pruned"] == [] and names(block["skipped"]) == [old[0].name, old[1].name]
    assert any("backup retention" in w for w in document["warnings"])
    assert str(root) not in json.dumps(block)


def test_a_running_retention_pass_is_not_raced(deploy):
    plan, _path, root = deploy
    old = [make_full(root, days) for days in (30, 20, 10)]
    with storage_retention.pass_lock(root.parent / "state"):
        document = run(plan, Fakes(), execute=True)
    assert document["result"] == "ok" and all(path.exists() for path in old)
    assert "another retention" in document["backup_retention"]["error"]


@pytest.mark.parametrize("change", ["swapped", "floor"])
def test_what_was_examined_is_checked_again_right_before_the_removal(deploy, monkeypatch, change):
    """A backup replaced after it was examined stays, and a kept one that rots stops the rest."""
    plan, _path, root = deploy
    oldest, newest = make_full(root, 30), make_full(root, 10)
    real = retention._examine

    def examine(*args):
        found = real(*args)
        if change == "floor":
            corrupt(newest)
        else:
            shutil.rmtree(oldest)
            oldest.symlink_to(newest, target_is_directory=True)
        return found

    monkeypatch.setattr(retention, "_examine", examine)
    document = run(plan, Fakes(), execute=True)
    block = document["backup_retention"]
    assert document["result"] == "ok" and block["pruned"] == [] and block["error"]
    assert os.path.lexists(oldest) and (newest / "snapshot.sqlite3").exists()


# --- full bundles, snapshots and the storage retention policy ------------------------------------


@pytest.fixture
def migrating(tmp_path):
    """A plan whose upgrade migrates, so its own backup is a pre-migration snapshot."""
    plan, _path, _state = make_plan(tmp_path, with_config=False)
    return plan, tmp_path / "backups"


def test_snapshots_never_push_out_full_backups(migrating):
    plan, root = migrating
    full = [make_full(root, days, auto=True) for days in (40, 30)]
    old, newest = make_snapshot(root, 20), make_snapshot(root, 10)
    preview = run(plan, Fakes(), execute=False)["backup_retention"]
    assert preview["expects_new_backup"] is True and preview["expects_full_backup"] is False
    # The upgrade's own snapshot becomes the newest one, so both existing ones may go.
    assert names(preview["would_prune"]) == [old.name, newest.name]
    document = run(plan, Fakes(), execute=True)
    block = document["backup_retention"]
    assert all(path.exists() for path in full) and block["error"] is None
    assert names(block["pruned"]) == names(preview["would_prune"])
    own = document["backup"]["name"]
    assert names(block["kept"]) == [own, full[1].name, full[0].name]


@pytest.mark.parametrize("count", [0, 1])
def test_with_fewer_than_two_full_backups_nothing_verified_is_pruned(migrating, count):
    plan, root = migrating
    made = [make_full(root, 40 + n) for n in range(count)]
    made += [make_snapshot(root, days) for days in (30, 20, 10)]
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert block["pruned"] == [] and all(path.exists() for path in made)
    assert "fewer than 2 verified full" in block["kept"][-1]["reason"]


def test_the_newest_snapshot_stays_beside_the_floor(deploy):
    plan, _path, root = deploy  # the deploy's own backup is a full one
    make_full(root, 40)
    old, newest = make_snapshot(root, 30), make_snapshot(root, 20)
    full = make_full(root, 10)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert not old.exists() and newest.exists() and full.exists()
    assert newest.name in names(block["kept"]) and len(block["pruned"]) == 2


def test_copies_of_one_backup_count_once(migrating):
    plan, root = migrating
    oldest = make_full(root, 40)
    copies = [make_full(root, 20 + n, n=7) for n in range(2)]
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert block["pruned"] == [] and oldest.exists() and all(c.exists() for c in copies)


def test_the_policys_keep_last_is_honoured(migrating):
    plan, root = migrating
    made = [make_full(root, days, auto=True) for days in (60, 50, 40, 30, 20, 10)]
    write_policy(root, backup_keep_last=5, backup_max_age_days=1, scheduled_backup_prune=True)
    preview = run(plan, Fakes(), execute=False)
    assert "floor: 5 full" in preview["planned"][-2]
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert block["keep"] == 2 and block["floor"] == 5
    assert block["policy"]["status"] == "applies" and block["policy"]["backup_keep_last"] == 5
    assert names(block["pruned"]) == [made[0].name]
    assert names(preview["backup_retention"]["would_prune"]) == [made[0].name]


def test_a_policy_minimum_raises_the_floor(migrating):
    plan, root = migrating
    made = [make_full(root, days) for days in (50, 40, 30, 20)]
    write_policy(root, backup_min_restorable=3)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert block["floor"] == 3 and names(block["pruned"]) == [made[0].name]


def test_the_policys_daily_backups_stay(migrating):
    plan, root = migrating
    made = [make_full(root, days, auto=True) for days in (50, 40, 30, 20)]
    write_policy(root, backup_keep_daily=4, scheduled_backup_prune=True)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    # The deploy's own snapshot stands for today; the policy keeps three more days.
    assert names(block["pruned"]) == [made[0].name]
    assert block["policy"]["held"] == [made[1].name]


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"backup_max_age_days": 1},  # a rule, but the policy's own pruning is not on
        {"backup_max_age_days": 1, "scheduled_backup_prune": False},
    ],
)
def test_a_scheduled_backup_the_policy_would_not_remove_stays(migrating, extra):
    plan, root = migrating
    scheduled = [make_full(root, days, auto=True) for days in (60, 50, 40, 30)]
    write_policy(root, **extra)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert block["pruned"] == [] and all(path.exists() for path in scheduled)
    assert sorted(block["policy"]["held"]) == [p.name for p in scheduled[:2]]


@pytest.mark.parametrize("extra", [{}, {"backup_max_age_days": 1, "scheduled_backup_prune": True}])
def test_older_schema_full_backups_stay_under_the_policy(deploy, extra):
    """Once enough current-schema bundles verify, the policy's plan no longer lists the older
    ones: they are rollback points, not leftovers."""
    plan, _path, root = deploy
    older = []
    for i, days in enumerate((70, 60, 50, 40)):
        created = NOW - timedelta(days=days)
        prefix = "backup-auto-" if i == 3 else "backup-"
        name = prefix + created.strftime("%Y%m%dT%H%M%SZ")
        older.append(make_old(root, name, 100 + i, created, schema=OLD))
    current = [make_full(root, days) for days in (30, 20, 10)]
    write_policy(root, **extra)
    preview = run(plan, Fakes(), execute=False)["backup_retention"]
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert all(path.exists() for path in older) and block["error"] is None
    assert set(block["policy"]["held"]) == {p.name for p in older}
    # Current-schema deploy backups beyond the floor still go.
    assert names(block["pruned"]) == [current[0].name, current[1].name]
    assert names(preview["would_prune"]) == names(block["pruned"])


@pytest.mark.parametrize("extra", [{}, {"scheduled_backup_prune": False}])
def test_a_corrupt_backup_is_left_to_the_policy(deploy, monkeypatch, extra):
    plan, _path, root = deploy
    monkeypatch.setattr(sb, "UNRESTORABLE_QUIET", timedelta(seconds=-60))
    broken = make_full(root, 30)
    corrupt(broken)
    for days in (20, 10):
        make_full(root, days)
    write_policy(root, **extra)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert broken.exists() and (root / (broken.name + "-configs")).exists()
    assert broken.name not in names(block["pruned"]) and block["error"] is None
    [row] = [r for r in block["kept"] if not r["verified"]]
    assert row["name"] == broken.name
    assert row["reason"].endswith("left to the storage retention policy")
    assert block["policy"]["held"] == [broken.name]


def test_a_policy_for_another_directory_does_not_apply(migrating, tmp_path):
    plan, root = migrating
    made = [make_full(root, days, auto=True) for days in (40, 30, 20)]
    write_policy(root, backup_root=str(tmp_path / "elsewhere"), backup_keep_last=5)
    block = run(plan, Fakes(), execute=True)["backup_retention"]
    assert block["floor"] == 2 and block["policy"] == {"status": "other_directory"}
    assert names(block["pruned"]) == [made[0].name]


@pytest.mark.parametrize("execute", [True, False])
@pytest.mark.parametrize("content", [b"{not json", b'{"backup_keep_last": 0}', b"\xff"])
def test_an_invalid_policy_prunes_nothing(tmp_path, content, execute):
    state, root = tmp_path / "state", tmp_path / "backups"
    state.mkdir()
    root.mkdir()
    made = [make_full(root, days, auto=True) for days in (40, 30, 20)]
    (state / POLICY_FILE).write_bytes(content)
    block = retention.apply_retention(root, state, 2, execute=execute)
    assert all(path.exists() for path in made)
    assert block["pruned" if execute else "would_prune"] == []
    assert block["policy"] == {"status": "invalid"} and "nothing pruned" in block["error"]
    assert str(tmp_path) not in json.dumps(block)
