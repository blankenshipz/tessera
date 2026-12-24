"""`tessera campaign` verbs over campaign routes that had no command.

Each verb is one existing route with that route's own fields; the control plane checks every
value. ``cli.run_campaign`` sends the call, so the transport, the automation identity, the JSON
output and the exit codes are those of the other campaign verbs: 0 for a 2xx answer, 1 for a
refusal or a transport failure, 2 for bad arguments. ``wave-expand`` is a dry run: its answer is
a 200 even when the wave has problems, so read ``valid`` in it. ``status`` also writes a
plain-English summary to stderr; its stdout is the route's JSON like any other verb's.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

READ_ONLY_CAMPAIGN_OPS = frozenset(
    {"results", "wave-results", "wave-expand", "compare", "logs", "status"}
)
CAMPAIGN_OPS = READ_ONLY_CAMPAIGN_OPS | {"pause", "resume", "rerun", "gate-decision"}

# (option, help) of the comparison route's repeatable name lists. The parameter has the same name.
_COMPARE_LISTS = (
    ("metric", "recorded metric to compare (needed without --select-by)"),
    ("evaluation-input", "input the arms must share (needed without --select-by)"),
    ("validation-metric", "metric the arm is selected on, with --select-by"),
    ("test-metric", "metric reported for the baseline and the selected arm only"),
    ("validation-input", "input the validation metrics were computed on"),
    ("test-input", "input the test metrics were computed on"),
)


def add_campaign_ops_parsers(actions: argparse._SubParsersAction, common) -> None:
    """Add the verbs; ``common`` adds the connection, key and label options of the group."""
    for name, text in (
        ("results", "read-only: final metrics, failure origin and cost per stage"),
        ("logs", "read-only: stage and attempt status, exit codes and failure text"),
    ):
        read = actions.add_parser(name, help=text)
        read.add_argument("--campaign-id", required=True)
        common(read, mutating=False)

    status = actions.add_parser(
        "status",
        help="read-only: plain-English state, reason and next step (summary on stderr, JSON on "
        "stdout)",
    )
    subject = status.add_mutually_exclusive_group(required=True)
    subject.add_argument("--campaign-id", help="one campaign, stage by stage")
    subject.add_argument("--project-id", help="one line per campaign of the project, newest first")
    status.add_argument("--offset", type=int, default=0, help="with --project-id")
    status.add_argument("--limit", type=int, default=50, help="with --project-id")
    status.add_argument(
        "--summary",
        choices=("text", "json", "none"),
        default="text",
        help="the summary on stderr: text (default), one JSON line, or none (one read only)",
    )
    common(status, mutating=False)

    wave = actions.add_parser(
        "wave-results", help="read-only: the results of every campaign sharing a wave label"
    )
    wave.add_argument("--project-id", required=True)
    wave.add_argument("--wave-label", required=True)
    wave.add_argument("--offset", type=int, default=0)
    wave.add_argument("--limit", type=int, default=64, help="campaigns per page, 1-64")
    common(wave, mutating=False)

    expand = actions.add_parser(
        "wave-expand",
        help="dry run: expand a template over arms and seeds; stores and submits nothing",
        description="Dry run of a wave. Give the whole request with --request, or its fields one "
        "by one; a field given as an option replaces the same field of --request. The exit code "
        "is 0 for any answer; `valid` in the answer says whether the wave could be submitted.",
    )
    expand.add_argument("--project-id", required=True)
    expand.add_argument("--request", help="JSON file with the request fields, or - for stdin")
    expand.add_argument("--template", type=Path, help="campaign spec template JSON file")
    expand.add_argument("--wave-label")
    expand.add_argument("--arms", type=Path, help='JSON file: [{"name": ..., "params": {...}}]')
    expand.add_argument("--seed", type=int, action="append", help="repeat for several")
    expand.add_argument("--mode", choices=("campaigns", "stages"))
    expand.add_argument("--wave-budget-ceiling", type=int, metavar="CENTS")
    expand.add_argument(
        "--predecessors", type=Path, help="JSON file: predecessor name to campaign id"
    )
    expand.add_argument("--include-specs", action="store_true", help="also return each full spec")
    common(expand, mutating=False)

    compare = actions.add_parser(
        "compare", help="read-only: recorded metric deltas between a baseline and other stages"
    )
    compare.add_argument("--campaign-id", required=True)
    compare.add_argument("--baseline", required=True, help="stage key")
    compare.add_argument(
        "--intervention", required=True, action="append", help="stage key; repeat for several"
    )
    for name, text in _COMPARE_LISTS:
        compare.add_argument(f"--{name}", action="append", help=text + "; repeat for several")
    compare.add_argument("--select-by", help="validation metric that selects the arm")
    compare.add_argument("--select-direction", choices=("max", "min"))
    common(compare, mutating=False)

    for name, text in (
        ("pause", "stop new stage starts; running attempts are not touched"),
        ("resume", "let a paused campaign start stages again"),
    ):
        steer = actions.add_parser(name, help=text)
        steer.add_argument("--campaign-id", required=True)
        steer.add_argument(
            "--expected-revision",
            type=int,
            help="default: the campaign's current revision, read just before the change",
        )
        steer.add_argument("--reason", required=True)
        common(steer, mutating=True, optional_key=True)

    rerun = actions.add_parser(
        "rerun",
        help="submit a new campaign that re-runs a finished one; grants nothing, a person "
        "approves it",
    )
    rerun.add_argument("--campaign-id", required=True, help="the finished campaign")
    rerun.add_argument(
        "--mode", choices=("failed_stages", "identical"), help="default: failed_stages"
    )
    rerun.add_argument("--stage-key", action="append", help="repeat for several")
    rerun.add_argument("--budget-cap-cents", type=int)
    rerun.add_argument("--reason")
    common(rerun, mutating=True, optional_key=True)

    gate = actions.add_parser(
        "gate-decision", help="human decision: a gate go or no_go on a finished campaign"
    )
    gate.add_argument("--campaign-id", required=True)
    gate.add_argument("--expected-revision", type=int, required=True)
    gate.add_argument("--decision", choices=("go", "no_go"), required=True)
    gate.add_argument("--note", required=True)
    common(gate, mutating=True, label=True, optional_key=True)


def _json_file(path: Path | str) -> Any:
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    return json.loads(text)


def _wave_request(arguments: argparse.Namespace) -> dict[str, Any]:
    from .agent_research_review import ReviewError

    try:
        body = _json_file(arguments.request) if arguments.request else {}
        if not isinstance(body, dict):
            raise ValueError("the request must be a JSON object")
        for field in ("template", "arms", "predecessors"):
            path = getattr(arguments, field)
            if path is not None:
                body[field] = _json_file(path)
    except (OSError, ValueError, RecursionError) as error:
        raise ReviewError(f"Invalid wave request: {type(error).__name__}") from None
    for field, value in (
        ("wave_label", arguments.wave_label),
        ("seeds", arguments.seed),
        ("mode", arguments.mode),
        ("wave_budget_ceiling", arguments.wave_budget_ceiling),
        ("include_specs", arguments.include_specs or None),
    ):
        if value is not None:
            body[field] = value
    return body


def _current_revision(transport, path: str) -> int:
    from .agent_research_review import ReviewError

    status, current = transport("GET", path, None, None)
    if not (200 <= status < 300 and isinstance(current, dict)):
        raise ReviewError("Could not read the campaign's current revision")
    return current["revision"]


def campaign_ops_call(
    arguments: argparse.Namespace, transport, key: str | None
) -> tuple[str, str, dict[str, Any] | None, str | None]:
    """The (method, path, body, key) of one verb. Only pause, resume and status may read first."""
    action = arguments.campaign_action
    if action in ("wave-results", "wave-expand"):
        waves = f"/projects/{quote(arguments.project_id, safe='')}/campaign-waves"
        if action == "wave-expand":
            return "POST", waves + "/expand", _wave_request(arguments), None
        query = urlencode({"offset": arguments.offset, "limit": arguments.limit})
        label = quote(arguments.wave_label, safe="")
        return "GET", f"{waves}/{label}/results-digest?{query}", None, None
    if action == "status":
        from .campaign_status_guide import emit, listing_path

        if arguments.summary != "none":
            emit(transport, arguments, sys.stderr)
        if arguments.project_id is not None:
            listing = listing_path(arguments.project_id, arguments.offset, arguments.limit)
            return "GET", listing, None, None
        campaign = quote(arguments.campaign_id, safe="")
        return "GET", f"/campaigns/{campaign}/stage-status", None, None
    path = f"/campaigns/{quote(arguments.campaign_id, safe='')}"
    if action == "results":
        return "GET", path + "/results-digest", None, None
    if action == "logs":
        return "GET", path + "/logs", None, None
    if action == "compare":
        names = ["baseline", "intervention", *(name for name, _ in _COMPARE_LISTS)]
        fields = [name.replace("-", "_") for name in (*names, "select-by", "select-direction")]
        given = {field: getattr(arguments, field) for field in fields}
        query = urlencode({k: v for k, v in given.items() if v is not None}, doseq=True)
        return "GET", f"{path}/comparison?{query}", None, None
    if not key:
        key = f"{action}-{uuid.uuid4().hex}"
        print(f"idempotency-key: {key}", file=sys.stderr)
    if action in ("pause", "resume"):
        revision = arguments.expected_revision
        if revision is None:
            revision = _current_revision(transport, path)
        body = {"expected_revision": revision, "reason": arguments.reason}
        return "POST", f"{path}/{action}", body, key
    if action == "rerun":
        given = {
            "mode": arguments.mode,
            "stage_keys": arguments.stage_key,
            "budget_cap_cents": arguments.budget_cap_cents,
            "reason": arguments.reason,
        }
        return "POST", path + "/rerun", {k: v for k, v in given.items() if v is not None}, key
    body = {
        "expected_revision": arguments.expected_revision,
        "decision": arguments.decision,
        "note": arguments.note,
    }
    return "POST", path + "/gate-decision", body, key
