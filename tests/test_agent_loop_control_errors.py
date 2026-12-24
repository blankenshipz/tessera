"""Agent-loop control refusals: status and detail unchanged, plus a stable code and guidance."""

from __future__ import annotations

import sqlite3

import pytest
from campaign_fixture import Env
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_artifact_disposition_authority import _other_tenant_headers

from tessera_control import smoke_credentials
from tessera_control.agent_loop_control_errors import CATALOG, LoopErrorRoute, classify
from tessera_control.api import create_app
from tessera_control.store import Forbidden, canonical_digest

DEST = {"X-Agent-Destination": "planner.local"}
OWNER_DETAIL = (
    "This route is for the owner: only the root owner credential or an enrolled person's "
    "session may use it."
)
LABEL_DETAIL = (
    "X-Tessera-Automation and X-Tessera-Delegation label owner credentials only; "
    "this credential is not an owner principal."
)
SCOPE_DETAIL = "External-agent action is outside enrolled scope."
REASON = {"reason": "r"}
ASK = {"question_id": "q1", "question": "Which?"}


def _auth(name):
    return {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30}


def _agent(name):
    return {**_auth(name), **DEST}


@pytest.fixture
def world(tmp_path):
    env = Env(tmp_path)
    env.agent(["loop:pause"], "pauser")
    env.agent(["context:read"], "plain")
    env.agent(None, "unenrolled")
    env.human("person")
    client = TestClient(create_app(env.state))
    return env, client, f"/projects/{env.project['id']}"


def _post(client, url, headers, body, key="k1"):
    return client.post(url, headers={**headers, "Idempotency-Key": key}, json=body)


def _refused(response, status, detail, code):
    assert response.status_code == status, response.text
    assert response.json() == {
        "detail": detail,
        "code": code,
        "guidance": CATALOG[code].guidance,
    }
    assert CATALOG[code].status == status


def _writes(base):
    return [
        (f"{base}/agent-loop/pause", REASON),
        (f"{base}/agent-runs/run-1/stop", REASON),
        (f"{base}/agent-loop/kill", REASON),
        (f"{base}/agent-loop/kill/clear", REASON),
        (f"{base}/agent-runs/run-1/questions", ASK),
        (f"{base}/agent-runs/run-1/questions/q1/answer", {"answer": "a"}),
    ]


def _reads(base):
    return [
        f"{base}/agent-loop/pauses",
        f"{base}/agent-runs/run-1/questions",
        f"{base}/agent-runs/run-1/signals",
    ]


def test_unauthorized_on_every_route(world):
    _, client, base = world
    for headers in ({}, {"Authorization": "Bearer unknown-synthetic-token"}):
        for url, body in _writes(base):
            _refused(_post(client, url, headers, body), 401, "Unauthorized", "unauthorized")
        for url in _reads(base):
            _refused(client.get(url, headers=headers), 401, "Unauthorized", "unauthorized")


def test_idempotency_key_required(world):
    _, client, base = world
    detail = "A valid Idempotency-Key is required."
    for url, body in _writes(base):
        response = client.post(url, headers=_auth("person"), json=body)
        _refused(response, 400, detail, "idempotency_key_required")
    long_key = _post(client, f"{base}/agent-loop/pause", _auth("person"), REASON, "k" * 129)
    _refused(long_key, 400, detail, "idempotency_key_required")


@pytest.mark.parametrize(
    ("headers", "detail", "code"),
    [
        (_agent("plain"), SCOPE_DETAIL, "loop_scope_required"),
        (
            {**_auth("pauser"), "X-Agent-Destination": "elsewhere.local"},
            "External-agent destination does not match enrollment.",
            "agent_destination_mismatch",
        ),
        (
            _agent("unenrolled"),
            "An enrolled external-agent credential is required.",
            "agent_not_enrolled",
        ),
        (
            {**_agent("pauser"), "X-Tessera-Automation": "helper"},
            LABEL_DETAIL,
            "automation_label_not_owner",
        ),
    ],
)
def test_agent_refusals(world, headers, detail, code):
    _, client, base = world
    _refused(_post(client, f"{base}/agent-loop/pause", headers, REASON), 403, detail, code)
    for url in _reads(base):
        _refused(client.get(url, headers=headers), 403, detail, code)


