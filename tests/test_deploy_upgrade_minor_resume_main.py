"""deploy-upgrade: an already-broken minor unit warns, resume from a recorded step, main only
(ADR 0261)."""

from __future__ import annotations

import itertools
import json
import sqlite3
import subprocess

import pytest
from test_deploy_upgrade import make_plan

from tessera_control import deploy_upgrade
from tessera_control.cli import main
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import DATABASE_NAME

SERVICES = ("control", "development-poll", "salad-executor")


class Units:
    """A recording runner and a health probe whose answers are set per unit.

    ``before`` answers the pre-deploy snapshot (a probe without ``not_before``); ``after``
    answers the probes made while waiting for a started unit."""

    def __init__(self, *, before=(), after=()):
        self.calls: list[list[str]] = []
        self.down_before = set(before)
        self.down_after = set(after)

    def runner(self, argv, timeout):
        self.calls.append(list(argv))
        return 0, "ok"

    def probe(self, health, **kwargs):
        name = health.path.rsplit("/", 1)[-1]
        down = self.down_after if "not_before" in kwargs else self.down_before
        return (False, "service degraded") if name in down else (True, "healthy")


def ticking_clock():
    ticks = itertools.count(0, 5)
    return lambda: float(next(ticks))


def execute(plan, units):
    return deploy_upgrade.run_upgrade(
        plan,
        execute=True,
        runner=units.runner,
        probe=units.probe,
        sleep=lambda _s: None,
        clock=ticking_clock(),
    )


def resume(plan, receipt, step, units, **extra):
    return deploy_upgrade.resume_upgrade(
        plan,
        receipt,
        step,
        runner=units.runner,
        probe=units.probe,
        sleep=lambda _s: None,
        clock=ticking_clock(),
        **extra,
    )


def steps(document):
    return {s["step"]: s for s in document["steps"]}


# -- an already-broken minor unit only warns -------------------------------------------------


def test_a_minor_unit_failing_before_the_deploy_is_a_warning_not_a_halt(tmp_path):
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    units = Units(before={"development-poll"}, after={"development-poll"})
    document = execute(plan, units)
    assert document["result"] == "ok", document["steps"]
    assert document["pre_deploy_health"]["development-poll"]["healthy"] is False
    assert document["pre_deploy_health"]["control"]["healthy"] is True
    step = steps(document)["health:development-poll"]
    assert step["ok"] is True and step.get("warning") is True
    assert any(w.startswith("health:development-poll") for w in document["warnings"])
    # The units after it were still started and checked.
    assert ["restart-salad-executor"] in units.calls
    assert steps(document)["health:salad-executor"]["ok"] is True
    tolerated = [r for r in document["services"] if r.get("tolerated")]
    assert [(r["step"], r["name"], r["ok"]) for r in tolerated] == [
        ("health", "development-poll", False)
    ]


def test_a_minor_unit_healthy_before_and_failing_after_still_halts(tmp_path):
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    units = Units(after={"development-poll"})
    document = execute(plan, units)
    assert document["result"] == "failed"
    assert document["failed_step"] == "health:development-poll"
    assert ["restart-salad-executor"] not in units.calls
    assert not document.get("warnings")


@pytest.mark.parametrize("core", ["control", "salad-executor"])
def test_a_core_unit_failing_always_halts_even_if_it_was_failing_before(tmp_path, core):
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    units = Units(before={core}, after={core})
    document = execute(plan, units)
    assert document["result"] == "failed"
    assert document["failed_step"] == f"health:{core}"
    assert set(document["core_services"]) == {"control", "salad-executor", "salad-safety"}


def test_the_core_set_is_explicit():
    assert frozenset({"control", "salad-executor", "salad-safety"}) == (
        deploy_upgrade.CORE_SERVICES
    )


# -- resume from a recorded step -------------------------------------------------------------


def failed_run(tmp_path):
    """An execute run that halted at ``health:development-poll``, with its receipt written."""
    plan, path, state = make_plan(tmp_path, services=SERVICES)
    document = execute(plan, Units(after={"development-poll"}))
    assert document["failed_step"] == "health:development-poll"
    receipt = deploy_upgrade.write_receipt(plan, document)
    return plan, path, state, receipt, document


