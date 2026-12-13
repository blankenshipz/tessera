"""Probe: what an unscored (plan-0-style) study needs from the platform.

An unscored plan is a locked plan with valid scoring terms (the format requires them) and no
``scoring.gate_stage``, whose campaign has no gate stage and submits nothing for scoring: it
writes one summary file, no periods file and no evidence series. It must lock as a counted
ledger entry, and nothing may gate-score it later. One test per link of the chain:

1. the plan validates and its digest is stable;
2. it locks (lock-requires-seal: a documented ``seal_waiver`` or a sealed snapshot);
3. a strict campaign without a gate stage is admitted at submit and at approval;
4. its run is receipted and counted on the ledger without any score;
5. a later gate score against it is refused.

Links that do not hold yet are ``xfail(strict=True)`` and are un-marked when the fix lands.
Synthetic module, synthetic plans and placeholder values only."""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import dump
from test_campaign_code_receipts import _receipt, _spec, _stage
from test_plan_pinned_inputs import PLACEHOLDER_PLAN_DIGEST
from test_score_binding import _terms_of
from test_score_binding_real_receipt import (  # noqa: F401 - fixture
    MODULE,
    WINNING,
    Real,
    _clean,
    _outputs,
)
from test_trading_lock_requires_seal import CONFIG, SNAPSHOT, WAIVER, _holdout
from trading_package import trading, trading_plan_content

from tessera_control import campaign_store, research_split_checks
from tessera_control.research_checks import RequiredCheckRefused, check_required_checks
from tessera_control.research_modules import InstanceConfigRefused, get_module
from tessera_control.score_terms import periods_bytes, plan_scoring_terms
from tessera_control.store import _connect, canonical_digest

SUMMARY = {"name": "summary", "path": "summary.json", "kind": "other", "max_bytes": 16384}
SUMMARY_BYTES = json.dumps({"example_statistic": 0.0})

PENDING_ADMISSION = pytest.mark.xfail(
    strict=True,
    reason="plan0-admission: purged_walk_forward refuses a strict campaign with no "
    "gate_evidence stage (split_evidence_missing)",
)


def _unscored_spec(real: Real, keys=("summary",), outputs=(SUMMARY,)) -> dict:
    """A strict campaign pinning the synthetic module and binding only its locked plan: every
    stage is a non-gate stage writing the summary file; no gate experiment, no gate_evidence."""
    status = real.module_status()
    stages = [_stage(real.env, key=key, outputs=list(outputs)) for key in keys]
    return _spec(real.env, *stages) | {
        "module_id": MODULE,
        "module_digest": status["module_digest"],
        "config_digest": status["config_digest"],
        "as_of": "2004-12-31T00:00:00Z",
        "experiments": [
            {"experiment_id": real.plan[0], "content_digest": real.plan[1], "role": "plan"},
        ],
    }


def _bypass_admission(monkeypatch) -> None:
    """Skip the required checks so a later link can be probed while link 3 is refused."""
    monkeypatch.setattr(campaign_store, "check_required_checks", lambda *_args: None)


def _run_unscored(real: Real, spec: dict, files: dict | None = None) -> str:
    campaign = real.world.campaign(spec)
    real.world.scenarios = [(0, files or {"summary.json": SUMMARY_BYTES})]
    real.world.tick_all(campaign["id"])
    return campaign["id"]


def _ledger(real: Real) -> tuple[int, list[dict], list[dict]]:
    base = f"/attempt-programs/{real.program}"
    budget = real.client.get(f"{base}/budget", headers=real.owner)
    attempts = real.client.get(f"{base}/attempts", headers=real.owner)
    scores = real.client.get(f"{base}/scores", headers=real.owner)
    assert budget.status_code == attempts.status_code == scores.status_code == 200
    return budget.json()["n_trials"], attempts.json()["attempts"], scores.json()["scores"]


# Link 1: the plan validates and its digest is stable.


def test_link1_unscored_trading_plan_validates_with_a_stable_digest(monkeypatch):
    extension = trading().validate_experiment(trading_plan_content())
    assert "gate_stage" not in extension["scoring"]
    assert "gate_output" not in extension["scoring"]
    again = trading().validate_experiment(trading_plan_content())
    content = {"title": "Synthetic plan", "extensions": {"trading": extension}}
    assert canonical_digest(content) == PLACEHOLDER_PLAN_DIGEST
    assert canonical_digest({**content, "extensions": {"trading": again}}) == (
        PLACEHOLDER_PLAN_DIGEST
    )
    # The core reads valid scoring terms that name no scored stage.
    terms = _terms_of(monkeypatch, extension["scoring"])
    assert terms.gate_stage is None and terms.gate_output is None


# Link 2: it locks.


def test_link2_unscored_trading_plan_passes_lock_requires_seal():
    for holdout in (_holdout(seal_waiver=WAIVER), _holdout(snapshot=SNAPSHOT)):
        plan = trading_plan_content(sealed_holdout=holdout)
        trading().validate_instance_config(CONFIG, resolve=lambda *_args, p=plan: dict(p))
    with pytest.raises(InstanceConfigRefused):
        plan = trading_plan_content(sealed_holdout=_holdout())
        trading().validate_instance_config(CONFIG, resolve=lambda *_args: dict(plan))


def test_link2_unscored_plan_locks_and_enables_through_the_routes(tmp_path):
    real = Real(tmp_path)  # locks the plan and enables the module through their routes
    connection = _connect(real.env.state / "tessera.sqlite3")
    try:
        terms = plan_scoring_terms(connection, MODULE)
        row = connection.execute(
            "SELECT status FROM experiment_definition_versions WHERE content_digest=?",
            (real.plan[1],),
        ).fetchone()
    finally:
        connection.close()
    assert row["status"] == "locked"
    assert terms.gate_stage is None and terms.plan_digest == real.plan[1]
    assert "purged_walk_forward" in get_module(MODULE).manifest.required_checks


