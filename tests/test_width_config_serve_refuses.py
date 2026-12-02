"""ADR 0241: serve start refuses a control route width above the executor's reported limit."""

from __future__ import annotations

import json
import os
import types
from contextlib import nullcontext

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401

from tessera_control import (
    campaign_providers,
    cli,
    exit_codes,
    operator_config_freshness,
    program_budget,
)
from tessera_control.campaign_providers import PROVIDERS_FILE_SCHEMA
from tessera_control.campaign_salad_slots import FINDING_WIDTH_BELOW_CONTROL
from tessera_control.startup_checks import width_finding


@pytest.fixture(autouse=True)
def isolated_process_state():
    yield
    program_budget.reset()
    operator_config_freshness.clear()
    campaign_providers._CONFIGURED.clear()


@pytest.fixture
def no_bind(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("uvicorn.run must not be reached")

    monkeypatch.setattr(cli.uvicorn, "run", fail)
    monkeypatch.setattr(
        cli, "create_app", lambda *a, **k: types.SimpleNamespace(state=types.SimpleNamespace())
    )
    monkeypatch.setattr(cli.maintenance_lock, "shared", lambda state_dir: nullcontext())
    monkeypatch.setattr("tessera_control.provider_trust.record_at_start", lambda *a, **k: None)
    for name in ("TESSERA_REVIEW_DESTINATIONS", "TESSERA_REVIEW_TIERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TESSERA_CODE_REVIEW_GIT_REMOTES", raising=False)


def _providers(world: SaladWorld, tmp_path, width: int):
    path = tmp_path / "providers.json"
    path.write_text(
        json.dumps(
            {
                "schema": PROVIDERS_FILE_SCHEMA,
                "salad_max_concurrent_routes": width,
                "salad_profiles": world.profiles.model_dump(mode="json", by_alias=True),
            }
        )
    )
    os.chmod(path, 0o600)
    return path


def _report(world: SaladWorld, maximum: int) -> None:
    with world.env.store.runner_connection() as connection:
        world.env.store._event(
            connection,
            {"id": world.env.worker["id"], "org_id": world.env.owner["org_id"]},
            world.env.project["id"],
            None,
            "worker.heartbeat",
            1,
            {
                "worker_id": "w1",
                "salad_route_capacity": {
                    "max_concurrent_paid_routes": maximum,
                    "in_flight": 0,
                    "leased_pending": 0,
                    "guardian_open_frames": None,
                    "guardian_max_open_frames": None,
                    "lease_at_admission": True,
                },
            },
        )


def _serve(world: SaladWorld, path, flag=None) -> list[str]:
    args = ["serve", "--state-dir", str(world.env.state), "--port", "9"]
    return [*args, "--campaign-providers", str(path), *([flag] if flag else [])]


def test_an_executor_narrower_than_control_refuses_with_the_named_finding(
    tmp_path, no_bind, capsys
):
    world = SaladWorld(tmp_path)
    _report(world, 2)
    path = _providers(world, tmp_path, 4)
    for flag in (None, "--check-config"):
        code = cli.main(_serve(world, path, flag))
        err = capsys.readouterr().err
        assert code == exit_codes.CONFIG_REFUSED, err
        assert FINDING_WIDTH_BELOW_CONTROL in err
        assert "2" in err and "4" in err
        campaign_providers._CONFIGURED.clear()
        operator_config_freshness.clear()


def test_equal_widths_start(tmp_path, no_bind, capsys):
    world = SaladWorld(tmp_path)
    _report(world, 2)
    path = _providers(world, tmp_path, 2)
    assert cli.main(_serve(world, path, "--check-config")) == exit_codes.OK
    capsys.readouterr()


def test_no_report_keeps_the_old_start(tmp_path, no_bind, capsys):
    world = SaladWorld(tmp_path)
    path = _providers(world, tmp_path, 4)
    assert cli.main(_serve(world, path, "--check-config")) == exit_codes.OK
    capsys.readouterr()


def test_the_deploy_check_comparison_names_the_same_finding():
    finding = width_finding(
        [
            ("serve", {"widths": {"salad_max_concurrent_routes": 4}}),
            ("salad-executor", {"widths": {"max_concurrent_paid_routes": 2}}),
        ]
    )
    assert finding is not None and finding.status == "fail"
    assert finding.detail["finding"] == FINDING_WIDTH_BELOW_CONTROL
