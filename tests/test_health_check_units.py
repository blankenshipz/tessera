"""Probe timers, the per-unit probe and the bounded restart helper under deploy/systemd."""

from __future__ import annotations

import ast
import configparser
import importlib.util
import json
import re
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest

from tessera_control import service_liveness

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "deploy" / "systemd"
SINGLE = [
    "development-poll", "salad-executor", "salad-guardian", "control", "agents", "approver",
    "reasoning", "a2a-peer", "research-review-runner", "submit-runner", "stuck-loop",
]  # fmt: skip
PAIRS = ["salad-executor", "salad-guardian"]


def script(name):
    loader = SourceFileLoader(name.replace("-", "_"), str(UNITS / name))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


@pytest.fixture(scope="module", autouse=True)
def _no_bytecode():
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    yield
    sys.dont_write_bytecode = old


@pytest.fixture(scope="module")
def check(_no_bytecode):
    return script("tessera-health-check")


@pytest.fixture(scope="module")
def healer(_no_bytecode):
    return script("tessera-probe-restart")


def parse(name):
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    assert parser.read(UNITS / name, encoding="utf-8")
    return parser


# -- units ------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", SINGLE)
def test_every_service_has_a_timer_for_its_probe(name):
    timer = parse(f"tessera-health-check-{name}.timer")
    assert timer["Timer"]["Unit"] == f"tessera-health-check@{name}.service"
    assert timer["Install"]["WantedBy"] == "timers.target"
    places = (UNITS, ROOT / "deploy" / "remote-agent-platform")
    assert any((place / f"tessera-{name}.service").exists() for place in places)


@pytest.mark.parametrize("name", PAIRS)
def test_pair_timers_probe_the_file_the_pair_writes(name, check):
    timer = parse(f"tessera-health-check-{name}@.timer")
    assert timer["Timer"]["Unit"] == f"tessera-health-check@{name}-%i.service"
    written = parse(f"tessera-{name}@.service")["Service"]["ExecStart"]
    assert f"--health-file /var/lib/tessera/health/{name}-%i.json" in written
    seen = []
    check_file, check.probe_file = check.probe_file, lambda *a: seen.append(a) or (True, "")
    try:
        check.probe(f"{name}-pair-a", {})
    finally:
        check.probe_file = check_file
    age = 120 if name == "salad-guardian" else 3600
    assert seen == [(f"/var/lib/tessera/health/{name}-pair-a.json", age)]


def test_the_probe_unit_passes_its_instance_and_takes_a_per_unit_override():
    service = parse("tessera-health-check@.service")["Service"]
    assert service["ExecStart"].endswith("tessera-health-check --unit %i")
    assert service["EnvironmentFile"] == "-/etc/tessera/health-check/%i.env"


def test_the_probe_runs_on_the_system_python_wherever_the_venv_is():
    service = parse("tessera-health-check@.service")["Service"]
    assert service["ExecStart"].split() == [
        "/usr/bin/python3", "-I", "/opt/tessera/deploy/systemd/tessera-health-check",
        "--unit", "%i",
    ]  # fmt: skip
    drop_ins = [p for p in UNITS.glob("tessera-health-check@*.d/*") if p.is_file()]
    assert drop_ins
    for path in [UNITS / "tessera-health-check@.service", *drop_ins]:
        assert "venv" not in path.read_text(), path


@pytest.mark.parametrize("name", ["tessera-health-check", "tessera-probe-restart"])
def test_scripts_run_by_the_system_python_import_only_the_standard_library(name):
    found = set()
    for node in ast.walk(ast.parse((UNITS / name).read_text())):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            found.add(node.module.split(".")[0])
    assert found and found <= sys.stdlib_module_names


def test_the_approver_probe_runs_as_the_user_that_can_read_its_file(check):
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    path = ROOT / "deploy" / "remote-agent-platform" / "tessera-approver.service"
    unit.read(path, encoding="utf-8")
    drop_in = parse("tessera-health-check@approver.service.d/user.conf")["Service"]
    assert drop_in["User"] == unit["Service"]["User"] == "tessera-approver"
    assert drop_in["Group"] == unit["Service"]["Group"] == "tessera-approver"
    assert set(drop_in) == {"User", "Group"}  # the interpreter stays the template's
    assert check.FILES["approver"] == unit["Service"]["WorkingDirectory"] + "/health.json"


