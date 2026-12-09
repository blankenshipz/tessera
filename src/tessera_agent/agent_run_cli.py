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
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from .agent_loop import (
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

KILL_MARKER = "agent-loop.kill"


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


def _registry(manifests: list[Path]):
    """The loop's own tools plus any declared module tools. A declared tool is offered (its
    route counts as served) and then refused at call time: there is no control plane here."""
    from tessera_control.tool_registry import ToolRegistry, load_module_manifest

    documents = [json.loads(Path(path).read_text(encoding="utf-8")) for path in manifests]
    served = [
        (tool["method"], tool["path"])
        for document in documents
        for tool in document.get("tools", ())
        if tool.get("method") != "LOCAL"
    ]
    registry = ToolRegistry(served)
    registry.register_manifest(loop_tool_manifest())
    mount_loop_tools(registry)
    for document in documents:
        load_module_manifest(document, registry)
    return registry


def _marker(arguments) -> Path:
    return arguments.kill_marker or arguments.state_dir / KILL_MARKER


def _loop(arguments, store: ReasoningStore, provider, project_id: str) -> AgentLoop:
    registry = _registry(arguments.manifest)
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


def _unresolved(log: RunLog, run_id: str, state) -> list[dict]:
    found = [{"run_id": run_id, **commit} for commit in unresolved_commits(state)]
    for child in log.runs(parent_run_id=run_id):
        found.extend(_unresolved(log, child["id"], fold(log, child["id"])))
    return found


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


def run(arguments) -> int:
    action = arguments.agent_run_action
    if action == "kill":
        arguments.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _print(_kill(_marker(arguments)))
        return 0
    store = ReasoningStore(arguments.state_dir)
    log = RunLog(store)
    try:
        if action == "list":
            rows = []
            for run_row in log.runs(every=True):
                state = fold(log, run_row["id"])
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
            _print({"runs": rows})
            return 0
        if action == "proposals":
            found = ProposalLog(store)
            if arguments.show:
                shown = found.show(arguments.show)
                if shown is None:
                    print("no such proposal", file=sys.stderr)
                    return 1
                _print(shown)
                return 0
            rows = found.list(agent=arguments.agent, state=arguments.state)
            if arguments.export:
                sys.stdout.write(export_proposals(rows, arguments.export))
                return 0
            _print({"proposals": [{**p, "summary": summary_line(p)} for p in rows]})
            return 0
        if action == "start":
            provider = FakeProvider.from_file(arguments.fake_script)
            limits = RunLimits(
                **{name: getattr(arguments, name) for name in RunLimits.__dataclass_fields__}
            )
            loop = _loop(arguments, store, provider, arguments.project_id)
            _print(
                _outcome(
                    loop.start(
                        arguments.run_id, arguments.goal, allowlist=arguments.tools, limits=limits
                    )
                )
            )
            return 0
        found = log.run(arguments.run_id)
        if found is None:
            print("No run by that id.", file=sys.stderr)
            return 1
        if action == "show":
            state = fold(log, arguments.run_id)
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
                    "unresolved_commits": _unresolved(log, arguments.run_id, state),
                }
            )
            return 0
        if action == "log":
            try:
                events = log.verify(arguments.run_id)
            except RunLogCorrupt as error:
                _print({"verified": False, "seq": error.seq, "reason": error.reason})
                return 1
            for event in events:
                if arguments.bodies:
                    event = {**event, "body": log.body(event["body_sha256"])}
                _print(event)
            return 0
        if action == "stop":
            seq = log.request(arguments.run_id, "stop", requested_by="owner-cli", now=_now())
            _print(
                {
                    "run_id": arguments.run_id,
                    "stop_requested": seq,
                    "observed": "recorded as a guard row when the run next checks",
                }
            )
            return 0
        if action == "answer":
            provider = (
                FakeProvider.from_file(arguments.fake_script) if arguments.fake_script else None
            )
            loop = _loop(arguments, store, provider or FakeProvider([]), found["project_id"])
            try:
                loop.answer(arguments.run_id, arguments.question_id, arguments.text)
            except ValueError as error:
                print(str(error), file=sys.stderr)
                return 1
            if provider is None:
                _print({"run_id": arguments.run_id, "answered": arguments.question_id})
                return 0
            _print(_outcome(loop.run(arguments.run_id)))
            return 0
        if action == "replay":
            try:
                report = replay(store, arguments.run_id, _registry(arguments.manifest))
            except (RunLogCorrupt, AssertionError) as error:
                _print({"replayed": False, "error": str(error)})
                return 1
            _print({"replayed": True, "runs": list(report.run_ids), "rows": report.rows})
            return 0
    finally:
        store.close()
    return 2


def _now() -> float:
    import time

    return time.time()
