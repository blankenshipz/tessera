"""A2A review items, ListTasks and audit follow-ups. Synthetic verifiers and collectors only."""

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

pytest.importorskip("a2a", reason="optional pinned A2A SDK is not installed")

import uvicorn  # noqa: E402
from a2a.utils.errors import InvalidParamsError  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from test_a2a_generated_store import ORIGIN as GENERATED_ORIGIN  # noqa: E402
from test_a2a_generated_store import pins as generated_pins  # noqa: E402
from test_a2a_peer import envelope  # noqa: E402

from tessera_agent import (  # noqa: E402
    a2a_reasoning_bridge,
    provenance_client,
    research_service,
)
from tessera_agent.a2a_reasoning_bridge import drain_outbox  # noqa: E402
from tessera_agent.provenance_client import DeliveryResult  # noqa: E402
from tessera_control import a2a_peer  # noqa: E402
from tessera_control.a2a_store import (  # noqa: E402
    UNKNOWN_ATTEMPTS_CAP,
    A2AStore,
    PeerConflict,
    PeerNotFound,
)

TOKEN_ENV = "TESSERA_A2A_LEFTOVERS_TOKEN"
VERSION = {"A2A-Version": "1.0"}
NOT_FOUND, INVALID, INTERNAL = -32001, -32602, -32603
ORIGIN = {
    "receiver_peer_id": "critic",
    "credential_id": "credential",
    "project_id": "project",
    "destination": "a2a:references",
}
MAPPING = {"tenant": "tenant", "sender_id": "agent", "project_id": "project"}


async def allow(identity, fence):
    return None


@pytest.fixture
def config(tmp_path):
    return {
        "public_url": "http://127.0.0.1:8771/",
        "control_url": "http://127.0.0.1:8765",
        "database": str(tmp_path / "peer.db"),
        "agent_id": "critic",
        "credential_id": "credential",
        "destination": "a2a:references",
        "model": "model",
        "control_token_env": TOKEN_ENV,
        "identities": {
            hashlib.sha256(token.encode()).hexdigest(): {
                "tenant": "tenant",
                "agent_id": agent,
                "project_id": project,
            }
            for token, agent, project in (
                ("first", "agent", "project"),
                ("second", "agent", "other-project"),
                ("third", "another-agent", "project"),
            )
        },
    }


class Peer:
    """One peer, called with the bearer of a chosen enrolled identity."""

    def __init__(self, config, verifier=allow):
        self.client = TestClient(a2a_peer.create_peer(config, verifier))

    def rpc(self, method, params, bearer="first"):
        return self.client.post(
            "/",
            headers={**VERSION, "Authorization": "Bearer " + bearer},
            json={"jsonrpc": "2.0", "id": "r", "method": method, "params": params},
        ).json()

    def send(self, message_id, *, bearer="first", task_id="", operation="submit", **extra):
        message = {
            "messageId": message_id,
            "role": "ROLE_USER",
            "taskId": task_id,
            "parts": [{"data": {**envelope(), "operation": operation}}],
        }
        return self.rpc("SendMessage", {"message": message, **extra}, bearer)

    def task(self, message_id, **kwargs):
        return self.send(message_id, **kwargs)["result"]["task"]


@pytest.fixture
def peer(config):
    return Peer(config)


# ---- 1a: another project's task does not exist -------------------------------------------------


@pytest.mark.parametrize("finish", [False, True])
def test_cross_project_calls_answer_exactly_as_for_an_unknown_task(peer, config, finish):
    task = peer.task("m1")
    if finish:
        peer.task("m2", task_id=task["id"], operation="result")
    before = A2AStore(config["database"]).get("tenant", "agent", task["id"])
    for method, unknown in (("GetTask", "no-such-task"), ("CancelTask", "no-such-task")):
        hidden = peer.rpc(method, {"id": task["id"]}, "second")
        assert hidden["error"]["code"] == NOT_FOUND
        assert hidden == peer.rpc(method, {"id": unknown}, "second")
    # A fresh message id, and the id the owner used: neither says the task is there.
    for message_id in ("fresh", "m1", "m2"):
        hidden = peer.send(message_id, bearer="second", task_id=task["id"], operation="result")
        assert hidden["error"]["code"] == NOT_FOUND
        assert hidden == peer.send(
            message_id, bearer="second", task_id="no-such-task", operation="result"
        )
    assert A2AStore(config["database"]).get("tenant", "agent", task["id"]) == before


