"""Tier 2 off-platform harness: a peer drives a hosted agent across real local processes.

    dev/offplatform_live/run.py                     # default: check the structure, print the plan
    dev/offplatform_live/run.py --run               # start the real processes; scripted model, $0
    dev/offplatform_live/run.py --genuine-model --confirm spend-up-to-50c   # plan only

The default starts no process, opens no socket and spends nothing. ``--run`` starts a real control
service, agent supervisor and ``tessera-mcp`` on loopback with a throwaway database. The model is
the platform's own ``provider: scripted``, so its report is labelled synthetic and says nothing
about a live model. A genuine-model run is not implemented: ``--genuine-model`` needs an exact
spend confirmation and prints the plan; together with ``--run`` it is refused.

Exit status: 0 done, 1 a live step failed, 2 refused (arguments, structure or prerequisites),
130 interrupted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
# This checkout, not whichever Tessera the interpreter has installed.
if sys.path[0] != str(SRC):
    sys.path.insert(0, str(SRC))
if str(ROOT / "dev") not in sys.path:
    sys.path.append(str(ROOT / "dev"))

AGENT = "offplatform-demo"
MODEL_NOTE = "scripted model: deterministic script, no model call, no spend"
MAX_CENTS = 5000
_CONFIRM = re.compile(r"spend-up-to-([1-9][0-9]{0,3})c")
# Above the supervisor's 60 s heartbeat: only then does an unchanged ``reported_at`` show that
# the host is down, not that it is idle.
DEFAULT_STALE_SECONDS = 65

# The credentials of the run. ``owner``, ``peer`` and ``approver`` are the three parties; ``host``
# is the supervisor's own service credential, which the platform requires to be an agent's.
CREDENTIALS: dict[str, dict[str, Any]] = {
    "owner": {
        "kind": "local_owner",
        "role": "human",
        "scopes": [],
        "use": "root owner: issues the other credentials, signs the approval delegation",
    },
    "peer": {
        "kind": "human_session",
        "role": "human",
        "scopes": [],
        "use": (
            "off-platform peer, through tessera-mcp --agent-talk-tools; the talk routes admit "
            "only an owner or a person's session, so the peer acts with owner-level talk authority"
        ),
    },
    "approver": {
        "kind": "agent",
        "role": "agent",
        "scopes": ["campaign:decide_delegated", "loop:pause"],
        "use": "delegated approver: credential check and one tick; refused by the talk tools",
    },
    "host": {
        "kind": "agent",
        "role": "agent",
        "scopes": ["campaign:read", "loop:pause"],
        "use": "agent supervisor: reads the agent's inbox and reports for it",
    },
}
PARTIES = ("owner", "peer", "approver")

STEPS = (
    ("say", "peer: tessera_agent_say wakes the agent"),
    ("run", "supervisor: the wake starts a scripted run, seen in tessera_agent_log"),
    ("question", "peer: the run's ask_owner question appears in tessera_agent_questions"),
    ("answer", "peer: tessera_agent_answer; the same run resumes and completes"),
    ("log", "peer: tessera_agent_log holds the run's steps and its final state"),
    ("stop", "peer: tessera_agent_stop ends a second run while it waits for an answer"),
    ("approver", "approver: check and one tick; its credential is refused by the talk tools"),
    (
        "supervisor_restart_stale_reported_at",
        "stop the supervisor, watch reported_at stay unchanged past the heartbeat, restart it "
        "on the same state, watch reported_at advance and the waiting message run",
    ),
)

SCRIPT: list[dict[str, Any]] = [
    {"tool_calls": [{"name": "tessera_list_campaigns", "arguments": {}}]},
    {
        "tool_calls": [
            {
                "name": "ask_owner",
                "arguments": {
                    "question": "Synthetic question: which dataset?",
                    "options": ["small", "large"],
                },
            }
        ]
    },
    {"text": "Synthetic scripted reply: the answer was read."},
]
TOOLS = ["ask_owner", "tessera_list_campaigns"]
TALK_TOOLS_USED = (
    "tessera_agent_say",
    "tessera_agent_status",
    "tessera_agent_questions",
    "tessera_agent_answer",
    "tessera_agent_log",
    "tessera_agent_stop",
)


class Refused(Exception):
    """The arguments, the structure or the machine do not permit this (exit status 2)."""


def parse_confirm(value: str | None) -> int:
    """The cent ceiling in ``spend-up-to-<N>c``, or a refusal."""
    if value is None:
        raise Refused(f"--genuine-model needs --confirm spend-up-to-<N>c (N from 1 to {MAX_CENTS})")
    match = _CONFIRM.fullmatch(value)
    if match is None or int(match[1]) > MAX_CENTS:
        raise Refused(
            f"--confirm must be exactly spend-up-to-<N>c, N a whole number from 1 to {MAX_CENTS}"
        )
    return int(match[1])


# -- the agent's files and the processes' arguments, shared by the plan and the live run ----------


def profile_document(project_id: str, script_path: Path) -> dict[str, Any]:
    return {
        "version": 1,
        "agent": AGENT,
        "project_id": project_id,
        "goal": "Synthetic demonstration: ask the owner one question, then reply.",
        "tools": TOOLS,
        "max_steps": 8,
        "budget_cents_per_run": 1,
        "schedule_hours": 168,
        "provider": "scripted",
        "script_path": str(script_path),
    }


def write_private(path: Path, content: Any) -> Path:
    """A new 0600 file: text as it is, anything else as JSON."""
    text = content if isinstance(content, str) else json.dumps(content)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(text)
    return path


def write_agent_files(directory: Path, project_id: str) -> None:
    """The profile, policy and script, as the supervisor reads them. No compute is allowed."""
    from tessera_agent.agent_policy import AgentPolicy

    directory.mkdir(mode=0o700)
    script = write_private(directory / "script.json", SCRIPT)
    write_private(directory / f"{AGENT}.json", profile_document(project_id, script))
    policy = AgentPolicy(
        agent=AGENT,
        project_id=project_id,
        model_cents_per_day=1,
        compute_cents_per_campaign=0,
        compute_cents_per_day=0,
        compute_cents_per_week=0,
    )
    write_private(directory / f"{AGENT}.policy.json", policy.as_dict())


def serve_argv(state: Path, port: int) -> list[str]:
    return ["serve", "--state-dir", str(state), "--port", str(port)]


def supervisor_argv(root: Path, port: int) -> list[str]:
    return [
        "serve",
        "--agents-dir",
        str(root / "agents"),
        "--state-dir",
        str(root / "agents-state"),
        "--control-url",
        f"http://127.0.0.1:{port}",
        "--destination",
        "agent-host.local",
        "--manifest",
        str(root / "agents" / "platform-agent-manifest.json"),
        "--poll-seconds",
        "1",
    ]


# -- the structure check --------------------------------------------------------------------------


def check_structure() -> dict[str, Any]:
    """Load what the live run uses through the platform's own loaders. Starts nothing."""
    try:
        import tessera_control
        from tessera_agent import agent_supervisor, delegated_approver
        from tessera_control import cli
        from tessera_mcp import agent_talk_tools, server
    except ImportError as error:
        raise Refused(
            f"cannot import {error.name}: install the package with its mcp extra"
        ) from None
    if not Path(tessera_control.__file__).resolve().is_relative_to(SRC):
        raise Refused("tessera_control was imported from outside this checkout")
    entrypoints = {
        "tessera_control.cli": cli.main,
        "tessera_agent.agent_supervisor": agent_supervisor.main,
        "tessera_mcp.server": server.main,
        "tessera_agent.delegated_approver": delegated_approver.main,
    }
    if not all(callable(main) for main in entrypoints.values()):
        raise Refused("a service entry point is missing")
    missing = set(TALK_TOOLS_USED) - set(agent_talk_tools.TOOLS)
    if missing:
        raise Refused(f"tessera-mcp has no talk tool {sorted(missing)}")
    try:
        cli.parser().parse_args(serve_argv(Path("/nonexistent/state"), 8765))
    except SystemExit:
        raise Refused("tessera serve no longer takes the arguments used here") from None
    with tempfile.TemporaryDirectory(prefix="tessera-offplatform-check-") as scratch:
        directory = Path(scratch) / "agents"
        write_agent_files(directory, "project_structure_check")
        # Files of this user, so this user is named trusted; the live run uses the service's
        # own rule (root only).
        profile, _policy = agent_supervisor.load_agent(
            directory, AGENT, trusted_uids=(os.getuid(),)
        )
        script = agent_supervisor.load_script(profile, trusted_uids=(os.getuid(),))
    return {
        "entrypoints": sorted(entrypoints),
        "talk_tools": list(TALK_TOOLS_USED),
        "scripted_profile": {
            "provider": profile.provider,
            "live_model": profile.live_model,
            "tools": list(profile.tools),
            "script_entries": len(script["responses"]),
        },
    }


