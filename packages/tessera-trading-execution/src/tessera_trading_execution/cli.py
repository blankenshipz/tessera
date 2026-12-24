"""``tessera trading execution replay``: run a JSON scenario through the simulated broker.

``add_parser(subcommands)`` is exposed through the ``tessera.trading.cli`` entry point, which core
mounts under ``tessera trading``. ``python -m tessera_trading_execution.cli execution ...`` runs
the same tree.

Mounted, ``replay`` always refuses (``trading_module_disabled``) unless the Trading module is
enabled on the instance at ``--state-dir``. Only the standalone form skips that check, since a
replay reads one file and no instance data; given a ``--state-dir`` it checks too. Nothing here
uses the network, sends an order or writes a file.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from importlib.resources import files
from pathlib import Path
from typing import Any

from ._common import GENESIS, ExecutionRefused, digest, invalid, plain, text, timestamp
from .broker import PaperBroker, run_events
from .modes import require_simulated_mode
from .orders import OrderIntent
from .risk import RiskLimits
from .simulator import MarketBar, Session, SessionCalendar, SimulatorConfig, SymbolProfile

INPUT_FORMAT = "tessera-trading-execution-scenario-v1"
OUTPUT_FORMAT = "tessera-trading-execution-replay-v1"
_OPTIONAL = {"label", "settlement_days", "limits", "cancels", "end"}
_REQUIRED = {
    "format",
    "mode",
    "starting_cash",
    "config",
    "sessions",
    "symbols",
    "bars",
    "orders",
}


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser("execution", help="simulated paper execution (trading)")
    command.add_argument("--state-dir", type=Path, default=None)
    actions = command.add_subparsers(dest="execution_action", required=True)
    replay = actions.add_parser(
        "replay", help="replay a JSON scenario and print reports and a reconciliation"
    )
    source = replay.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", help="the scenario file, or - for stdin")
    source.add_argument(
        "--example", action="store_true", help="replay the packaged synthetic scenario"
    )
    replay.add_argument(
        "--verify",
        action="store_true",
        help="run twice, check every invariant and exit 1 if one fails",
    )
    replay.add_argument(
        "--expected-head", help="with --verify: the report chain head an earlier run printed"
    )
    actions.add_parser("example", help="print the packaged synthetic scenario")
    command.set_defaults(handler=run, standalone=False)
    return command


def run(arguments: argparse.Namespace) -> int:
    """Exit 1 when verification fails, 2 with a coded refusal on stderr."""
    if arguments.execution_action == "example":
        sys.stdout.write(example_text())
        return 0
    standalone = getattr(arguments, "standalone", False) and arguments.state_dir is None
    if not standalone:
        problem = _module_problem(arguments.state_dir)
        if problem is not None:
            print(f"trading_module_disabled: {problem}", file=sys.stderr)
            return 2
    try:
        if arguments.expected_head is not None and not arguments.verify:
            raise invalid("--expected-head goes with --verify")
        scenario = parse(example_text() if arguments.example else _read(arguments.input))
        result = replay_scenario(scenario)
        if arguments.verify:
            checks = [
                *result["verification"]["checks"],
                _check(
                    "deterministic", replay_scenario(scenario) == result, "a second run is equal"
                ),
            ]
            if arguments.expected_head is not None:
                same = arguments.expected_head == result["chain"]["head"]
                checks.append(_check("expected_head", same, "the chain head is the expected one"))
            passed = all(check["passed"] for check in checks)
            result["verification"] = {"passed": passed, "checks": checks}
    except ExecutionRefused as error:
        print(f"{error.code}: {error.detail}", file=sys.stderr)
        return 2
    except ArithmeticError:
        print("input_invalid: a number is out of range", file=sys.stderr)
        return 2
    except (OSError, ValueError, RecursionError) as error:
        print(f"input_invalid: {error}", file=sys.stderr)
        return 2
    json.dump(result, sys.stdout, indent=2, sort_keys=True, allow_nan=False)
    sys.stdout.write("\n")
    if arguments.verify and not result["verification"]["passed"]:
        failed = [c["name"] for c in result["verification"]["checks"] if not c["passed"]]
        print(f"verification_failed: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


def example_text() -> str:
    return files(__package__).joinpath("example_scenario.json").read_text("utf-8")


def parse(content: str) -> dict[str, Any]:
    """JSON with exact decimals, and no NaN, infinities or repeated keys."""

    def refuse(token: str):
        raise invalid(f"{token} is not a number")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise invalid("a JSON object repeats a key")
        return found

    def exact(token: str) -> Decimal:
        try:
            value = Decimal(token)
        except InvalidOperation:
            raise invalid("a number is out of range") from None
        # A huge exponent would expand to gigabytes of digits when written out.
        if abs(value.adjusted()) > 30:
            raise invalid("a number is out of range")
        return value

    return _object(
        json.loads(content, parse_constant=refuse, parse_float=exact, object_pairs_hook=unique),
        "the scenario",
        _REQUIRED | _OPTIONAL,
        _REQUIRED,
    )


def replay_scenario(scenario: Mapping[str, Any]) -> dict[str, Any]:
    """The whole result as plain JSON types. The mode is checked before anything else is read."""
    mode = require_simulated_mode(scenario.get("mode"))
    top = _object(scenario, "the scenario", _REQUIRED | _OPTIONAL, _REQUIRED)
    if top["format"] != INPUT_FORMAT:
        raise invalid(f"format must be {INPUT_FORMAT}")
    if top.get("label") is not None:
        text(top["label"], "label")
    broker = PaperBroker(
        starting_cash=top["starting_cash"],
        profiles=_many(SymbolProfile, top["symbols"], "symbols"),
        calendar=SessionCalendar(_many(Session, top["sessions"], "sessions")),
        config=_make(SimulatorConfig, top["config"], "config"),
        limits=_make(RiskLimits, top.get("limits", {}), "limits"),
        mode=mode,
        settlement_days=top.get("settlement_days", 1),
    )
    keys = {"idempotency_key", "timestamp"}
    cancels = [
        _object(row, f"cancels[{index}]", keys, keys)
        for index, row in enumerate(_list(top.get("cancels", []), "cancels"))
    ]
    refused = run_events(
        broker,
        orders=_many(OrderIntent, top["orders"], "orders"),
        bars=_many(MarketBar, top["bars"], "bars"),
        cancels=[(text(row["idempotency_key"], "key"), row["timestamp"]) for row in cancels],
        end=timestamp(top["end"], "end") if "end" in top else None,
    )
    verification = broker.verify()
    return plain(
        {
            "format": OUTPUT_FORMAT,
            "label": top.get("label"),
            "mode": broker.mode,
            "fills": "simulated",
            "authorizes_live_trading": False,
            "input_digest": digest(top),
            "reports": broker.reports,
            "orders": [
                {
                    "order_id": order.order_id,
                    "idempotency_key": order.intent.idempotency_key,
                    "symbol": order.intent.symbol,
                    "side": order.intent.side,
                    "status": order.status,
                    "quantity": order.intent.quantity,
                    "accepted_quantity": order.accepted_quantity,
                    "filled_quantity": order.filled_quantity,
                    "average_price": order.average_price,
                    "reasons": order.reasons,
                }
                for order in broker.manager.orders
            ],
            "refused_requests": refused,
            "pending_cancels": broker.pending_cancels,
            "reconciliation": broker.reconcile(),
            "lots": broker.ledger.lots,
            "closed_lots": broker.ledger.closed_lots,
            "pending_settlements": broker.ledger.pending,
            "kill_switch": {"state": broker.kill_switch, "events": broker.kill_switch_events},
            "verification": {"passed": verification.passed, "checks": verification.checks},
            "chain": {
                "head": broker.reports[-1].report_digest if broker.reports else GENESIS,
                "length": len(broker.reports),
            },
        }
    )


def _check(name: str, passed: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "passed": passed, "difference": "0" if passed else "1", "detail": detail}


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


def _read(source: str) -> str:
    return sys.stdin.read() if source == "-" else Path(source).read_text("utf-8")


def _list(value: Any, name: str) -> list:
    if not isinstance(value, list):
        raise invalid(f"{name} must be a list")
    return value


def _object(value: Any, name: str, known: set[str], required: set[str]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise invalid(f"{name} must be an object")
    if unknown := sorted(set(value) - known):
        raise invalid(f"{name} has an unknown field {unknown[0]!r}")
    if missing := sorted(required - set(value)):
        raise invalid(f"{name} needs {missing[0]!r}")
    return dict(value)


def _make(cls: type, value: Any, name: str) -> Any:
    fields = dataclasses.fields(cls)
    required = {
        f.name
        for f in fields
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
    }
    return cls(**_object(value, name, {f.name for f in fields}, required))


def _many(cls: type, value: Any, name: str) -> list:
    return [_make(cls, row, f"{name}[{index}]") for index, row in enumerate(_list(value, name))]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers(dest="trading_command", required=True)
    add_parser(subcommands).set_defaults(standalone=True)
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
