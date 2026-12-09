"""Several real guardians sharing ONE Salad organization and project (fake provider only).

Each guardian has its own state directory and custody database, and reserves groups named
``attempt-<operation id>``. The project's group list is one shared list object, so every
guardian sees every other guardian's groups (and leftovers). Every provider call a guardian
makes is recorded with the group it names; the tests prove a guardian only ever acts on its
own groups, and that a foreign group in the shared list never counts as its own presence.
No network, no real provider."""

from __future__ import annotations

import hashlib

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec
from test_salad_guardian_read_budget import ListingProvider, _delete
from test_salad_safety_concurrent_frames import _body
from test_salad_safety_service import (
    GROUP,
    _kinds,
    claims,
    encoded,
    make_service,
    signed,
)

from tessera_control.salad_safety_service import (
    LOST_CREATE_MARGIN_SECONDS,
    SETTLED_GROUP_MIN_AGE_SECONDS,
)

OPS = {"a": "a" * 32, "b": "b" * 32, "c": "c" * 32}


class Tracked(ListingProvider):
    """A guardian's view of the shared project: its own fake state, the shared group list,
    and a log of (action, group named by the call, provider_id)."""

    def __init__(self, shared_groups):
        super().__init__()
        self.groups = shared_groups  # the SAME list object for every guardian
        self.log = []

    def factory(self, selection):
        inner = super().factory(selection)
        owner = self

        class Spy:
            def gpu_class(self, chosen, secret):
                return inner.gpu_class(chosen, secret)

            def read_absence(self, chosen, secret):
                return inner.read_absence(chosen, secret)

            def list_groups(self, chosen, secret):
                owner.log.append(("list_groups", None, None))  # project-wide, names no group
                return inner.list_groups(chosen, secret)

            def read_name(self, chosen, secret):
                owner.log.append(("read_name", chosen.salad.group, None))
                return inner.read_name(chosen, secret)

            def send(self, action, chosen, provider_id, secret):
                owner.log.append((action, chosen.salad.group, provider_id))
                return inner.send(action, chosen, provider_id, secret)

        return Spy()

    def named(self):
        return {group for _action, group, _pid in self.log if group is not None}

    def actions(self, action):
        return [entry for entry in self.log if entry[0] == action]


class Project:
    """One shared clock, key and group list; any number of guardians in their own dirs."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.clock = [100.0]
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.groups = [f"leftover-{i}" for i in range(20)]
        self.guardians = {}

    def add(self, label, **kwargs):
        root = self.tmp_path / label
        root.mkdir()
        root.chmod(0o700)
        provider = Tracked(self.groups)
        provider.now = self.clock
        service = make_service(root, lambda: self.clock[0], self.key, provider, **kwargs)
        service.resolver.expires_at = 100 + 86400
        self.guardians[label] = (service, provider)
        return service, provider

    def running(self, label, seconds=300, **body_kwargs):
        """Reserve and bind this guardian's own frame, listing its group in the project."""
        service, provider = self.guardians[label]
        body = _body(
            OPS[label],
            self.clock[0],
            seconds=seconds,
            workload_seconds=60,
            **body_kwargs,
        )
        service.loop()
        service.admin(body)
        service.admin(
            dict(
                operation="bind",
                reservation=body["reservation"],
                provider_id=GROUP,
                allocation_id=None,
            )
        )
        self.groups.append(own_group(body))
        provider.state = "running"
        service.loop()
        return body

    def pass_all(self, step=5):
        self.clock[0] += step
        for service, _provider in self.guardians.values():
            service.loop()

    def close(self):
        for service, _provider in self.guardians.values():
            service.close()


@pytest.fixture
def project(tmp_path):
    p = Project(tmp_path)
    yield p
    p.close()


def own_group(body):
    return body["proposal"]["selection"]["salad"]["group"]


def holds_row(service, body):
    """Whether this guardian's own custody database has the frame (``_row`` raises if not)."""
    return (
        service.db.execute(
            "SELECT 1 FROM reservations WHERE reservation=?", (body["reservation"],)
        ).fetchone()
        is not None
    )


def status(project, label, body):
    service = project.guardians[label][0]
    return service.admin(dict(operation="status", reservation=body["reservation"]))["status"]