def build_plan(*, stale_seconds: int, ceiling_cents: int | None) -> dict[str, Any]:
    genuine = ceiling_cents is not None
    return {
        "harness": "offplatform_live",
        "tier": 2,
        "mode": "dry-run",
        "model": "genuine" if genuine else "scripted",
        "synthetic": not genuine,
        "processes_started": 0,
        "spent_cents": 0,
        "spend_ceiling_cents": ceiling_cents or 0,
        "live_run_available": not genuine,
        "note": (
            "genuine-model run is not implemented; this confirmation started and spent nothing"
            if genuine
            else MODEL_NOTE
        ),
        "topology": [
            {
                "process": "control",
                "command": "tessera serve (127.0.0.1, ephemeral port, new SQLite state)",
                "credential": "owner",
            },
            {
                "process": "supervisor",
                "command": "python -m tessera_agent.agent_supervisor serve",
                "credential": "host",
            },
            {
                "process": "peer",
                "command": "tessera-mcp --agent-talk-tools (JSON-RPC over stdio)",
                "credential": "peer",
            },
            {
                "process": "approver",
                "command": "python -m tessera_agent.delegated_approver check, then once",
                "credential": "approver",
            },
        ],
        "credentials": CREDENTIALS,
        "steps": [{"step": name, "what": what} for name, what in STEPS],
        "stale_seconds": stale_seconds,
        "checks": check_structure(),
    }


