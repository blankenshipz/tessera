#!/usr/bin/env python3
"""Run the README "Local desktop/control setup" commands non-interactively.

Runs the documented local path as named steps against a fresh temporary state
directory: README parity, ``uv sync --locked --extra mcp``, ``tessera init``,
the owner.header mode, ``tessera serve`` with a ``/health`` probe on a free
loopback port, then ``backup``, ``migrate``, ``restore`` and ``deploy-check``.
No provider, Docker or secret is used. The desktop steps (``npm``) and the
plan-driven ``deploy-upgrade`` / ``deploy-request`` are not exercised here.

The first failing step stops the run and is named on stderr
(``FAILED step: <name>: <reason>``) and, with ``--json``, in the report.

Usage: python scripts/check_readme_quickstart.py [--skip-sync] [--python PATH]
       [--json] [--timeout SECONDS]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README_COMMANDS = (
    "uv sync --locked --extra mcp",
    "uv run --locked tessera init --state-dir .tessera",
    "uv run --locked tessera serve --state-dir .tessera --port 8765",
)
EXCERPT_LINES = 40
EXCERPT_CHARS = 4000


class CommandError(RuntimeError):
    """A step failed; ``output`` holds the related stdout, stderr or server log."""

    def __init__(self, message: str, output: str = "") -> None:
        super().__init__(message)
        self.output = output


class StepSkipped(Exception):
    """The step does not apply to this invocation."""


def readme_quickstart_commands(readme_text: str) -> list[str]:
    """Return the fenced sh lines of the README local-setup section."""
    section = re.search(r"### Local desktop/control setup\n(.*?)\n##", readme_text, re.S)
    if section is None:
        raise ValueError("README has no 'Local desktop/control setup' section")
    commands: list[str] = []
    for block in re.findall(r"```sh\n(.*?)```", section.group(1), re.S):
        commands.extend(line.strip() for line in block.splitlines() if line.strip())
    return commands


def check_readme_matches(readme_text: str) -> None:
    documented = readme_quickstart_commands(readme_text)
    missing = [command for command in README_COMMANDS if command not in documented]
    if missing:
        raise ValueError(f"README quickstart no longer documents: {missing}")


def free_loopback_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def tessera(*arguments: str, python: str | None = None) -> list[str]:
    if python is not None:
        return [python, "-m", "tessera_control.cli", *arguments]
    return ["uv", "run", "--locked", "tessera", *arguments]


def resolve_python(option: str | None, *, skip_sync: bool) -> str | None:
    """Return the interpreter to use, or None for the default ``uv run --locked``.

    ``TESSERA_PYTHON`` counts only with ``--skip-sync``. Symlinks are kept: resolving
    a virtual environment's ``bin/python`` would lose the environment.
    """
    chosen = option or (os.environ.get("TESSERA_PYTHON") if skip_sync else None)
    if not chosen:
        return None
    return os.path.abspath(shutil.which(chosen) or chosen)


def child_env(python: str | None) -> dict[str, str] | None:
    """Put this checkout's ``src`` first, as the interpreter may have another one installed."""
    if python is None:
        return None
    paths = [str(ROOT / "src"), os.environ.get("PYTHONPATH", "")]
    return {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in paths if path)}


