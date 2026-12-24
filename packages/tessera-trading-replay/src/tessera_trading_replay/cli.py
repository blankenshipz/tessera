"""``tessera trading replay``: work with a replay ledger from the command line.

``add_parser(subcommands)`` is exposed through the ``tessera.trading.cli`` entry point, which core
mounts under ``tessera trading``. ``python -m tessera_trading_replay.cli replay ...`` runs the same
tree.

Mounted, every command refuses (``trading_module_disabled``) unless the Trading module is enabled
on the instance at ``--state-dir``. The standalone form skips that check when no ``--state-dir`` is
given. Either way a ledger labelled ``real`` needs an instance whose locked plan is the one the
ledger names. Runs themselves need a contestant's Python callables, so they are started through
``schedule.run_replay``. Nothing here uses the network.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tessera_trading_replay.calibrate import CalibrationSettings, calibrate
from tessera_trading_replay.card_inputs import card_inputs
from tessera_trading_replay.ledger import ReplayLedger
from tessera_trading_replay.records import (
    DATA_LABELS,
    ReplayRefused,
    check_fields,
    digest_of,
    labelled,
    parse_json,
)
from tessera_trading_replay.rules import evaluate, pin, rule_from_mapping
from tessera_trading_replay.schedule import planned_days, schedule_digest

_PAIR = ("candidate_run", "comparator_run")


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser("replay", help="walk-forward replay gate (trading)")
    command.add_argument("--state-dir", type=Path, default=None)
    actions = command.add_subparsers(dest="replay_action", required=True)

    def action(name: str, text: str, *, ledger: bool = True, source: bool = True):
        parser = actions.add_parser(name, help=text)
        if ledger:
            parser.add_argument("--ledger", type=Path, required=True)
            parser.add_argument("--expected-head", default=None)
        if source:
            parser.add_argument("--input", required=True, help="a JSON file, or - for stdin")
        return parser

    schedule = action("schedule", "check a schedule and print its event order", ledger=False)
    schedule.add_argument("--data-label", choices=DATA_LABELS, required=True)
    opened = actions.add_parser("open", help="create a ledger")
    opened.add_argument("--ledger", type=Path, required=True)
    opened.add_argument("--data-label", choices=DATA_LABELS, required=True)
    action("pin", "pin a rule and its margins before the first run")
    action("rules", "apply a pinned rule to two finished runs")
    action("calibrate", "measure the monitor figures on two finished runs")
    action("card-inputs", "calibrate and export the season gate card's fields")
    action("ledger-verify", "check a ledger's chain and event order", source=False)
    attempts = action("attempts", "export the attempts as a trial_count", source=False)
    for name in ("--name", "--rule-id", "--stage-key"):
        attempts.add_argument(name, required=True)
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
        output = _ACTIONS[arguments.replay_action](arguments)
    except ReplayRefused as refused:
        print(str(refused), file=sys.stderr)
        return 2
    except OSError as error:
        print(f"replay_io_failed: {type(error).__name__}", file=sys.stderr)
        return 2
    json.dump(output, sys.stdout, indent=2, sort_keys=True, allow_nan=False)
    sys.stdout.write("\n")
    return 0


def _state(state_dir: Path | None) -> Path:
    return state_dir or Path(os.environ.get("TESSERA_STATE_DIR", "."))


def _module_problem(state_dir: Path | None) -> str | None:
    try:
        from tessera_control.trading_plugins import configure_for_state, trading_enabled
    except ImportError:
        return "tessera-control is not installed"
    try:
        configure_for_state(_state(state_dir), audit_skips=False)
    except Exception as failure:  # noqa: BLE001 - an unreadable instance has nothing enabled
        return f"the instance state could not be read ({type(failure).__name__})"
    if not trading_enabled():
        return "the trading module is not enabled on this instance"
    return None


def _locked_plan_digest(arguments: argparse.Namespace) -> str:
    """The digest of the instance's locked plan extension; refused when there is none."""
    if arguments.state_dir is None and getattr(arguments, "standalone", False):
        raise ReplayRefused("locked_plan_required", "real data needs --state-dir and a locked plan")
    try:
        from tessera_control.trading_plugins import locked_plan_extension, open_research_data

        store = open_research_data(_state(arguments.state_dir))
        extension = locked_plan_extension(store.database_path)
    except Exception as failure:  # noqa: BLE001 - an unreadable plan is not a locked plan
        raise ReplayRefused(
            "locked_plan_required", f"the locked plan could not be read ({type(failure).__name__})"
        ) from None
    if not extension or extension.get("status") != "LOCKED":
        raise ReplayRefused("locked_plan_required", "the instance names no locked trading plan")
    return digest_of(extension)


