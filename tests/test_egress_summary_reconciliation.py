"""Control-side egress reconciliation, and the network-none check without Docker."""

import errno
import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_sandbox_egress_control import POLICY, Harness, _journal

from tessera_control.egress_journal import (
    EVENT_TYPE,
    MAX_JOURNAL_BYTES,
    MAX_LISTED_MISMATCHES,
    MISMATCH_EVENT_TYPE,
    EgressJournalStore,
    expected_egress_summary,
    reconcile_egress_summary,
    record_egress_journal,
)
from tessera_control.store import Conflict, Forbidden, NotFound, StoreError, _connect
from tessera_worker.egress_proxy import MAX_SUMMARY_DESTINATIONS, summarize_journal_bytes


def row(host="example.org", decision="allow", up=0, down=0, **extra):
    return {
        "host": host,
        "port": 443,
        "decision": decision,
        "bytes_up": up,
        "bytes_down": down,
        **extra,
    }


ROWS = [row(up=4, down=40), row(up=6, down=50), row("evil.example.net", "deny")]


def raw(rows):
    return b"".join(json.dumps(item).encode() + b"\n" for item in rows)


def kinds(result):
    return [item["kind"] for item in result["mismatches"]]


# ---- the pure comparison -----------------------------------------------------------------------


def test_the_same_journal_matches_as_rows_or_bytes():
    summary = _journal()["summary"]
    for evidence in (ROWS, raw(ROWS)):
        result = reconcile_egress_summary(summary, evidence, POLICY)
        assert result["status"] == "matched" and result["mismatches"] == []
        assert result["reported_totals"] == result["expected_totals"]


def test_bytes_and_connection_differences_are_itemised():
    result = reconcile_egress_summary(_journal()["summary"], [*ROWS, row(up=1, down=2)])
    assert result["status"] == "mismatched" and result["mismatch_count"] == 4
    totals = {i["field"]: (i["reported"], i["expected"]) for i in result["mismatches"][:3]}
    assert totals == {
        "connections_allowed": (2, 3),
        "bytes_up": (10, 11),
        "bytes_down": (90, 92),
    }
    destination = result["mismatches"][3]
    assert destination["kind"] == "destination_counts" and destination["host"] == "example.org"
    assert destination["reported"]["connections"] == 2
    assert destination["expected"]["connections"] == 3


def test_undeclared_and_invented_destinations():
    summary = _journal()["summary"]
    missing = reconcile_egress_summary(summary, [*ROWS, row("hidden.example", "deny")])
    entry = next(i for i in missing["mismatches"] if i["kind"] == "destination_missing")
    assert entry["host"] == "hidden.example" and "reported" not in entry
    extra = reconcile_egress_summary(summary, ROWS[:2])
    entry = next(i for i in extra["mismatches"] if i["kind"] == "destination_extra")
    assert entry["host"] == "evil.example.net" and "expected" not in entry


def test_a_denial_reported_for_an_allowed_connection_is_one_decision_difference():
    rows = [*ROWS[:2], row("evil.example.net", "allow", up=7)]
    result = reconcile_egress_summary(_journal()["summary"], rows, POLICY)
    assert kinds(result) == ["total", "total", "total", "decision", "outside_allowlist"]
    entry = result["mismatches"][3]
    assert (entry["decision"], entry["expected_decision"]) == ("deny", "allow")


def test_unclosed_tunnels_are_compared():
    rows = [*ROWS, row(reason="opened", tunnel="t1")]
    result = reconcile_egress_summary(_journal()["summary"], rows)
    assert "connections_unclosed" in {i.get("field") for i in result["mismatches"]}


def test_equal_totals_do_not_hide_a_swapped_destination():
    rows = [*ROWS[:2], row("other.example.net", "deny")]
    result = reconcile_egress_summary(_journal()["summary"], rows)
    assert sorted(kinds(result)) == ["destination_extra", "destination_missing"]


def test_the_list_is_bounded_and_the_count_is_not():
    rows = [row(f"h{n}.example", "deny") for n in range(MAX_LISTED_MISMATCHES + 20)]
    result = reconcile_egress_summary(_journal()["summary"], rows)
    assert len(result["mismatches"]) == MAX_LISTED_MISMATCHES
    assert result["mismatch_count"] > MAX_LISTED_MISMATCHES + 20