def test_nothing_new_starts_by_itself():
    wants = parse("tessera.target")["Unit"]["Wants"]
    for name in ("tessera-alert-delivery.service", "tessera-probe-failed@.service"):
        assert not parse(name).has_section("Install") and name not in wants
    delivery = parse("tessera-alert-delivery.service")["Unit"]
    assert delivery["ConditionPathExists"] == "/etc/tessera/alert-delivery.json"
    for path in UNITS.glob("*.service"):
        assert not re.search(r"(?m)^On(Failure|Success)=", path.read_text()), path.name
    assert not list(UNITS.rglob("*.d/self-heal.conf"))


def test_new_files_hold_no_personal_path_address_or_secret():
    files = [p for p in UNITS.rglob("*") if p.is_file()]
    for path in [*files, ROOT / "docs" / "operations" / "health-and-alerts.md"]:
        text = path.read_text()
        assert "/home/" not in text and "/Users/" not in text, path
        assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text), path
        assert not re.search(r"(?i)(password|secret|token|api[_-]?key)\s*=\s*\S", text), path


# -- the probe --------------------------------------------------------------------------------


def health(path, age=0.0, **over):
    doc = {"schema": "tessera.service-health.v1", "state": "running", "loops": 1}
    path.write_text(json.dumps({**doc, "last_loop_at": time.time() - age, **over}))
    return {"TESSERA_HEALTH_FILE": str(path)}


@pytest.mark.parametrize(
    "unit, age, healthy",
    [
        ("salad-guardian", 60, True),
        ("salad-guardian", 600, False),
        ("salad-guardian-pair-a", 600, False),
        ("salad-executor", 600, True),
        ("salad-executor-pair-a", 600, True),
        ("development-poll", 600, True),
        ("development-poll", 7200, False),
    ],
)
def test_the_age_is_per_unit(check, tmp_path, unit, age, healthy):
    assert check.probe(unit, health(tmp_path / "h.json", age))[0] is healthy


def test_the_age_can_be_overridden_and_a_bad_setting_is_refused(check, tmp_path, capsys):
    env = health(tmp_path / "h.json", 600)
    assert check.probe("salad-guardian", {**env, "TESSERA_HEALTH_MAX_AGE_SECONDS": "900"})[0]
    argv = ["x", "--unit", "salad-guardian"]
    for bad in ("0", "-5", "nan", "inf", "soon", "86401"):
        assert check.main(argv, {**env, "TESSERA_HEALTH_MAX_AGE_SECONDS": bad}) == 2
    assert check.main(argv, {**env, "TESSERA_HEALTH_SOURCE": "guess"}) == 2
    assert check.main(argv, {"TESSERA_HEALTH_FILE": "relative"}) == 2
    assert check.main(["x", "--unit", "../etc"], env) == 2


def test_the_default_ages_agree_with_what_control_uses(check):
    assert check.MAX_AGES["approver"] == service_liveness.DEFAULT_MAX_AGES["approver"] == 120
    assert check.DEFAULT_MAX_AGE == service_liveness.DEFAULT_MAX_AGE_SECONDS


def test_the_two_argument_form_still_works(check, tmp_path, capsys):
    path = tmp_path / "h.json"
    health(path, 60)
    assert check.main(["x", str(path), "3600"]) == 0
    assert "healthy: age_seconds=60 loops=1" in capsys.readouterr().out
    assert check.main(["x", str(path), "10"]) == 1
    health(path, state="degraded", degraded_reason="worker_credential_rejected")
    assert check.main(["x", str(path), "3600"]) == 1
    assert "reason=worker_credential_rejected" in capsys.readouterr().out
    assert check.main(["x"]) == 2


def test_the_approver_shape_is_read(check, tmp_path):
    path = tmp_path / "h.json"
    env = {"TESSERA_HEALTH_FILE": str(path)}
    for state, age, healthy in (("ok", 5, True), ("degraded", 5, False), ("ok", 500, False)):
        doc = {"kind": "delegated_approver", "state": state, "tick_at": time.time() - age}
        path.write_text(json.dumps(doc))
        assert check.probe("approver", env)[0] is healthy


