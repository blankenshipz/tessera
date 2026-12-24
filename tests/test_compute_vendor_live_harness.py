"""The live verification scripts, over synthetic vendors only. Nothing here can spend money."""

from __future__ import annotations

import importlib
import json
import os
import socket
import stat
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from compute_vendor_payloads import (
    CREDENTIAL,
    IMAGE,
    LAMBDA_GPU,
    MODAL_CREDENTIAL,
    MODAL_GPU,
    RUNPOD_GPU,
    LambdaHarness,
    ModalHarness,
    RunPodWorld,
    VastHarness,
    limits,
    vast_list,
)

import tessera_control
from tessera_control import compute_vendors
from tessera_control.compute_vendor_errors import ComputeVendorError
from tessera_control.compute_vendor_fixture import ScriptedFailure, json_reply
from tessera_control.compute_vendor_ledger import LaunchLedger
from tessera_control.compute_vendor_receipts import verify_chain
from tessera_control.compute_vendors import CostObservation, parse_utc

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "compute_vendor_live"
sys.path.insert(0, str(SCRIPTS))
try:
    live = importlib.import_module("_common")
    HARNESS = {
        name: importlib.import_module(f"{name}_live").HARNESS
        for name in ("runpod", "vast", "modal", "lambda")
    }
finally:
    sys.path.remove(str(SCRIPTS))

VENDORS = tuple(HARNESS)
NINE = [f"A{number}" for number in range(1, 10)]
RUNS_FOR_SECONDS = 45  # what the second workload's command does before it exits


class BilledRunPod(RunPodWorld):
    """RunPod with a bill, whose hourly record is there from the start."""

    billed_usd = 0.07

    def __init__(self, operator_limits):
        # Beside the pods, whose fields are all sent as JSON.
        self.exits, self.began = {}, {}
        super().__init__(operator_limits)

    def _answer(self, request):
        if request.path == "/v2/billing/pods":
            record = {"podId": dict(request.query)["podId"], "totalAmount": self.billed_usd}
            return json_reply(200, {"records": [record]})
        return super()._answer(request)

    def _create(self, body):
        row = super()._create(body)
        self.exits[row["id"]] = f"exit {live.EXPECTED_EXIT_CODE}" in json.dumps(body)
        return row


