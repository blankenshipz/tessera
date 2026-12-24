"""Trading data decisions: safe retries, one build at a time, restore holds, unknown outcomes.

Everything is synthetic: the vendor library is written to ``tmp_path`` and nothing touches the
network. Tests about other processes start real ones: this file is also the child's program
(see ``_child_main``). A build's connector writes one line to a record file each time it
fetches, so ingests are counted across processes.
"""

from __future__ import annotations

import dataclasses
import json
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, NamedTuple

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _path in (ROOT / "src", ROOT / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from campaign_fixture import Env  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from secmaster_fixture import VENDOR_AT, Clock, write_library  # noqa: E402
from tessera_trading_securitymaster import (  # noqa: E402
    VENDOR_CONNECTOR_ID,
    SecmasterError,
    SecmasterService,
    VendorLifecycleConnector,
    restore_hold_active,
)
from tessera_trading_securitymaster import service as service_module  # noqa: E402
from tessera_trading_securitymaster._scope import (  # noqa: E402
    CONNECTOR_IDS,
    MASTER_CONNECTOR_ID,
    REVIEW_CONNECTOR_ID,
    canonical,
    digest,
)
from tessera_trading_securitymaster.api import PREFIX, build_router  # noqa: E402
from tessera_trading_securitymaster.mcp_tools import (  # noqa: E402
    SECMASTER_TOOL_SCOPES,
    register_secmaster_tools,
)

from tessera_control import research_modules  # noqa: E402
from tessera_control.api import create_app  # noqa: E402
from tessera_control.approval_trust import AUTOMATION_KEY, DESKTOP_OWNER_LABEL  # noqa: E402
from tessera_control.connector_kit import INGEST_JOURNAL, ROLLBACK_FAILED, RawCustody  # noqa: E402
from tessera_control.dated_data_store import LocalDatedDataStorage  # noqa: E402
from tessera_control.dated_rows import AppendRollbackFailed, DatedRowLog  # noqa: E402
from tessera_control.provider_trust import reset_policy  # noqa: E402
from tessera_control.recovery import create_recovery_schema  # noqa: E402
from tessera_control.research_data_config import write_private  # noqa: E402
from tessera_control.store import Store  # noqa: E402

OWNER = "owner"
COMMANDS = (
    "run_build",
    "approve_policy",
    "resolve_item",
    "approve_resolution",
    "reject",
    "withdraw",
)
REVIEW_COMMANDS = ("approve_policy", "resolve_item", "approve_resolution")
DECISION_PATHS = {
    "run_build": "/builds/{}/run",
    "approve_policy": "/policies/{}/approve",
    "resolve_item": "/review/{}/resolve",
    "approve_resolution": "/resolutions/{}/approve",
    "reject": "/proposals/{}/reject",
    "withdraw": "/proposals/{}/withdraw",
}
WAIT_SECONDS = 60  # an upper bound for a slow machine; nothing waits this long when it works


# -- fixtures (the root tests/conftest.py is not loaded when this file runs on its own) --------


@pytest.fixture(autouse=True)
def _trading_on(monkeypatch):
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))


@pytest.fixture(autouse=True)
def _label_unlabelled_owner(monkeypatch):
    original = Store.authenticate

    def authenticate(self, token):
        actor = original(self, token)
        if actor.get("kind") == "local_owner" and not actor.get(AUTOMATION_KEY):
            actor[AUTOMATION_KEY] = "pytest"
        return actor

    monkeypatch.setattr(Store, "authenticate", authenticate)


@pytest.fixture(autouse=True)
def _provider_trust():
    reset_policy()
    yield
    reset_policy()


# -- a service over synthetic data -------------------------------------------------------------


class RecordingVendor(VendorLifecycleConnector):
    """The real vendor connector; each fetch adds a line to ``record``, then runs ``during``."""

    def __init__(self, library: Path, record: Path, during: Callable[[], None]):
        super().__init__(local_root=library)
        self._record = record
        self._during = during

    def fetch(self, request, context):
        with self._record.open("a") as handle:
            handle.write("fetch\n")
        self._during()
        yield from super().fetch(request, context)


