"""Control+executor deploys without a guardian restart, and guardian-only deploys (ADR 0297).

Fakes only: no service is touched."""

from __future__ import annotations

import json

from test_deploy_upgrade import Fakes, make_plan
from test_deploy_upgrade_lease_guard import NOW, add_lease, blocking
from test_deploy_upgrade_lease_guard import run as run_at_now

from tessera_control import deploy_upgrade
from tessera_control.deploy_upgrade_plan import load_plan


def _plan(tmp_path, services, **fields):
    plan, path, state = make_plan(tmp_path, services=services)
    document = json.loads(path.read_text()) | fields
    path.write_text(json.dumps(document))
    path.chmod(0o600)
    return load_plan(path), state


def test_readopt_lets_a_control_and_executor_deploy_run_while_a_route_executes(tmp_path):
    plan, state = _plan(tmp_path, ("control", "salad-executor"), readopt_executing_salad=True)
    add_lease(state, 600, phase="executing")
    fakes = Fakes()
    document = run_at_now(plan, fakes, execute=True)
    assert document["result"] == "ok", document["steps"]
    assert blocking(document) == []
    assert any("re-adopts" in w for w in document["warnings"])
    assert ["stop-salad-executor"] in fakes.calls
    assert not any("salad-safety" in c[0] for c in fakes.calls)


def test_without_the_opt_in_an_executing_route_still_blocks(tmp_path):
    plan, state = _plan(tmp_path, ("control", "salad-executor"))
    add_lease(state, 600, phase="executing")
    fakes = Fakes()
    document = run_at_now(plan, fakes, execute=True)
    assert blocking(document)[0].startswith("salad.executing (1 ")
    assert "readopt_executing_salad" in blocking(document)[0]
    assert fakes.calls == []


def test_readopt_is_ignored_when_the_plan_restarts_the_guardian(tmp_path):
    plan, state = _plan(
        tmp_path, ("control", "salad-executor", "salad-safety"), readopt_executing_salad=True
    )
    add_lease(state, 600, phase="executing")
    fakes = Fakes()
    document = run_at_now(plan, fakes, execute=True)
    assert "restarts the guardian" in blocking(document)[0]
    assert fakes.calls == []


def test_readopt_keeps_the_lease_lapse_gate(tmp_path):
    plan, state = _plan(tmp_path, ("control", "salad-executor"), readopt_executing_salad=True)
    add_lease(state, 60, phase="executing")
    document = run_at_now(plan, Fakes(), execute=False)
    assert [b.split(" ")[0] for b in blocking(document)] == ["salad.lease_lapse"]


def test_a_guardian_only_deploy_is_not_blocked_by_leases_it_cannot_lapse(tmp_path):
    plan, state = _plan(tmp_path, ("salad-safety",))
    add_lease(state, 60, phase="route_started")
    fakes = Fakes()
    document = run_at_now(plan, fakes, execute=True)
    assert document["result"] == "ok", document["steps"]
    assert any("only the guardian" in w for w in document["warnings"])
    assert fakes.calls == [["stop-salad-safety"], ["restart-salad-safety"]]


def test_a_guardian_only_deploy_still_refuses_an_executing_route(tmp_path):
    plan, state = _plan(tmp_path, ("salad-safety",), readopt_executing_salad=True)
    add_lease(state, 600, phase="executing")
    document = run_at_now(plan, Fakes(), execute=False)
    assert "restarts the guardian" in blocking(document)[0]


def test_an_unknown_service_name_counts_as_an_executor_stop(tmp_path):
    plan, state = _plan(tmp_path, ("salad-safety", "guardian-sidecar"))
    add_lease(state, 60)
    assert not deploy_upgrade.guardian_only(plan)
    document = run_at_now(plan, Fakes(), execute=False)
    assert blocking(document)[0].startswith("salad.lease_lapse")


