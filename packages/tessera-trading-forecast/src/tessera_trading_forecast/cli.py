"""``tessera trading forecast validate|fingerprint|surprise``.

``add_parser(subcommands)`` is exposed through the ``tessera.trading.cli`` entry point, which core
mounts under ``tessera trading``. ``python -m tessera_trading_forecast.cli forecast ...`` runs the
same tree. Every command reads local files only, prints JSON on stdout, and refuses with
``trading_module_disabled`` unless the trading module is enabled for the instance at
``--state-dir``. A refused file exits 2 with ``code: detail`` on stderr.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .records import FORMAT, ForecastRecordError, read_forecast_file
from .surprise import (
    FingerprintRecord,
    SurpriseError,
    outcome_from_mapping,
    surprise_log,
)


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser("forecast", help="forecast records and surprise (trading)")
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    actions = command.add_subparsers(dest="forecast_action", required=True)
    validate = actions.add_parser("validate", help="check a forecast file and summarize it")
    validate.add_argument("file", type=Path)
    digest = actions.add_parser("fingerprint", help="the sha256 of a valid forecast file")
    digest.add_argument("file", type=Path)
    surprise = actions.add_parser(
        "surprise", help="PIT and surprise of matured outcomes against a pre-committed forecast"
    )
    surprise.add_argument("file", type=Path)
    surprise.add_argument(
        "--fingerprint", required=True, help="the sha256 recorded before the outcomes were known"
    )
    surprise.add_argument(
        "--recorded-at", required=True, help="when it was recorded, YYYY-MM-DDTHH:MM:SSZ"
    )
    surprise.add_argument(
        "--outcomes",
        type=Path,
        required=True,
        help="JSON Lines of as_of, instrument, target, horizon, value, known_at and, optionally, "
        "window_opens_at",
    )
    surprise.add_argument(
        "--max-recording-delay-seconds",
        type=_delay_seconds,
        help="refuse a record made more than this long after the as-of time; default: no bound",
    )
    surprise.add_argument("--evaluated-at", help="default: now")
    command.set_defaults(handler=run)
    return command


def _delay_seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not 0.0 <= value < math.inf:
        raise argparse.ArgumentTypeError("must be a non-negative finite number of seconds")
    return value


def _require_trading(state_dir: Path | None) -> None:
    from tessera_control.trading_plugins import configure_for_state, trading_enabled

    state = Path(state_dir or os.environ.get("TESSERA_STATE_DIR", "."))
    configure_for_state(state, audit_skips=False)  # read-only: no activation-skip audit row
    if not trading_enabled():
        raise SystemExit(
            "trading_module_disabled: forecast commands run only where the trading module is "
            "enabled, and it is not enabled on this instance"
        )


def _read_outcomes(path: Path) -> list[Any]:
    found = []
    for number, line in enumerate(path.read_text("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            raise SurpriseError("outcome_invalid", f"line {number} is not JSON") from None
        found.append(outcome_from_mapping(payload))
    return found


def _run(arguments: argparse.Namespace) -> dict[str, Any]:
    forecast = read_forecast_file(arguments.file)
    action = arguments.forecast_action
    if action == "fingerprint":
        return {"fingerprint": forecast.fingerprint}
    if action == "validate":
        summary: dict[str, Any] = {
            "valid": True,
            "format": FORMAT,
            "producer": forecast.producer,
            "as_of": forecast.as_of,
            "rows": len(forecast.rows),
            "instruments": len({row.instrument for row in forecast.rows}),
            "heads": [{"target": t, "horizon": h} for t, h in forecast.heads()],
            "output_types": sorted({row.output_type for row in forecast.rows}),
            "fingerprint": forecast.fingerprint,
        }
        if forecast.synthetic:
            summary["synthetic"] = True
        return summary
    now = arguments.evaluated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    log = surprise_log(
        forecast,
        FingerprintRecord(arguments.fingerprint, arguments.recorded_at),
        _read_outcomes(arguments.outcomes),
        evaluated_at=now,
        max_recording_delay_seconds=arguments.max_recording_delay_seconds,
    )
    return log.as_dict()


def run(arguments: argparse.Namespace) -> int:
    """Exit 0 with JSON on stdout, or 2 with the coded refusal on stderr."""
    _require_trading(arguments.state_dir)
    try:
        result = _run(arguments)
    except (ForecastRecordError, SurpriseError) as error:
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError) as error:
        print(f"file_unreadable: {type(error).__name__}", file=sys.stderr)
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
