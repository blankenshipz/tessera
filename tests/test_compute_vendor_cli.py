"""Operator commands, over synthetic vendors only."""

from __future__ import annotations

import json
import os
import signal

import pytest
from compute_vendor_payloads import CREDENTIAL, IMAGE, RUNPOD_GPU, RunPodHarness

from tessera_control import compute_vendor_cli as cli
from tessera_control.compute_vendor_fixture import ScriptedFailure
from tessera_control.compute_vendor_receipts import verify_chain


class Bench:
    def __init__(self, tmp_path):
        self.config = tmp_path / "vendors.json"
        limits = {
            "max_hourly_rate_cents": 300,
            "max_launch_cents": 2000,
            "max_runtime_seconds": 14400,
        }
        entry = {
            "vendor": "runpod",
            "enabled": True,
            "credential": {"source": "file", "path": str(tmp_path / "absent-key")},
            "limits": limits,
        }
        self.config.write_text(
            json.dumps({"schema": "tessera.compute-vendors.v1", "vendors": [entry]})
        )
        self.config.chmod(0o600)
        self.receipts = tmp_path / "receipts"
        self.world = RunPodHarness().world()
        self.on_sleep = lambda: self.set_all("RUNNING")

    def set_all(self, status):
        for pod in self.world.workloads.values():
            pod["status"] = status

    def sleep(self, seconds):
        self.world.clock.sleep(seconds)
        self.on_sleep()

    def run(self, command, *arguments):
        return cli.main(
            [command, "--config", str(self.config), *arguments],
            opener=lambda entry, clock: self.world.adapter,
            now=self.world.clock.now,
            sleep=self.sleep,
            clock=self.world.clock.monotonic,
        )

    def live(self, *extra, cents="500"):
        return self.run(
            "live-check",
            *("--vendor", "runpod", "--image", IMAGE, "--gpu-id", RUNPOD_GPU),
            *("--max-cents", cents, "--receipts", str(self.receipts), *extra),
        )

    @property
    def mutating(self):
        return [item.operation for item in self.world.requests if item.mutating]

    def kinds(self):
        (path,) = self.receipts.iterdir()
        lines = path.read_text().splitlines()
        assert verify_chain(lines) == len(lines)
        return [json.loads(line)["kind"] for line in lines]


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


def test_list_reads_no_credential_and_no_network(bench, capsys):
    # The credential file does not exist: reading it would fail.
    assert bench.run("list") == 0
    out = capsys.readouterr().out
    rows = {row["vendor_id"]: row for row in json.loads(out)["vendors"]}
    assert rows["runpod"]["enabled"] and "absent-key" not in out
    assert bench.world.requests == []


def test_the_default_opener_reads_the_configured_credential(bench, capsys):
    assert cli.main(["check", "--config", str(bench.config), "--vendor", "runpod"]) == 1
    error = capsys.readouterr().err
    assert "credential unavailable" in error and "absent-key" not in error


def test_check_catalog_and_quote_only_read(bench, capsys):
    vendor = ("--vendor", "runpod")
    assert bench.run("check", *vendor) == 0
    assert bench.run("catalog", *vendor, "--tier", "vram_24") == 0
    assert "$0.69/h" in capsys.readouterr().out
    assert bench.run("catalog", *vendor, "--json") == 0
    assert json.loads(capsys.readouterr().out)[0]["hourly_rate_usd"] == "0.69"
    arguments = ("--image", IMAGE, "--gpu-id", RUNPOD_GPU, "--max-runtime-seconds", "600")
    assert bench.run("quote", *vendor, *arguments, "--disk-gb", "20") == 0
    assert json.loads(capsys.readouterr().out)["max_exposure_cents"] > 0
    assert bench.mutating == []


def test_live_check_is_a_dry_run_without_execute(bench, capsys):
    assert bench.live() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["receipt_chain_digest"]
    assert bench.mutating == [] and bench.kinds() == ["quote", "launch_plan"]


