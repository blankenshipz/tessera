"""``tessera trading strategy run | check | score | paper``.

``add_parser(subcommands)`` is exposed through the ``tessera.trading.cli`` entry point, which core
mounts under ``tessera trading``. ``python -m tessera_trading_strategy.cli strategy ...`` runs the
same tree.

Mounted, the command refuses (``trading_module_disabled``) unless the Trading module is enabled on
the instance at ``--state-dir``. Only the standalone form skips that check, because a stage has no
instance; given a ``--state-dir`` it checks too. ``paper authorise`` and ``paper execute`` read
the instance's gate records, so they always check. So does ``paper day``, which runs one whole
day (:mod:`.daily`), and ``paper abandon-day``. ``paper`` only simulates (:mod:`.paper_adapter`)
and has no option for a capital cap, which is the operator config's alone. The files read and
written are those of :mod:`.runner`; ``score`` submits a finished run through
:mod:`.score_client`. Exit 0 is success; a refusal exits 2 with ``code: detail`` on stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any


def add_parser(subcommands: Any) -> argparse.ArgumentParser:
    command = subcommands.add_parser("strategy", help="run a strategy on a data cut (trading)")
    command.add_argument("--state-dir", type=Path, default=None, help="the instance state dir")
    command.set_defaults(handler=run, action=None, standalone=False, needs_instance=False)
    actions = command.add_subparsers(dest="strategy_action")
    running = actions.add_parser("run", help="run a spec and write the returns files")
    running.add_argument("--spec", type=Path, help="default: strategy-spec.json in the inputs")
    running.add_argument("--inputs", type=Path, required=True)
    running.add_argument("--outputs", type=Path, required=True)
    running.set_defaults(action=_run)
    check = actions.add_parser(
        "check",
        help="check a spec and its inputs without running, or a run's files against run.json",
    )
    check.add_argument("--spec", type=Path, help="default: strategy-spec.json in the inputs")
    check.add_argument("--inputs", type=Path)
    check.add_argument("--outputs", type=Path)
    check.set_defaults(action=_check)
    score = actions.add_parser("score", help="compute, then record, the gate score of a run")
    score.add_argument("--outputs", type=Path, required=True, help="the stage's output files")
    score.add_argument("--program-id", required=True, help="the attempt program")
    score.add_argument("--campaign-id", required=True, help="the campaign that wrote the outputs")
    score.add_argument("--owner-header", type=Path, required=True)
    score.add_argument("--control-url", default="http://127.0.0.1:8765")
    score.add_argument(
        "--idempotency-key",
        help="reuse only to retry the identical request (default: a fresh random key)",
    )
    score.set_defaults(action=_score)
    _add_paper(actions)
    return command


def _add_paper(actions: Any) -> None:
    paper = actions.add_parser("paper", help="simulate approved plans on paper; sends no order")
    steps = paper.add_subparsers(dest="paper_action", required=True)
    authorise = steps.add_parser("authorise", help="check that a plan may be traded on paper")
    execute = steps.add_parser("execute", help="authorise, then simulate at the next open")
    monitor = steps.add_parser("monitor", help="check saved executions for a reason to stop")
    _add_paper_day(steps)
    for step in (authorise, execute):
        step.add_argument("--plan", type=Path, required=True, help="the approved plan, as JSON")
        step.add_argument(
            "--forecast-session",
            required=True,
            help="the session the forecast was made for (YYYY-MM-DD), not the fill session",
        )
        step.add_argument("--notional", type=float, required=True, help="most to hold, in dollars")
        step.add_argument("--model-version", type=Path, required=True, help="its record ids, JSON")
        step.add_argument(
            "--operator-config", type=Path, required=True, help="sets the cap and the kill switch"
        )
        step.add_argument("--owner-header", type=Path, required=True)
    execute.add_argument("--tape", type=Path, required=True, help="the adjusted open tape file")
    start = execute.add_mutually_exclusive_group(required=True)
    start.add_argument("--cash", type=float, help="start a new book with this much cash")
    start.add_argument("--previous", type=Path, help="the saved output of the step before")
    monitor.add_argument(
        "--execution", type=Path, required=True, action="append", help="repeat, oldest first"
    )
    monitor.add_argument("--scores", type=Path, required=True, help="JSON: name to latest score")
    monitor.add_argument("--universe", type=Path, required=True, help="JSON list of names")
    monitor.add_argument("--max-drawdown", type=float, required=True)
    monitor.add_argument("--min-covered-share", type=float, required=True)
    for step in (authorise, execute, monitor):
        step.add_argument("--evidence-class", help="only the paper class is accepted")
    authorise.set_defaults(action=_paper_authorise, needs_instance=True)
    execute.set_defaults(action=_paper_execute, needs_instance=True)
    monitor.set_defaults(action=_paper_monitor)


def _add_paper_day(steps: Any) -> None:
    day = steps.add_parser("day", help="run one whole paper day, once; sends no order")
    day.add_argument("--season", required=True, help="the tournament season's id")
    day.add_argument("--contestant", required=True, help="the contestant's id in that season")
    day.add_argument("--session", required=True, help="the session that decides (YYYY-MM-DD)")
    day.add_argument("--spec", type=Path, help="default: strategy-spec.json in the inputs")
    day.add_argument("--inputs", type=Path, required=True, help="the cuts, as for run")
    day.add_argument("--guard", type=Path, required=True, help="the book guard's limits, JSON")
    day.add_argument("--cash", type=float, required=True, help="what the first day started with")
    day.add_argument("--notional", type=float, required=True, help="most to hold, in dollars")
    day.add_argument("--model-version", type=Path, required=True, help="its record ids, JSON")
    day.add_argument(
        "--operator-config", type=Path, required=True, help="sets the cap and the kill switch"
    )
    day.add_argument("--owner-header", type=Path, required=True)
    day.add_argument("--mode", default="paper", help="only paper is accepted")
    day.set_defaults(action=_paper_day, needs_instance=True)
    abandon = steps.add_parser(
        "abandon-day", help="give up a committed day that cannot finish; it cannot be taken back"
    )
    abandon.add_argument("--season", required=True, help="the tournament season's id")
    abandon.add_argument("--contestant", required=True, help="the contestant's id in that season")
    abandon.add_argument("--session", required=True, help="the committed session (YYYY-MM-DD)")
    abandon.add_argument("--reason", required=True, help="why, in words; it is recorded")
    abandon.set_defaults(action=_paper_abandon_day, needs_instance=True)


def _run(arguments: argparse.Namespace) -> dict[str, Any]:
    from .runner import SPEC_FILE, run_strategy

    spec = arguments.spec or arguments.inputs / SPEC_FILE
    done = run_strategy(spec, arguments.inputs, arguments.outputs)
    return {
        "decision_sessions": [done.decisions[0], done.decisions[-1]],
        "periods": len(done.book.periods),
        "outputs": done.digests,
    }


def _check(arguments: argparse.Namespace) -> dict[str, Any]:
    from .errors import StrategyError
    from .runner import INPUTS_INVALID, SPEC_FILE, load_run_settings, read_inputs, verify_outputs
    from .spec import strategy_spec_digest

    path = arguments.spec
    if path is None and arguments.inputs is not None:
        path = arguments.inputs / SPEC_FILE
    if path is None and arguments.outputs is None:
        raise StrategyError(INPUTS_INVALID, "check needs --spec, --inputs or --outputs")
    out: dict[str, Any] = {}
    spec = None if path is None else load_run_settings(path).spec
    if spec is not None:
        out["spec_digest"] = strategy_spec_digest(spec)
    if arguments.inputs is not None:
        found = read_inputs(spec, arguments.inputs)
        out["cut_ids"] = sorted(found.build.cut_ids)
        out["panel_digest"] = found.build.panel_digest
        out["decision_sessions"] = [found.decisions[0], found.decisions[-1]]
        out["final_returns"] = len(found.finals.returns)
        out["final_return_exclusions"] = found.finals.exclusion_counts
        if found.forecasts is not None:
            out["forecast_source"] = found.forecasts.summary()
    if arguments.outputs is not None:
        out["outputs"] = verify_outputs(arguments.outputs, spec)
    return out


def _score(arguments: argparse.Namespace) -> dict[str, Any]:
    from . import score_client

    returns = score_client.read_bound_returns(arguments.outputs)
    transport = score_client.ControlTransport(arguments.control_url, arguments.owner_header)
    key = arguments.idempotency_key
    if key is None:
        key = f"trading-strategy-score-{uuid.uuid4().hex}"
        print(f"idempotency-key: {key}", file=sys.stderr)
    return score_client.submit_score(
        returns,
        program_id=arguments.program_id,
        campaign_id=arguments.campaign_id,
        idempotency_key=key,
        transport=transport,
    )


def _state_dir(given: Path | None) -> Path:
    return given or Path(os.environ.get("TESSERA_STATE_DIR", "."))


def _paper_request(arguments: argparse.Namespace) -> dict[str, Any]:
    from . import paper_adapter

    return {
        "plan": paper_adapter.read_json(arguments.plan),
        "forecast_session": arguments.forecast_session,
        "notional": arguments.notional,
        "model_version": paper_adapter.read_json(arguments.model_version),
        "operator_config": arguments.operator_config,
        "records": paper_adapter.open_core_records(
            _state_dir(arguments.state_dir), arguments.owner_header
        ),
        "evidence_class": arguments.evidence_class,
    }


def _paper_authorise(arguments: argparse.Namespace) -> dict[str, Any]:
    from . import paper_adapter

    return paper_adapter.authorise(**_paper_request(arguments))


def _paper_execute(arguments: argparse.Namespace) -> dict[str, Any]:
    from . import paper_adapter

    if arguments.previous is None:
        book = paper_adapter.starting_book(arguments.cash)
    else:
        book = paper_adapter.read_book(arguments.previous)
    tape = paper_adapter.read_open_tape(arguments.tape)
    return paper_adapter.execute(**_paper_request(arguments), book=book, tape=tape)


def _paper_monitor(arguments: argparse.Namespace) -> dict[str, Any]:
    from . import paper_adapter

    return paper_adapter.monitor(
        [paper_adapter.read_json(path) for path in arguments.execution],
        scores=paper_adapter.read_json(arguments.scores),
        universe=paper_adapter.read_json(arguments.universe, list),
        max_drawdown=arguments.max_drawdown,
        min_covered_share=arguments.min_covered_share,
        evidence_class=arguments.evidence_class,
    )


def _paper_day(arguments: argparse.Namespace) -> str:
    """The recorded day's own bytes. A missed cutoff has no record, so it exits as a refusal."""
    from . import daily, paper_adapter
    from .errors import StrategyError
    from .runner import SPEC_FILE

    daily.require_paper_mode(arguments.mode)
    state = _state_dir(arguments.state_dir)
    request = daily.PaperDayRequest(
        session=arguments.session,
        contestant_id=arguments.contestant,
        inputs_dir=arguments.inputs,
        spec=arguments.spec or arguments.inputs / SPEC_FILE,
        guard_limits=daily.read_guard_limits(arguments.guard),
        starting_cash=arguments.cash,
        notional=arguments.notional,
        model_version=paper_adapter.read_json(arguments.model_version),
        operator_config=arguments.operator_config,
        mode=arguments.mode,
    )
    records = paper_adapter.open_core_records(state, arguments.owner_header)
    with daily.open_season(state, arguments.season) as ledger:
        done = daily.run_paper_day(request, ledger=ledger, records=records)
    if done.content is None:
        raise StrategyError(done.status, done.reason or "")
    return done.content.decode("ascii")


