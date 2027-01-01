"""An unscored (plan-0-style) study, end to end on the platform.

An unscored plan is a locked plan with valid scoring terms (the format requires them) that
marks ``scoring.unscored: true``, whose campaign has no gate stage and submits nothing for
scoring: it writes one summary file, no periods file and no evidence series. It must lock as a
counted ledger entry, and nothing may gate-score it later. One test per link of the chain:

1. the plan validates and its digest is stable;
2. it locks (lock-requires-seal: a documented ``seal_waiver`` or a sealed snapshot);
3. a strict campaign without a gate stage is admitted at submit and at approval;
4. its run is receipted and counted on the ledger without any score;
5. no later score against it (gate, diagnostic or compute) is accepted, even after the plan
   is superseded.

Synthetic module, synthetic plans and placeholder values only."""

from __future__ import annotations

import json

import pytest
from campaign_runner_harness import dump
from test_campaign_code_receipts import _receipt, _spec, _stage
from test_plan_pinned_inputs import PLACEHOLDER_PLAN_DIGEST
from test_research_module_governance import _post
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
from tessera_mcp.client import SCORE_REFUSALS

SUMMARY = {"name": "summary", "path": "summary.json", "kind": "other", "max_bytes": 16384}
SUMMARY_BYTES = json.dumps({"example_statistic": 0.0})

UNSCORED = {"unscored": True}


def _unscored(tmp_path) -> Real:
    """A store whose module runs a locked plan marking ``scoring.unscored``."""
    return Real(tmp_path, scoring=UNSCORED)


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
    """Skip the required checks, only so a run admission refuses (a gate stage under an
    unscored plan) exists for the score refusals to be tested against."""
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


def _unscored_trading_plan() -> dict:
    plan = trading_plan_content()
    return plan | {"scoring": plan["scoring"] | UNSCORED}


def test_link1_unscored_trading_plan_validates_with_a_stable_digest(monkeypatch):
    extension = trading().validate_experiment(_unscored_trading_plan())
    assert extension["scoring"]["unscored"] is True
    assert "gate_stage" not in extension["scoring"]
    assert "gate_output" not in extension["scoring"]
    again = trading().validate_experiment(_unscored_trading_plan())
    content = {"title": "Synthetic plan", "extensions": {"trading": extension}}
    digest = canonical_digest(content)
    assert digest != PLACEHOLDER_PLAN_DIGEST  # the marker is content, so it is the digest
    assert canonical_digest({**content, "extensions": {"trading": again}}) == digest
    # The core reads valid scoring terms marking the plan unscored, naming no scored stage.
    terms = _terms_of(monkeypatch, extension["scoring"])
    assert terms.unscored is True and terms.as_dict()["unscored"] is True
    assert terms.gate_stage is None and terms.gate_output is None


def test_link1_a_plan_without_the_marker_keeps_its_digest(monkeypatch):
    """The new key is omitted when unset: the placeholder plan's dump and digest are the ones
    pinned before the field existed, and the core reads it as scored."""
    extension = trading().validate_experiment(trading_plan_content())
    assert "unscored" not in extension["scoring"]
    content = {"title": "Synthetic plan", "extensions": {"trading": extension}}
    assert canonical_digest(content) == PLACEHOLDER_PLAN_DIGEST
    terms = _terms_of(monkeypatch, extension["scoring"])
    assert terms.unscored is False and "unscored" not in terms.as_dict()


# Link 2: it locks.


def test_link2_unscored_trading_plan_passes_lock_requires_seal():
    for holdout in (_holdout(seal_waiver=WAIVER), _holdout(snapshot=SNAPSHOT)):
        plan = _unscored_trading_plan() | {"sealed_holdout": holdout}
        trading().validate_instance_config(CONFIG, resolve=lambda *_args, p=plan: dict(p))
    with pytest.raises(InstanceConfigRefused):
        plan = _unscored_trading_plan() | {"sealed_holdout": _holdout()}
        trading().validate_instance_config(CONFIG, resolve=lambda *_args: dict(plan))


def test_link2_unscored_plan_locks_and_enables_through_the_routes(tmp_path):
    real = _unscored(tmp_path)  # locks the plan and enables the module through their routes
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
    assert terms.unscored is True and terms.plan_digest == real.plan[1]
    assert terms.gate_stage is None
    assert "purged_walk_forward" in get_module(MODULE).manifest.required_checks


