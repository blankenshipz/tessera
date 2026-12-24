"""Bounded restart resume of the Salad safety service and its stale-socket startup (ADR 0242).

A restart inside ``restart_resume_seconds`` of the last persisted loop pass keeps a frame armed
only while its own heartbeat, poll and deadline rules still hold with the outage counted, and
it needs no state that died with the process. Every other frame takes the ordinary
``guardian_restart`` stop. A socket left by a crash (no listener) is removed at startup;
anything else at the path is refused as ``unsafe_socket``.

Temporary databases, fake clocks and fake provider transports only; no network, no provider.
"""

import hashlib
import json
import os
import socket

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from test_guardian_startup_check import (  # noqa: E402,F401
    good_config,
    home,
    no_network,
    write_config,
)
from test_salad_input_delivery import case, give, tiny_chunks  # noqa: E402,F401
from test_salad_safety_service import Provider, make_service, reservation  # noqa: E402
from test_salad_workload_jwt import GROUP, claims, signed  # noqa: E402

from tessera_control import salad_safety_service as guardian  # noqa: E402
from tessera_control.exit_codes import CONFIG_REFUSED, RUNTIME_FAILURE  # noqa: E402
from tessera_control.salad_safety_service import (  # noqa: E402
    DEFAULT_RESTART_RESUME_SECONDS,
    MAX_RESTART_RESUMES_PER_FRAME,
    RESTART_RESUMED_KIND,
    UnsafeSocket,
    clear_stale_socket,
    encoded,
    liveness_bounds,
    validate_guardian_config,
)

BOUND = DEFAULT_RESTART_RESUME_SECONDS


class World:
    """One armed, running, bound frame on a fake clock whose workload has begun."""

    def __init__(self, root, *, ready=True, **settings):
        root.mkdir(mode=0o700, exist_ok=True)
        root.chmod(0o700)
        self.root, self.clock = root, [100.0]
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.provider = Provider()
        self.settings = settings
        self.service = make_service(
            root, lambda: self.clock[0], self.key, self.provider, **settings
        )
        self.body = reservation(seconds=300)
        self.service.loop()
        self.service.admin(self.body)
        if ready:
            self.service.admin(dict(operation="ready", reservation=self.reservation))
        self.service.admin(
            dict(
                operation="bind",
                reservation=self.reservation,
                provider_id=GROUP,
                allocation_id=None,
            )
        )
        self.provider.state = "running"
        self.service.loop()
        self.request = self.service._request(
            self.body["proposal"]["selection"]["salad"]["execution"]["argv"]
        )
        payload = claims()
        salad = self.body["proposal"]["selection"]["salad"]
        payload["salad_workload_name"] = (
            f"{salad['organization']}-{salad['project']}-{salad['group']}"
        )
        self.token = signed(self.key, payload)
        assert self.service.workload(
            "/v1/workload/begin-once", dict(binding=self.request), self.token
        )["granted"]

    @property
    def reservation(self):
        return self.body["reservation"]

    @property
    def operation(self):
        return self.request["operation"]

    def step(self, seconds=5, beat=True):
        self.clock[0] += seconds
        self.service.loop()
        if beat:
            self.service.admin(dict(operation="heartbeat", reservation=self.reservation))

    def restart(self, outage, **kwargs):
        self.service.close()
        self.clock[0] += outage
        self.service = make_service(
            self.root, lambda: self.clock[0], self.key, self.provider, **self.settings, **kwargs
        )

    def row(self):
        return self.service._row(self.reservation)

    def status(self):
        return self.service.admin(dict(operation="status", reservation=self.reservation))

    def resumed_events(self):
        return self.service.db.execute(
            "SELECT detail FROM events WHERE reservation=? AND kind=?",
            (self.reservation, RESTART_RESUMED_KIND),
        ).fetchall()

    def finish(self):
        """Retain the output, let the group stop, import: the frame's closing record."""
        output = {"schema": "isolated-output", "result": 7}
        digest = hashlib.sha256(encoded(output)).hexdigest()
        assert self.service.workload(
            "/v1/workload/output",
            dict(binding=self.request, output=output, sha256=digest),
            self.token,
        )["retained"]
        self.provider.state = "stopped"
        self.step(beat=False)
        status = self.status()
        assert status["status"] == "stopped"
        imported = self.service.admin(dict(operation="import", reservation=self.reservation))
        assert imported["output"] == output
        return status

    def record(self):
        """Frame record rows without their timestamps (kinds and details, in order)."""
        return [
            (kind, detail)
            for kind, detail in self.service.db.execute(
                "SELECT kind, detail FROM frame_records WHERE reservation=? ORDER BY sequence",
                (self.reservation,),
            )
        ]

    def close(self):
        self.service.close()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.step()
    yield w
    w.close()


