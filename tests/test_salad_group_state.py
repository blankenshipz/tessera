"""The read-only operator read of an attempt's Salad group (guardian ``group_state`` action,
control's receipted route and the CLI). Fakes only: a fake provider transport, temp state."""

from __future__ import annotations

import json
import sqlite3

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: E402,F401
from test_salad_safety_service import Provider, make_service, reservation  # noqa: E402
from test_salad_workload_jwt import GROUP  # noqa: E402

from tessera_control import cli, salad_group_state_api  # noqa: E402
from tessera_control.guardian_record_reader import (  # noqa: E402
    GuardianReaderSet,
    HttpsGuardianRecordReader,
)
from tessera_control.salad_group_state import (  # noqa: E402
    GROUP_STATE_MIN_INTERVAL_SECONDS,
    MAX_PROVIDER_READS,
    REPLY_KEYS,
)
from tessera_control.salad_group_state_api import EVENT, SaladGroupStateStore  # noqa: E402
from tessera_control.salad_server import GuardianRefused, GuardianUnavailable  # noqa: E402
from tessera_control.store import canonical_digest  # noqa: E402

MARKER = "synthetic-management-marker-not-a-credential"


def _result(status, observation=None, reason=None):
    return type("Result", (), dict(status=status, observation=observation, reason=reason))()


class Reads:
    """A fake Salad transport for the group-state reads only; every call is recorded."""

    def __init__(self):
        self.calls = []
        self.group = "running"  # running | stopped | gone | 5xx | timeout | malformed
        self.name = "found"  # found | not_found | 5xx | timeout
        self.listing = "complete"  # complete | partial | failed | listed

    def factory(self, selection):
        owner = self

        class Transport:
            def gpu_class(self, selection, secret):  # never used by group_state
                raise AssertionError("no rate read")

            def send(self, action, selection, provider_id, secret):
                owner.calls.append((action, provider_id))
                assert action == "read_group", action  # reads only, never a mutation
                if owner.group == "timeout":
                    raise TimeoutError("service_deadline")
                if owner.group == "5xx":
                    return _result("unknown", reason="provider_unavailable")
                if owner.group == "gone":
                    return _result("unknown", reason="group_gone")
                if owner.group == "malformed":
                    return _result("observed", dict(state="weird"))
                counts = dict(
                    allocating_count=0,
                    creating_count=0,
                    running_count=int(owner.group == "running"),
                    stopping_count=0,
                )
                return _result(
                    "observed",
                    dict(
                        provider_id=provider_id or GROUP,
                        state=owner.group,
                        instance_status_counts=counts,
                        instance_counts_complete=True,
                        pending_change=False,
                    ),
                )

            def read_name(self, selection, secret):
                owner.calls.append(("read_name", None))
                if owner.name == "timeout":
                    raise TimeoutError("service_deadline")
                if owner.name == "5xx":
                    return _result("unknown", reason="provider_unavailable")
                return _result("observed", dict(group_not_found=owner.name == "not_found"))

            def list_groups(self, selection, secret):
                owner.calls.append(("list_groups", None))
                if owner.listing == "failed":
                    return _result("unknown", reason="provider_unavailable")
                names = [selection.salad.group] if owner.listing == "listed" else ["other"]
                return _result(
                    "observed",
                    dict(
                        list_read="partial" if owner.listing == "partial" else "complete",
                        names=names,
                    ),
                )

        return Transport()


def _guardian_rows(root):
    """Every row of every table of the guardian's database (its whole state)."""
    db = sqlite3.connect(root / "service.db")
    try:
        tables = [
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")
        ]
        return {t: db.execute(f'SELECT * FROM "{t}"').fetchall() for t in tables}
    finally:
        db.close()


@pytest.fixture
def guardian(tmp_path):
    """A guardian holding one reservation; ``bind`` records the group identity."""
    tmp_path.chmod(0o700)
    clock = [100.0]
    provider = Provider()
    service = make_service(
        tmp_path, lambda: clock[0], ec.generate_private_key(ec.SECP256R1()), provider
    )
    body = reservation()
    service.loop()
    service.admin(body)
    reads = Reads()

    def bind():
        service.admin(
            dict(
                operation="bind",
                reservation=body["reservation"],
                provider_id=GROUP,
                allocation_id=None,
            )
        )

    def ask():
        service.transport_factory = reads.factory
        clock[0] += GROUP_STATE_MIN_INTERVAL_SECONDS
        before = _guardian_rows(tmp_path)
        reply = service.admin(dict(operation="group_state", reservation=body["reservation"]))
        assert _guardian_rows(tmp_path) == before  # no state change in the guardian DB
        assert set(reply) == REPLY_KEYS
        assert MARKER not in json.dumps(reply)  # the credential never leaves
        assert reply["provider_reads"] == len(reads.calls) <= MAX_PROVIDER_READS
        service.transport_factory = provider.factory
        return reply

    yield dict(service=service, body=body, reads=reads, bind=bind, ask=ask, clock=clock)
    service.close()