@pytest.mark.parametrize("body", ["", "[]", "{}", "[" * 30000, " " * 70000, '{"last_loop_at":1}'])
def test_a_bad_file_is_unhealthy_never_a_crash(check, tmp_path, body):
    path = tmp_path / "h.json"
    path.write_text(body)
    assert check.probe_file(str(path), 60)[0] is False
    link = tmp_path / "link"
    health(path)
    link.symlink_to(path)
    assert check.probe_file(str(link), 60)[0] is False


@pytest.mark.parametrize(
    "unit, active, result, healthy",
    [
        ("agents", "active", "success", True),
        ("agents", "inactive", "success", False),
        ("agents", "activating", "exit-code", False),
        ("agents", "failed", "exit-code", False),
        ("reasoning", "inactive", "success", True),
        ("reasoning", "failed", "exit-code", False),
    ],
)
def test_units_without_a_file_report_the_process_only(
    check, monkeypatch, unit, active, result, healthy
):
    def run(argv, **_):
        assert argv[-1] == f"tessera-{unit}.service"
        out = f"LoadState=loaded\nActiveState={active}\nSubState=x\nResult={result}\n"
        return SimpleNamespace(stdout=out.encode())

    monkeypatch.setattr(check, "subprocess", SimpleNamespace(
        run=run, PIPE=-1, DEVNULL=-3, SubprocessError=subprocess.SubprocessError))  # fmt: skip
    found, detail = check.probe(unit, {})
    assert found is healthy and detail.startswith("process only")


@pytest.mark.parametrize("name", PAIRS)
@pytest.mark.parametrize("separator", ["-", "@"])
def test_a_pair_is_asked_for_by_its_template_unit(check, monkeypatch, name, separator):
    asked, files = [], []
    monkeypatch.setattr(check, "probe_unit", lambda unit: asked.append(unit) or (True, ""))
    monkeypatch.setattr(check, "probe_file", lambda path, _age: files.append(path) or (True, ""))
    unit = f"{name}{separator}pair-a"
    check.probe(unit, {"TESSERA_HEALTH_SOURCE": "unit"})
    check.probe(name, {"TESSERA_HEALTH_SOURCE": "unit"})
    assert asked == [f"{name}@pair-a", name]
    check.probe(unit, {})
    assert files == [f"/var/lib/tessera/health/{name}-pair-a.json"]


@pytest.mark.parametrize("unit", ["control@x", "salad-guardian@", "salad-guardian@a@b", "a/b", ""])
def test_an_odd_unit_name_is_refused(check, capsys, unit):
    assert check.main(["x", "--unit", unit], {"TESSERA_HEALTH_SOURCE": "unit"}) == 2


def test_a_unit_that_is_not_installed_or_cannot_be_asked_is_unhealthy(check, monkeypatch):
    def fake(run):
        found = SimpleNamespace(
            run=run, PIPE=-1, DEVNULL=-3, SubprocessError=subprocess.SubprocessError
        )
        monkeypatch.setattr(check, "subprocess", found)

    absent = b"LoadState=not-found\nActiveState=inactive\nResult=success\n"
    fake(lambda *a, **k: SimpleNamespace(stdout=absent))
    assert check.probe("reasoning", {})[0] is False

    def broken(*_a, **_k):
        raise FileNotFoundError("systemctl")

    fake(broken)
    assert check.probe("agents", {})[0] is False


def test_control_is_asked_for_readiness_on_this_host_only(check, monkeypatch):
    seen = []
    monkeypatch.setattr(check, "probe_http", lambda url: seen.append(url) or (True, ""))
    check.probe("control", {})
    assert seen == ["http://localhost:8765/health/ready"]
    for url in ("http://example.test/", "https://localhost/", "http://u:p@localhost/"):
        assert check.main(["x", "--unit", "control"], {"TESSERA_HEALTH_URL": url}) == 2


# -- the bounded restart ----------------------------------------------------------------------


