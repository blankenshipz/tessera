"""v0.149.0: the Salad submit-time ``retry.infra_retries`` default is 3 where the campaign cap,
the experiment ceiling and every named profile ceiling cover it, and otherwise the v0.148.0
value 2 under exactly the v0.148.0 rules. Fakes only: no provider, no network."""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace

from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401

from tessera_control import campaign_salad_retry_default as defaults
from tessera_control import cli, delegated_launch
from tessera_control.campaign_models import (
    DEFAULT_INFRA_RETRIES,
    DEFAULT_STARTUP_RETRIES,
    RetryPolicy,
    parse_spec,
    spec_digest,
)
from tessera_control.campaign_salad_retry_default import (
    SALAD_DEFAULT_INFRA_RETRIES,
    SALAD_DEFAULT_STARTUP_RETRIES,
    SALAD_FALLBACK_INFRA_RETRIES,
    with_salad_infra_retry_default,
)

WIDE = SimpleNamespace(get=lambda _name: SimpleNamespace(max_task_cents=10_000))


def _spec(tmp_path, *, hold: int, cap: int, retry: dict | None = None):
    def stage(env):
        value = salad_stage(env, hold=hold)
        value["retry"] = retry or {"max_attempts": 1}
        return value

    world = SaladWorld(
        tmp_path, stages=lambda env: [stage(env)], spec_over={"budget_cap_cents": cap}
    )
    return world, parse_spec(world.spec)


def _infra(spec) -> int:
    return spec.stages[0].retry.infra_retries


def test_default_three_written_when_cap_ceiling_and_profile_cover_it(tmp_path):
    _, spec = _spec(tmp_path, hold=10, cap=60)  # 10 x (1 + 3 infra + 2 start-up) = 60 <= 60
    defaulted = with_salad_infra_retry_default(spec, WIDE)
    assert SALAD_DEFAULT_INFRA_RETRIES == 3
    assert _infra(defaulted) == 3
    assert defaulted.stages[0].retry.startup_retries == SALAD_DEFAULT_STARTUP_RETRIES == 2


def test_default_steps_down_to_two_when_campaign_cap_does_not_cover_three(tmp_path):
    # 10 x (1 + 3 + 2 start-up) = 60 > 55: no 3; 2 under the v0.148.0 rules (50 fits anyway).
    _, spec = _spec(tmp_path, hold=10, cap=55)
    assert _infra(with_salad_infra_retry_default(spec, WIDE)) == SALAD_FALLBACK_INFRA_RETRIES == 2


def test_default_steps_down_when_profile_task_ceiling_refuses_three(tmp_path):
    _, spec = _spec(tmp_path, hold=10, cap=500)
    # infra 3 holds 1 + 3 + 2 reallocations = 6 x 10 = 60 > 55; infra 2 holds 50.
    tight = SimpleNamespace(get=lambda _name: SimpleNamespace(max_task_cents=55))
    assert _infra(with_salad_infra_retry_default(spec, tight)) == 2


def test_default_never_below_v148_value(tmp_path, monkeypatch):
    world, _ = _spec(tmp_path, hold=10, cap=50)
    for hold in (5, 10, 15, 20, 25):
        for cap in (10, 30, 45, 50, 100, 500):
            raw = json.loads(json.dumps(world.spec))
            raw["budget_cap_cents"] = cap
            raw["stages"][0]["max_exposure_cents"] = hold
            try:
                spec = parse_spec(raw)
            except ValueError:
                continue  # not a submittable spec at all
            for ceiling in (40, 60, 100, 10_000):
                profiles = SimpleNamespace(
                    get=lambda _n, c=ceiling: SimpleNamespace(max_task_cents=c)
                )
                now = with_salad_infra_retry_default(spec, profiles)
                with monkeypatch.context() as patch:
                    patch.setattr(
                        defaults, "_DEFAULTS", (("infra_retries", 2), ("startup_retries", 2))
                    )
                    before = with_salad_infra_retry_default(spec, profiles)
                assert _infra(now) >= _infra(before), (hold, cap, ceiling)
                retry = now.stages[0].retry
                if _infra(now) == 3:
                    # 3 never raises a worst case above the campaign cap
                    assert now.stages[0].max_exposure_cents * retry.worst_case_attempts <= cap
                assert retry.startup_retries >= before.stages[0].retry.startup_retries