def test_live_check_executes_and_removes(bench, capsys):
    assert bench.live("--execute") == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert (out["last_state"], out["settled"], out["failure"]) == ("running", True, None)
    assert bench.mutating == ["create_pod", "stop_pod", "delete_pod"]
    assert bench.world.workloads == {}
    assert bench.kinds() == [
        *("quote", "launch_intent", "launch", "observe", "stop", "cleanup"),
    ]
    assert CREDENTIAL not in captured.out + captured.err


def test_a_cap_refusal_creates_nothing(bench, capsys):
    assert bench.live("--execute", cents="1") == 1
    assert "per_launch_cap_exceeded" in capsys.readouterr().out
    assert bench.mutating == []


def test_cleanup_runs_when_the_poll_raises(bench, capsys):
    def explode():
        bench.on_sleep = lambda: None
        raise RuntimeError("poll broke")

    bench.on_sleep = explode
    assert bench.live("--execute") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["settled"] is True and out["failure"] == "RuntimeError"
    assert bench.world.workloads == {}


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_cleanup_runs_on_a_signal(bench, capsys, number):
    before = signal.getsignal(number)

    def interrupt():
        bench.on_sleep = lambda: None
        os.kill(os.getpid(), number)

    bench.on_sleep = interrupt
    assert bench.live("--execute") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["settled"] is True and out["failure"] == "interrupted"
    assert bench.world.workloads == {}
    assert signal.getsignal(number) == before


def test_a_lost_create_reply_is_swept_by_name(bench, capsys):
    bench.world.lose_next_create_reply()
    assert bench.live("--execute") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["settled"] is True and "timeout_sent" in out["failure"]
    assert bench.world.workloads == {}


def test_a_failed_delete_is_tried_once_more_by_name(bench, capsys):
    bench.world.fail_next("delete", ScriptedFailure(500))
    assert bench.live("--execute") == 0
    assert json.loads(capsys.readouterr().out)["settled"] is True
    assert bench.mutating.count("delete_pod") == 2


def test_an_unsettled_check_says_so_and_names_the_workload(bench, capsys):
    bench.world.fail_next("delete", ScriptedFailure(500), times=9)
    assert bench.live("--execute") == cli.EXIT_UNSETTLED
    captured = capsys.readouterr()
    assert json.loads(captured.out)["settled"] is False
    assert "NOT SETTLED: remove workload pod1" in captured.err


def test_the_wait_for_running_is_bounded(bench, capsys):
    bench.on_sleep = lambda: None
    assert bench.live("--execute", "--max-runtime-seconds", "3600") == 1
    assert json.loads(capsys.readouterr().out)["last_state"] == "provisioning"
    assert bench.world.clock.elapsed < cli.RUNNING_WAIT_SECONDS + 200
    assert bench.world.workloads == {}


def test_the_deadline_leads_to_a_removal_not_a_stop(bench, capsys):
    bench.on_sleep = lambda: bench.world.clock.advance(1500)
    # Time jumps past the deadline while the poll sleeps, before the wait itself runs out.
    monotonic = bench.world.clock.monotonic
    bench.world.clock.monotonic = lambda: min(monotonic(), cli.POLL_SECONDS)
    assert bench.live("--execute") == 1
    assert json.loads(capsys.readouterr().out)["settled"] is True
    assert bench.mutating == ["create_pod", "stop_pod", "delete_pod"]
    assert bench.world.workloads == {}


@pytest.mark.parametrize(
    "arguments",
    [
        ["live-check", "--config", "/x", "--vendor", "runpod"],
        ["launch", "--config", "/x"],
        ["list"],
        ["catalog", "--config", "/x", "--vendor", "runpod", "--tier", "huge"],
    ],
)
def test_usage_errors(arguments, capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main(arguments)
    assert caught.value.code == cli.EXIT_USAGE


@pytest.mark.parametrize("command", ["sh -c true", "[]", "[1]", "{}"])
def test_the_command_is_a_json_list(bench, command):
    with pytest.raises(SystemExit):
        bench.live("--command", command)


def test_a_missing_file_or_vendor_is_an_error(bench, capsys):
    assert cli.main(["list", "--config", "/nonexistent/vendors.json"]) == 1
    assert bench.run("check", "--vendor", "vast") == 1
    assert "not configured" in capsys.readouterr().err