def test_two_guardians_in_one_project_only_ever_name_their_own_groups(project):
    sa, pa = project.add("a")
    sb, pb = project.add("b")
    a, b = project.running("a"), project.running("b")
    assert own_group(a) != own_group(b)
    assert own_group(a) in project.groups and own_group(b) in project.groups
    before = {label: status(project, label, body) for label, body in (("a", a), ("b", b))}
    for _ in range(4):
        project.pass_all()
    # Each guardian's custody holds only its own frame.
    assert holds_row(sa, a) and not holds_row(sa, b)
    assert holds_row(sb, b) and not holds_row(sb, a)
    assert pa.named() == {own_group(a)} and pb.named() == {own_group(b)}
    assert {pid for _a, _g, pid in pa.log + pb.log if pid} == {GROUP}  # the fake's id
    assert pa.actions("read_instance") or pa.actions("read_group")
    assert pb.actions("read_instance") or pb.actions("read_group")
    assert {label: status(project, label, body) for label, body in (("a", a), ("b", b))} == before
    for action in ("stop", "delete"):
        assert not pa.actions(action) and not pb.actions(action)


def _lost_create(project, label="a"):
    """A reserved, never-bound, cancelled frame whose create was lost (its name is absent)."""
    service, provider = project.guardians[label]
    provider.group_missing = True
    body = _body(OPS[label], project.clock[0])
    service.loop()
    service.admin(body)
    service.admin(dict(operation="ready", reservation=body["reservation"]))
    service.admin(dict(operation="cancel", reservation=body["reservation"]))
    return body


def _frames(project):
    """A's lost create (reserved at t=100), then B's own running frame started shortly before
    A's lost-create margin ends, so B is well inside its own 300 s window when A's absence
    read is due. Returns (a, b)."""
    sa, _pa = project.guardians["a"]
    a = _lost_create(project)
    project.clock[0] = a["deadline"] + LOST_CREATE_MARGIN_SECONDS - 30
    sa.loop()
    return a, project.running("b", seconds=300)


def _run_lost_create_pass(project, a):
    project.clock[0] = a["deadline"] + LOST_CREATE_MARGIN_SECONDS
    for service, _provider in project.guardians.values():
        service.loop()


def test_a_lost_create_resolves_absent_despite_the_other_guardians_listed_group(project):
    sa, pa = project.add("a")
    sb, pb = project.add("b")
    a, b = _frames(project)
    assert own_group(b) in project.groups and own_group(a) not in project.groups
    b_status = status(project, "b", b)
    _run_lost_create_pass(project, a)
    # B's name in a COMPLETE shared list is never A's presence: A resolves absent as today.
    assert sa._row(a["reservation"])["lost_create_resolution"] is not None
    assert "lost_create_absent_reconciled" in _kinds(sa)
    assert "lost_create_late_group_observed" not in _kinds(sa)
    # B is untouched: no stop, no delete, nothing naming A's group, same status.
    row = sb._row(b["reservation"])
    assert row["recovery"] == 0 and row["budget_fenced"] == 0
    assert status(project, "b", b) == b_status
    assert not pb.actions("stop") and not pb.actions("delete")
    assert pb.named() == {own_group(b)}
    assert own_group(b) not in pa.named() and pa.named() <= {own_group(a)}
    assert "lost_create_absent_reconciled" not in _kinds(sb)
    # Only A's OWN name appearing later is A's late group; B's remained listed throughout.
    sa.next_absence[a["reservation"]] = project.clock[0]
    project.groups.append(own_group(a))
    sa.loop()
    assert sa._row(a["reservation"])["lost_create_resolution"] is None
    assert "lost_create_late_group_observed" in _kinds(sa)
    assert sb._row(b["reservation"])["recovery"] == 0
    assert not pb.actions("stop")


def test_a_partial_shared_list_never_resolves_a_lost_create_and_leaves_the_other_alone(project):
    sa, pa = project.add("a")
    sb, pb = project.add("b")
    a, b = _frames(project)
    # Several guardians' groups plus leftovers pass the 100-group listing page: the project
    # list is partial for everyone, so absence is unprovable and A needs its operator.
    project.groups.extend(f"other-guardian-{i}" for i in range(120))
    for provider in (pa, pb):
        provider.list_mode = "partial"
    _run_lost_create_pass(project, a)
    assert sa._row(a["reservation"])["lost_create_resolution"] is None
    assert "project_group_list_full" in _kinds(sa)
    assert "lost_create_absent_reconciled" not in _kinds(sa)
    row = sb._row(b["reservation"])
    assert row["recovery"] == 0 and row["budget_fenced"] == 0
    assert not pb.actions("stop") and not pb.actions("delete")
    assert pb.named() == {own_group(b)} and pa.named() <= {own_group(a)}


