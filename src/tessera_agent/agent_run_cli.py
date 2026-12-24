"""``tessera agent-run``: the owner's local commands for agent loop runs (ADR 0203).

Runs use the scripted fake provider only (``start --fake-script``); no model is called. The
run log lives in a private state directory (the reasoning store). Tools other than the loop's
own (notes, memory, subtasks, owner questions, stop) are declared from ``--manifest`` and are
refused ``tool_unavailable`` here: this command has no control-plane credential, and the model
sees that refusal like any other.

* ``start``: create and run a run until it ends or waits for the owner.
* ``list`` / ``show`` / ``log``: read the log (``log`` verifies the hash chain first).
* ``stop``: record a per-run stop; the run observes it at its next guard check and logs that.
* ``answer``: record the owner's answer to an open question (data, never a grant); with
  ``--fake-script`` the run resumes at once.
* ``kill``: engage the global kill marker. There is no command that lifts it: the operator
  removes the marker file.
* ``replay``: re-drive a run from its log and check every digest.
* ``proposals``: the agents' append-only proposal log (``--agent``, ``--state``, ``--show ID``);
  ``--export md|jsonl`` prints one plain-text line per proposal.
* ``check``: offline check of an agents directory's profile and policy files
  (``agent_preflight``); it verifies no credential, tool catalog or control plane.

An expected input or state error is one JSON object ``{"error", "code", "hint"}`` on stderr and
exit 1. Anything else is a defect and keeps its traceback.
"""

from __future__ import annotations

import json
import math
import os
import shlex
import sqlite3
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .agent_loop import (
    LOOP_LOCAL_TOOLS,
    TERMINAL_STATES,
    AgentLoop,
    FakeProvider,
    LocalSignals,
    RunLimits,
    SyntheticSpendControl,
    ToolOutcome,
    fold,
    loop_tool_manifest,
    mount_loop_tools,
    replay,
    unresolved_commits,
)
from .agent_proposals import STATES as PROPOSAL_STATES
from .agent_proposals import ProposalLog, summary_line
from .agent_proposals import export as export_proposals
from .agent_run_log import RunLog, RunLogCorrupt
from .model_spend_client import SpendLedger
from .remote_reasoning_store import ReasoningStore
from .standing_loop import KillSwitch

KILL_MARKER = "agent-loop.kill"
# Every other command reads or appends to runs that must already exist.
_CREATES_STATE = frozenset({"start", "kill"})
_BAD_STORE = frozenset(
    {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_NOTADB,
    }
)


class _CliError(Exception):
    """An expected input or state error, reported as JSON without a traceback."""

    def __init__(self, code: str, error: str, hint: str):
        super().__init__(error)
        self.code, self.error, self.hint = code, error, hint


# The loop's own ``ValueError`` texts that mean bad input: text -> (code, error, hint). Any other
# ``ValueError`` is a defect and propagates.
_LOOP_ERRORS = {
    "invalid run id": (
        "invalid_run_id",
        "The run id is not valid.",
        "Use 1-128 letters, digits, '_', '.', ':' or '-'.",
    ),
    "a goal is 1-8000 characters": (
        "invalid_goal",
        "A goal is 1-8000 characters.",
        "Pass a shorter, non-empty --goal.",
    ),
    "agent_run_exists": (
        "agent_run_exists",
        "A run by that id already exists with a different goal, tools, limits or project.",
        "Choose a new run id, or repeat the original arguments exactly to resume that run "
        "(`tessera agent-run show` prints them).",
    ),
    "an answer is 1-8000 characters": (
        "invalid_answer",
        "An answer is 1-8000 characters.",
        "Pass a shorter, non-empty answer.",
    ),
    "question_already_answered": (
        "question_already_answered",
        "That question already has an answer; an answer is recorded once and never replaced.",
        "Run `tessera agent-run show` on this run for how to resume it.",
    ),
}


def _loop_error(error: ValueError) -> _CliError | None:
    known = _LOOP_ERRORS.get(str(error))
    return None if known is None else _CliError(*known)


class _NoControlPlane:
    """Every non-loop tool is refused: this command holds no control-plane credential."""

    def _refuse(self, spec, *a, **kw) -> ToolOutcome:
        from tessera_control.tool_registry import Refusal

        return ToolOutcome(
            refusal=Refusal("tool_unavailable", f"{spec.name} needs the control plane.")
        )

    read = preview = commit = direct = _refuse