def test_a_message_id_used_in_another_project_is_simply_new_here(peer):
    first = peer.task("shared")
    other = peer.task("shared", bearer="second")
    assert other["id"] != first["id"]
    # Each project keeps its own replay and its own conflict.
    assert peer.task("shared")["id"] == first["id"]
    assert peer.task("shared", bearer="second")["id"] == other["id"]
    changed = peer.send("shared", bearer="second", task_id=other["id"], operation="result")
    assert changed["error"]["code"] == INVALID


def test_store_scopes_by_project_but_still_reports_a_rebound_credential(tmp_path):
    store = A2AStore(tmp_path / "peer.db")
    task = store.send("tenant", "agent", "m1", envelope(), provenance_origin=ORIGIN)
    foreign = {**ORIGIN, "project_id": "other-project"}
    with pytest.raises(PeerNotFound):
        store.cancel("tenant", "agent", task["id"], provenance_origin=foreign)
    with pytest.raises(PeerConflict):
        store.cancel(
            "tenant", "agent", task["id"], provenance_origin={**ORIGIN, "credential_id": "new"}
        )


# ---- 1b: an unreadable control reply is an outage in both verifiers -----------------------------


REPLIES = [
    (lambda: httpx.Response(200, text="private not json"), INTERNAL),
    (lambda: httpx.Response(200, content=b"\xff\xfe\x00"), INTERNAL),
    (lambda: httpx.Response(200, json=["private"]), INTERNAL),
    (lambda: httpx.Response(503, text="private"), INTERNAL),
    (lambda: httpx.Response(429), INTERNAL),
    (httpx.ConnectError("private"), INTERNAL),
    (httpx.ReadTimeout("private"), INTERNAL),
    (lambda: httpx.Response(401, text="private"), INVALID),
    (lambda: httpx.Response(403, text="private"), INVALID),
]


@pytest.mark.parametrize("generated", [False, True], ids=["authority", "registered-output"])
@pytest.mark.parametrize("answer,code", REPLIES)
def test_both_verifiers_classify_control_replies_alike(
    config, monkeypatch, generated, answer, code
):
    def control(request):
        if isinstance(answer, Exception):
            raise answer
        return answer()

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(control), **kw)
    )
    monkeypatch.setenv(TOKEN_ENV, "synthetic")
    if generated:
        pins = generated_pins()
        config.update(
            credential_id=GENERATED_ORIGIN["credential_id"],
            destination=GENERATED_ORIGIN["destination"],
        )
        data = {**envelope(), "reference": pins["artifact_id"], "generated": pins}
        data["authority"]["binding"]["task_id"] = pins["task_id"]
    else:
        data = envelope()
    peer = Peer(config, allow if generated else None)
    reply = peer.rpc(
        "SendMessage",
        {"message": {"messageId": "m", "role": "ROLE_USER", "parts": [{"data": data}]}},
    )
    assert reply["error"]["code"] == code
    assert "private" not in json.dumps(reply)
    assert A2AStore(config["database"]).list("tenant", "agent")[1] == 0


# ---- 1c: the whole request is bounded -----------------------------------------------------------


def test_a_stuck_authority_check_ends_within_the_request_bound(config, monkeypatch):
    async def stuck(identity, fence):
        await asyncio.sleep(30)

    monkeypatch.setattr(a2a_peer, "REQUEST_SECONDS", 0.2)
    started = time.monotonic()
    reply = Peer(config, stuck).send("m1")
    assert time.monotonic() - started < 5
    assert reply["error"]["code"] == INTERNAL and "outcome unknown" in reply["error"]["message"]
    assert A2AStore(config["database"]).list("tenant", "agent")[1] == 0


def test_a_locked_ledger_is_bounded_and_the_same_message_can_be_retried(config, monkeypatch):
    peer = Peer(config)
    lock = sqlite3.connect(config["database"])
    lock.execute("BEGIN IMMEDIATE")
    try:
        with monkeypatch.context() as short:
            short.setattr(a2a_peer, "REQUEST_SECONDS", 0.2)
            # TestClient joins its loop's threads on exit, so time the reply inside one loop.
            app = peer.client.app

            async def timed():
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://peer"
                ) as client:
                    started = time.monotonic()
                    reply = await client.post(
                        "/",
                        headers={**VERSION, "Authorization": "Bearer first"},
                        json={
                            "jsonrpc": "2.0",
                            "id": "r",
                            "method": "SendMessage",
                            "params": {
                                "message": {
                                    "messageId": "m1",
                                    "role": "ROLE_USER",
                                    "parts": [{"data": envelope()}],
                                }
                            },
                        },
                    )
                    elapsed = time.monotonic() - started
                    lock.rollback()
                    return reply.json(), elapsed

            reply, elapsed = asyncio.run(timed())
    finally:
        lock.close()
    assert reply["error"]["code"] == INTERNAL and elapsed < 5
    peer.task("m1")
    assert A2AStore(config["database"]).list("tenant", "agent")[1] == 1