def test_a_destination_past_the_proxy_summary_bound_is_still_checked():
    # Busier destinations fill the proxy's list; the last one is allowed but not approved.
    rows = [row(f"h{n:04}.example", "deny") for n in range(MAX_SUMMARY_DESTINATIONS)] * 2
    rows.append(row("tail.example", reason="opened", tunnel="t1"))
    rows.append(row("tail.example", up=3, tunnel="t1"))
    cut = summarize_journal_bytes(raw(rows))
    assert "tail.example" not in {item["host"] for item in cut["destinations"]}
    expected = expected_egress_summary(rows)
    assert len(expected["destinations"]) == MAX_SUMMARY_DESTINATIONS + 1
    assert expected["connections_unclosed"] == 0 and expected["bytes_up"] == 3
    result = reconcile_egress_summary(expected, rows, POLICY)
    assert kinds(result) == ["outside_allowlist"]
    assert result["mismatches"][0]["host"] == "tail.example"


@pytest.mark.parametrize(
    "rows", [b"x" * (MAX_JOURNAL_BYTES + 1), [5], [row(["unhashable"])], [row(up=float("inf"))]]
)
def test_evidence_that_is_not_a_bounded_journal_is_refused(rows):
    with pytest.raises(StoreError):
        expected_egress_summary(rows)


# ---- recorded evidence -------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path):
    return Harness(tmp_path, {"egress": POLICY})


def report(world, rows):
    """The worker reports the fixed two-destination summary beside this journal's digest."""
    response = world.post(_journal(journal_sha256=hashlib.sha256(raw(rows)).hexdigest()))
    assert response.status_code == 201, response.text
    assert "reconciliation" not in response.json()
    return response


def events(world, kind):
    with _connect(world.state / "tessera.sqlite3") as connection:
        return [
            json.loads(item["payload_json"])
            for item in connection.execute(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", (kind,)
            )
        ]


def reconcile(world, rows, key="reconcile", actor=None):
    store = EgressJournalStore(world.state)
    return store.reconcile_egress_journal(
        actor or world.owner,
        world.operation_id,
        key,
        rows if isinstance(rows, bytes) else raw(rows),
    )[1]


def test_a_matching_summary_records_no_event(world):
    report(world, ROWS)
    assert reconcile(world, ROWS)["status"] == "matched"
    assert events(world, MISMATCH_EVENT_TYPE) == []


def test_a_false_summary_records_one_structured_event_and_keeps_the_original(world):
    rows = [*ROWS, row("hidden.example", "deny")]
    report(world, rows)
    original = events(world, EVENT_TYPE)
    result = reconcile(world, rows)
    assert result["status"] == "mismatched"
    assert events(world, MISMATCH_EVENT_TYPE) == [result]
    assert result["operation_id"] == world.operation_id
    assert result["journal_sha256"] == result["evidence_sha256"]
    assert result["evidence_digest_bound"] is True
    assert result["expected_totals"]["connections_denied"] == 2
    # A replay and a second request over the same evidence add nothing.
    assert reconcile(world, rows) == result
    assert reconcile(world, rows, key="again") == result
    assert len(events(world, MISMATCH_EVENT_TYPE)) == 1
    assert events(world, EVENT_TYPE) == original


def test_only_the_committed_journal_and_a_person_can_reconcile(world):
    with pytest.raises(NotFound):
        reconcile(world, ROWS)
    report(world, ROWS)
    with pytest.raises(Conflict, match="digest"):
        reconcile(world, ROWS[:1], key="other-bytes")
    with pytest.raises((Forbidden, NotFound)):
        reconcile(world, ROWS, key="worker", actor=world.worker)
    assert events(world, MISMATCH_EVENT_TYPE) == []


def record(world, journal_sha256, rows):
    store = EgressJournalStore(world.state)
    with _connect(world.state / "tessera.sqlite3") as connection:
        connection.execute("BEGIN IMMEDIATE")
        operation = connection.execute(
            "SELECT * FROM external_operations WHERE operation_id=?", (world.operation_id,)
        ).fetchone()
        result = record_egress_journal(
            store,
            connection,
            world.worker,
            operation,
            journal_sha256,
            _journal()["summary"],
            POLICY,
            journal_rows=rows,
        )
        connection.execute("COMMIT")
    return result