# Link 3: a strict campaign without a gate stage is admitted at submit and at approval.


def test_link3_lane3_planned_stage_check_does_not_refuse_an_unscored_plan(tmp_path):
    """The scored-stage check, alone: a plan that names no stage admits a spec with no gate
    stage."""
    real = _unscored(tmp_path)
    spec = campaign_store.parse_spec_json(json.dumps(_unscored_spec(real)))
    connection = _connect(real.env.state / "tessera.sqlite3")
    try:
        research_split_checks._check_planned_stage(connection, spec, set())
    finally:
        connection.close()


@pytest.mark.parametrize("keys", [("summary",), ("prepare", "summary")])
def test_link3_strict_campaign_without_gate_stage_is_admitted_at_submit(tmp_path, keys):
    real = _unscored(tmp_path)
    submitted = real.env.submit(spec=_unscored_spec(real, keys))
    assert submitted["status"] == "submitted"


@pytest.mark.parametrize("keys", [("summary",), ("prepare", "summary")])
def test_link3_strict_campaign_without_gate_stage_is_admitted_at_approval(tmp_path, keys):
    real = _unscored(tmp_path)
    submitted = real.env.submit(spec=_unscored_spec(real, keys))
    assert real.env.approve(submitted)["status"] != "submitted"


def _check(real: Real, spec: dict, checks) -> None:
    parsed = campaign_store.parse_spec_json(json.dumps(spec))
    connection = _connect(real.env.state / "tessera.sqlite3")
    try:
        check_required_checks(connection, parsed, tuple(checks))
    finally:
        connection.close()


def test_link3_a_plan_without_the_marker_still_demands_a_gate_stage(tmp_path):
    """The ordinary rule did not loosen: without ``scoring.unscored`` a strict campaign with no
    gate stage is still ``split_evidence_missing``."""
    real = Real(tmp_path)
    with pytest.raises(RequiredCheckRefused) as refused:
        _check(real, _unscored_spec(real), ("purged_walk_forward",))
    assert refused.value.code == "required_check_failed"
    assert "split_evidence_missing" in str(refused.value)


def test_link3_a_gate_stage_under_an_unscored_plan_is_refused_at_submit_and_approval(
    tmp_path, monkeypatch
):
    real = _unscored(tmp_path)
    with pytest.raises(RequiredCheckRefused) as refused:
        real.env.submit(spec=real.spec())
    assert refused.value.code == "score_plan_unscored"
    with monkeypatch.context() as patch:
        _bypass_admission(patch)  # reach approval with a spec submit would refuse
        submitted = real.env.submit(spec=real.spec())
    with pytest.raises(RequiredCheckRefused) as refused:
        real.env.approve(submitted)
    assert refused.value.code == "score_plan_unscored"


def test_link3_an_unscored_campaign_must_bind_the_plan(tmp_path):
    real = _unscored(tmp_path)
    with pytest.raises(RequiredCheckRefused) as refused:
        spec = {k: v for k, v in _unscored_spec(real).items() if k != "experiments"}
        _check(real, spec, ("purged_walk_forward",))
    assert refused.value.code == "score_plan_unscored"
    assert "bind the unscored plan" in str(refused.value)


@pytest.mark.parametrize("check", ["purged_walk_forward", "beat_baseline_and_null"])
def test_link3_each_admission_check_alone_applies_the_unscored_rules(tmp_path, check):
    """Each verifier repeats the rules, so neither depends on the other running first."""
    real = _unscored(tmp_path)
    _check(real, _unscored_spec(real), (check,))
    with pytest.raises(RequiredCheckRefused) as refused:
        _check(real, real.spec(), (check,))
    assert (refused.value.code, refused.value.check) == ("score_plan_unscored", check)
    assert "gate stage" in str(refused.value)


