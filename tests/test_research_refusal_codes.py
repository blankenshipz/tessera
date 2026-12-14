"""research routes answer refusals with a stable machine ``code`` (agent-loop tools)."""

from __future__ import annotations

from test_research_experiments import _agent, _created, _post, _world

from tessera_control.research_api_errors import refusal_code
from tessera_control.store import Conflict, NotFound, StoreError


def test_refusal_code_prefers_the_attribute_then_the_prefix_then_the_status():
    class Coded(Conflict):
        code = "module_digest_mismatch"

    assert refusal_code(Coded("anything"), 409) == "module_digest_mismatch"
    assert refusal_code(Conflict("experiment_digest_stale: no longer current."), 409) == (
        "experiment_digest_stale"
    )
    assert refusal_code(NotFound("Module was not found."), 404) == "not_found"
    assert refusal_code(StoreError("Bad: thing"), 400) == "invalid"


def test_module_and_experiment_routes_return_codes_with_unchanged_statuses(tmp_path):
    env, client, owner, _ = _world(tmp_path)
    missing = client.get("/modules/tests.missing", headers=owner)
    assert missing.status_code == 404
    assert missing.json()["code"] == "not_found" and missing.json()["detail"]
    unknown = "/modules/proposals/modprop_" + "0" * 32 + "/approve"
    body = {"expected_proposal_digest": "0" * 64}
    gone = _post(client, unknown, body, owner, "k1")
    assert (gone.status_code, gone.json()["code"]) == (404, "not_found")
    invalid = _post(client, unknown, {"unexpected": 1}, owner, "k2")
    assert invalid.status_code == 422
    assert invalid.json() == {"detail": "Invalid request.", "code": "invalid_request"}
    stranger = _agent(env, ["experiments:read"], "stranger")
    forbidden = client.get("/modules", headers=stranger)
    assert (forbidden.status_code, forbidden.json()["code"]) == (403, "forbidden")
    # A documented 409 code, previously only the prefix of detail.
    created = _created(client, owner, "k3")
    version = created["versions"][0] if "versions" in created else created["version"]
    stale = _post(
        client,
        f"/experiments/versions/{version['id']}/lock",
        {"expected_content_digest": "f" * 64},
        owner,
        "k4",
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "experiment_digest_stale"
    assert stale.json()["detail"].startswith("experiment_digest_stale: ")


def test_openapi_documents_the_coded_422_and_delegation_codes():
    from fastapi import FastAPI

    from tessera_control.research_experiment_api import router as experiment_router
    from tessera_control.research_module_api import router as module_router

    app = FastAPI()
    app.include_router(module_router)
    app.include_router(experiment_router)
    spec = app.openapi()
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            invalid = operation["responses"].get("422")
            if invalid is not None:
                schema = invalid["content"]["application/json"]["schema"]
                assert schema == {"$ref": "#/components/schemas/RefusalOut"}, (method, path)
    delegated = spec["paths"]["/modules/proposals/{proposal_id}/delegated-decision"]["post"]
    text = delegated["responses"]["409"]["description"]
    assert "`outside_delegation`" in text and "has only" not in text
