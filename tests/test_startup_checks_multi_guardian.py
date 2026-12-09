"""deploy-check: several Salad guardians on one organization (labels, summed cap, widths)."""

from __future__ import annotations

import json
import subprocess

import pytest

from tessera_control import exit_codes, program_budget, startup_checks
from tessera_control.startup_checks import StartupCheck


def _report(program: str, **extra) -> str:
    return json.dumps(
        {
            "schema": exit_codes.CONFIG_CHECK_SCHEMA,
            "program": program,
            "status": "ok",
            "notes": [],
            **extra,
        }
    )


def _guardian(label=None, cap=None, width=2) -> str:
    return _report(
        "salad-guardian",
        widths={"max_open_billable_frames": width},
        guardian={"group_label": label, "total_cap_cents": cap},
    )


def _serve(cap=None, width=1, state=None, budget=None) -> str:
    if budget is None:
        budget = {"state": state or ("none" if cap is None else "cap"), "salad_cap_cents": cap}
    return _report(
        "serve",
        widths={"salad_max_concurrent_routes": width},
        program_budget=budget,
    )


class FakeRunner:
    def __init__(self, outputs):
        self.outputs = list(outputs)

    def __call__(self, argv, **options):
        return subprocess.CompletedProcess(argv, 0, self.outputs.pop(0), "")


def _run(serve, guardians):
    checks, outputs = [], []
    if serve is not None:
        checks.append(StartupCheck("serve", ()))
        outputs.append(serve)
    for out in guardians:
        checks.append(StartupCheck("salad-guardian", ()))
        outputs.append(out)
    findings = startup_checks.check_all(checks, runner=FakeRunner(outputs))
    return {f.check_id: f for f in findings}


def test_duplicate_labels_fail():
    found = _run(None, [_guardian("a"), _guardian("a")])
    assert found["startup.guardian_labels"].status == "fail"
    assert "a" in found["startup.guardian_labels"].summary


def test_unlabelled_pair_fails():
    found = _run(None, [_guardian(None), _guardian(None)])
    assert found["startup.guardian_labels"].status == "fail"
    assert "2" in found["startup.guardian_labels"].summary


def test_distinct_labels_ok():
    found = _run(None, [_guardian("a"), _guardian("b")])
    assert found["startup.guardian_labels"].status == "ok"


def test_single_unlabelled_guardian_unchanged():
    found = _run(None, [_guardian(None)])
    assert "startup.guardian_labels" not in found
    assert "startup.guardian_total_cap" not in found
    found = _run(_serve(None), [_guardian(None)])
    assert "startup.guardian_total_cap" not in found


def test_several_without_budget_warn():
    found = _run(_serve(None), [_guardian("a", 5), _guardian("b", 5)])
    assert found["startup.guardian_total_cap"].status == "warn"


def test_sum_within_cap_ok():
    found = _run(_serve(1000), [_guardian("a", 400), _guardian("b", 600)])
    assert found["startup.guardian_total_cap"].status == "ok"
    assert found["startup.guardian_total_cap"].detail["sum_cents"] == 1000


def test_sum_over_cap_fails():
    found = _run(_serve(1000), [_guardian("a", 400), _guardian("b", 601)])
    finding = found["startup.guardian_total_cap"]
    assert finding.status == "fail"
    assert "1001" in finding.summary and "1000" in finding.summary


def test_single_guardian_over_budget_only_warns():
    # Today's single guardian never gains a new deploy-check refusal.
    found = _run(_serve(1000), [_guardian(None, 1500)])
    assert found["startup.guardian_total_cap"].status == "warn"
    assert "startup.guardian_labels" not in found


def test_five_guardians_split_a_program_budget():
    # The documented split: a 22500-cent program budget over five guardians of 4500 each.
    pairs = [_guardian(f"pair-{x}", 4500) for x in "abcde"]
    assert found_status(_run(_serve(22500), pairs)) == ("ok", "ok")
    pairs[-1] = _guardian("pair-e", 4501)
    assert found_status(_run(_serve(22500), pairs)) == ("ok", "fail")


def found_status(found):
    return found["startup.guardian_labels"].status, found["startup.guardian_total_cap"].status


def test_unset_cap_among_several_fails_single_warns():
    found = _run(_serve(1000), [_guardian("a", 400), _guardian("b", None)])
    assert found["startup.guardian_total_cap"].status == "fail"
    found = _run(_serve(1000), [_guardian("a", None)])
    assert found["startup.guardian_total_cap"].status == "warn"


def test_bool_cap_is_not_an_int():
    found = _run(_serve(1000), [_guardian("a", True), _guardian("b", 1)])
    assert found["startup.guardian_total_cap"].status == "fail"


def _widths(executor_width, guardian_width):
    checks = [StartupCheck("serve", ())]
    outputs = [_serve(None, width=8)]
    for _ in range(5):
        checks.append(StartupCheck("salad-executor", ()))
        outputs.append(
            _report("salad-executor", widths={"max_concurrent_paid_routes": executor_width})
        )
    for i in range(5):
        checks.append(StartupCheck("salad-guardian", ()))
        outputs.append(_guardian(f"g{i}", None, width=guardian_width))
    findings = startup_checks.check_all(checks, runner=FakeRunner(outputs))
    return next(f for f in findings if f.check_id == "startup.route_width")


