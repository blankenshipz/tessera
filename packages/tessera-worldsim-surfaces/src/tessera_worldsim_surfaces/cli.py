"""``tessera-worldsim-view``: show evaluation reports and rollout evidence from JSON files.

``compare REPORT REPORT...`` takes two or more evaluation reports; the first is the baseline.
``rollout BUNDLE`` takes one rollout evidence bundle. Both only read.

The command refuses with ``worldsim_module_disabled`` unless the World Simulation module is
enabled on the instance at ``--state-dir`` (default ``$TESSERA_STATE_DIR`` or ``.``). Exit codes:
0 when the view was printed, 2 when the command or its input is refused.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from ._errors import ViewRefused
from ._report import TRACKS
from .comparison import build_comparison_view
from .gate import Gate, require_enabled, state_dir_gate
from .rollout import PROVENANCES, build_rollout_evidence_view


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tessera-worldsim-view",
        description="Read-only views of World Simulation evidence.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    compare = commands.add_parser("compare", help="compare two or more evaluation reports")
    compare.add_argument("reports", nargs="+", type=Path, help="report JSON; the first is baseline")
    rollout = commands.add_parser("rollout", help="show the evidence behind one rollout")
    rollout.add_argument("bundle", type=Path, help="rollout evidence JSON")
    for command in (compare, rollout):
        command.add_argument("--json", action="store_true", help="print the view as JSON")
        command.add_argument("--state-dir", type=Path, help="the instance state dir")
    return parser


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text("utf-8"), parse_constant=_refuse_constant)
    except OSError as error:
        raise ViewRefused("evidence_unreadable", f"{path}: {type(error).__name__}") from error
    except (ValueError, RecursionError) as error:
        raise ViewRefused("evidence_invalid", f"{path}: not a JSON document") from error


def _outcome_lines(outcomes: dict[str, Any]) -> Iterator[str]:
    for track in TRACKS:
        outcome = outcomes[track]
        note = " (not physical evidence)" if track == "visual_only" else ""
        yield f"  {track}{note}: {outcome['status']}"
        for item in outcome["metrics"]:
            yield _metric_line(item)
        for item in outcome.get("image_quality", ()):
            yield _metric_line(item) + " [image quality, supports no claim]"


def _metric_line(item: dict[str, Any]) -> str:
    at_least = ">= " if item["bound"] == "lower" else ""
    limit = "" if item["threshold"] is None else f", threshold {item['threshold']:g}"
    return f"    {item['metric']}: {at_least}{item['value']:g} {item['unit']}{limit}"


def _drift_lines(drift: dict[str, Any] | None) -> Iterator[str]:
    if drift is None:
        yield "  drift: not evaluated"
        return
    if drift["no_failure_observed"]:
        yield f"  failure horizon: none seen up to {drift['horizon_seconds']:g} s"
    else:
        failed = ", ".join(drift["failed_metrics"])
        yield f"  failure horizon: {drift['failure_horizon_seconds']:g} s ({failed})"
    for point in drift["curve"]:
        values = [
            f"{name}={value:g}"
            for name, value in point.items()
            if name not in ("elapsed_seconds", "breached") and value is not None
        ]
        breached = " BREACHED" if point["breached"] else ""
        yield f"    {point['elapsed_seconds']:g} s: {' '.join(values)}{breached}"


def _comparison_lines(view: dict[str, Any]) -> Iterator[str]:
    yield view["notice"]
    for model_class, reports in view["model_classes"].items():
        yield ""
        yield f"{model_class}: {len(reports)} report(s)"
        for item in reports:
            mark = " (baseline)" if item["report"] == view["baseline"] else ""
            yield f" {item['report']}{mark} {item['report_digest']}"
            yield from _outcome_lines(item["outcomes"])
            yield from _drift_lines(view["drift"]["reports"][item["report"]])
    if not view["drift"]["same_thresholds"]:
        yield ""
        yield "Failure horizons are not comparable: the drift thresholds differ or are missing."
    for track, rows in view["deltas"].items():
        yield ""
        yield f"{track} deltas against {view['baseline']}:"
        if not rows:
            yield "  none measured"
        for row in rows:
            if row["comparable"]:
                result = f"{row['delta']:+g} {row['unit']}, favours {row['favours']}"
            else:
                result = f"not comparable ({', '.join(row['not_comparable_because'])})"
            yield f"  {row['report']} {row['metric']}: {result}"


def _rollout_lines(view: dict[str, Any]) -> Iterator[str]:
    yield view["notice"]
    yield ""
    yield f"model class: {view['model_class']}"
    yield "replay contract:"
    for name, value in view["replay"].items():
        shown = ", ".join(value) if isinstance(value, list) else value
        yield f"  {name}: {'none' if shown is None else shown}"
    use = view["robotics_use"]
    yield f"robotics use: {use['with_this_evidence']} (default {use['by_default']})"
    checked = view["scene_validation"]
    basis = f" ({checked['basis']})" if "basis" in checked else ""
    yield f"scene validation: {checked.get('disposition', checked['status'])}{basis}"
    yield "  counts as policy failure: no"
    for item in checked.get("checks", ()):
        yield f"  {item['check']}: {item['status']}"
    for item in checked.get("issues", ()):
        yield f"  issue {item['code']} at {item['path']}: {item['message']}"
    parameters = view["physical_parameters"]
    if parameters is None:
        yield "physical parameters: not available"
    else:
        counts = ", ".join(f"{parameters['counts'][name]} {name}" for name in PROVENANCES)
        yield f"physical parameters: {counts}, {len(parameters['undeclared'])} undeclared"
        for name in PROVENANCES:
            for row in parameters["fields"][name]:
                yield f"  {name} {row['field']}: {row['value']} {row['unit']}"
    capture = view["source_capture"]
    if capture is None:
        yield "source capture: not available"
    else:
        yield f"source capture: {capture['source_capture_id']} (group {capture['group_key']})"
    if view["evaluation"] is None:
        yield "evaluation: not provided"
    else:
        yield f"evaluation: {view['evaluation']['report_digest']}"
        yield from _outcome_lines(view["evaluation"]["outcomes"])
        yield from _drift_lines(view["evaluation"]["drift"])


def _printable(line: str) -> str:
    """Names come from files, so control characters must not reach the terminal."""
    return "".join(char if char.isprintable() else "?" for char in line)


def main(argv: Sequence[str] | None = None, *, gate: Gate | None = None) -> int:
    arguments = _parser().parse_args(argv)
    state_dir = arguments.state_dir or os.environ.get("TESSERA_STATE_DIR") or "."
    try:
        require_enabled(gate or state_dir_gate(state_dir))
        if arguments.command == "compare":
            view = build_comparison_view([_read(path) for path in arguments.reports])
            lines = _comparison_lines(view)
        else:
            view = build_rollout_evidence_view(_read(arguments.bundle))
            lines = _rollout_lines(view)
    except ViewRefused as refused:
        print(_printable(str(refused)), file=sys.stderr)
        return 2
    if arguments.json:
        print(json.dumps(view, indent=2, allow_nan=False))
    else:
        print("\n".join(_printable(line) for line in lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
