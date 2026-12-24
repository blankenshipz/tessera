"""``tessera trading shiftbench``: pin a pre-registration, run the screen, report the verdicts.

``add_parser(subcommands)`` is exposed through the ``tessera.trading.cli`` entry point, which core
mounts under ``tessera trading``. ``python -m tessera_trading_shiftbench.cli shiftbench ...`` runs
the same tree.

Mounted, every command refuses (``trading_module_disabled``) unless the Trading module is enabled
on the instance at ``--state-dir``. The standalone form skips that check when no ``--state-dir`` is
given. Everything here is synthetic, and nothing uses the network.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tessera_trading_panel import PanelRefused
from tessera_trading_panel.synth import SYNTHETIC

from tessera_trading_shiftbench.prereg import (
    ShiftBenchRefused,
    load_pinned,
    parse_prereg,
    write_pinned,
)
from tessera_trading_shiftbench.result import (
    check_recorded,
    read_result,
    run_benchmark,
    write_result,
)
from tessera_trading_shiftbench.runlog import RunLog

NOTE = "Synthetic elimination screen. Surviving is not a pass: a survivor still owes the replay."


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "shiftbench", help="synthetic planted-shift elimination screen (trading)"
    )
    command.add_argument("--state-dir", type=Path, default=None)
    actions = command.add_subparsers(dest="shiftbench_action", required=True)

    prereg = actions.add_parser("prereg", help="pin a pre-registration, or verify a pinned one")
    source = prereg.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", help="the pre-registration as JSON, or - for stdin")
    source.add_argument("--verify", type=Path, help="a pinned file to check; writes nothing")
    prereg.add_argument("--out", type=Path, help="the new pinned file (with --input)")
    prereg.add_argument("--log", type=Path, required=True, help="made if absent (with --input)")

    scored = actions.add_parser("run", help="run the screen on synthetic panels")
    scored.add_argument("--prereg", type=Path, required=True, help="the pinned file")
    scored.add_argument("--log", type=Path, required=True)
    scored.add_argument("--out", type=Path, help="a new result file; without it, print the result")

    report = actions.add_parser("report", help="report the verdicts of a result")
    report.add_argument("--result", type=Path, required=True)
    report.add_argument("--log", type=Path, help="also check that the result is recorded here")

    for parser in (prereg, scored, report):
        parser.add_argument("--expected-head", help="the run log's head digest, kept elsewhere")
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
        output = _ACTIONS[arguments.shiftbench_action](arguments)
    except (ShiftBenchRefused, PanelRefused) as refused:
        print(str(refused), file=sys.stderr)
        return 2
    except OSError as error:
        print(f"shiftbench_io_failed: {type(error).__name__}", file=sys.stderr)
        return 2
    json.dump(output, sys.stdout, indent=2, sort_keys=True, allow_nan=False)
    sys.stdout.write("\n")
    return 0


def _module_problem(state_dir: Path | None) -> str | None:
    try:
        from tessera_control.trading_plugins import configure_for_state, trading_enabled
    except ImportError:
        return "tessera-control is not installed"
    try:
        state = state_dir or Path(os.environ.get("TESSERA_STATE_DIR", "."))
        configure_for_state(state, audit_skips=False)
    except Exception as failure:  # noqa: BLE001 - an unreadable instance has nothing enabled
        return f"the instance state could not be read ({type(failure).__name__})"
    if not trading_enabled():
        return "the trading module is not enabled on this instance"
    return None


def _check_new(path: Path, code: str) -> None:
    """Refuse an unusable output path before anything is logged or scored."""
    if os.path.lexists(path):
        raise ShiftBenchRefused(code, "an existing file is never overwritten")
    if not path.parent.is_dir():
        raise ShiftBenchRefused("out_directory_missing", "the output directory does not exist")


def _prereg(arguments: argparse.Namespace) -> dict[str, Any]:
    if arguments.verify is not None:
        if arguments.out is not None:
            raise ShiftBenchRefused("arguments_invalid", "--verify writes nothing; drop --out")
        prereg = load_pinned(arguments.verify)
        log = RunLog.open(arguments.log, expected_head=arguments.expected_head)
        if log.prereg_digest != prereg.digest:
            raise ShiftBenchRefused(
                "runlog_prereg_mismatch", "the run log does not hold this pre-registration"
            )
        return {"label": SYNTHETIC, "prereg_digest": prereg.digest, "run_log": log.summary()}
    if arguments.out is None:
        raise ShiftBenchRefused("arguments_invalid", "--input needs --out")
    if arguments.out.absolute() == arguments.log.absolute():
        raise ShiftBenchRefused("arguments_invalid", "--out and --log are the same file")
    text = sys.stdin.read() if arguments.input == "-" else Path(arguments.input).read_bytes()
    prereg = parse_prereg(text)
    _check_new(arguments.out, "prereg_exists")
    if arguments.expected_head is not None or arguments.log.exists():
        log = RunLog.open(arguments.log, expected_head=arguments.expected_head)
    else:
        log = RunLog.create(arguments.log)
    # The log first: it may refuse, and recording the same digest again changes nothing.
    log.record_prereg(prereg)
    digest = write_pinned(arguments.out, prereg)
    return {"label": SYNTHETIC, "prereg_digest": digest, "run_log": log.summary()}


def _summary(result: Mapping[str, Any], log: RunLog | None) -> dict[str, Any]:
    eliminated = result["elimination"]
    recorded = None
    if log is not None:
        recorded = {"run_id": check_recorded(result, log), **log.summary()}
    return {
        "label": SYNTHETIC,
        "note": NOTE,
        "result_digest": result["result_digest"],
        "reread_of": result["reread_of"],
        "prereg_digest": result["prereg_digest"],
        "panel_digest": result["panel_digest"],
        "later_thresholds": eliminated["later_thresholds"],
        "verdicts": {name: found["verdict"] for name, found in eliminated["verdicts"].items()},
        "checks": {name: found["checks"] for name, found in eliminated["verdicts"].items()},
        "run_log": recorded,  # null: not checked against a log
    }


def _run(arguments: argparse.Namespace) -> dict[str, Any]:
    prereg = load_pinned(arguments.prereg)
    if arguments.out is not None:
        _check_new(arguments.out, "result_exists")
    result = run_benchmark(prereg, arguments.log, expected_head=arguments.expected_head)
    if arguments.out is None:
        return result
    write_result(arguments.out, result)
    return _summary(result, RunLog.open(arguments.log))


def _report(arguments: argparse.Namespace) -> dict[str, Any]:
    if arguments.log is None and arguments.expected_head is not None:
        raise ShiftBenchRefused("arguments_invalid", "--expected-head needs --log")
    result = read_result(arguments.result)
    log = None
    if arguments.log is not None:
        log = RunLog.open(arguments.log, expected_head=arguments.expected_head)
    return _summary(result, log)


_ACTIONS = {"prereg": _prereg, "run": _run, "report": _report}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers(dest="trading_command", required=True)
    add_parser(subcommands).set_defaults(standalone=True)
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
