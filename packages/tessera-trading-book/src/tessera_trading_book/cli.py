"""``tessera trading book replay``: run a book over a JSON price tape and print a summary.

``add_parser(subcommands)`` is exposed through the ``tessera.trading.cli`` entry point, which core
mounts under ``tessera trading``. ``python -m tessera_trading_book.cli book replay ...`` runs the
same tree.

Mounted, the command always refuses (``trading_module_disabled``) unless the Trading module is
enabled on the instance at ``--state-dir``. Only the standalone form skips that check, since a
replay reads one file and no instance data; given a ``--state-dir`` it checks too. Nothing here
uses the network, places an order or writes a file.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

INPUT_FORMAT = "tessera-trading-book-replay-v1"
OUTPUT_FORMAT = "tessera-trading-book-replay-summary-v1"


class ReplayInputError(ValueError):
    """The input bundle is not a valid replay."""


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser("book", help="rank-buffer book tools (trading)")
    command.add_argument("--state-dir", type=Path, default=None)
    actions = command.add_subparsers(dest="book_action", required=True)
    replay = actions.add_parser("replay", help="replay a JSON bundle and print a JSON summary")
    replay.add_argument("--input", required=True, help="the replay bundle, or - for stdin")
    replay.add_argument(
        "--records", action="store_true", help="also print every plan, guard and fill record"
    )
    command.set_defaults(handler=run, standalone=False)
    return command


def run(arguments: argparse.Namespace) -> int:
    """Exit 2 with a coded refusal on stderr."""
    standalone = getattr(arguments, "standalone", False) and arguments.state_dir is None
    if not standalone:
        problem = _module_problem(arguments.state_dir)
        if problem is not None:
            print(f"trading_module_disabled: {problem}", file=sys.stderr)
            return 2
    try:
        summary = replay_bundle(_read(arguments.input), records=arguments.records)
    except (ValueError, TypeError, ArithmeticError, KeyError, OSError) as error:
        detail = f"no entry for {error}" if isinstance(error, KeyError) else error
        print(f"book_replay_invalid: {detail}", file=sys.stderr)
        return 2
    json.dump(summary, sys.stdout, indent=2, sort_keys=True, allow_nan=False)
    sys.stdout.write("\n")
    return 0


def _module_problem(state_dir: Path | None) -> str | None:
    try:
        from tessera_control.trading_plugins import configure_for_state, trading_enabled
    except ImportError:
        return "tessera-control is not installed"
    state = state_dir or Path(os.environ.get("TESSERA_STATE_DIR", "."))
    try:
        configure_for_state(state, audit_skips=False)
    except Exception as failure:  # noqa: BLE001 - an unreadable instance has nothing enabled
        return f"the instance state could not be read ({type(failure).__name__})"
    if not trading_enabled():
        return "the trading module is not enabled on this instance"
    return None


def _read(source: str) -> Any:
    text = sys.stdin.read() if source == "-" else Path(source).read_text("utf-8")

    def refuse(token: str):
        raise ReplayInputError(f"{token} is not a number")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ReplayInputError("a JSON object repeats a key")
        return found

    return json.loads(text, parse_constant=refuse, object_pairs_hook=unique)


def _object(value: Any, name: str, known: set[str], required: set[str] = frozenset()) -> dict:
    if not isinstance(value, Mapping):
        raise ReplayInputError(f"{name} must be an object")
    if unknown := sorted(set(value) - known):
        raise ReplayInputError(f"{name} has an unknown field {unknown[0]!r}")
    if missing := sorted(required - set(value)):
        raise ReplayInputError(f"{name} needs {missing[0]!r}")
    return dict(value)


def _make(cls: type, value: Any, name: str) -> Any:
    fields = dataclasses.fields(cls)
    required = {
        f.name
        for f in fields
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
    }
    return cls(**_object(value, name, {f.name for f in fields}, required))


def _with_schedule(value: Any, name: str) -> Any:
    """``wind_down`` is a list of fractions in the bundle."""
    from .guard import WindDownSchedule

    if not isinstance(value, Mapping) or value.get("wind_down") is None:
        return value
    if not isinstance(value["wind_down"], list):
        raise ReplayInputError(f"{name}.wind_down must be a list of fractions")
    return {**value, "wind_down": WindDownSchedule(tuple(value["wind_down"]))}


def _planner_config(value: Any) -> Any:
    from .legs import LegNames
    from .planner import PlannerConfig
    from .rank_buffer import RankBufferConfig

    if isinstance(value, Mapping):
        value = dict(value)
        if "rank_buffer" in value:
            value["rank_buffer"] = _make(RankBufferConfig, value["rank_buffer"], "rank_buffer")
        if "leg_names" in value:
            value["leg_names"] = _make(LegNames, value["leg_names"], "leg_names")
    return _make(PlannerConfig, value, "config")


def _envelope(value: Any) -> Any:
    from .envelope import EnvelopeConfig, LowOverlapRule

    if value is None:
        return None
    value = _with_schedule(value, "envelope")
    if isinstance(value, Mapping) and value.get("low_overlap") is not None:
        rule = _make(LowOverlapRule, value["low_overlap"], "envelope.low_overlap")
        value = {**value, "low_overlap": rule}
    return _make(EnvelopeConfig, value, "envelope")


def _period(value: Any, index: int) -> Any:
    from .plan_vs_actual import ReplayPeriod
    from .planner import MarketInputs

    name = f"periods[{index}]"
    own = {"period", "prices", "forecasts", "delisted"}
    market = {f.name for f in dataclasses.fields(MarketInputs)} - {"returns", "delisted"}
    fields = _object(value, name, own | market, {"period", "prices", "dollar_volume"})
    forecasts = fields.get("forecasts")
    if forecasts is not None and not isinstance(forecasts, (dict, list)):
        raise ReplayInputError(f"{name}.forecasts must be an object or a list of records")
    if isinstance(forecasts, list) and not all(
        isinstance(r, dict) and isinstance(r.get("instrument"), str) for r in forecasts
    ):
        raise ReplayInputError(f"{name}.forecasts has a record without an instrument")
    return ReplayPeriod(
        market=MarketInputs(**{k: v for k, v in fields.items() if k in market}),
        **{k: v for k, v in fields.items() if k in own},
    )


def replay_bundle(bundle: Any, *, records: bool = False) -> dict[str, Any]:
    """The summary of one bundle. The same bundle always gives the same summary."""
    from ._canon import digest, plain
    from .constraints import BookLimits
    from .cost import break_even_cost
    from .do_nothing import benchmark_weights, compare_to_floor, run_do_nothing
    from .guard import GuardLimits
    from .legs import leg_series
    from .plan_vs_actual import market_periods, replay_book, replay_guard_cost, verify_chain

    known = {"format", "label", "config", "limits", "guard", "envelope", "periods"}
    top = _object(bundle, "the bundle", known, {"format", "config", "periods"})
    if top["format"] != INPUT_FORMAT:
        raise ReplayInputError(f"format must be {INPUT_FORMAT}")
    if not isinstance(top["periods"], list) or not top["periods"]:
        raise ReplayInputError("periods must be a non-empty list")
    try:
        config = _planner_config(top["config"])
        limits = _make(BookLimits, top.get("limits") or {}, "limits")
        envelope = _envelope(top.get("envelope"))
        periods = [_period(value, index) for index, value in enumerate(top["periods"])]
        guard_cost = None
        if top.get("guard") is None:
            result = replay_book(periods, config, limits, envelope=envelope)
        else:
            guard = _make(GuardLimits, _with_schedule(top["guard"], "guard"), "guard")
            guard_cost, result, _ = replay_guard_cost(
                periods, config, limits, guard, envelope=envelope
            )
        first = periods[0]
        priced = {
            s: volume
            for s, volume in first.market.dollar_volume.items()
            if s in first.prices and s not in first.market.halted
        }
        floor = run_do_nothing(
            benchmark_weights(priced),
            market_periods(periods),
            cost_bps_per_side=config.cost_bps_per_side,
            convention=config.convention,
        )
    except (TypeError, AttributeError) as error:
        raise ReplayInputError(f"a field has the wrong type: {error}") from None
    series = {
        "gross_return": result.gross_returns,
        "net_return": result.net_returns,
        "turnover": result.turnover,
        **leg_series(result.legs),
    }
    if result.max_participation is not None:
        series["max_participation"] = result.max_participation
    decisions = [
        {
            "period": record.period,
            "decisions": record.plan.decisions if record.plan else None,
            "fallback_reason": record.plan.fallback_reason if record.plan else None,
            "plan_digest": record.plan.plan_digest if record.plan else None,
            "interventions": [i.reason for i in record.guard_output.interventions]
            if record.guard_output
            else [],
        }
        for record in result.records
    ]
    summary = {
        "format": OUTPUT_FORMAT,
        "label": top.get("label"),
        "fills": "simulated",
        "input_digest": digest(bundle),
        "periods": decisions,
        "series": series,
        "metrics": result.metrics,
        "break_even": break_even_cost(result.gross_returns, result.turnover, config.convention),
        "do_nothing": {"net_return": floor.net_returns, "metrics": floor.metrics},
        "against_do_nothing": compare_to_floor(result.net_returns, floor.net_returns),
        "guard_cost": guard_cost,
        "share_by_holding_sessions": result.book.share_by_holding_sessions(),
        "chain": {
            "head": result.records[-1].record_digest,
            "length": len(result.records),
            "verified": verify_chain(result.records),
        },
    }
    if records:
        summary["records"] = [record.to_dict() for record in result.records]
    return plain(summary)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers(dest="trading_command", required=True)
    add_parser(subcommands).set_defaults(standalone=True)
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