class World:
    """One data root and control database, and a service over them. Another process given the
    same directory shares all of it."""

    def __init__(self, root: Path, *, data: Path | None = None):
        self.root = root
        self.data = data or root / "data"
        self.library = root / "library"
        self.record = root / "ingests"
        self.database = root / "control.sqlite3"
        self.during: Callable[[], None] = lambda: None
        self.service = SecmasterService(
            LocalDatedDataStorage(self.data),
            settings=lambda _cid: {},
            clock=Clock(VENDOR_AT),
            connector_factory=self.connector,
            restore_hold=lambda: restore_hold_active(self.database),
        )

    @classmethod
    def create(cls, root: Path, *, data: Path | None = None) -> World:
        write_library(root / "library")
        with closing(sqlite3.connect(root / "control.sqlite3")) as connection, connection:
            create_recovery_schema(connection)
        return cls(root, data=data)

    def connector(self, connector_id: str, _settings: Mapping[str, Any]) -> RecordingVendor:
        assert connector_id == VENDOR_CONNECTOR_ID
        return RecordingVendor(self.library, self.record, lambda: self.during())

    def ingests(self) -> int:
        return len(self.record.read_text().splitlines()) if self.record.exists() else 0

    def journal(self) -> list[dict[str, Any]]:
        path = self.data / "custody" / REVIEW_CONNECTOR_ID / "proposals.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()]

    def review_rows(self) -> int:
        return len(self.service.storage.log(REVIEW_CONNECTOR_ID))

    def files(self, part: str = "") -> dict[str, bytes]:
        """Every stored file whose path contains ``part``, lock files aside."""
        return {
            str(path.relative_to(self.data)): path.read_bytes()
            for path in sorted(self.data.rglob("*"))
            if path.is_file() and path.suffix != ".lock" and part in str(path)
        }

    def propose_build(self) -> dict[str, Any]:
        return self.service.propose("build", {"vendor": {}}, by=OWNER)


@pytest.fixture
def world(tmp_path) -> World:
    return World.create(tmp_path)


def _set_recovery(database: Path, state: str) -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        changed = connection.execute(
            "UPDATE control_recovery SET state=? WHERE singleton=1", (state,)
        )
        assert changed.rowcount == 1


# -- the six decisions, as requests ------------------------------------------------------------


class Decision(NamedTuple):
    target: str
    body: dict[str, Any]  # what the HTTP route takes


def _decisions(
    propose: Callable[[str, dict[str, Any]], dict[str, Any]], items: list[str], number: int
) -> dict[str, Decision]:
    """One valid request per command, each about its own proposal or review item."""

    def about(kind: str, body: dict[str, Any]) -> Decision:
        proposal = propose(kind, body)
        return Decision(
            proposal["id"], {"expected_digest": proposal["digest"], "rationale": "checked"}
        )

    values = {"reason": "voluntary"}
    policy = {"policy_id": f"choice-{number}", "performance_return": -0.5}
    return {
        "run_build": about("build", {"vendor": {}}),
        "approve_policy": about("policy", {"policy": policy}),
        "resolve_item": Decision(items[2 * number], {"values": values, "rationale": "checked"}),
        "approve_resolution": about(
            "resolution", {"item_id": items[2 * number + 1], "values": values}
        ),
        "reject": about("build", {"vendor": {}}),
        "withdraw": about("build", {"vendor": {}}),
    }


def _delisting_items(queue: Mapping[str, Any]) -> list[str]:
    items = [item["item_id"] for item in queue["items"] if item["kind"] == "delisting"]
    assert len(items) >= 4, queue
    return items


def _service_decisions(world: World) -> list[dict[str, Decision]]:
    """Two independent sets of requests over a built master."""
    built = world.service.run_build({"vendor": {}}, by=OWNER)
    assert built["status"] == "succeeded", built
    items = _delisting_items(world.service.review_queue())

    def propose(kind, body):
        return world.service.propose(kind, body, by=OWNER)

    return [_decisions(propose, items, number) for number in (0, 1)]


def _decide(service: SecmasterService, command: str, decision: Decision, key: str | None):
    body = decision.body
    common = {"by": OWNER, "rationale": body["rationale"], "idempotency_key": key}
    if command == "resolve_item":
        return service.resolve_item(item_id=decision.target, values=body["values"], **common)
    named = (decision.target, body["expected_digest"])
    if command == "run_build":
        return service.run_build({}, proposal=named, **common)
    if command == "approve_policy":
        return service.approve_policy(proposal=named, **common)
    if command == "approve_resolution":
        return service.resolve_item(proposal=named, **common)
    return getattr(service, command)(*named, **common)


def _changed(decision: Decision, other: Decision) -> dict[str, Decision]:
    """The same command with something else asked for."""
    changed = {
        "target": other,
        "rationale": Decision(decision.target, decision.body | {"rationale": "another reason"}),
    }
    if "values" in decision.body:
        body = decision.body | {"values": {"reason": "unknown"}}
        changed["values"] = Decision(decision.target, body)
    else:
        body = decision.body | {"expected_digest": "0" * 64}
        changed["expected_digest"] = Decision(decision.target, body)
    return changed


def _next_command(command: str) -> str:
    return COMMANDS[(COMMANDS.index(command) + 1) % len(COMMANDS)]


def _recorded(journal: list[dict[str, Any]], command: str) -> list[dict[str, Any]]:
    return [
        entry
        for entry in journal
        if entry["event"] in ("decided", "decision_recorded") and entry["command"] == command
    ]