def test_explicit_zero_is_kept_over_cli_submit_and_launch(tmp_path, monkeypatch):
    world, _ = _spec(
        tmp_path,
        hold=10,
        cap=50,
        retry={"max_attempts": 1, "infra_retries": 0, "startup_retries": 0},
    )
    sent: list = []

    def transport(_authorization):
        def call(method, path, body, key):
            sent.append(body)
            return 500, {}

        return call

    monkeypatch.setattr(delegated_launch, "check_agent_credential", lambda _who: None)
    code = delegated_launch.launch(
        project_id="p",
        spec=world.spec,
        delegation_id="d",
        submit_authorization="a",
        approve_authorization="b",
        transport_factory=transport,
        key="k",
    )
    assert code == 1
    retry = sent[0]["spec"]["stages"][0]["retry"]
    assert retry["infra_retries"] == 0 and retry["startup_retries"] == 0
    # The CLI submit builds its body the same way (source check: the CLI needs a live identity).
    assert "request_payload(SubmitCampaign(spec=spec))" in inspect.getsource(cli.run_campaign)
    assert (
        ".model_dump"
        not in inspect.getsource(cli.run_campaign).split('action == "submit"')[1].split("elif")[0]
    )


def test_stored_spec_is_never_redefaulted_and_digest_stable(tmp_path):
    _, spec = _spec(tmp_path, hold=10, cap=60)
    stored = json.loads(json.dumps(spec.model_dump(mode="json")))  # a v0.148.0 stored spec, unset
    digest = spec_digest(parse_spec(stored))
    assert "infra_retries" not in stored["stages"][0]["retry"]
    reparsed = parse_spec(stored)
    assert _infra(reparsed) == 0 and spec_digest(reparsed) == digest
    defaulted = with_salad_infra_retry_default(spec, WIDE)
    again = parse_spec(json.loads(json.dumps(defaulted.model_dump(mode="json"))))
    assert _infra(again) == 3 and spec_digest(again) == spec_digest(defaulted)


def test_idempotent_replay_of_pre_upgrade_submit_returns_stored_spec(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_salad_retry_default_http import _submit

    from tessera_control.api import create_app

    world, _ = _spec(tmp_path, hold=10, cap=60)  # would get 3 today
    world.env.human()
    client = TestClient(create_app(world.env.state))
    with monkeypatch.context() as patch:  # submitted under the v0.148.0 default
        patch.setattr(defaults, "_DEFAULTS", (("infra_retries", 2), ("startup_retries", 2)))
        first = _submit(world, client, key="same")
    assert first.status_code == 201, first.text
    row = world.row("SELECT spec_json, spec_digest FROM campaigns WHERE id=?", first.json()["id"])
    assert json.loads(row["spec_json"])["stages"][0]["retry"]["infra_retries"] == 2
    again = _submit(world, client, key="same")
    assert again.status_code in {200, 201}, again.text
    assert again.json()["id"] == first.json()["id"]
    after = world.row("SELECT spec_json, spec_digest FROM campaigns WHERE id=?", first.json()["id"])
    assert dict(after) == dict(row)  # the stored spec and its digest are untouched


def test_model_defaults_unchanged():
    assert DEFAULT_INFRA_RETRIES == 0 and DEFAULT_STARTUP_RETRIES == 0
    policy = RetryPolicy(max_attempts=1)
    assert policy.infra_retries == 0 and policy.startup_retries == 0
    assert "infra_retries" not in policy.model_dump(mode="json")
