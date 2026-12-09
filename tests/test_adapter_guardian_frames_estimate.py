# ruff: noqa: F811
"""An adapted Salad stage's hold estimate charges the configured guardian's admission gap.

The guardian charges a workload's running window plus its admission gap at reserve
(``admission_gap_seconds``: one 60 s pass gap for one frame, the pass gap for up to four, the
per-frame tick interval above four). The operator records that guardian's frame count for control
(``salad_guardian_max_open_billable_frames``, default 1) and the adapter's estimate charges the
same gap, so a hold equal to the estimate is admitted and one cent under it is not. Without the
setting every estimate is exactly what it was. Fakes only: no Salad call is made.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_salad_gpu_cost_exposure import HOUR, _gpu_profile, _gpu_spec, _Stage, _with_profiles
from test_salad_stage_adapter import near  # noqa: F401

from tessera_control.campaign_provider_salad import (
    config_sections,
    register_from_config,
    register_provider_instance,
)
from tessera_control.campaign_provider_worker import ProvidersFile
from tessera_control.campaign_providers import get_provider
from tessera_control.campaign_salad_adapter import (
    ADMISSION_EXTRA_SECONDS,
    admission_billed_seconds,
    candidate_estimate_cents,
    expand_spec,
    registered_guardian_frames,
)
from tessera_control.remote_execution_models import salad_route_need_seconds
from tessera_control.salad_campaign_profiles import SaladCampaignProfile
from tessera_control.salad_workload_contract import RESERVED_UPLOAD_GRACE_SECONDS
from tessera_control.store import Conflict
from tessera_control.worker_models import SALAD_GUARDIAN_FRAMES_MAX

service = pytest.importorskip("tessera_control.salad_safety_service")


def _required_cents(rate: str, seconds: int, frames: int) -> Decimal:
    """The guardian's own reserve arithmetic: running window (workload plus upload grace, bounded
    by the route deadline) plus its admission gap for ``frames``, at the rate, in exact cents."""

    class _Execution:
        argv_binding = "workload_v1"

    running = service.SaladSafetyService._running_window(
        _Execution, {"max_seconds": seconds}, salad_route_need_seconds(seconds)
    )
    billed = running + service.admission_gap_seconds(frames)
    return Decimal(rate) * Decimal(str(billed)) * 100 / 3600


def test_the_shared_frame_ceiling_is_the_guardians():
    assert SALAD_GUARDIAN_FRAMES_MAX == service.MAX_OPEN_BILLABLE_FRAMES_LIMIT


def test_one_frame_is_exactly_the_old_estimate(tmp_path):
    assert admission_billed_seconds(HOUR) == admission_billed_seconds(HOUR, 1) == 3780
    assert ADMISSION_EXTRA_SECONDS == 180
    profile = SaladCampaignProfile.model_validate(_gpu_profile(SaladWorld(tmp_path), rate="0.40"))
    assert candidate_estimate_cents(_Stage(HOUR), profile) == 42
    assert candidate_estimate_cents(_Stage(HOUR), profile, 1) == 42


@pytest.mark.parametrize("frames", range(1, SALAD_GUARDIAN_FRAMES_MAX + 1))
def test_billed_seconds_add_the_guardians_admission_gap(frames):
    gap = service.admission_gap_seconds(frames)
    assert admission_billed_seconds(HOUR, frames) == HOUR + RESERVED_UPLOAD_GRACE_SECONDS + gap


@pytest.mark.parametrize("frames", [0, SALAD_GUARDIAN_FRAMES_MAX + 1, True, "4", 2.0])
def test_a_frame_count_outside_the_guardians_range_is_refused(frames):
    with pytest.raises(ValueError, match="out of range"):
        admission_billed_seconds(HOUR, frames)


@pytest.mark.parametrize("frames", [2, 4, 5, 8, 16])
@pytest.mark.parametrize("rate", ["0.10", "0.30", "0.40", "0.44", "1.00"])
@pytest.mark.parametrize("seconds", [300, 1800, HOUR])
def test_a_hold_equal_to_the_estimate_is_admitted_and_a_cent_under_is_not(
    tmp_path, frames, rate, seconds
):
    profile = SaladCampaignProfile.model_validate(_gpu_profile(SaladWorld(tmp_path), rate=rate))
    estimate = candidate_estimate_cents(_Stage(seconds), profile, frames)
    required = _required_cents(rate, seconds, frames)
    # The guardian refuses when required > hold: the estimate passes, one cent less does not.
    assert required <= estimate
    assert required > estimate - 1


def test_the_old_one_frame_estimate_is_refused_above_four_frames(tmp_path):
    profile = SaladCampaignProfile.model_validate(_gpu_profile(SaladWorld(tmp_path), rate="0.40"))
    old = candidate_estimate_cents(_Stage(HOUR), profile, 1)
    assert _required_cents("0.40", HOUR, 8) > old
    assert candidate_estimate_cents(_Stage(HOUR), profile, 8) >= _required_cents("0.40", HOUR, 8)


def test_expansion_uses_the_recorded_guardian_frames(tmp_path, near):
    world = SaladWorld(tmp_path)
    near(world, 0)
    profiles = _with_profiles(world, _gpu_profile(world, rate="0.40", max_run_cents=100))
    register_provider_instance(profiles, guardian_frames=8)
    assert registered_guardian_frames() == 8
    profile = profiles.profiles[0]
    estimate = candidate_estimate_cents(_Stage(HOUR), profile)
    assert estimate == candidate_estimate_cents(_Stage(HOUR), profile, 8) > 42
    spec = expand_spec(_gpu_spec(world, max_exposure_cents=estimate), profiles, tenant=None)
    (item,) = spec.stages[0].alternate_providers
    assert item.max_exposure_cents == estimate
    with pytest.raises(Conflict, match=f"below the Salad estimate {estimate} cents"):
        expand_spec(_gpu_spec(world, max_exposure_cents=estimate - 1), profiles, tenant=None)
    # An explicit count overrides the registered one (one frame: the old 42 cents).
    one = expand_spec(
        _gpu_spec(world, max_exposure_cents=42), profiles, tenant=None, guardian_frames=1
    )
    assert one.stages[0].alternate_providers[0].max_exposure_cents == 42


def test_the_operator_setting_is_read_and_validated():
    register_from_config({"salad_guardian_max_open_billable_frames": 16})
    assert get_provider("salad").guardian_frames == 16
    register_from_config({})
    assert get_provider("salad").guardian_frames == 1
    register_from_config({"salad_guardian_max_open_billable_frames": None})
    assert get_provider("salad").guardian_frames == 1
    (section,) = config_sections()
    for bad in (0, 17, True, "4", 4.0):
        with pytest.raises(ValueError, match="from 1 to 16"):
            register_from_config({"salad_guardian_max_open_billable_frames": bad})
        with pytest.raises(ValueError, match="from 1 to 16"):
            section.validate({"salad_guardian_max_open_billable_frames": bad})
    section.validate({"salad_guardian_max_open_billable_frames": 5})


def test_the_providers_file_accepts_the_setting():
    base = {"schema": "tessera.campaign-providers.v1"}
    assert ProvidersFile.model_validate(base).salad_guardian_max_open_billable_frames is None
    parsed = ProvidersFile.model_validate(base | {"salad_guardian_max_open_billable_frames": 16})
    assert parsed.salad_guardian_max_open_billable_frames == 16
    for bad in (0, 17, True):
        with pytest.raises(ValueError):
            ProvidersFile.model_validate(base | {"salad_guardian_max_open_billable_frames": bad})
