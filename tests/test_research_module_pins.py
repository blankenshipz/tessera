"""A module pin and the as-of check are enforced on every admission path and at run time
(ADR 0192; review H-5, H-8, M-7)."""

from __future__ import annotations

import sqlite3

import pytest
import research_module_plugin
from campaign_runner_harness import World
from synthetic_module_fixture import synthetic
from test_campaign_code_receipts import _grants_to, _receipt, _spec, _stage

from tessera_control import availability
from tessera_control.availability import (
    AS_OF_REQUIRED,
    AVAILABLE_AT_REQUIRED,
    INPUT_NOT_YET_AVAILABLE,
    AvailabilityRefused,
    check_spec_availability,
)
from tessera_control.campaign_models import parse_spec
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_modules import (
    MODULE_CONFIG_DIGEST_REQUIRED,
    MODULE_DIGEST_MISMATCH,
    MODULE_UNAVAILABLE,
    ModulePinRefused,
    register_module,
    reset_modules,
    stamp_registered_config,
    unregister_module,
)
from tessera_control.store import Conflict


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


class _Pinned:
    """A module with no config and no required checks (the pin mechanics only)."""

    @staticmethod
    def manifest():
        from tessera_control.research_modules import ResearchModuleManifest

        return ResearchModuleManifest(
            module_id="tests.pinned",
            module_version="0.0.1",
            contract_version="1",
            display_name="Pinned",
        )


def _world(tmp_path):
    world = World(tmp_path)
    _grants_to(world)
    return world


def _pinned(env, digest, module_id="tests.pinned", **extra):
    return _spec(env, _stage(env)) | {
        "module_id": module_id,
        "module_digest": digest,
        **extra,
    }


# -- H-5: submit, approve and run all check the live registry ------------------------------


def test_submit_refuses_a_pin_to_a_missing_or_different_module(tmp_path):
    env = _world(tmp_path).env
    with pytest.raises(ModulePinRefused) as missing:
        env.submit(spec=_pinned(env, "a" * 64))
    assert missing.value.code == MODULE_UNAVAILABLE
    assert isinstance(missing.value, Conflict)  # 409 at the API, never a 500
    register_module(_Pinned())
    with pytest.raises(ModulePinRefused) as other:
        env.submit(spec=_pinned(env, "a" * 64))
    assert other.value.code == MODULE_DIGEST_MISMATCH


def test_approve_after_the_module_is_disabled_is_a_conflict(tmp_path):
    env = _world(tmp_path).env
    recorded = register_module(_Pinned())
    submitted = env.submit(spec=_pinned(env, recorded.digest))
    unregister_module("tests.pinned")
    with pytest.raises(ModulePinRefused) as refused:
        env.approve(submitted)
    assert refused.value.code == MODULE_UNAVAILABLE


def test_a_running_campaign_fails_when_its_module_is_disabled(tmp_path):
    world = _world(tmp_path)
    recorded = register_module(_Pinned())
    campaign = world.campaign(_pinned(world.env, recorded.digest))
    unregister_module("tests.pinned")
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "failed"
    row = world.row("SELECT stop_reason FROM campaigns WHERE id=?", campaign["id"])
    assert row["stop_reason"] == MODULE_UNAVAILABLE


def test_a_pinned_campaign_runs_and_its_receipt_names_module_and_config(tmp_path):
    world = _world(tmp_path)
    recorded = register_module(research_module_plugin)
    from tessera_control.research_module_state import validate_module_config

    _, config_digest = validate_module_config(research_module_plugin.config_model(), {})
    stamp_registered_config("tests.example", config_digest)
    spec = _pinned(
        world.env, recorded.digest, module_id="tests.example", config_digest=config_digest
    )
    campaign = world.campaign(spec)
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded"
    receipt = _receipt(world, campaign["id"])
    assert receipt["module_id"] == "tests.example"
    assert receipt["module_digest"] == recorded.digest
    assert receipt["config_digest"] == config_digest


def test_delegated_approval_keeps_the_module_reason(tmp_path):
    from test_delegated_decisions import World as DelegatedWorld

    from tessera_control.delegated_decisions import DelegationRefused

    w = DelegatedWorld(tmp_path)
    _grants_to(w)
    recorded = register_module(_Pinned())
    delegation = w.create()
    campaign = w.env.submit(spec=_pinned(w.env, recorded.digest))
    unregister_module("tests.pinned")
    with pytest.raises(DelegationRefused) as refused:
        w.approve(campaign, delegation)
    assert refused.value.reasons == [MODULE_UNAVAILABLE]


# -- M-7: a module with a config requires the spec to pin its config digest ---------------


