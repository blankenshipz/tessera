"""``tessera trading snapshot freeze|rebuild|nudge|attribution|gap|margins --input FILE``.

Mounted by core through the ``tessera.trading.cli`` entry point. Each verb reads one JSON object
and prints the sealed JSON result (``{"record": ..., "sha256": ...}``); nothing is written and the
instance's state is only read, to check that the trading module is enabled there. Exit 0 is
success and 2 a coded refusal on stderr. No result is a pass or a fail.

Every input has ``evidence_class`` (``live``, ``replay`` or ``revised``) and optionally
``synthetic``, beside the fields of its verb. Each of ``periods`` must declare that same
``evidence_class``; ``rows`` declare it all or not at all.

* ``freeze``: ``rows``, ``as_of``, optional ``cut_time``, ``delays``;
* ``rebuild`` (always ``replay``): ``rows``, ``schedule`` and ``live`` (snapshots by period);
* ``nudge``: ``rows``, ``snapshot``, ``linear_weights``, ``quantile``, ``min_revisions``,
  ``tolerance``, ``scale``, optional ``families``, ``draws``, ``seed``, ``single_inputs``,
  ``snapshot_evidence_class``;
* ``attribution``: ``previous_snapshot``, ``current_snapshot``, ``previous_linear_weights``,
  ``current_linear_weights``, ``revision_threshold``, optional ``previous_evidence_class`` and
  ``current_evidence_class`` (both or neither);
* ``gap``: ``periods``, ``floor``, ``persistence``, ``min_predicted_return``,
  ``correlation_threshold``, ``min_periods``;
* ``margins``: ``periods``, ``quantile``, ``multiplier``, ``min_periods``.

``nudge`` and ``attribution`` run the linear forecast the file describes (``intercept`` and
``coefficients`` by entity). Any other model needs the Python functions: the command never
imports code named by its input.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ._common import SnapshotRefused, labels, row_labels, seal
from ._forecast import linear_forecast
from .attribution import attribute_change
from .delays import replay
from .freeze import freeze
from .gap import exploitation_gap
from .margins import propose_margin
from .nudge import nudge_test

RECORD_SCHEMA = "tessera.trading.snapshot_record/1"
NOTICE = "Descriptive: it decides nothing."
_LABELS = ("evidence_class", "synthetic")


def _nudge(rows: Any, snapshot: Any, linear_weights: Any, **options: Any) -> dict[str, Any]:
    result = nudge_test(
        rows, snapshot, lambda inputs: linear_forecast(inputs, linear_weights), **options
    )
    return {**result, "forecast_model": "linear"}


def _attribution(
    previous_linear_weights: Any, current_linear_weights: Any, **options: Any
) -> dict[str, Any]:
    result = attribute_change(
        linear_forecast,
        previous_weights=previous_linear_weights,
        current_weights=current_linear_weights,
        **options,
    )
    return {**result, "forecast_model": "linear"}


# verb: (help, function, required fields, optional fields)
_VERBS: dict[str, tuple[str, Callable[..., dict[str, Any]], set[str], set[str]]] = {
    "freeze": (
        "the as-of snapshot with input ages",
        freeze,
        {"rows", "as_of"},
        {"cut_time", "delays"},
    ),
    "rebuild": (
        "live snapshots rebuilt under their recorded delays",
        replay,
        {"rows", "schedule", "live"},
        set(),
    ),
    "nudge": (
        "forecast movement under normal revisions (synthetic)",
        _nudge,
        {"rows", "snapshot", "linear_weights", "quantile", "min_revisions", "tolerance", "scale"},
        {"families", "draws", "seed", "single_inputs", "snapshot_evidence_class"},
    ),
    "attribution": (
        "a forecast change split into new data, revisions and weights",
        _attribution,
        {
            "previous_snapshot",
            "current_snapshot",
            "previous_linear_weights",
            "current_linear_weights",
            "revision_threshold",
        },
        {"previous_evidence_class", "current_evidence_class"},
    ),
    "gap": (
        "predicted against realized portfolio return",
        exploitation_gap,
        {
            "periods",
            "floor",
            "persistence",
            "min_predicted_return",
            "correlation_threshold",
            "min_periods",
        },
        set(),
    ),
    "margins": (
        "a proposed planning margin (never applied)",
        propose_margin,
        {"periods", "quantile", "multiplier", "min_periods"},
        set(),
    ),
}


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "snapshot", help="as-of snapshots and the checks on them (descriptive)"
    )
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    actions = command.add_subparsers(dest="snapshot_action", required=True)
    for name, (text, *_) in _VERBS.items():
        action = actions.add_parser(name, help=text)
        action.add_argument("--input", type=Path, required=True, help="a JSON input file")
    command.set_defaults(handler=run)
    return command


def evaluate(action: str, payload: Any) -> dict[str, Any]:
    """The sealed result of one verb for an already parsed input."""
    if not isinstance(payload, Mapping):
        raise SnapshotRefused("input_invalid", "the input must be a JSON object")
    evidence_class, synthetic = payload.get("evidence_class"), payload.get("synthetic", False)
    if evidence_class is None:
        raise SnapshotRefused("evidence_class_missing", "an evidence class is required")
    if not isinstance(synthetic, bool):
        raise SnapshotRefused("input_invalid", "synthetic must be true or false")
    if action == "rebuild" and evidence_class != "replay":
        raise SnapshotRefused("evidence_class_invalid", "a rebuilt snapshot is replay evidence")
    _, function, required, optional = _VERBS[action]
    body = {key: value for key, value in payload.items() if key not in _LABELS}
    # A mistyped option is refused too, never ignored.
    missing, unknown = sorted(required - body.keys()), sorted(body.keys() - required - optional)
    if missing or unknown:
        raise SnapshotRefused("input_invalid", f"{action}: missing {missing}, unknown {unknown}")
    result = function(**body)
    if "periods" in body:
        named = [(row["period"], row) for row in body["periods"]]
        row_labels(named, evidence_class=evidence_class)
    if "rows" in body:
        row_labels((f"row {number}", row) for number, row in enumerate(body["rows"], 1))
    # Only the result's own labels: inside it are mappings by entity, family and component.
    own = {name: result[name] for name in _LABELS if name in result}
    record = {
        "schema": RECORD_SCHEMA,
        "kind": f"snapshot_{action}",
        "descriptive": True,
        "notice": NOTICE,
        **labels([body, own], evidence_class=evidence_class, synthetic=synthetic),
        "result": result,
    }
    return seal(record)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("an object repeats a key")
    return found


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes(), object_pairs_hook=_unique)
    except OSError as error:
        raise SnapshotRefused("input_unreadable", f"{path}: {error.strerror}") from None
    except (ValueError, RecursionError) as error:
        raise SnapshotRefused("input_invalid", f"{path} is not usable JSON: {error}") from None


def _scope_problem(arguments: argparse.Namespace) -> str | None:
    """Why this may not run here, from core's one module registry check, or ``None``."""
    try:
        from tessera_control.trading_plugins import configure_for_state, trading_enabled
    except Exception:  # noqa: BLE001 - a broken control plane is out of scope too
        return "the Tessera research module registry is unavailable"
    state = arguments.state_dir or os.environ.get("TESSERA_STATE_DIR", ".")
    try:
        configure_for_state(Path(state), audit_skips=False)  # read-only: no activation-skip row
        enabled = trading_enabled()
    except Exception as error:  # noqa: BLE001 - unreadable instance state is out of scope too
        return f"the instance's module registry cannot be read ({type(error).__name__})"
    return None if enabled else "the trading module is not enabled on this instance"


def run(arguments: argparse.Namespace) -> int:
    problem = _scope_problem(arguments)
    if problem is not None:
        print(f"trading_module_disabled: {problem}", file=sys.stderr)
        return 2
    try:
        result = evaluate(arguments.snapshot_action, _read(arguments.input))
        text = json.dumps(result, sort_keys=True, indent=2, allow_nan=False)
    except SnapshotRefused as error:
        print(str(error), file=sys.stderr)
        return 2
    except RecursionError:  # JSON that parses can still be too deep to walk
        print("input_invalid: the input is nested too deeply", file=sys.stderr)
        return 2
    print(text)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
