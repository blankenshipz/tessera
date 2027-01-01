"""``module_disabled_on_server``: a campaign whose module is installed but not enabled on the
server is refused with its own 409 code at submission and approval, and nothing else is."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib.metadata import EntryPoint

import pytest
from campaign_fixture import Env
from campaign_runner_harness import World
from fastapi.testclient import TestClient
from salad_campaign_fixture import (
    profiles,
    salad_provider_reset,  # noqa: F401 - autouse fixture
    salad_spec_v2,
    salad_stage_v2,
)
from test_campaign_code_receipts import _grants_to, _spec, _stage

from tessera_control import research_modules
from tessera_control.api import create_app
from tessera_control.campaign_models import parse_spec, spec_digest
from tessera_control.campaign_provider_salad import register_provider_instance
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_modules import (
    MODULE_DIGEST_MISMATCH,
    MODULE_DISABLED_ON_SERVER,
    MODULE_UNAVAILABLE,
    ModulePinRefused,
    ResearchModuleManifest,
    register_module,
    reset_modules,
    unregister_module,
)

MODULE = "tests.demo"
CODE = "module_disabled_on_server"


class _Demo:
    @staticmethod
    def manifest():
        return ResearchModuleManifest(
            module_id=MODULE,
            module_version="0.0.1",
            contract_version="1",
            display_name="Demo",
            metric_vocabulary=[{"name": "demo.score", "display_name": "Score"}],
        )


PLUGIN = _Demo()


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


@pytest.fixture
def installed(monkeypatch):
    """The module's package is installed; returns its digest. Nothing enables it."""
    entry = EntryPoint(name="demo", value=f"{__name__}:PLUGIN", group="tessera.research_modules")
    real = research_modules._entry_points
    monkeypatch.setattr(
        research_modules,
        "_entry_points",
        lambda group: [*real(group), *([entry] if group == entry.group else [])],
    )
    item = research_modules.installed_module(MODULE)
    assert item is not None
    return item["digest"]


class Api:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.env.human("person")
        _grants_to(self)
        self.client = TestClient(create_app(self.env.state))
        self.project = self.env.project["id"]
        self.count = 0

    def post(self, path, body):
        self.count += 1
        headers = {
            "Authorization": "Bearer synthetic-person-token-" + "x" * 30,
            "Idempotency-Key": f"key-{self.count}",
        }
        return self.client.post(path, headers=headers, json=body)

    def spec(self, digest):
        return _spec(self.env, _stage(self.env)) | {"module_id": MODULE, "module_digest": digest}

    def submit(self, spec):
        return self.post(f"/projects/{self.project}/campaigns", {"spec": spec})

    def approve(self, campaign):
        body = {
            "expected_revision": campaign["revision"],
            "expected_spec_digest": campaign["spec_digest"],
        }
        return self.post(f"/campaigns/{campaign['id']}/approve", body)

    def server_state(self, digest, enabled):
        self.env.execute(
            """INSERT INTO research_module_state (module_id, enabled, module_version,
            module_digest, config_json, config_digest, revision, updated_at, updated_by)
            VALUES (?, ?, '1', ?, '{}', ?, 1, 'now', 'test')""",
            MODULE,
            enabled,
            digest,
            "b" * 64,
        )


def _gate(value):
    """The gate template inside a Salad spec, wherever the stage keeps it."""
    if isinstance(value, dict):
        if "minimum_replicates" in value:
            return value
        value = list(value.values())
    found = (_gate(item) for item in value) if isinstance(value, list) else ()
    return next((item for item in found if item is not None), None)


@pytest.fixture
def api(tmp_path):
    api = Api(tmp_path)
    api.env.use_module(MODULE)
    return api


@pytest.mark.parametrize("row", [None, 0])
def test_submit_and_validate_name_a_disabled_module(api, installed, row):
    """Never enabled (no row) and disabled again (a row with 0) are the same refusal."""
    if row is not None:
        api.server_state(installed, row)
    for path in ("campaigns", "campaign-specs/validate"):
        refused = api.post(f"/projects/{api.project}/{path}", {"spec": api.spec(installed)})
        assert refused.status_code == 409, refused.text
        body = refused.json()
        assert body["code"] == CODE == MODULE_DISABLED_ON_SERVER
        assert [(p["code"], p["path"]) for p in body["problems"]] == [(CODE, "module_digest")]
        assert "Modules page" in body["detail"]
    assert api.env.query("SELECT * FROM campaigns") == []


def test_the_project_refusal_is_still_reported_next_to_it(api, installed):
    api.env.execute("DELETE FROM project_modules")
    body = api.submit(api.spec(installed)).json()
    assert body["code"] == CODE
    assert [p["code"] for p in body["problems"]] == [CODE, "module_not_activated_on_project"]
    register_module(PLUGIN)  # enabled on the server: only the project refuses
    assert api.submit(api.spec(installed)).json()["code"] == "module_not_activated_on_project"


