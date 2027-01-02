"""``tessera trading evaluation views|controls|cohorts|relative-skill|record --input FILE``.

Mounted by core through the ``tessera.trading.cli`` entry point. Each verb reads one JSON object
and prints the sealed JSON result (``{"record": ..., "sha256": ...}``); nothing is written and the
instance's state is only read, to check that the trading module is enabled there. Exit 0 is
success and 2 a coded refusal on stderr. No result is a pass or a fail.

Every input has ``evidence_class`` (``live``, ``replay`` or ``revised``) and optionally
``synthetic``, beside the fields of its section:

* ``views``: ``rows``, optional ``quantile`` and ``costs`` (any of ``bps_grid``,
  ``periods_per_year`` and ``liquidity``, the fields of ``LiquidityCostModel``);
* ``controls``: ``strategy``, ``factor_rows``, ``decision_time``, optional ``windows``, ``lag``;
* ``cohorts``: any of ``rows`` (decile gap), ``returns`` or ``equity`` (worst drawdown) and ``ic``,
  optional ``ic_window``;
* ``relative-skill``: ``contestants`` and optional ``traded``, both by contestant name;
* ``record``: ``views`` and optionally ``controls``, ``cohorts`` and ``relative_skill``, each with
  the fields above. Without ``strategy``, the controls use the first view's net returns.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ._common import EvaluationRefused
from .cohorts import DEFAULT_IC_WINDOW, decile_gap, ic_stability, worst_drawdown
from .controls import control_regression, strategy_from_view
from .costs import CostSettings, LiquidityCostModel
from .factors import FactorWindows, factor_returns
from .relative_skill import relative_skill_table
from .report import build_record, build_section, seal
from .views import DEFAULT_QUANTILE, evaluation_views

Payload = Mapping[str, Any]
_LABELS = ("evidence_class", "synthetic")


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "evaluation", help="honest-evaluation views and factor controls (descriptive)"
    )
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    actions = command.add_subparsers(dest="evaluation_action", required=True)
    for name, text in (
        ("views", "the three result views in their fixed order"),
        ("controls", "alpha after the factor controls, with HAC errors"),
        ("cohorts", "decile gap, worst drawdown and IC stability"),
        ("relative-skill", "pairwise relative skill on common support"),
        ("record", "the full evaluation record"),
    ):
        action = actions.add_parser(name, help=text)
        action.add_argument("--input", type=Path, required=True, help="a JSON input file")
    command.set_defaults(handler=run)
    return command


def _check(payload: Any, where: str, required: set[str], optional: set[str]) -> Payload:
    """Refuse a missing field, and an unknown one too: a mistyped option is never ignored."""
    if not isinstance(payload, Mapping):
        raise EvaluationRefused("input_invalid", f"{where} must be a JSON object")
    missing = sorted(required - payload.keys())
    unknown = sorted(payload.keys() - required - optional)
    if missing or unknown:
        raise EvaluationRefused("input_invalid", f"{where}: missing {missing}, unknown {unknown}")
    return payload


def _views(payload: Any) -> dict[str, Any]:
    given = _check(payload, "views", {"rows"}, {"quantile", "costs"})
    return evaluation_views(
        given["rows"],
        quantile=given.get("quantile", DEFAULT_QUANTILE),
        costs=_costs(given.get("costs", {})),
    )


def _costs(payload: Any) -> CostSettings:
    given = dict(_check(payload, "costs", set(), set(CostSettings.__dataclass_fields__)))
    if "liquidity" in given:
        fields = set(LiquidityCostModel.__dataclass_fields__)
        given["liquidity"] = LiquidityCostModel(
            **_check(given["liquidity"], "liquidity", set(), fields)
        )
    return CostSettings(**given)


def _controls(payload: Any, views: Payload | None = None) -> dict[str, Any]:
    required = {"factor_rows", "decision_time"} | ({"strategy"} if views is None else set())
    given = _check(payload, "controls", required, {"strategy", "windows", "lag"})
    windows = given.get("windows", {})
    _check(windows, "windows", set(), set(FactorWindows.__dataclass_fields__))
    factors = factor_returns(
        given["factor_rows"],
        decision_time=given["decision_time"],
        windows=FactorWindows(**windows),
    )
    if "strategy" in given:
        source, strategy = "input", given["strategy"]
    else:
        source, strategy = views["views"][0]["view"], strategy_from_view(views)
    result = control_regression(strategy, factors, lag=given.get("lag"))
    built = {key: value for key, value in factors.items() if key != "returns"}
    return {**result, "strategy_source": source, "factor_construction": built}


def _cohorts(payload: Any) -> dict[str, Any]:
    given = _check(payload, "cohorts", set(), {"rows", "returns", "equity", "ic", "ic_window"})
    out: dict[str, Any] = {}
    if "rows" in given:
        out["decile_gap"] = decile_gap(given["rows"])
    if "returns" in given and "equity" in given:
        raise EvaluationRefused("input_invalid", "cohorts: give returns or equity, not both")
    for kind in ("returns", "equity"):
        if kind in given:
            out["worst_drawdown"] = worst_drawdown(given[kind], kind=kind)
    if "ic" in given:
        window = given.get("ic_window", DEFAULT_IC_WINDOW)
        out["ic_stability"] = ic_stability(given["ic"], window=window)
    elif "ic_window" in given:
        raise EvaluationRefused("input_invalid", "cohorts: ic_window needs ic")
    if not out:
        raise EvaluationRefused("input_invalid", "cohorts: nothing to compute")
    return out


def _relative_skill(payload: Any) -> dict[str, Any]:
    given = _check(payload, "relative skill", {"contestants"}, {"traded"})
    traded = given.get("traded")
    if traded is not None and not isinstance(traded, Mapping):
        raise EvaluationRefused("input_invalid", "traded must be a JSON object")
    return relative_skill_table(given["contestants"], traded)


_SECTIONS: dict[str, Callable[[Any], dict[str, Any]]] = {
    "views": _views,
    "controls": _controls,
    "cohorts": _cohorts,
    "relative_skill": _relative_skill,
}


def evaluate(action: str, payload: Any) -> dict[str, Any]:
    """The sealed result of one verb for an already parsed input."""
    if not isinstance(payload, Mapping):
        raise EvaluationRefused("input_invalid", "the input must be a JSON object")
    synthetic = payload.get("synthetic", False)
    if not isinstance(synthetic, bool):
        raise EvaluationRefused("input_invalid", "synthetic must be true or false")
    label = {"evidence_class": payload.get("evidence_class"), "synthetic": synthetic}
    body = {key: value for key, value in payload.items() if key not in _LABELS}
    name = action.replace("-", "_")
    if name != "record":
        return seal(build_section(name, _SECTIONS[name](body), **label))
    _check(body, "record", {"views"}, {"controls", "cohorts", "relative_skill"})
    sections = {"views": _views(body["views"])}
    if "controls" in body:
        sections["controls"] = _controls(body["controls"], sections["views"])
    for other in ("cohorts", "relative_skill"):
        if other in body:
            sections[other] = _SECTIONS[other](body[other])
    return seal(build_record(sections, **label))


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("an object repeats a key")
    return found


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes(), object_pairs_hook=_unique)
    except OSError as error:
        raise EvaluationRefused("input_unreadable", f"{path}: {error.strerror}") from None
    except (ValueError, RecursionError) as error:
        raise EvaluationRefused("input_invalid", f"{path} is not usable JSON: {error}") from None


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
        result = evaluate(arguments.evaluation_action, _read(arguments.input))
    except EvaluationRefused as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