def render_text(document: dict[str, Any]) -> str:
    spent = document["spent_cents"]
    lines = [
        f"off-platform harness: {document['mode']}, {document['model']} model, "
        f"synthetic={str(document['synthetic']).lower()}, "
        f"spent {'not observed' if spent is None else f'{spent}c'}",
        document["note"],
    ]
    if document["mode"] == "dry-run":
        lines.append(f"spend ceiling: {document['spend_ceiling_cents']}c")
        lines += [
            f"  process {p['process']} ({p['credential']} credential): {p['command']}"
            for p in document["topology"]
        ]
        lines += [f"  step {s['step']}: {s['what']}" for s in document["steps"]]
    else:
        lines.append(f"status: {document['status']}")
        lines += [f"  {s['status']} {s['step']}: {s['evidence']}" for s in document["steps"]]
        if document.get("error"):
            lines.append(f"error: {document['error']}")
    return "\n".join(lines)


def _seconds(value: str) -> int:
    if not value.isascii() or not value.isdigit() or not 5 <= int(value) <= 600:
        raise argparse.ArgumentTypeError("a whole number from 5 to 600")
    return int(value)


def parser() -> argparse.ArgumentParser:
    found = argparse.ArgumentParser(
        prog="offplatform_live",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    found.add_argument("--run", action="store_true", help="start the real processes (scripted, $0)")
    found.add_argument(
        "--genuine-model", action="store_true", help="plan a genuine-model run; needs --confirm"
    )
    found.add_argument("--confirm", metavar="spend-up-to-<N>c", help="exact spend confirmation")
    found.add_argument(
        "--stale-seconds",
        type=_seconds,
        default=DEFAULT_STALE_SECONDS,
        help="how long the stopped supervisor is watched, 5-600 (default 65; the heartbeat is 60)",
    )
    found.add_argument("--format", choices=("json", "text"), default="json")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        ceiling = parse_confirm(args.confirm) if args.genuine_model else None
        if args.confirm is not None and not args.genuine_model:
            raise Refused("--confirm is only for --genuine-model; the scripted run spends nothing")
        if args.genuine_model and args.run:
            raise Refused(
                "a genuine-model run is not implemented; nothing was started and nothing was spent"
            )
        if args.run:
            check_structure()
            from offplatform_live.live import live_run

            document = live_run(stale_seconds=args.stale_seconds)
        else:
            document = build_plan(stale_seconds=args.stale_seconds, ceiling_cents=ceiling)
    except Refused as error:
        print(f"offplatform_live: refused: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt as interrupt:
        # ``live_run`` says what its cleanup left; anywhere else no process is running.
        outcome = str(interrupt) or "no process was running"
        print(f"offplatform_live: interrupted; {outcome}", file=sys.stderr)
        return 130
    print(render_text(document) if args.format == "text" else json.dumps(document, indent=2))
    return 1 if document.get("status") == "failed" else 0


if __name__ == "__main__":
    # ``live`` imports this file as a module: run that one copy, so ``Refused`` is one class.
    from offplatform_live.run import main as _main

    raise SystemExit(_main())