@contextmanager
def _refused(code: str) -> Iterator[None]:
    with pytest.raises(SecmasterError) as refusal:
        yield
    assert refusal.value.code == code, refusal.value


# -- idempotency: the service ------------------------------------------------------------------


@pytest.mark.parametrize("command", COMMANDS)
def test_a_retry_replays_the_response_and_a_changed_request_conflicts(world, command):
    first, second = _service_decisions(world)
    decision = first[command]
    ingests, rows = world.ingests(), world.review_rows()

    response = _decide(world.service, command, decision, "key-1")
    stored = world.files()
    assert _decide(world.service, command, decision, "key-1") == response

    assert world.ingests() - ingests == (1 if command == "run_build" else 0)
    assert world.review_rows() - rows == (1 if command in REVIEW_COMMANDS else 0)
    (record,) = _recorded(world.journal(), command)
    if command != "resolve_item":  # a direct resolution names no proposal
        assert record["id"] == decision.target

    for changed in _changed(decision, second[command]).values():
        with _refused("idempotency_conflict"):
            _decide(world.service, command, changed, "key-1")
    other = _next_command(command)
    with _refused("idempotency_conflict"):
        _decide(world.service, other, first[other], "key-1")

    # Neither the replay nor a refusal wrote anything.
    assert world.files() == stored
    assert world.ingests() - ingests == (1 if command == "run_build" else 0)


def test_a_replay_survives_a_new_service_and_keys_belong_to_their_caller(world):
    proposal = world.propose_build()
    named = (proposal["id"], proposal["digest"])
    rejected = world.service.reject(*named, by=OWNER, idempotency_key="shared")
    assert World(world.root).service.reject(*named, by=OWNER, idempotency_key="shared") == rejected
    # Another caller's use of the same key is a request of its own, not a replay.
    with _refused("proposal_not_pending"):
        world.service.reject(*named, by="someone-else", idempotency_key="shared")


# -- one build at a time, across processes -----------------------------------------------------