def test_link3_an_unscored_campaign_binding_the_plan_at_another_digest_is_refused(tmp_path):
    """Binding the plan's id at a digest that is not its current locked one does not count as
    binding the unscored plan."""
    real = _unscored(tmp_path)
    spec = _unscored_spec(real)
    spec["experiments"][0]["content_digest"] = "f" * 64  # placeholder digest, not the plan's
    for check in ("purged_walk_forward", "beat_baseline_and_null"):
        with pytest.raises(RequiredCheckRefused) as refused:
            _check(real, spec, (check,))
        assert refused.value.code == "score_plan_unscored"
        assert "bind the unscored plan" in str(refused.value)


def test_link3_a_gate_binding_without_a_gate_stage_is_refused(tmp_path):
    real = _unscored(tmp_path)
    gate = next(b for b in real.spec()["experiments"] if b["role"] == "gate")
    spec = _unscored_spec(real)
    spec["experiments"] = [
        *spec["experiments"],
        {k: v for k, v in gate.items() if k != "stage_keys"},
    ]
    for check in ("purged_walk_forward", "beat_baseline_and_null"):
        with pytest.raises(RequiredCheckRefused) as refused:
            _check(real, spec, (check,))
        assert refused.value.code == "score_plan_unscored"


def test_link3_a_stage_claiming_a_holdout_is_refused(tmp_path):
    """An unscored plan authorises no sealed-holdout claim: a non-gate stage declaring
    ``evaluation.holdout`` is refused at admission by both checks, so the claim cannot open."""
    real = _unscored(tmp_path)
    spec = _unscored_spec(real)
    held = "e" * 64  # placeholder partition digest
    stage = spec["stages"][0]
    stage["inputs"].append(
        {
            "kind": "snapshot",
            "name": "held",
            "snapshot_id": "snap_held",
            "digest": held,
            "data_class": "private_derived",
        }
    )
    stage["metrics"] = [{"name": "example", "path": "summary.json", "json_pointer": "/example"}]
    stage["evaluation"] = {
        "final": True,
        "holdout": {"input": "held", "partition_digest": held, "claim_scope": "example/final"},
    }
    for check in ("purged_walk_forward", "beat_baseline_and_null"):
        with pytest.raises(RequiredCheckRefused) as refused:
            _check(real, spec, (check,))
        assert (refused.value.code, refused.value.check) == ("score_plan_unscored", check)
        assert "claims a holdout" in str(refused.value)
    with pytest.raises(RequiredCheckRefused) as refused:
        real.env.submit(spec=spec)
    assert refused.value.code == "score_plan_unscored"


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


def test_link4_unscored_run_is_receipted_and_counted_without_a_score(tmp_path):
    real = _unscored(tmp_path)
    n_before, _, _ = _ledger(real)
    _assert_counted_without_score(real, _run_unscored(real, _unscored_spec(real)), n_before)


# Link 5: nothing can score it later.


def _refused(response) -> None:
    assert (response.status_code, response.json()["code"]) == (409, "score_plan_unscored"), (
        response.text
    )


def _gate_run_under_unscored_plan(real: Real, monkeypatch) -> str:
    """A gate-stage run under the unscored plan, admission bypassed so the run exists."""
    with monkeypatch.context() as patch:
        _bypass_admission(patch)
        campaign_id = real.run(real.spec(), [(0, _outputs())])
    assert real.world.status(campaign_id) == "succeeded", dump(real.world, campaign_id)
    return campaign_id


def test_link5_returns_from_the_unscored_campaign_cannot_be_gate_scored(tmp_path):
    """Even if a non-gate stage wrote returns bytes, they are not gate evidence."""
    real = _unscored(tmp_path)
    returns = {"name": "returns", "path": "periods.json", "kind": "other", "max_bytes": 16384}
    spec = _unscored_spec(real, outputs=(SUMMARY, returns))
    files = {"summary.json": SUMMARY_BYTES, "periods.json": periods_bytes(WINNING).decode()}
    campaign_id = _run_unscored(real, spec, files)
    assert real.world.status(campaign_id) == "succeeded", dump(real.world, campaign_id)
    _refused(real.score(campaign_id))
    assert _ledger(real)[2] == []


def test_link5_a_later_gate_campaign_under_the_unscored_plan_is_refused(tmp_path, monkeypatch):
    real = _unscored(tmp_path)
    first = _run_unscored(real, _unscored_spec(real))
    assert real.world.status(first) == "succeeded", dump(real.world, first)
    later = _gate_run_under_unscored_plan(real, monkeypatch)
    _refused(real.score(later))
    assert _ledger(real)[2] == []


