"""Shared part of the live verification harnesses for compute vendors.

**A dry run is the default**: it prints the plan, makes no network call and reads neither the
operator file nor a credential. Spending needs both ``--run`` and exactly
``--confirm spend-up-to-Nc``, where N is ``--max-cents``. Running it at a vendor needs the owner's
separate go-ahead for that vendor. Default pytest runs these scripts over synthetic vendors only.

A live run rents at most two workloads, one after the other, and the quotes of both together stay
within ``--max-cents``:

1. a workload that only sleeps. Its create reply is thrown away on purpose, so that it has to be
   found again (lost-create recovery). It then runs into its deadline, and one pass of the
   deadline watchdog over the launch ledger has to remove it;
2. only where the vendor reports exit codes, a workload that exits with a known code.

Whatever happens, both are removed at the end. The JSON receipt says of every check and of each of
the nine vendor assumptions whether this run verified it. What a run did not show is
``unverified``; nothing is inferred.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tessera_control.compute_vendor_cli import _Interrupted, _remove, _signals
from tessera_control.compute_vendor_errors import ComputeVendorError
from tessera_control.compute_vendor_ledger import LAUNCHED, SETTLED, UNCERTAIN, LaunchLedger
from tessera_control.compute_vendor_money import SpendCaps
from tessera_control.compute_vendor_ops import (
    PROVISIONING_ALLOWANCE_SECONDS,
    bind_launch,
    cleanup_by_token,
    deadline_passed,
    launch_workload,
    observe_workload,
    read_with_retry,
    reconcile_launch,
)
from tessera_control.compute_vendor_receipts import FileReceiptSink
from tessera_control.compute_vendor_watchdog import DEADLINE, VendorWatchdog
from tessera_control.compute_vendors import (
    ACTIVE_STATES,
    CostObservation,
    LaunchBinding,
    LaunchSpec,
    Quote,
    ResourceProfile,
    VendorUnavailable,
    WorkloadObservation,
    load_vendors_file,
    open_vendor,
    parse_vendors,
    utc_text,
)

# Not configurable: a larger bound needs a code change and a review, not a flag.
HARD_CEILING_CENTS = 50
DEFAULT_CEILING_CENTS = 10
RECEIPT_SCHEMA = "tessera.compute-vendor.live-verification.v1"
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_UNSETTLED = 3
EXPECTED_EXIT_CODE = 7
SLEEP_COMMAND = ("sh", "-c", "sleep 86400")
EXIT_COMMAND = ("sh", "-c", f"sleep 45; exit {EXPECTED_EXIT_CODE}")
POLL_SECONDS = 10
LIST_POLL_SECONDS = 2
LIST_WAIT_SECONDS = 30
NATIVE_STOP_WAIT_SECONDS = 60
BILLING_POLL_SECONDS = 600
MAX_BILLING_WAIT_SECONDS = 6 * 3600

VERIFIED, UNVERIFIED, UNSUPPORTED = "verified", "unverified", "unsupported"
CHECKS = ("lost_create_recovery", "deadline_watchdog", "exit_code", "billed_cost")
# What the adapters take from the vendors' documentation: id -> (vendor, statement).
ASSUMPTIONS = {
    "A1": ("runpod", "RunPod publishes the pod disk price in its catalog response"),
    "A2": (
        "runpod",
        "RunPod applies stopAt during PROVISIONING and bills nothing for an EXITED pod "
        "without a volume",
    ),
    "A3": ("runpod", "RunPod billing buckets are complete within two hours"),
    "A4": ("vast", "A Vast.ai create is PUT /api/v0/asks/{id}/"),
    "A5": ("vast", "Vast.ai dph_total in a search with allocated_storage includes that storage"),
    "A6": (
        "vast",
        "Vast.ai select_filters on label and id match exactly, and a new instance is listed "
        "within 30 s",
    ),
    "A7": ("vast", "The Vast.ai actual_status strings match the adapter's table"),
    "A8": ("vast", "Vast.ai accepts env only as a docker-flag string"),
    "A9": ("vast", "A Vast.ai on-demand dph_total is fixed for the life of the instance"),
}


class Refused(Exception):  # noqa: N818 - a refusal, not a failure
    """The inputs or the confirmation do not permit this run (exit status 2)."""


class _Failed(Exception):
    """The run cannot go on (fixed text)."""


def verdict(verified: bool, detail: str, *, contradicted: bool = False) -> dict[str, Any]:
    """``contradicted`` is there only when the run showed the opposite."""
    result: dict[str, Any] = {"status": VERIFIED if verified else UNVERIFIED, "detail": detail}
    return result | ({"contradicted": True} if contradicted else {})


@dataclass
class Evidence:
    """What a run saw of its first workload, for the assumptions."""

    disk_gb: int
    quote: Quote | None = None
    created: bool = False
    listed_after_seconds: float | None = None
    both_lists_read: bool = False  # the lists by id and by name both answered, and showed it
    observations: list[WorkloadObservation] = field(default_factory=list)
    billing: list[tuple[int, CostObservation]] = field(default_factory=list)  # age in seconds

    @property
    def states(self) -> list[str]:
        return list(dict.fromkeys(item.vendor_state for item in self.observations))


Assess = Callable[[Evidence], dict[str, dict[str, Any]]]


@dataclass(frozen=True)
class Harness:
    vendor_id: str
    description: str
    assess: Assess = lambda evidence: {}


def assumptions(harness: Harness, evidence: Evidence | None) -> dict[str, dict[str, Any]]:
    """All nine, always. One about another vendor, or without evidence, is unverified."""
    found = {} if evidence is None else harness.assess(evidence)
    result = {}
    for key, (vendor_id, statement) in ASSUMPTIONS.items():
        if vendor_id != harness.vendor_id:
            default = f"not tested: this harness is for {harness.vendor_id}"
        elif evidence is None:
            default = "not tested: dry run"
        else:
            default = "not tested in this run"
        result[key] = {"assumption": statement, **found.get(key, verdict(False, default))}
    return result


class _DiscardedReply:
    """The adapter, except that the reply to a successful create is thrown away, as when the
    connection breaks after the vendor has acted."""

    def __init__(self, adapter: Any):
        self._adapter = adapter
        self.result: Any = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._adapter, name)

    def launch(self, *arguments: Any) -> Any:
        self.result = self._adapter.launch(*arguments)
        raise ComputeVendorError(
            "transient_transport",
            "reply_discarded_by_harness",
            vendor_id=self._adapter.manifest.vendor_id,
            operation="launch",
            effect_unknown=True,
        )


class LiveRun:
    def __init__(
        self,
        harness: Harness,
        args: argparse.Namespace,
        entry: Any,
        adapter: Any,
        sink: FileReceiptSink,
        ledger: LaunchLedger,
        now: Callable[[], datetime],
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ):
        self.harness, self.args, self.adapter = harness, args, adapter
        self.limits, self.sink, self.ledger = entry.limits, sink, ledger
        self.now, self.sleep, self.clock = now, sleep, clock
        self.timing: dict[str, Any] = {"now": now, "sleep": sleep, "clock": clock}
        self.reference = f"live-{now().strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(4)}"
        self.evidence = Evidence(disk_gb=args.disk_gb)
        self.checks = {name: verdict(False, "not reached") for name in CHECKS}
        self.bindings: list[LaunchBinding] = []
        self.committed_cents = 0
        self.capabilities = adapter.manifest.capabilities

    # -- launching ---------------------------------------------------------------------------

    def _spec(self, command: tuple[str, ...]) -> LaunchSpec:
        return LaunchSpec(
            image=self.args.image,
            profile=ResourceProfile(vendor_gpu_id=self.args.gpu_id, disk_gb=self.args.disk_gb),
            max_runtime_seconds=self.args.max_runtime_seconds,
            command=command,
            env={"TESSERA_LIVE_CHECK": "1"},
        )

    def _bind(self, spec: LaunchSpec) -> LaunchBinding:
        binding = bind_launch(
            self.harness.vendor_id,
            self.reference,
            len(self.bindings),
            spec,
            now=self.now(),
            provisioning_allowance_seconds=self.args.provisioning_allowance_seconds,
        )
        self.ledger.record_binding(binding)  # before anything can cost money
        self.bindings.append(binding)
        return binding

    def _launch(self, adapter: Any, spec: LaunchSpec, binding: LaunchBinding, **options: Any):
        """The first launch commits its whole quote, so the second has only the rest."""
        left = self.args.max_cents - self.committed_cents
        return launch_workload(
            adapter,
            spec,
            binding,
            SpendCaps(per_launch_cents=left, remaining_budget_cents=left),
            self.limits,
            self.sink,
            **self.timing,
            **options,
        )

    def _commit(self, quote: Quote | None) -> None:
        # An unknown exposure cannot get here; if it did, nothing more may be spent.
        cents = None if quote is None else quote.max_exposure_cents
        self.committed_cents += self.args.max_cents if cents is None else cents

    def _observe(self, binding: LaunchBinding, external_id: str) -> WorkloadObservation:
        return observe_workload(self.adapter, binding, external_id, self.sink, **self.timing)

    # -- the first workload ------------------------------------------------------------------

    def sleeper(self) -> None:
        spec = self._spec(SLEEP_COMMAND)
        binding = self._bind(spec)
        proxy = _DiscardedReply(self.adapter)
        try:
            self._launch(proxy, spec, binding)
        except ComputeVendorError as error:
            # The id is kept for the cleanup only, in case the name never finds the workload. The
            # recovery below does not use it.
            known = error.external_id if proxy.result is None else proxy.result.external_id
            self.ledger.update(binding.token, UNCERTAIN, external_id=known)
            if proxy.result is None:
                raise
        if proxy.result is None:
            raise _Failed("no create was sent")
        created = proxy.result
        self.evidence.created, self.evidence.quote = created.created, created.quote
        self._commit(created.quote)
        external_id = self._recover(spec, binding, created.external_id)
        self.ledger.update(
            binding.token,
            LAUNCHED,
            external_id=external_id,
            quoted_rate_usd=None if created.quote is None else created.quote.hourly_rate_usd,
        )
        self._deadline(binding, external_id)

    def _recover(self, spec: LaunchSpec, binding: LaunchBinding, expected: str) -> str:
        started = self.clock()
        while True:
            listed = read_with_retry(
                lambda: self.adapter.find(binding.workload_name),
                sleep=self.sleep,
                clock=self.clock,
            )
            waited = self.clock() - started
            if listed:
                self.evidence.listed_after_seconds = waited
                break
            if waited >= LIST_WAIT_SECONDS:
                break
            self.sleep(LIST_POLL_SECONDS)
        found = reconcile_launch(self.adapter, binding, self.sink, **self.timing)
        if found is None or found.external_id != expected:
            self.checks["lost_create_recovery"] = verdict(
                False, "the workload was not found again by its name", contradicted=True
            )
            raise _Failed("a created workload was not found again")
        replay = self._launch(self.adapter, spec, binding, known_external_id=expected)
        same = replay.created is False and replay.external_id == expected
        self.checks["lost_create_recovery"] = verdict(
            same,
            "the create reply was discarded; the workload was found by name, and a replay of the "
            "launch " + ("returned it" if same else "did not return it"),
            contradicted=not same,
        )
        if not same:
            raise _Failed("a replayed launch did not return the first workload")
        return expected

    def _watchdog(self) -> VendorWatchdog:
        def opened(vendor_id: str) -> Any:
            if vendor_id != self.harness.vendor_id:
                raise VendorUnavailable("another vendor's row")
            return self.adapter

        return VendorWatchdog(self.ledger, opened, self.sink, **self.timing)

    def _deadline(self, binding: LaunchBinding, external_id: str) -> None:
        early = self._watchdog().run_once()
        proof = self.adapter.confirm_settled(external_id, binding.workload_name)
        self.evidence.both_lists_read = len(proof.reads) == 2 and not proof.settled
        while not deadline_passed(binding, self.now()):
            self.evidence.observations.append(self._observe(binding, external_id))
            self.sleep(POLL_SECONDS)
        seen = self.evidence.observations
        alive = bool(seen) and seen[-1].state in ACTIVE_STATES
        native = ""
        if "native_deadline" in self.capabilities:
            native = self._native_stop(binding, external_id)
        self._watchdog().run_once()
        row = self.ledger.get(binding.token)
        settlement = {} if row is None or row.settlement is None else row.settlement
        removed = row is not None and row.state == SETTLED and settlement["reason"] == DEADLINE
        gone = self.adapter.confirm_settled(external_id, binding.workload_name).settled
        detail = (
            f"alive before the deadline: {alive}; left alone before it: "
            f"{early.deadlines_enforced == 0 and alive}; ledger row closed by the watchdog: "
            f"{removed}; proved gone: {gone}{native}"
        )
        self.checks["deadline_watchdog"] = verdict(alive and removed and gone, detail)

    def _native_stop(self, binding: LaunchBinding, external_id: str) -> str:
        """Whether the vendor ends it by itself, before the watchdog gets its turn."""
        until = self.clock() + NATIVE_STOP_WAIT_SECONDS
        while True:
            found = self._observe(binding, external_id)
            self.evidence.observations.append(found)
            if found.state not in ACTIVE_STATES:
                return "; the vendor had stopped it by itself"
            if self.clock() >= until:
                return f"; the vendor had not stopped it {NATIVE_STOP_WAIT_SECONDS} s later"
            self.sleep(POLL_SECONDS)

    # -- the second workload -----------------------------------------------------------------

    def exiter(self) -> None:
        if "exit_code" not in self.capabilities:
            self.checks["exit_code"] = {
                "status": UNSUPPORTED,
                "detail": "the vendor reports no exit code",
            }
            return
        spec = self._spec(EXIT_COMMAND)
        binding = self._bind(spec)
        try:
            result = self._launch(self.adapter, spec, binding)
        except ComputeVendorError as error:  # a known id is kept for the cleanup
            self.ledger.update(binding.token, UNCERTAIN, external_id=error.external_id)
            raise
        self._commit(result.quote)
        self.ledger.update(binding.token, LAUNCHED, external_id=result.external_id)
        found = result.observation
        while found.state in ACTIVE_STATES and not deadline_passed(binding, self.now()):
            self.sleep(POLL_SECONDS)
            found = self._observe(binding, result.external_id)
        code = None if found.termination is None else found.termination.exit_code
        self.checks["exit_code"] = verdict(
            code == EXPECTED_EXIT_CODE,
            f"expected {EXPECTED_EXIT_CODE}, the vendor reported {code} in state {found.state}",
            contradicted=code not in (None, EXPECTED_EXIT_CODE),
        )
        if cleanup_by_token(self.adapter, binding, self.sink, **self.timing).settled:
            proof = self.adapter.confirm_settled(result.external_id, binding.workload_name)
            if proof.settled:
                self._settle(binding, found.cost)

    # -- the bill ----------------------------------------------------------------------------

    def billing(self) -> None:
        if "billed_cost" not in self.capabilities:
            self.checks["billed_cost"] = {
                "status": UNSUPPORTED,
                "detail": "the vendor adapter reads no bill; compare the estimate with the "
                "vendor's own usage page",
            }
            return
        row = self.ledger.get(self.bindings[0].token)
        assert row is not None and row.external_id is not None
        ended_at, ended = utc_text(self.now()), self.clock()
        problem = None
        while True:
            try:
                cost = read_with_retry(
                    lambda: self.adapter.billed_cost(
                        row.external_id, row.binding.bound_at, ended_at
                    ),
                    sleep=self.sleep,
                    clock=self.clock,
                )
                self.evidence.billing.append((int(self.clock() - ended), cost))
            except ComputeVendorError as error:
                problem = error.code
            if self.clock() - ended >= self.args.billing_wait_seconds:
                break
            self.sleep(BILLING_POLL_SECONDS)
        exposure = None if self.evidence.quote is None else self.evidence.quote.max_exposure_cents
        last = self.evidence.billing[-1][1] if self.evidence.billing else None
        cents = None if last is None else last.billed_cents
        if last is None or cents is None:
            detail = f"no billed amount yet ({problem or 'no record'}); see --billing-wait-seconds"
            self.checks["billed_cost"] = verdict(False, detail)
            return
        over = exposure is not None and cents > exposure
        self.checks["billed_cost"] = verdict(
            last.final and exposure is not None and not over,
            f"billed {cents} cents, quoted at most {exposure}, final: {last.final}",
            contradicted=over,
        )

    # -- the end -----------------------------------------------------------------------------

    def _settle(self, binding: LaunchBinding, cost: CostObservation | None = None) -> None:
        cents = None if cost is None else cost.estimated_cents
        self.ledger.mark_settled(
            binding.token,
            {
                "cents": cents,
                "basis": "unknown" if cents is None else "human_reconcile",
                "final": False,
                "settled_by": "live-harness",
                "reason": "harness_cleanup",
            },
        )

    def remove_all(self) -> bool:
        """Every workload whose ledger row is still open; False when one may still exist."""
        settled = True
        for binding in self.bindings:
            try:
                row = self.ledger.get(binding.token)
            except Exception:  # noqa: BLE001 - an unreadable ledger is no reason to leave it
                row = None
            if row is not None and row.state == SETTLED:
                continue
            external_id = None if row is None else row.external_id
            if _remove(self.adapter, binding, external_id, self.sink, self.timing):
                try:
                    self._settle(binding)
                except Exception as error:  # noqa: BLE001 - it is gone; only the row is open
                    print(f"ledger not closed: {type(error).__name__}", file=sys.stderr)
            else:
                settled = False
                print(
                    f"NOT SETTLED: remove the workload named {binding.workload_name} at "
                    f"{self.harness.vendor_id} by hand; it may still cost money.",
                    file=sys.stderr,
                )
        return settled

    def execute(self) -> dict[str, Any]:
        started_at, failure = utc_text(self.now()), None
        with _signals() as ignore_signals:
            try:
                try:
                    self.sleeper()
                    self.exiter()
                except _Interrupted:
                    failure = "interrupted"
                except Exception as error:  # noqa: BLE001 - reported after the cleanup
                    closed = isinstance(error, (ComputeVendorError, ValueError, _Failed))
                    failure = str(error) if closed else type(error).__name__
                finally:
                    ignore_signals()
            finally:
                settled = self.remove_all()
        if failure is None:
            try:
                self.billing()
            except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001 - nothing runs now
                self.checks["billed_cost"] = verdict(False, f"not read: {type(error).__name__}")
        return {
            "schema": RECEIPT_SCHEMA,
            "vendor_id": self.harness.vendor_id,
            "reference": self.reference,
            "dry_run": False,
            "evidence_class": self.adapter.evidence_class,
            "started_at": started_at,
            "finished_at": utc_text(self.now()),
            "max_cents": self.args.max_cents,
            "committed_exposure_cents": self.committed_cents,
            "failure": failure,
            "settled": settled,
            "checks": self.checks,
            "assumptions": assumptions(self.harness, self.evidence),
            "vendor_states_seen": self.evidence.states,
            "launches": [self._launch_json(binding) for binding in self.bindings],
        }

    def _launch_json(self, binding: LaunchBinding) -> dict[str, Any]:
        row = digest = None
        try:
            row = self.ledger.get(binding.token)
            digest = self.sink.last_digest(binding.token)
        except (OSError, ValueError):
            pass
        return {
            "workload_name": binding.workload_name,
            "deadline_at": binding.deadline_at,
            "external_id": None if row is None else row.external_id,
            "ledger_state": None if row is None else row.state,
            "settlement": None if row is None or row.settlement is None else dict(row.settlement),
            "receipt_chain_digest": digest,
        }


# -- the command line ----------------------------------------------------------------------------


def _between(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        value = int(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be {low} to {high}")
        return value

    return parse


def _parser(harness: Harness) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=harness.description,
        epilog="Without --run this is a dry run: no network call, no credential read.",
    )
    parser.add_argument("--run", "--execute", action="store_true", help="spend money")
    parser.add_argument("--confirm", help="with --run: exactly spend-up-to-Nc, N = --max-cents")
    parser.add_argument(
        "--max-cents",
        type=int,
        default=DEFAULT_CEILING_CENTS,
        help=f"ceiling of the whole run, at most {HARD_CEILING_CENTS}",
    )
    parser.add_argument("--config", help="absolute compute vendors file")
    parser.add_argument("--state-directory", help="absolute owner-only directory for this harness")
    parser.add_argument("--image", help="pinned image that has sh")
    parser.add_argument("--gpu-id", help="exact vendor GPU type")
    parser.add_argument("--disk-gb", type=_between(1, 2000), default=20)
    parser.add_argument("--max-runtime-seconds", type=_between(60, 7200), default=120)
    parser.add_argument(
        "--provisioning-allowance-seconds",
        type=_between(0, PROVISIONING_ALLOWANCE_SECONDS),
        default=300,
    )
    parser.add_argument(
        "--billing-wait-seconds",
        type=_between(0, MAX_BILLING_WAIT_SECONDS),
        default=0,
        help="keep reading the bill this long after the removal (costs nothing)",
    )
    return parser


def _plan(harness: Harness, args: argparse.Namespace) -> dict[str, Any]:
    return {
        "schema": RECEIPT_SCHEMA,
        "vendor_id": harness.vendor_id,
        "dry_run": True,
        "evidence_class": "dry_run",
        "max_cents": args.max_cents,
        "hard_ceiling_cents": HARD_CEILING_CENTS,
        "confirm_to_run": f"spend-up-to-{args.max_cents}c",
        "requires": f"the owner's separate go-ahead for {harness.vendor_id}",
        "seconds_to_deadline": args.provisioning_allowance_seconds + args.max_runtime_seconds,
        "checks": {name: verdict(False, "not tested: dry run") for name in CHECKS},
        "assumptions": assumptions(harness, None),
    }


def _write_receipt(directory: Path, receipt: dict[str, Any]) -> Path:
    path = directory / f"{receipt['reference']}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as target:
        json.dump(receipt, target, indent=2, sort_keys=True)
        target.flush()
        os.fsync(target.fileno())
    return path


def _exit_code(receipt: dict[str, Any]) -> int:
    if not receipt["settled"]:
        return EXIT_UNSETTLED
    # The bill comes hours later, so on its own it does not fail a run.
    missing = [
        name
        for name in CHECKS
        if name != "billed_cost" and receipt["checks"][name]["status"] == UNVERIFIED
    ]
    return EXIT_FAILED if receipt["failure"] or missing else 0


def _execute(harness: Harness, args: argparse.Namespace, opener, now, sleep, clock) -> int:
    if args.confirm != f"spend-up-to-{args.max_cents}c":
        raise Refused(f"--confirm must be exactly 'spend-up-to-{args.max_cents}c'")
    names = ("config", "state_directory", "image", "gpu_id")
    missing = [f"--{name.replace('_', '-')}" for name in names if not getattr(args, name)]
    if missing:
        raise Refused("--run also needs " + ", ".join(missing))
    directory = Path(args.state_directory)
    if not directory.is_absolute():
        raise Refused("--state-directory must be absolute")
    directory.mkdir(mode=0o700, exist_ok=True)
    entry = parse_vendors(load_vendors_file(args.config)).entry(harness.vendor_id)
    with LaunchLedger(directory / "launches.sqlite", now=now, sleep=sleep, clock=clock) as ledger:
        if ledger.list_open():
            raise Refused(
                "an earlier run left open launches in this directory; run the watchdog on it first"
            )
        sink = FileReceiptSink(directory / "receipts")
        adapter = opener(entry, clock=now)  # the first read of a credential
        run = LiveRun(harness, args, entry, adapter, sink, ledger, now, sleep, clock)
        receipt = run.execute()
    print(json.dumps(receipt, indent=2, sort_keys=True))
    print(f"receipt: {_write_receipt(directory, receipt)}", file=sys.stderr)
    return _exit_code(receipt)


def main(
    harness: Harness,
    argv: list[str] | None = None,
    *,
    opener: Callable[..., Any] = open_vendor,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    args = _parser(harness).parse_args(argv)
    try:
        if not 1 <= args.max_cents <= HARD_CEILING_CENTS:
            raise Refused(f"--max-cents must be 1 to {HARD_CEILING_CENTS}")
        if not args.run:
            print(json.dumps(_plan(harness, args), indent=2, sort_keys=True))
            print("dry run: no network call was made and no credential was read", file=sys.stderr)
            return 0
        return _execute(harness, args, opener, now, sleep, clock)
    except (Refused, ComputeVendorError, VendorUnavailable, ValueError, OSError) as error:
        text = type(error).__name__ if isinstance(error, OSError) else str(error)
        print(f"{harness.vendor_id} live verification refused: {text}", file=sys.stderr)
        return EXIT_REFUSED