def _settled(project, label):
    """A frame stopped by its own confirmed read, with the workload output recorded."""
    service, provider = project.guardians[label]
    body = project.running(label)
    request = service._request(body["proposal"]["selection"]["salad"]["execution"]["argv"])
    payload = claims()
    salad = body["proposal"]["selection"]["salad"]
    payload["salad_workload_name"] = f"{salad['organization']}-{salad['project']}-{salad['group']}"
    token = signed(project.key, payload)
    assert service.workload("/v1/workload/begin-once", dict(binding=request), token)["granted"]
    output = {"schema": "isolated-output", "result": 1}
    digest = hashlib.sha256(encoded(output)).hexdigest()
    service.workload(
        "/v1/workload/output", dict(binding=request, output=output, sha256=digest), token
    )
    return body


def test_settled_group_cleanup_deletes_only_the_owning_guardians_group(project):
    sa, pa = project.add("a")
    sb, pb = project.add("b")
    a, b = _settled(project, "a"), _settled(project, "b")
    for provider in (pa, pb):
        provider.state = "stopped"
    project.pass_all()
    assert status(project, "a", a) == "stopped" and status(project, "b", b) == "stopped"
    for service, _provider in project.guardians.values():
        service.resolver.expires_at = project.clock[0] + 3 * SETTLED_GROUP_MIN_AGE_SECONDS
    project.clock[0] += SETTLED_GROUP_MIN_AGE_SECONDS
    sb.loop()
    # B is asked to delete A's reservation: it holds no such row, so it refuses and sends nothing.
    with pytest.raises(ValueError, match="reservation_missing"):
        sb.admin(
            dict(operation="delete_settled_group", reservation=a["reservation"]),
            accepted_at=project.clock[0],
        )
    assert not pb.actions("delete")
    # A deletes its own settled group, and only that one.
    reply = _delete(sa, a, project.clock)
    assert reply["deleted"] is True and reply["provider_id"] == GROUP
    assert [g for _a, g, _p in pa.actions("delete")] == [own_group(a)]
    assert not pb.actions("delete")
    assert not sb._row(b["reservation"])["group_deleted"]
    assert own_group(b) not in pa.named() and own_group(a) not in pb.named()
    # B still deletes its own afterwards, naming only its own group.
    assert _delete(sb, b, project.clock)["deleted"] is True
    assert [g for _a, g, _p in pb.actions("delete")] == [own_group(b)]
    assert [g for _a, g, _p in pa.actions("delete")] == [own_group(a)]


def test_one_guardians_total_cap_breach_stops_only_its_own_frame(project):
    # Simplest honest version: A's accrual is raised past its own total cap directly in A's
    # custody database (real accrual would need a slow multi-heartbeat run); the breach
    # handling itself is A's real loop. B has no cap and an untouched frame of its own.
    sa, pa = project.add("a", total_cap_cents=20)
    sb, pb = project.add("b")
    a, b = project.running("a"), project.running("b")
    with sa.db:
        sa.db.execute(
            "UPDATE reservations SET accrued_cents='25' WHERE reservation=?", (a["reservation"],)
        )
    for _ in range(4):
        project.pass_all(1)
    assert "total_cap_breached" in _kinds(sa)
    row_a, row_b = sa._row(a["reservation"]), sb._row(b["reservation"])
    assert row_a["budget_fenced"] == 1 and row_a["recovery"] == 1
    assert [g for _a, g, _p in pa.actions("stop")] == [own_group(a)]
    assert row_b["budget_fenced"] == 0 and row_b["recovery"] == 0
    assert not pb.actions("stop") and "total_cap_breached" not in _kinds(sb)
    assert pb.named() == {own_group(b)}


def test_holds_answers_for_own_reservations_only_and_echoes_the_label(project):
    sa, _pa = project.add("a", group_label="pair-a")
    sb, _pb = project.add("b", group_label="pair-b")
    sc, _pc = project.add("c")  # no group_label: legacy, unchanged
    a, b, c = project.running("a"), project.running("b"), project.running("c")
    bodies = dict(a=a, b=b, c=c)
    labels = dict(a="pair-a", b="pair-b", c=None)
    for label, (service, _provider) in project.guardians.items():
        for other, body in bodies.items():
            reply = service.admin(dict(operation="holds", reservation=body["reservation"]))
            assert reply == dict(
                reservation=body["reservation"], held=other == label, group_label=labels[label]
            )
    unknown = project.guardians["a"][0].admin(dict(operation="holds", reservation="f" * 64))
    assert unknown["held"] is False and unknown["group_label"] == "pair-a"
    with pytest.raises(ValueError, match="invalid_admin_request"):
        sa.admin(dict(operation="holds", reservation="not-a-reservation"))
    assert not holds_row(sb, a)  # holds wrote nothing
