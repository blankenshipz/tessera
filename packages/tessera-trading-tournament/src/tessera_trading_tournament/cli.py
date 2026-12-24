"""``tessera trading tournament season|commit|score|status``.

``add_parser(subcommands)`` adds ``tournament`` to the ``tessera trading`` group through the
``tessera.trading.cli`` entry point. The command runs on the control host against
``--state-dir`` (the operator's state directory, whose research-data config names the data root)
and refuses unless the trading module is enabled in that instance's database. It has no paper
order or live command. Exit 2 with the coded refusal on stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from tessera_trading_tournament.commitments import (
    FORMATS,
    ROWS_FORMAT,
    ForecastFormat,
    commit_forecast,
)
from tessera_trading_tournament.daily_scores import score_day
from tessera_trading_tournament.eligibility import assess_eligibility
from tessera_trading_tournament.freeze import record_daily_update, register_contestant
from tessera_trading_tournament.gate_card import GateCard
from tessera_trading_tournament.records import TournamentRefused, labelled, sha256_hex
from tessera_trading_tournament.season_ledger import SeasonLedger
from tessera_trading_tournament.void_days import DataCheck, record_void_day


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "tournament", help="forward paper season record (descriptive; decides nothing)"
    )
    command.add_argument("--state-dir", type=Path, default=None)
    actions = command.add_subparsers(dest="tournament_action", required=True)

    season = actions.add_parser("season", help="register, start and maintain a season")
    steps = season.add_subparsers(dest="season_action", required=True)
    register = steps.add_parser("register", help="pin the card, universe and schedule")
    register.add_argument("season_id")
    register.add_argument("--card", type=Path, required=True)
    register.add_argument("--universe", type=Path, required=True, help="JSON list of names")
    register.add_argument("--schedule", type=Path, required=True)
    register.add_argument(
        "--forecast-format",
        choices=FORMATS,
        default=ROWS_FORMAT,
        help="the season's forecast and outcome files, pinned here for commit and score",
    )
    register.add_argument("--forecast-target", help="the target scored; not used with rows")
    register.add_argument(
        "--forecast-horizon", type=int, help="the horizon scored, in sessions; not used with rows"
    )
    start = steps.add_parser("start", help="start under the pinned card")
    start.add_argument("season_id")
    start.add_argument("--card", type=Path, required=True)
    contestant = steps.add_parser("contestant", help="add a contestant by its settings")
    contestant.add_argument("season_id")
    contestant.add_argument("--label", required=True)
    contestant.add_argument("--settings", type=Path, required=True)
    contestant.add_argument("--kind", choices=("frozen", "adaptive"), default="frozen")
    contestant.add_argument("--initial-state-digest")
    update = steps.add_parser("update", help="fingerprint an adaptive contestant's daily update")
    update.add_argument("season_id")
    update.add_argument("--contestant", required=True)
    update.add_argument("--date", required=True)
    update.add_argument("--state-before", required=True)
    update.add_argument("--state-after", required=True)
    update.add_argument("--input-digest", required=True)
    void = steps.add_parser("void", help="void a day on its data checks, before it is scored")
    void.add_argument("season_id")
    void.add_argument("--date", required=True)
    void.add_argument("--checks", type=Path, required=True)

    commit = actions.add_parser("commit", help="commit a forecast file before the cutoff")
    commit.add_argument("season_id")
    commit.add_argument("--contestant", required=True)
    commit.add_argument("--date", required=True)
    commit.add_argument("--file", type=Path, required=True)
    commit.add_argument(
        "--universe", type=Path, required=True, help="JSON list of names; must be the pinned one"
    )

    score = actions.add_parser("score", help="score a day's entries against its outcomes")
    score.add_argument("season_id")
    score.add_argument("--date", required=True)
    score.add_argument("--outcomes", type=Path, help="record this file first, once")

    status = actions.add_parser("status", help="verify the chain and report eligibility")
    status.add_argument("season_id")
    status.add_argument(
        "--expected-head",
        type=Path,
        help="JSON with the seq and entry_hash of an earlier head, to detect a cut-off ledger",
    )
    command.set_defaults(handler=run)
    return command


def data_root(state_dir: Path) -> Path:
    """The instance's data root, when the trading module is enabled there."""
    from tessera_control.store import Conflict
    from tessera_control.trading_plugins import (
        configure_for_state,
        open_research_data,
        trading_enabled,
    )

    configure_for_state(state_dir)
    if not trading_enabled():
        raise TournamentRefused(
            "trading_module_disabled", "the trading module is not enabled on this instance"
        )
    try:
        return Path(open_research_data(state_dir).data_config().data_root)
    except Conflict as error:
        raise TournamentRefused("data_not_configured", str(error)) from None


