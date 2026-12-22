"""Plain-HTTP holdout and plan-seal refusals carry their typed code (docs/trading-module-v1.md).

At campaign submit and approval, and at the other admission routes that run the same check
(spec validation, approved-submission and standing-approval creation),
``plan_sealed_input_refused``, ``holdout_claim_not_planned``, ``holdout_stage_is_fold_stage``,
``holdout_already_claimed``, ``plan_seal_unreadable``, ``holdout_statistic_not_planned`` and
``holdout_inputs_not_planned`` are a 409 whose body is
``{"detail": ..., "code": ...}``. ADR 0068's ordinary ``sealed_partition`` refusal and every
other campaign-route 409 stay ``{"detail": ...}``. Synthetic fixtures only.

Spec validation and submit also list every problem found (``problems``, ``problem_count``);
those additive fields are required there and set aside before the exact body is checked, and each
listed problem must carry the refusal's own code (or none, for the plain
``sealed_partition`` refusal).
Approval and the other admission routes add nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import test_campaign_holdout as holdout
from fastapi.testclient import TestClient
from test_campaign_holdout import (
    PLANNED_SCOPE,
    SCOPE,
    _insert_claim_row,
    _labels,
    _lock_plan_pinning,
    _plan_world,
    _reader,
    _spec,
    _world,
)

from tessera_control import campaign_holdout, campaign_store
from tessera_control.api import create_app
from tessera_control.campaign_models import parse_spec, spec_digest

# The holdout suite's fixtures: provider config and module registries reset around each test.
_local_provider = holdout._local_provider
_modules = holdout._modules
_synthetic_module = holdout._synthetic_module


class _Http:
    def __init__(self, env) -> None:
        self.env = env
        self.client = TestClient(create_app(env.state))
        token = (env.state / "owner.header").read_text().split("Bearer ", 1)[1].strip()
        self.auth = {"Authorization": "Bearer " + token}
        self.counter = 0

    def post(self, path: str, body: dict):
        self.counter += 1
        headers = {**self.auth, "Idempotency-Key": f"http-{self.counter}"}
        return self.client.post(path, json=body, headers=headers)

    def submit(self, spec: dict):
        return self.post(f"/projects/{self.env.project['id']}/campaigns", {"spec": spec})

    def submitted(self, spec: dict) -> dict:
        response = self.submit(spec)
        assert response.status_code in (200, 201), response.text
        return response.json()

    def approve(self, campaign: dict, **overrides):
        body = {
            "expected_revision": campaign["revision"],
            "expected_spec_digest": campaign["spec_digest"],
            **overrides,
        }
        return self.post(f"/campaigns/{campaign['id']}/approve", body)

    def validate(self, spec: dict):
        return self.post(
            f"/projects/{self.env.project['id']}/campaign-specs/validate", {"spec": spec}
        )

    def approved_submission(self, spec: dict):
        body = {
            "kind": "submit",
            "spec": spec,
            "expected_spec_digest": spec_digest(parse_spec(spec)),
            "per_run_budget_cap_cents": 8,
            "not_after": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        }
        return self.post(f"/projects/{self.env.project['id']}/submission-approvals", body)

    def standing_approval(self, spec: dict):
        body = {
            "spec": spec,
            "expected_spec_digest": spec_digest(parse_spec(spec)),
            "per_start_budget_cap_cents": 5,
            "max_starts": 3,
            "max_total_budget_cents": 15,
            "not_after": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
        }
        return self.post(f"/projects/{self.env.project['id']}/standing-approvals", body)


def _campaign_count(env) -> int:
    return len(env.query("SELECT id FROM campaigns"))


_PROBLEM_FIELDS = {"problems", "problem_count", "problems_truncated"}


def _without_problems(body: dict, code: str | None, problems: bool) -> dict:
    """``body`` without the additive problem list of spec validation and submit, once that list
    is checked. When ``problems`` is true (spec validation and submit) the list is required;
    approval and
    the other admission routes add nothing."""
    if problems:
        assert "problems" in body, body
    else:
        assert not _PROBLEM_FIELDS & set(body), body
    if "problems" in body:
        assert body["problem_count"] >= len(body["problems"]) >= 1, body
        for problem in body["problems"]:
            assert set(problem) == {"code", "path", "message"}, problem
            if code is not None:
                assert problem["code"] == code, body
    return {key: value for key, value in body.items() if key not in _PROBLEM_FIELDS}


def _assert_coded(response, code: str, *, prefixed: bool = True, problems: bool = False) -> None:
    assert response.status_code == 409, response.text
    body = _without_problems(response.json(), code, problems)
    assert set(body) == {"detail", "code"}, body
    assert body["code"] == code
    if prefixed:
        assert body["detail"].startswith(code + ":")
    else:  # ADR 0068's same-scope claim keeps its unprefixed detail; the code still names it
        assert "already claimed" in body["detail"]


def _refused_submit(http: _Http, spec: dict, code: str, *, prefixed: bool = True) -> None:
    before = _campaign_count(http.env)
    _assert_coded(http.submit(spec), code, prefixed=prefixed, problems=True)
    assert _campaign_count(http.env) == before


def _status(env, campaign_id: str) -> str:
    return env.query("SELECT status FROM campaigns WHERE id=?", campaign_id)[0]["status"]


def _fold_stage(spec: dict) -> dict:
    spec["stages"][1]["gate_evidence"] = {
        "split_lock_id": "split_lock_example",
        "seed": 1,
        "metrics": [{"name": "test_score", "partition": "test", "unit": "session"}],
    }
    return spec


# -- submit ------------------------------------------------------------------------------


def test_plan_sealed_input_refused_at_submit(tmp_path, _synthetic_module):
    world = _world(tmp_path)
    labels = _labels(world)
    _lock_plan_pinning(world, *labels)
    _refused_submit(_Http(world.env), _reader(world.env, labels), "plan_sealed_input_refused")


def test_holdout_claim_not_planned_at_submit(tmp_path, _modules):
    world, labels, _ = _plan_world(tmp_path)
    spec = _spec(world.env, labels, scope=PLANNED_SCOPE)  # pinned to no module
    _refused_submit(_Http(world.env), spec, "holdout_claim_not_planned")


def test_holdout_stage_is_fold_stage_at_submit(tmp_path, _modules):
    world, labels, _ = _plan_world(tmp_path)
    spec = _fold_stage(_spec(world.env, labels, scope=PLANNED_SCOPE))
    _refused_submit(_Http(world.env), spec, "holdout_stage_is_fold_stage")


def test_holdout_already_claimed_at_submit(tmp_path):
    # ADR 0068's own claim: no plan involved, the partition and scope are already claimed.
    world = _world(tmp_path)
    labels = _labels(world)
    _insert_claim_row(world, "campaign_first", labels[1], SCOPE, "scored")
    _refused_submit(
        _Http(world.env), _spec(world.env, labels), "holdout_already_claimed", prefixed=False
    )


def test_plan_sealed_holdout_already_claimed_at_submit(tmp_path, _modules, monkeypatch):
    # The plan-sealed variant (doc table row): another campaign's claim on the plan-sealed
    # digest refuses a new scope too, with the prefixed detail. A strict module campaign that
    # the plan authorises cannot be admitted yet (the doc's "Limit today"), so the plan's
    # authorisation is stood in for here; holdout_claim_not_planned has its own tests.
    world, labels, _ = _plan_world(tmp_path)
    _insert_claim_row(world, "campaign_first", labels[1], PLANNED_SCOPE, "scored")
    monkeypatch.setattr(campaign_holdout, "plan_claim_problem", lambda *_: None)
    http = _Http(world.env)
    before = _campaign_count(world.env)
    response = http.submit(_spec(world.env, labels, scope="example/other"))
    _assert_coded(response, "holdout_already_claimed", problems=True)
    assert "plan-sealed partition" in response.json()["detail"]
    assert "opens once in any scope" in response.json()["detail"]
    assert _campaign_count(world.env) == before


def test_plan_seal_unreadable_at_submit(tmp_path, _synthetic_module, monkeypatch):
    world = _world(tmp_path)
    _lock_plan_pinning(world, "snap_example_other", "a" * 64)

    def broken(extension):
        raise RuntimeError("broken hook")

    monkeypatch.setattr(_synthetic_module, "plan_sealed_inputs", broken)
    other = _labels(world, b"id,value\n1,20\n")
    _refused_submit(_Http(world.env), _reader(world.env, other), "plan_seal_unreadable")


# -- approval: admitted at submit, refused once the seal or claim applies -----------------


def test_plan_sealed_input_refused_at_approval(tmp_path, _synthetic_module):
    world = _world(tmp_path)
    labels = _labels(world)
    http = _Http(world.env)
    campaign = http.submitted(_reader(world.env, labels))  # no plan seals it yet
    _lock_plan_pinning(world, *labels)
    _assert_coded(http.approve(campaign), "plan_sealed_input_refused")
    assert _status(world.env, campaign["id"]) == "submitted"


def test_plan_seal_unreadable_at_approval(tmp_path, _synthetic_module, monkeypatch):
    world = _world(tmp_path)
    labels = _labels(world)
    http = _Http(world.env)
    campaign = http.submitted(_reader(world.env, labels))
    _lock_plan_pinning(world, "snap_example_other", "a" * 64)

    def broken(extension):
        raise RuntimeError("broken hook")

    monkeypatch.setattr(_synthetic_module, "plan_sealed_inputs", broken)
    _assert_coded(http.approve(campaign), "plan_seal_unreadable")
    assert _status(world.env, campaign["id"]) == "submitted"


def test_holdout_already_claimed_at_approval(tmp_path):
    world = _world(tmp_path)
    labels = _labels(world)
    http = _Http(world.env)
    campaign = http.submitted(_spec(world.env, labels))
    _insert_claim_row(world, "campaign_first", labels[1], SCOPE, "scored")
    _assert_coded(http.approve(campaign), "holdout_already_claimed", prefixed=False)
    assert _status(world.env, campaign["id"]) == "submitted"


def test_holdout_claim_not_planned_at_approval(tmp_path, _modules):
    from test_research_split_checks import PLAN, _enable_synthetic

    world = _world(tmp_path)
    labels = _labels(world)
    http = _Http(world.env)
    # Admitted while no locked plan seals the labels; the plan locked afterwards does not
    # authorise a holdout stage in a campaign pinned to no module.
    campaign = http.submitted(_spec(world.env, labels, scope=PLANNED_SCOPE))
    pin = {"snapshot_id": labels[0], "digest": labels[1]}
    _enable_synthetic(
        world.env,
        sealed_holdout={**PLAN["sealed_holdout"], "snapshot": pin, "claim_scope": PLANNED_SCOPE},
    )
    _assert_coded(http.approve(campaign), "holdout_claim_not_planned")
    assert _status(world.env, campaign["id"]) == "submitted"


def test_holdout_stage_is_fold_stage_at_approval(tmp_path, _modules):
    from test_research_split_checks import PLAN, _enable_synthetic

    world = _world(tmp_path)
    labels = _labels(world)
    http = _Http(world.env)
    # Admitted while no locked plan seals the labels; once a plan pins them, the holdout stage
    # carrying a split lock is refused before any other plan-claim problem.
    campaign = http.submitted(_fold_stage(_spec(world.env, labels, scope=PLANNED_SCOPE)))
    pin = {"snapshot_id": labels[0], "digest": labels[1]}
    _enable_synthetic(
        world.env,
        sealed_holdout={**PLAN["sealed_holdout"], "snapshot": pin, "claim_scope": PLANNED_SCOPE},
    )
    _assert_coded(http.approve(campaign), "holdout_stage_is_fold_stage")
    assert _status(world.env, campaign["id"]) == "submitted"


# -- the planned holdout statistic (ADR 0343) ---------------------------------------------


def _mistyped_statistic(code: str) -> dict:
    """A plan statistic the harness's holdout stage does not match, by the refusal it earns."""
    if code == "holdout_statistic_not_planned":
        return {"metric": "another_score", "model_inputs": ["chosen"]}
    return {"metric": "test_score", "model_inputs": ["another_input"]}