def test_a_body_that_never_arrives_is_408(config, monkeypatch):
    monkeypatch.setattr(a2a_peer, "REQUEST_SECONDS", 0.1)
    app, sent = a2a_peer.create_peer(config, allow), []

    async def receive():
        await asyncio.sleep(30)

    async def send(event):
        sent.append(event)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"authorization", b"Bearer first")],
    }
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 408


def test_a_slow_collector_never_turns_an_accepted_send_into_a_timeout(config, monkeypatch):
    release = threading.Event()

    def slow(*args):
        release.wait(10)
        return {"pending": 0}

    monkeypatch.setattr(a2a_peer, "drain_peer_outbox", slow)
    monkeypatch.setattr(a2a_peer, "REQUEST_SECONDS", 1.0)
    config["deliver_provenance"] = True
    try:
        assert "result" in Peer(config).send("m1")
    finally:
        release.set()


# ---- 1d, 1e: pass budget and shutdown -----------------------------------------------------------


class Collector:
    """Synthetic collector: ``script`` maps a call number to its outcome, else it accepts."""

    def __init__(self, script=None, before=None):
        self.script, self.before = script or {}, before
        self.calls, self.landed = [], []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def append(self, project, record, proof, *, idempotency_key):
        number, record_id = len(self.calls), record["record_id"]
        self.calls.append(record_id)
        if self.before:
            self.before(number)
        outcome = self.script.get(number)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            status, code, status_code = outcome
            return DeliveryResult(status, code, record_id, status_code)
        self.landed.append(record_id)
        return DeliveryResult("accepted", "collector_acknowledged", record_id, 201, number + 1)


REJECTED = ("rejected", "collector_rejected", 403)
UNKNOWN = ("unknown", "collector_unavailable", 503)


@pytest.fixture
def ledger(tmp_path):
    store = A2AStore(tmp_path / "ledger.db")
    task = store.send("tenant", "agent", "m1", envelope(), provenance_origin=ORIGIN)
    result = {**envelope(), "operation": "result"}
    store.send("tenant", "agent", "m2", result, task["id"], provenance_origin=ORIGIN)
    ids = [
        item["envelope"]["record"]["record_id"]
        for item in store.provenance_outbox("tenant", "agent", task["id"])
    ]
    assert len(ids) == 4
    return store, {**MAPPING, "task_id": task["id"]}, ids


@pytest.fixture
def delivering(config, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "synthetic")
    config["deliver_provenance"] = True

    def use(collector):
        options = []

        def client(*args, **kwargs):
            options.append(kwargs)
            return collector

        monkeypatch.setattr(provenance_client, "ProvenanceClient", client)
        return options

    return use


def test_a_pass_starts_no_record_after_its_time_budget(config, monkeypatch, delivering):
    collector = Collector(before=lambda number: time.sleep(1.2))
    options = delivering(collector)
    monkeypatch.setattr(a2a_peer, "PASS_SECONDS", 1.0)
    peer = Peer(config)
    with peer.client:
        task = peer.task("m1")
    assert len(collector.calls) == 1
    summary = A2AStore(config["database"]).provenance_summary("tenant", "agent", task["id"])
    assert summary["pending"] == 1
    assert options == [{"timeout": a2a_peer.RECORD_SECONDS}]


def test_a_pass_is_capped_by_record_count(config, delivering):
    collector = Collector()
    delivering(collector)
    config["provenance_drain_limit"] = 1
    Peer(config).task("m1")
    assert len(collector.calls) == 1


def test_shutdown_ends_the_running_pass_after_its_current_record(config, monkeypatch, delivering):
    inside, release = threading.Event(), threading.Event()

    def block(number):
        inside.set()
        assert release.wait(10)

    collector = Collector(before=block)
    delivering(collector)
    monkeypatch.setattr(a2a_peer, "DELIVERY_WAIT_SECONDS", 0.05)
    handlers, original = [], a2a_peer.PeerHandler

    def keep(*args):
        handlers.append(original(*args))
        return handlers[-1]

    monkeypatch.setattr(a2a_peer, "PeerHandler", keep)
    peer = Peer(config)
    with peer.client:
        task = peer.task("m1")
        assert inside.wait(5)
    # The application has shut down; the worker now finishes one record and stops.
    release.set()
    started = time.monotonic()
    handlers[0]._delivery.shutdown(wait=True)
    assert time.monotonic() - started < 5 and len(collector.calls) == 1
    summary = A2AStore(config["database"]).provenance_summary("tenant", "agent", task["id"])
    assert summary["acknowledged"] == 1 and summary["pending"] == 1


