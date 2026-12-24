"""``tessera trading policy compare``: three books on a made-up tape, printed as JSON.

``add_parser(subcommands)`` is exposed through the ``tessera.trading.cli`` entry point, which core
mounts under ``tessera trading``. ``python -m tessera_trading_policy.cli policy compare ...`` runs
the same tree.

Mounted, the command refuses with ``trading_module_disabled`` unless the Trading module is enabled
on the instance at ``--state-dir`` (default ``$TESSERA_STATE_DIR`` or ``.``). Only the standalone
form skips that check, since the tape is made up and no instance data is read; given a
``--state-dir`` it checks too. Nothing here uses the network, places an order or writes a file.

Exit codes: 0 when the comparison ran, 2 when the command or its settings are refused.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ._canon import PolicyError, plain


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser("policy", help="multi-period policy engine (trading)")
    command.add_argument("--state-dir", type=Path, default=None)
    actions = command.add_subparsers(dest="policy_action", required=True)
    compare = actions.add_parser(
        "compare",
        help="dry run on a synthetic tape beside the rank-buffer and do-nothing books",
    )
    compare.add_argument("--seed", type=int, default=0, help="seed of the tape")
    compare.add_argument("--names", type=int, default=12)
    compare.add_argument("--periods", type=int, default=20)
    compare.add_argument(
        "--edge", type=float, default=0.002, help="planted return per unit of signal; 0 for none"
    )
    compare.add_argument("--spec", help="a JSON policy spec; default: the benchmark's settings")
    compare.add_argument("--spec-digest", help="refuse the spec unless this is its digest")
    compare.add_argument("--records", action="store_true", help="also print every decision record")
    command.set_defaults(handler=run, standalone=False)
    return command


def run(arguments: argparse.Namespace) -> int:
    """Exit 2 with a coded refusal on stderr."""
    from .runner import compare_books
    from .spec import load_policy_spec
    from .synthetic import benchmark_limits, benchmark_spec, synthetic_tape

    standalone = getattr(arguments, "standalone", False) and arguments.state_dir is None
    if not standalone:
        problem = _module_problem(arguments.state_dir)
        if problem is not None:
            print(f"trading_module_disabled: {problem}", file=sys.stderr)
            return 2
    try:
        source = arguments.spec if arguments.spec is not None else benchmark_spec().to_dict()
        spec = load_policy_spec(source, expected_digest=arguments.spec_digest)
        tape = {
            "seed": arguments.seed,
            "names": arguments.names,
            "periods": arguments.periods,
            "edge": arguments.edge,
        }
        limits = benchmark_limits()
        comparison = compare_books(synthetic_tape(**tape), spec, limits)
    except PolicyError as error:
        print(error, file=sys.stderr)
        return 2
    summary = {**comparison.summary(), "tape": tape, "spec": spec, "limits": limits}
    if arguments.records:
        summary["records"] = comparison.policy_run.records
    json.dump(plain(summary), sys.stdout, indent=2, sort_keys=True, allow_nan=False)
    sys.stdout.write("\n")
    return 0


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers(dest="trading_command", required=True)
    add_parser(subcommands).set_defaults(standalone=True)
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
