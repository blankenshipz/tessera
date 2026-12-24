"""Administration refusals: the application's status and detail, plus a stable code."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from tessera_control import admin, provider_trust, smoke_credentials
from tessera_control.admin_api import AdminErrorRoute, project_router, trust_router
from tessera_control.api import create_app
from tessera_control.store import Conflict, Forbidden, NotFound, StoreError, initialize_state

MISSING = "admin_" + "0" * 32


def future(minutes=30):
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat()


class World:
    def __init__(self, tmp_path):
        self.state = tmp_path / "control"
        initialize_state(self.state)
        self.app = create_app(self.state)
        self.client = TestClient(self.app)
        name, token = (self.state / "owner.header").read_text().strip().split(": ", 1)
        self.owner = {name: token}
        self.keys = 0
        self.project = self.post("/projects", {"name": "Admin"}).json()["id"]
        self.records = f"/admin/projects/{self.project}/records"
        external = {"actions": ["campaign:read"], "destination": "planner.local"}
        for name, kind, audience, extra in (
            ("human_session", "human_session", "control", {}),
            ("agent", "agent", "control", {}),
            ("external_agent", "agent", "control", {"external_agent": external}),
            ("worker", "worker", "worker", {}),
        ):
            secret = name + "_" + "x" * 48
            body = {
                "kind": kind,
                "audience": audience,
                "project_id": self.project,
                "expires_at": future(60),
                "token": secret,
                **extra,
            }
            assert self.post("/credentials", body).status_code == 201
            setattr(self, name, {"Authorization": f"Bearer {secret}"})

    def post(self, path, body=None, who=None, key=None):
        self.keys += 1
        headers = (who or self.owner) | {"Idempotency-Key": key or f"key-{self.keys}"}
        return self.client.post(path, headers=headers, json=body)

    def get(self, path, who=None):
        return self.client.get(path, headers=who or self.owner)

    def create(self, spec, who=None):
        response = self.post(self.records, {"spec": spec}, who)
        assert response.status_code == 201, response.text
        return response.json()

    def command(self, record, action, who=None, revision=None, key=None, **extra):
        revision = record["revision"] if revision is None else revision
        body = {"expected_revision": revision, "action": action, **extra}
        return self.post(f"{self.records}/{record['id']}/commands", body, who, key)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture(scope="module")
def shared(tmp_path_factory):
    """One service for the tests that write nothing."""
    return World(tmp_path_factory.mktemp("shared"))


def config(**extra):
    return {"kind": "configuration", "component": "execution_target", "provider": "salad", **extra}


def secret(**extra):
    return {
        "kind": "secret",
        "backend": "fake",
        "purpose": "salad_management",
        "provider": "salad",
        "audience": "server_proxy",
        "expires_at": future(),
        **extra,
    }


def refused(response, status, code, detail):
    assert (response.status_code, response.json()) == (status, {"detail": detail, "code": code})


def test_each_generic_status_keeps_its_detail_and_gains_a_code(world):
    key_detail = "A valid Idempotency-Key is required."
    reload = "/admin/provider-trust/reload"
    refused(world.client.post(reload, headers=world.owner), 400, "invalid", key_detail)
    refused(world.post(reload, key="k" * 129), 400, "invalid", key_detail)
    refused(world.client.get(world.records), 401, "unauthorized", "Unauthorized")
    refused(
        world.get("/admin/provider-trust", world.agent),
        403,
        "forbidden",
        "An enrolled external-agent credential is required.",
    )
    refused(world.get("/admin/projects/other/records"), 404, "not_found", "Project was not found.")
    refused(
        world.get(f"{world.records}/{MISSING}/salad-setup"),
        404,
        "not_found",
        "Administrative record not found.",
    )
    assert world.post(world.records, {"spec": config()}, key="same").status_code == 201
    refused(
        world.post(world.records, {"spec": secret()}, key="same"),
        409,
        "conflict",
        "Idempotency key was already used with a different request.",
    )


def test_validation_errors_are_coded_and_never_echo_the_input(shared):
    planted = "planted-secret-value"
    answers = [
        shared.post(shared.records, {"spec": {"kind": planted}}),
        shared.client.post(
            shared.records,
            headers=shared.owner | {"Idempotency-Key": "bad", "Content-Type": "application/json"},
            content="{" + planted,
        ),
        shared.get(shared.records + f"?limit={planted}"),
        shared.get(f"/admin/projects/{planted}!/records"),
    ]
    for answer in answers:
        refused(answer, 422, "invalid_request", "Invalid request.")


def test_existing_access_codes_are_unchanged(shared):
    for path in (
        f"/admin/projects/{shared.project}/audit",
        f"{shared.records}/{MISSING}/enrollment",
    ):
        answer = shared.get(path, shared.agent)
        assert answer.status_code == 403
        assert answer.json()["code"] == "owner_route_denied"
        assert answer.json()["detail"].startswith("This route is for the owner:")
    answer = shared.post("/admin/provider-trust/reload", who=shared.agent)
    assert (answer.status_code, answer.json()["code"]) == (403, "owner_route_denied")
    answer = shared.get(shared.records, shared.agent | {"X-Tessera-Automation": "label"})
    assert (answer.status_code, answer.json()["code"]) == (403, "automation_label_not_owner")


def test_a_worker_credential_is_refused_by_route_and_label(shared):
    """401 on ordinary routes, 403 on owner routes, and a label header is refused on both."""
    audit = f"/admin/projects/{shared.project}/audit"
    enrollment = f"{shared.records}/{MISSING}/enrollment"
    reload = "/admin/provider-trust/reload"
    for path in (shared.records, "/admin/provider-trust"):
        refused(shared.get(path, shared.worker), 401, "unauthorized", "Unauthorized")
    refused(
        shared.post(shared.records, {"spec": config()}, shared.worker),
        401,
        "unauthorized",
        "Unauthorized",
    )
    for answer in (
        shared.get(audit, shared.worker),
        shared.get(enrollment, shared.worker),
        shared.post(reload, who=shared.worker),
    ):
        refused(
            answer,
            403,
            "owner_route_denied",
            "This route is for the owner: only the root owner credential or an enrolled "
            "person's session may use it.",
        )
    for header in ("X-Tessera-Automation", "X-Tessera-Delegation"):
        for path in (shared.records, "/admin/provider-trust", audit):
            refused(
                shared.get(path, shared.worker | {header: "label"}),
                403,
                "automation_label_not_owner",
                "X-Tessera-Automation and X-Tessera-Delegation label owner credentials only; "
                "this credential is not an owner principal.",
            )


def test_an_enrolled_external_agent_cannot_use_the_project_routes(shared):
    command = {"expected_revision": 1, "action": "verify"}
    for answer in (
        shared.get(shared.records, shared.external_agent),
        shared.post(shared.records, {"spec": config()}, shared.external_agent),
        shared.post(f"{shared.records}/{MISSING}/commands", command, shared.external_agent),
        shared.get(f"{shared.records}/{MISSING}/salad-setup", shared.external_agent),
    ):
        refused(
            answer,
            403,
            "forbidden",
            "External agents must use scoped external-agent endpoints.",
        )
    for path in (
        f"/admin/projects/{shared.project}/audit",
        f"{shared.records}/{MISSING}/enrollment",
    ):
        answer = shared.get(path, shared.external_agent)
        assert (answer.status_code, answer.json()["code"]) == (403, "owner_route_denied")


def test_a_smoke_approver_write_keeps_its_documented_code(world):
    issued = smoke_credentials.issue(world.state, world.project, "planner.local")
    tokens = [v for k, v in _strings(issued) if "approver" in k and "token" in k]
    assert len(tokens) == 1
    answer = world.post(world.records, {"spec": config()}, {"Authorization": f"Bearer {tokens[0]}"})
    refused(
        answer,
        403,
        "smoke_grant_approval_only",
        "smoke_grant_approval_only: a smoke approver credential may only approve campaigns.",
    )


def _strings(value, prefix=""):
    for key, item in value.items():
        if isinstance(item, dict):
            yield from _strings(item, f"{prefix}{key}.")
        elif isinstance(item, str):
            yield prefix + key, item


def test_authorization_refusals_have_specific_codes(world):
    owned = world.create(config())
    refused(
        world.command(owned, "approve"),
        403,
        "independent_review_required",
        "Self-approval or subject review is forbidden.",
    )
    refused(
        world.command(owned, "enable"),
        403,
        "live_enablement_unavailable",
        "Live enablement is unavailable; configuration is not conformance.",
    )
    refused(
        world.get(f"{world.records}/{owned['id']}/salad-setup", world.agent),
        403,
        "admin_scope_required",
        "No current exact administrative scope permits this action.",
    )
    refused(
        world.get(f"/admin/projects/{world.project}/audit", world.human_session),
        403,
        "root_owner_required",
        "Root human administration is required.",
    )
    refused(
        world.post(world.records, {"spec": secret(backend="production_unavailable")}),
        403,
        "secret_backend_unavailable",
        "Production secret enrollment is unavailable.",
    )


def test_only_the_root_owner_reviews_and_only_what_another_principal_proposed(world):
    """The documented way out of independent_review_required works; another reviewer does not."""
    owned = world.create(config())
    for who in (world.human_session, world.agent):
        refused(
            world.command(owned, "approve", who),
            403,
            "root_owner_required",
            "Root human administration is required.",
        )
        proposed = world.create(config(), who)
        assert world.command(proposed, "approve").status_code == 200


def test_remote_enrollment_has_a_specific_code(world):
    class Remote:
        profile = "remote-test"

    world.app.state.deployment = Remote()
    refused(
        world.get(f"{world.records}/{MISSING}/enrollment"),
        403,
        "remote_enrollment_unavailable",
        "Remote enrollment requires a server-side broker; desktop custody is unavailable.",
    )


def test_state_conflicts_have_specific_codes(world):
    record = world.create(config(), world.human_session)
    refused(
        world.command(record, "approve", revision=7),
        409,
        "revision_stale",
        "Administrative revision is no longer current.",
    )
    approved = world.command(record, "approve", key="approve")
    assert approved.status_code == 200, approved.text
    approved = approved.json()
    refused(
        world.command(approved, "approve"),
        409,
        "proposal_not_pending",
        "Only a pending proposal can be reviewed.",
    )
    revoked = world.command(approved, "revoke")
    assert revoked.status_code == 200, revoked.text
    refused(
        world.command(revoked.json(), "revoke"),
        409,
        "record_terminal",
        "Administrative record is already terminal.",
    )
    refused(
        world.command(record, "approve", key="approve"),
        409,
        "replay_stale",
        "Replay is stale; inspect current administration state.",
    )
    refused(
        world.post(world.records, {"spec": secret(expires_at=future(-5))}),
        409,
        "expiry_out_of_range",
        "Expiry must be in the bounded future.",
    )
    wrong = world.create(secret(purpose="monitor", provider="none", audience="monitor"))
    refused(
        world.post(world.records, {"spec": config(management_secret_id=wrong["id"])}),
        409,
        "secret_binding_unavailable",
        "Secret metadata binding is unavailable or has the wrong purpose.",
    )


def test_a_repeated_verify_after_its_secret_changed_is_stale(world):
    bound = world.create(secret())
    record = world.create(config(management_secret_id=bound["id"]), world.human_session)
    approved = world.command(record, "approve")
    assert approved.status_code == 200, approved.text
    verified = world.command(approved.json(), "verify", key="verify")
    assert verified.status_code == 200, verified.text
    assert world.command(approved.json(), "verify", key="verify").json() == verified.json()
    assert world.command(bound, "revoke").status_code == 200
    refused(
        world.command(approved.json(), "verify", key="verify"),
        409,
        "replay_stale",
        "Verification bindings are stale; inspect current state.",
    )


def test_an_expired_stored_proposal_cannot_be_approved(world, monkeypatch):
    target = world.create(config(), world.human_session)
    subject = world.create(config(), world.agent)["proposed_by"]
    spec = {
        "kind": "delegation",
        "subject_id": subject,
        "subject_role": "agent",
        "target_id": target["id"],
        "provider": "salad",
        "actions": ["readiness.read"],
        "expires_at": future(),
    }
    proposal = world.create(spec, world.agent)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=45)

    monkeypatch.setattr(admin, "datetime", Later)
    refused(
        world.command(proposal, "approve"),
        409,
        "expiry_out_of_range",
        "Expiry must be in the bounded future.",
    )


def test_the_record_limit_has_a_specific_code(world, monkeypatch):
    monkeypatch.setattr(world.app.state.admin, "_states", lambda *_, **__: [{}] * 200)
    refused(
        world.post(world.records, {"spec": config()}),
        409,
        "record_limit_reached",
        "Administrative record limit reached.",
    )


def test_a_reload_without_a_configured_file_is_coded(world):
    refused(
        world.post("/admin/provider-trust/reload"),
        409,
        "provider_trust_not_configured",
        "No provider trust file is configured for this service.",
    )


def test_a_refused_trust_file_keeps_its_fields_and_gains_detail_and_code(world, tmp_path):
    path = tmp_path / "planted-trust-name.json"
    path.write_text(json.dumps({"schema": "wrong", "providers": {}}))
    path.chmod(0o600)
    world.app.state.provider_trust_path = path
    first = world.post("/admin/provider-trust/reload", key="reload")
    assert first.status_code == 409
    assert first.json() == {
        "status": "refused",
        "reason": f"trust file schema must be {provider_trust.SCHEMA}",
        "kept_digest": provider_trust.current_policy().digest,
        "detail": "The provider trust file was refused; the last good setting is kept.",
        "code": "provider_trust_refused",
    }
    assert "planted-trust-name" not in first.text and str(tmp_path) not in first.text
    replay = world.post("/admin/provider-trust/reload", key="reload")
    assert (replay.status_code, replay.json()) == (409, first.json())


class Own(Conflict):
    code = "own_code"


class Escalated(Conflict):
    code = "self_approval"
    registry_refusal = True


class Odd(Conflict):
    code = "/private/path"


@pytest.mark.parametrize(
    ("error", "status", "body"),
    [
        (NotFound("n"), 404, {"detail": "n", "code": "not_found"}),
        (Forbidden("f"), 403, {"detail": "f", "code": "forbidden"}),
        (StoreError("s"), 400, {"detail": "s", "code": "invalid"}),
        (Own("o"), 409, {"detail": "o", "code": "own_code"}),
        (Escalated("e"), 409, {"detail": "e", "code": "self_approval", "escalation": True}),
        # Neither prose nor a malformed attribute can choose a code.
        (Conflict("made_up: text"), 409, {"detail": "made_up: text", "code": "conflict"}),
        (Odd("x"), 409, {"detail": "x", "code": "conflict"}),
        (HTTPException(403, "h"), 403, {"detail": "h", "code": "forbidden"}),
        (HTTPException(418, "t"), 418, {"detail": "t"}),
    ],
)
def test_any_refusal_from_a_handler(shared, monkeypatch, error, status, body):
    def fail(*_, **__):
        raise error

    monkeypatch.setattr(shared.app.state.admin, "workspace", fail)
    answer = shared.get(shared.records)
    assert (answer.status_code, answer.json()) == (status, body)


def test_a_401_keeps_its_headers(shared, monkeypatch):
    def fail(*_, **__):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})

    monkeypatch.setattr(shared.app.state.admin, "workspace", fail)
    answer = shared.get(shared.records)
    refused(answer, 401, "unauthorized", "Unauthorized")
    assert answer.headers["www-authenticate"] == "Bearer"
    assert answer.headers["content-type"] == "application/json"
    assert int(answer.headers["content-length"]) == len(answer.content)


def test_unexpected_failures_are_not_dressed_up_as_refusals(shared, monkeypatch):
    def fail(*_, **__):
        raise RuntimeError("planted internal text")

    monkeypatch.setattr(shared.app.state.admin, "workspace", fail)
    answer = TestClient(shared.app, raise_server_exceptions=False).get(
        shared.records, headers=shared.owner
    )
    assert answer.status_code == 500 and "planted" not in answer.text


def test_answers_made_outside_the_routes_stay_uncoded(shared):
    origin = shared.owner | {"Origin": "https://control.example"}
    answers = [
        (
            shared.client.get(shared.records, headers=origin),
            403,
            "Browser origins are not accepted.",
        ),
        (shared.client.put(shared.records, headers=shared.owner), 405, "Method Not Allowed"),
        (shared.get("/admin/nothing-here"), 404, "Not Found"),
        (
            shared.client.get(shared.records, headers={"Authorization": "Bearer " + "x" * 5000}),
            401,
            "Invalid authentication header.",
        ),
    ]
    for answer, status, detail in answers:
        assert (answer.status_code, answer.json()) == (status, {"detail": detail})


def test_other_routes_keep_their_uncoded_bodies(shared):
    answer = shared.client.get("/me")
    assert (answer.status_code, answer.json()) == (401, {"detail": "Unauthorized"})


def test_every_admin_route_uses_the_coded_route_class():
    routes = [*project_router.routes, *trust_router.routes]
    assert len(routes) == 8 and all(isinstance(route, AdminErrorRoute) for route in routes)