class Bench:
    """One script, run in this process over its synthetic vendor."""

    def __init__(self, path, vendor):
        self.vendor, self.path = vendor, path
        self.exit_code = live.EXPECTED_EXIT_CODE
        self.native_stop = True
        self.state = path / "state"
        self.opened = 0
        extra = {}
        if vendor == "runpod":
            self.world, self.gpu = BilledRunPod(limits()), RUNPOD_GPU
        elif vendor == "vast":
            extra = {"reserve_cents": 5, "allow_caller_watchdog_deadline": True}
            self.world, self.gpu = VastHarness().world(**extra), "RTX_4090"
        elif vendor == "modal":
            self.world, self.gpu = ModalHarness().world(), MODAL_GPU
            self.world.set_rate("0.10")
        else:
            extra = {"allow_caller_watchdog_deadline": True}
            self.world, self.gpu = LambdaHarness().world(), LAMBDA_GPU
        self.clock = self.world.clock
        entry = {
            "vendor": vendor,
            "enabled": True,
            "credential": {"source": "file", "path": str(path / "absent-key")},
            "limits": {
                "max_hourly_rate_cents": 300,
                "max_launch_cents": 2000,
                "max_runtime_seconds": 14400,
                **extra,
            },
        }
        self.config = path / "vendors.json"
        self.config.write_text(
            json.dumps({"schema": "tessera.compute-vendors.v1", "vendors": [entry]})
        )
        self.config.chmod(0o600)

    def open(self, entry, *, clock):
        self.opened += 1
        return self.world.adapter

    def sleep(self, seconds):
        self.clock.sleep(seconds)
        self.advance_vendor()

    def advance_vendor(self):
        """What the vendor does by itself while time passes."""
        now = self.clock.now()
        if self.vendor == "runpod":
            for pod_id, pod in self.world.workloads.items():
                if pod["status"] == "PROVISIONING":
                    pod["status"] = "RUNNING"
                    self.world.began[pod_id] = now
                if pod["status"] != "RUNNING":
                    continue
                age = now - self.world.began[pod_id]
                if self.world.exits[pod_id] and age >= timedelta(seconds=RUNS_FOR_SECONDS):
                    self.world.set_exit(pod_id, self.exit_code)
                elif self.native_stop and now >= parse_utc(pod["stopAt"]):
                    self.world.set_exit(pod_id, None)
        elif self.vendor == "vast":
            for row in self.world.workloads.values():
                if row["actual_status"] is None:
                    row["actual_status"] = "running"
        elif self.vendor == "modal":
            client = self.world.client
            for payload, (sandbox_id, row) in zip(
                client.payloads, list(client.sandboxes.items()), strict=True
            ):
                if row["finished_at"] is not None:
                    continue
                row["state"] = "running"
                age = now - parse_utc(row["created_at"])
                exits = f"exit {live.EXPECTED_EXIT_CODE}" in json.dumps(payload["command"])
                if exits and age >= timedelta(seconds=RUNS_FOR_SECONDS):
                    client.finish(sandbox_id, "failed", self.exit_code)
                elif now >= parse_utc(row["deadline_at"]):
                    client.finish(sandbox_id, "timeout", 124)

    @property
    def created(self):
        operations = {
            "runpod": "create_pod",
            "vast": "create_instance",
            "modal": "create_sandbox",
            "lambda": "launch_instance",
        }
        return [item for item in self.world.requests if item.operation == operations[self.vendor]]

    @property
    def alive(self):
        """The workloads that still cost money at the vendor."""
        if self.vendor == "modal":
            rows = self.world.client.sandboxes
            return [key for key, row in rows.items() if row["finished_at"] is None]
        rows = self.world.workloads
        return [key for key, row in rows.items() if row.get("status") != "terminated"]

    def main(self, *arguments):
        return live.main(
            HARNESS[self.vendor],
            list(arguments),
            opener=self.open,
            now=self.clock.now,
            sleep=self.sleep,
            clock=self.clock.monotonic,
        )

    def inputs(self):
        return [
            *("--config", str(self.config), "--state-directory", str(self.state)),
            *("--image", IMAGE, "--gpu-id", self.gpu),
        ]

    def run(self, *extra, cents=50):
        confirm = ("--run", "--confirm", f"spend-up-to-{cents}c", "--max-cents", str(cents))
        return self.main(*confirm, *self.inputs(), *extra)

    def receipt(self):
        (path,) = self.state.glob("live-*.json")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        return json.loads(path.read_text())


@pytest.fixture
def bench(tmp_path):
    return lambda vendor: Bench(tmp_path, vendor)


def statuses(receipt):
    return {name: item["status"] for name, item in receipt["checks"].items()}


def check_assumptions(receipt):
    """All nine, each with its statement and an explicit verdict."""
    assert sorted(receipt["assumptions"]) == NINE
    for key, item in receipt["assumptions"].items():
        assert item["assumption"] == live.ASSUMPTIONS[key][1] and item["detail"]
        assert item["status"] in ("verified", "unverified")
    return {key for key, item in receipt["assumptions"].items() if item["status"] == "verified"}


# -- a dry run is the default ------------------------------------------------------------------


@pytest.fixture
def sealed(monkeypatch):
    """Anything that a dry run or a refusal must not do ends the test."""

    def forbidden(name):
        def fail(*_, **__):
            pytest.fail(f"{name} was used")

        return fail

    monkeypatch.setattr(socket, "socket", forbidden("the network"))
    monkeypatch.setattr(socket, "create_connection", forbidden("the network"))
    monkeypatch.setattr(socket, "getaddrinfo", forbidden("the network"))
    monkeypatch.setattr(
        "tessera_control.compute_vendor_secrets.resolve_credential", forbidden("a credential")
    )
    monkeypatch.setattr(compute_vendors, "open_vendor", forbidden("a vendor"))
    monkeypatch.setattr(live, "load_vendors_file", forbidden("the operator file"))
    monkeypatch.setattr(live, "LaunchLedger", forbidden("the ledger"))
    return forbidden("a vendor")


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("given", ["nothing", "inputs", "confirmed"])
def test_the_default_is_a_dry_run_that_touches_nothing(bench, sealed, capsys, vendor, given):
    one = bench(vendor)
    arguments = {
        "nothing": [],
        "inputs": one.inputs(),
        # A confirmation without --run is not permission.
        "confirmed": [*one.inputs(), "--confirm", "spend-up-to-10c"],
    }[given]
    assert live.main(HARNESS[vendor], arguments, opener=sealed) == 0
    captured = capsys.readouterr()
    plan = json.loads(captured.out)
    assert (plan["vendor_id"], plan["dry_run"], plan["evidence_class"]) == (vendor, True, "dry_run")
    assert (plan["max_cents"], plan["confirm_to_run"]) == (10, "spend-up-to-10c")
    assert f"separate go-ahead for {vendor}" in plan["requires"]
    assert set(statuses(plan).values()) == {"unverified"}
    assert check_assumptions(plan) == set()
    assert "no network call was made and no credential was read" in captured.err
    assert not one.state.exists()