# Link 3: a strict campaign without a gate stage is admitted at submit and at approval.


def test_link3_lane3_planned_stage_check_does_not_refuse_an_unscored_plan(tmp_path):
    """Lane 3's own check, alone: a plan that names no stage admits a spec with no gate
    stage. (The refusal in the end-to-end tests below comes from an earlier rule.)"""
    real = Real(tmp_path)
    spec = campaign_store.parse_spec_json(json.dumps(_unscored_spec(real)))
    connection = _connect(real.env.state / "tessera.sqlite3")
    try:
        research_split_checks._check_planned_stage(connection, spec, set())
    finally:
        connection.close()


@PENDING_ADMISSION
@pytest.mark.parametrize("keys", [("summary",), ("prepare", "summary")])
def test_link3_strict_campaign_without_gate_stage_is_admitted_at_submit(tmp_path, keys):
    real = Real(tmp_path)
    submitted = real.env.submit(spec=_unscored_spec(real, keys))
    assert submitted["status"] == "submitted"


@PENDING_ADMISSION
@pytest.mark.parametrize("keys", [("summary",), ("prepare", "summary")])
def test_link3_strict_campaign_without_gate_stage_is_admitted_at_approval(
    tmp_path, monkeypatch, keys
):
    real = Real(tmp_path)
    with monkeypatch.context() as patch:
        _bypass_admission(patch)  # isolate approval from the submit-time refusal
        submitted = real.env.submit(spec=_unscored_spec(real, keys))
    assert real.env.approve(submitted)["status"] != "submitted"


def test_link3_observed_refusal_is_split_evidence_missing(tmp_path):
    """Pins today's refusal (the probe's evidence), at the level both submit and approval
    call; remove when the PENDING_ADMISSION tests pass."""
    real = Real(tmp_path)
    spec = campaign_store.parse_spec_json(json.dumps(_unscored_spec(real)))
    connection = _connect(real.env.state / "tessera.sqlite3")
    try:
        with pytest.raises(RequiredCheckRefused) as refused:
            check_required_checks(connection, spec, ("purged_walk_forward",))
    finally:
        connection.close()
    assert refused.value.code == "required_check_failed"
    assert "split_evidence_missing" in str(refused.value)


# Link 4: the run is receipted and counted, with no score.


def _assert_counted_without_score(real: Real, campaign_id: str, n_before: int) -> None:
    assert real.world.status(campaign_id) == "succeeded", dump(real.world, campaign_id)
    receipt = _receipt(real.world, campaign_id)
    assert receipt["status"] == "succeeded"
    n_after, attempts, scores = _ledger(real)
    run = [a for a in attempts if a["kind"] == "attempt" and a["campaign_id"] == campaign_id]
    assert len(run) == 1 and run[0]["counts_toward_n"] is True
    assert n_after == n_before + 1
    assert scores == []


@PENDING_ADMISSION
def test_link4_unscored_run_is_receipted_and_counted_without_a_score(tmp_path):
    real = Real(tmp_path)
    n_before, _, _ = _ledger(real)
    _assert_counted_without_score(real, _run_unscored(real, _unscored_spec(real)), n_before)


def test_link4_ledger_half_counts_an_unscored_run(tmp_path, monkeypatch):
    """The ledger half alone, with admission bypassed: the runner's completion counts a
    receipted run that submitted nothing for scoring."""
    real = Real(tmp_path)
    _bypass_admission(monkeypatch)
    n_before, _, _ = _ledger(real)
    _assert_counted_without_score(real, _run_unscored(real, _unscored_spec(real)), n_before)


# Link 5: nothing can gate-score it later.


def test_link5_returns_from_the_unscored_campaign_cannot_be_gate_scored(tmp_path, monkeypatch):
    """Even if a non-gate stage wrote returns bytes, they are not gate evidence (admission
    bypassed so the run exists)."""
    real = Real(tmp_path)
    _bypass_admission(monkeypatch)
    returns = {"name": "returns", "path": "periods.json", "kind": "other", "max_bytes": 16384}
    spec = _unscored_spec(real, outputs=(SUMMARY, returns))
    files = {"summary.json": SUMMARY_BYTES, "periods.json": periods_bytes(WINNING).decode()}
    campaign_id = _run_unscored(real, spec, files)
    assert real.world.status(campaign_id) == "succeeded", dump(real.world, campaign_id)
    refused = real.score(campaign_id)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")
    assert "not a gate stage" in refused.json()["detail"]
    assert _ledger(real)[2] == []


@pytest.mark.xfail(
    strict=True,
    reason="plan0-admission: a plan cannot mark itself unscored; an absent gate_stage lets "
    "a later gate-stage campaign under the same locked plan be gate-scored",
)
def test_link5_a_later_gate_campaign_under_the_unscored_plan_is_refused(tmp_path, monkeypatch):
    """When the fix lands, the plan here must carry the new unscored marker: today this plan
    is indistinguishable from an ordinary plan without ``gate_stage``."""
    real = Real(tmp_path)
    with monkeypatch.context() as patch:
        _bypass_admission(patch)
        _run_unscored(real, _unscored_spec(real))
    later = real.run(real.spec(), [(0, _outputs())])
    assert real.world.status(later) == "succeeded", dump(real.world, later)
    refused = real.score(later)
    assert refused.status_code == 409, refused.text
    assert _ledger(real)[2] == []