STATISTIC_CODES = ["holdout_statistic_not_planned", "holdout_inputs_not_planned"]


@pytest.mark.parametrize("code", STATISTIC_CODES)
def test_holdout_statistic_codes_at_submit(tmp_path, _modules, monkeypatch, code):
    from test_holdout_statistic import _bypass_admission, _planned, _stat_world

    world, labels, recorded, _ = _stat_world(tmp_path, statistic=_mistyped_statistic(code))
    _bypass_admission(monkeypatch)
    _refused_submit(_Http(world.env), _planned(world, labels, recorded), code)


@pytest.mark.parametrize("code", STATISTIC_CODES)
def test_holdout_statistic_codes_at_approval(tmp_path, _modules, monkeypatch, code):
    from test_holdout_statistic import _bypass_admission, _planned, _retype, _stat_world

    world, labels, recorded, _ = _stat_world(tmp_path)
    _bypass_admission(monkeypatch)
    http = _Http(world.env)
    campaign = http.submitted(_planned(world, labels, recorded))
    _retype(monkeypatch, _mistyped_statistic(code))
    _assert_coded(http.approve(campaign), code)
    assert _status(world.env, campaign["id"]) == "submitted"


# -- the other admission routes running the same check (intentional) ---------------------


def _plan_sealed_reader(tmp_path) -> tuple:
    world = _world(tmp_path)
    labels = _labels(world)
    _lock_plan_pinning(world, *labels)
    return world, _reader(world.env, labels)