def test_other_module_refusals_are_not_reported_as_disabled(api, installed, monkeypatch):
    def code(digest):
        refused = api.submit(api.spec(digest))
        assert refused.status_code == 409
        return refused.json()["problems"][0]["code"]

    assert code("a" * 64) == MODULE_DIGEST_MISMATCH
    with monkeypatch.context() as patched:
        patched.setattr(research_modules, "_entry_points", lambda group: [])
        assert code(installed) == MODULE_UNAVAILABLE  # not installed
    api.server_state("c" * 64, 1)  # enabled, but the installed package no longer matches
    assert code(installed) == MODULE_UNAVAILABLE


def test_approval_and_the_inbox_name_it_and_enabling_the_module_clears_it(api, installed):
    register_module(PLUGIN)
    created = api.submit(api.spec(installed))
    assert created.status_code == 201, created.text
    campaign = created.json()
    unregister_module(MODULE)
    decision = {
        "action": "approve",
        "expected_revision": campaign["revision"],
        "subject_digest": campaign["spec_digest"],
    }
    inbox = api.post(f"/inbox/campaign_approval:{campaign['id']}/decide", decision)
    for refused in (api.approve(campaign), inbox):
        assert (refused.status_code, refused.json()["code"]) == (409, CODE), refused.text
    assert api.env.query("SELECT * FROM campaign_approvals") == []
    register_module(PLUGIN)
    assert api.approve(campaign).status_code == 200


def test_a_disabled_modules_metric_categories_do_not_hide_the_reason(api, installed):
    """Only an enabled module registers its categories: without them a strict read of the spec
    fails before any module check."""
    register_provider_instance(profiles(api.env))
    spec = salad_spec_v2(api.env, [salad_stage_v2(api.env)])
    _gate(spec)["category"] = "demo.score"
    spec |= {"module_id": MODULE, "module_digest": installed}
    refused = api.submit(spec)
    assert (refused.status_code, refused.json()["code"]) == (409, CODE), refused.text
    # Without a module pin the category is invalid, as before.
    bare = {key: value for key, value in spec.items() if not key.startswith("module_")}
    assert api.submit(bare).status_code == 422
    register_module(PLUGIN)
    created = api.submit(spec)
    assert created.status_code == 201, created.text
    unregister_module(MODULE)
    approval = api.approve(created.json())
    assert (approval.status_code, approval.json()["code"]) == (409, CODE), approval.text


def test_a_delegated_approval_gives_the_code_as_its_reason(tmp_path, installed):
    from test_delegated_decisions import World as DelegatedWorld

    from tessera_control.delegated_decisions import DelegationRefused
    from tessera_control.delegation_guidance import explain

    w = DelegatedWorld(tmp_path)
    _grants_to(w)
    register_module(PLUGIN)
    delegation = w.create()
    spec = _spec(w.env, _stage(w.env)) | {"module_id": MODULE, "module_digest": installed}
    campaign = w.env.submit(spec=spec)
    unregister_module(MODULE)
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation)
    assert refused.value.reasons == [CODE]
    assert "Modules page" in explain(CODE)["next_step"]


def test_submission_and_standing_approvals(api, installed):
    """Creating either is refused; an approved submission stays pending and names the reason."""
    spec = api.spec(installed)
    after = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    digest = spec_digest(parse_spec(spec))
    body = {
        "kind": "submit",
        "spec": spec,
        "expected_spec_digest": digest,
        "per_run_budget_cap_cents": spec["budget_cap_cents"],
        "not_after": after,
    }
    standing = {
        "spec": spec,
        "expected_spec_digest": digest,
        "per_start_budget_cap_cents": spec["budget_cap_cents"],
        "max_starts": 1,
        "max_total_budget_cents": spec["budget_cap_cents"],
        "not_after": after,
    }
    approvals = f"/projects/{api.project}/submission-approvals"
    for path, payload in (
        (approvals, body),
        (f"/projects/{api.project}/standing-approvals", standing),
    ):
        refused = api.post(path, payload)
        assert (refused.status_code, refused.json().get("code")) == (409, CODE), refused.text

    from test_campaign_submissions import Sub

    register_module(PLUGIN)
    created = api.post(approvals, body)
    assert created.status_code == 201, created.text
    unregister_module(MODULE)
    sub = Sub.__new__(Sub)
    from tessera_control.campaign_submissions import AgentSubmissionConfig, CampaignSubmissionStore

    sub.env, sub.store, sub.counter = api.env, CampaignSubmissionStore(api.env.state), 0
    sub.on = AgentSubmissionConfig(enabled=True, kill_switch_path=str(api.env.state / "stop"))
    refusal = sub.refusal(created.json())
    assert (refusal.reason, refusal.permanent) == (CODE, False)
    assert sub.row(created.json()["id"])["status"] == "pending"


def test_a_running_campaign_keeps_its_stop_reason(tmp_path, installed):
    world = World(tmp_path)
    _grants_to(world)
    register_module(PLUGIN)
    spec = _spec(world.env, _stage(world.env)) | {"module_id": MODULE, "module_digest": installed}
    campaign = world.campaign(spec)
    unregister_module(MODULE)
    with pytest.raises(ModulePinRefused, match=MODULE_UNAVAILABLE):
        research_modules.check_spec_module(parse_spec(spec))
    world.tick_all(campaign["id"])
    row = world.row("SELECT status, stop_reason FROM campaigns WHERE id=?", campaign["id"])
    assert (row["status"], row["stop_reason"]) == ("failed", MODULE_UNAVAILABLE)