@pytest.mark.parametrize("vendor", VENDORS)
def test_each_script_runs_as_a_file(tmp_path, vendor):
    source = str(Path(tessera_control.__file__).resolve().parents[1])
    done = subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / f"{vendor}_live.py")],
        env={**os.environ, "PYTHONPATH": source},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    plan = json.loads(done.stdout)
    assert (plan["vendor_id"], plan["dry_run"]) == (vendor, True)
    assert list(tmp_path.iterdir()) == []


# -- permission to spend -----------------------------------------------------------------------


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize(
    "confirm",
    [
        None,
        "",
        "yes",
        "10",
        "spend-up-to-10",
        "spend-up-to-11c",
        "spend-up-to-010c",
        "Spend-Up-To-10c",
        "spend-up-to-10c ",
        "spend-up-to-Nc",
    ],
)
def test_only_the_exact_confirmation_is_accepted(bench, sealed, capsys, vendor, confirm):
    one = bench(vendor)
    arguments = ["--run", "--max-cents", "10", *one.inputs()]
    if confirm is not None:
        arguments += ["--confirm", confirm]
    assert live.main(HARNESS[vendor], arguments, opener=sealed) == live.EXIT_REFUSED
    captured = capsys.readouterr()
    assert "--confirm must be exactly 'spend-up-to-10c'" in captured.err
    assert captured.out == "" and not one.state.exists()


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("cents", [51, 1000, 0, -5])
@pytest.mark.parametrize("run", [True, False])
def test_a_ceiling_outside_the_hard_cap_is_refused(bench, sealed, capsys, vendor, cents, run):
    assert live.HARD_CEILING_CENTS == 50
    arguments = [f"--max-cents={cents}", "--confirm", f"spend-up-to-{cents}c"]
    arguments += [*bench(vendor).inputs(), *(["--run"] if run else [])]
    assert live.main(HARNESS[vendor], arguments, opener=sealed) == live.EXIT_REFUSED
    assert "--max-cents must be 1 to 50" in capsys.readouterr().err


def test_a_confirmed_run_still_needs_its_inputs(sealed, capsys):
    arguments = ["--run", "--confirm", "spend-up-to-10c"]
    assert live.main(HARNESS["vast"], arguments, opener=sealed) == live.EXIT_REFUSED
    error = capsys.readouterr().err
    for name in ("--config", "--state-directory", "--image", "--gpu-id"):
        assert name in error


def test_a_directory_with_an_open_launch_is_refused(bench, capsys):
    one = bench("runpod")
    one.state.mkdir(mode=0o700)
    with LaunchLedger(one.state / "launches.sqlite") as ledger:
        ledger.record_binding(
            live.bind_launch("runpod", "earlier", 0, one.world.spec(), now=one.clock.now())
        )
    assert one.run() == live.EXIT_REFUSED
    assert "an earlier run left open launches" in capsys.readouterr().err
    assert one.opened == 0 and one.world.requests == []


# -- a whole run over a synthetic vendor -------------------------------------------------------