@pytest.mark.parametrize("as_bytes", [False, True])
@pytest.mark.parametrize("rows,status", [(ROWS, "matched"), (ROWS[:1], "mismatched")])
def test_a_caller_that_holds_the_rows_reconciles_while_recording(world, rows, status, as_bytes):
    evidence = raw(rows) if as_bytes else rows
    result = record(world, hashlib.sha256(raw(rows)).hexdigest(), evidence)
    assert result["reconciliation"]["status"] == status
    # Parsed rows are not the committed bytes, and the result says so.
    assert result["reconciliation"]["evidence_digest_bound"] is as_bytes
    assert len(events(world, MISMATCH_EVENT_TYPE)) == (status == "mismatched")
    assert "reconciliation" not in events(world, EVENT_TYPE)[0]


def test_journal_bytes_that_are_not_the_committed_journal_record_nothing(world):
    with pytest.raises(Conflict, match="digest"):
        record(world, "c" * 64, raw(ROWS))
    assert events(world, EVENT_TYPE) == [] and events(world, MISMATCH_EVENT_TYPE) == []


# ---- scripts/check_agent_sandbox_network_none.py (synthetic Docker answers only) ---------------

SCRIPT = Path(__file__).parents[1] / "scripts/check_agent_sandbox_network_none.py"
IMAGE = "python@sha256:" + "a" * 64