def test_resume_continues_from_the_failed_step_and_records_the_resume(tmp_path):
    plan, _path, _state, receipt, stored = failed_run(tmp_path)
    # The unit's credential was fixed by hand; the later unit is still stopped.
    units = Units(before={"salad-executor"})
    document = resume(plan, receipt, "health:development-poll", units)
    assert document["result"] == "ok", document["steps"]
    assert document["resume"]["from_step"] == "health:development-poll"
    assert document["resume"]["receipt_sha256"] == json.loads(receipt.read_text())["receipt_sha256"]
    assert document["resume"]["receipt_failed_step"] == "health:development-poll"
    # Nothing before the resume point is re-run: no stop, backup, migrate or earlier restart;
    # the resumed health step waits without a restart, the later unit is restarted.
    assert units.calls == [["restart-salad-executor"]]
    names = [s["step"] for s in document["steps"]]
    assert names == [
        "resume-check",
        "health:control",
        "health:development-poll",
        "restart:salad-executor",
        "health:salad-executor",
        "smoke",
    ]
    assert sorted((r["name"], r["step"], "carried_from" in r) for r in document["services"]) == [
        ("control", "health", False),
        ("control", "restart", True),
        ("development-poll", "health", False),
        ("development-poll", "restart", True),
        ("salad-executor", "health", False),
        ("salad-executor", "restart", False),
    ]
    assert document["backup"]["name"] == stored["backup"]["name"]
    assert document["schema_version"]["after"] == LATEST_SCHEMA_VERSION
    written = deploy_upgrade.write_receipt(plan, document)
    assert json.loads(written.read_text())["resume"]["from_step"] == "health:development-poll"
    # The receipt is now marked resumed by the new one: it cannot be resumed a second time.
    again = Units(before={"salad-executor"})
    with pytest.raises(deploy_upgrade.ResumeRefused, match="already resumed"):
        resume(plan, receipt, "health:development-poll", again)
    assert again.calls == []


def test_resume_carries_the_pre_deploy_snapshot_so_a_pre_broken_minor_unit_still_warns(
    tmp_path,
):
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    # Pre-broken minor unit and then a core unit that fails: the run halts at the core unit.
    units = Units(before={"development-poll"}, after={"development-poll", "salad-executor"})
    first = execute(plan, units)
    assert first["failed_step"] == "health:salad-executor"
    receipt = deploy_upgrade.write_receipt(plan, first)
    still = Units(before={"development-poll"}, after={"development-poll"})
    document = resume(plan, receipt, "health:salad-executor", still)
    assert document["result"] == "ok", document["steps"]
    assert steps(document)["health:development-poll"]["warning"] is True


def test_resume_refuses_a_step_already_passed(tmp_path):
    plan, _path, _state, receipt, _ = failed_run(tmp_path)
    with pytest.raises(deploy_upgrade.ResumeRefused, match="already passed"):
        resume(plan, receipt, "restart:control", Units())


def test_resume_refuses_a_step_that_would_skip_the_failed_one(tmp_path):
    plan, _path, _state, receipt, _ = failed_run(tmp_path)
    with pytest.raises(deploy_upgrade.ResumeRefused, match="would skip"):
        resume(plan, receipt, "smoke", Units())


def test_resume_refuses_a_different_target_commit(tmp_path):
    plan, _path, _state, receipt, _ = failed_run(tmp_path)
    other = plan.model_copy(update={"source_revision": "b" * 40})
    units = Units()
    with pytest.raises(deploy_upgrade.ResumeRefused, match="target commit"):
        resume(other, receipt, "health:development-poll", units)
    assert units.calls == []


def test_resume_refuses_when_the_stored_schema_does_not_match(tmp_path):
    plan, _path, state, receipt, _ = failed_run(tmp_path)
    with sqlite3.connect(state / DATABASE_NAME) as db:
        db.execute("UPDATE schema_meta SET schema_version=?", (LATEST_SCHEMA_VERSION - 1,))
    with pytest.raises(deploy_upgrade.ResumeRefused, match="schema"):
        resume(plan, receipt, "health:development-poll", Units())


def test_resume_refuses_an_edited_receipt_and_one_outside_the_receipt_dir(tmp_path):
    plan, _path, _state, receipt, _ = failed_run(tmp_path)
    document = json.loads(receipt.read_text())
    document["source_revision"] = "a" * 40
    document["failed_step"] = "smoke"
    receipt.write_text(json.dumps(document))
    with pytest.raises(deploy_upgrade.ResumeRefused, match="digest"):
        resume(plan, receipt, "smoke", Units())
    outside = tmp_path / "elsewhere.json"
    outside.write_text(receipt.read_text())
    with pytest.raises(deploy_upgrade.ResumeRefused, match="receipt directory"):
        resume(plan, outside, "smoke", Units())