@pytest.mark.parametrize("label", [None, "example_label"])
def test_link5_a_diagnostic_on_the_unscored_run_is_refused(tmp_path, monkeypatch, label):
    real = _unscored(tmp_path)
    campaign_id = _gate_run_under_unscored_plan(real, monkeypatch)
    extra = {"label": label} if label else {}
    _refused(real.score(campaign_id, role="diagnostic", bps_per_turn=0.0, **extra))
    assert _ledger(real)[2] == []


@pytest.mark.parametrize("role", ["gate", "diagnostic"])
def test_link5_the_read_only_compute_is_refused(tmp_path, monkeypatch, role):
    real = _unscored(tmp_path)
    campaign_id = _gate_run_under_unscored_plan(real, monkeypatch)
    body = {"periods": WINNING, "campaign_id": campaign_id}
    if role == "diagnostic":
        body |= {"role": "diagnostic", "bps_per_turn": 0.0}
    path = f"/attempt-programs/{real.program}/scores/compute"
    _refused(_post(real.client, path, body, real.proposer, "c"))


def test_link5_a_campaign_less_diagnostic_in_the_module_program_is_refused(tmp_path):
    real = _unscored(tmp_path)
    body = {"periods": WINNING, "role": "diagnostic", "bps_per_turn": 0.0}
    path = f"/attempt-programs/{real.program}/scores"
    _refused(_post(real.client, path, body, real.proposer, "d"))
    assert _ledger(real)[2] == []


def test_link5_superseding_the_unscored_plan_never_scores_the_old_run(tmp_path, monkeypatch):
    real = _unscored(tmp_path)
    old = _gate_run_under_unscored_plan(real, monkeypatch)
    unscored_digest = real.plan[1]
    real.amend_plan("p2")
    assert real.plan[1] != unscored_digest
    _refused(real.score(old, key="g-old"))
    _refused(real.score(old, key="d-old", role="diagnostic", bps_per_turn=0.0))
    n_before, _, _ = _ledger(real)
    # A new pre-registration: a fresh run under the scored version scores, and its N already
    # counts the unscored run.
    fresh = real.run(real.spec(), [(0, _outputs())])
    assert real.world.status(fresh) == "succeeded", dump(real.world, fresh)
    real.proposer = real.owner  # only the instance owner is shown a private plan's reference
    scored = real.score(fresh, key="g-new")
    assert scored.status_code == 201, scored.text
    assert scored.json()["binding"]["plan_digest"] == real.plan[1]
    n_after, attempts, scores = _ledger(real)
    assert n_after == n_before + 1
    counted = {a["campaign_id"] for a in attempts if a["counts_toward_n"]}
    assert {old, fresh} <= counted
    assert [s["campaign_id"] for s in scores] == [fresh]


def test_link5_an_admitted_summary_run_never_scores_after_supersession(tmp_path):
    """The honest path: a summary-only run admitted with no bypass, then the plan amended to a
    scored version. The old run's receipt names the unscored digest, so it never scores."""
    real = _unscored(tmp_path)
    old = _run_unscored(real, _unscored_spec(real))
    assert real.world.status(old) == "succeeded", dump(real.world, old)
    real.amend_plan("p2")
    _refused(real.score(old, key="g-old"))
    _refused(real.score(old, key="d-old", role="diagnostic", bps_per_turn=0.0))
    _refused(real.score(old, key="l-old", role="diagnostic", bps_per_turn=0.0, label="example"))
    assert _ledger(real)[2] == []


def test_link5_a_scored_plan_superseded_by_an_unscored_one_stops_scoring(tmp_path):
    real = Real(tmp_path)
    campaign_id = real.run(real.spec(), [(0, _outputs())])
    assert real.world.status(campaign_id) == "succeeded", dump(real.world, campaign_id)
    real.amend_plan("p2", **UNSCORED)
    _refused(real.score(campaign_id, key="g"))
    _refused(real.score(campaign_id, key="d", role="diagnostic", bps_per_turn=0.0))
    assert _ledger(real)[2] == []


def test_link5_the_mcp_client_relays_the_refusal_code():
    assert "score_plan_unscored" in SCORE_REFUSALS