def test_worst_case_stop_fits_the_shipped_unit():
    unit = Path(__file__).parents[1] / "deploy/remote-agent-platform/tessera-a2a-peer.service"
    stop = next(
        int(line.partition("=")[2])
        for line in unit.read_text().splitlines()
        if line.startswith("TimeoutStopSec=")
    )
    # One record: connect, send, response head and the bounded body read.
    assert a2a_peer.STOP_GRACE_SECONDS + 5 * a2a_peer.RECORD_SECONDS < stop
    assert a2a_peer.DELIVERY_WAIT_SECONDS < a2a_peer.REQUEST_SECONDS < 5


# ---- 1f: an incomplete profile exits 78 ---------------------------------------------------------


@pytest.fixture
def served(monkeypatch):
    calls = []
    monkeypatch.setattr(a2a_peer, "refuse_owner_credential", lambda *args: None)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    return calls


def run_main(tmp_path, config, *args):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    return a2a_peer.main([*args, "--config", str(path)])


BAD_PROFILES = [
    *(
        ({key: None}, key)
        for key in (
            "public_url",
            "control_url",
            "database",
            "agent_id",
            "credential_id",
            "destination",
            "model",
            "identities",
        )
    ),
    ({"public_url": "http://private.example/"}, "public_url"),
    ({"public_url": "https://"}, "public_url"),
    ({"agent_id": 7}, "agent_id"),
    ({"identities": {}}, "identities"),
    ({"identities": {"private": {}}}, "identities"),
    ({"identities": {"a" * 64: {"tenant": "private", "agent_id": "a"}}}, "identities"),
    ({"provenance_drain_limit": 0}, "provenance_drain_limit"),
    ({"deliver_provenance": "yes"}, "deliver_provenance"),
]


@pytest.mark.parametrize("change,field", BAD_PROFILES)
def test_an_incomplete_profile_exits_78_and_opens_nothing(
    config, tmp_path, served, capsys, change, field
):
    profile = {key: item for key, item in {**config, **change}.items() if item is not None}
    assert run_main(tmp_path, profile) == 78
    error = capsys.readouterr().err
    assert f"(profile_incomplete: {field})" in error and "private" not in error
    assert not served and not Path(config["database"]).exists()


def test_an_unsafe_url_is_reported_before_other_missing_fields():
    with pytest.raises(a2a_peer.PeerProfileError, match="public_url: .*TLS"):
        a2a_peer.create_peer({"public_url": "http://host.example/"})


def test_drain_outbox_with_an_incomplete_profile_also_exits_78(config, tmp_path, served, capsys):
    del config["identities"]
    selector = ["--task-id", "t", "--sender-id", "agent", "--tenant", "tenant"]
    assert run_main(tmp_path, config, "drain-outbox", *selector, "--project-id", "project") == 78
    assert "profile_incomplete: identities" in capsys.readouterr().err


def test_a_complete_profile_starts_with_a_bounded_stop(config, tmp_path, served):
    assert run_main(tmp_path, config) is None
    assert served[0]["timeout_graceful_shutdown"] == a2a_peer.STOP_GRACE_SECONDS


# ---- 1g: a retried record never lands after its successors --------------------------------------


@pytest.mark.parametrize(
    "outcome",
    [
        UNKNOWN,
        ("rejected", "collector_rejected", 429),
        ("accepted", "collector_acknowledged", 201),  # no sequence: stored as unknown
        RuntimeError("synthetic"),
        httpx.ReadTimeout("synthetic"),
        ("unknown", "response_timeout", 201),
        ("rejected", "response_timeout", 201),  # a timeout is never a definite refusal
    ],
)
def test_successors_wait_for_a_record_that_may_still_land(ledger, outcome):
    store, mapping, ids = ledger
    collector = Collector({1: outcome})
    assert drain_outbox(store, mapping, collector, causal=True)["pending"] == 3
    assert collector.calls == ids[:2]
    assert drain_outbox(store, mapping, collector, causal=True)["pending"] == 0
    assert collector.landed == ids


def test_a_small_pass_retries_the_earlier_record_first(ledger):
    store, mapping, ids = ledger
    collector = Collector({0: UNKNOWN})
    for _ in range(5):
        drain_outbox(store, mapping, collector, limit=1, causal=True)
    assert collector.calls == [ids[0], *ids] and collector.landed == ids