def test_owner_routes_keep_their_existing_code(world):
    _, client, base = world
    for url, body in _writes(base):
        if url.endswith(("/kill", "/clear", "/answer")):
            response = _post(client, url, _agent("pauser"), body)
            _refused(response, 403, OWNER_DETAIL, "owner_route_denied")


def test_malformed_owner_labels(world):
    _, client, base = world
    url = f"{base}/agent-loop/pause"
    cases = [
        (
            {"X-Tessera-Automation": "x" * 129},
            "X-Tessera-Automation must be a non-empty label of at most 128 characters.",
            "automation_label_invalid",
        ),
        (
            {"X-Tessera-Delegation": "d"},
            "X-Tessera-Delegation requires an X-Tessera-Automation label.",
            "automation_label_required",
        ),
        (
            {"X-Tessera-Automation": "helper", "X-Tessera-Delegation": "x" * 129},
            "X-Tessera-Delegation must be a non-empty label of at most 128 characters.",
            "delegation_label_invalid",
        ),
    ]
    for labels, detail, code in cases:
        _refused(_post(client, url, {**_auth("person"), **labels}, REASON), 400, detail, code)


def test_smoke_approver_cannot_record(world):
    env, client, base = world
    smoke = smoke_credentials.issue(env.state, env.project["id"], "planner.local")
    headers = {"Authorization": f"Bearer {smoke['approver_token']}"}
    _refused(
        _post(client, f"{base}/agent-loop/pause", headers, REASON),
        403,
        "smoke_grant_approval_only: a smoke approver credential may only approve campaigns.",
        "smoke_grant_approval_only",
    )


@pytest.mark.parametrize(
    ("role", "owner", "detail", "code"),
    [
        (
            "worker",
            False,
            "Only a human or an enrolled agent may control the agent loop.",
            "loop_role_not_allowed",
        ),
        ("agent", True, "Only the project owner (a human) may do this.", "owner_required"),
    ],
)
def test_store_role_checks_are_catalogued(world, role, owner, detail, code):
    # The route gate refuses these credentials first; the store check is defence in depth.
    _, client, base = world
    store = client.app.state.agent_loop_control
    check = store._owner_only if owner else store._authorize
    with pytest.raises(Forbidden) as caught:
        check(None, {"role": role}, "project")
    assert str(caught.value) == detail
    assert classify(403, detail) == (code, CATALOG[code].guidance)


def test_held_control_state(world):
    env, client, base = world
    with sqlite3.connect(env.state / "tessera.sqlite3") as connection:
        connection.execute("UPDATE control_recovery SET state='held_restore'")
    detail = "Control state is held after restore; mutations are disabled."
    for url, body in _writes(base):
        _refused(_post(client, url, _auth("person"), body), 403, detail, "control_state_held")


def test_projects_that_cannot_be_seen(world):
    env, client, base = world
    _, other = env.plain.create_project(
        env.owner, "other-project", canonical_digest({"name": "Other"}), {"name": "Other"}
    )
    outsider = _other_tenant_headers(env.state)
    detail, code = "Project was not found.", "project_not_found"
    for url, body in _writes(base):
        _refused(_post(client, url, outsider, body), 404, detail, code)
    for url in _reads(base):
        _refused(client.get(url, headers=outsider), 404, detail, code)
    for url in _reads(f"/projects/{other['id']}"):
        _refused(client.get(url, headers=_agent("pauser")), 404, detail, code)
    for url in _reads("/projects/missing"):
        _refused(client.get(url, headers=_auth("person")), 404, detail, code)


def test_question_refusals_and_key_reuse(world):
    _, client, base = world
    questions = f"{base}/agent-runs/run-1/questions"
    answer = f"{questions}/q1/answer"
    person, pauser = _auth("person"), _agent("pauser")
    _refused(
        _post(client, answer, person, {"answer": "a"}),
        404,
        "Question was not found.",
        "question_not_found",
    )
    assert _post(client, questions, pauser, ASK, "ask").status_code == 201
    _refused(
        _post(client, questions, pauser, ASK, "ask-again"),
        409,
        "That question_id already exists for this run.",
        "question_id_exists",
    )
    _refused(
        _post(client, questions, pauser, {**ASK, "question": "Other?"}, "ask"),
        409,
        "Idempotency key was already used with a different request.",
        "idempotency_key_reused",
    )
    # The refused answer above did not use up its key.
    assert _post(client, answer, person, {"answer": "a"}).status_code == 201
    _refused(
        _post(client, answer, person, {"answer": "b"}, "second"),
        409,
        "That question was already answered.",
        "question_already_answered",
    )


