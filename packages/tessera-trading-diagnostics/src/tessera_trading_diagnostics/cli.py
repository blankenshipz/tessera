"""``tessera trading diagnostics prereg|timing|persistence``.

Mounted by core through the ``tessera.trading.cli`` entry point. Like every Trading command it
refuses with ``trading_module_disabled`` unless the trading module is enabled on the instance at
``--state-dir`` (default ``$TESSERA_STATE_DIR`` or ``.``).

* ``prereg`` checks a pre-registration file and prints its digest, to record before a run. It runs
  no study;
* ``timing`` (R3) validates the timing metrics on the pre-registered grid and prints the report,
  each cell's metrics beside their floors, and the survivors;
* ``persistence`` (R4) judges the learned objectives against the plain and the smoothed control
  and prints the report with the cut rules' results.

A study needs the digest recorded before the run, and every setting the pre-registration does not
pin is a required option, so there is no silent default. The book is the card's
(``smoothing_control.card_book``) with no extra limits. The output is deterministic JSON, labelled
synthetic. It is printed, and with ``--out`` also written to a new file. No instance state is
written, and nothing reads a study's output back to decide anything.

A refused input exits 2 with ``code: detail`` on stderr; a missing option exits 2 with the usage.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from tessera_trading_book import BookLimits, PlannerConfig
from tessera_trading_panel import PanelRefused

from .persistence import ModelSetup
from .prereg import EVIDENCE, PREREG_FORMAT, DiagnosticsRefused, Prereg, load_prereg
from .smoothing_control import card_book, run_smoothing_control
from .timing_validation import export_survivors, floor_scorecard, validate_timing

TIMING_RUN_FORMAT = "tessera-trading-diagnostics-timing-run-v1"
PERSISTENCE_RUN_FORMAT = "tessera-trading-diagnostics-persistence-run-v1"
LIMITS = BookLimits()  # none beyond the card's book; every report records them


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser("diagnostics", help="synthetic timing diagnostics (trading)")
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    actions = command.add_subparsers(dest="diagnostics_action", required=True)
    prereg = actions.add_parser("prereg", help="check a pre-registration and print its digest")
    prereg.add_argument("file", type=Path)
    prereg.add_argument("--expected-digest", help="refuse the file unless it has this digest")
    prereg.set_defaults(handler=run, action=_prereg)

    timing = actions.add_parser("timing", help="validate the timing metrics (synthetic)")
    study_options(timing)
    timing.add_argument(
        "--floor-seeds",
        type=int,
        nargs="+",
        required=True,
        metavar="SEED",
        help="the seeds of the random rankings the IC metrics are set beside",
    )
    timing.add_argument(
        "--cost-grid-bps",
        type=float,
        nargs="+",
        metavar="BPS",
        help="also report each cell's book at these costs, bps per side, and its break-even cost",
    )
    timing.set_defaults(handler=run, action=_timing)

    persistence = actions.add_parser(
        "persistence", help="judge the persistence-aware objective by its cut rules (synthetic)"
    )
    persistence_options(persistence)
    persistence.set_defaults(handler=run, action=_persistence)
    return command


def study_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prereg", type=Path, required=True, help="the pre-registration file")
    parser.add_argument(
        "--expected-digest", required=True, help="the digest recorded before the run"
    )
    parser.add_argument(
        "--cost-bps", type=float, required=True, help="the book's quoted cost, bps per side"
    )
    parser.add_argument("--out", type=Path, help="also write the output to this new file")


def persistence_options(parser: argparse.ArgumentParser) -> None:
    """The options of ``persistence``, which a workload stage of the same study shares."""
    study_options(parser)
    parser.add_argument(
        "--train-sessions", type=int, required=True, help="sessions before the first scored one"
    )
    parser.add_argument(
        "--ridge-penalty", type=float, required=True, help="the same for every objective"
    )


def _require_trading(state_dir: Path | None) -> None:
    from tessera_control.trading_plugins import configure_for_state, trading_enabled

    state = Path(state_dir or os.environ.get("TESSERA_STATE_DIR", "."))
    configure_for_state(state, audit_skips=False)  # read-only: no activation-skip audit row
    if not trading_enabled():
        raise SystemExit(
            "trading_module_disabled: diagnostics commands run only where the trading module is "
            "enabled, and it is not enabled on this instance"
        )


def _prereg(arguments: argparse.Namespace) -> dict[str, Any]:
    prereg = load_prereg(arguments.file, expected_digest=arguments.expected_digest)
    return {
        "format": PREREG_FORMAT,
        "evidence": EVIDENCE,
        "digest": prereg.digest,
        "cells": len(prereg.cells),
    }


def study_inputs(arguments: argparse.Namespace) -> tuple[Prereg, PlannerConfig]:
    """Everything a study can be refused for before it runs."""
    prereg = load_prereg(arguments.prereg, expected_digest=arguments.expected_digest)
    try:
        config = card_book(arguments.cost_bps)
    except ValueError as error:
        raise DiagnosticsRefused("cost_invalid", str(error)) from None
    if config.cost_bps_per_side > 10_000:
        raise DiagnosticsRefused("cost_invalid", "a cost above 10000 bps exceeds the trade")
    if arguments.out is not None:
        if os.path.lexists(arguments.out):
            raise DiagnosticsRefused("out_exists", "--out never overwrites a file")
        if not arguments.out.parent.is_dir():
            raise DiagnosticsRefused("out_invalid", "the directory of --out does not exist")
    return prereg, config


def _timing(arguments: argparse.Namespace) -> dict[str, Any]:
    prereg, config = study_inputs(arguments)
    options = {"config": config, "limits": LIMITS}
    # The floors come first: bad seeds are then refused in the first cell, not after the grid.
    floors = [
        floor_scorecard(
            prereg,
            cell,
            floor_seeds=arguments.floor_seeds,
            cost_grid_bps=arguments.cost_grid_bps,
            **options,
        )
        for cell in prereg.cells
    ]
    report = validate_timing(prereg, expected_digest=arguments.expected_digest, **options)
    return {
        "format": TIMING_RUN_FORMAT,
        "evidence": EVIDENCE,
        "diagnostic_only": True,
        "report": report.to_mapping(),
        "report_digest": report.digest,
        "floors": floors,
        "survivors": export_survivors(report),
    }


def _persistence(arguments: argparse.Namespace) -> dict[str, Any]:
    prereg, config = study_inputs(arguments)
    report = run_smoothing_control(
        prereg,
        expected_digest=arguments.expected_digest,
        setup=ModelSetup(arguments.train_sessions, arguments.ridge_penalty),
        cost_bps_per_side=config.cost_bps_per_side,
        limits=LIMITS,
    )
    return {
        "format": PERSISTENCE_RUN_FORMAT,
        "evidence": EVIDENCE,
        "diagnostic_only": True,
        "report": report.to_mapping(),
        "report_digest": report.digest,
    }


def _write_new(path: Path, text: str) -> None:
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        raise DiagnosticsRefused("out_exists", "--out never overwrites a file") from None
    except OSError as error:
        raise DiagnosticsRefused("out_invalid", type(error).__name__) from None


def run(arguments: argparse.Namespace) -> int:
    """Exit 0 with JSON on stdout, or 2 with the coded refusal on stderr."""
    _require_trading(arguments.state_dir)
    return run_action(arguments)


def run_action(arguments: argparse.Namespace) -> int:
    """``run`` without asking for an instance, for a workload stage, which has none."""
    try:
        result = arguments.action(arguments)
        text = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
        sys.stdout.write(text)  # first, so that a failed write does not lose the run
        if getattr(arguments, "out", None) is not None:
            _write_new(arguments.out, text)
    except (DiagnosticsRefused, PanelRefused) as error:
        print(str(error), file=sys.stderr)
        return 2
    except OSError as error:
        print(f"file_unreadable: {type(error).__name__}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
