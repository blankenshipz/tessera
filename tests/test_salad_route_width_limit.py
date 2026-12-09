"""The Salad route width (concurrent paid routes) accepts 1 to 64 at every place it is checked.

Fakes only: no network, no live Salad. The guardian's own open-frame limit still bounds how
many routes an executor starts, however wide the executor is configured.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from test_campaign_salad_executor import config_for
from test_salad_executor_concurrent_routes import (
    ConcurrentControl,
    GatedRunner,
    actions,
    executor_for,
    started,
)

from tessera_control.campaign_provider_salad import config_sections as salad_sections
from tessera_control.campaign_provider_salad import register_from_config as salad_register
from tessera_control.campaign_provider_worker import ProvidersFile
from tessera_control.campaign_salad_executor import ExecutorConfig
from tessera_control.campaign_salad_slots import executor_report
from tessera_control.worker_models import SALAD_ROUTE_WIDTH_MAX, SaladRouteCapacity

SCHEMA = "tessera.campaign-providers.v1"
BAD = [0, SALAD_ROUTE_WIDTH_MAX + 1, -1, True, False, "2", 2.0]


def test_the_limit_is_sixty_four():
    assert SALAD_ROUTE_WIDTH_MAX == 64


@pytest.mark.parametrize("width", [1, 32, 64])
def test_executor_config_accepts_up_to_the_limit(tmp_path, width):
    document = config_for(tmp_path).model_dump(by_alias=True)
    document["max_concurrent_paid_routes"] = width
    assert ExecutorConfig.model_validate(document).max_concurrent_paid_routes == width


@pytest.mark.parametrize("bad", BAD)
def test_executor_config_refuses_out_of_range(tmp_path, bad):
    document = config_for(tmp_path).model_dump(by_alias=True)
    document["max_concurrent_paid_routes"] = bad
    with pytest.raises(ValidationError):
        ExecutorConfig.model_validate(document)


def test_executor_default_is_unchanged(tmp_path):
    assert config_for(tmp_path).max_concurrent_paid_routes == 1


@pytest.mark.parametrize("width", [1, 64])
def test_providers_file_accepts_up_to_the_limit(width):
    document = {"schema": SCHEMA, "salad_max_concurrent_routes": width}
    assert ProvidersFile.model_validate(document).salad_max_concurrent_routes == width


def test_providers_file_default_is_unbounded():
    assert ProvidersFile.model_validate({"schema": SCHEMA}).salad_max_concurrent_routes is None


@pytest.mark.parametrize("bad", BAD)
def test_providers_file_refuses_out_of_range(bad):
    with pytest.raises(ValidationError, match="salad_max_concurrent_routes"):
        ProvidersFile.model_validate({"schema": SCHEMA, "salad_max_concurrent_routes": bad})


def test_provider_config_section_accepts_the_limit_and_refuses_beyond():
    for section in salad_sections():
        if section.validate is None:
            continue
        section.validate({"salad_max_concurrent_routes": 64})
        for bad in BAD:
            with pytest.raises(ValueError, match="from 1 to 64"):
                section.validate({"salad_max_concurrent_routes": bad})


@pytest.mark.parametrize("bad", BAD)
def test_provider_register_refuses_out_of_range(bad):
    with pytest.raises(ValueError, match="from 1 to 64"):
        salad_register({"salad_max_concurrent_routes": bad})


def _capacity(width):
    return {
        "max_concurrent_paid_routes": width,
        "in_flight": 0,
        "leased_pending": 0,
        "lease_at_admission": True,
    }


def test_capacity_report_model_bounds():
    assert SaladRouteCapacity.model_validate(_capacity(64)).max_concurrent_paid_routes == 64
    for bad in (0, 65, True):
        with pytest.raises(ValidationError):
            SaladRouteCapacity.model_validate(_capacity(bad))


class _Rows:
    def __init__(self, capacity):
        self.row = {
            "payload_json": json.dumps({"salad_route_capacity": capacity}),
            "created_at": "2026-12-07T00:00:00Z",
        }

    def one(self, sql, params=()):
        return self.row


def test_slots_reader_accepts_64_and_marks_65_invalid():
    assert executor_report(_Rows(_capacity(64)), "w")["valid"] is True
    assert executor_report(_Rows(_capacity(64)), "w")["max"] == 64
    for bad in (0, 65, True):
        assert executor_report(_Rows(_capacity(bad)), "w")["valid"] is False


def test_health_output_carries_the_default_width(tmp_path):
    default = executor_for(tmp_path, ConcurrentControl(), GatedRunner())
    assert default.health()["max_concurrent_paid_routes"] == 1


def test_health_output_carries_a_wide_setting(tmp_path):
    wide = executor_for(tmp_path, ConcurrentControl(), GatedRunner(), routes=32)
    assert wide.health()["max_concurrent_paid_routes"] == 32


def test_a_wide_executor_still_obeys_the_guardian_frame_limit(tmp_path):
    control = ConcurrentControl(limit=2)
    control.items = started((1, 2, 3, 4))
    runner = GatedRunner()
    executor = executor_for(tmp_path, control, runner, routes=32)
    log = executor.run_once()
    runner.wait_started("route_1")
    runner.wait_started("route_2")
    # The guardian reported two frames: the third and fourth wait, though 32 are allowed.
    assert set(executor._in_flight) == {"att_1", "att_2"}
    for attempt in ("att_3", "att_4"):
        assert actions(log, attempt) == [("route_deferred", "guardian_frame_limit")]
        assert ("mark_executing", attempt) not in control.calls
    runner.finish(executor, "route_1")
    runner.finish(executor, "route_2")
    executor.run_once()
