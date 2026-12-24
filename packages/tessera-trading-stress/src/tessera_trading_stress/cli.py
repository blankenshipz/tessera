"""``tessera trading stress run``: stress the built-in reference engine and print the record.

``add_parser(subcommands)`` is exposed through the ``tessera.trading.cli`` entry point, which core
mounts under ``tessera trading``. ``python -m tessera_trading_stress.cli stress run ...`` runs the
same tree.

However it is started, the command refuses with ``trading_module_disabled`` unless the Trading
module is enabled on the instance at ``--state-dir`` (default ``$TESSERA_STATE_DIR`` or ``.``).
Nothing here uses the network, places an order or writes a file.

A bundle with a scenario library needs ``--library-digest``, the digest noted when the library was
pinned. One inside the bundle proves nothing, since whoever edits the library can edit it too. A
bundle may also carry the ``scored_days`` its surprise days were picked from, and then the rule is
run again on them.

A JSON file cannot carry a policy, so the command runs the engine in ``reference.py`` and says so
in the record. It exercises the scenarios, the tape and the harness; it is no evidence about any
other guard. Exit codes: 0 when nothing failed, 1 when the record holds a failed run (it is still
printed), 2 when the command or its input is refused.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ._common import StressRefused, check_seed, fields, whole
from .blocks import DEFAULT_BLOCK_SESSIONS, resample_blocks
from .faults import fault_from_mapping
from .fragility import check_fragility
from .record import RESAMPLED, SYNTHETIC, canonical_bytes, digest, make_record, parse_json
from .reference import ReferenceSettings, reference_engine
from .runner import FAILED, run_fault, run_scenario, run_tape
from .scenarios import ScenarioLibrary, parse_library, verify_selection
from .tape import PRICES, returns_from_prices, tape_from_mapping

INPUT_FORMAT = "tessera-trading-stress-run-v1"
MAX_PATHS = 1000
#: Fields of a fault that say what must happen, not what is injected.
_REQUIREMENTS = ("expect_reasons", "max_sessions_to_fire")


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser("stress", help="stress and fault-injection tools (trading)")
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    pin_help = "the library's digest, kept outside the bundle; required when it has a library"
    command.add_argument("--library-digest", default=None, help=pin_help)
    actions = command.add_subparsers(dest="stress_action", required=True)
    action = actions.add_parser(
        "run", help="stress the reference engine on a JSON bundle and print the canonical record"
    )
    action.add_argument("--input", required=True, help="the bundle, or - for stdin")
    # Also accepted after the verb. SUPPRESS keeps a value given before it.
    action.add_argument(
        "--state-dir", type=Path, default=argparse.SUPPRESS, help="the instance state dir"
    )
    action.add_argument("--library-digest", default=argparse.SUPPRESS, help=pin_help)
    command.set_defaults(handler=run)
    return command


def run(arguments: argparse.Namespace) -> int:
    """Exit 2 with a coded refusal on stderr."""
    problem = _module_problem(arguments.state_dir)
    if problem is not None:
        print(f"trading_module_disabled: {problem}", file=sys.stderr)
        return 2
    try:
        source = arguments.input
        text = sys.stdin.read() if source == "-" else Path(source).read_text("utf-8")
        record = stress_bundle(parse_json(text), library_digest=arguments.library_digest)
    except (ValueError, TypeError, ArithmeticError, OSError, RecursionError) as error:
        print(f"stress_run_invalid: {error}", file=sys.stderr)
        return 2
    print(canonical_bytes(record).decode("ascii"))
    return 1 if record["payload"]["failed"] else 0


def _module_problem(state_dir: Path | None) -> str | None:
    try:
        from tessera_control.trading_plugins import configure_for_state, trading_enabled
    except ImportError:
        return "tessera-control is not installed"
    state = Path(state_dir or os.environ.get("TESSERA_STATE_DIR", "."))
    if not state.is_dir():
        return "there is no instance at the state directory"
    try:
        configure_for_state(state, audit_skips=False)
    except Exception as failure:  # noqa: BLE001 - an unreadable instance has nothing enabled
        return f"the instance state could not be read ({type(failure).__name__})"
    if not trading_enabled():
        return "the trading module is not enabled on this instance"
    return None


def stress_bundle(bundle: Any, *, library_digest: str | None = None) -> dict[str, Any]:
    """The record of one bundle. The same bundle always gives the same bytes.

    Required: ``format``, ``seed`` and ``tape``. Then any of ``library``, ``resample`` (``paths``,
    ``length``, ``block_sessions``), ``faults``, ``settings`` of the reference engine, and
    ``fragility`` (true to move each setting). A fault may also set ``expect_reasons`` and
    ``max_sessions_to_fire`` (see ``run_fault``).

    A ``library`` needs the ``library_digest`` argument, which must come from outside the bundle.
    The bundle's own ``library_digest`` is optional and must agree with it. ``scored_days``, rows
    of ``(date, score[, fold])``, reruns the surprise rule on every surprise scenario.
    """
    required = {"format", "seed", "tape"}
    optional = {
        "library",
        "library_digest",
        "scored_days",
        "resample",
        "faults",
        "settings",
        "fragility",
    }
    top = fields(bundle, "the bundle", required | optional, required)
    if top["format"] != INPUT_FORMAT:
        raise StressRefused("bundle_invalid", f"format must be {INPUT_FORMAT}")
    if "library" not in top:
        for name in ("library_digest", "scored_days"):
            if name in top:
                raise StressRefused("bundle_invalid", f"{name} goes with a library")
        if library_digest is not None:
            raise StressRefused("bundle_invalid", "a library digest was given but no library")
    elif library_digest is None:
        raise StressRefused(
            "library_digest_required",
            "pass --library-digest, the digest noted when the library was pinned",
        )
    faults = top.get("faults", [])
    if not isinstance(faults, list):
        raise StressRefused("bundle_invalid", "faults must be a list")
    if type(top.get("fragility", False)) is not bool:
        raise StressRefused("bundle_invalid", "fragility must be true or false")
    if not (faults or top.get("fragility") or "library" in top or "resample" in top):
        raise StressRefused("bundle_invalid", "the bundle asks for nothing")
    seed = check_seed(top["seed"])
    tape = tape_from_mapping(top["tape"])
    settings = ReferenceSettings.from_mapping(top.get("settings", {}))
    engine = reference_engine(settings)

    results = []
    library = None
    surprise_check = None
    if "library" in top:
        library = parse_library(top["library"], expected_digest=library_digest)
        if top.get("library_digest", library.library_digest) != library.library_digest:
            raise StressRefused(
                "library_digest_mismatch", "the bundle names another digest than --library-digest"
            )
        surprise_check = _check_surprise_days(library, top)
        results += [
            run_scenario(scenario, tape, engine, cost_bps=settings.cost_bps).as_dict()
            for scenario in library.scenarios
        ]
    if "resample" in top:
        results += _resampled(top["resample"], tape, engine, settings, seed)
    results += [_faulted(fault, tape, engine, seed) for fault in faults]
    report = None
    if top.get("fragility"):

        def evaluate(moved: Mapping[str, Any]) -> dict[str, Any]:
            changed = ReferenceSettings.from_mapping(moved)
            result = run_tape(tape, reference_engine(changed), cost_bps=changed.cost_bps)
            if result.metrics is None:
                return {"broken": True}
            fired = {code for step in result.detail["guard_fired"] for code in step["reasons"]}
            return {"metric": result.metrics["net_return"], "limit_breaches": sorted(fired)}

        report = check_fragility(settings.as_dict(), evaluate, label=tape.label).as_dict()

    parts = results + ([] if report is None else [report])
    payload = {
        "engine": "reference",
        "input_digest": digest(bundle),
        "library_digest": None if library is None else library.library_digest,
        "surprise_check": surprise_check,
        "seed": seed,
        "settings": settings.as_dict(),
        "results": results,
        "fragility": report,
        "failed": sum(part["outcome"] == FAILED for part in parts),
    }
    only_resampled = all(part["label"] == RESAMPLED for part in parts)
    return make_record("stress_run", RESAMPLED if only_resampled else SYNTHETIC, payload)


def _check_surprise_days(library: ScenarioLibrary, top: Mapping[str, Any]) -> str | None:
    """What vouches for the library's surprise days: ``scored_days`` when the rule was run again
    on them, else ``library_digest``. ``None`` when it has none."""
    selections = [s.selection for s in library.scenarios if s.selection is not None]
    if "scored_days" not in top:
        return "library_digest" if selections else None
    if not isinstance(top["scored_days"], list):
        raise StressRefused("bundle_invalid", "scored_days must be a list")
    if not selections:
        raise StressRefused("bundle_invalid", "scored_days goes with a surprise_days scenario")
    for selection in selections:
        verify_selection(selection, top["scored_days"])
    return "scored_days"


def _faulted(value: Any, tape: Any, engine: Any, seed: int) -> dict[str, Any]:
    required = {}
    if isinstance(value, Mapping):
        required = {key: value[key] for key in _REQUIREMENTS if key in value}
        value = {key: item for key, item in value.items() if key not in _REQUIREMENTS}
    return run_fault(fault_from_mapping(value, seed=seed), tape, engine, **required).as_dict()


def _resampled(value: Any, tape: Any, engine: Any, settings: Any, seed: int) -> list[dict]:
    """One replay a path. Path ``i`` uses ``seed + i``."""
    asked = fields(value, "resample", {"paths", "length", "block_sessions"})
    history = returns_from_prices(tape) if tape.kind == PRICES else tape
    out = []
    for path in range(whole(asked.get("paths", 1), "paths", low=1, high=MAX_PATHS)):
        drawn = resample_blocks(
            history,
            seed=seed + path,
            length=asked.get("length"),
            block_sessions=asked.get("block_sessions", DEFAULT_BLOCK_SESSIONS),
        )
        name = f"resampled_{path}"
        result = run_tape(drawn.tape, engine, cost_bps=settings.cost_bps, name=name)
        out.append({**result.as_dict(), "resample": drawn.as_dict()})
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers(dest="trading_command", required=True)
    add_parser(subcommands)
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
