"""``tessera trading panel synth | universe | check-invariance``.

Mounted by core through the ``tessera.trading.cli`` entry point. Like every Trading command it
loads the instance's enabled modules from ``--state-dir`` (default ``$TESSERA_STATE_DIR`` or
``.``) and refuses with ``trading_module_disabled`` unless the trading module is enabled there.
Every verb is local and pure: it reads and writes only the files named on the command line and
nothing in the instance's state. Exit 0 is success, 1 a failed invariance check, 2 a refusal.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from ._common import PanelRefused
from .invariance import check_future_events, check_invariance
from .panel import Panel
from .security_types import POLICIES, SECURITY_TYPES, UNKNOWN_ACTIONS
from .synth import ARMS, SynthSpec, summary, synthesize
from .universe import WEIGHTING_POLICIES, UniverseRule, rule_for, universe_at


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser(
        "panel", help="synthetic planted panels and the token invariance check"
    )
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    actions = command.add_subparsers(dest="panel_action", required=True)
    synth = actions.add_parser("synth", help="generate a seeded synthetic panel")
    synth.add_argument("--seed", type=int, required=True)
    _shape(synth)
    synth.add_argument("--out", type=Path, help="write the panel's canonical JSON to a new file")
    synth.set_defaults(handler=run, action=_synth)
    _universe_parser(actions)
    check = actions.add_parser(
        "check-invariance",
        help="check that later events change no universe or token up to a session",
    )
    source = check.add_mutually_exclusive_group(required=True)
    source.add_argument("--panel", type=Path, help="a panel JSON file")
    source.add_argument("--seed", type=int, help="a synthetic panel's seed")
    _shape(check)
    check.add_argument(
        "--against",
        type=Path,
        help="with --panel: a later delivery of the same panel to compare it with, instead of "
        "adding future events to it",
    )
    check.add_argument("--session", help="check sessions up to this one (default: the middle one)")
    check.set_defaults(handler=run, action=_check)
    return command


def _universe_parser(actions: Any) -> None:
    command = actions.add_parser(
        "universe", help="one session's members, weights and security-type exclusions"
    )
    command.add_argument("--panel", type=Path, required=True, help="a panel JSON file")
    command.add_argument("--session", help="default: the panel's last session")
    command.add_argument("--size", type=int, help="default: the panel's own universe size")
    command.add_argument(
        "--security-types",
        type=Path,
        help="a JSON object of entity to vendor type, instead of the panel's own",
    )
    command.add_argument(
        "--weighting",
        choices=WEIGHTING_POLICIES,
        default=UniverseRule.weighting_policy,
        help="member weights; dollar_volume is trailing dollar volume, not market cap",
    )
    which = command.add_mutually_exclusive_group()
    which.add_argument("--security-type-policy", choices=POLICIES)
    which.add_argument(
        "--allow-security-type", action="append", metavar="TYPE", help=", ".join(SECURITY_TYPES)
    )
    command.add_argument("--exclude-security-type", action="append", default=[], metavar="TYPE")
    command.add_argument("--unknown-security-type", choices=UNKNOWN_ACTIONS)
    command.set_defaults(handler=run, action=_universe)


def _shape(command: argparse.ArgumentParser) -> None:
    command.add_argument("--sessions", type=int, default=SynthSpec.sessions)
    command.add_argument("--names", type=int, default=SynthSpec.names)
    command.add_argument("--arm", choices=ARMS, default=SynthSpec.arm)


def _spec(arguments: argparse.Namespace) -> SynthSpec:
    return SynthSpec(
        seed=arguments.seed,
        sessions=arguments.sessions,
        names=arguments.names,
        arm=arguments.arm,
    )


def _print(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, sort_keys=True, indent=2))


def _read(path: Path) -> Panel:
    try:
        content = path.read_bytes()
    except OSError as error:
        raise PanelRefused("panel_unreadable", f"{path}: {error.strerror}") from None
    return Panel.from_bytes(content)


def _synth(arguments: argparse.Namespace) -> int:
    panel = synthesize(_spec(arguments))
    out = summary(panel)
    if arguments.out is not None:
        try:
            with arguments.out.open("xb") as handle:
                handle.write(panel.canonical_bytes())
        except FileExistsError:
            raise PanelRefused("output_exists", f"{arguments.out} is not overwritten") from None
        except OSError as error:
            raise PanelRefused("output_unwritable", f"{arguments.out}: {error.strerror}") from None
        out["path"] = str(arguments.out)
    _print(out)
    return 0


def _universe(arguments: argparse.Namespace) -> int:
    panel = _read(arguments.panel)
    types = None
    if arguments.security_types is not None:
        try:
            types = json.loads(arguments.security_types.read_bytes())
        except OSError as error:
            detail = f"{arguments.security_types}: {error.strerror}"
            raise PanelRefused("security_types_unreadable", detail) from None
        except (ValueError, RecursionError):
            raise PanelRefused("security_types_malformed", "not JSON") from None
    rule = UniverseRule(
        size=rule_for(panel, None).size if arguments.size is None else arguments.size,
        weighting_policy=arguments.weighting,
        security_type_policy=arguments.security_type_policy,
        allowed_security_types=arguments.allow_security_type,
        excluded_security_types=arguments.exclude_security_type,
        unknown_security_type=arguments.unknown_security_type,
    )
    view = panel.view(arguments.session or panel.sessions[-1])
    _print(universe_at(view, rule, types).to_json())
    return 0


def _check(arguments: argparse.Namespace) -> int:
    if arguments.panel is None:
        if arguments.against is not None:
            raise PanelRefused("parameter_invalid", "--against needs --panel")
        panel = synthesize(_spec(arguments))
    else:
        panel = _read(arguments.panel)
    through = arguments.session or panel.sessions[len(panel.sessions) // 2]
    if arguments.against is not None:
        report = check_invariance(panel, _read(arguments.against), through)
    else:
        report = check_future_events(panel, through)
    out = report.to_json()
    if panel.label is not None:
        out["label"] = panel.label
    _print(out)
    return 0 if report.passed else 1


def _scope_problem(arguments: argparse.Namespace) -> str | None:
    """Why this may not run here, from core's one module registry check, or ``None``."""
    try:
        from tessera_control.trading_plugins import configure_for_state, trading_enabled
    except ImportError:
        return "the Tessera control package is not installed"
    state = arguments.state_dir or os.environ.get("TESSERA_STATE_DIR", ".")
    configure_for_state(Path(state), audit_skips=False)  # read-only: no activation-skip row
    return None if trading_enabled() else "the trading module is not enabled on this instance"


def run(arguments: argparse.Namespace) -> int:
    problem = _scope_problem(arguments)
    if problem is not None:
        print(f"trading_module_disabled: {problem}", file=sys.stderr)
        return 2
    try:
        return arguments.action(arguments)
    except PanelRefused as error:
        print(str(error), file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