def test_a_refused_record_does_not_block_and_is_not_sent_after_its_successors(ledger):
    store, mapping, ids = ledger
    collector = Collector({0: REJECTED})
    assert drain_outbox(store, mapping, collector, causal=True)["pending"] == 1
    assert collector.landed == ids[1:]
    again = drain_outbox(store, mapping, collector, causal=True)
    assert again["pending"] == 1 and len(collector.calls) == 4
    first = store.provenance_outbox("tenant", "agent", mapping["task_id"])[0]
    assert first["delivery_state"] == "pending" and first["last_delivery"] == "rejected"


def test_records_all_refused_are_retried_in_order(ledger):
    store, mapping, ids = ledger
    collector = Collector(dict.fromkeys(range(4), REJECTED))
    drain_outbox(store, mapping, collector, causal=True)
    assert drain_outbox(store, mapping, collector, causal=True)["pending"] == 0
    assert collector.landed == ids


def test_a_record_that_stays_unknown_stops_blocking_at_the_cap(ledger):
    store, mapping, ids = ledger
    collector = Collector(dict.fromkeys(range(UNKNOWN_ATTEMPTS_CAP), UNKNOWN))
    for _ in range(UNKNOWN_ATTEMPTS_CAP - 1):
        assert drain_outbox(store, mapping, collector, causal=True)["pending"] == 4
    assert collector.calls == [ids[0]] * (UNKNOWN_ATTEMPTS_CAP - 1)
    # The attempt that reaches the cap lets the rest through, and the record stays pending.
    assert drain_outbox(store, mapping, collector, causal=True)["pending"] == 1
    assert collector.landed == ids[1:]
    assert drain_outbox(store, mapping, collector, causal=True)["pending"] == 0
    assert collector.landed == [*ids[1:], ids[0]]


def exhaust(store, mapping, record_ids):
    """Give these records an unknown outcome as often as the cap allows."""
    with store.connect() as db:
        for record_id in record_ids:
            body = db.execute(
                "SELECT body FROM peer_provenance_outbox WHERE id=?", (record_id,)
            ).fetchone()[0]
            payload = {key: json.loads(body)[key] for key in ("record", "grant_proof")}
            digest = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            db.execute(
                "INSERT INTO peer_provenance_delivery VALUES (?,?,?,?,?,?,?)",
                (record_id, digest, "unknown", "response_bound", 201, None, UNKNOWN_ATTEMPTS_CAP),
            )


def test_exhausted_records_do_not_use_up_a_small_or_short_pass(ledger):
    store, mapping, ids = ledger
    exhaust(store, mapping, ids[:2])
    one = Collector()
    drain_outbox(store, mapping, one, limit=1, causal=True)
    assert one.calls == [ids[2]]
    # In a larger pass one failure is enough to put the other exhausted record last.
    more = Collector({0: UNKNOWN})
    drain_outbox(store, mapping, more, causal=True)
    assert more.calls == [ids[0], ids[3], ids[1]]


def test_exhausted_records_land_in_order_once_the_collector_recovers(ledger):
    store, mapping, ids = ledger
    exhaust(store, mapping, ids[:2])
    collector = Collector()
    assert drain_outbox(store, mapping, collector, causal=True)["pending"] == 0
    assert collector.landed == ids


def test_out_of_order_sends_what_causal_delivery_holds_back(config, tmp_path, delivering, capsys):
    collector = Collector({0: REJECTED})
    delivering(collector)
    store = A2AStore(config["database"])
    task = store.send("tenant", "agent", "m1", envelope(), provenance_origin=ORIGIN)
    selector = ["--task-id", task["id"], "--sender-id", "agent", "--tenant", "tenant"]
    selector += ["--project-id", "project"]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(a2a_peer, "refuse_owner_credential", lambda *args: None)
        assert run_main(tmp_path, config, "drain-outbox", *selector) == 2
        assert run_main(tmp_path, config, "drain-outbox", *selector) == 2
        assert len(collector.calls) == 2  # the refused record is not sent after its successor
        assert run_main(tmp_path, config, "drain-outbox", *selector, "--out-of-order") == 0
        with pytest.raises(SystemExit):
            run_main(tmp_path, config, "serve", "--out-of-order")
    assert collector.landed == [collector.calls[1], collector.calls[0]]
    capsys.readouterr()


