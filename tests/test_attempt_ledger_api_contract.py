"""every attempt-ledger route declares typed output and returns coded refusals."""

from __future__ import annotations

import re

from fastapi import FastAPI
from test_attempt_ledger_api import _agent, _content, _periods, _post, _world

from tessera_control import attempt_ledger_commands
from tessera_control.attempt_ledger_api import (
    LEDGER_CONFLICT_CODES,
    AttemptEntryOut,
    BudgetOut,
    ProgramOut,
    ScoreBindingOut,
    ScoreComputeOut,
    ScoreComputeRecordListOut,
    ScoreOut,
)
from tessera_control.attempt_ledger_api import router as ledger_router
from tessera_control.scoring_harness import MIXED_EVIDENCE, ScoringRefused

CODE = re.compile(r"`([a-z_]+)`")


def test_every_ledger_route_declares_a_typed_response_and_its_conflict_codes():
    app = FastAPI()
    app.include_router(ledger_router)
    spec = app.openapi()
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            ok = [code for code in operation["responses"] if code.startswith("2")]
            assert ok, (method, path)
            schema = operation["responses"][ok[0]]["content"]["application/json"]["schema"]
            assert "$ref" in schema, (method, path)
            if method == "post" and path != "/attempt-programs":
                codes = set(CODE.findall(operation["responses"]["409"]["description"]))
                assert codes and codes <= set(LEDGER_CONFLICT_CODES), (method, path)


def test_gate_compute_record_contract_is_pinned():
    """ADR 0344: the compute-record read, the compute's record fields, the score's count, the
    binding's prerequisites and the two prerequisite conflict codes."""
    app = FastAPI()
    app.include_router(ledger_router)
    spec = app.openapi()
    listed = spec["paths"]["/attempt-programs/{program_id}/score-computes"]
    assert set(listed) == {"get"}
    ok = listed["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert ok["$ref"].endswith("/ScoreComputeRecordListOut")
    params = {param["name"] for param in listed["get"]["parameters"]}
    assert {"program_id", "as_of_cursor"} <= params
    assert set(ScoreComputeRecordListOut.model_fields) == {"computes", "note", "cursor"}
    for name in ("compute_id", "plan_compute_ordinal"):
        field = ScoreComputeOut.model_fields[name]
        assert field.default is None and not field.is_required()
    assert ScoreOut.model_fields["plan_computes_before"].default is None
    assert ScoreBindingOut.model_fields["prerequisites"].default is None
    for code in ("score_prerequisite_missing", "score_prerequisite_failed"):
        assert code in LEDGER_CONFLICT_CODES
        for path in (
            "/attempt-programs/{program_id}/scores/compute",
            "/attempt-programs/{program_id}/scores",
        ):
            conflicts = spec["paths"][path]["post"]["responses"]["409"]["description"]
            assert code in set(CODE.findall(conflicts)), (path, code)


def test_ledger_bodies_match_their_models_and_refusals_carry_codes(tmp_path):
    env, client, owner, human = _world(tmp_path)
    created = _post(client, "/experiments", {"content": _content()}, owner, "e1")
    experiment_id = created.json()["id"]
    program = _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p1")
    assert program.status_code == 201
    ProgramOut.model_validate(program.json())
    program_id = program.json()["id"]
    path = f"/attempt-programs/{program_id}/experiments"
    enrolled = _post(client, path, {"experiment_id": experiment_id}, owner, "n1")
    AttemptEntryOut.model_validate(enrolled.json())
    again = _post(client, path, {"experiment_id": experiment_id}, owner, "n2")
    assert (again.status_code, again.json()["code"]) == (409, "already_enrolled")
    BudgetOut.model_validate(
        client.get(f"{path[: -len('/experiments')]}/budget", headers=human).json()
    )
    for index in range(6):
        spent = _post(client, f"/attempt-programs/{program_id}/spend", {}, owner, f"s{index}")
        assert spent.status_code == 201, spent.text
    exhausted = _post(client, f"/attempt-programs/{program_id}/spend", {}, owner, "s6")
    assert (exhausted.status_code, exhausted.json()["code"]) == (409, "budget_exhausted")
    reader = _agent(env, ["experiments:read"], "reader")
    denied = _post(client, f"/attempt-programs/{program_id}/spend", {}, reader, "s7")
    # An owner route: the agent is refused before the handler runs (ADR 0202).
    assert (denied.status_code, denied.json()["code"]) == (403, "owner_route_denied")
    missing = client.get("/attempt-programs/rprog_" + "0" * 32, headers=human)
    assert missing.status_code == 404 and missing.json()["code"] == "not_found"
    bad = _post(client, "/attempt-programs", {"name": ""}, owner, "p2")
    assert bad.json() == {"detail": "Invalid request.", "code": "invalid_request"}


def test_a_scoring_refusal_keeps_a_machine_code(tmp_path, monkeypatch):
    env, client, owner, _ = _world(tmp_path)
    program_id = _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p1").json()["id"]
    proposer = _agent(env, ["experiments:propose", "experiments:read"], "scorer")
    body = {
        "periods": _periods(),
        "evidence_class": "replay",
        "bps_per_turn": 10.0,
        "role": "diagnostic",
        "seed": 1,
    }

    def refuse(*_args, **_kwargs):
        raise ScoringRefused(MIXED_EVIDENCE, "results cannot be pooled")

    monkeypatch.setattr(attempt_ledger_commands, "score_period_returns", refuse)
    refused = _post(client, f"/attempt-programs/{program_id}/scores", body, proposer, "sc1")
    assert (refused.status_code, refused.json()["code"]) == (400, MIXED_EVIDENCE)

    def invalid(*_args, **_kwargs):
        raise ValueError("Sharpe ratio needs at least two periods")

    monkeypatch.setattr(attempt_ledger_commands, "score_period_returns", invalid)
    refused = _post(client, f"/attempt-programs/{program_id}/scores", body, proposer, "sc2")
    assert (refused.status_code, refused.json()["code"]) == (400, "score_input_invalid")