@pytest.fixture
def heal(healer, tmp_path):
    world = SimpleNamespace(now=1_000_000.0, restarted=[], ok=True, path=tmp_path)

    def run(unit):
        world.restarted.append(unit)
        return world.ok

    def call(verb, name="control", env=None):
        argv = ["x", verb, name]
        return healer.main(argv, env or {}, str(tmp_path), lambda: world.now, run)

    world.call = call
    return world


def test_it_restarts_only_after_n_failures_in_a_row(heal):
    assert [heal.call("failed"), heal.call("failed")] == [0, 0]
    heal.call("passed")
    assert [heal.call("failed"), heal.call("failed")] == [0, 0] and heal.restarted == []
    assert heal.call("failed") == 0 and heal.restarted == ["tessera-control.service"]


def test_it_latches_at_the_bound_until_an_operator_clears_it(heal):
    codes = [heal.call("failed") for _ in range(12)]
    assert len(heal.restarted) == 3 and codes[-1] == 4
    heal.now += 10 * 86400
    heal.call("passed")
    assert [heal.call("failed") for _ in range(5)] == [4] * 5  # time alone never re-arms it
    assert len(heal.restarted) == 3
    assert heal.call("clear") == 0
    for _ in range(3):
        heal.call("failed")
    assert len(heal.restarted) == 4


def test_restarts_outside_the_window_do_not_count(heal):
    for _ in range(5):
        for _ in range(3):
            heal.call("failed")
        heal.now += 86401
    assert len(heal.restarted) == 5


def test_a_clock_that_steps_back_does_not_give_more_restarts(heal):
    for _ in range(12):
        heal.call("failed")
        heal.now -= 5000
    assert len(heal.restarted) == 3


@pytest.mark.parametrize(
    "name",
    [
        "salad-guardian", "salad-executor", "salad-guardian@pair-a", "salad-executor@pair-a",
        "salad-guardian-pair-a", "salad-executor-pair-a", "tessera-salad-guardian.service",
        "SALAD-GUARDIAN", "reasoning", "sshd", "../control", "",
    ],
)  # fmt: skip
def test_guardian_executor_and_unknown_names_are_always_refused(heal, name):
    env = {"TESSERA_PROBE_FAILURES": "1"}
    assert [heal.call(verb, name, env) for verb in ("failed", "passed", "clear")] == [3, 3, 3]
    assert heal.restarted == [] and list(heal.path.iterdir()) == []


def test_the_denylist_holds_even_if_the_allowlist_is_edited(healer, monkeypatch):
    monkeypatch.setattr(healer, "ALLOWED", healer.ALLOWED | {"salad-guardian", "salad-executor"})
    assert healer.refused("salad-guardian") and healer.refused("salad-executor")
    assert not healer.refused("control")


def test_an_unusable_record_or_setting_restarts_nothing(heal):
    env = {"TESSERA_PROBE_FAILURES": "1"}
    for damage in ("{", "[]", '{"failures": 0}', '{"failures":0,"restarts":["x"],"latched":false}'):
        (heal.path / "control.json").write_text(damage)
        assert heal.call("failed", env=env) == 4
    (heal.path / "control.json").unlink()
    for bad in ("0", "x", "1000"):
        assert heal.call("failed", env={"TESSERA_PROBE_FAILURES": bad}) == 2
    assert heal.restarted == []


def test_a_failed_restart_is_reported_and_counted(heal):
    heal.ok = False
    env = {"TESSERA_PROBE_FAILURES": "1", "TESSERA_PROBE_MAX_RESTARTS": "2"}
    assert [heal.call("failed", env=env) for _ in range(4)] == [1, 1, 4, 4]


def test_only_a_running_service_is_restarted(healer, monkeypatch):
    seen = []
    fake = SimpleNamespace(
        run=lambda argv, **_: seen.append(argv) or SimpleNamespace(returncode=0),
        SubprocessError=subprocess.SubprocessError,
    )
    monkeypatch.setattr(healer, "subprocess", fake)
    assert healer.restart("tessera-control.service")
    assert seen == [["systemctl", "try-restart", "--", "tessera-control.service"]]
