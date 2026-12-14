"""Review 2, M-6: every module and experiment action declares typed models and its 409 codes."""

from __future__ import annotations

import re

from fastapi import FastAPI

from tessera_control.research_data_api import DATA_CONFLICT_CODES
from tessera_control.research_data_api import router as data_router
from tessera_control.research_experiment_api import EXPERIMENT_CONFLICT_CODES
from tessera_control.research_experiment_api import router as experiment_router
from tessera_control.research_module_api import MODULE_CONFLICT_CODES
from tessera_control.research_module_api import router as module_router

CODE = re.compile(r"`([a-z_]+)`")


def _openapi() -> dict:
    app = FastAPI()
    app.include_router(module_router)
    app.include_router(experiment_router)
    app.include_router(data_router)
    return app.openapi()


def test_every_action_has_a_typed_request_response_and_documented_conflicts():
    spec = _openapi()
    known = set(MODULE_CONFLICT_CODES) | set(EXPERIMENT_CONFLICT_CODES) | set(DATA_CONFLICT_CODES)
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            ok = [code for code in operation["responses"] if code.startswith("2")]
            assert ok, (method, path)
            content = operation["responses"][ok[0]].get("content", {})
            schema = content.get("application/json", {}).get("schema", {})
            assert schema and schema != {}, (method, path)
            if method != "post":
                continue
            body = operation["requestBody"]["content"]["application/json"]["schema"]
            assert "$ref" in body, (method, path)
            conflict = operation["responses"].get("409")
            if path in {
                "/experiments",
                "/experiment-definitions",
                "/experiment-definitions/bindings/check",
                "/data/availability-check",
            }:
                assert conflict is None  # create and the read-only dry runs cannot conflict
                continue
            assert conflict, (method, path)
            codes = set(CODE.findall(conflict["description"]))
            if "delegated-decision" not in path:
                assert codes and codes <= known, (method, path, codes)


def test_module_ids_need_a_dot_so_proposals_cannot_be_a_module():
    spec = _openapi()
    parameter = spec["paths"]["/modules/{module_id}"]["get"]["parameters"][0]
    assert re.fullmatch(parameter["schema"]["pattern"], "tessera.trading")
    assert not re.fullmatch(parameter["schema"]["pattern"], "proposals")


def test_plan_content_is_documented_with_the_experiment_schema():
    spec = _openapi()
    create = spec["components"]["schemas"]["CreatePlanOrGate"]["properties"]["content"]
    assert "question" in create["properties"] and "$ref" not in str(create)