def test_bound_running_group_exists_with_its_instance_count(guardian):
    guardian["bind"]()
    reply = guardian["ask"]()
    assert reply["outcome"] == "exists" and reply["provider_status"] == "running"
    assert reply["instance_count"] == 1 and reply["instance_counts_complete"] is True
    assert reply["identity_used"] == "provider_id" and reply["provider_id"] == GROUP
    assert reply["identity_recorded"] is True and reply["detail"] is None
    assert reply["read_at"] == guardian["clock"][0]
    assert guardian["reads"].calls == [("read_group", GROUP)]


def test_bound_stopped_group_reads_stopped(guardian):
    guardian["bind"]()
    guardian["reads"].group = "stopped"
    reply = guardian["ask"]()
    assert (reply["outcome"], reply["provider_status"], reply["instance_count"]) == (
        "stopped",
        "stopped",
        0,
    )


def test_a_gone_group_is_absent_only_with_the_exact_name_404_and_a_complete_list(guardian):
    guardian["bind"]()
    reads = guardian["reads"]
    reads.group, reads.name = "gone", "not_found"
    reply = guardian["ask"]()
    assert reply["outcome"] == "absent" and reply["detail"] == "name_404_list_complete"
    assert reply["instance_count"] == 0 and reply["provider_status"] is None
    assert [c[0] for c in reads.calls] == ["read_group", "read_name", "list_groups"]


@pytest.mark.parametrize(
    "listing,detail",
    [
        ("partial", "list_partial"),
        ("failed", "list_unavailable"),
        ("listed", "name_404_but_listed"),
    ],
)
def test_a_404_without_a_complete_list_is_unreadable_never_absent(guardian, listing, detail):
    guardian["bind"]()
    reads = guardian["reads"]
    reads.group, reads.name, reads.listing = "gone", "not_found", listing
    reply = guardian["ask"]()
    assert reply["outcome"] == "unreadable" and reply["detail"] == detail


@pytest.mark.parametrize(
    "failure,detail", [("5xx", "provider_unavailable"), ("timeout", "timeout")]
)
def test_a_failed_or_timed_out_group_read_is_unreadable(guardian, failure, detail):
    guardian["bind"]()
    guardian["reads"].group = failure
    reply = guardian["ask"]()
    assert (reply["outcome"], reply["detail"]) == ("unreadable", detail)
    assert reply["instance_count"] is None and reply["provider_status"] is None


def test_a_gone_group_whose_name_read_fails_is_unreadable(guardian):
    guardian["bind"]()
    guardian["reads"].group, guardian["reads"].name = "gone", "5xx"
    reply = guardian["ask"]()
    assert reply["outcome"] == "unreadable"


def test_an_unrecorded_identity_says_so_and_uses_the_exact_name_lookup(guardian):
    reads = guardian["reads"]
    reads.name = "not_found"
    reply = guardian["ask"]()
    assert reply["identity_recorded"] is False and reply["identity_used"] == "group_name"
    assert reply["provider_id"] is None
    assert reply["group_name"] == guardian["body"]["proposal"]["selection"]["salad"]["group"]
    assert reply["outcome"] == "absent"
    assert [c[0] for c in reads.calls] == ["read_name", "list_groups"]
    # A present name is then read once (by name, never a bound id) for its state.
    reads.calls.clear()
    reads.name = "found"
    reply = guardian["ask"]()
    assert reply["outcome"] == "exists" and reply["provider_status"] == "running"
    assert reply["detail"] == "group_identity_unrecorded"
    assert reads.calls == [("read_name", None), ("read_group", None)]


@pytest.mark.parametrize("name", ["5xx", "timeout"])
def test_an_unrecorded_identity_whose_name_read_fails_is_unreadable(guardian, name):
    guardian["reads"].name = name
    reply = guardian["ask"]()
    assert reply["outcome"] == "unreadable" and reply["identity_recorded"] is False


