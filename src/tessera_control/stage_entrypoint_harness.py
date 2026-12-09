"""Run a campaign stage entrypoint on a tiny fixture and check what it produced.

An experiment repository uses this from its own tests to learn, before a paid run, that a
stage command starts, exits cleanly and writes every declared output within its size cap.

The stage contract this mirrors (the CPU stage adapter and the Salad adapter):

* A single snapshot input is visible at ``/inputs``; with several inputs each one is at
  ``/inputs/<name>``. Inputs are read-only.
* The stage writes its declared outputs under ``/outputs`` (the working directory of the
  command). A declared output ``path`` is relative to that directory. Salad accepts only flat
  names (no sub-directory) with at most 16 files and 16 MiB in all.
* The command runs without network access, with the argv and ``env`` the stage declares.
  The platform does not require a separate output manifest file: each declared output is
  a file, checked against its ``max_bytes``. Outputs that carry JSON (a ``.json`` path, a JSON
  media type or the ``metrics`` kind) are also checked to parse, so a truncated metrics file
  fails here and not after the run.
* A preflight run is the stage's argv plus extra arguments (``--preflight`` by default, or the
  spec's ``preflight.append_argv``), never an env variable, because Salad-adapted stages refuse
  ``env``. Pass ``preflight=True`` or ``extra_argv=[...]``. The entrypoint should do a tiny,
  bounded run that still reads its inputs and writes every declared output.

Two modes, chosen by ``image``:

* ``image`` given: ``docker run --rm --network none`` with read-only input mounts and a writable
  ``/outputs`` mount (``docker_run_argv`` builds the command and is testable without docker).
* ``image`` omitted: a local stand-in process. Absolute ``/inputs`` and ``/outputs`` path
  arguments (whole, or after ``--name=``) are rewritten to temporary directories, the same
  rewrite the Salad adapter does. A path hard-coded inside a script is not rewritten.

The module needs only the standard library and does not import pytest.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

INPUTS_DIR = "/inputs"
OUTPUTS_DIR = "/outputs"
PREFLIGHT_ARGV = ["--preflight"]
_JSON_KINDS = {"metrics"}


@dataclass(frozen=True)
class ExpectedOutput:
    """One output the stage declares: a path relative to the outputs directory and a size cap."""

    path: str
    max_bytes: int
    name: str = ""
    kind: str = "other"
    media_type: str | None = None
    required: bool = True

    def expects_json(self) -> bool:
        media = (self.media_type or "").lower()
        return (
            self.kind in _JSON_KINDS
            or self.path.lower().endswith(".json")
            or media == "application/json"
            or media.endswith("+json")
        )


@dataclass(frozen=True)
class StageRunSpec:
    """What to run: the command, an optional image, the environment and the declared outputs."""

    argv: list[str]
    outputs: list[ExpectedOutput]
    image: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class StageRunResult:
    """What happened. ``problems`` is filled by ``check_stage_run``; empty means it passed."""

    mode: str
    argv: list[str]
    exit_code: int | None
    timed_out: bool
    seconds: float
    stdout: str
    stderr: str
    outputs_dir: Path
    outputs: list[ExpectedOutput]
    docker_argv: list[str] | None = None
    problems: list[str] = field(default_factory=list)


def spec_from_stage(stage: dict[str, Any], *, image: str | None = None) -> StageRunSpec:
    """Build a run spec from a campaign spec stage (a v2 stage as a plain dict).

    Takes ``argv``, ``env`` and ``outputs`` (``name``, ``path``, ``kind``, ``media_type``,
    ``max_bytes``) exactly as declared. The stage's own ``image`` is used only when ``image`` is
    passed as ``True``-like by the caller choosing ``image=stage["image"]``; by default the run
    is a local stand-in so a test never needs docker."""
    outputs = [
        ExpectedOutput(
            path=str(item["path"]),
            max_bytes=int(item["max_bytes"]),
            name=str(item.get("name", "")),
            kind=str(item.get("kind", "other")),
            media_type=item.get("media_type"),
        )
        for item in stage["outputs"]
    ]
    return StageRunSpec(
        argv=[str(a) for a in stage["argv"]],
        outputs=outputs,
        image=image,
        env={str(k): str(v) for k, v in (stage.get("env") or {}).items()},
    )


def docker_run_argv(
    *,
    image: str,
    argv: list[str],
    inputs: dict[str, Path],
    outputs_dir: Path,
    env: dict[str, str] | None = None,
    memory: str | None = None,
    cpus: str | None = None,
    user: str | None = None,
    docker: str = "docker",
) -> list[str]:
    """The ``docker run`` command for one stage run. Pure: it neither runs nor touches docker.

    No network, read-only root, all capabilities dropped, inputs mounted read-only (a single
    input at ``/inputs``, several at ``/inputs/<name>``), a writable ``/outputs`` that is also the
    working directory. ``argv[0]`` becomes the entrypoint, as the platform does."""
    if not argv:
        raise ValueError("argv must not be empty")
    uid = user if user is not None else f"{os.getuid()}:{os.getgid()}"
    command = [
        docker,
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges=true",
        "--user",
        uid,
        "--workdir",
        OUTPUTS_DIR,
    ]
    if memory:
        command += ["--memory", memory, "--memory-swap", memory]
    if cpus:
        command += ["--cpus", cpus]
    names = sorted(inputs)
    for name in names:
        target = INPUTS_DIR if len(names) == 1 else f"{INPUTS_DIR}/{name}"
        command += [
            "--mount",
            f"type=bind,src={Path(inputs[name]).resolve()},dst={target},readonly",
        ]
    command += ["--mount", f"type=bind,src={Path(outputs_dir).resolve()},dst={OUTPUTS_DIR}"]
    for key in sorted(env or {}):
        command += ["--env", f"{key}={(env or {})[key]}"]
    command += ["--entrypoint", argv[0], image, *argv[1:]]
    return command


def _rewrite_arg(arg: str, inputs_root: str, outputs_root: str) -> str:
    """Map a leading ``/inputs`` or ``/outputs`` (whole, or after ``--name=``) to a local path."""
    head, sep, tail = arg.partition("=") if arg.startswith("--") else ("", "", arg)
    for prefix, root in ((INPUTS_DIR, inputs_root), (OUTPUTS_DIR, outputs_root)):
        if tail == prefix or tail.startswith(prefix + "/"):
            return head + sep + root + tail[len(prefix) :]
    return arg


def _stage_local_inputs(inputs: dict[str, Path], work_dir: Path) -> Path:
    """A directory shaped like ``/inputs``: the input itself, or one symlink per named input."""
    if len(inputs) == 1:
        return Path(next(iter(inputs.values()))).resolve()
    root = work_dir / "inputs"
    root.mkdir(parents=True, exist_ok=True)
    for name, source in inputs.items():
        link = root / name
        if not link.exists():
            link.symlink_to(Path(source).resolve())
    return root


def run_stage_entrypoint(
    argv: list[str],
    *,
    inputs: dict[str, Path],
    outputs: list[ExpectedOutput],
    work_dir: Path,
    image: str | None = None,
    env: dict[str, str] | None = None,
    timeout_seconds: float = 120.0,
    memory: str | None = None,
    cpus: str | None = None,
    docker: str = "docker",
    extra_argv: list[str] | None = None,
    preflight: bool = False,
) -> StageRunResult:
    """Run the command once and return the raw result (call ``check_stage_run`` for verdicts).

    ``inputs`` maps an input name to a host directory. ``work_dir`` must exist; the run's
    ``outputs`` directory is created inside it and starts empty. ``env`` is passed to the stage
    as is. ``extra_argv`` is appended to ``argv``; ``preflight=True`` appends ``--preflight``
    (after any ``extra_argv``) the way a preflight stage does."""
    if not argv:
        raise ValueError("argv must not be empty")
    argv = [*argv, *(extra_argv or []), *(PREFLIGHT_ARGV if preflight else [])]
    work_dir = Path(work_dir)
    outputs_dir = work_dir / "outputs"
    if outputs_dir.exists():
        shutil.rmtree(outputs_dir)
    outputs_dir.mkdir(parents=True)
    outputs_dir.chmod(0o777 if image else 0o700)
    stage_env = dict(env or {})
    docker_argv: list[str] | None = None
    if image:
        docker_argv = docker_run_argv(
            image=image,
            argv=argv,
            inputs=inputs,
            outputs_dir=outputs_dir,
            env=stage_env,
            memory=memory,
            cpus=cpus,
            docker=docker,
        )
        command, process_env, cwd, mode = docker_argv, None, None, "docker"
    else:
        inputs_root = str(_stage_local_inputs(inputs, work_dir))
        command = [_rewrite_arg(a, inputs_root, str(outputs_dir)) for a in argv]
        base = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "SYSTEMROOT") if k in os.environ}
        process_env = {**base, **stage_env}
        cwd, mode = outputs_dir, "local"
    started = time.monotonic()
    timed_out = False
    try:
        completed = subprocess.run(  # noqa: S603 - the command is the test's own stage argv
            command,
            cwd=cwd,
            env=process_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
        code, out, err = completed.returncode, completed.stdout, completed.stderr
    except subprocess.TimeoutExpired as expired:
        timed_out, code = True, None
        out = _text(expired.stdout)
        err = _text(expired.stderr)
    except FileNotFoundError as error:
        code, out, err = 127, "", f"command not found: {error.filename}"
    return StageRunResult(
        mode=mode,
        argv=list(argv),
        exit_code=code,
        timed_out=timed_out,
        seconds=time.monotonic() - started,
        stdout=out,
        stderr=err,
        outputs_dir=outputs_dir,
        outputs=list(outputs),
        docker_argv=docker_argv,
    )


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else ""


def _tail(text: str, limit: int = 600) -> str:
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def check_stage_run(result: StageRunResult, *, allow_extra_files: bool = False) -> list[str]:
    """Plain-words problems with a run; an empty list means the run is acceptable.

    Looks for: a timeout, a non-zero exit, a declared output that is missing, not a regular
    file or over its size cap, JSON output that does not parse, and (unless allowed) files in the
    outputs directory that no declared output names."""
    problems: list[str] = []
    if result.timed_out:
        problems.append(f"the stage did not finish within {result.seconds:.0f} s and was stopped")
    elif result.exit_code != 0:
        detail = _tail(result.stderr) or _tail(result.stdout)
        problems.append(
            f"the stage exited with code {result.exit_code}" + (f": {detail}" if detail else "")
        )
    root = result.outputs_dir
    declared: set[Path] = set()
    for spec in result.outputs:
        path = root / spec.path
        declared.add(Path(spec.path))
        if Path(spec.path).is_absolute() or ".." in Path(spec.path).parts:
            problems.append(f"declared output {spec.path!r} must be a relative path")
            continue
        if not path.exists():
            if spec.required:
                problems.append(f"declared output {spec.path!r} was not written")
            continue
        if not path.is_file() or path.is_symlink():
            problems.append(f"declared output {spec.path!r} is not a regular file")
            continue
        size = path.stat().st_size
        if size > spec.max_bytes:
            problems.append(
                f"output {spec.path!r} is {size} bytes, over its limit of {spec.max_bytes}"
            )
        if spec.expects_json():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                problems.append(f"output {spec.path!r} is not valid JSON")
    if not allow_extra_files and root.exists():
        for found in sorted(p for p in root.rglob("*") if p.is_file() or p.is_symlink()):
            if found.relative_to(root) not in declared:
                problems.append(f"unexpected file {found.relative_to(root).as_posix()!r} written")
    result.problems = problems
    return problems


def assert_stage_ok(result: StageRunResult, *, allow_extra_files: bool = False) -> None:
    """Raise AssertionError listing every problem, or return quietly when the run is fine."""
    problems = check_stage_run(result, allow_extra_files=allow_extra_files)
    if problems:
        raise AssertionError("stage entrypoint check failed:\n- " + "\n- ".join(problems))


def run_and_check(
    spec: StageRunSpec,
    *,
    inputs: dict[str, Path],
    work_dir: Path,
    timeout_seconds: float = 120.0,
    extra_env: dict[str, str] | None = None,
    extra_argv: list[str] | None = None,
    preflight: bool = False,
    allow_extra_files: bool = False,
) -> StageRunResult:
    """Run a spec (for example from ``spec_from_stage``) and raise if the run has problems."""
    result = run_stage_entrypoint(
        spec.argv,
        inputs=inputs,
        outputs=spec.outputs,
        work_dir=work_dir,
        image=spec.image,
        env={**spec.env, **(extra_env or {})},
        timeout_seconds=timeout_seconds,
        extra_argv=extra_argv,
        preflight=preflight,
    )
    assert_stage_ok(result, allow_extra_files=allow_extra_files)
    return result


def python_argv(script: str | Path, *args: str) -> list[str]:
    """Convenience for a local stand-in: run a script with the current interpreter."""
    return [sys.executable, str(script), *args]