def test_a_configured_module_requires_a_config_digest_pin(tmp_path):
    from tessera_control.research_modules import check_spec_module

    recorded = register_module(research_module_plugin)
    stamp_registered_config("tests.example", "c" * 64)
    env = _world(tmp_path).env
    bare = parse_spec(
        _spec(env, _stage(env)) | {"module_id": "tests.example", "module_digest": recorded.digest}
    )
    with pytest.raises(ModulePinRefused) as refused:
        check_spec_module(bare)
    assert refused.value.code == MODULE_CONFIG_DIGEST_REQUIRED
    pinned = parse_spec(
        _spec(env, _stage(env))
        | {
            "module_id": "tests.example",
            "module_digest": recorded.digest,
            "config_digest": "c" * 64,
        }
    )
    check_spec_module(pinned)


# -- H-8: the as-of check runs at admission ------------------------------------------------


def _snapshots(**available):
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE snapshot_files (snapshot_id, relative_path, content)")
    for snapshot_id, available_at in available.items():
        manifest = {} if available_at is None else {"available_at": available_at}
        import json

        connection.execute(
            "INSERT INTO snapshot_files VALUES (?, 'dataset-manifest.json', ?)",
            (snapshot_id, json.dumps(manifest).encode()),
        )
    return connection


def _spec_with(env, snapshot_id, **extra):
    stage = _stage(env)
    stage["inputs"][0]["snapshot_id"] = snapshot_id
    return parse_spec(_spec(env, stage) | extra)


def test_as_of_refuses_an_input_not_yet_available_and_synthetic_requires_both(tmp_path):
    env = _world(tmp_path).env
    connection = _snapshots(snap_early="2020-01-02T23:00:00Z", snap_none=None)
    early = _spec_with(env, "snap_early", as_of="2020-01-03T00:00:00Z")
    check_spec_availability(connection, early)
    late = _spec_with(env, "snap_early", as_of="2020-01-02T22:59:59Z")
    with pytest.raises(AvailabilityRefused) as refused:
        check_spec_availability(connection, late)
    assert refused.value.code == INPUT_NOT_YET_AVAILABLE
    # Without as_of and without a module that requires the check, nothing changes.
    check_spec_availability(connection, _spec_with(env, "snap_none"))
    strict = ("lookahead_reidentification",)
    with pytest.raises(AvailabilityRefused) as no_as_of:
        check_spec_availability(connection, _spec_with(env, "snap_early"), strict)
    assert no_as_of.value.code == AS_OF_REQUIRED
    unknown = _spec_with(env, "snap_none", as_of="2020-01-03T00:00:00Z")
    check_spec_availability(connection, unknown)  # unknown is allowed by default
    with pytest.raises(AvailabilityRefused) as missing:
        check_spec_availability(connection, unknown, strict)
    assert missing.value.code == AVAILABLE_AT_REQUIRED
    assert "lookahead_reidentification" in synthetic().REQUIRED_CHECKS


def test_submit_runs_the_as_of_check(tmp_path, monkeypatch):
    env = _world(tmp_path).env
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2030-01-01T00:00:00Z"
    )
    spec = _spec(env, _stage(env)) | {"as_of": "2025-01-01T00:00:00Z"}
    with pytest.raises(AvailabilityRefused) as refused:
        env.submit(spec=spec)
    assert refused.value.code == INPUT_NOT_YET_AVAILABLE
    # The same spec as of a later instant is admitted.
    submitted = env.submit(spec=spec | {"as_of": "2030-01-01T00:00:00Z"})
    assert submitted["status"] == "submitted"