@pytest.mark.parametrize("extra,causal", [([], True), (["--out-of-order"], False)])
def test_the_bridge_drain_has_the_same_override(tmp_path, monkeypatch, capsys, extra, causal):
    files = {
        "profile.json": {},
        "mapping.json": {"profile_file": str(tmp_path / "profile.json")},
        "peer.json": {"database": str(tmp_path / "peer.db")},
    }
    for name, value in files.items():
        (tmp_path / name).write_text(json.dumps(value))
        (tmp_path / name).chmod(0o600)
    for name in (
        "require_approved_delivery_profile",
        "profile_control",
        "refuse_owner_credentials",
    ):
        monkeypatch.setattr(a2a_reasoning_bridge, name, lambda *args: None)
    monkeypatch.setattr(a2a_reasoning_bridge, "delivery_client", lambda *args: Collector())
    seen = []

    def drain(*args, **kwargs):
        seen.append(kwargs)
        return {"outbox_fully_acknowledged": True}

    monkeypatch.setattr(a2a_reasoning_bridge, "drain_outbox", drain)
    paths = ["--mapping", str(tmp_path / "mapping.json"), "--peer-config"]
    paths.append(str(tmp_path / "peer.json"))
    assert a2a_reasoning_bridge.main(["drain-outbox", *paths, *extra]) == 0
    assert seen == [{"limit": 100, "causal": causal}]
    with pytest.raises(SystemExit):
        a2a_reasoning_bridge.main(["run", *paths, "--out-of-order"])
    capsys.readouterr()


# ---- G7: ListTasks ------------------------------------------------------------------------------


def listed(peer, bearer="first", **params):
    return peer.rpc("ListTasks", params, bearer)["result"]


def test_a_lost_task_id_is_recovered_only_by_its_sender_in_its_project(peer):
    mine = [peer.task(f"m{n}")["id"] for n in range(3)]
    foreign = peer.task("m0", bearer="second")["id"]
    colleague = peer.task("m0", bearer="third")["id"]
    page = listed(peer)
    assert [task["id"] for task in page["tasks"]] == mine[::-1]
    assert page["totalSize"] == 3 and page["pageSize"] == 50 and not page.get("nextPageToken")
    assert [task["id"] for task in listed(peer, "second")["tasks"]] == [foreign]
    assert [task["id"] for task in listed(peer, "third")["tasks"]] == [colleague]
    assert peer.rpc("ListTasks", {"tenant": "other"})["error"]["code"] == NOT_FOUND


def test_pages_cover_every_task_once_and_a_token_grants_nothing(peer):
    mine = [peer.task(f"m{n}")["id"] for n in range(5)]
    peer.task("other", bearer="second")
    seen, token = [], ""
    for _ in range(3):
        page = listed(peer, pageSize=2, pageToken=token)
        assert page["totalSize"] == 5 and page["pageSize"] == 2
        seen += [task["id"] for task in page["tasks"]]
        last, token = token, page.get("nextPageToken", "")
    assert seen == mine[::-1] and not token
    assert not {task["id"] for task in listed(peer, "second", pageToken=last).get("tasks", [])} & {
        *mine
    }


def test_filters_history_and_artifacts(peer):
    first, second = peer.task("m1"), peer.task("m2")
    done = peer.task("m3", task_id=first["id"], operation="result")

    def ids(**params):
        return [task["id"] for task in listed(peer, **params).get("tasks", [])]

    assert ids() == [first["id"], second["id"]]  # latest status first
    assert ids(status="TASK_STATE_COMPLETED") == [first["id"]]
    assert ids(contextId=second["contextId"]) == [second["id"]]
    # Inclusive: the task whose status changed at exactly that time is listed.
    assert ids(statusTimestampAfter=done["status"]["timestamp"]) == [first["id"]]
    plain = listed(peer, status="TASK_STATE_COMPLETED")["tasks"][0]
    assert not plain.get("artifacts") and len(plain["history"]) == 2
    full = listed(peer, status="TASK_STATE_COMPLETED", includeArtifacts=True, historyLength=1)
    assert full["tasks"][0]["artifacts"] and len(full["tasks"][0]["history"]) == 1


@pytest.mark.parametrize(
    "params",
    [
        {"pageSize": 0},
        {"pageSize": 101},
        {"pageSize": -1},
        {"pageToken": "not a token"},
        {"pageToken": "WzEsMl0="},
        {"historyLength": -1},
    ],
)
def test_bad_list_parameters_are_invalid_params(peer, params):
    assert peer.rpc("ListTasks", params)["error"]["code"] == INVALID


def test_a_task_without_a_recorded_project_is_never_listed(peer, config):
    A2AStore(config["database"]).send("tenant", "agent", "legacy", envelope())
    page = listed(peer)
    assert not page.get("tasks") and not page.get("totalSize")


# ---- audit follow-ups ---------------------------------------------------------------------------


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_the_bearer_scheme_is_case_insensitive(peer, scheme):
    body = {"jsonrpc": "2.0", "id": "r", "method": "ListTasks", "params": {}}
    reply = peer.client.post(
        "/", headers={**VERSION, "Authorization": scheme + " first"}, json=body
    )
    assert reply.status_code == 200 and "result" in reply.json()


