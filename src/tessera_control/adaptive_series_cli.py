"""`tessera adaptive-series`, `experience-batch` and `compute-profile`: checks over the control API.

One verb per route of ``adaptive_series_api``. Every one is a check: the service stores, submits,
reserves and approves nothing, so no verb takes an idempotency key. ``json_request_cli`` describes
the request, output and exit codes. ``adaptive-series status`` exits 0 when the history was
accepted, even if the series must stop: read ``decision.should_stop``.
"""

from __future__ import annotations

import argparse
from typing import Any

from .cli_ux import add_examples
from .json_request_cli import build_body, request_command, run_request
from .owner_ops_cli import Call, segment

# command: (group help, {verb: (path below the project, request model, help)})
_COMMANDS = {
    "adaptive-series": (
        "check an adaptive campaign series: must it stop, may the next round run",
        {
            "status": (
                "campaign-series/status",
                "SeriesStatusIn",
                "stopping decision of a series, computed from its rounds' stored campaigns",
            ),
            "plan-round": (
                "campaign-series/plan-round",
                "PlanRoundIn",
                "check a proposed round and optionally build its wave request; submits nothing",
            ),
        },
    ),
    "experience-batch": (
        "check training records against stored lineage and sealed holdouts",
        {
            "admit": (
                "experience-batches/admit",
                "ExperienceBatchIn",
                "decide whether a training or recalibration attempt may use a batch; records "
                "nothing",
            ),
        },
    ),
    "compute-profile": (
        "check a compute profile's placement and lease cost",
        {
            "validate": (
                "compute-profiles/validate",
                "ValidateComputeProfile",
                "check a placement and the full lease cost against a budget; reserves nothing",
            ),
        },
    ),
}


def add_adaptive_series_commands(subcommands: argparse._SubParsersAction) -> None:
    for command, (text, verbs) in _COMMANDS.items():
        group = subcommands.add_parser(command, help=text)
        add_examples(
            group,
            *(
                f"tessera {command} {verb} --request request.json --project-id PROJECT "
                "--owner-header STATE_DIR/owner.header"
                for verb in verbs
            ),
        )
        actions = group.add_subparsers(dest="adaptive_action", required=True)
        for verb, (_, _, about) in verbs.items():
            request_command(actions, verb, about)


def run_adaptive_series(arguments: argparse.Namespace, transport_factory: Any = None) -> int:
    path, name, _ = _COMMANDS[arguments.command][1][arguments.adaptive_action]

    def call(parsed: argparse.Namespace) -> Call:
        project = f"/projects/{segment(parsed.project_id)}"
        return Call("POST", f"{project}/{path}", build_body(parsed))

    def model() -> Any:
        from . import adaptive_series_api

        return getattr(adaptive_series_api, name)

    return run_request(
        arguments,
        f"{arguments.command}-{arguments.adaptive_action}",
        call,
        model=model,
        transport_factory=transport_factory,
    )