def test_invalid_requests_never_echo_input(world):
    _, client, base = world
    person = _auth("person")
    marker = "echo-marker"
    responses = [
        _post(client, f"{base}/agent-loop/pause", person, {"reason": " ", marker: marker}),
        _post(client, f"{base}/agent-loop/kill", person, {"reason": marker * 30}),
        _post(client, f"{base}/agent-runs/{marker}!/stop", person, REASON),
        _post(client, f"{base}/agent-runs/r/questions/{marker}!/answer", person, {"answer": "a"}),
        client.post(
            f"{base}/agent-loop/pause",
            headers={**person, "Idempotency-Key": "k", "Content-Type": "application/json"},
            content="{" + marker,
        ),
        client.get(f"{base}/agent-loop/pauses?limit={marker}", headers=person),
        client.get(f"{base}/agent-runs/{marker}!/signals", headers=person),
    ]
    for response in responses:
        _refused(response, 422, "Invalid request.", "invalid_request")
        assert marker not in response.text


def test_success_bodies_are_unchanged(world):
    _, client, base = world
    person = _auth("person")
    record = {"event", "cursor", "recorded_at", "principal_id", "boundary"}
    extra = [set(), {"run_id"}, set(), set(), {"run_id", "question_id"}, {"run_id", "question_id"}]
    for (url, body), more in zip(_writes(base), extra, strict=True):
        response = _post(client, url, person, body)
        assert response.status_code == 201, response.text
        assert set(response.json()) == record | more
    pauses, questions, signals = (client.get(url, headers=person) for url in _reads(base))
    assert pauses.status_code == questions.status_code == signals.status_code == 200
    assert set(pauses.json()) == {"pauses"}
    assert set(questions.json()) == {"questions"}
    assert set(signals.json()) == {"run_id", "stop", "kill", "answers", "head", "boundary"}


def test_classifier_fallbacks_and_existing_codes():
    generic = {
        400: "invalid",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        409: "conflict",
        422: "invalid_request",
    }
    for status, code in generic.items():
        assert classify(status, "Something new.") == (code, CATALOG[code].guidance)
        assert classify(status, "x", "future_code") == ("future_code", CATALOG[code].guidance)
    # The same text means something else at another status.
    assert classify(403, "Unauthorized")[0] == "credential_not_active"
    assert classify(400, "smoke_grant_approval_only: x")[0] == "invalid"


def test_http_exception_headers_survive_and_other_errors_propagate():
    from fastapi import FastAPI

    app = FastAPI()
    app.router.route_class = LoopErrorRoute

    @app.get("/challenge")
    def challenge():
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/broken")
    def broken():
        raise RuntimeError("bug")

    client = TestClient(app)
    response = client.get("/challenge")
    _refused(response, 401, "Unauthorized", "unauthorized")
    assert response.headers["WWW-Authenticate"] == "Bearer"
    with pytest.raises(RuntimeError):
        client.get("/broken")


def test_openapi_declares_the_error_schema(world):
    _, client, _ = world
    spec = client.app.openapi()
    base = "/projects/{project_id}"
    run = f"{base}/agent-runs/{{run_id}}"
    posts = [
        f"{base}/agent-loop/pause",
        f"{base}/agent-loop/kill",
        f"{base}/agent-loop/kill/clear",
        f"{run}/stop",
        f"{run}/questions",
        f"{run}/questions/{{question_id}}/answer",
    ]
    gets = [f"{base}/agent-loop/pauses", f"{run}/questions", f"{run}/signals"]
    common = {"400", "401", "403", "404", "422"}
    for method, paths, expected in (("post", posts, common | {"409"}), ("get", gets, common)):
        for path in paths:
            responses = spec["paths"][path][method]["responses"]
            assert {status for status in responses if status[0] != "2"} == expected
            for status in expected:
                schema = responses[status]["content"]["application/json"]["schema"]
                assert schema == {"$ref": "#/components/schemas/LoopErrorOut"}
    model = spec["components"]["schemas"]["LoopErrorOut"]
    assert set(model["required"]) == {"detail", "code", "guidance"}
