"""README quickstart checker with fake child processes; no service is started."""

import importlib.util
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "check_readme_quickstart", ROOT / "scripts/check_readme_quickstart.py"
)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def test_script_commands_match_current_readme():
    script.check_readme_matches((ROOT / "README.md").read_text())


def test_drifted_readme_is_rejected():
    text = "### Local desktop/control setup\n\n```sh\nuv sync\n```\n\n## Next\n"
    assert script.readme_quickstart_commands(text) == ["uv sync"]
    with pytest.raises(ValueError, match="no longer documents"):
        script.check_readme_matches(text)
    with pytest.raises(ValueError, match="no 'Local desktop"):
        script.readme_quickstart_commands("nothing")


def test_free_port_is_loopback_usable_and_commands_are_locked():
    assert 0 < script.free_loopback_port() < 65536
    assert script.tessera("init")[:4] == ["uv", "run", "--locked", "tessera"]


def test_workflow_calls_the_script():
    workflow = (ROOT / ".github/workflows/readme-quickstart.yml").read_text()
    assert "scripts/check_readme_quickstart.py" in workflow


STEPS = [
    "readme-commands",
    "uv-sync",
    "python-source",
    "init",
    "owner-header-mode",
    "serve-health",
    "backup",
    "backup-manifest",
    "migrate",
    "restore",
    "deploy-check",
]


STOPPED = ["terminate", "wait", "kill_group", "wait"]


class FakeServer:
    def __init__(self, *, stubborn=False, interrupted=False):
        self.calls = []
        self.stubborn = stubborn
        self.interrupted = interrupted
        self.pid = None

    def poll(self):
        return None

    def terminate(self):
        self.calls.append("terminate")

    def wait(self, timeout=None):
        self.calls.append("wait")
        if self.stubborn and "kill_group" not in self.calls:
            raise subprocess.TimeoutExpired("serve", timeout)
        if self.interrupted and "kill_group" not in self.calls:
            raise KeyboardInterrupt
        return 0


class FakeTessera:
    """Stands in for every child process and writes the files the real commands would."""

    def __init__(self, scratch_root):
        self.scratch_root = scratch_root
        self.commands = []
        self.envs = []
        self.fail = None
        self.header_mode = 0o600
        self.manifest = '{"backup_id": "abc"}'
        self.health_error = None
        self.server = FakeServer()

    @property
    def verbs(self):
        known = {"sync", "-c", "init", "serve", "backup", "migrate", "restore", "deploy-check"}
        return [next(word for word in command if word in known) for command in self.commands]

    def run(self, command, *, timeout, env=None):
        self.commands.append(command)
        self.envs.append(env)
        verb = self.verbs[-1]
        if verb == self.fail:
            raise script.CommandError(f"{verb} exited 3", f"{verb} stdout\n{verb} stderr")
        if verb == "-c":
            return str(ROOT / "src/tessera_control/__init__.py") + "\n"
        if verb == "init":
            state = Path(command[-1])
            state.mkdir()
            (state / "owner.header").touch()
            (state / "owner.header").chmod(self.header_mode)
        elif verb == "backup":
            Path(command[-1]).mkdir()
            if self.manifest is not None:
                (Path(command[-1]) / "manifest.json").write_text(self.manifest)
        elif verb == "restore":
            Path(command[-1]).mkdir()
            (Path(command[-1]) / "tessera.sqlite3").touch()
        return ""

    def popen(self, command, *, stdout, **options):
        self.commands.append(command)
        self.envs.append(options["env"])
        assert options["start_new_session"] is True
        stdout.write("server log line\n")
        stdout.flush()
        return self.server

    def wait_healthy(self, base, process, deadline):
        assert base.startswith("http://127.0.0.1:")
        if self.health_error is not None:
            raise self.health_error