def test_a_runpod_run_covers_all_four_checks(bench, capsys):
    one = bench("runpod")
    assert one.run("--billing-wait-seconds", "14400") == 0
    captured = capsys.readouterr()
    receipt = one.receipt()
    assert json.loads(captured.out) == receipt
    assert receipt["schema"] == live.RECEIPT_SCHEMA
    # A synthetic vendor can never leave live evidence.
    assert (receipt["dry_run"], receipt["evidence_class"]) == (False, "synthetic")
    assert (receipt["failure"], receipt["settled"]) == (None, True)
    assert statuses(receipt) == dict.fromkeys(live.CHECKS, "verified")
    assert "the vendor had stopped it by itself" in receipt["checks"]["deadline_watchdog"]["detail"]
    assert "the vendor reported 7" in receipt["checks"]["exit_code"]["detail"]
    assert "billed 7 cents" in receipt["checks"]["billed_cost"]["detail"]
    assert check_assumptions(receipt) == {"A1", "A3"}
    # Two workloads, one of them for the replayed launch too, and both are gone.
    assert len(one.created) == 2 and one.alive == []
    assert 0 < receipt["committed_exposure_cents"] <= 50
    first, second = receipt["launches"]
    assert {first["ledger_state"], second["ledger_state"]} == {"settled"}
    assert first["settlement"]["reason"] == "deadline"
    assert first["settlement"]["settled_by"] == "compute-vendor-watchdog"
    assert second["settlement"]["settled_by"] == "live-harness"
    for launch in (first, second):
        token = launch["workload_name"].removeprefix("tsr-")
        lines = (one.state / "receipts" / f"{token}.jsonl").read_text().splitlines()
        assert verify_chain(lines) == len(lines)
        assert json.loads(lines[-1])["digest"] == launch["receipt_chain_digest"]
    assert CREDENTIAL not in captured.out + captured.err


@pytest.mark.parametrize("vendor", ["vast", "modal", "lambda"])
def test_the_other_vendors_run_with_what_they_support(bench, vendor):
    one = bench(vendor)
    assert one.run() == 0
    receipt = one.receipt()
    exit_code = "verified" if vendor == "modal" else "unsupported"
    assert statuses(receipt) == {
        "lost_create_recovery": "verified",
        "deadline_watchdog": "verified",
        "exit_code": exit_code,
        "billed_cost": "unsupported",
    }
    assert (receipt["failure"], receipt["settled"], one.alive) == (None, True, [])
    assert len(one.created) == (2 if vendor == "modal" else 1)
    assert receipt["launches"][0]["settlement"]["reason"] == "deadline"
    # Only the four things one short Vast.ai run can show, and none about another vendor. The
    # synthetic offer's total is not its base price plus the disk, so A5 stays open.
    assert check_assumptions(receipt) == ({"A4", "A6"} if vendor == "vast" else set())
    assert MODAL_CREDENTIAL not in json.dumps(receipt)


def test_the_vast_storage_price_is_verified_when_the_total_includes_it(bench):
    one = bench("vast")
    one.world.rate = round(0.4 + 0.15 * 20 / 730, 6)
    assert one.run() == 0
    assert check_assumptions(one.receipt()) == {"A4", "A5", "A6"}


# -- lost creates ------------------------------------------------------------------------------


def test_a_created_workload_that_is_never_listed_is_removed_by_its_id(bench):
    """The name does not find it. A sweep by name alone would call it gone and leave it billing."""
    one = bench("vast")
    answer = one.world._answer

    def hides_labels(request):
        if "label" in dict(request.query).get("select_filters", ""):
            return json_reply(200, vast_list())
        return answer(request)

    one.world._answer = hides_labels
    assert one.run() == live.EXIT_FAILED
    receipt = one.receipt()
    assert receipt["failure"] == "a created workload was not found again"
    recovery = receipt["checks"]["lost_create_recovery"]
    assert (recovery["status"], recovery["contradicted"]) == ("unverified", True)
    assert receipt["assumptions"]["A6"]["contradicted"] is True
    assert one.alive == [] and receipt["settled"] is True
    assert receipt["launches"][0]["external_id"] == "501"
    assert len(one.created) == 1


def test_a_failed_second_launch_keeps_its_id_for_the_cleanup(bench):
    """Its rollback is unproved and the name never finds it: only the id shows it still exists."""
    one = bench("runpod")
    launch = one.world.adapter.launch
    lost = []

    def second_fails(*arguments):
        result = launch(*arguments)
        if len(one.created) == 2:
            lost.append(result.external_id)
            raise ComputeVendorError(
                "vendor_internal",
                "server_error",
                vendor_id="runpod",
                operation="launch",
                external_id=result.external_id,
                effect_unknown=True,
            )
        return result

    find = one.world.adapter.find
    one.world.adapter.launch = second_fails
    one.world.adapter.find = lambda name: () if lost else find(name)
    assert one.run() == live.EXIT_FAILED
    receipt = one.receipt()
    assert [item["external_id"] for item in receipt["launches"]][1:] == lost
    assert (receipt["settled"], one.alive) == (True, [])