def _paper_abandon_day(arguments: argparse.Namespace) -> str:
    from . import daily

    with daily.open_season(_state_dir(arguments.state_dir), arguments.season) as ledger:
        done = daily.abandon_paper_day(
            ledger=ledger,
            contestant_id=arguments.contestant,
            session=arguments.session,
            reason=arguments.reason,
        )
    return done.content.decode("ascii")


def _module_problem(state_dir: Path | None) -> str | None:
    try:
        from tessera_control.trading_plugins import configure_for_state, trading_enabled
    except ImportError:
        return "tessera-control is not installed"
    try:
        configure_for_state(_state_dir(state_dir), audit_skips=False)
    except Exception as failure:  # noqa: BLE001 - an unreadable instance has nothing enabled
        return f"the instance state could not be read ({type(failure).__name__})"
    return None if trading_enabled() else "the trading module is not enabled on this instance"


def run(arguments: argparse.Namespace) -> int:
    if arguments.action is None:
        print(
            "strategy_not_implemented: no action given; use run, check, score or paper",
            file=sys.stderr,
        )
        return 2
    if arguments.needs_instance or not (arguments.standalone and arguments.state_dir is None):
        problem = _module_problem(arguments.state_dir)
        if problem is not None:
            print(f"trading_module_disabled: {problem}", file=sys.stderr)
            return 2
    try:
        result = arguments.action(arguments)
    except Exception as error:
        # The joined packages have their own refusal types; each has a code and a detail.
        code = getattr(error, "code", None)
        if isinstance(error, OSError):
            code = "io_error"
        if not isinstance(code, str):
            raise
        print(f"{code}: {getattr(error, 'detail', error)}", file=sys.stderr)
        return 2
    if isinstance(result, str):  # already canonical
        sys.stdout.write(result)
        return 0
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    add_parser(parser.add_subparsers(dest="trading_command", required=True))
    arguments = parser.parse_args(argv)
    arguments.standalone = True
    return arguments.handler(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