def test_resume_refuses_a_step_that_is_not_idempotent_and_a_finished_run(tmp_path):
    plan, _path, _state, receipt, _ = failed_run(tmp_path)
    for step in ("migrate", "backup", "stop:control", "preflight"):
        with pytest.raises(deploy_upgrade.ResumeRefused, match="not a resumable step"):
            resume(plan, receipt, step, Units())
    done = deploy_upgrade.resume_upgrade  # a resumed run that finished cannot be resumed again
    finished = resume(plan, receipt, "health:development-poll", Units(before={"salad-executor"}))
    path = deploy_upgrade.write_receipt(plan, finished)
    with pytest.raises(deploy_upgrade.ResumeRefused, match="nothing to resume"):
        done(plan, path, "smoke", runner=Units().runner, probe=Units().probe)


def test_resumable_steps_come_from_the_plan(tmp_path):
    plan, _path, _state = make_plan(tmp_path, services=("control", "executor"))
    assert deploy_upgrade.resumable_steps(plan) == [
        "config-fixes",
        "restart:control",
        "health:control",
        "restart:executor",
        "health:executor",
        "smoke",
    ]


def test_the_command_needs_execute_and_a_receipt_to_resume(tmp_path, capsys, monkeypatch):
    _plan, path, _state = make_plan(tmp_path, with_config=False)
    argv = ["tessera", "deploy-upgrade", "--plan", str(path), "--resume-from", "smoke"]
    monkeypatch.setattr("sys.argv", argv)
    assert main() == 2
    assert "--resume-from needs --execute and --receipt" in capsys.readouterr().err
    monkeypatch.setattr("sys.argv", [*argv, "--execute", "--receipt", str(tmp_path / "no.json")])
    assert main() == 2
    assert "receipt" in capsys.readouterr().err


# -- main only -----------------------------------------------------------------------------


@pytest.mark.real_main_only
@pytest.mark.parametrize(
    ("branch", "head", "expected"),
    [
        ("merge-q", "a" * 40, "is on branch merge-q, not main"),
        (None, "a" * 40, "detached HEAD"),
        ("main", "c" * 40, "main is at cccccccccccc, not the target aaaaaaaaaaaa"),
    ],
)
def test_a_deploy_not_from_main_at_the_target_is_refused(
    tmp_path, monkeypatch, branch, head, expected
):
    plan, _path, state = make_plan(tmp_path, services=SERVICES)
    monkeypatch.setattr(deploy_upgrade, "source_checkout", lambda root: (branch, head))
    before = (state / DATABASE_NAME).read_bytes()
    units = Units()
    document = execute(plan, units)
    assert document["result"] == "failed" and document["failed_step"] == "preflight"
    blocking = " | ".join(document["preflight"]["blocking"])
    assert "source.main_only" in blocking and expected in blocking
    assert units.calls == []  # nothing was stopped
    assert (state / DATABASE_NAME).read_bytes() == before


@pytest.mark.real_main_only
def test_a_deploy_from_main_at_the_target_goes_ahead(tmp_path, monkeypatch):
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    monkeypatch.setattr(deploy_upgrade, "source_checkout", lambda root: ("main", "a" * 40))
    document = execute(plan, Units())
    assert document["result"] == "ok", document["steps"]


@pytest.mark.real_main_only
def test_a_plan_without_a_target_commit_is_refused(tmp_path):
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    plan = plan.model_copy(update={"source_revision": None})
    document = execute(plan, Units())
    assert "no source_revision" in " | ".join(document["preflight"]["blocking"])