def add_parser(subcommands) -> None:
    parser = subcommands.add_parser("agent-run", help="local agent loop runs (fake provider only)")
    actions = parser.add_subparsers(dest="agent_run_action", required=True)

    def common(command, run=True):
        command.add_argument("--state-dir", required=True, type=Path)
        command.add_argument("--kill-marker", type=Path, help=f"default: <state-dir>/{KILL_MARKER}")
        if run:
            command.add_argument("run_id")

    def runner(command):
        command.add_argument("--fake-script", type=Path, required=command.prog.endswith("start"))
        command.add_argument("--manifest", type=Path, action="append", default=[])
        command.add_argument("--project-id", default="local")

    start = actions.add_parser("start")
    common(start)
    runner(start)
    start.add_argument("--goal", required=True)
    start.add_argument("--tool", action="append", default=[], dest="tools")
    defaults = RunLimits()
    for name in RunLimits.__dataclass_fields__:
        start.add_argument("--" + name.replace("_", "-"), type=int, default=getattr(defaults, name))
    common(actions.add_parser("list"), run=False)
    common(actions.add_parser("show"))
    log = actions.add_parser("log")
    common(log)
    log.add_argument("--bodies", action="store_true", help="include stored bodies")
    common(actions.add_parser("stop"))
    answer = actions.add_parser("answer")
    common(answer)
    runner(answer)
    answer.add_argument("question_id")
    answer.add_argument("text")
    common(actions.add_parser("kill"), run=False)
    proposals = actions.add_parser(
        "proposals", help="the agents' proposal log (read-only); --export md|jsonl for plain text"
    )
    common(proposals, run=False)
    proposals.add_argument("--agent")
    proposals.add_argument("--state", choices=PROPOSAL_STATES)
    proposals.add_argument("--show", metavar="PROPOSAL_ID", help="one proposal with its history")
    proposals.add_argument("--export", choices=("md", "jsonl"))
    replay_command = actions.add_parser("replay")
    common(replay_command)
    replay_command.add_argument("--manifest", type=Path, action="append", default=[])
    check = actions.add_parser(
        "check",
        help="offline check of an agents directory's profile and policy files (no credentials, "
        "tool catalog or control plane)",
    )
    check.add_argument("--agents-dir", required=True, type=Path)
    check.add_argument(
        "--trusted-uid",
        type=int,
        help="the uid that may own the files (default: root, as the host)",
    )
    check.add_argument("--format", choices=("text", "json"), default="text")