def _wait_for(ready: Callable[[], bool], child: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not ready():
        if child is not None and child.poll() is not None:
            pytest.fail(f"the child stopped early: {child.communicate()}")
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _child_main(root: str, data: str, proposal_id: str, expected_digest: str, key: str) -> None:
    """Run one build in this process. Its fetch waits until the parent writes ``release``."""
    research_modules.module_ids = lambda: ("tessera.trading",)
    world = World(Path(root), data=Path(data))
    world.during = lambda: _wait_for((world.root / "release").exists)
    result = world.service.run_build(
        {}, by=OWNER, proposal=(proposal_id, expected_digest), idempotency_key=key
    )
    print(json.dumps(result))


@contextmanager
def _building_child(
    world: World, proposal: Mapping[str, Any], key: str
) -> Iterator[subprocess.Popen]:
    """Another OS process that is inside the ingest of ``proposal``'s build."""
    before = world.ingests()
    arguments = [str(world.root), str(world.data), proposal["id"], proposal["digest"], key]
    child = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for(lambda: world.ingests() > before, child)
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate()


def _kill(child: subprocess.Popen) -> None:
    child.kill()
    assert child.wait(timeout=WAIT_SECONDS) == -signal.SIGKILL


def test_a_build_in_another_process_blocks_a_second_one_and_ingests_once(world):
    proposal = world.propose_build()
    named = (proposal["id"], proposal["digest"])
    with _building_child(world, proposal, "first") as child:
        for key in ("second", "first", None):
            with _refused("build_in_progress"):
                world.service.run_build({}, by=OWNER, proposal=named, idempotency_key=key)
        with _refused("build_in_progress"):  # nor is it decided under a running build
            world.service.reject(*named, by=OWNER)
        assert child.poll() is None  # every refusal came while the build was running
        # A running build is not reported as a lost one.
        assert world.service.proposal(proposal["id"])["status"] == "proposed"
        assert "unknown_outcome_builds" not in world.service.status()

        (world.root / "release").touch()
        output, errors = child.communicate(timeout=WAIT_SECONDS)
        assert child.returncode == 0, errors
    built = json.loads(output)
    assert built["status"] == "succeeded"
    assert world.ingests() == 1
    assert len(_recorded(world.journal(), "run_build")) == 1
    # The other process's response is what a retry here gets.
    assert world.service.run_build({}, by=OWNER, proposal=named, idempotency_key="first") == built
    assert world.ingests() == 1


# -- restore hold ------------------------------------------------------------------------------


def test_a_restore_hold_refuses_every_decision_and_nothing_is_written(world):
    first, _ = _service_decisions(world)
    stored, ingests = world.files(), world.ingests()
    _set_recovery(world.database, "held_restore")
    for command in COMMANDS:
        with _refused("restore_hold"):
            _decide(world.service, command, first[command], f"key-{command}")
    assert world.files() == stored
    assert world.ingests() == ingests
    # The refusals consumed neither the proposals nor the keys.
    _set_recovery(world.database, "active")
    for command in COMMANDS:
        _decide(world.service, command, first[command], f"key-{command}")
        assert len(_recorded(world.journal(), command)) == 1, command


def test_a_hold_that_starts_during_ingest_stops_the_master_and_the_completion(world):
    assert world.service.run_build({"vendor": {}}, by=OWNER)["status"] == "succeeded"
    proposal = world.propose_build()
    named = (proposal["id"], proposal["digest"])
    master, journal = world.files(MASTER_CONNECTOR_ID), world.journal()
    assert master  # the earlier build wrote one, so an extra write would show
    world.during = lambda: _set_recovery(world.database, "held_restore")

    with _refused("restore_hold"):
        world.service.run_build({}, by=OWNER, proposal=named, idempotency_key="held")
    assert world.ingests() == 2  # the ingest had started
    assert world.files(MASTER_CONNECTOR_ID) == master
    added = world.journal()[len(journal) :]
    assert [entry["event"] for entry in added] == ["build_claimed"]

    # The claim has no outcome, so the build is not run again even without the hold.
    _set_recovery(world.database, "active")
    assert world.service.proposal(proposal["id"])["status"] == "outcome_unknown"
    with _refused("outcome_unknown"):
        world.service.run_build({}, by=OWNER, proposal=named, idempotency_key="held")
    assert world.ingests() == 2


# -- a build that dies -------------------------------------------------------------------------


@pytest.mark.parametrize("keys", [("crashed", "new"), ("new", "crashed")])
def test_a_killed_build_is_reported_and_never_run_again_by_itself(world, keys):
    service = world.service
    service.approve_policy(by=OWNER)  # the review log has a head before the claim
    review_head = service.storage.log(REVIEW_CONNECTOR_ID).head_digest
    heads = dict.fromkeys(CONNECTOR_IDS) | {REVIEW_CONNECTOR_ID: review_head}
    proposal = world.propose_build()
    named = (proposal["id"], proposal["digest"])
    with _building_child(world, proposal, "crashed") as child:
        _kill(child)

    claim = world.journal()[-1]
    assert claim["event"] == "build_claimed"
    assert claim["pre_claim_heads"] == heads
    seen = service.proposal(proposal["id"])
    assert seen["status"] == "outcome_unknown"
    found = seen["reconciliation"]
    assert found["claim_id"] == claim["claim_id"]
    assert found["claimed_digest"] == found["stored_proposal_digest"] == proposal["digest"]
    assert found["changed_logs"] == []
    assert found["logs"] == {
        cid: {"pre_claim": head, "stored": head, "changed": False} for cid, head in heads.items()
    }
    assert service.status()["unknown_outcome_builds"] == {"count": 1, "builds": [found]}

    # The comparison is with what is stored now: a log that moves is named.
    service.approve_policy(by=OWNER, content={"policy_id": "later"})
    moved = service.proposal(proposal["id"])["reconciliation"]
    assert moved["changed_logs"] == [REVIEW_CONNECTOR_ID]
    assert moved["logs"][REVIEW_CONNECTOR_ID] == {
        "pre_claim": review_head,
        "stored": service.storage.log(REVIEW_CONNECTOR_ID).head_digest,
        "changed": True,
    }

    for key in (*keys, *keys):
        with _refused("outcome_unknown"):
            service.run_build({}, by=OWNER, proposal=named, idempotency_key=key)
    assert world.ingests() == 1
    events = [entry["event"] for entry in world.journal()]
    assert events.count("build_outcome_unknown") == 1
    assert "decided" not in events
    assert not service.storage.has_log(MASTER_CONNECTOR_ID)
    assert service.proposal(proposal["id"])["status"] == "outcome_unknown"

    # A new build the owner asks for does run; the lost one keeps its status.
    fresh = world.propose_build()
    ran = service.run_build({}, by=OWNER, proposal=(fresh["id"], fresh["digest"]))
    assert ran["status"] == "succeeded"
    assert world.ingests() == 2
    assert "unknown_outcome_builds" not in service.status()
    assert service.proposal(proposal["id"])["status"] == "outcome_unknown"


# -- an approval or resolution that dies -------------------------------------------------------


class _Died(BaseException):
    """Stands in for the process dying: no ``except Exception`` sees it."""


def _die(*_args: Any, **_kwargs: Any) -> None:
    raise _Died


def _interrupt(world: World, command: str, decision: Decision, where: str, key="crashed") -> None:
    """Stop a decision at ``where``: before the review write, before its report is kept, or
    before the decision is recorded."""
    with pytest.MonkeyPatch.context() as patch:
        if where == "before_review":
            patch.setattr(SecmasterService, "_review", _die)
        elif where == "before_record":
            patch.setattr(SecmasterService, "_record", _die)
        else:
            keep = RawCustody._journal

            def journal(self, name, entry):
                if entry.get("event") == "finished":
                    raise _Died
                keep(self, name, entry)

            patch.setattr(RawCustody, "_journal", journal)
        with pytest.raises(_Died):
            _decide(world.service, command, decision, key)
    assert world.journal()[-1]["event"] == "decision_intended"


@pytest.mark.parametrize("command", REVIEW_COMMANDS)
@pytest.mark.parametrize("where", ["before_record", "before_report"])
@pytest.mark.parametrize("retry_key", ["crashed", None])
def test_a_retry_finishes_a_decision_that_landed(world, command, where, retry_key):
    first, _ = _service_decisions(world)
    decision, rows = first[command], world.review_rows()
    _interrupt(world, command, decision, where)
    assert world.review_rows() == rows + 1

    stored = world.files()
    if command != "resolve_item":
        seen = world.service.proposal(decision.target)
        assert seen["status"] == "outcome_unknown"
        intent = world.journal()[-1]["intent_id"]
        assert seen["reconciliation"] == {
            "intent_id": intent,
            "command": command,
            "state": "applied",
        }
    assert world.files() == stored  # a read settles nothing

    response = _decide(world.service, command, decision, retry_key)
    assert (response["report"] is None) == (where == "before_report")
    assert ("policy_ref" if command == "approve_policy" else "security_id") in response
    assert _decide(world.service, command, decision, "crashed") == response
    assert world.review_rows() == rows + 1
    (record,) = _recorded(world.journal(), command)
    assert record["status"] == "approved"
    if command != "resolve_item":
        assert world.service.proposal(decision.target)["status"] == "approved"


@pytest.mark.parametrize("command", ["approve_policy", "approve_resolution"])
@pytest.mark.parametrize("closing", ["reject", "withdraw"])
def test_a_landed_decision_cannot_be_closed(world, command, closing):
    first, _ = _service_decisions(world)
    _interrupt(world, command, first[command], "before_record")
    with _refused("proposal_not_pending"):
        _decide(world.service, closing, first[command], "close")
    assert world.service.proposal(first[command].target)["status"] == "approved"


@pytest.mark.parametrize("command", REVIEW_COMMANDS)
def test_a_decision_that_never_reached_the_review_log_can_be_made_again(world, command):
    first, _ = _service_decisions(world)
    decision, rows = first[command], world.review_rows()
    _interrupt(world, command, decision, "before_review")
    if command != "resolve_item":
        assert world.service.proposal(decision.target)["status"] == "proposed"

    response = _decide(world.service, command, decision, "crashed")
    assert response["report"]["status"] == "appended"
    assert world.review_rows() == rows + 1
    events = [entry["event"] for entry in world.journal()]
    assert events.count("decision_intent_abandoned") == 1
    assert len(_recorded(world.journal(), command)) == 1


def test_a_decision_that_never_landed_can_be_rejected_and_frees_its_key(world):
    first, _ = _service_decisions(world)
    decision = first["approve_policy"]
    _interrupt(world, "approve_policy", decision, "before_review")
    assert _decide(world.service, "reject", decision, "crashed")["status"] == "rejected"


def test_a_direct_decision_without_a_key_closes_its_intent(world):
    world.service.approve_policy(by=OWNER)
    intended, recorded = world.journal()
    assert (intended["event"], recorded["event"]) == ("decision_intended", "decision_recorded")
    assert recorded["intent_id"] == intended["intent_id"]


def test_an_unclear_outcome_refuses_decisions_and_a_hold_settles_nothing(world, monkeypatch):
    first, _ = _service_decisions(world)
    decision = first["approve_policy"]
    _interrupt(world, "approve_policy", decision, "before_record")
    stored = world.files()
    _set_recovery(world.database, "held_restore")
    with _refused("restore_hold"):
        _decide(world.service, "approve_policy", decision, "crashed")
    _set_recovery(world.database, "active")

    with monkeypatch.context() as patch:
        readable = RawCustody.readable_journal
        halted = {"status": "halted", "incidents": []}
        patch.setattr(
            RawCustody,
            "readable_journal",
            lambda self: [
                e | halted if e.get("event") == "finished" else e for e in readable(self)
            ],
        )
        seen = world.service.proposal(decision.target)
        assert (seen["status"], seen["reconciliation"]["state"]) == ("outcome_unknown", "unclear")
        for command in COMMANDS:
            with _refused("outcome_unknown"):
                _decide(world.service, command, first[command], f"key-{command}")
    assert world.files() == stored
    assert _decide(world.service, "approve_policy", decision, "crashed")["report"] is not None


def _review_ingests(world: World) -> Path:
    return world.data / "custody" / REVIEW_CONNECTOR_ID / INGEST_JOURNAL


@pytest.mark.parametrize("landed", [True, False])
def test_an_unreadable_journal_line_does_not_block_settling(world, monkeypatch, landed):
    first, _ = _service_decisions(world)
    decision, rows = first["approve_policy"], world.review_rows()
    if landed:
        _interrupt(world, "approve_policy", decision, "before_record")
    else:

        def full_disk(self, result):
            raise OSError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(DatedRowLog, "write", full_disk)
            with _refused("review_not_recorded"):
                _decide(world.service, "approve_policy", decision, "crashed")
    path = _review_ingests(world)
    path.write_bytes(b'{"event":"fini{"event":\n' + path.read_bytes())

    seen = world.service.proposal(decision.target)["status"]
    assert seen == ("outcome_unknown" if landed else "proposed")
    assert ("unknown_outcome_decisions" in world.service.status()) == landed
    response = _decide(world.service, "approve_policy", decision, "crashed")
    assert response["report"]["status"] == "appended"
    assert world.review_rows() == rows + 1
    events = [entry["event"] for entry in world.journal()]
    assert events.count("decision_intent_abandoned") == (0 if landed else 1)
    assert world.service.proposal(decision.target)["status"] == "approved"


@pytest.mark.parametrize("left", ["one_of_two_rows", "part_of_a_row", "every_row"])
def test_a_failed_rollback_is_recovered_when_the_decision_is_settled(world, monkeypatch, left):
    first, _ = _service_decisions(world)
    decision, rows = first["approve_policy"], world.review_rows()
    normalize = service_module.ReviewConnector.normalize

    def two_rows(self, payload):
        for observation in normalize(self, payload):
            yield observation
            yield dataclasses.replace(observation, dimension="second")

    def cut_short(self, result):
        lines, _ = self.encode(result)
        data = "".join(line + "\n" for line in lines).encode()
        if left == "one_of_two_rows":
            data = lines[0].encode() + b"\n"
        elif left == "part_of_a_row":
            data = data[: len(data) // 2]
        with self.path.open("ab") as handle:
            handle.write(data)
        raise AppendRollbackFailed("the append and its rollback failed")

    with monkeypatch.context() as patch:
        if left == "one_of_two_rows":
            patch.setattr(service_module.ReviewConnector, "normalize", two_rows)
        patch.setattr(DatedRowLog, "write", cut_short)
        with _refused("review_not_recorded"):
            _decide(world.service, "approve_policy", decision, "crashed")
    report = json.loads(_review_ingests(world).read_text().splitlines()[-1])
    assert report["status"] == "halted" and ROLLBACK_FAILED in report["incidents"]

    response = _decide(world.service, "approve_policy", decision, "crashed")
    assert (response["report"] is None) == (left == "every_row")
    assert world.review_rows() == rows + 1
    events = [entry["event"] for entry in world.journal()]
    assert events.count("decision_intent_abandoned") == (0 if left == "every_row" else 1)
    repairs = [entry["event"] for entry in RawCustody(_review_ingests(world).parent).repairs()]
    assert ("partial_batch_rolled_back" in repairs) == (left == "one_of_two_rows")
    assert world.service.proposal(decision.target)["status"] == "approved"


@pytest.mark.parametrize("state", ["applied", "unclear"])
def test_status_lists_an_interrupted_direct_resolution(world, state):
    first, _ = _service_decisions(world)
    decision = first["resolve_item"]
    assert "unknown_outcome_decisions" not in world.service.status()
    _interrupt(world, "resolve_item", decision, "before_record")
    if state == "unclear":  # nothing readable is left about the ingest
        path = _review_ingests(world)
        path.write_bytes(b"{damaged\n" * len(path.read_bytes().splitlines()))
    intent = world.journal()[-1]
    stored = world.files()
    assert world.service.status()["unknown_outcome_decisions"] == {
        "count": 1,
        "decisions": [
            {
                "intent_id": intent["intent_id"],
                "command": "resolve_item",
                "proposal_id": None,
                "by": OWNER,
                "at": intent["at"],
                "result": {"item_id": decision.target},
                "state": state,
            }
        ],
    }
    assert world.files() == stored  # a read settles nothing
    if state == "unclear":
        with _refused("outcome_unknown"):
            _decide(world.service, "resolve_item", decision, "crashed")
        return
    _decide(world.service, "resolve_item", decision, "crashed")
    assert "unknown_outcome_decisions" not in world.service.status()


# -- journals written before decisions carried keys --------------------------------------------


def test_a_legacy_journal_reads_cleanly_and_takes_new_decisions(world):
    def proposed(number: int, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        ident = f"smp_{number:032x}"
        proposal = {
            "id": ident,
            "kind": kind,
            "body": body,
            "digest": digest({"kind": kind, "body": body}),
            "proposed_by": "agent",
            "proposed_at": VENDOR_AT,
            "rationale": None,
        }
        return {"event": "proposed", "id": ident, "proposal": proposal}

    def decided(entry: dict[str, Any], status: str, result: Any = None) -> dict[str, Any]:
        return {
            "event": "decided",
            "id": entry["id"],
            "status": status,
            "by": OWNER,
            "at": VENDOR_AT,
            "digest": entry["proposal"]["digest"],
            "result": result,
        }

    built, rejected, withdrawn, pending = (
        proposed(number, "build", {"vendor": {}}) for number in range(4)
    )
    policy = proposed(4, "policy", service_module.policy_from({"policy_id": "old"}).content())
    result = {VENDOR_CONNECTOR_ID: "appended"}
    lines = [
        built,
        decided(built, "succeeded", result),
        rejected,
        withdrawn,
        decided(rejected, "rejected"),
        decided(withdrawn, "withdrawn"),
        pending,
        policy,
    ]
    path = world.data / "custody" / REVIEW_CONNECTOR_ID / "proposals.jsonl"
    path.parent.mkdir(parents=True)
    legacy = "".join(canonical(line) + "\n" for line in lines)
    path.write_text(legacy)

    service = world.service
    assert {p["id"]: p["status"] for p in service.proposals()} == {
        built["id"]: "succeeded",
        rejected["id"]: "rejected",
        withdrawn["id"]: "withdrawn",
        pending["id"]: "proposed",
        policy["id"]: "proposed",
    }
    old = service.proposal(built["id"])
    assert (old["decided_by"], old["decided_at"], old["result"]) == (OWNER, VENDOR_AT, result)
    status = service.status()
    assert status["pending_proposals"] == 2
    assert "unknown_outcome_builds" not in status
    with _refused("proposal_not_pending"):
        service.reject(built["id"], built["proposal"]["digest"], by=OWNER, idempotency_key="old")

    def decide() -> list[dict[str, Any]]:
        return [
            service.reject(
                pending["id"], pending["proposal"]["digest"], by=OWNER, idempotency_key="k1"
            ),
            service.approve_policy(
                by=OWNER,
                proposal=(policy["id"], policy["proposal"]["digest"]),
                idempotency_key="k2",
            ),
        ]

    responses = decide()
    after = path.read_text()
    assert after.startswith(legacy)
    # The rejection, and the approval's intent and record.
    assert len(after.splitlines()) == len(lines) + 3
    assert decide() == responses
    assert path.read_text() == after
    assert service.proposal(pending["id"])["status"] == "rejected"
    assert service.proposal(policy["id"])["status"] == "approved"
    assert service.proposal(built["id"]) == old


# -- the HTTP API ------------------------------------------------------------------------------


class Api:
    """The routes on a real control app, with real owner and agent credentials."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.env = Env(tmp_path)
        shared = tmp_path / "shared"
        shared.mkdir()
        self.world = World.create(shared)
        config = {
            "data_root": str(self.world.data),
            "connectors": {VENDOR_CONNECTOR_ID: {"settings": {}}},
        }
        write_private(self.env.state / "research-data.json", json.dumps(config))
        monkeypatch.setattr(service_module, "_default_factory", self.world.connector)
        app = create_app(self.env.state)
        app.include_router(build_router())
        self.client = TestClient(app, raise_server_exceptions=False)
        name, value = (self.env.state / "owner.header").read_text().strip().split(": ", 1)
        self.owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
        self._keys = 0

    def agent(self, name: str, *scopes: str) -> dict[str, str]:
        self.env.agent(list(scopes), name=name)
        return {
            "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
            "X-Agent-Destination": "planner.local",
        }

    def get(self, path: str) -> dict[str, Any]:
        response = self.client.get(PREFIX + path, headers=self.owner)
        assert response.status_code == 200, response.text
        return response.json()

    def post(self, path: str, body: Mapping[str, Any], key: str, headers=None):
        headers = (headers or self.owner) | {"Idempotency-Key": key}
        return self.client.post(PREFIX + path, headers=headers, json=body)

    def decide(self, command: str, decision: Decision, key: str, headers=None):
        path = DECISION_PATHS[command].format(decision.target)
        return self.post(path, decision.body, key, headers)

    def propose(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        path = {"build": "/builds", "policy": "/policies"}.get(kind)
        if path is None:
            path, body = f"/review/{body['item_id']}/proposals", {"values": body["values"]}
        self._keys += 1
        response = self.post(path, body, f"proposal-{self._keys}")
        assert response.status_code == 201, response.text
        return response.json()

    def decisions(self) -> list[dict[str, Decision]]:
        proposal = self.propose("build", {"vendor": {}})
        build = Decision(proposal["id"], {"expected_digest": proposal["digest"]})
        built = self.decide("run_build", build, "seed")
        assert built.status_code == 200 and built.json()["status"] == "succeeded", built.text
        items = _delisting_items(self.get("/review"))
        return [_decisions(self.propose, items, number) for number in (0, 1)]


@pytest.fixture
def api(tmp_path, monkeypatch) -> Api:
    return Api(tmp_path, monkeypatch)


def _assert_conflict(response, code: str, *context: str) -> None:
    assert response.status_code == 409, (context, response.text)
    assert response.json()["code"] == code, (context, response.text)


def test_api_retries_replay_and_reused_keys_conflict_on_every_decision_route(api):
    world = api.world
    first, second = api.decisions()
    for command in COMMANDS:
        ingests, rows = world.ingests(), world.review_rows()
        records = len(_recorded(world.journal(), command))
        response = api.decide(command, first[command], f"key-{command}")
        assert response.status_code == 200, (command, response.text)
        stored = world.files()

        replay = api.decide(command, first[command], f"key-{command}")
        assert (replay.status_code, replay.json()) == (200, response.json()), command
        assert world.ingests() - ingests == (1 if command == "run_build" else 0), command
        assert world.review_rows() - rows == (1 if command in REVIEW_COMMANDS else 0), command
        assert len(_recorded(world.journal(), command)) == records + 1, command

        for what, changed in _changed(first[command], second[command]).items():
            refused = api.decide(command, changed, f"key-{command}")
            _assert_conflict(refused, "idempotency_conflict", command, what)
        other = _next_command(command)
        refused = api.decide(other, second[other], f"key-{command}")
        _assert_conflict(refused, "idempotency_conflict", command, other)
        assert world.files() == stored, command


def test_api_refuses_every_decision_under_a_restore_hold(api):
    first, _ = api.decisions()
    stored, ingests = api.world.files(), api.world.ingests()
    proposals = api.get("/proposals")["proposals"]
    _set_recovery(api.env.state / "tessera.sqlite3", "held_restore")
    for command in COMMANDS:
        refused = api.decide(command, first[command], f"key-{command}")
        _assert_conflict(refused, "restore_hold", command)
    assert api.world.files() == stored
    assert api.world.ingests() == ingests
    assert api.get("/proposals")["proposals"] == proposals  # reads still answer


def test_api_reports_a_running_build_and_then_a_killed_one(api):
    proposal = api.propose("build", {"vendor": {}})
    build = Decision(proposal["id"], {"expected_digest": proposal["digest"]})
    with _building_child(api.world, proposal, "child") as child:
        _assert_conflict(api.decide("run_build", build, "while-running"), "build_in_progress")
        _kill(child)
    seen = api.get(f"/proposals/{proposal['id']}")
    assert seen["status"] == "outcome_unknown"
    assert api.get("/status")["unknown_outcome_builds"] == {
        "count": 1,
        "builds": [seen["reconciliation"]],
    }
    for key in ("while-running", "after-the-crash"):
        _assert_conflict(api.decide("run_build", build, key), "outcome_unknown", key)
    assert api.world.ingests() == 1


# -- who may decide, and what does not exist ---------------------------------------------------


def test_agents_cannot_decide_or_withdraw_what_another_principal_proposed(api):
    first, _ = api.decisions()
    reader = api.agent("reader", "data:read")
    proposer = api.agent("proposer", "data:read", "data:propose")
    stored = api.world.files()
    for command in COMMANDS:
        if command == "withdraw":
            continue
        for name, agent in (("reader", reader), ("proposer", proposer)):
            refused = api.decide(command, first[command], f"{name}-{command}", agent)
            assert refused.status_code == 403, (command, name, refused.text)
            assert refused.json()["code"] == "owner_route_denied", (command, name)
    withdraw = first["withdraw"]  # proposed by the owner
    _assert_conflict(api.decide("withdraw", withdraw, "w1", proposer), "proposal_not_yours")
    assert api.decide("withdraw", withdraw, "w2", reader).status_code == 403
    assert api.world.files() == stored

    own = api.post("/builds", {"vendor": {}}, "own", proposer).json()
    mine = Decision(own["id"], {"expected_digest": own["digest"]})
    assert api.decide("withdraw", mine, "w3", proposer).json()["status"] == "withdrawn"


class _ToolServer:
    def __init__(self):
        self.tools: list[str] = []

    def tool(self, annotations=None):
        def register(function):
            self.tools.append(function.__name__)
            return function

        return register


def test_no_route_or_tool_submits_an_order():
    server = _ToolServer()
    registered = register_secmaster_tools(server, object())
    assert set(registered) == set(server.tools) == set(SECMASTER_TOOL_SCOPES)
    routes = build_router().routes
    assert len(routes) >= 19
    names = [*server.tools, *SECMASTER_TOOL_SCOPES]
    names += [text for route in routes for text in (route.path, route.name)]
    for name in names:
        for word in ("order", "execut", "broker"):  # "execut" covers trade_execute and execution
            assert word not in name.lower(), name


if __name__ == "__main__":
    _child_main(*sys.argv[1:])