def test_a_synthetic_pinned_submit_needs_as_of_and_declared_availability(tmp_path):
    from tessera_control.research_module_state import validate_module_config

    env = _world(tmp_path).env
    module = synthetic()
    recorded = register_module(module)
    # Synthetic has instance config (where its card lives), so a pin names the config too.
    with pytest.raises(ModulePinRefused) as no_config:
        env.submit(spec=_pinned(env, recorded.digest, module_id="tessera.synthetic"))
    assert no_config.value.code == MODULE_CONFIG_DIGEST_REQUIRED
    _, config_digest = validate_module_config(
        module.config_model(), {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    )
    stamp_registered_config("tessera.synthetic", config_digest)
    pin = {"module_id": "tessera.synthetic", "config_digest": config_digest}
    with pytest.raises(AvailabilityRefused) as no_as_of:
        env.submit(spec=_pinned(env, recorded.digest, **pin))
    assert no_as_of.value.code == AS_OF_REQUIRED
    # The code snapshot input is not a dataset with a declared available_at.
    with pytest.raises(AvailabilityRefused) as undeclared:
        env.submit(spec=_pinned(env, recorded.digest, as_of="2025-01-01T00:00:00Z", **pin))
    assert undeclared.value.code == AVAILABLE_AT_REQUIRED


def test_as_of_is_omitted_when_absent_and_keeps_digests():
    from test_campaign_models_v2 import _spec2, _stage2
    from test_module_hook_compat import V2_DIGEST_V080

    from tessera_control.campaign_models import spec_digest

    spec = parse_spec(_spec2(_stage2("a")))
    assert "as_of" not in spec.model_dump(mode="json")
    assert spec_digest(spec) == V2_DIGEST_V080
    with pytest.raises(ValueError):
        parse_spec(_spec2(_stage2("a"), as_of="2020-01-02"))


def test_a_standing_start_refuses_with_the_module_code(tmp_path, monkeypatch):
    from test_campaign_standing import Sched

    from tessera_control import campaign_standing

    sched = Sched(tmp_path)
    standing = sched.create()

    def refuse(text, *, providers=False):
        raise ModulePinRefused(MODULE_CONFIG_DIGEST_REQUIRED)

    monkeypatch.setattr(campaign_standing, "parse_spec_json", refuse)
    sched.tick(2)
    assert sched.starts(standing["id"]) == []
    assert MODULE_CONFIG_DIGEST_REQUIRED in sched.refusals(standing["id"])


# -- H-3 / D-2: every required check is enforced; an unverifiable one refuses ----------------


def test_required_checks_fail_closed():
    from tessera_control.research_checks import _VERIFIERS as verifiers
    from tessera_control.research_checks import (
        REQUIRED_CHECK_FAILED,
        REQUIRED_CHECK_UNKNOWN,
        REQUIRED_CHECK_UNVERIFIABLE,
        RequiredCheckRefused,
        check_required_checks,
        register_check_verifier,
    )
    from tessera_control.research_split_checks import verify_purged_walk_forward

    assert verifiers["purged_walk_forward"] is verify_purged_walk_forward
    check_required_checks(None, None, ())
    check_required_checks(None, None, ("lookahead_reidentification",))
    # Every required check now has a verifier; with no evidence at all the first one fails.
    with pytest.raises(RequiredCheckRefused) as failed:
        check_required_checks(None, None, tuple(synthetic().REQUIRED_CHECKS))
    assert failed.value.code == REQUIRED_CHECK_FAILED
    assert failed.value.check == "purged_walk_forward"
    # A known check without a verifier is still refused as unverifiable.
    saved = verifiers.pop("purged_walk_forward")
    try:
        with pytest.raises(RequiredCheckRefused) as unverifiable:
            check_required_checks(None, None, ("purged_walk_forward",))
        assert unverifiable.value.code == REQUIRED_CHECK_UNVERIFIABLE
    finally:
        register_check_verifier("purged_walk_forward", saved)
    with pytest.raises(RequiredCheckRefused) as unknown:
        check_required_checks(None, None, ("made_up_check",))
    assert unknown.value.code == REQUIRED_CHECK_UNKNOWN


def test_a_module_naming_an_unknown_required_check_is_not_registered():
    from tessera_control.research_modules import ResearchModuleManifest

    class Odd:
        @staticmethod
        def manifest():
            return ResearchModuleManifest(
                module_id="tests.oddcheck",
                module_version="1",
                contract_version="1",
                display_name="Odd",
                required_checks=["made_up_check"],
            )

    with pytest.raises(ValueError, match="unknown required check"):
        register_module(Odd())


def test_synthetic_pinned_admission_is_refused_until_every_check_is_verifiable(
    tmp_path, monkeypatch
):
    """D-2: with as-of satisfied, the remaining Synthetic checks still refuse the campaign (a
    spec without split-lock evidence fails purged_walk_forward; the admitted case is in
    test_research_split_checks)."""
    from tessera_control.research_checks import REQUIRED_CHECK_FAILED, RequiredCheckRefused
    from tessera_control.research_module_state import validate_module_config

    env = _world(tmp_path).env
    module = synthetic()
    recorded = register_module(module)
    _, config_digest = validate_module_config(
        module.config_model(), {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    )
    stamp_registered_config("tessera.synthetic", config_digest)
    monkeypatch.setattr(availability, "check_spec_availability", lambda *a, **k: None)
    from tessera_control import campaign_store

    monkeypatch.setattr(campaign_store, "check_spec_availability", lambda *a, **k: None)
    pin = {"module_id": "tessera.synthetic", "config_digest": config_digest}
    with pytest.raises(RequiredCheckRefused) as refused:
        env.submit(spec=_pinned(env, recorded.digest, as_of="2025-01-01T00:00:00Z", **pin))
    assert (refused.value.code, refused.value.check) == (
        REQUIRED_CHECK_FAILED,
        "purged_walk_forward",
    )


def test_impact_lists_a_live_pinned_campaign(tmp_path):
    """Review 2, H-8: the impact query finds campaigns by their module pin."""
    from tessera_control.research_module_state import module_campaign_impact
    from tessera_control.store import _connect

    env = _world(tmp_path).env
    recorded = register_module(_Pinned())
    submitted = env.submit(spec=_pinned(env, recorded.digest))
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        off = module_campaign_impact(connection, "tests.pinned", "disable")
        same = module_campaign_impact(
            connection, "tests.pinned", "configure", module_digest=recorded.digest
        )
        upgrade = module_campaign_impact(
            connection, "tests.pinned", "configure", module_digest="f" * 64
        )
    finally:
        connection.close()
    assert [item["campaign_id"] for item in off["campaigns"]] == [submitted["id"]]
    assert off["stops_campaigns"] == 1
    assert same["stops_campaigns"] == 0
    assert upgrade["stops_campaigns"] == 1