def _read(source: str) -> Any:
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text("utf-8")
    except UnicodeDecodeError:
        raise ReplayRefused("invalid_json", "the input is not UTF-8") from None
    return parse_json(text)


def _ledger(arguments: argparse.Namespace) -> ReplayLedger:
    ledger = ReplayLedger.open(arguments.ledger, expected_head=arguments.expected_head)
    if ledger.data_label == "real" and _locked_plan_digest(arguments) != ledger.locked_plan_digest:
        raise ReplayRefused(
            "locked_plan_mismatch", "the ledger was opened under a different locked plan"
        )
    return ledger


def _schedule(arguments: argparse.Namespace) -> dict[str, Any]:
    raw = check_fields(_read(arguments.input), "the input", ("steps",))
    if not isinstance(raw["steps"], list):
        raise ReplayRefused("schedule_invalid", "steps must be a list")
    return labelled(
        {
            "order": ["predict", "mature", "score", "update"],
            "schedule_digest": schedule_digest(raw["steps"]),
            "days": planned_days(raw["steps"]),
        },
        arguments.data_label,
    )


def _open(arguments: argparse.Namespace) -> dict[str, Any]:
    real = arguments.data_label == "real"
    ledger = ReplayLedger.create(
        arguments.ledger,
        data_label=arguments.data_label,
        locked_plan_digest=_locked_plan_digest(arguments) if real else None,
    )
    return labelled(ledger.summary(), ledger.data_label)


def _pin(arguments: argparse.Namespace) -> dict[str, Any]:
    rule = rule_from_mapping(_read(arguments.input))
    ledger = _ledger(arguments)
    return labelled(
        {"rule_digest": pin(ledger, rule), "ledger_head": ledger.head}, ledger.data_label
    )


def _rules(arguments: argparse.Namespace) -> dict[str, Any]:
    raw = check_fields(
        _read(arguments.input), "the input", ("rule", *_PAIR), ("shift_benchmark_verdict",)
    )
    rule = rule_from_mapping(raw.pop("rule"))
    return evaluate(_ledger(arguments), rule, **raw)


def _calibration(arguments: argparse.Namespace, raw: Mapping[str, Any]) -> dict[str, Any]:
    fields = check_fields(raw, "the calibration", ("settings", "metric", *_PAIR))
    settings = CalibrationSettings.from_mapping(fields.pop("settings"))
    return calibrate(_ledger(arguments), settings, **fields)


def _calibrate(arguments: argparse.Namespace) -> dict[str, Any]:
    return _calibration(arguments, _read(arguments.input))


def _card_inputs(arguments: argparse.Namespace) -> dict[str, Any]:
    raw = check_fields(_read(arguments.input), "the input", ("calibration", "card"))
    return card_inputs(_calibration(arguments, raw["calibration"]), raw["card"])


def _verify(arguments: argparse.Namespace) -> dict[str, Any]:
    ledger = _ledger(arguments)
    return labelled({"verified": True, **ledger.summary()}, ledger.data_label)


def _attempts(arguments: argparse.Namespace) -> dict[str, Any]:
    return _ledger(arguments).trial_declaration(
        arguments.name, arguments.rule_id, arguments.stage_key
    )


_ACTIONS = {
    "schedule": _schedule,
    "open": _open,
    "pin": _pin,
    "rules": _rules,
    "calibrate": _calibrate,
    "card-inputs": _card_inputs,
    "ledger-verify": _verify,
    "attempts": _attempts,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers(dest="trading_command", required=True)
    add_parser(subcommands).set_defaults(standalone=True)
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
