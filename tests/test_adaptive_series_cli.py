"""`tessera adaptive-series`, `experience-batch` and `compute-profile` against the real API."""

import pytest
import test_adaptive_series_api
from test_adaptive_series_api import (
    BODIES,
    PATHS,
    batch,
    compute,
    plan,
    proposal,
    record,
    register,
    series,
    settled,
)
from test_campaign_holdout import _code, _stage
from test_fidelity_cascade_cli import tool_for

from tessera_control import cli

shared_world = test_adaptive_series_api.shared_world
world = test_adaptive_series_api.world
COMMANDS = {
    ("adaptive-series", "status"): PATHS[0],
    ("adaptive-series", "plan-round"): PATHS[1],
    ("experience-batch", "admit"): PATHS[2],
    ("compute-profile", "validate"): PATHS[3],
}


@pytest.fixture
def ask(world, tmp_path, monkeypatch, capsys):
    """Run one command with a request file: (exit code, answer, stderr)."""
    tool = tool_for(world, tmp_path, monkeypatch, capsys)

    def run(command, verb, body, *argv, project=world.project):
        request = tool.file("request", body)
        code, out, err = tool.run(
            command, verb, "--project-id", project, "--request", request, *argv
        )
        if code != 2:
            assert tool.sent.path == f"/projects/{project}/{COMMANDS[command, verb]}"
            # Every verb is a check: it carries no idempotency key and no automation label.
            assert tool.sent.method == "POST"
            assert not {"idempotency-key", "x-tessera-automation"} & set(tool.sent.headers)
        return code, out, err

    run.tool = tool
    return run


@pytest.mark.parametrize("command", COMMANDS)
def test_help_and_required_arguments(command, capsys):
    with pytest.raises(SystemExit) as shown:
        cli.main([*command, "--help"])
    text = capsys.readouterr().out
    assert shown.value.code == 0 and "--request" in text and "--idempotency-key" not in text
    with pytest.raises(SystemExit) as missing:
        cli.main([*command, "--project-id", "p", "--owner-header", "h"])
    assert missing.value.code == 2 and "--request" in capsys.readouterr().err


@pytest.mark.parametrize("command", COMMANDS)
def test_refusals_by_status_exit_one(ask, command):
    body = BODIES[COMMANDS[command]]
    code, out, err = ask(*command, body, project="project_missing")
    assert (code, out["status"], out["body"]["code"]) == (1, 404, "not_found")
    assert "refused: not_found: " in err
    code, out, err = ask(*command, {**body, "surprise": 1})
    assert (code, out["status"], out["body"]["code"]) == (1, 422, "invalid_request")
    assert "surprise" in err
    code, out, err = ask(*command, [])
    assert (code, out) == (2, None) and "JSON object" in err


def test_status_exits_zero_even_when_the_series_must_stop(ask):
    ids = ask.tool.world.finished(0.9)
    stopping = {"patience_rounds": 3, "min_improvement_delta": 0.1, "target_metric_value": 0.8}
    body = {"series": series(stopping=stopping), "rounds": [settled(0, ids)]}
    code, out, err = ask("adaptive-series", "status", body)
    assert (code, out["accepted"], err) == (0, True, "")
    assert out["decision"]["reasons"] == ["target_reached"]

    body["rounds"].append(settled(1, ids))
    code, out, err = ask("adaptive-series", "status", body)
    assert (code, out["reason_codes"]) == (1, ["round_campaign_reused"])
    assert "refused: round_campaign_reused: " in err


def test_plan_round_builds_a_wave_or_lists_every_refusal(ask):
    stage = _stage("measure", [_code(ask.tool.world.env)], "score", argv=["run", "{rate}{solver}"])
    template = {
        "version": 2,
        "name": "round {arm} s{seed}",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": [stage],
    }
    wave = {"template": template, "wave_label": "cli-wave", "seeds": [0]}
    code, out, _ = ask("adaptive-series", "plan-round", plan(wave=wave))
    assert (code, out["round_plan"]["submitted"]) == (0, False)
    assert out["wave_request"]["wave_label"] == "cli-wave"

    code, out, err = ask("adaptive-series", "plan-round", plan(proposed=proposal(3)))
    assert code == 1 and len(out["reason_codes"]) > 1
    for name in out["reason_codes"]:
        assert f"refused: {name}: " in err


def test_batch_admission_follows_stored_lineage(ask):
    item = record(ask.tool.world.unique("cli"))
    code, out, err = ask("experience-batch", "admit", batch(item))
    assert (code, out["reason_codes"]) == (1, ["unknown_provenance"])
    assert "refused: unknown_provenance: " in err
    register(ask.tool.world, item)
    code, out, _ = ask("experience-batch", "admit", batch(item))
    assert (code, out["accepted"], out["authoritative"], out["recorded"]) == (0, True, True, False)


def test_compute_profile_validation_exits_by_the_verdict(ask):
    code, out, _ = ask("compute-profile", "validate", compute())
    assert (code, out["reservation"]["reserved_cents"]) == (0, 500)
    short = compute(budget={"available_budget_cents": 499})
    code, out, err = ask("compute-profile", "validate", short)
    assert (code, out["reason_codes"]) == (1, ["insufficient_budget"])
    assert "refused: insufficient_budget: " in err