def _read_json(path: Path, what: str) -> Any:
    """The parsed file. Errors name the path and the position, never the content."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as error:
        raise _CliError(
            f"{what}_unreadable",
            f"The {what} file {path} cannot be read: {error.strerror or type(error).__name__}.",
            "Check the path and that this user may read it.",
        ) from error
    except json.JSONDecodeError as error:
        raise _CliError(
            f"{what}_not_json",
            f"The {what} file {path} is not JSON (line {error.lineno}, column {error.colno}).",
            "Fix the JSON syntax.",
        ) from None
    except UnicodeDecodeError:
        raise _CliError(
            f"{what}_not_json", f"The {what} file {path} is not UTF-8 text.", "Save it as UTF-8."
        ) from None
    except RecursionError:
        raise _CliError(
            f"{what}_not_json", f"The {what} file {path} is nested too deeply.", "Flatten it."
        ) from None


def _entries_ok(entries: Any) -> bool:
    """Everything ``FakeProvider`` reads from an entry, checked before a run is created: it
    would otherwise fail at that step, with the run already in the log."""
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict) or not ({"text", "tool_calls"} & set(entry)):
            return False
        if not isinstance(entry.get("text"), str | None):
            return False
        calls = entry.get("tool_calls")
        if not isinstance(calls, list | None):
            return False
        for call in calls or ():
            if (
                not isinstance(call, dict)
                or not isinstance(call.get("name"), str)
                or not isinstance(call.get("arguments"), dict | None)
            ):
                return False
        for name in ("cost_cents", "worst_case_cents"):
            # ``FakeProvider`` reads these through ``int()``: accept what it accepts.
            value = entry.get(name, 0)
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
                or value < 0
            ):
                return False
    return True


def _script_ok(document: Any, *, child: bool = False) -> bool:
    """A top-level script object needs ``responses``; a dict subtask defaults it to ``[]``
    (``FakeProvider.for_child``)."""
    if isinstance(document, list):
        return _entries_ok(document)
    missing: Any = [] if child else None
    if not isinstance(document, dict) or not _entries_ok(document.get("responses", missing)):
        return False
    subtasks = document.get("subtasks")
    if not isinstance(subtasks, dict | None):
        return False
    return all(_script_ok(script, child=True) for script in (subtasks or {}).values())


def _fake_provider(path: Path) -> FakeProvider:
    document = _read_json(path, "script")
    if not _script_ok(document):
        raise _CliError(
            "script_invalid",
            f"The script file {path} does not have the shape of a fake script.",
            'Use a list of {"text": ...} or {"tool_calls": [{"name", "arguments"}]} entries, or '
            '{"responses": [...], "subtasks": {goal: script}}; costs are non-negative numbers '
            "of cents.",
        )
    if isinstance(document, list):
        return FakeProvider(document)
    return FakeProvider(document["responses"], document.get("subtasks"))


def _manifest_shape_ok(document: Any) -> bool:
    return (
        isinstance(document, dict)
        and isinstance(document.get("tools"), list)
        and all(
            isinstance(tool, dict)
            and isinstance(tool.get("method"), str)
            and isinstance(tool.get("path"), str)
            for tool in document["tools"]
        )
    )


def _registry(manifests: list[Path]):
    """The loop's own tools plus any declared module tools. A declared tool is offered (its
    route counts as served) and then refused at call time: there is no control plane here."""
    from tessera_control.tool_registry import ToolRegistry, load_module_manifest

    documents = [_read_json(path, "manifest") for path in manifests]
    for path, document in zip(manifests, documents, strict=True):
        if not _manifest_shape_ok(document):
            raise _CliError(
                "manifest_invalid",
                f"The manifest file {path} does not have the shape of a module manifest.",
                "Use a JSON object with a tools list; every tool needs a method and a path.",
            )
    served = [
        (tool["method"], tool["path"])
        for document in documents
        for tool in document.get("tools", ())
        if tool.get("method") != "LOCAL"
    ]
    registry = ToolRegistry(served)
    registry.register_manifest(loop_tool_manifest())
    mount_loop_tools(registry)
    for path, document in zip(manifests, documents, strict=True):
        try:
            load_module_manifest(document, registry)
        except ValueError as error:
            # Validation messages may quote the file: report only the loader's stable code.
            reason = getattr(error, "code", None) or "invalid tool entry or duplicate tool name"
            raise _CliError(
                "manifest_invalid",
                f"The manifest file {path} was refused ({reason}).",
                "Fix the manifest; it may not redeclare a loop tool or another manifest's tool.",
            ) from None
    return registry


def _require_tools(registry, spec: Mapping[str, Any]) -> None:
    """Refuse before the run is touched: resuming a run without its tools would end it."""
    missing = sorted(set(spec["tool_names"]) - set(registry.names()))
    if missing:
        raise _CliError(
            "manifest_missing",
            f"The run uses tools that are not declared here: {', '.join(missing)}.",
            "Pass every --manifest the run was started with.",
        )


def _require_same_catalog(registry, spec: Mapping[str, Any]) -> None:
    """The loop ends a run whose tools changed; say so before the answer is recorded."""
    from tessera_control.tool_registry import (
        DelegationPin,
        RunToolset,
        ToolForbidden,
        ToolRefused,
    )

    _require_tools(registry, spec)
    try:
        RunToolset.build(
            registry,
            spec["tool_names"],
            pinned_digest=spec["catalog_digest"],
            delegation=DelegationPin.from_dict((spec.get("delegation") or {}).get("pin")),
        )
    except (ToolRefused, ToolForbidden) as error:
        raise _CliError(
            error.code,
            f"The run cannot resume with these tools: {error.detail}",
            "Pass the same --manifest files the run was started with, unchanged.",
        ) from None


def _marker(arguments) -> Path:
    return arguments.kill_marker or arguments.state_dir / KILL_MARKER


def _kill_view(marker: Path) -> dict:
    """The marker as a run sees it (``KillSwitch``: an unreadable marker is engaged too)."""
    if not KillSwitch(marker).engaged():
        return {"kill_engaged": False}
    return {
        "kill_engaged": True,
        "kill_marker": str(marker),
        "kill_hint": "Every run started or resumed now ends killed. The operator removes the "
        "marker file to lift it; no command does.",
    }


def _loop(arguments, store: ReasoningStore, provider, project_id: str, registry) -> AgentLoop:
    return AgentLoop(
        store=store,
        registry=registry,
        provider=provider,
        executor=_NoControlPlane(),
        ledger=SpendLedger(SyntheticSpendControl(), project_id, "fake", "fake-scripted"),
        signals=LocalSignals(RunLog(store), _marker(arguments)),
        project_id=project_id,
    )


def _print(value: Any) -> None:
    print(json.dumps(value, sort_keys=True, default=str))


def _checked(log: RunLog, run_id: str, read) -> Any:
    """``read()``; when it fails on a stored value that no longer verifies, ``RunLogCorrupt``."""
    try:
        return read()
    except (KeyError, TypeError, ValueError):
        try:
            log.verify(run_id)
        except json.JSONDecodeError:
            raise RunLogCorrupt(run_id, None, "spec_digest") from None
        raise


def _fold(log: RunLog, run_id: str):
    return _checked(log, run_id, lambda: fold(log, run_id))


def _unresolved(log: RunLog, run_id: str, state) -> list[dict]:
    found = [{"run_id": run_id, **commit} for commit in unresolved_commits(state)]
    for child in log.runs(parent_run_id=run_id):
        found.extend(_unresolved(log, child["id"], _fold(log, child["id"])))
    return found


def _command(arguments, action: str, *rest: str) -> str:
    words = ["tessera", "agent-run", action, "--state-dir", str(arguments.state_dir)]
    if arguments.kill_marker:
        words += ["--kill-marker", str(arguments.kill_marker)]
    return shlex.join([*words, *rest])


def _manifest_words(spec: Mapping[str, Any]) -> list[str]:
    return ["--manifest", "MANIFEST.json"] if set(spec["tool_names"]) - LOOP_LOCAL_TOOLS else []


def _resume_step(arguments, run_row: Mapping[str, Any]) -> str:
    """How this run continues. ``start`` with the original arguments resumes a run in place."""
    spec = run_row["spec"]
    if run_row["parent_run_id"] is not None:
        parent = _command(arguments, "show", run_row["parent_run_id"])
        return f"This is a subtask; it continues when its parent run is resumed: {parent}"
    if spec["provider"]["id"] != "fake":
        return "This run belongs to an agent host; the host resumes it, not this command."
    words = [run_row["id"], "--fake-script", "SCRIPT.json", f"--goal={spec['goal']}"]
    for name in spec["tool_names"]:
        words += ["--tool", name]
    words += _manifest_words(spec)
    if run_row["project_id"] != "local":
        words += ["--project-id", run_row["project_id"]]
    defaults = RunLimits().as_dict()
    for name, value in spec["limits"].items():
        if value != defaults.get(name):
            words += ["--" + name.replace("_", "-"), str(value)]
    return (
        "Resume with the original script and manifests in place of the capitalised names: "
        + _command(arguments, "start", *words)
    )


def _next_steps(arguments, log: RunLog, run_row: Mapping[str, Any], state, commits) -> list[str]:
    run_id, steps = run_row["id"], []
    if commits:
        keys = ", ".join(str(commit["idempotency_key"]) for commit in commits)
        steps.append(
            "Commits without a recorded result may have reached the server. Look them up there by "
            f"idempotency key before submitting again: {keys}"
        )
    if state.state in TERMINAL_STATES:
        ended = state.state + (f", {state.code}" if state.code else "")
        steps.append(
            f"The run is finished ({ended}) and never resumes; start a new run under a new id."
        )
        steps.append("Read its log: " + _command(arguments, "log", run_id))
        return steps
    marker = _marker(arguments)
    if KillSwitch(marker).engaged():
        steps.append(
            f"The kill marker {marker} is engaged: resuming now ends the run killed. The operator "
            "removes that file first."
        )
    requests = log.requests(run_id)
    if any(request["kind"] == "stop" for request in requests):
        steps.append("A stop is recorded: the run ends stopped when it is next resumed.")
    question = state.question if state.state == "waiting_owner" else None
    answered = {r["question_id"] for r in requests if r["kind"] == "answer"}
    if question is not None and question["question_id"] not in answered:
        words = [run_id, question["question_id"], "ANSWER"]
        if run_row["spec"]["provider"]["id"] == "fake":
            words += ["--fake-script", "SCRIPT.json", *_manifest_words(run_row["spec"])]
            steps.append(
                "Answer the open question and resume (without --fake-script the answer is only "
                "recorded): " + _command(arguments, "answer", *words)
            )
        else:
            steps.append(
                "Answer the open question; the agent host resumes the run: "
                + _command(arguments, "answer", *words)
            )
        return steps
    if question is not None:
        steps.append("The open question is answered; the run has not resumed yet.")
    elif state.state in {"new", "running"}:
        steps.append("The run has not ended. If no process is still driving it, resume it.")
    steps.append(_resume_step(arguments, run_row))
    return steps


def _outcome(outcome) -> dict:
    return {
        "run_id": outcome.run_id,
        "state": outcome.state,
        "code": outcome.code,
        "final_text": outcome.final_text,
        "spent_cents": outcome.spent_cents,
        "steps": outcome.steps,
        "question": outcome.question,
        "synthetic": True,
    }


def _kill(marker: Path) -> dict:
    """Create the marker (never edit or remove one). The parent must be private and ours."""
    parent = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError(
                "the kill marker's directory must be ours and not group/world-writable"
            )
        try:
            fd = os.open(
                marker.name,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent,
            )
        except FileExistsError:
            return {"engaged": True, "already": True}
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"killed_by": "tessera agent-run kill"}, handle)
    finally:
        os.close(parent)
    return {"engaged": True, "already": False, "lift": "the operator removes the marker file"}


def _store_error(arguments, error: sqlite3.Error) -> _CliError | None:
    if (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF not in _BAD_STORE:
        return None  # a wrong statement is a defect
    return _CliError(
        "state_store_unavailable",
        f"The run store in {arguments.state_dir} cannot be used ({error.sqlite_errorname}).",
        "Check that no other process holds it, the disk has room and the file is intact.",
    )


def _open_store(arguments) -> ReasoningStore:
    directory = arguments.state_dir
    if arguments.agent_run_action not in _CREATES_STATE and not os.path.lexists(directory):
        raise _CliError(
            "state_dir_missing",
            f"The state directory {directory} does not exist.",
            "Check --state-dir; `tessera agent-run start` creates it.",
        )
    try:
        return ReasoningStore(directory)
    except OSError as error:
        raise _CliError(
            "state_dir_unusable",
            f"The state directory {directory} cannot be used: "
            f"{error.strerror or type(error).__name__}.",
            "Pass a directory this user owns, with mode 0700.",
        ) from error
    except ValueError as error:
        if not str(error).startswith("Journal "):
            raise
        raise _CliError(
            "state_dir_not_private",
            f"The state directory {directory} was refused: {error}",
            f"It and its reasoning.sqlite3 must be yours alone: "
            f"{shlex.join(['chmod', '700', str(directory)])} (and mode 600 for the file).",
        ) from None


def _engage_kill(arguments) -> int:
    marker = _marker(arguments)
    try:
        arguments.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        result = _kill(marker)
    except OSError as error:
        raise _CliError(
            "kill_marker_unusable",
            f"The kill marker {marker} was not created: {error.strerror or type(error).__name__}.",
            "Its directory must exist, be a real directory and be writable by this user.",
        ) from error
    except ValueError as error:
        raise _CliError(
            "kill_marker_unusable",
            f"The kill marker {marker} was not created: {error}.",
            "Remove group and world write permission from its directory, which you must own.",
        ) from None
    _print(result)
    return 0


def _check(arguments) -> int:
    from .agent_preflight import check_agents_dir, render_text

    report = check_agents_dir(arguments.agents_dir, trusted_uid=arguments.trusted_uid)
    if arguments.format == "json":
        _print(report)
    else:
        print(render_text(report))
    return 0 if report["ok"] else 1


def run(arguments) -> int:
    """The command. Expected errors become one JSON object on stderr and exit 1."""
    try:
        return _run(arguments)
    except _CliError as error:
        found = error
    except RunLogCorrupt as error:
        found = _corrupt(error)
    except sqlite3.Error as error:
        known = _store_error(arguments, error)
        if known is None:
            raise
        found = known
    return _report(found)


def _corrupt(error: RunLogCorrupt) -> _CliError:
    return _CliError(
        "run_log_corrupt",
        f"The log of run {error.run_id} does not verify ({error.reason}, seq {error.seq}).",
        "The stored log was altered or damaged; nothing resumes it. Restore the state directory "
        "from a backup or start a new run in a new one.",
    )


def _report(error: _CliError) -> int:
    print(
        json.dumps({"error": error.error, "code": error.code, "hint": error.hint}, sort_keys=True),
        file=sys.stderr,
    )
    return 1


def _start(arguments) -> int:
    from tessera_control.tool_registry import ToolForbidden, ToolRefused

    # Every input is checked before the state directory is created or opened.
    provider = _fake_provider(arguments.fake_script)
    try:
        limits = RunLimits(
            **{name: getattr(arguments, name) for name in RunLimits.__dataclass_fields__}
        )
    except ValueError as error:
        name = str(error).rpartition(" ")[2]
        raise _CliError(
            "invalid_run_limits",
            f"The run limit {name} is out of range.",
            f"--{name.replace('_', '-')} must be {0 if name == 'budget_cents' else 1} or more.",
        ) from None
    registry = _registry(arguments.manifest)
    store = _open_store(arguments)
    try:
        loop = _loop(arguments, store, provider, arguments.project_id, registry)
        try:
            outcome = loop.start(
                arguments.run_id, arguments.goal, allowlist=arguments.tools, limits=limits
            )
        except (ToolRefused, ToolForbidden) as error:
            unknown = sorted(set(arguments.tools) - set(registry.names()))
            named = f" Not declared: {', '.join(unknown)}." if unknown else ""
            raise _CliError(
                "unknown_tool" if unknown else error.code,
                f"The run's tools were refused: {error.detail}{named}",
                f"Loop tools: {', '.join(sorted(LOOP_LOCAL_TOOLS))}. Declare any other tool with "
                "--manifest.",
            ) from None
        except ValueError as error:
            known = _loop_error(error)
            if known is None:
                raise
            raise known from None
        _print(_outcome(outcome))
        return 0
    finally:
        store.close()


def _stop(arguments, log: RunLog) -> int:
    run_id = arguments.run_id
    # The newest state row, not a fold: a stop must work on a log that does not fold.
    last = log.last_state(run_id)
    if last is not None and last["state"] in TERMINAL_STATES:
        _print(
            {
                "run_id": run_id,
                "already_ended": True,
                "stop_requested": None,
                "observed": None,
                "state": last["state"],
                "code": last["code"],
                "message": "The run has already ended; there is nothing to stop and no stop was "
                "recorded.",
            }
        )
        return 0
    seq = log.request(run_id, "stop", requested_by="owner-cli", now=_now())
    _print(
        {
            "run_id": run_id,
            "already_ended": False,
            "stop_requested": seq,
            "observed": "recorded as a guard row when the run next checks",
        }
    )
    return 0


def _answer(arguments, store: ReasoningStore, log: RunLog, run_row: Mapping[str, Any]) -> int:
    run_id, question_id = arguments.run_id, arguments.question_id
    provider = _fake_provider(arguments.fake_script) if arguments.fake_script else None
    registry = _registry(arguments.manifest)
    if provider is not None:
        _require_same_catalog(registry, run_row["spec"])
    state = _fold(log, run_id)
    if any(r["kind"] == "answer" and r["question_id"] == question_id for r in log.requests(run_id)):
        # Said the same way whether or not the run has consumed the answer yet.
        code, error, _ = _LOOP_ERRORS["question_already_answered"]
        raise _CliError(code, error, _next_steps(arguments, log, run_row, state, [])[-1])
    if state.state in TERMINAL_STATES:
        raise _CliError(
            "run_already_ended",
            f"The run has already ended ({state.state}); an answer would never be read.",
            "Start a new run under a new id.",
        )
    if state.question is None or state.question["question_id"] != question_id:
        raise _CliError(
            "no_open_question",
            "The run has no open question by that id.",
            "It is waiting on no question."
            if state.question is None
            else f"Its open question is {state.question['question_id']}.",
        )
    loop = _loop(arguments, store, provider or FakeProvider([]), run_row["project_id"], registry)
    try:
        loop.answer(run_id, question_id, arguments.text)
    except ValueError as error:
        known = _loop_error(error)
        if known is None:
            raise
        raise known from None
    result = {"run_id": run_id, "answered": question_id, "answer_recorded": True}
    if provider is not None:
        result.update(_outcome(loop.run(run_id)))
    state = _fold(log, run_id)
    commits = _unresolved(log, run_id, state)
    _print({**result, "next_steps": _next_steps(arguments, log, run_row, state, commits)})
    return 0


def _replay(arguments, store: ReasoningStore, log: RunLog, run_row: Mapping[str, Any]) -> int:
    registry = _registry(arguments.manifest)
    try:
        _require_tools(registry, run_row["spec"])
        report = replay(store, arguments.run_id, registry)
    except _CliError as error:
        _print({"replayed": False, "error": error.error})
        raise
    except RunLogCorrupt as error:
        _print({"replayed": False, "error": str(error)})
        raise
    except AssertionError as error:
        _print({"replayed": False, "error": str(error)})
        raise _CliError(
            "replay_mismatch",
            str(error) or "The replay differs from the log.",
            "Pass the same --manifest files the run was started with, unchanged; otherwise this "
            "version of the loop differs from the one that recorded the run.",
        ) from None
    _print({"replayed": True, "runs": list(report.run_ids), "rows": report.rows})
    return 0


def _run(arguments) -> int:
    action = arguments.agent_run_action
    if action == "check":
        return _check(arguments)
    if action == "kill":
        return _engage_kill(arguments)
    if action == "start":
        return _start(arguments)
    store = _open_store(arguments)
    log = RunLog(store)
    try:
        if action == "list":
            rows = []
            for run_row in log.runs(every=True):
                state = _fold(log, run_row["id"])
                rows.append(
                    {
                        "run_id": run_row["id"],
                        "parent_run_id": run_row["parent_run_id"],
                        "state": state.state,
                        "code": state.code,
                        "steps": state.steps,
                        "spent_cents": state.spent_cents,
                        "synthetic": bool(run_row["synthetic"]),
                    }
                )
            _print({"runs": rows, **_kill_view(_marker(arguments))})
            return 0
        if action == "proposals":
            found = ProposalLog(store)
            if arguments.show:
                shown = found.show(arguments.show)
                if shown is None:
                    raise _CliError(
                        "unknown_proposal",
                        "There is no such proposal.",
                        "`tessera agent-run proposals` lists the proposal ids.",
                    )
                _print(shown)
                return 0
            rows = found.list(agent=arguments.agent, state=arguments.state)
            if arguments.export:
                sys.stdout.write(export_proposals(rows, arguments.export))
                return 0
            _print({"proposals": [{**p, "summary": summary_line(p)} for p in rows]})
            return 0
        found = _checked(log, arguments.run_id, lambda: log.run(arguments.run_id))
        if found is None:
            raise _CliError(
                "unknown_run",
                "No run by that id.",
                "List the runs: " + _command(arguments, "list"),
            )
        if action == "show":
            state = _fold(log, arguments.run_id)
            commits = _unresolved(log, arguments.run_id, state)
            _print(
                {
                    "run_id": arguments.run_id,
                    "parent_run_id": found["parent_run_id"],
                    "goal": found["spec"]["goal"],
                    "tools": found["spec"]["tool_names"],
                    "catalog_digest": found["spec"]["catalog_digest"],
                    "limits": found["spec"]["limits"],
                    "provider": found["spec"]["provider"],
                    "state": state.state,
                    "code": state.code,
                    "steps": state.steps,
                    "spent_cents": state.spent_cents,
                    "final_text": state.final_text,
                    "question": state.question if state.state == "waiting_owner" else None,
                    "stop_requests": [
                        r["seq"] for r in log.requests(arguments.run_id) if r["kind"] == "stop"
                    ],
                    # Commit intents without a result in this run or its subtasks: the commit may
                    # have reached the server; reconcile by idempotency key.
                    "unresolved_commits": commits,
                    **_kill_view(_marker(arguments)),
                    "next_steps": _next_steps(arguments, log, found, state, commits),
                }
            )
            return 0
        if action == "log":
            try:
                events = log.verify(arguments.run_id)
            except RunLogCorrupt as error:
                _print({"verified": False, "seq": error.seq, "reason": error.reason})
                raise
            for event in events:
                if arguments.bodies:
                    event = {**event, "body": log.body(event["body_sha256"])}
                _print(event)
            return 0
        if action == "stop":
            return _stop(arguments, log)
        if action == "answer":
            return _answer(arguments, store, log, found)
        if action == "replay":
            return _replay(arguments, store, log, found)
    finally:
        store.close()
    return 2


def _now() -> float:
    import time

    return time.time()