def test_unknown_reservation_and_rate_are_refused_without_a_provider_call(guardian):
    service, reads = guardian["service"], guardian["reads"]
    service.transport_factory = reads.factory
    with pytest.raises(ValueError, match="reservation_missing"):
        service.admin(dict(operation="group_state", reservation="f" * 64))
    with pytest.raises(ValueError, match="invalid_admin_request"):
        service.admin(dict(operation="group_state", reservation="f" * 64, extra=1))
    reads.name = "not_found"
    service.admin(dict(operation="group_state", reservation=guardian["body"]["reservation"]))
    with pytest.raises(ValueError, match="group_state_rate_limited"):
        service.admin(dict(operation="group_state", reservation=guardian["body"]["reservation"]))
    assert len(reads.calls) == 2  # only the one admitted read


# -- control: the client method, the receipted route and the CLI ------------------------------


def _reply(reservation, **over):
    value = dict(
        reservation=reservation,
        outcome="exists",
        identity_used="provider_id",
        identity_recorded=True,
        provider_id=GROUP,
        group_name="tessera-group",
        instance_count=1,
        instance_counts_complete=True,
        provider_status="running",
        read_at=123.5,
        provider_reads=1,
        detail=None,
        group_label=None,
    )
    value.update(over)
    return value


class Client:
    """The guardian's admin channel: answers (or refuses) one ``group_state`` call."""

    def __init__(self, answer):
        self.answer, self.bodies = answer, []

    def _call(self, body):
        self.bodies.append(body)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer(body["reservation"])


@pytest.fixture(scope="module")
def started_world(tmp_path_factory):
    """One route-started Salad campaign for the module (the route only reads it)."""
    world = SaladWorld(tmp_path_factory.mktemp("control"))
    world.to_route_started()
    return world


@pytest.fixture
def control(started_world, monkeypatch):
    world = started_world
    salad = world.salad()
    reservation = canonical_digest([salad["route_id"], salad["proposal_digest"]])
    holder = {}
    monkeypatch.setattr(salad_group_state_api, "_guardian_reader", lambda: holder.get("reader"))
    store = SaladGroupStateStore(world.env.state)
    floor = world.env.query("SELECT COALESCE(MAX(cursor), 0) AS c FROM operator_audit_events")
    floor = floor[0]["c"]

    def read(attempt_id=None, actor=None):
        return store.read_group_state(
            actor or world.human, attempt_id or salad["attempt_id"], world.key("group-state")
        )

    def receipts():
        return [
            (row["decision"], row["project_id"], json.loads(row["payload_json"]))
            for row in world.env.query(
                "SELECT decision, project_id, payload_json FROM operator_audit_events "
                "WHERE event_type=? AND cursor>? ORDER BY cursor",
                EVENT,
                floor,
            )
        ]

    def state():
        return [
            world.env.query(f"SELECT * FROM {t} ORDER BY rowid")
            for t in ("campaign_stage_attempts", "campaign_salad_attempts", "execution_grants")
        ]

    return dict(
        world=world,
        reservation=reservation,
        salad=salad,
        holder=holder,
        read=read,
        receipts=receipts,
        state=state,
    )


@pytest.mark.parametrize(
    "over",
    [
        dict(),
        dict(outcome="stopped", provider_status="stopped", instance_count=0),
        dict(
            outcome="absent",
            identity_used="group_name",
            identity_recorded=False,
            provider_id=None,
            instance_count=0,
            provider_status=None,
            provider_reads=2,
            detail="name_404_list_complete",
        ),
        dict(outcome="unreadable", provider_status=None, instance_count=None, detail="timeout"),
    ],
    ids=["exists", "stopped", "absent_unrecorded", "unreadable"],
)
def test_control_relays_the_guardians_answer_and_receipts_it(control, over):
    client = Client(lambda r: _reply(r, **over))
    control["holder"]["reader"] = HttpsGuardianRecordReader(client)
    before = control["state"]()
    status, body = control["read"]()
    assert status == 200 and body["refusal"] is None
    assert body["outcome"] == (over.get("outcome") or "exists")
    assert body["reservation"] == control["reservation"]
    assert body["group_identity_unrecorded"] is (over.get("identity_recorded") is False)
    assert client.bodies == [{"operation": "group_state", "reservation": control["reservation"]}]
    assert control["state"]() == before  # control's own state is unchanged
    ((decision, project, payload),) = control["receipts"]()
    assert decision == "allowed" and project is not None
    assert payload["outcome"] == body["outcome"] and payload["attempt_id"] == body["attempt_id"]
    for key in ("identity_used", "instance_count", "provider_status", "read_at", "reservation"):
        assert payload[key] == body[key]
    assert MARKER not in json.dumps(body) + json.dumps(payload)


