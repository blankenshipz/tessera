"""Opt-in operator commands for compute vendors.

``python -m tessera_control.compute_vendor_cli <command> --config /abs/file``. ``list`` reads
no credential; ``check``, ``catalog`` and ``quote`` only read from the vendor. ``live-check``
is a dry run unless ``--execute`` is given; with it, it rents one machine within
``--max-cents``, waits for it to run, and always removes it again. It is never run by tests or
CI, and nothing here is reachable from a campaign. ``ledger`` shows a launch ledger and reads
nothing else; ``watchdog`` is ``python -m tessera_control.compute_vendor_watchdog``.
"""

from __future__ import annotations

import argparse
import json
import secrets
import signal
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

from . import compute_vendor_watchdog
from .cli_ux import TesseraParser, add_examples, print_hint, print_message
from .compute_vendor_errors import ComputeVendorError
from .compute_vendor_ledger import LaunchLedger
from .compute_vendor_money import SpendCaps
from .compute_vendor_ops import (
    bind_launch,
    cleanup_by_token,
    cleanup_workload,
    deadline_passed,
    launch_workload,
    observe_workload,
    read_with_retry,
)
from .compute_vendor_receipts import FileReceiptSink
from .compute_vendors import (
    ACTIVE_STATES,
    CatalogQuery,
    GpuTier,
    LaunchBinding,
    LaunchSpec,
    ResourceProfile,
    VendorUnavailable,
    describe_vendors,
    load_vendors_file,
    open_vendor,
    parse_vendors,
    utc_text,
)

EXIT_FAILED = 1
EXIT_UNSETTLED = 3
EXIT_USAGE = 64
RUNNING_WAIT_SECONDS = 600
POLL_SECONDS = 10
DEFAULT_COMMAND = ("sh", "-c", "nvidia-smi && sleep 20")


class _Parser(TesseraParser):
    usage_exit_code = EXIT_USAGE


class _SetupFailed(Exception):  # noqa: N818 - named for the phase
    """The config file or the receipts directory is unusable; nothing was launched."""


@contextmanager
def _setup() -> Iterator[None]:
    try:
        yield
    except OSError as error:
        # The kind of failure only, never the path.
        raise _SetupFailed(error.strerror or type(error).__name__) from None


class _Interrupted(BaseException):  # noqa: N818 - a signal, not an error
    """SIGINT, SIGTERM or SIGHUP during a live check: leave, but through the cleanup."""


def _command(text: str) -> tuple[str, ...]:
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise argparse.ArgumentTypeError("a JSON list of strings is required")
    return tuple(value)


def _parser() -> _Parser:
    module = "python -m tessera_control.compute_vendor_cli"
    parser = _Parser(prog=module, description=(__doc__ or "").split("\n\n")[0])
    add_examples(
        parser,
        f"{module} list --config /abs/vendors.json",
        f"{module} check --config /abs/vendors.json --vendor runpod",
        f"{module} catalog --config /abs/vendors.json --vendor runpod --tier vram_24",
    )
    commands = parser.add_subparsers(dest="command_name", required=True, parser_class=_Parser)

    def add(name: str, text: str, *, vendor: bool = True) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument("--config", required=True, help="absolute compute vendors file")
        if vendor:
            command.add_argument("--vendor", required=True, help="vendor id, as shown by `list`")
        return command

    def add_launch(command: argparse.ArgumentParser) -> None:
        command.add_argument("--image", required=True, help="container image reference")
        command.add_argument("--gpu-id", required=True, help="GPU id, as shown by `catalog`")
        command.add_argument("--count", type=int, default=1)
        command.add_argument("--max-runtime-seconds", type=int, default=600)
        command.add_argument("--disk-gb", type=int, default=20)

    add("list", "Show installed adapters and what the file configures.", vendor=False)
    add("check", "Check the vendor accepts the configured credential (one read).")
    catalog = add("catalog", "List GPU offers (one read).")
    catalog.add_argument("--tier", choices=get_args(GpuTier))
    catalog.add_argument("--gpu-id")
    catalog.add_argument("--count", type=int, default=1)
    catalog.add_argument("--json", action="store_true", dest="as_json")
    add_launch(add("quote", "Price one launch (reads only)."))
    live = add("live-check", "Dry-run one launch; with --execute, rent, observe and remove it.")
    add_launch(live)
    live.add_argument("--command", type=_command, default=DEFAULT_COMMAND, help="JSON list")
    live.add_argument("--max-cents", type=int, required=True, help="spending cap in US cents")
    live.add_argument("--receipts", required=True, help="absolute owner-only directory")
    live.add_argument("--execute", action="store_true", help="really launch; costs money")
    text = "Show the launches a ledger holds open (no network, no credential)."
    ledger = commands.add_parser("ledger", help=text, description=text)
    ledger.add_argument("--ledger", required=True, help="absolute path of the launch ledger")
    ledger.add_argument("--all", action="store_true", help="settled launches too")
    text = "Run the deadline watchdog; it removes overdue workloads."
    watchdog = commands.add_parser("watchdog", help=text, description=text)
    compute_vendor_watchdog.add_arguments(watchdog)
    return parser