@pytest.fixture
def fake(monkeypatch, tmp_path):
    fake = FakeTessera(tmp_path)
    monkeypatch.delenv("TESSERA_PYTHON", raising=False)
    monkeypatch.setattr(script.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(script, "run", fake.run)
    monkeypatch.setattr(script.subprocess, "Popen", fake.popen)
    monkeypatch.setattr(script, "wait_healthy", fake.wait_healthy)
    monkeypatch.setattr(script, "kill_group", lambda server: server.calls.append("kill_group"))
    return fake


def assert_failed(fake, capsys, step, reason):
    """Run with --json and check the report, the stderr diagnostic and scratch cleanup."""
    assert script.main(["--skip-sync", "--json"]) == 1
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["ok"] is False
    assert report["failed_step"] == step
    assert [entry["name"] for entry in report["steps"]] == STEPS
    index = STEPS.index(step)
    failed = report["steps"][index]
    assert failed["status"] == "failed"
    assert reason in failed["error"]
    assert "failed" not in {entry["status"] for entry in report["steps"][:index]}
    for entry in report["steps"][index + 1 :]:
        assert (entry["status"], entry["detail"]) == ("skipped", f"not run: {step} failed")
    assert f"FAILED step: {step}: {failed['error']}" in captured.err
    assert "Traceback" not in captured.err
    assert list(fake.scratch_root.iterdir()) == []
    return failed, captured.err


def test_success_runs_every_named_step(fake, capsys):
    assert script.main([]) == 0
    captured = capsys.readouterr()
    assert captured.out.endswith("README quickstart: ok\n")
    for step in STEPS:
        assert f": {step} (" in captured.out
    assert fake.verbs == ["sync", "init", "serve", "backup", "migrate", "restore", "deploy-check"]
    assert fake.server.calls == STOPPED
    assert list(fake.scratch_root.iterdir()) == []


def test_success_json_is_the_only_stdout(fake, capsys):
    assert script.main(["--skip-sync", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["failed_step"] is None
    assert [entry["name"] for entry in report["steps"]] == STEPS
    statuses = {entry["name"]: entry["status"] for entry in report["steps"]}
    assert {name for name, status in statuses.items() if status == "skipped"} == {
        "uv-sync",
        "python-source",
    }
    assert all(entry["duration_s"] >= 0 and entry["detail"] for entry in report["steps"])


@pytest.mark.parametrize("step", ["init", "backup", "migrate", "restore", "deploy-check"])
def test_failing_command_is_named_and_stops_the_run(fake, capsys, step):
    fake.fail = step
    failed, stderr = assert_failed(fake, capsys, step, f"{step} exited 3")
    assert failed["output"] == f"{step} stdout\n{step} stderr"
    assert f"{step} stderr" in stderr
    assert fake.verbs[-1] == step


def test_failure_without_json_is_named_on_stderr(fake, capsys):
    fake.fail = "init"
    assert script.main(["--skip-sync"]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("FAILED step: init: init exited 3\n")
    assert "init stderr" in captured.err
    assert "quickstart: ok" not in captured.out


@pytest.mark.parametrize("stubborn", [False, True])
def test_unhealthy_server_is_stopped_and_its_log_reported(fake, capsys, stubborn):
    fake.server = FakeServer(stubborn=stubborn)
    fake.health_error = RuntimeError("tessera serve did not become healthy in time")
    failed, stderr = assert_failed(fake, capsys, "serve-health", "did not become healthy")
    assert failed["output"] == "server log line"
    assert "server log line" in stderr
    assert fake.server.calls == STOPPED
    assert fake.verbs == ["init", "serve"]


def test_interrupt_stops_the_server(fake, capsys):
    fake.health_error = KeyboardInterrupt()
    assert_failed(fake, capsys, "serve-health", "interrupted")
    assert fake.server.calls == STOPPED


def test_second_signal_while_stopping_still_kills_the_server(fake, capsys):
    fake.health_error = KeyboardInterrupt()
    fake.server = FakeServer(interrupted=True)
    assert_failed(fake, capsys, "serve-health", "interrupted")
    assert fake.server.calls == STOPPED


@pytest.mark.parametrize("after", STEPS)
def test_signal_between_steps_is_reported_and_cleaned_up(fake, capsys, monkeypatch, after):
    def interrupted_print(*values, **options):
        if str(values[0]).split(" (")[0].endswith(f": {after}"):
            os.kill(os.getpid(), signal.SIGTERM)  # after the step, before the next one
        print(*values, **options)

    monkeypatch.setattr(script, "print", interrupted_print, raising=False)
    following = STEPS[STEPS.index(after) + 1 :]
    assert_failed(fake, capsys, following[0] if following else after, "interrupted")


def test_signal_outside_the_steps_has_no_traceback(fake, capsys, monkeypatch):
    def interrupted(*args, **options):
        raise KeyboardInterrupt

    monkeypatch.setattr(script, "resolve_python", interrupted)
    handlers = [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)]
    assert script.main(["--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": False, "failed_step": None, "steps": []}
    assert captured.err == "FAILED: interrupted before the first step\n"
    assert list(fake.scratch_root.iterdir()) == []
    assert handlers == [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)]


def test_ignored_environment_interpreter_is_noted(fake, capsys, monkeypatch):
    monkeypatch.setenv("TESSERA_PYTHON", sys.executable)
    note = "note: TESSERA_PYTHON is ignored without --skip-sync\n"
    assert script.main([]) == 0
    assert capsys.readouterr().err == note
    monkeypatch.setattr(script, "run", lambda *args, **options: "/other/tessera_control.py\n")
    script.main(["--skip-sync"])
    assert note not in capsys.readouterr().err


def test_public_owner_header_is_named(fake, capsys):
    fake.header_mode = 0o644
    assert_failed(fake, capsys, "owner-header-mode", "not private (mode 0644)")
    assert fake.verbs == ["init"]


@pytest.mark.parametrize(
    ("manifest", "reason"),
    [(None, "wrote no manifest"), ("{", "JSONDecodeError"), ("{}", "names no backup_id")],
)
def test_bad_backup_manifest_is_named(fake, capsys, manifest, reason):
    fake.manifest = manifest
    assert_failed(fake, capsys, "backup-manifest", reason)
    assert fake.verbs == ["init", "serve", "backup"]


def test_readme_drift_is_named_before_anything_runs(fake, capsys, monkeypatch):
    monkeypatch.setattr(script, "README_COMMANDS", ("tessera not-documented",))
    assert_failed(fake, capsys, "readme-commands", "no longer documents")
    assert fake.commands == []


def test_default_commands_use_locked_uv(fake):
    assert script.main(["--skip-sync"]) == 0
    assert all(command[:4] == ["uv", "run", "--locked", "tessera"] for command in fake.commands)
    assert set(fake.envs) == {None}


def test_python_option_uses_the_interpreter_and_this_source(fake, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/elsewhere")
    assert script.main(["--python", sys.executable]) == 0
    assert "sync" not in fake.verbs
    assert fake.verbs[0] == "-c"
    assert script.tessera("init", python="/venv/bin/python") == [
        "/venv/bin/python",
        "-m",
        "tessera_control.cli",
        "init",
    ]
    prefix = [os.path.abspath(sys.executable), "-m", "tessera_control.cli"]
    assert all(command[:3] == prefix for command in fake.commands[1:])
    expected = os.pathsep.join([str(ROOT / "src"), "/elsewhere"])
    assert all(env["PYTHONPATH"] == expected for env in fake.envs)


def test_foreign_source_is_rejected(fake, capsys, monkeypatch):
    monkeypatch.setenv("TESSERA_PYTHON", sys.executable)
    monkeypatch.setattr(script, "run", lambda *args, **options: "/other/tessera_control.py\n")
    assert_failed(fake, capsys, "python-source", "not this checkout")


def test_python_environment_fallback_needs_skip_sync(monkeypatch, tmp_path):
    link = tmp_path / "python"
    link.symlink_to(sys.executable)
    monkeypatch.setenv("TESSERA_PYTHON", str(link))
    assert script.resolve_python(None, skip_sync=False) is None
    assert script.resolve_python(None, skip_sync=True) == str(link)
    assert script.resolve_python("/other/python", skip_sync=True) == "/other/python"
    monkeypatch.delenv("TESSERA_PYTHON")
    assert script.resolve_python(None, skip_sync=True) is None


def test_run_reports_exit_code_timeout_and_missing_program():
    code = "import sys; print('to stdout'); print('to stderr', file=sys.stderr); sys.exit(3)"
    with pytest.raises(script.CommandError, match="exited 3") as caught:
        script.run([sys.executable, "-I", "-S", "-c", code], timeout=60)
    assert "to stdout" in caught.value.output and "to stderr" in caught.value.output
    with pytest.raises(script.CommandError, match="timed out after 0.2s"):
        script.run(["sleep", "60"], timeout=0.2)
    with pytest.raises(FileNotFoundError):
        script.run(["/no/such/program"], timeout=1)
