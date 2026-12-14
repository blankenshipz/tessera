"""The Salad submit-time retry defaults over HTTP (ADR 0215, ADR 0270).

``RetryPolicy`` serializes a value equal to its model default as absent, so a route that dumped
its body and let the store re-parse the dump turned an author's explicit ``startup_retries: 0``
(or ``infra_retries: 0``) into "unset" and wrote the Salad default in. These tests submit through
the real app with synthetic specs: an explicit value is kept (and the digest is that of
``parse_spec(raw)``), an unset key still gets the default.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from salad_campaign_fixture import (  # noqa: F401
    SaladWorld,
    cpu_stage,
    salad_provider_reset,
    salad_spec,
    salad_spec_v2,
    salad_stage,
    salad_stage_v2,
)

from tessera_control.api import create_app
from tessera_control.campaign_models import SALAD_RUNTIME, SubmitCampaign, parse_spec, spec_digest
from tessera_control.campaign_salad_retry_default import (
    SALAD_DEFAULT_STARTUP_RETRIES,
    SALAD_FALLBACK_INFRA_RETRIES,
    author_spec_json,
    request_payload,
)

# 14 cents x 7 holds fits the fixture profile's 100-cent per-task ceiling with both defaults.
HOLD = 14


def _world(tmp_path, retry):
    def stage(env):
        value = salad_stage(env, hold=HOLD)
        value["retry"] = dict(retry)  # exactly what the author wrote (no fixture infra 0)
        return value

    world = SaladWorld(tmp_path, stages=lambda env: [stage(env)])
    world.env.human()  # issues the synthetic human token
    return world, TestClient(create_app(world.env.state))


HUMAN = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}


def _submit(world, client, key="k1", spec=None):
    response = client.post(
        f"/projects/{world.env.project['id']}/campaigns",
        json={"spec": spec or world.spec},
        headers={**HUMAN, "Idempotency-Key": key},
    )
    return response


def _stored(world, campaign_id):
    import json

    row = world.row("SELECT spec_json, spec_digest FROM campaigns WHERE id=?", campaign_id)
    return json.loads(row["spec_json"]), row["spec_digest"]


# v0.149.0: the fixture's 50-cent campaign cap does not cover infra_retries 3, so the
# v0.148.0 value (SALAD_FALLBACK_INFRA_RETRIES) is the one written here.
@pytest.mark.parametrize(
    ("retry", "expect"),
    [
        # (a) explicit 0 for both keys: nothing defaulted, canonical form = parse_spec(raw)
        ({"max_attempts": 1, "startup_retries": 0, "infra_retries": 0}, {}),
        # (b) both unset: both Salad defaults written in (unchanged behaviour)
        (
            {"max_attempts": 1},
            {
                "infra_retries": SALAD_FALLBACK_INFRA_RETRIES,
                "startup_retries": SALAD_DEFAULT_STARTUP_RETRIES,
            },
        ),
        # (c) explicit 1 kept
        ({"max_attempts": 1, "startup_retries": 1, "infra_retries": 0}, {"startup_retries": 1}),
        # (d) explicit infra 0 kept while startup is defaulted
        (
            {"max_attempts": 1, "infra_retries": 0},
            {"startup_retries": SALAD_DEFAULT_STARTUP_RETRIES},
        ),
        # explicit startup 0 kept while infra is defaulted
        (
            {"max_attempts": 1, "startup_retries": 0},
            {"infra_retries": SALAD_FALLBACK_INFRA_RETRIES},
        ),
    ],
)
def test_submit_over_http_keeps_explicit_retries_and_defaults_unset_ones(tmp_path, retry, expect):
    world, client = _world(tmp_path, retry)
    response = _submit(world, client)
    assert response.status_code == 201, response.text
    body = response.json()
    stored, digest = _stored(world, body["id"])
    stored_retry = stored["stages"][0]["retry"]
    assert {k: stored_retry.get(k) for k in expect} == expect
    for name in {"infra_retries", "startup_retries"} - set(expect):
        assert name not in stored_retry  # explicit 0: canonical absent, never defaulted
    assert body["spec_digest"] == digest == spec_digest(parse_spec(stored))
    if not expect:
        assert digest == spec_digest(parse_spec(world.spec))


def test_validate_over_http_reports_the_submit_digest_for_an_explicit_zero(tmp_path):
    world, client = _world(tmp_path, {"max_attempts": 1, "startup_retries": 0, "infra_retries": 0})
    response = client.post(
        f"/projects/{world.env.project['id']}/campaign-specs/validate",
        json={"spec": world.spec},
        headers=HUMAN,
    )
    assert response.status_code == 200, response.text
    assert response.json()["spec_digest"] == spec_digest(parse_spec(world.spec))


def test_idempotency_replays_the_same_request_and_tells_explicit_zero_from_unset(tmp_path):
    world, client = _world(tmp_path, {"max_attempts": 1, "startup_retries": 0, "infra_retries": 0})
    first = _submit(world, client, key="same")
    again = _submit(world, client, key="same")
    assert first.status_code == 201 and again.status_code in {200, 201}
    assert again.json()["id"] == first.json()["id"]
    # The same key with the keys left unset is a different request (it means the default).
    unset = copy.deepcopy(world.spec)
    unset["stages"][0]["retry"] = {"max_attempts": 1}
    assert _submit(world, client, key="same", spec=unset).status_code == 409


def _approval_window(**extra):
    return {"not_after": (datetime.now(UTC) + timedelta(days=2)).isoformat(), **extra}


@pytest.mark.parametrize(
    ("path", "extra"),
    [
        (
            "submission-approvals",
            {"kind": "submit", "per_run_budget_cap_cents": 50},
        ),
        (
            "standing-approvals",
            {"per_start_budget_cap_cents": 50, "max_starts": 1, "max_total_budget_cents": 50},
        ),
    ],
)
@pytest.mark.parametrize("explicit", [True, False])
def test_approval_routes_keep_explicit_retries(tmp_path, path, extra, explicit):
    """(e) An explicit 0 is approved at ``parse_spec(raw)``'s digest; an unset key still binds
    the digest of the defaulted spec, which the explicit-0 digest no longer matches."""
    retry = {"max_attempts": 1, "infra_retries": 0}
    if explicit:
        retry["startup_retries"] = 0
    world, client = _world(tmp_path, retry)
    expected = spec_digest(parse_spec(world.spec))  # startup_retries absent = 0
    response = client.post(
        f"/projects/{world.env.project['id']}/{path}",
        json={"spec": world.spec, "expected_spec_digest": expected, **_approval_window(**extra)},
        headers={**HUMAN, "Idempotency-Key": f"{path}-{explicit}"},
    )
    if explicit:
        assert response.status_code == 201, response.text
    else:
        assert response.status_code == 409, response.text  # defaulted: a different digest


def test_the_dumped_payload_reparses_with_the_authors_fields_set(tmp_path):
    """The agent submit adapter and the MCP client dump through the same helpers."""
    world, _ = _world(tmp_path, {"max_attempts": 1, "startup_retries": 0})
    body = SubmitCampaign.model_validate({"spec": world.spec})
    plain = SubmitCampaign.model_validate(body.model_dump(mode="json"))
    assert "startup_retries" not in plain.spec.stages[0].retry.model_fields_set  # the bug
    kept = SubmitCampaign.model_validate(request_payload(body))
    assert "startup_retries" in kept.spec.stages[0].retry.model_fields_set
    assert kept.spec.stages[0].retry.startup_retries == 0
    assert "infra_retries" not in kept.spec.stages[0].retry.model_fields_set
    assert author_spec_json(body.spec) == request_payload(body)["spec"]
    assert spec_digest(parse_spec(author_spec_json(body.spec))) == spec_digest(body.spec)


# -- the dump helpers on their own (no app, no store) ---------------------------------------------

_DEFAULT_KEYS = ("infra_retries", "startup_retries")
_ENV = SimpleNamespace(snapshot_id="snap_1", snapshot_digest="b" * 64, worker={"id": "worker_1"})


def _v1_salad(retry):
    return salad_spec(_ENV, [{**salad_stage(_ENV), "retry": retry}])


def _v2_salad_alternate_only(retry):
    """A local-docker stage that may run on Salad only through ``alternate_providers``."""
    salad = salad_stage_v2(_ENV)
    stage = {k: v for k, v in salad.items() if k != "provider_config"}
    stage |= {"provider": "local-docker", "runtime": "docker-cpu-v1", "retry": retry}
    stage["alternate_providers"] = [
        {"provider": "salad", "runtime": SALAD_RUNTIME, "provider_config": salad["provider_config"]}
    ]
    return salad_spec_v2(_ENV, [stage])


def _v1_cpu(retry):
    return salad_spec(_ENV, [cpu_stage(_ENV, "c1", retry=retry)])


@pytest.mark.parametrize(
    ("build", "retry", "written"),
    [
        # v1 salad-gpu-v1: both explicit 0s written back
        (_v1_salad, {"max_attempts": 1, "infra_retries": 0, "startup_retries": 0}, ("both",)),
        # v2, Salad only as an alternate: the explicit startup 0 is written back
        (_v2_salad_alternate_only, {"max_attempts": 1, "startup_retries": 0}, ("startup",)),
        # not Salad: the dump is the canonical one, no key injected
        (_v1_cpu, {"max_attempts": 1, "infra_retries": 0, "startup_retries": 0}, ()),
        # Salad, keys unset: nothing injected (the default is the submit path's job)
        (_v1_salad, {"max_attempts": 1}, ()),
    ],
    ids=["v1-salad", "v2-salad-alternate", "non-salad-explicit-0", "salad-unset"],
)
def test_author_spec_json_writes_back_only_the_keys_a_salad_author_wrote(build, retry, written):
    raw = build(retry)
    spec = parse_spec(raw)
    names = {"both": ("infra_retries", "startup_retries"), "startup": ("startup_retries",)}
    expect = {name: 0 for tag in written for name in names[tag]}
    data = author_spec_json(spec)
    dumped_retry = data["stages"][0].get("retry") or {}
    assert {k: dumped_retry[k] for k in _DEFAULT_KEYS if k in dumped_retry} == expect
    if not expect:
        assert data == spec.model_dump(mode="json")  # unchanged
    body = SubmitCampaign.model_validate({"spec": raw})
    assert request_payload(body)["spec"] == data
    again = parse_spec(data)
    set_keys = again.stages[0].retry.model_fields_set & set(_DEFAULT_KEYS)
    assert set_keys == set(expect)
    assert spec_digest(again) == spec_digest(spec)  # never a different spec