def _print(value: Any) -> None:
    print(json.dumps(value, sort_keys=True, indent=2))


def main(
    argv: list[str] | None = None,
    *,
    opener: Callable[..., Any] = open_vendor,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    args = _parser().parse_args(argv)
    if args.command_name == "watchdog":
        return compute_vendor_watchdog.run(args, opener=opener, now=now, sleep=sleep, clock=clock)
    try:
        if args.command_name == "ledger":
            _show_ledger(args.ledger, everything=args.all)
            return 0
        with _setup():
            document = load_vendors_file(args.config)
        if args.command_name == "list":
            _print(describe_vendors(document))
            return 0
        entry = parse_vendors(document).entry(args.vendor)
        adapter = opener(entry, clock=now)
        timing = {"sleep": sleep, "clock": clock}
        if args.command_name == "check":
            read_with_retry(adapter.check_credential, **timing)
            print(f"{args.vendor}: credential accepted")
            return 0
        if args.command_name == "catalog":
            query = CatalogQuery(tier=args.tier, vendor_gpu_id=args.gpu_id, gpu_count=args.count)
            offers = read_with_retry(lambda: adapter.catalog(query), **timing)
            _show_offers(offers, args.as_json)
            return 0
        spec = _spec(args)
        reference = f"cli-{now().strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(4)}"
        binding = bind_launch(args.vendor, reference, 0, spec, now=now())
        if args.command_name == "quote":
            _print(read_with_retry(lambda: adapter.quote(spec, binding), **timing).to_json())
            return 0
        return _live_check(args, entry, adapter, spec, binding, now, sleep, clock)
    except (ComputeVendorError, VendorUnavailable, ValueError) as error:
        # Every message of these types is fixed text.
        print(f"error: {error}", file=sys.stderr)
        if args.command_name == "ledger":  # it takes no --config
            print_hint("check that --ledger is the absolute path of an existing launch ledger")
        else:
            print_hint(_config_hint(args.config))
        return EXIT_FAILED
    except _SetupFailed as error:
        print_message(f"error: {error}")
        print_hint("check that --config and --receipts are absolute paths you own")
        return EXIT_FAILED


def _config_hint(config: str) -> str | None:
    """Which of the vendors file's rules the named file breaks, when it is one of the usual ones."""
    path = Path(config)
    if not path.is_absolute():
        return "--config must be an absolute path"
    try:
        if not path.is_file():
            return "the --config file does not exist or is not a regular file"
        if path.stat().st_mode & 0o077:
            return "run `chmod 600` on the --config file"
    except (OSError, ValueError):
        pass
    return None


def _show_ledger(path: str, *, everything: bool) -> None:
    if not Path(path).is_file():  # opening one would create it
        raise ValueError("ledger_missing")
    with LaunchLedger(path) as ledger:
        entries = ledger.list_all() if everything else ledger.list_open()
    _print([entry.to_json() for entry in entries])


def _spec(args: argparse.Namespace) -> LaunchSpec:
    return LaunchSpec(
        image=args.image,
        profile=ResourceProfile(
            gpu_count=args.count, vendor_gpu_id=args.gpu_id, disk_gb=args.disk_gb
        ),
        max_runtime_seconds=args.max_runtime_seconds,
        command=getattr(args, "command", ()),
    )


def _show_offers(offers: tuple[Any, ...], as_json: bool) -> None:
    if as_json:
        _print([offer.to_json() for offer in offers])
        return
    if not offers:
        print("0 offer(s): the vendor lists nothing that matches; drop --tier or --gpu-id.")
        return
    rows = [("GPU", "COUNT", "VRAM", "RATE", "AVAILABILITY", "REGION", "TRUST")]
    for offer in offers:
        rate = "unknown" if offer.hourly_rate_usd is None else f"${offer.hourly_rate_usd}/h"
        rows.append(
            (
                *(offer.vendor_gpu_id, f"x{offer.gpu_count}", f"{offer.vram_gb} GB", rate),
                *(str(offer.availability), offer.region or "-", str(offer.host_trust)),
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        cells = (cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        print("  ".join(cells).rstrip())
    print(f"{len(offers)} offer(s)")


@contextmanager
def _signals() -> Iterator[Callable[[], None]]:
    """Turn the usual stop signals into ``_Interrupted``. The yielded function ignores them from
    then on, so that a second Ctrl-C cannot interrupt the cleanup."""

    numbers = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def ignore() -> None:
        for number in numbers:
            signal.signal(number, signal.SIG_IGN)

    def interrupt(signum, frame):
        ignore()
        raise _Interrupted

    previous = {number: signal.signal(number, interrupt) for number in numbers}

    try:
        yield ignore
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _live_check(
    args: argparse.Namespace,
    entry: Any,
    adapter: Any,
    spec: LaunchSpec,
    binding: LaunchBinding,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> int:
    with _setup():
        sink = FileReceiptSink(args.receipts)
    caps = SpendCaps(per_launch_cents=args.max_cents, remaining_budget_cents=args.max_cents)
    timing: dict[str, Any] = {"now": now, "sleep": sleep, "clock": clock}
    if not args.execute:
        quote = launch_workload(
            adapter, spec, binding, caps, entry.limits, sink, dry_run=True, **timing
        )
        _print({"dry_run": True, "quote": quote.to_json(), **_chain(sink, binding)})
        return 0
    external_id = state = None
    failure = None
    with _signals() as ignore_signals:
        try:
            try:
                result = launch_workload(adapter, spec, binding, caps, entry.limits, sink, **timing)
                external_id, state = result.external_id, result.observation.state
                print(f"launched {external_id}", file=sys.stderr, flush=True)
                started = clock()
                while state in ACTIVE_STATES and state != "running":
                    # Leaving the loop, at the deadline too, leads to the full cleanup below and
                    # never to a mere stop, after which some vendors go on billing.
                    if clock() - started > RUNNING_WAIT_SECONDS or deadline_passed(binding, now()):
                        break
                    sleep(POLL_SECONDS)
                    state = observe_workload(adapter, binding, external_id, sink, **timing).state
            except _Interrupted:
                failure = "interrupted"
            except Exception as error:  # noqa: BLE001 - reported after the cleanup
                closed = isinstance(error, (ComputeVendorError, ValueError))
                failure = str(error) if closed else type(error).__name__
                external_id = external_id or getattr(error, "external_id", None)
            finally:
                ignore_signals()
        finally:
            # Its own block: a signal that lands just before they are ignored still gets here.
            settled = _remove(adapter, binding, external_id, sink, timing)
    _print(
        {
            "dry_run": False,
            "external_id": external_id,
            "last_state": state,
            "failure": failure,
            "settled": settled,
            "finished_at": utc_text(now()),
            **_chain(sink, binding),
        }
    )
    if not settled:
        print(
            f"NOT SETTLED: remove workload {external_id or 'named ' + binding.workload_name} "
            f"at {args.vendor} by hand; it may still cost money.",
            file=sys.stderr,
        )
        return EXIT_UNSETTLED
    return EXIT_FAILED if failure or state not in ("running", "exited") else 0


def _remove(
    adapter: Any, binding: LaunchBinding, external_id: str | None, sink: Any, timing: dict[str, Any]
) -> bool:
    """Remove by id, and if that is not possible or not confirmed, sweep by name once. The name
    may not find what the id names, so a known id must be proved gone too."""
    if external_id is not None:
        try:
            if cleanup_workload(adapter, binding, external_id, sink, **timing).settled:
                return True
        except Exception as error:  # noqa: BLE001 - the sweep below is the second try
            print(f"cleanup by id failed: {type(error).__name__}", file=sys.stderr)
    try:
        settled = cleanup_by_token(adapter, binding, sink, **timing).settled
        if settled and external_id is not None:
            settled = adapter.confirm_settled(external_id, binding.workload_name).settled
        return settled
    except Exception as error:  # noqa: BLE001 - reported as not settled
        print(f"cleanup by name failed: {type(error).__name__}", file=sys.stderr)
        return False


def _chain(sink: FileReceiptSink, binding: LaunchBinding) -> dict[str, Any]:
    try:
        digest = sink.last_digest(binding.token)
    except (OSError, ValueError):
        digest = None
    return {
        "attempt_ref": binding.attempt_ref,
        "workload_name": binding.workload_name,
        "receipt_chain_digest": digest,
    }


if __name__ == "__main__":
    raise SystemExit(main())