@pytest.mark.parametrize(
    "value,invalid", [(None, False), ("Bearer", False), ("Bearer FIRST", True), ("Basic x", True)]
)
def test_a_401_carries_a_bearer_challenge(peer, value, invalid):
    headers = {} if value is None else {"Authorization": value}
    reply = peer.client.post("/", headers=headers, json={})
    assert reply.status_code == 401
    challenge = reply.headers["WWW-Authenticate"]
    assert challenge.startswith("Bearer realm=")
    assert ("invalid_token" in challenge) is invalid


def test_negative_history_length_is_invalid_params(peer):
    task = peer.task("m1")
    assert peer.rpc("GetTask", {"id": task["id"], "historyLength": -1})["error"]["code"] == INVALID
    assert not peer.rpc("GetTask", {"id": task["id"], "historyLength": 0})["result"].get("history")
    refused = peer.send("m2", configuration={"historyLength": -1})
    assert refused["error"]["code"] == INVALID
    assert listed(peer)["totalSize"] == 1  # refused before anything was stored


@pytest.mark.parametrize(
    "outcome", [("unknown", "response_timeout", 201), httpx.ReadTimeout("synthetic")]
)
def test_a_response_timeout_keeps_its_code_and_an_unknown_status(ledger, outcome):
    store, mapping, _ = ledger
    drain_outbox(store, mapping, Collector({0: outcome}), causal=True)
    item = store.provenance_outbox("tenant", "agent", mapping["task_id"])[0]
    assert (item["last_delivery"], item["delivery_code"]) == ("unknown", "response_timeout")
    assert item["delivery_state"] == "pending" and item["receipt_sequence"] is None


def test_a_replayed_message_retries_the_records_of_a_finished_task(config, delivering):
    collector = Collector({2: UNKNOWN, 3: UNKNOWN})
    delivering(collector)
    peer = Peer(config)
    task = peer.task("m1")
    peer.task("m2", task_id=task["id"], operation="result")
    peer.task("m2", task_id=task["id"], operation="result")
    assert len(collector.calls) == 4 and len(collector.landed) == 2
    peer.task("m2", task_id=task["id"], operation="result")
    summary = A2AStore(config["database"]).provenance_summary("tenant", "agent", task["id"])
    assert summary["outbox_fully_acknowledged"] and len(collector.landed) == 4


def finished(store, message_id, agent="agent", origin=ORIGIN):
    task = store.send("tenant", agent, message_id, envelope(), provenance_origin=origin)
    store.cancel("tenant", agent, task["id"], provenance_origin=origin)
    return task["id"]


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def test_pending_records_of_finished_tasks_are_redriven_without_a_message(
    config, monkeypatch, delivering
):
    store = A2AStore(config["database"])
    ids = [finished(store, f"m{n}") for n in range(3)]
    foreign = finished(store, "m9", origin={**ORIGIN, "credential_id": "previous"})
    collector = Collector({1: UNKNOWN})
    options = delivering(collector)
    monkeypatch.setattr(a2a_peer, "REDRIVE_SECONDS", 0.05)

    def pending(task_id):
        return store.provenance_summary("tenant", "agent", task_id)["pending"]

    with Peer(config).client:
        wait_until(lambda: not any(pending(task_id) for task_id in ids))
    assert pending(foreign) == 3
    # The unknown record was retried, in order, by a later sweep.
    first = [
        item["envelope"]["record"]["record_id"]
        for item in store.provenance_outbox("tenant", "agent", ids[0])
    ]
    assert [item for item in collector.landed if item in first] == first
    assert all(option == {"timeout": a2a_peer.RECORD_SECONDS} for option in options)


def test_no_sweep_without_provenance_delivery(config, delivering):
    task_id = finished(A2AStore(config["database"]), "m1")
    collector = Collector()
    delivering(collector)
    config["deliver_provenance"] = False
    with Peer(config).client as client:
        client.get("/.well-known/agent-card.json")
    assert not collector.calls
    summary = A2AStore(config["database"]).provenance_summary("tenant", "agent", task_id)
    assert summary["pending"] == 3


def test_a_sweep_is_bounded_and_the_next_one_continues(config, monkeypatch):
    store = A2AStore(config["database"])
    mine = [finished(store, f"m{n}") for n in range(3)]
    other = finished(store, "m0", agent="another-agent")
    monkeypatch.setattr(a2a_peer, "REDRIVE_TASKS", 2)
    handler = a2a_peer.PeerHandler(store, allow, config)
    try:
        sweeps = [[task_id for _, task_id in handler._redrive_targets()] for _ in range(3)]
    finally:
        handler.close()
    assert sweeps == [mine[:2], [mine[2], other], mine[:2]]