def _services(plan_path, **per_name):
    """Rewrite the plan's services: ``per_name[name]`` is merged into that service."""
    document = json.loads(plan_path.read_text())
    for service in document["services"]:
        service.update(per_name.get(service["name"], {}))
    plan_path.write_text(json.dumps(document))
    return load_plan(plan_path)


def _guard(plan):
    return deploy_upgrade.lease_guard(
        plan, NOW, allow_executing_salad=False, allow_lease_lapse=False
    )


def test_readopt_refuses_a_guardian_under_an_unexpected_name(tmp_path):
    plan, state = _plan(tmp_path, ("control", "guardian"), readopt_executing_salad=True)
    add_lease(state, 600, phase="executing")
    fakes = Fakes()
    document = run_at_now(plan, fakes, execute=True)
    assert blocking(document)[0].startswith("salad.executing (1 ")
    assert not any("re-adopts" in w for w in document.get("warnings", []))
    assert fakes.calls == []
    # The same unit under a neutral name and command is still not recognised.
    plan = _services(
        tmp_path / "plan" / "plan.json",
        guardian={"restart_argv": ["restart-x"], "stop_argv": ["stop-x"]},
    )
    _snap, refused, _warnings = _guard(plan)
    assert "not recognised as non-guardian: guardian" in refused[0]


def test_readopt_refuses_an_allow_listed_name_running_the_guardian_program(tmp_path):
    _plan_obj, state = _plan(tmp_path, ("control", "salad-executor"), readopt_executing_salad=True)
    add_lease(state, 600, phase="executing")
    plan = _services(
        tmp_path / "plan" / "plan.json",
        **{"salad-executor": {"config_check": {"program": "salad-guardian"}}},
    )
    assert deploy_upgrade.restarts_guardian(plan)
    _snap, refused, _warnings = _guard(plan)
    assert "restarts the guardian" in refused[0]


def test_readopt_refuses_an_allow_listed_name_whose_command_names_the_guardian_unit(tmp_path):
    _plan_obj, state = _plan(tmp_path, ("control", "salad-executor"), readopt_executing_salad=True)
    add_lease(state, 600, phase="executing")
    plan = _services(
        tmp_path / "plan" / "plan.json",
        control={"restart_argv": ["systemctl", "restart", "tessera-salad-guardian.service"]},
    )
    _snap, refused, _warnings = _guard(plan)
    assert refused and refused[0].startswith("salad.executing")


def test_readopt_refuses_an_unknown_minor_service(tmp_path):
    plan, state = _plan(
        tmp_path, ("control", "salad-executor", "heavy"), readopt_executing_salad=True
    )
    add_lease(state, 600, phase="executing")
    _snap, refused, warnings = _guard(plan)
    assert "not recognised as non-guardian: heavy" in refused[0]
    assert not any("re-adopts" in w for w in warnings)


def test_readopt_accepts_the_real_units_with_their_programs(tmp_path):
    _plan_obj, state = _plan(tmp_path, ("control", "salad-executor"), readopt_executing_salad=True)
    add_lease(state, 600, phase="executing")
    plan = _services(
        tmp_path / "plan" / "plan.json",
        control={
            "restart_argv": ["systemctl", "start", "tessera-control.service"],
            "config_check": {"program": "serve"},
        },
        **{
            "salad-executor": {
                "restart_argv": ["systemctl", "start", "tessera-salad-executor.service"],
                "config_check": {"program": "salad-executor"},
            }
        },
    )
    _snap, refused, warnings = _guard(plan)
    assert refused == []
    assert any("re-adopts" in w for w in warnings)


def test_guardian_only_needs_the_guardian_program_too(tmp_path):
    _plan_obj, _state = _plan(tmp_path, ("salad-safety",))
    plan = _services(
        tmp_path / "plan" / "plan.json",
        **{"salad-safety": {"config_check": {"program": "salad-executor"}}},
    )
    assert not deploy_upgrade.guardian_only(plan)