def test_plan_sealed_input_refused_at_spec_validation(tmp_path, _synthetic_module):
    world, spec = _plan_sealed_reader(tmp_path)
    _assert_coded(_Http(world.env).validate(spec), "plan_sealed_input_refused", problems=True)
    assert _campaign_count(world.env) == 0


def test_plan_sealed_input_refused_at_approved_submission_creation(tmp_path, _synthetic_module):
    world, spec = _plan_sealed_reader(tmp_path)
    response = _Http(world.env).approved_submission(spec)
    _assert_coded(response, "plan_sealed_input_refused")
    assert world.env.query("SELECT id FROM campaign_submission_approvals") == []


def test_plan_sealed_input_refused_at_standing_approval_creation(tmp_path, _synthetic_module):
    world, spec = _plan_sealed_reader(tmp_path)
    response = _Http(world.env).standing_approval(spec)
    _assert_coded(response, "plan_sealed_input_refused")
    assert world.env.query("SELECT id FROM campaign_standing_approvals") == []


# -- control: other campaign-route 409s keep the {detail} body ----------------------------


def test_the_plain_sealed_partition_refusal_carries_no_code(tmp_path, monkeypatch):
    """ADR 0068's ordinary refusal: once a holdout spec is approved, an ordinary stage reading
    the same labels is refused by ``check_unclaimed`` with code ``sealed_partition``, which is
    not one of the documented codes, so the wire body stays ``{"detail": ...}``."""
    world = _world(tmp_path)
    labels = _labels(world)
    http = _Http(world.env)
    holdout_campaign = http.submitted(_spec(world.env, labels, name="pending"))
    approved = http.approve(holdout_campaign)
    assert approved.status_code == 200, approved.text

    raised: list = []
    real = campaign_store.check_unclaimed

    def spy(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        except ValueError as error:
            raised.append(getattr(error, "code", None))
            raise

    monkeypatch.setattr(campaign_store, "check_unclaimed", spy)
    before = _campaign_count(world.env)
    response = http.submit(_reader(world.env, labels))
    assert response.status_code == 409, response.text
    body = _without_problems(response.json(), None, problems=True)
    assert set(body) == {"detail"}, body
    assert "is a sealed partition" in body["detail"]
    assert raised == ["sealed_partition"]  # the check_unclaimed path, not an earlier check
    assert _campaign_count(world.env) == before


@pytest.mark.parametrize(
    "override",
    [{"expected_revision": 999}, {"expected_spec_digest": "0" * 64}],
    ids=["stale_revision", "wrong_digest"],
)
def test_an_unrelated_approval_conflict_carries_no_code(tmp_path, override):
    world = _world(tmp_path)
    http = _Http(world.env)
    campaign = http.submitted(world.env.spec())
    response = http.approve(campaign, **override)
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": "Campaign revision or spec digest is no longer current."}