def test_widths_compare_by_sum():
    assert _widths(2, 2).status == "ok"
    assert _widths(2, 1).status == "fail"


def test_covering_cap_cents():
    config = program_budget.ProgramBudgetConfig.model_validate(
        {
            "schema": program_budget.PROGRAM_BUDGET_SCHEMA,
            "programs": [
                {"id": "all", "cap_cents": 900},
                {"id": "a", "cap_cents": 500, "project_ids": ["pa"]},
                {"id": "b", "cap_cents": 100, "project_ids": ["pb"]},
            ],
        }
    )
    assert program_budget.covering_cap_cents(config, None) == 100
    assert program_budget.covering_cap_cents(config, {"pa"}) == 500
    assert program_budget.covering_cap_cents(config, {"zz"}) == 900
    assert program_budget.covering_cap_cents(None, {"pa"}) is None
    only_b = program_budget.ProgramBudgetConfig.model_validate(
        {
            "schema": program_budget.PROGRAM_BUDGET_SCHEMA,
            "programs": [{"id": "b", "cap_cents": 100, "project_ids": ["pb"]}],
        }
    )
    assert program_budget.covering_cap_cents(only_b, {"pa"}) is None


# --- fail closed: no budget, a budget that could not be computed, no serve check ---------------

PAIR = [_guardian("pair-a", 400), _guardian("pair-b", 400)]


def test_several_with_an_uncovered_budget_only_warn():
    found = _run(_serve(None, state="uncovered"), PAIR)
    assert found["startup.guardian_total_cap"].status == "warn"


def test_several_fail_when_serve_could_not_compute_the_budget():
    found = _run(_serve(None, state="error"), PAIR)
    finding = found["startup.guardian_total_cap"]
    assert finding.status == "fail"
    assert finding.detail["program_budget"] == "error"
    budget = {"state": "error", "salad_cap_cents": None, "reason": "KeyError"}
    finding = _run(_serve(budget=budget), PAIR)["startup.guardian_total_cap"]
    assert finding.status == "fail"
    assert finding.detail["program_budget"] == "error: KeyError"
    assert "error: KeyError" in finding.summary


def test_several_fail_without_a_serve_check():
    found = _run(None, PAIR)
    finding = found["startup.guardian_total_cap"]
    assert finding.status == "fail"
    assert finding.detail["program_budget"] == "missing_serve_check"


@pytest.mark.parametrize(
    "budget",
    [
        "absent",  # an older serve that does not report it
        {"salad_cap_cents": 1000},  # no state
        {"state": "cap", "salad_cap_cents": None},
        {"state": "cap", "salad_cap_cents": True},
        {"state": "none", "salad_cap_cents": 1000},
        {"state": "mystery", "salad_cap_cents": None},
    ],
)
def test_several_fail_on_an_unreadable_budget_report(budget):
    serve = (
        _report("serve", widths={"salad_max_concurrent_routes": 1})
        if budget == "absent"
        else _serve(budget=budget)
    )
    finding = _run(serve, PAIR)["startup.guardian_total_cap"]
    assert finding.status == "fail"
    assert finding.detail["program_budget"] == "unreadable"


@pytest.mark.parametrize("serve", ["none", "error", "missing"])
def test_a_single_guardian_without_a_usable_budget_has_no_cap_finding(serve):
    report = None if serve == "missing" else _serve(None, state=serve)
    assert "startup.guardian_total_cap" not in _run(report, [_guardian(None, 400)])


def test_serve_reports_each_budget_case(monkeypatch):
    from tessera_control import campaign_providers, cli

    monkeypatch.setattr(program_budget, "current", lambda: None)
    assert cli._salad_program_budget() == {"state": "none", "salad_cap_cents": None}

    config = program_budget.ProgramBudgetConfig.model_validate(
        {
            "schema": program_budget.PROGRAM_BUDGET_SCHEMA,
            "programs": [{"id": "p1", "cap_cents": 22500, "project_ids": ["proj-a"]}],
        }
    )
    profiles = type("P", (), {"profiles": [type("Q", (), {"project_id": "proj-a"})()]})()
    provider = type("Provider", (), {"profiles": profiles})()
    monkeypatch.setattr(program_budget, "current", lambda: config)
    monkeypatch.setattr(campaign_providers, "get_provider", lambda _id: provider)
    assert cli._salad_program_budget() == {"state": "cap", "salad_cap_cents": 22500}

    profiles.profiles[0].project_id = "proj-b"
    assert cli._salad_program_budget() == {"state": "uncovered", "salad_cap_cents": None}

    def broken(_id):
        raise RuntimeError("profiles unreadable")

    monkeypatch.setattr(campaign_providers, "get_provider", broken)
    assert cli._salad_program_budget() == {
        "state": "error",
        "salad_cap_cents": None,
        "reason": "RuntimeError",
    }
