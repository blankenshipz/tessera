"""``tessera trading secmaster build|status|universe|events|review`` (and final-return, audit,
defects, identity-check, identity-resolve, identity-exclusions, policy).

``add_parser(subcommands)`` adds ``secmaster`` to a ``trading`` sub-command group; it is
exposed through the ``tessera.trading.cli`` entry point, which core mounts under
``tessera trading`` (``tessera_control.trading_plugins``). ``python -m
tessera_trading_securitymaster.cli secmaster ...`` runs the same tree.

The CLI runs on the control host against ``--state-dir`` (the operator's state directory:
``research-data.json`` names the data root and connector settings). Reading that directory
is already owner access, so the owner subcommands (``build``, ``review resolve``,
``review approve``, ``policy approve``) run here; agents use the API or MCP tools, which only
read and propose. Every command refuses unless the trading module is enabled in that
instance's database.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from ._scope import trading_scope_problem


def _value(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def add_parser(subcommands) -> argparse.ArgumentParser:
    command = subcommands.add_parser("secmaster", help="EXPERIMENTAL security master (trading)")
    command.add_argument("--state-dir", type=Path, default=None)
    actions = command.add_subparsers(dest="secmaster_action", required=True)
    build = actions.add_parser("build", help="owner: ingest sources and rebuild the master")
    build.add_argument("--vendor", action="store_true", help="index the vendor library")
    build.add_argument(
        "--symbols-optional",
        action="store_true",
        help="with --vendor: build provisional, low-confidence lifecycles from the price files "
        "when the library has no symbols.csv",
    )
    build.add_argument(
        "--no-manifest",
        action="store_true",
        help="with --vendor: accept a price collection without a manifest.json",
    )
    build.add_argument("--edgar-cik", type=int, action="append", default=[])
    build.add_argument("--documents", action="store_true", help="also read filing documents")
    build.add_argument("--max-documents", type=int, default=50)
    build.add_argument("--proposal")
    build.add_argument("--digest")
    actions.add_parser("status", help="log heads, policy and coverage")
    universe = actions.add_parser("universe", help="securities listed on a day")
    universe.add_argument("--on", required=True)
    universe.add_argument("--as-of")
    events = actions.add_parser("events", help="one security's ticker intervals and events")
    events.add_argument("security_id", nargs="?")
    events.add_argument("--ticker")
    events.add_argument("--on")
    events.add_argument("--as-of")
    final = actions.add_parser("final-return", help="final return under a pinned policy")
    final.add_argument("security_id")
    final.add_argument("--as-of")
    final.add_argument("--policy-ref", help="diagnostic: a name@digest policy (no locked plan)")
    final.add_argument(
        "--plan-pin-digest", help="the plan's delisting_policy_ref.policy_digest (sha256)"
    )
    final.add_argument(
        "--accept-assumed",
        action="store_true",
        default=None,
        help="return assumed values (the plan accepts)",
    )
    audit = actions.add_parser("audit", help="coverage audit report")
    audit.add_argument("--as-of")
    defects = actions.add_parser(
        "defects", help="vendor defect report under the pinned identity rule"
    )
    defects.add_argument("--as-of")
    defects.add_argument("--rule-ref", help="the identity rule's {rule_id}-v{n}@{sha256}")
    check = actions.add_parser(
        "identity-check", help="owner: run the identity rule and store the defect report"
    )
    check.add_argument("--as-of")
    check.add_argument("--rule-ref", help="the identity rule's {rule_id}-v{n}@{sha256}")
    check.add_argument("--out", type=Path, help="also write the full report JSON here")
    ident = actions.add_parser(
        "identity-resolve", help="owner: decide one flagged vendor piece, pinned to the report"
    )
    ident.add_argument("piece", help="the piece entity named in the report")
    ident.add_argument("--decision", required=True, choices=("same_security", "exclude"))
    ident.add_argument("--report-digest", required=True, help="the stored report's digest")
    ident.add_argument("--rationale")
    actions.add_parser(
        "identity-exclusions", help="vendor entities and day ranges to drop or keep apart"
    )
    review = actions.add_parser("review", help="the needs_review queue and owner resolutions")
    review_actions = review.add_subparsers(dest="review_action")
    listing = review_actions.add_parser("list")
    listing.add_argument("--as-of")
    resolve = review_actions.add_parser("resolve", help="owner: resolve one item")
    resolve.add_argument("item_id")
    resolve.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    resolve.add_argument("--rationale", required=True)
    approve = review_actions.add_parser("approve", help="owner: approve a proposed resolution")
    approve.add_argument("proposal")
    approve.add_argument("--digest", required=True)
    policy = actions.add_parser("policy", help="final-return policies")
    policy_actions = policy.add_subparsers(dest="policy_action", required=True)
    policy_actions.add_parser("list")
    approve_policy = policy_actions.add_parser("approve", help="owner: approve a policy")
    approve_policy.add_argument("--proposal")
    approve_policy.add_argument("--digest")
    approve_policy.add_argument("--file", type=Path)
    approve_policy.add_argument("--default", action="store_true")
    approve_policy.add_argument("--rationale")
    command.set_defaults(handler=run)
    return command


def _service(state_dir: Path):
    from tessera_control.store import Conflict
    from tessera_control.trading_plugins import configure_for_state, open_research_data

    configure_for_state(state_dir)
    problem = trading_scope_problem()
    if problem is not None:
        raise SystemExit(f"trading_module_disabled: {problem}")
    store = open_research_data(state_dir)
    try:
        config = store.data_config()
        storage = store.storage()  # the operator's provider, as the API uses; fails closed
    except Conflict as error:
        raise SystemExit(str(error)) from None

    def settings(connector_id: str):
        entry = config.connectors.get(connector_id)
        return None if entry is None else dict(entry.settings)

    from .service import SecmasterService, locked_plan_pin, restore_hold_active, sealed_ceiling

    return SecmasterService(
        storage,
        settings=settings,
        plan_pin=lambda: locked_plan_pin(store.database_path),
        ceiling=lambda: sealed_ceiling(store.database_path),
        restore_hold=lambda: restore_hold_active(store.database_path),
    )


def run(arguments: argparse.Namespace) -> int:
    """Exit 2 with the coded refusal on stderr, mounted under ``tessera trading`` or not."""
    from .service import SecmasterError

    try:
        return _run(arguments)
    except SecmasterError as error:
        print(str(error), file=sys.stderr)
        return 2


def _run(arguments: argparse.Namespace) -> int:
    state_dir = arguments.state_dir or Path(os.environ.get("TESSERA_STATE_DIR", "."))
    service = _service(Path(state_dir))
    who = f"local-owner:{os.environ.get('USER', 'owner')}"
    action = arguments.secmaster_action
    if action == "build":
        if arguments.proposal:
            result = service.run_build(
                {}, by=who, proposal=(arguments.proposal, arguments.digest or "")
            )
        else:
            body: dict[str, Any] = {}
            if arguments.vendor:
                body["vendor"] = {"collection": "day_by_symbol"}
                if arguments.symbols_optional:
                    body["vendor"]["symbols"] = "optional"
                if arguments.no_manifest:
                    body["vendor"]["require_manifest"] = False
            elif arguments.symbols_optional or arguments.no_manifest:
                raise SystemExit("--symbols-optional and --no-manifest need --vendor")
            if arguments.edgar_cik:
                body["edgar"] = {
                    "ciks": arguments.edgar_cik,
                    "documents": arguments.documents,
                    "max_documents": arguments.max_documents,
                }
            result = service.run_build(body, by=who)
    elif action == "status":
        result = service.status()
    elif action == "universe":
        result = service.universe(arguments.on, arguments.as_of)
    elif action == "events":
        if arguments.security_id:
            result = service.security(arguments.security_id, arguments.as_of)
        elif arguments.ticker and arguments.on:
            result = service.resolve(arguments.ticker, arguments.on, arguments.as_of)
        else:
            raise SystemExit("events needs a security id, or --ticker and --on")
    elif action == "final-return":
        result = service.final_return(
            arguments.security_id,
            arguments.as_of,
            arguments.policy_ref,
            arguments.accept_assumed,
            plan_pin_digest=arguments.plan_pin_digest,
        )
    elif action == "audit":
        result = service.audit(arguments.as_of)
    elif action == "defects":
        result = service.vendor_defects(arguments.as_of, arguments.rule_ref)
    elif action == "identity-check":
        result = service.identity_check(arguments.as_of, arguments.rule_ref, by=who)
        if arguments.out and result["report"] is None:
            raise SystemExit(
                "sealed_window_refused: the report is stored, but not written to --out: it "
                "describes whole vendor files and a locked plan seals some of their days"
            )
        if arguments.out:
            arguments.out.write_text(json.dumps(result["report"], indent=2) + "\n", "utf-8")
        result = {k: v for k, v in result.items() if k != "report"}
    elif action == "identity-resolve":
        result = service.identity_resolve(
            by=who,
            piece=arguments.piece,
            decision=arguments.decision,
            report_digest=arguments.report_digest,
            rationale=arguments.rationale,
        )
    elif action == "identity-exclusions":
        result = service.identity_exclusions()
    elif action == "review":
        sub = getattr(arguments, "review_action", None)
        if sub == "resolve":
            values = {}
            for pair in arguments.set:
                key, _, text = pair.partition("=")
                values[key] = _value(text)
            result = service.resolve_item(
                by=who, item_id=arguments.item_id, values=values, rationale=arguments.rationale
            )
        elif sub == "approve":
            result = service.resolve_item(by=who, proposal=(arguments.proposal, arguments.digest))
        else:
            result = service.review_queue(getattr(arguments, "as_of", None))
    elif action == "policy":
        if arguments.policy_action == "approve":
            if arguments.proposal:
                result = service.approve_policy(
                    by=who,
                    proposal=(arguments.proposal, arguments.digest or ""),
                    rationale=arguments.rationale,
                )
            elif arguments.file:
                content = json.loads(arguments.file.read_text("utf-8"))
                result = service.approve_policy(
                    by=who, content=content, rationale=arguments.rationale
                )
            elif arguments.default:
                result = service.approve_policy(by=who, rationale=arguments.rationale)
            else:
                raise SystemExit("policy approve needs --proposal, --file or --default")
        else:
            result = service.policies()
    else:  # pragma: no cover - argparse requires an action
        raise SystemExit(f"unknown action {action}")
    json.dump(result, sys.stdout, indent=2, sort_keys=True, default=str)
    sys.stdout.write("\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tessera trading")
    subcommands = parser.add_subparsers(dest="trading_command", required=True)
    add_parser(subcommands)
    arguments = parser.parse_args(argv)
    return arguments.handler(arguments)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