def test_a_sweep_stops_with_the_service(config, delivering):
    store = A2AStore(config["database"])
    finished(store, "m1")
    collector = Collector()
    delivering(collector)
    handler = a2a_peer.PeerHandler(store, allow, config)
    handler.close()
    asyncio.run(asyncio.wait_for(handler.redrive_pending(), 5))
    assert not collector.calls


def test_only_tasks_with_records_left_to_send_are_listed(ledger):
    store, mapping, ids = ledger

    def listed_ids(agent="agent", **origin):
        page = store.tasks_with_pending_provenance("tenant", agent, {**ORIGIN, **origin})
        return [task_id for _, task_id in page]

    assert listed_ids() == [mapping["task_id"]]
    assert not listed_ids("another-agent") and not listed_ids(project_id="other-project")
    drain_outbox(store, mapping, Collector({0: REJECTED}), causal=True)
    # One refused record is left, held back behind its acknowledged successors.
    assert store.provenance_summary("tenant", "agent", mapping["task_id"])["pending"] == 1
    assert not listed_ids()
    for bad in ({"limit": 0}, {"limit": 101}, {"after": None}):
        with pytest.raises(ValueError):
            store.tasks_with_pending_provenance("tenant", "agent", ORIGIN, **bad)


def test_drain_outbox_still_retries_a_finished_task(config, delivering):
    identity = {"tenant": "tenant", "agent_id": "agent", "project_id": "project"}
    collector = Collector({2: UNKNOWN, 3: UNKNOWN})
    options = delivering(collector)
    store = A2AStore(config["database"])
    task = store.send("tenant", "agent", "m1", envelope(), provenance_origin=ORIGIN)
    store.cancel("tenant", "agent", task["id"], provenance_origin=ORIGIN)
    for expected in (1, 1, 0):
        summary = a2a_peer.drain_peer_outbox(config, identity, task["id"])
        assert summary["pending"] == expected
    assert options == [{}, {}, {}]  # an operator's drain has no background budget


def test_research_service_reads_exactly_its_config_path(tmp_path, monkeypatch, capsys):
    """The profile comes from ``--config`` alone; the manager directory is never searched."""
    manager = tmp_path / "manager"
    manager.mkdir(mode=0o700)
    (manager / "profile").write_text("not json: must not be read")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(manager))
    direct = tmp_path / "references.json"
    direct.write_text('{"marker": "direct"}')
    direct.chmod(0o600)
    seen = []

    def journey(references, state_dir, factory):
        seen.append(references)
        raise research_service.ConsumerBlocked("synthetic_stop")

    monkeypatch.setattr(research_service, "create_journey", journey)
    installed = type("Factory", (), {})()
    argv = ["--config", str(direct), "--state-dir", str(tmp_path / "state")]
    assert research_service.main(argv, installed=installed) == 78
    assert seen == [{"marker": "direct"}]
    direct.chmod(0o644)
    assert research_service.main(argv, installed=installed) == 78
    assert len(seen) == 1  # a file others can read is refused, not looked up elsewhere
    capsys.readouterr()


def test_research_service_accepts_its_config_as_a_manager_credential(tmp_path, monkeypatch, capsys):
    """``--config`` is read with the manager's directory only when systemd names one."""
    cred_dir = str(tmp_path / "manager")
    profile = Path(cred_dir) / "profile"
    managed, plain, seen = [], [], []

    def read(path, *, credentials_dir):
        managed.append((path, credentials_dir))
        return b'{"marker": "manager"}'

    def config_only(path):
        plain.append(path)
        return b'{"marker": "plain"}'

    def journey(references, state_dir, factory):
        seen.append(references)
        raise research_service.ConsumerBlocked("synthetic_stop")

    monkeypatch.setattr(research_service, "create_journey", journey)
    argv = ["--config", str(profile), "--state-dir", str(tmp_path / "state")]
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", cred_dir)
    monkeypatch.setattr(research_service, "private_file", read)
    assert research_service.main(argv, installed=object()) == 78
    assert managed == [(profile, Path(cred_dir))]
    monkeypatch.delenv("CREDENTIALS_DIRECTORY")
    monkeypatch.setattr(research_service, "private_file", config_only)
    assert research_service.main(argv, installed=object()) == 78
    assert plain == [profile]
    assert seen == [{"marker": "manager"}, {"marker": "plain"}]
    capsys.readouterr()


def test_a_real_denial_is_still_a_denial(config):
    async def deny(identity, fence):
        raise InvalidParamsError("delegated authority fence denied")

    assert Peer(config, deny).send("m1")["error"]["code"] == INVALID