def test_a_name_that_finds_nothing_does_not_prove_a_known_id_gone(bench):
    one = bench("vast")
    adapter = one.world.adapter

    def broken(external_id):
        raise ComputeVendorError(
            "vendor_internal", "server_error", vendor_id="vast", operation="delete"
        )

    find = adapter.find
    adapter.cleanup = broken
    adapter.find = lambda name: () if one.created else find(name)
    assert one.run() == live.EXIT_UNSETTLED
    receipt = one.receipt()
    assert receipt["settled"] is False and len(one.alive) == 1
    assert receipt["launches"][0]["ledger_state"] == "uncertain"


def test_a_refused_create_leaves_everything_unverified(bench):
    one = bench("runpod")
    one.world.fail_next("create", ScriptedFailure(401))
    assert one.run() == live.EXIT_FAILED
    receipt = one.receipt()
    assert "credential_rejected" in receipt["failure"]
    assert set(statuses(receipt).values()) == {"unverified"}
    assert check_assumptions(receipt) == set()
    assert (receipt["settled"], one.alive) == (True, [])


def test_both_quotes_together_stay_within_the_ceiling(bench):
    one = bench("runpod")
    assert one.run() == 0
    first = one.receipt()["committed_exposure_cents"] // 2
    path = one.path / "second"
    path.mkdir(mode=0o700)
    two = Bench(path, "runpod")
    assert two.run(cents=first + 1) == live.EXIT_FAILED
    receipt = two.receipt()
    assert "per_launch_cap_exceeded" in receipt["failure"]
    assert len(two.created) == 1 and two.alive == []
    assert statuses(receipt)["exit_code"] == "unverified"


# -- what a check must notice ------------------------------------------------------------------


@pytest.mark.parametrize(("code", "contradicted"), [(0, True), (137, True), (None, False)])
def test_another_exit_code_is_not_verified(bench, code, contradicted):
    one = bench("runpod")
    one.exit_code = code
    assert one.run() == live.EXIT_FAILED
    check = one.receipt()["checks"]["exit_code"]
    assert (check["status"], check.get("contradicted", False)) == ("unverified", contradicted)
    assert one.alive == []


def test_a_vendor_that_misses_its_own_deadline_is_noted(bench):
    one = bench("runpod")
    one.native_stop = False
    assert one.run() == 0
    check = one.receipt()["checks"]["deadline_watchdog"]
    assert check["status"] == "verified"  # the watchdog removed it
    assert "the vendor had not stopped it" in check["detail"]


def test_a_bill_above_the_quote_contradicts_the_quote(bench):
    one = bench("runpod")
    one.world.billed_usd = 5
    assert one.run("--billing-wait-seconds", "14400") == 0
    check = one.receipt()["checks"]["billed_cost"]
    assert (check["status"], check["contradicted"]) == ("unverified", True)


def test_a_bill_that_may_still_grow_is_not_verified(bench):
    one = bench("runpod")
    assert one.run() == 0  # the bill alone does not fail a run: it comes hours later
    receipt = one.receipt()
    assert receipt["checks"]["billed_cost"]["status"] == "unverified"
    assert "final: False" in receipt["checks"]["billed_cost"]["detail"]
    assert receipt["assumptions"]["A3"]["status"] == "unverified"


def test_billing_buckets_that_change_after_two_hours_contradict_the_assumption():
    def reading(age, cents):
        return age, CostObservation(None, None, None, cents, "vendor_billed", False, False)

    evidence = live.Evidence(disk_gb=20, billing=[reading(7200, 7), reading(10800, 9)])
    verdict = live.assumptions(HARNESS["runpod"], evidence)["A3"]
    assert (verdict["status"], verdict["contradicted"]) == ("unverified", True)


def test_a_workload_that_cannot_be_removed_is_reported_by_name(bench, capsys):
    one = bench("vast")
    one.world.fail_next("delete", ScriptedFailure(500), times=99)
    assert one.run() == live.EXIT_UNSETTLED
    receipt = one.receipt()
    assert receipt["settled"] is False and one.alive == ["501"]
    launch = receipt["launches"][0]
    assert launch["ledger_state"] == "cleanup_pending"  # the watchdog can go on with it
    error = capsys.readouterr().err
    assert "NOT SETTLED" in error and launch["workload_name"] in error