def _stopped_by_restart(w):
    row = w.row()
    assert row["recovery"] == 1 and row["stop_cause"] == "guardian_restart"
    assert w.service.guardian.status(w.operation)["stop_cause"] == "guardian_restart"
    assert w.resumed_events() == []
    assert w.service.restart_resumed == frozenset()


# --- the drill: a restart inside the bound --------------------------------------------------


def test_restart_inside_the_bound_resumes_and_finishes_like_an_uninterrupted_run(tmp_path):
    interrupted = World(tmp_path / "interrupted")
    plain = World(tmp_path / "plain")
    try:
        for w in (interrupted, plain):
            w.step()
        interrupted.restart(5, restart_resume_seconds=BOUND)
        plain.clock[0] += 5
        row = interrupted.row()
        assert row["recovery"] == 0 and row["stop_cause"] is None
        state = interrupted.service.guardian.status(interrupted.operation)
        assert state["status"] == "armed" and state["reason"] == "armed"
        assert state["stop_cause"] is None
        assert interrupted.service.restart_resumed == {interrupted.reservation}
        (detail,) = interrupted.resumed_events()
        assert json.loads(detail[0]) == {"outage_seconds": 5.0}
        for w in (interrupted, plain):
            w.service.loop()
            w.service.admin(dict(operation="heartbeat", reservation=w.reservation))
            # The workload's one-use begin stays consumed across the restart.
            with pytest.raises(ValueError, match="consumed"):
                w.service.workload("/v1/workload/begin-once", dict(binding=w.request), w.token)
            w.step()
            assert w.status()["stop_cause"] is None
        finals = [w.finish() for w in (interrupted, plain)]
        assert finals[0]["frame_record"]["verdict"] == finals[1]["frame_record"]["verdict"]
        assert finals[0]["stop_cause"] == finals[1]["stop_cause"]
        assert interrupted.record() == plain.record()
        # Exactly one create admission, and the service never created or stopped twice.
        assert [k for k, _ in interrupted.record()].count("ready") == 1
        assert "create" not in interrupted.provider.calls
        assert interrupted.provider.calls.count("stop") == plain.provider.calls.count("stop")
    finally:
        interrupted.close()
        plain.close()


def test_past_the_bound_is_the_stop_only_restart(world):
    world.restart(11, restart_resume_seconds=10)
    _stopped_by_restart(world)
    world.service.loop()
    assert "stop" in world.provider.calls


def test_the_same_outage_resumes_under_a_longer_bound(world):
    world.restart(11, restart_resume_seconds=BOUND)
    assert world.row()["recovery"] == 0


def test_bound_zero_is_the_stop_only_restart(world):
    world.restart(1, restart_resume_seconds=0)
    _stopped_by_restart(world)


def test_the_constructor_default_is_the_stop_only_restart(world):
    world.restart(1)
    _stopped_by_restart(world)


def test_missing_or_unreadable_liveness_is_an_unbounded_outage(world):
    world.service.db.execute("DELETE FROM service_state")
    world.service.db.commit()
    world.restart(1, restart_resume_seconds=BOUND)
    _stopped_by_restart(world)


def test_liveness_in_the_future_is_refused(world):
    with world.service.db:
        world.service.db.execute(
            "UPDATE service_state SET value=? WHERE name='alive_at'", (world.clock[0] + 60,)
        )
    world.restart(1, restart_resume_seconds=BOUND)
    _stopped_by_restart(world)


