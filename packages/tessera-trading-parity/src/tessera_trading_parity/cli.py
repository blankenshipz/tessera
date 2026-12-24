"""``tessera trading parity run | verify``.

Mounted by core through the ``tessera.trading.cli`` entry point. Like every Trading command it
refuses with ``trading_module_disabled`` unless the trading module is enabled on the instance at
``--state-dir`` (default ``$TESSERA_STATE_DIR`` or ``.``).

``run`` checks one of the two built-in reference models on a seeded synthetic panel and prints the
canonical parity record. ``verify`` is the blocking hook, :func:`~.record.require_parity_pass`,
for a record file. Both read and write only the files named on the command line, and both need the
run log, ``--history``. ``run`` refuses a spec other than the log's first run's and adds its run;
``verify`` refuses a record that is not in the log, or whose code, tokens and hardware were
blocked in a later run. A log is started only by ``run --new-history``, so a
missing file is refused rather than taken for a log with no runs. Deleting a log and starting
another cannot be detected here; see :mod:`~.record`.

Exit codes: 0 for a pass, 2 for a refusal (its code is on stderr, and stdout is empty), and 3 when
``run`` completed with the verdict ``blocked`` (the record is still printed, logged and written).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any

from tessera_trading_book import PlannerConfig
from tessera_trading_panel import PanelRefused, SynthSpec, synthesize, token_definition_digest

from .record import (
    PASS,
    check_hardware,
    code_path_digest,
    create_history,
    require_parity_pass,
    run_and_record,
)
from .reference_model import failing_reference_model, reference_model
from .spec import ParityRefused, canonical_bytes, load_pinned_spec, spec_digest

MODELS = {"reference": reference_model, "failing": failing_reference_model}
DEFAULT_SEED = 24
COST_BPS_PER_SIDE = 5.0  # the planner's quoted cost; the record states it
EXIT_BLOCKED = 3


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser("parity", help="training/serving parity check")
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    actions = command.add_subparsers(dest="parity_action", required=True)

    check = actions.add_parser(
        "run", help="check a reference model on a synthetic panel and print the parity record"
    )
    check.add_argument("--spec", type=Path, required=True, help="the pinned parity spec")
    check.add_argument("--model", choices=tuple(MODELS), default="reference")
    check.add_argument("--seed", type=int, default=DEFAULT_SEED, help="the synthetic panel's seed")
    check.add_argument("--sessions", type=int, default=SynthSpec.sessions)
    check.add_argument("--names", type=int, default=SynthSpec.names)
    check.add_argument(
        "--code-digest",
        help="the digest the installed code must have; refused if it has another "
        "(default: record the installed code's own)",
    )
    _hardware_option(check)
    check.add_argument(
        "--history",
        type=Path,
        help="the run log (required): refuse a spec other than its first run's, then add this run",
    )
    check.add_argument(
        "--new-history",
        action="store_true",
        help="start a new run log at --history; refused if the file exists",
    )
    check.add_argument("--output", type=Path, help="also write the record to a new file")
    check.set_defaults(handler=run, action=_run)

    verify = actions.add_parser("verify", help="require a passing record for this code and machine")
    verify.add_argument("--record", type=Path, required=True, help="a parity record file")
    verify.add_argument(
        "--history", type=Path, help="the run log (required): the record must be one of its runs"
    )
    verify.add_argument("--spec", type=Path, help="the pinned spec the record must be judged by")
    verify.add_argument(
        "--code-digest", help="the code about to run (default: the installed code's digest)"
    )
    verify.add_argument(
        "--token-digest", help="the token definitions in use (default: the installed ones' digest)"
    )
    _hardware_option(verify)
    verify.set_defaults(handler=run, action=_verify)
    return command


def _hardware_option(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--hardware", help="the hardware descriptor, a JSON object (default: this machine's)"
    )


def local_hardware() -> dict[str, str]:
    """This machine and interpreter. The reference models run on the CPU only."""
    return {
        "device": "cpu",
        "machine": platform.machine(),
        "system": platform.system(),
        "python": f"{platform.python_implementation()} {platform.python_version()}",
    }


def _hardware(text: str | None) -> Any:
    if text is None:
        return local_hardware()
    try:
        given = json.loads(text)
    except (ValueError, RecursionError):
        raise ParityRefused("hardware_invalid", "--hardware is not JSON") from None
    return check_hardware(given)


def _print(content: bytes) -> None:
    print(content.decode("ascii"))


def _run(arguments: argparse.Namespace) -> int:
    output, history = arguments.output, arguments.history
    if history is None:
        raise ParityRefused("parity_history_required", "name the run log with --history")
    spec = load_pinned_spec(arguments.spec)
    code = code_path_digest()  # covers the reference models, which are in this package
    if arguments.code_digest not in (None, code):
        raise ParityRefused("parity_code_changed", f"the installed code is {code}")
    if output is not None:
        # Before the run, so that a run is not logged whose record then has nowhere to go.
        if os.path.lexists(output):
            raise ParityRefused("output_exists", f"{output} is not overwritten")
        if not output.parent.is_dir():
            raise ParityRefused("output_unwritable", f"{output.parent} is not a directory")
        if output.resolve() == history.resolve():
            raise ParityRefused("output_exists", "--output and --history are the same file")
    checks = {
        "model_factory": MODELS[arguments.model],
        "panel": synthesize(
            SynthSpec(seed=arguments.seed, sessions=arguments.sessions, names=arguments.names)
        ),
        "code_digest": code,
        "hardware": _hardware(arguments.hardware),
        "planner": PlannerConfig(cost_bps_per_side=COST_BPS_PER_SIDE),
    }
    if arguments.new_history:
        create_history(history)  # after the other checks, so that a refused run leaves no log
    record = run_and_record(spec, history, **checks)
    if output is not None:
        record.write(output)
    _print(record.content)
    if record.verdict == PASS:
        return 0
    print(f"parity_blocked: {', '.join(record.blocked_by)}", file=sys.stderr)
    return EXIT_BLOCKED


def _verify(arguments: argparse.Namespace) -> int:
    code, tokens = arguments.code_digest, arguments.token_digest
    pinned = None if arguments.spec is None else spec_digest(load_pinned_spec(arguments.spec))
    record = require_parity_pass(  # also checks the record's own digest
        arguments.record,
        code_digest=code_path_digest() if code is None else code,
        token_digest=token_definition_digest() if tokens is None else tokens,
        hardware=_hardware(arguments.hardware),
        history=arguments.history,
        expected_spec_digest=pinned,
    )
    payload = record.payload
    held = {name: payload[name] for name in ("code_digest", "token_digest", "hardware")}
    _print(canonical_bytes({**record.plan_terms(), **held}))
    return 0


def _module_problem(state_dir: Path | None) -> str | None:
    """Why this may not run here, or ``None``."""
    try:
        from tessera_control.trading_plugins import configure_for_state, trading_enabled
    except ImportError:
        return "the Tessera control package is not installed"
    state = Path(state_dir or os.environ.get("TESSERA_STATE_DIR", "."))
    if not state.is_dir():
        return "there is no instance at the state directory"
    try:
        configure_for_state(state, audit_skips=False)  # read-only: no activation-skip row
    except Exception as failure:  # noqa: BLE001 - an unreadable instance has nothing enabled
        return f"the instance state could not be read ({type(failure).__name__})"
    return None if trading_enabled() else "the trading module is not enabled on this instance"


def run(arguments: argparse.Namespace) -> int:
    problem = _module_problem(arguments.state_dir)
    if problem is not None:
        print(f"trading_module_disabled: {problem}", file=sys.stderr)
        return 2
    try:
        return arguments.action(arguments)
    except (ParityRefused, PanelRefused) as error:
        print(str(error), file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
