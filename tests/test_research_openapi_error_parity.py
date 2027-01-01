"""Research routes: OpenAPI documents the ``{detail, code}`` refusals they really return."""

from __future__ import annotations

import re

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

from tessera_control.api import create_app
from tessera_control.research_api_errors import CodedErrorRoute
from tessera_control.store import initialize_state
from tessera_control.tool_registry import served_routes

REF = "#/components/schemas/"
DELEGATED_DECISIONS = (
    "/modules/proposals/{proposal_id}/delegated-decision",
    "/experiments/versions/{version_id}/delegated-decision",
    "/experiment-definitions/versions/{version_id}/delegated-decision",
)


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    state = tmp_path_factory.mktemp("openapi-error-parity") / "state"
    initialize_state(state)
    return create_app(state)


@pytest.fixture(scope="module")
def spec(app):
    return app.openapi()


@pytest.fixture(scope="module")
def coded(app):
    """``(method, path)`` of every served route that uses the coded refusal envelope."""
    found = [
        (method, path)
        for method, path, route in served_routes(app)
        if isinstance(route, CodedErrorRoute)
    ]
    # Guards every test below against a filter that silently matches nothing.
    assert len(found) >= 80
    return found


def _branches(schema, components):
    """The object schemas a response may be, through ``$ref`` and ``anyOf``."""
    if "$ref" in schema:
        return _branches(components[schema["$ref"].removeprefix(REF)], components)
    if "anyOf" in schema:
        return [found for part in schema["anyOf"] for found in _branches(part, components)]
    return [schema]


def test_every_coded_operation_documents_the_refusal_envelope(spec, coded):
    components = spec["components"]["schemas"]
    for method, path in coded:
        responses = spec["paths"][path][method.lower()]["responses"]
        assert {"400", "401", "403", "404", "422"} <= set(responses), (method, path)
        assert "HTTPValidationError" not in str(responses), (method, path)
        for status, response in responses.items():
            if status.startswith("2"):
                continue
            where = (method, path, status)
            assert response["description"], where
            schema = response["content"]["application/json"]["schema"]
            for branch in _branches(schema, components):
                assert {"detail", "code"} <= set(branch["required"]), where


def test_error_out_and_refusal_out_are_the_same_shape(spec):
    components = spec["components"]["schemas"]

    def shape(name):
        return {
            field: {key: value for key, value in schema.items() if key != "title"}
            for field, schema in components[name]["properties"].items()
        }

    assert shape("ErrorOut") == shape("RefusalOut")
    assert components["ErrorOut"]["required"] == ["detail", "code"]
    assert components["RefusalOut"]["required"] == ["detail", "code"]


@pytest.mark.parametrize("path", DELEGATED_DECISIONS)
def test_delegated_decisions_document_plain_conflicts(spec, path):
    conflict = spec["paths"][path]["post"]["responses"]["409"]
    schema = conflict["content"]["application/json"]["schema"]
    assert {part["$ref"].removeprefix(REF) for part in schema["anyOf"]} == {
        "DelegationRefusedOut",
        "ErrorOut",
    }


def test_unauthenticated_research_calls_carry_a_code(app, coded):
    client = TestClient(app, raise_server_exceptions=False)
    for method, path in coded:
        answer = client.request(method, re.sub(r"\{[^}]+\}", "x", path))
        assert answer.status_code == 401, (method, path)
        assert answer.json() == {"detail": "Unauthorized", "code": "unauthorized"}, (method, path)


def test_http_exception_headers_and_unknown_statuses_pass_through():
    router = APIRouter(route_class=CodedErrorRoute)

    @router.get("/unauthorized")
    def unauthorized():
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"})

    @router.get("/teapot")
    def teapot():
        raise HTTPException(418, "x", headers={"X-Kept": "yes"})

    @router.get("/structured")
    def structured():
        raise HTTPException(400, {"field": "x"})

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    known = client.get("/unauthorized")
    assert known.status_code == 401
    assert known.json() == {"detail": "Unauthorized", "code": "unauthorized"}
    assert known.headers["www-authenticate"] == "Bearer"

    unknown = client.get("/teapot")
    assert (unknown.status_code, unknown.json()) == (418, {"detail": "x"})
    assert unknown.headers["x-kept"] == "yes"

    not_text = client.get("/structured")
    assert (not_text.status_code, not_text.json()) == (400, {"detail": {"field": "x"}})


def test_route_declared_responses_win_and_409_is_not_defaulted():
    router = APIRouter(route_class=CodedErrorRoute)

    @router.get("/declared", responses={404: {"description": "Declared by the route."}})
    def declared():
        return {}

    app = FastAPI()
    app.include_router(router)
    responses = app.openapi()["paths"]["/declared"]["get"]["responses"]
    assert responses["404"] == {"description": "Declared by the route."}
    assert "409" not in responses


def test_non_research_401_carries_the_same_code(app):
    """Every 401 has the code, not only the research routes' (docs/control-api-errors.md)."""
    answer = TestClient(app, raise_server_exceptions=False).get("/me")
    assert (answer.status_code, answer.json()) == (
        401,
        {"detail": "Unauthorized", "code": "unauthorized"},
    )


def test_components_are_not_changed_by_error_documentation(spec):
    """Components feed the platform tool manifest, so error entries only reuse existing ones."""
    names = set(spec["components"]["schemas"])
    assert {"ErrorOut", "RefusalOut", "DelegationRefusedOut", "HTTPValidationError"} <= names
    assert not [name for name in names if name.startswith("Response")]