def _bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise TournamentRefused("file_unreadable", f"{path}: {error.strerror}") from None


def _json(path: Path, expected: type) -> Any:
    content = _bytes(path)  # outside the try: its refusal is a ValueError too
    try:
        value = json.loads(content)
    except ValueError:
        raise TournamentRefused("file_invalid", f"{path} is not JSON") from None
    if not isinstance(value, expected):
        raise TournamentRefused("file_invalid", f"{path} must hold a JSON {expected.__name__}")
    return value


def _checks(path: Path) -> list[DataCheck]:
    try:
        return [DataCheck(**item) for item in _json(path, list)]
    except TypeError:
        raise TournamentRefused(
            "file_invalid", "each check has exactly name, passed, affects_all and detail"
        ) from None


def _season(arguments: argparse.Namespace, root: Path) -> dict[str, Any]:
    action, season_id = arguments.season_action, arguments.season_id
    if action == "register":
        card = GateCard.from_mapping(_json(arguments.card, dict))
        universe = _json(arguments.universe, list)
        schedule = _json(arguments.schedule, list)
        season_format = ForecastFormat(
            arguments.forecast_format, arguments.forecast_target, arguments.forecast_horizon
        )
        with SeasonLedger.create(
            root,
            season_id,
            gate_card=card,
            universe=universe,
            schedule=schedule,
            forecast_format=season_format,
        ) as ledger:
            return ledger.summary()
    with SeasonLedger.open(root, season_id) as ledger:
        if action == "start":
            return ledger.start(GateCard.from_mapping(_json(arguments.card, dict)))
        if action == "contestant":
            return register_contestant(
                ledger,
                arguments.label,
                _json(arguments.settings, dict),
                kind=arguments.kind,
                initial_state_digest=arguments.initial_state_digest,
            )
        if action == "update":
            return record_daily_update(
                ledger,
                arguments.contestant,
                arguments.date,
                state_before=arguments.state_before,
                state_after=arguments.state_after,
                update_input_digest=arguments.input_digest,
            )
        return record_void_day(ledger, arguments.date, _checks(arguments.checks))


def _record_outcome(ledger: SeasonLedger, trading_date: str, content: bytes) -> None:
    """Record the outcomes unless these exact bytes already are, so a retry goes on to score."""
    recorded = ledger.rows("outcomes", trading_date=trading_date)
    if not recorded or recorded[0]["sha256"] != sha256_hex(content):
        ledger.add_outcome(trading_date, content)


def _run(arguments: argparse.Namespace) -> dict[str, Any]:
    root = data_root(arguments.state_dir or Path(os.environ.get("TESSERA_STATE_DIR", ".")))
    action = arguments.tournament_action
    if action == "season":
        return _season(arguments, root)
    with SeasonLedger.open(root, arguments.season_id) as ledger:
        if action == "commit":
            return commit_forecast(
                ledger,
                arguments.contestant,
                arguments.date,
                _bytes(arguments.file),
                universe=_json(arguments.universe, list),
            )
        if action == "score":
            if arguments.outcomes is not None:
                _record_outcome(ledger, arguments.date, _bytes(arguments.outcomes))
            return score_day(ledger, arguments.date)
        head = arguments.expected_head
        chain = ledger.verify_chain(None if head is None else _json(head, dict))
        contestants = [row["contestant_id"] for row in ledger.rows("contestants")]
        return labelled(
            {
                "season": ledger.summary(),
                "chain": chain,
                "eligibility": [assess_eligibility(ledger, ident) for ident in contestants],
            }
        )


def run(arguments: argparse.Namespace) -> int:
    try:
        result = _run(arguments)
    except TournamentRefused as error:
        print(str(error), file=sys.stderr)
        return 2
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