@pytest.mark.real_main_only
def test_the_guard_reads_a_real_checkout(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    (repo / "f").write_text("x")
    git("add", "f")
    git("commit", "-qm", "one")
    head = git("rev-parse", "HEAD")
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    plan = plan.model_copy(update={"repo_root": str(repo), "source_revision": head})
    assert deploy_upgrade.main_only_refusals(plan) == []
    git("checkout", "-q", "-b", "merge-branch")
    refused = deploy_upgrade.main_only_refusals(plan)
    assert refused and "branch merge-branch, not main" in refused[0]


@pytest.mark.real_main_only
def test_resume_also_requires_main(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy_upgrade, "source_checkout", lambda root: ("main", "a" * 40))
    plan, _path, _state, receipt, _ = failed_run(tmp_path)
    monkeypatch.setattr(deploy_upgrade, "source_checkout", lambda root: ("other", "a" * 40))
    units = Units(before={"salad-executor"})
    document = resume(plan, receipt, "health:development-poll", units)
    assert document["failed_step"] == "resume-check"
    assert units.calls == []
    # A blocked resume changed nothing: once on main again, the same receipt resumes.
    deploy_upgrade.write_receipt(plan, document)
    monkeypatch.setattr(deploy_upgrade, "source_checkout", lambda root: ("main", "a" * 40))
    retried = resume(plan, receipt, "health:development-poll", Units(before={"salad-executor"}))
    assert retried["result"] == "ok", retried["steps"]


def test_every_resumed_health_wait_needs_a_health_file_newer_than_the_resume(tmp_path):
    plan, _path, _state, receipt, _stored = failed_run(tmp_path)
    seen = []

    class Recording(Units):
        def probe(self, health, **kwargs):
            if "not_before" in kwargs:
                seen.append((health.path.rsplit("/", 1)[-1], kwargs["not_before"]))
            return super().probe(health, **kwargs)

    resumed_at = 2_000_000_000.0
    document = resume(
        plan,
        receipt,
        "health:development-poll",
        Recording(before={"salad-executor"}),
        wall=lambda: resumed_at,
    )
    assert document["result"] == "ok", document["steps"]
    # The unit before the resume point and the resumed unit are both held to the resume's own
    # start, so neither can pass on an old process's file; the restarted unit uses its restart.
    assert ("control", resumed_at) in seen
    assert ("development-poll", resumed_at) in seen
    assert all(when is not None for name, when in seen if name == "salad-executor")


def test_a_unit_before_the_resume_point_gets_a_health_wait_not_one_probe(tmp_path):
    plan, _path, _state, receipt, _stored = failed_run(tmp_path)

    class SlowControl(Units):
        polls = 0

        def probe(self, health, **kwargs):
            if "not_before" in kwargs and health.path.endswith("/control"):
                SlowControl.polls += 1
                if SlowControl.polls < 3:  # its next loop has not written the file yet
                    return False, "health file predates the restart"
            return super().probe(health, **kwargs)

    document = resume(
        plan, receipt, "health:development-poll", SlowControl(before={"salad-executor"})
    )
    assert document["result"] == "ok", document["steps"]
    assert SlowControl.polls == 3


@pytest.mark.parametrize(
    ("failed_after", "point", "running"),
    [
        ({"development-poll"}, "health:development-poll", "salad-executor"),
        ({"salad-executor"}, "health:salad-executor", None),
    ],
)
def test_a_resume_refuses_while_a_unit_it_would_restart_is_up(
    tmp_path, failed_after, point, running
):
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    first = execute(plan, Units(after=failed_after))
    assert first["failed_step"] == point
    receipt = deploy_upgrade.write_receipt(plan, first)
    units = Units()  # every unit reports healthy: someone started them by hand
    if running is None:
        # Nothing after the resumed unit is restarted: there is nothing to guard.
        assert resume(plan, receipt, point, units)["result"] == "ok"
        return
    with pytest.raises(deploy_upgrade.ResumeRefused, match=f"service {running} reports healthy"):
        resume(plan, receipt, point, units)
    assert units.calls == []


def test_a_restart_resume_refuses_while_the_unit_it_restarts_is_up(tmp_path):
    plan, _path, _state = make_plan(tmp_path, services=SERVICES)

    class FailingRestart(Units):
        def runner(self, argv, timeout):
            self.calls.append(list(argv))
            return (1, "no") if argv == ["restart-salad-executor"] else (0, "ok")

    first = execute(plan, FailingRestart())
    assert first["failed_step"] == "restart:salad-executor"
    receipt = deploy_upgrade.write_receipt(plan, first)
    # The executor was started by hand after the halt (as on the day this rule came from).
    units = Units()
    with pytest.raises(deploy_upgrade.ResumeRefused, match="service salad-executor reports"):
        resume(plan, receipt, "restart:salad-executor", units)
    assert units.calls == []
    stopped = Units(before={"salad-executor"})
    document = resume(plan, receipt, "restart:salad-executor", stopped)
    assert document["result"] == "ok", document["steps"]
    assert stopped.calls == [["restart-salad-executor"]]


def test_resume_at_config_fixes_needs_the_services_stopped(tmp_path, monkeypatch):
    from tessera_control import deploy_config

    plan, _path, _state = make_plan(tmp_path, services=SERVICES)
    real = deploy_config.apply_drop_removed_keys

    def broken(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(deploy_config, "apply_drop_removed_keys", broken)
    first = execute(plan, Units())
    assert first["failed_step"] == "config-fixes"
    receipt = deploy_upgrade.write_receipt(plan, first)
    monkeypatch.setattr(deploy_config, "apply_drop_removed_keys", real)
    with pytest.raises(deploy_upgrade.ResumeRefused, match="reports healthy"):
        resume(plan, receipt, "config-fixes", Units())
    stopped = Units(before=set(SERVICES))  # stopped: unhealthy until restarted
    document = resume(plan, receipt, "config-fixes", stopped)
    assert document["result"] == "ok", document["steps"]
    assert [s["step"] for s in document["steps"]][:2] == ["resume-check", "config-fixes"]
    assert document["backup"]["config_backups"] == first["backup"]["config_backups"]
    assert stopped.calls == [["restart-" + name] for name in SERVICES]