def kill_group(process: subprocess.Popen) -> None:
    """Kill a child started in its own session, with any descendants (``uv run`` has one)."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run(command: list[str], *, timeout: float, env: dict[str, str] | None = None) -> str:
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(process)
        stdout, stderr = process.communicate()
        raise CommandError(
            f"{' '.join(command)} timed out after {timeout:g}s", f"{stdout}\n{stderr}"
        ) from None
    except BaseException:
        kill_group(process)
        process.wait()
        raise
    if process.returncode != 0:
        raise CommandError(
            f"{' '.join(command)} exited {process.returncode}", f"{stdout}\n{stderr}"
        )
    return stdout


def stop_server(server: subprocess.Popen) -> None:
    """Stop the server; its process group is killed even if a signal interrupts the wait."""
    try:
        server.terminate()
        server.wait(timeout=15)
    except subprocess.TimeoutExpired:
        pass  # killed below
    finally:
        kill_group(server)
        server.wait(timeout=15)


def wait_healthy(base: str, process: subprocess.Popen, deadline: float) -> None:
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("tessera serve exited before it became healthy")
        try:
            with urllib.request.urlopen(base + "/health", timeout=1) as response:
                if response.status == 200 and json.load(response) == {"status": "ok"}:
                    return
        except (OSError, urllib.error.URLError, ValueError):
            pass
        time.sleep(0.2)
    raise RuntimeError("tessera serve did not become healthy in time")


def excerpt(text: str) -> str:
    """Return the end of the output, where the error normally is."""
    return "\n".join(text.strip().splitlines()[-EXCERPT_LINES:])[-EXCERPT_CHARS:]


class Quickstart:
    """The documented local path; each step returns a short detail or raises."""

    def __init__(
        self, scratch: Path, *, python: str | None, skip_sync: bool, timeout: float, log
    ) -> None:
        self.scratch = scratch
        self.state = scratch / ".tessera"
        self.bundle = scratch / "bk"
        self.python = python
        self.skip_sync = skip_sync
        self.timeout = timeout
        self.log = log

    def steps(self) -> list[tuple[str, Callable[[], str]]]:
        return [
            ("readme-commands", self.readme_commands),
            ("uv-sync", self.uv_sync),
            ("python-source", self.python_source),
            ("init", self.init),
            ("owner-header-mode", self.owner_header_mode),
            ("serve-health", self.serve_health),
            ("backup", self.backup),
            ("backup-manifest", self.backup_manifest),
            ("migrate", self.migrate),
            ("restore", self.restore),
            ("deploy-check", self.deploy_check),
        ]

    def execute(self, command: list[str]) -> str:
        print("+", " ".join(command), file=self.log, flush=True)
        return run(command, timeout=self.timeout, env=child_env(self.python))

    def tessera(self, *arguments: str) -> list[str]:
        return tessera(*arguments, python=self.python)

    def readme_commands(self) -> str:
        check_readme_matches((ROOT / "README.md").read_text(encoding="utf-8"))
        return f"{len(README_COMMANDS)} documented commands found"

    def uv_sync(self) -> str:
        if self.skip_sync:
            raise StepSkipped("--skip-sync")
        if self.python is not None:
            raise StepSkipped("--python uses an existing environment")
        self.execute(["uv", "sync", "--locked", "--extra", "mcp"])
        return "environment synced"

    def python_source(self) -> str:
        if self.python is None:
            raise StepSkipped("uv run uses this checkout's environment")
        code = "import tessera_control; print(tessera_control.__file__)"
        found = self.execute([self.python, "-c", code]).strip()
        if not Path(found).resolve().is_relative_to(ROOT / "src"):
            raise RuntimeError(f"tessera_control was imported from {found}, not this checkout")
        return "tessera_control is imported from this checkout"

    def init(self) -> str:
        self.execute(self.tessera("init", "--state-dir", str(self.state)))
        return "fresh state directory initialized"

    def owner_header_mode(self) -> str:
        mode = (self.state / "owner.header").stat().st_mode & 0o777
        if mode & 0o077:
            raise RuntimeError(f"owner.header is not private (mode {mode:04o})")
        return f"mode {mode:04o}"

    def serve_health(self) -> str:
        port = free_loopback_port()
        command = self.tessera("serve", "--state-dir", str(self.state), "--port", str(port))
        print("+", " ".join(command), file=self.log, flush=True)
        log_path = self.scratch / "serve.log"
        with log_path.open("w") as server_log:
            server = subprocess.Popen(
                command,
                cwd=ROOT,
                env=child_env(self.python),
                stdout=server_log,
                stderr=server_log,
                start_new_session=True,
            )
            try:
                wait_healthy(f"http://127.0.0.1:{port}", server, time.monotonic() + self.timeout)
            except Exception as error:
                output = log_path.read_text(errors="replace")
                raise CommandError(str(error), output) from error
            finally:
                stop_server(server)
        return "health: ok; server stopped"

    def backup(self) -> str:
        self.execute(
            self.tessera("backup", "--state-dir", str(self.state), "--output", str(self.bundle))
        )
        return "backup written"

    def backup_manifest(self) -> str:
        path = self.bundle / "manifest.json"
        if not path.is_file():
            raise RuntimeError("backup wrote no manifest")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not manifest.get("backup_id"):
            raise RuntimeError("backup manifest names no backup_id")
        return "manifest.json is readable"

    def migrate(self) -> str:
        self.execute(self.tessera("migrate", "--state-dir", str(self.state)))
        return "schema is current"

    def restore(self) -> str:
        restored = self.scratch / "restored"
        self.execute(
            self.tessera("restore", "--backup", str(self.bundle), "--state-dir", str(restored))
        )
        if not (restored / "tessera.sqlite3").is_file():
            raise RuntimeError("restore wrote no control database")
        return "backup restored into an absent directory"

    def deploy_check(self) -> str:
        self.execute(self.tessera("deploy-check", "--state-dir", str(self.state)))
        return "no failed checks"


def mark_interrupted(report: dict) -> None:
    """Name the step a signal stopped: the first unfinished one, or the last if all finished."""
    steps = report["steps"]
    step = next((step for step in steps if step["status"] in ("failed", "pending")), steps[-1])
    step["status"] = "failed"
    step.setdefault("error", "interrupted")
    step.setdefault("output", "")
    report["ok"] = False
    report["failed_step"] = step["name"]
    skip_pending(report)


def skip_pending(report: dict) -> None:
    for step in report["steps"]:
        if step["status"] == "pending":
            step["status"] = "skipped"
            step["detail"] = f"not run: {report['failed_step']} failed"


def run_steps(steps: list[tuple[str, Callable[[], str]]], *, log) -> dict:
    """Run steps in order, stop at the first failure and return the report.

    A signal counts as a failure too, also when it lands between two steps.
    """
    results = [
        {"name": name, "status": "pending", "duration_s": 0.0, "detail": ""} for name, _ in steps
    ]
    report = {"ok": False, "failed_step": None, "steps": results}
    try:
        for result, (name, action) in zip(results, steps, strict=True):
            started = time.monotonic()
            try:
                result["detail"] = action()
                result["status"] = "ok"
            except StepSkipped as reason:
                result["detail"] = str(reason)
                result["status"] = "skipped"
            except Exception as error:
                known = isinstance(error, RuntimeError)
                result["error"] = str(error) if known else f"{type(error).__name__}: {error}"
                result["output"] = excerpt(getattr(error, "output", None) or "")
                result["status"] = "failed"
                report["failed_step"] = name
                skip_pending(report)
                break
            finally:
                result["duration_s"] = round(time.monotonic() - started, 3)
            line = f"{result['status']}: {name} ({result['duration_s']:.1f}s) {result['detail']}"
            print(line, file=log, flush=True)
        report["ok"] = report["failed_step"] is None
    except KeyboardInterrupt:
        mark_interrupted(report)
    return report


def print_failure(report: dict) -> None:
    step = next((step for step in report["steps"] if step["status"] == "failed"), None)
    if step is None:
        print("FAILED: interrupted before the first step", file=sys.stderr)
        return
    print(f"FAILED step: {step['name']}: {step['error']}", file=sys.stderr)
    if step["output"]:
        print(f"--- output of {step['name']} (end) ---\n{step['output']}", file=sys.stderr)


@contextmanager
def sigterm_as_interrupt() -> Iterator[Callable[[], None]]:
    """Let a cancelled job still stop the server and remove the scratch directory.

    Yields a function that ignores further signals until the end, for the final cleanup.
    """

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    def ignore() -> None:
        for number in previous:
            signal.signal(number, signal.SIG_IGN)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
        signal.signal(signal.SIGTERM, interrupt)
    try:
        yield ignore
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--skip-sync", action="store_true", help="environment already synced")
    parser.add_argument(
        "--python",
        metavar="PATH",
        help="run this checkout with an existing interpreter instead of uv (no sync); "
        "with --skip-sync, defaults to TESSERA_PYTHON when set",
    )
    parser.add_argument(
        "--json", action="store_true", help="print a JSON report on stdout, progress on stderr"
    )
    parser.add_argument("--timeout", type=float, default=240, help="seconds per step")
    args = parser.parse_args(argv)
    log = sys.stderr if args.json else sys.stdout
    if os.environ.get("TESSERA_PYTHON") and not args.skip_sync:
        print("note: TESSERA_PYTHON is ignored without --skip-sync", file=sys.stderr)
    report = {"ok": False, "failed_step": None, "steps": []}
    try:
        with (
            sigterm_as_interrupt() as ignore_signals,
            tempfile.TemporaryDirectory(prefix="tessera-quickstart-") as scratch,
        ):
            try:
                quickstart = Quickstart(
                    Path(scratch),
                    python=resolve_python(args.python, skip_sync=args.skip_sync),
                    skip_sync=args.skip_sync,
                    timeout=args.timeout,
                    log=log,
                )
                report = run_steps(quickstart.steps(), log=log)
            finally:
                ignore_signals()
    except KeyboardInterrupt:  # outside the steps
        if report["steps"]:
            mark_interrupted(report)
    if args.json:
        print(json.dumps(report, indent=2))
    if not report["ok"]:
        print_failure(report)
        return 1
    print("README quickstart: ok", file=log)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("UV_NO_PROGRESS", "1")
    raise SystemExit(main())