@pytest.mark.parametrize(
    "answer,refusal",
    [
        (GuardianRefused("reservation_missing"), "reservation_not_held"),
        (GuardianRefused("group_state_rate_limited"), "group_state_rate_limited"),
        (GuardianRefused("internal"), "guardian_refused"),
        (GuardianUnavailable(), "guardian_unavailable"),
    ],
)
def test_guardian_refusals_are_receipted_refusals(control, answer, refusal):
    control["holder"]["reader"] = HttpsGuardianRecordReader(Client(answer))
    status, body = control["read"]()
    assert status == 409 and body["outcome"] == "refused" and body["refusal"] == refusal
    ((decision, _, payload),) = control["receipts"]()
    assert decision == "denied" and payload["refusal"] == refusal


def test_a_malformed_guardian_answer_is_unreadable_never_absent(control):
    bad = lambda r: _reply(r, outcome="absent", detail=None)  # noqa: E731 - absent without proof
    control["holder"]["reader"] = HttpsGuardianRecordReader(Client(bad))
    status, body = control["read"]()
    assert status == 200 and body["outcome"] == "unreadable"
    assert body["detail"] == "guardian_reply_malformed"
    assert control["receipts"]()[0][2]["outcome"] == "unreadable"


def test_unknown_attempt_and_no_guardian_are_refused_and_receipted(control):
    client = Client(lambda r: _reply(r))
    control["holder"]["reader"] = HttpsGuardianRecordReader(client)
    status, body = control["read"](attempt_id="no-such-attempt")
    assert status == 404 and body["refusal"] == "attempt_not_found"
    assert client.bodies == []  # no guardian call for an attempt control does not know
    control["holder"]["reader"] = None
    status, body = control["read"]()
    assert status == 409 and body["refusal"] == "guardian_unconfigured"
    receipts = control["receipts"]()
    assert [(d, p["refusal"]) for d, _, p in receipts] == [
        ("denied", "attempt_not_found"),
        ("denied", "guardian_unconfigured"),
    ]
    assert receipts[0][1] is None and receipts[1][1] is not None


def test_another_organization_cannot_read_the_attempt(control):
    world = control["world"]
    client = Client(lambda r: _reply(r))
    control["holder"]["reader"] = HttpsGuardianRecordReader(client)
    status, body = control["read"](actor=world.env.other_org_human())
    assert status == 404 and body["refusal"] == "attempt_not_found" and client.bodies == []
    # The refusal is receipted in the caller's own organization, never the attempt's.
    ((decision, project, _),) = control["receipts"]()
    assert decision == "denied" and project is None


def test_with_several_guardians_only_the_holder_is_asked(control):
    reservation = control["reservation"]

    class Reader:
        def __init__(self, label, held):
            self.label, self.held, self.asked = label, held, []

        def holds(self, value):
            return (self.held, self.label)

        def group_state(self, value):
            self.asked.append(value)
            return {"outcome": "answered", "reply": _reply(value)}

    holder, other = Reader("guardian-a", True), Reader("guardian-b", False)
    control["holder"]["reader"] = GuardianReaderSet([other, holder])
    status, body = control["read"]()
    assert status == 200 and holder.asked == [reservation] and other.asked == []
    other.held = True  # two holders: nobody is asked
    status, body = control["read"]()
    assert status == 409 and body["refusal"] == "guardian_owner_unresolved"
    assert holder.asked == [reservation]


def test_the_cli_posts_with_a_fresh_key_and_prints_the_answer(tmp_path, capsys):
    header = tmp_path / "owner.header"
    header.write_text("Authorization: Bearer synthetic-owner\n")
    header.chmod(0o600)
    calls = []

    class Transport:
        def __init__(self, origin, authorization):
            pass

        def __call__(self, method, path, body=None, key=None):
            calls.append((method, path, body, key))
            return 200, {"outcome": "stopped", "attempt_id": "a/1"}

    argv = ["campaign", "salad-group-state", "--attempt-id", "a/1", "--owner-header", str(header)]
    for _ in range(2):
        assert cli.run_campaign(cli.parser().parse_args(argv), Transport) == 0
    assert [c[:3] for c in calls] == [
        ("POST", "/campaign-attempts/a%2F1/salad-group-state", {})
    ] * 2
    assert calls[0][3] != calls[1][3] and calls[0][3].startswith("salad-group-state-")
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["outcome"] == "stopped"