@pytest.fixture
def check(monkeypatch):
    spec = importlib.util.spec_from_file_location("network_none_check", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def forbidden(*args, **kwargs):
        raise AssertionError("no process may start in this test")

    monkeypatch.setattr(module.subprocess, "run", forbidden)
    return module


def test_the_default_is_a_dry_run_that_claims_nothing(check, capsys, tmp_path):
    path = tmp_path / "receipt.json"
    assert check.main(["--image", IMAGE, "--receipt", str(path)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt == json.loads(path.read_text())
    assert path.stat().st_mode & 0o777 == 0o600
    assert receipt["mode"] == "dry-run" and receipt["verdict"] == "not_run"
    assert receipt["executed"] is False and receipt["platform_evidence"] is False
    assert "--network=none" in receipt["container_flags"]
    assert {item["result"] for item in receipt["checks"]} == {"not_run"}
    assert "docker" not in receipt and "container" not in receipt


@pytest.mark.parametrize("flag", ["--execute", "--run-live"])
def test_execute_without_docker_is_refused(check, monkeypatch, capsys, flag):
    monkeypatch.setattr(check.shutil, "which", lambda name: None)
    assert check.main(["--image", IMAGE, flag]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "docker CLI" in captured.err


def test_an_unpinned_image_or_an_existing_receipt_is_refused(check, tmp_path):
    assert check.main(["--image", "python:3.12"]) == 2
    path = tmp_path / "receipt.json"
    path.write_text("kept")
    assert check.main(["--image", IMAGE, "--receipt", str(path)]) == 2
    assert path.read_text() == "kept"


def observation(**changes):
    def tried(code):
        return [{"host": "h", "port": 1, "connected": False, "errno": code}]

    value = {
        "interfaces": ["lo"],
        "attempts": {
            "host_loopback": tried(errno.ECONNREFUSED),
            "lan": tried(errno.ENETUNREACH),
            "public_ip": tried(errno.ENETUNREACH),
        },
        "dns": {"name": "example.com", "resolved": False, "gaierror": -3},
    }
    for key, item in changes.items():
        if key in value["attempts"]:
            value["attempts"][key] = tried(item) if isinstance(item, int) else item
        else:
            value[key] = item
    return value


DETACHED = {"mode": "none", "networks": ["none"]}


@pytest.mark.parametrize(
    "changes,network,host_connections,verdict",
    [
        ({}, DETACHED, 0, "pass"),
        ({"public_ip": errno.ETIMEDOUT}, DETACHED, 0, "pass"),
        ({"interfaces": ["eth0", "lo"]}, DETACHED, 0, "fail"),
        ({"lan": errno.ECONNREFUSED}, DETACHED, 0, "fail"),
        ({"public_ip": [{"connected": True}]}, DETACHED, 0, "fail"),
        ({"public_ip": errno.EACCES}, DETACHED, 0, "undecided"),
        ({"lan": []}, DETACHED, 0, "undecided"),
        ({"dns": {"resolved": True}}, DETACHED, 0, "fail"),
        ({}, DETACHED, 1, "fail"),
        ({}, {"mode": "bridge", "networks": ["bridge"]}, 0, "fail"),
    ],
)
def test_the_verdict_follows_the_observation(check, changes, network, host_connections, verdict):
    checks, found = check.evaluate(observation(**changes), network, host_connections)
    assert found == verdict
    assert [item["name"] for item in checks] == list(check.CHECKS)


class FakeDocker:
    def __init__(self, output, *, image=0, removed=0, started="2026-01-01T00:00:00Z", hang=None):
        self.output, self.image, self.removed, self.calls = output, image, removed, []
        self.started, self.hang = started, hang

    def __call__(self, *args, timeout=None):
        self.calls.append(args)
        code, out = 0, ""
        if args[0] == self.hang:
            raise subprocess.TimeoutExpired("docker", 1)
        if args[0] == "version":
            out = "29.0 29.0"
        elif args[0] == "image":
            code = self.image
        elif args[0] == "create":
            out = "b" * 64 + "\n"
        elif args[0] == "start":
            if isinstance(self.output, Exception):
                raise self.output
            out = self.output
        elif args[0] == "inspect":
            out = '{"mode":"none","networks":{"none":{}}}'
            if "StartedAt" in args[2]:
                out = self.started
        elif args[0] == "rm":
            code = self.removed
        return SimpleNamespace(returncode=code, stdout=out, stderr="")


def test_execute_creates_one_isolated_container_and_removes_it_by_name(check):
    fake = FakeDocker(json.dumps(observation()))
    receipt = check.execute(IMAGE, ["10.0.0.1"], run=fake)
    assert receipt["verdict"] == "pass" and receipt["executed"] is True
    assert receipt["platform_evidence"] is False and receipt["container"]["removed"] is True
    created = [call for call in fake.calls if call[0] == "create"]
    assert len(created) == 1 and {"--network=none", "--pull=never"} <= set(created[0])
    assert fake.calls[-1] == ("rm", "--force", receipt["container"]["name"])


@pytest.mark.parametrize(
    "output", ["not json", subprocess.TimeoutExpired("docker", 1), json.dumps({"interfaces": []})]
)
def test_a_probe_that_did_not_report_is_undecided_and_still_cleaned_up(check, output):
    fake = FakeDocker(output)
    assert check.execute(IMAGE, [], run=fake)["verdict"] == "undecided"
    assert fake.calls[-1][0] == "rm"


@pytest.mark.parametrize(
    "started,executed", [("2026-01-01T00:00:00Z", True), ("0001-01-01T00:00:00Z", False)]
)
def test_a_timed_out_start_is_executed_only_if_the_container_started(check, started, executed):
    fake = FakeDocker(subprocess.TimeoutExpired("docker", 1), started=started)
    receipt = check.execute(IMAGE, [], run=fake)
    assert receipt["executed"] is executed and receipt["verdict"] == "undecided"


@pytest.mark.parametrize("hang", ["version", "image"])
def test_an_engine_that_does_not_answer_is_refused(check, hang):
    fake = FakeDocker("", hang=hang)
    with pytest.raises(check.CheckRefused, match="in time"):
        check.execute(IMAGE, [], run=fake)
    assert "create" not in {call[0] for call in fake.calls}


def test_a_container_left_behind_is_never_a_pass(check):
    receipt = check.execute(
        IMAGE, ["10.0.0.1"], run=FakeDocker(json.dumps(observation()), removed=1)
    )
    assert receipt["verdict"] == "undecided" and "action_needed" in receipt


def test_a_missing_image_is_refused_before_any_container(check):
    fake = FakeDocker("", image=1)
    with pytest.raises(check.CheckRefused, match="never pulls"):
        check.execute(IMAGE, [], run=fake)
    assert [call[0] for call in fake.calls] == ["version", "image"]
