# ruff: noqa: F811
"""GPU cost exposure of an adapted Salad stage (ADR 0244, amending ADR 0141's estimate).

The arithmetic pinned here: a candidate's hold is the operator's price over the billed seconds the
guardian's per-run admission charges (the run, the upload grace and one unseen poll gap), rounded
up to a cent, so a hold equal to the estimate is admitted at that price. Also: what route window a
full-hour GPU stage needs, and that a GPU stage can list GPU country twins through an explicit
adapt request. Fakes only: no Salad call is made.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from salad_campaign_fixture import (  # noqa: F401
    SaladWorld,
    profile_data,
    salad_provider_reset,
)
from test_salad_stage_adapter import (  # noqa: F401
    adapter_section,
    cpu_world,
    near,
    request,
    spec_of,
)

from tessera_control.campaign_models import parse_spec
from tessera_control.campaign_provider_salad import register_provider_instance
from tessera_control.campaign_salad_adapter import (
    ADMISSION_EXTRA_SECONDS,
    MAX_SALAD_SECONDS,
    admission_billed_seconds,
    candidate_estimate_cents,
    expand_spec,
)
from tessera_control.remote_execution_models import (
    SALAD_PROVISIONING_ALLOWANCE_SECONDS,
    route_window_limit,
    salad_route_need_seconds,
    salad_route_window_refusal,
)
from tessera_control.salad_campaign_profiles import SaladCampaignProfile, SaladCampaignProfiles
from tessera_control.salad_workload_contract import RESERVED_UPLOAD_GRACE_SECONDS
from tessera_control.store import Conflict

HOUR = 3600
GPU = "0.30"  # an example 24 GB-class price, USD per hour
GPU_TAG = {"placement_tags": ["gpu"]}


def _guardian_required_cents(rate: str, seconds: int, frames: int = 1) -> Decimal:
    """The guardian's reserve check, from its own code: running window (workload + upload grace,
    bounded by the route deadline) plus the unseen gap, at the rate, in exact cents."""
    service = pytest.importorskip("tessera_control.salad_safety_service")

    class _Execution:
        argv_binding = "workload_v1"

    running = service.SaladSafetyService._running_window(
        _Execution, {"max_seconds": seconds}, salad_route_need_seconds(seconds)
    )
    billed = running + service.unseen_run_gap_seconds(frames)
    return Decimal(rate) * Decimal(str(billed)) * 100 / 3600


def _gpu_profile(world, name="gpu-main", rate=GPU, **over) -> dict:
    value = dict(
        name=name,
        stage_adapter=adapter_section(gpu_hour_usd=rate),
        route_max_seconds=salad_route_need_seconds(HOUR),
        max_run_cents=32,
        max_task_cents=200,
    )
    value.update(over)
    return profile_data(world.env, **value)


def _with_profiles(world, *profiles) -> SaladCampaignProfiles:
    world.profiles = SaladCampaignProfiles.model_validate(
        {"schema": "tessera.salad.campaign-profiles.v1", "profiles": list(profiles)}
    )
    register_provider_instance(world.profiles)
    return world.profiles


class _Stage:
    def __init__(self, seconds):
        self.max_duration_seconds = seconds


# -- the arithmetic ------------------------------------------------------------------------------


def test_the_admission_extra_is_the_guardians_upload_grace_and_one_frame_gap():
    service = pytest.importorskip("tessera_control.salad_safety_service")
    assert ADMISSION_EXTRA_SECONDS == RESERVED_UPLOAD_GRACE_SECONDS + service.UNSEEN_RUN_GAP_SECONDS
    assert ADMISSION_EXTRA_SECONDS == 180
    assert admission_billed_seconds(HOUR) == 3780


def test_a_full_hour_on_a_030_gpu_holds_32_cents_and_the_guardian_admits_it(tmp_path):
    world = SaladWorld(tmp_path)
    profile = SaladCampaignProfile.model_validate(_gpu_profile(world))
    # 3780 billed seconds at 0.30 USD/h is 31.5 cents, rounded up (never down) to 32.
    assert _guardian_required_cents(GPU, HOUR) == Decimal("31.5")
    assert candidate_estimate_cents(_Stage(HOUR), profile) == 32
    # The pre-ADR-0244 basis (the run alone) gave 30: a hold of 30 is refused at reserve
    # (budget_insufficient) whenever the published price is the operator's.
    assert profile.adapter_estimated_cents(HOUR) == 30 < _guardian_required_cents(GPU, HOUR)


@pytest.mark.parametrize("rate", ["0.10", "0.25", "0.30", "0.35", "0.49", "1.00", "2.5"])
@pytest.mark.parametrize("seconds", [300, 600, 1800, 3599, HOUR])
def test_the_estimate_always_covers_and_tightly_bounds_the_guardian_admission(
    tmp_path, rate, seconds
):
    world = SaladWorld(tmp_path)
    profile = SaladCampaignProfile.model_validate(_gpu_profile(world, rate=rate))
    estimate = candidate_estimate_cents(_Stage(seconds), profile)
    required = _guardian_required_cents(rate, seconds)
    assert required <= estimate < required + 1


def test_more_open_guardian_frames_charge_a_longer_gap_than_the_estimate_covers(tmp_path):
    world = SaladWorld(tmp_path)
    # 3780 s at 0.40 USD/h is exactly 42 cents: no rounding slack.
    profile = SaladCampaignProfile.model_validate(_gpu_profile(world, rate="0.40"))
    assert candidate_estimate_cents(_Stage(HOUR), profile) == 42
    # Documented limit: the estimate assumes one open frame; with two the guardian charges
    # extra pass reads, so an operator running two frames sets an explicit hold above it.
    assert _guardian_required_cents("0.40", HOUR, frames=2) > 42


def test_a_full_hour_needs_a_5100_second_route_window_and_at_most_7200_is_used():
    assert SALAD_PROVISIONING_ALLOWANCE_SECONDS == 1500
    assert salad_route_need_seconds(MAX_SALAD_SECONDS) == 5100
    assert salad_route_window_refusal(HOUR, 5099) is not None
    assert salad_route_window_refusal(HOUR, 5100) is None
    # The selection's window is min(route_max_seconds, run + 3600): never above 7200 for 1 h.
    assert route_window_limit("salad_container", HOUR) == 7200


# -- the hold through submit ---------------------------------------------------------------------


def _gpu_spec(world, **over):
    value = dict(
        GPU_TAG,
        max_duration_seconds=HOUR,
        grant_ttl_seconds=HOUR + 1200,
        alternate_providers=[request("gpu-main")],
    )
    value.update(over)
    return parse_spec(spec_of(world, **value))


def test_a_gpu_tagged_stage_adapts_to_a_gpu_profile_with_the_admission_hold(tmp_path, near):
    world = SaladWorld(tmp_path)
    near(world, 0)
    _with_profiles(world, _gpu_profile(world))
    spec = expand_spec(_gpu_spec(world, max_exposure_cents=32), world.profiles, tenant=None)
    (item,) = spec.stages[0].alternate_providers
    assert item.max_exposure_cents == 32
    assert item.provider_config["profile"] == "gpu-main"
    assert "gpu" not in item.provider_config  # True is the omitted form
    with pytest.raises(Conflict, match="below the Salad estimate 32 cents"):
        expand_spec(_gpu_spec(world, max_exposure_cents=31), world.profiles, tenant=None)


def test_a_gpu_profile_is_never_offered_to_a_stage_that_is_not_gpu_tagged(tmp_path, near):
    world = SaladWorld(tmp_path)
    near(world, 0)
    _with_profiles(world, _gpu_profile(world))
    spec = parse_spec(spec_of(world, alternate_providers=[request("gpu-main")]))
    with pytest.raises(Conflict, match="only a gpu-tagged stage"):
        expand_spec(spec, world.profiles, tenant=None)


def test_gpu_country_twins_expand_with_the_costliest_twins_hold(tmp_path, near):
    world = SaladWorld(tmp_path)
    near(world, 0)
    _with_profiles(
        world,
        _gpu_profile(world),
        _gpu_profile(world, name="gpu-twin", country="DE", rate="0.35", max_run_cents=40),
    )
    twins = request("gpu-main")
    twins["provider_config"]["adapt"]["alternate_profiles"] = ["gpu-twin"]
    spec = expand_spec(
        _gpu_spec(world, max_exposure_cents=40, alternate_providers=[twins]),
        world.profiles,
        tenant=None,
    )
    (item,) = spec.stages[0].alternate_providers
    assert item.provider_config["alternate_profiles"] == ["gpu-twin"]
    # 3780 s at 0.35 is 36.75 cents: the hold covers the costlier twin.
    assert item.max_exposure_cents == 37


def test_a_twin_of_the_other_kind_is_refused(tmp_path, near):
    world = cpu_world(tmp_path, near)
    cpu = world.profiles.profiles[0].model_dump(mode="json")
    _with_profiles(world, _gpu_profile(world), cpu)
    mixed = request("gpu-main")
    mixed["provider_config"]["adapt"]["alternate_profiles"] = ["cpu-main"]
    with pytest.raises(Conflict, match="not the same kind"):
        expand_spec(_gpu_spec(world, alternate_providers=[mixed]), world.profiles, tenant=None)


def test_a_gpu_twin_with_a_different_workload_is_refused(tmp_path, near):
    world = SaladWorld(tmp_path)
    near(world, 0)
    _with_profiles(
        world,
        _gpu_profile(world),
        _gpu_profile(world, name="gpu-twin", country="DE", watchdog_profile="c" * 64),
    )
    twins = request("gpu-main")
    twins["provider_config"]["adapt"]["alternate_profiles"] = ["gpu-twin"]
    with pytest.raises(Conflict, match="derives a different Salad workload"):
        expand_spec(_gpu_spec(world, alternate_providers=[twins]), world.profiles, tenant=None)


@pytest.mark.parametrize("twin_run_cents", [32, 31])
def test_gpu_twins_submit_and_every_listed_profile_is_checked(tmp_path, near, twin_run_cents):
    world = SaladWorld(tmp_path)
    near(world, 0)
    _with_profiles(
        world,
        _gpu_profile(world),
        _gpu_profile(world, name="gpu-twin", country="DE", max_run_cents=twin_run_cents),
    )
    twins = request("gpu-main")
    twins["provider_config"]["adapt"]["alternate_profiles"] = ["gpu-twin"]
    body = spec_of(
        world,
        **GPU_TAG,
        max_duration_seconds=HOUR,
        grant_ttl_seconds=HOUR + 1200,
        max_exposure_cents=32,
        # A move to a listed twin is a class fallback (ADR 0151): at least one is required.
        retry={"max_attempts": 1, "max_class_fallbacks": 1},
        alternate_providers=[twins],
    )
    if twin_run_cents >= 32:
        world.env.submit(spec=body)
        return
    # The twin's per-run ceiling (31) is below the 32-cent hold: submit refuses.
    with pytest.raises(Exception, match="per-run ceiling"):
        world.env.submit(spec=body)


def test_operator_fallbacks_stay_cpu_only_and_gpu_image_capabilities_work(tmp_path):
    world = SaladWorld(tmp_path)
    digest = "sha256:" + "1" * 64
    profile = SaladCampaignProfile.model_validate(
        _gpu_profile(world, image_capabilities={digest: ["pinned_fetch_manifest"]})
    )
    assert profile.image_runtime_capabilities("example/image@" + digest) == {
        "pinned_fetch_manifest"
    }
    with pytest.raises(ValueError, match="CPU-only"):
        SaladCampaignProfile.model_validate(_gpu_profile(world, fallback_profiles=["gpu-twin"]))