def _silent_steps(w, seconds):
    """Loop passes (the service stays alive) with no heartbeat for ``seconds``."""
    for _ in range(int(seconds // 5)):
        w.step(beat=False)


def test_heartbeat_bound_lapsed_during_the_outage_stops(world):
    bound = world.service.heartbeat_silence_seconds  # ADR 0238: the configured bound
    _silent_steps(world, bound - 5)
    assert world.row()["recovery"] == 0
    world.restart(6, restart_resume_seconds=BOUND)  # silence passes the bound in the outage
    _stopped_by_restart(world)


def test_a_configured_larger_heartbeat_bound_is_honoured(tmp_path):
    for outage, resumes in ((20, True), (40, False)):
        w = World(tmp_path / str(outage), heartbeat_silence_seconds=90)
        try:
            w.step()
            assert w.service.heartbeat_silence_seconds == 90
            _silent_steps(w, 55)  # past the 60 s default, inside the configured 90 s
            w.restart(outage, restart_resume_seconds=BOUND)
            if resumes:
                assert w.row()["recovery"] == 0 and w.service.restart_resumed
                w.service.loop()
                assert w.row()["recovery"] == 0
            else:
                _stopped_by_restart(w)
        finally:
            w.close()


def test_missed_guardian_poll_during_the_outage_stops(world):
    # The service row's heartbeat is fresh, but the guardian has not polled for > 2 polls.
    with world.service.guardian.db:
        world.service.guardian.db.execute(
            "UPDATE assignments SET last_poll=? WHERE operation=?",
            (world.clock[0] - world.service.missed_poll_seconds - 1, world.operation),
        )
    world.restart(1, restart_resume_seconds=BOUND)
    _stopped_by_restart(world)


def test_deadline_passed_during_the_outage_stops(world):
    deadline = world.row()["deadline"]
    with world.service.db:
        world.service.db.execute(
            "UPDATE service_state SET value=? WHERE name='alive_at'", (deadline - 1,)
        )
    world.clock[0] = deadline - 1
    world.restart(2, restart_resume_seconds=BOUND)
    _stopped_by_restart(world)


@pytest.mark.parametrize(
    "column,value",
    [
        ("allocation_uncertain", 1),
        ("budget_fenced", 1),
        ("rate_unknown", 1),
        ("watch_needs_operator", 1),
        ("allocation_pending", "{}"),
        ("input_ticket_installed", 1),
        # ADR 0238: the lost-create needs-operator clock.
        ("absence_needs_operator", 1),
        ("absence_unconfirmed_since", 50.0),
        ("absence_unconfirmed_reason", "list_partial"),
    ],
)
def test_persisted_unsettled_state_stops(world, column, value):
    with world.service.db:
        world.service.db.execute(
            f"UPDATE reservations SET {column}=? WHERE reservation=?", (value, world.reservation)
        )
    world.restart(1, restart_resume_seconds=BOUND)
    _stopped_by_restart(world)


def test_a_frame_already_stopping_keeps_its_own_cause(world):
    world.service.admin(dict(operation="cancel", reservation=world.reservation))
    world.restart(1, restart_resume_seconds=BOUND)
    assert world.row()["stop_cause"] == "control_cancel"
    assert world.resumed_events() == []


def test_resumes_are_bounded_per_frame(world):
    for _ in range(MAX_RESTART_RESUMES_PER_FRAME):
        world.restart(1, restart_resume_seconds=BOUND)
        assert world.row()["recovery"] == 0
        world.step()
    world.restart(1, restart_resume_seconds=BOUND)
    row = world.row()
    assert row["recovery"] == 1 and row["stop_cause"] == "guardian_restart"
    assert world.service.restart_resumed == frozenset()
    assert (
        world.service.db.execute(
            "SELECT count(*) FROM events WHERE kind=?", (RESTART_RESUMED_KIND,)
        ).fetchone()[0]
        == MAX_RESTART_RESUMES_PER_FRAME
    )


def test_unbound_frame_after_a_create_admission_stops(tmp_path):
    tmp_path.chmod(0o700)
    clock = [100.0]
    key, provider = ec.generate_private_key(ec.SECP256R1()), Provider()
    service = make_service(tmp_path, lambda: clock[0], key, provider)
    body = reservation(seconds=300)
    service.loop()
    service.admin(body)
    service.admin(dict(operation="ready", reservation=body["reservation"]))
    service.loop()
    service.close()
    clock[0] += 1
    service = make_service(tmp_path, lambda: clock[0], key, provider, restart_resume_seconds=BOUND)
    try:
        row = service._row(body["reservation"])
        assert row["recovery"] == 1 and row["stop_cause"] == "guardian_restart"
    finally:
        service.close()


def test_unbound_frame_never_admitted_resumes(tmp_path):
    tmp_path.chmod(0o700)
    clock = [100.0]
    key, provider = ec.generate_private_key(ec.SECP256R1()), Provider()
    service = make_service(tmp_path, lambda: clock[0], key, provider)
    body = reservation(seconds=300)
    service.loop()
    service.admin(body)
    service.loop()
    service.close()
    clock[0] += 1
    service = make_service(tmp_path, lambda: clock[0], key, provider, restart_resume_seconds=BOUND)
    try:
        assert service._row(body["reservation"])["recovery"] == 0
        service.loop()
        # A create admission still works after the resume.
        assert service.admin(dict(operation="ready", reservation=body["reservation"]))
    finally:
        service.close()


def test_a_guardian_that_cannot_open_leaves_every_frame_stop_only(world, monkeypatch):
    world.service.close()

    def refused(*args, **kwargs):
        raise ValueError("guardian_already_owned")

    monkeypatch.setattr(guardian, "SaladGuardian", refused)
    with pytest.raises(ValueError, match="guardian_already_owned"):
        make_service(
            world.root,
            lambda: world.clock[0],
            world.key,
            world.provider,
            restart_resume_seconds=BOUND,
        )
    monkeypatch.undo()
    world.service = make_service(world.root, lambda: world.clock[0], world.key, world.provider)
    assert world.row()["recovery"] == 1 and world.row()["stop_cause"] == "guardian_restart"


# --- lost in-memory inputs ------------------------------------------------------------------


def test_installed_input_ticket_is_persisted_and_forces_stop_only(case):  # noqa: F811
    assert give(case)["state"] == "ready"
    assert case.service._row(case.body["reservation"])["input_ticket_installed"] == 1
    case.service.loop()
    case.service.close()
    case.clock[0] += 1
    case.service = make_service(
        case.root, lambda: case.clock[0], case.key, case.provider, restart_resume_seconds=BOUND
    )
    row = case.service._row(case.body["reservation"])
    assert row["recovery"] == 1 and row["stop_cause"] == "guardian_restart"


# --- configuration --------------------------------------------------------------------------


def test_config_key_default_range_and_type():
    base = {
        "state_directory": "/x",
        "credential_directory": "/x",
        "credential_reference": "credential-ref:salad-guardian",
        "credential_version": 1,
        "organization_ids": {"acme": "org"},
        "destination": "d",
        "listen_host": "127.0.0.1",
        "listen_port": 9443,
        "tls_certificate": "/x",
        "tls_key": "/x",
        "admin_token_file": "/x",
    }
    assert validate_guardian_config(base)["restart_resume_seconds"] == 120
    assert (
        validate_guardian_config(base | {"restart_resume_seconds": 0})["restart_resume_seconds"]
        == 0
    )
    assert (
        validate_guardian_config(base | {"restart_resume_seconds": 600})["restart_resume_seconds"]
        == 600
    )
    for bad in (-1, 601, 1.5, True, "60", None):
        with pytest.raises(ValueError) as caught:
            validate_guardian_config(base | {"restart_resume_seconds": bad})
        assert str(caught.value) in {
            "invalid_restart_resume_seconds",
            "invalid_config_value: restart_resume_seconds",
        }


# --- stale socket ---------------------------------------------------------------------------


@pytest.fixture
def run_dir(tmp_path):
    directory = tmp_path / "run"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory


def _stale(path):
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.bind(str(path))
    holder.close()  # the file stays; nobody listens


def test_stale_socket_without_a_peer_is_removed(run_dir):
    path = run_dir / "g.sock"
    _stale(path)
    assert clear_stale_socket(path) is True
    assert not os.path.lexists(path)
    assert clear_stale_socket(path) is False  # nothing there: nothing to do


def test_live_peer_is_refused(run_dir):
    path = run_dir / "g.sock"
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    peer.bind(str(path))
    peer.listen(1)
    try:
        with pytest.raises(UnsafeSocket) as caught:
            clear_stale_socket(path)
        assert str(caught.value) == "unsafe_socket" and caught.value.detail == "live_peer"
        assert not caught.value.config_refused
        assert os.path.lexists(path)
    finally:
        peer.close()


def test_non_socket_file_is_refused(run_dir):
    path = run_dir / "g.sock"
    path.write_text("not a socket")
    with pytest.raises(UnsafeSocket) as caught:
        clear_stale_socket(path)
    assert caught.value.detail == "not_a_socket" and caught.value.config_refused
    assert path.read_text() == "not a socket"


def test_symlink_to_a_stale_socket_is_refused_and_never_followed(run_dir, tmp_path):
    target = run_dir / "real.sock"
    _stale(target)
    link = run_dir / "g.sock"
    link.symlink_to(target)
    with pytest.raises(UnsafeSocket) as caught:
        clear_stale_socket(link)
    assert caught.value.detail == "not_a_socket"
    assert os.path.lexists(link) and os.path.lexists(target)


def test_unsafe_directory_is_refused(run_dir):
    path = run_dir / "g.sock"
    _stale(path)
    run_dir.chmod(0o755)
    with pytest.raises(UnsafeSocket) as caught:
        clear_stale_socket(path)
    assert caught.value.detail == "unsafe_directory"
    assert os.path.lexists(path)


def _socket_config(home):  # noqa: F811
    path = home / "run" / "g.sock"
    cfg = {**good_config(home), "unix_socket": str(path), "proxy_uid": os.getuid()}
    return write_config(home, cfg), path


def test_startup_removes_a_stale_socket_and_serves(home, monkeypatch, capsys):  # noqa: F811
    config, path = _socket_config(home)
    _stale(path)
    monkeypatch.setattr(guardian, "SafetyHTTPServer", lambda *a, **k: object())
    seen = {}

    def fake_serve(service, server, *, unix_listener=None, **kwargs):
        seen["bound"] = unix_listener is not None and os.path.lexists(path)

    monkeypatch.setattr(guardian, "serve", fake_serve)
    assert guardian.main(["--run", "--config", config]) == 0
    assert seen["bound"]
    assert "stale_socket_removed" in capsys.readouterr().err


def test_startup_refuses_a_live_peer_restartably_with_an_alert(home, monkeypatch, capsys):  # noqa: F811
    config, path = _socket_config(home)
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    peer.bind(str(path))
    peer.listen(1)
    monkeypatch.setattr(guardian, "SafetyHTTPServer", lambda *a, **k: object())
    health = home / "health.json"
    try:
        code = guardian.main(["--run", "--config", config, "--health-file", str(health)])
    finally:
        peer.close()
    assert code == RUNTIME_FAILURE
    captured = capsys.readouterr()
    line = json.loads(captured.err.strip().splitlines()[-1])
    assert line == {
        "action": "startup_refused",
        "detail": "live_peer",
        "reason": "unsafe_socket",
        "service": "salad-guardian",
    }
    assert json.loads(captured.out.strip()) == {"state": "unavailable", "reason": "unsafe_socket"}
    document = json.loads(health.read_text())
    assert document["state"] == "stopped" and document["alert"] == "unsafe_socket"
    assert document["last_error_class"] == "UnsafeSocket"


def test_startup_refuses_a_non_socket_as_a_config_refusal(home, monkeypatch, capsys):  # noqa: F811
    config, path = _socket_config(home)
    path.write_text("x")
    monkeypatch.setattr(guardian, "SafetyHTTPServer", lambda *a, **k: object())
    assert guardian.main(["--run", "--config", config]) == CONFIG_REFUSED
    assert '"detail": "not_a_socket"' in capsys.readouterr().err
    assert path.read_text() == "x"


def test_a_restart_with_other_liveness_bounds_resumes_the_run(world):
    """The bounds come from the service's configuration (a frame count or liveness change), not
    from the run: the resumed frame raises its liveness bounds to the slower loop."""
    stored = json.loads(
        world.service.guardian.db.execute("SELECT assignment FROM assignments").fetchone()[0]
    )
    world.restart(5, restart_resume_seconds=BOUND, max_open_billable_frames=2)
    world.service.loop()
    row = world.row()
    assert row["recovery"] == 0 and row["stop_cause"] is None
    assert world.status()["status"] == "armed"
    assert not world.service.db.execute(
        "SELECT 1 FROM events WHERE kind='loop_frame_failed'"
    ).fetchall()
    rearmed = json.loads(
        world.service.guardian.db.execute("SELECT assignment FROM assignments").fetchone()[0]
    )
    heartbeat_seconds, missed_poll_seconds = liveness_bounds(2, None, None)
    assert rearmed == {
        **stored,
        "heartbeat_seconds": heartbeat_seconds,
        "poll_seconds": missed_poll_seconds / 2,
    }
    world.step()
    assert world.finish()["status"] == "stopped"


def test_a_stop_only_frame_keeps_being_accounted_after_a_liveness_change(world):
    world.restart(BOUND + 5, restart_resume_seconds=BOUND, max_open_billable_frames=2)
    world.provider.state = "stopped"
    world.service.loop()
    world.step(beat=False)
    assert not world.service.db.execute(
        "SELECT 1 FROM events WHERE kind='loop_frame_failed'"
    ).fetchall()
    assert world.status()["status"] == "stopped"
