"""Research refusals match the documented schema and docs/research-api-errors.md."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from test_research_experiments import _agent, _post, _world

from tessera_control import research_api_errors
from tessera_control.research_api_errors import RefusalOut

DOCS = Path(__file__).parents[1] / "docs"
PAGE = "research-api-errors.md"
SPLIT_LOCK = "/gate-evidence/split-locks/{lock_id}"
SPLIT_BINDING = "/gate-evidence/experiment-attempts/{attempt_id}/split-binding"
APPROVE = "/modules/proposals/{proposal_id}/approve"
REFUSAL_SCHEMA = {"$ref": "#/components/schemas/RefusalOut"}


@pytest.fixture(scope="module")
def page():
    return (DOCS / PAGE).read_text(encoding="utf-8")


def test_runtime_refusals_match_the_documented_schema(tmp_path):
    env, client, owner, _ = _world(tmp_path)
    spec = client.app.openapi()
    agent = _agent(env, ["experiments:read"], "stranger")

    def check(answer, method, path, status, code, detail=None):
        where = (method, path, status)
        assert answer.status_code == status, (where, answer.text)
        body = answer.json()
        RefusalOut.model_validate(body)
        assert set(body) == {"detail", "code"}, where
        assert body["code"] == code, where
        if detail is not None:
            assert body["detail"] == detail, where
        documented = spec["paths"][path][method]["responses"][str(status)]
        assert documented["content"]["application/json"]["schema"] == REFUSAL_SCHEMA, where

    no_key = client.post("/experiments", headers=owner, json={})
    check(no_key, "post", "/experiments", 400, "invalid", "A valid Idempotency-Key is required.")

    anonymous = client.get("/gate-evidence/split-locks/x")
    check(anonymous, "get", SPLIT_LOCK, 401, "unauthorized", "Unauthorized")

    out_of_scope = client.get("/modules", headers=agent)
    check(out_of_scope, "get", "/modules", 403, "forbidden")
    labelled = client.get("/modules", headers=agent | {"X-Tessera-Automation": "bot"})
    check(labelled, "get", "/modules", 403, "automation_label_not_owner")
    approve = APPROVE.format(proposal_id="modprop_" + "0" * 32)
    body = {"expected_proposal_digest": "0" * 64}
    owner_only = _post(client, approve, body, agent, "docs-parity-403")
    check(owner_only, "post", APPROVE, 403, "owner_route_denied")

    lock = client.get("/gate-evidence/split-locks/nope", headers=owner)
    check(lock, "get", SPLIT_LOCK, 404, "not_found", "Split lock was not found.")
    binding = client.get("/gate-evidence/experiment-attempts/nope/split-binding", headers=owner)
    check(binding, "get", SPLIT_BINDING, 404, "not_found")

    unknown_field = _post(client, "/experiments", {"nope": 1}, owner, "docs-parity-422")
    malformed = client.post(
        "/experiments",
        headers=owner | {"Idempotency-Key": "docs-parity-json", "Content-Type": "application/json"},
        content=b"{",
    )
    for answer in (unknown_field, malformed):
        check(answer, "post", "/experiments", 422, "invalid_request", "Invalid request.")


def test_transport_level_answers_stay_detail_only_except_a_401(tmp_path):
    _, client, owner, _ = _world(tmp_path)

    def answer(response):
        return response.status_code, response.json()

    assert answer(client.get("/no-such-path", headers=owner)) == (404, {"detail": "Not Found"})
    assert answer(client.delete("/modules", headers=owner)) == (
        405,
        {"detail": "Method Not Allowed"},
    )
    repeated = [("Authorization", "Bearer a"), ("Authorization", "Bearer b")]
    assert answer(client.get("/modules", headers=repeated)) == (
        401,
        {"detail": "Invalid authentication header.", "code": "unauthorized"},
    )
    assert answer(client.get("/modules", headers={"Content-Length": "abc"})) == (
        400,
        {"detail": "Invalid Content-Length."},
    )
    browser = owner | {"Origin": "https://other.example"}
    assert answer(client.get("/modules", headers=browser)) == (
        403,
        {"detail": "Browser origins are not accepted."},
    )
    untrusted = client.get("/modules", headers=owner | {"Host": "other.example"})
    assert untrusted.status_code == 400
    assert untrusted.headers["content-type"].startswith("text/plain")


def test_the_error_page_names_every_generic_code_and_status(page):
    codes = {
        *research_api_errors._GENERIC.values(),
        "unauthorized",
        "invalid_request",
        "owner_route_denied",
        "automation_label_not_owner",
        "outside_delegation",
        "lock_escalated",
    }
    for name in sorted(codes | {"RefusalOut", "ErrorOut"}):
        assert f"`{name}`" in page, name
    for status in (400, 401, 403, 404, 409, 422):
        assert f"| {status} | " in page, status
    for name in ("research-data.md", "gate-evidence.md"):
        assert f"]({PAGE})" in (DOCS / name).read_text(encoding="utf-8"), name


def test_the_error_page_is_public_safe(page):
    for private in ("/home/", "/workspace", "localhost", "127.0.0.1"):
        assert private not in page, private
    assert set(re.findall(r"Bearer (\S+?)[\"'`\s]", page)) == {"<token>"}
    assert set(re.findall(r"https?://([^/\s\"'`)]+)", page)) == {"control.example"}
