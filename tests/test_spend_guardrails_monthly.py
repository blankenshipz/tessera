"""Program monthly ceiling and the concurrent-hold guard. Fakes only: no network, no money."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from tessera_control import program_budget
from tessera_control.program_budget import ProgramBudgetConfig

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
THIS_MONTH = "2026-12-03T10:00:00.123456Z"
LAST_MONTH = "2026-11-30T23:59:59.999999Z"
FIRST_INSTANT = "2026-12-01T00:00:00Z"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    program_budget.reset()
    monkeypatch.setattr(program_budget, "_clock", lambda: NOW)
    yield
    program_budget.reset()


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")
    connection.execute(
        """CREATE TABLE campaigns (id INTEGER PRIMARY KEY, project_id TEXT, status TEXT,
        budget_cap_cents INTEGER, held_cents INTEGER, settled_cents INTEGER, updated_at TEXT)"""
    )
    yield connection
    connection.close()


def _add(db, status, cap, *, held=0, settled=0, updated=THIS_MONTH, project="p1"):
    db.execute(
        "INSERT INTO campaigns (project_id, status, budget_cap_cents, held_cents,"
        " settled_cents, updated_at) VALUES (?,?,?,?,?,?)",
        (project, status, cap, held, settled, updated),
    )


def _use(cap=100_000, monthly=None, **extra):
    program = {"id": "main", "cap_cents": cap, **extra}
    if monthly is not None:
        program["monthly_cap_cents"] = monthly
    program_budget.configure(
        ProgramBudgetConfig.model_validate(
            {"schema": program_budget.PROGRAM_BUDGET_SCHEMA, "programs": [program]}
        )
    )


def test_monthly_cap_accepts_exactly_at_the_boundary_and_refuses_one_cent_over(db):
    _add(db, "stopped", 500, settled=300)
    _add(db, "running", 400, held=100)
    _use(monthly=1000)
    # committed this month = 300 + 400
    assert program_budget.check_admission(db, "p1", 300) is None
    assert program_budget.check_admission(db, "p1", 301) == "program_monthly_budget_exhausted:main"


def test_a_terminal_campaign_from_last_month_is_not_counted(db):
    _add(db, "stopped", 900, settled=900, updated=LAST_MONTH)
    _use(monthly=1000)
    assert program_budget.check_admission(db, "p1", 1000) is None
    assert program_budget.check_admission(db, "p1", 1001) is not None


def test_a_terminal_campaign_updated_at_the_first_instant_of_the_month_counts(db):
    _add(db, "succeeded", 900, settled=900, updated=FIRST_INSTANT)
    _use(monthly=1000)
    assert program_budget.check_admission(db, "p1", 101) == "program_monthly_budget_exhausted:main"
    assert program_budget.check_admission(db, "p1", 100) is None


def test_a_running_campaign_from_last_month_still_counts_its_full_cap(db):
    _add(db, "running", 800, held=10, updated=LAST_MONTH)
    _use(monthly=1000)
    assert program_budget.check_admission(db, "p1", 200) is None
    assert program_budget.check_admission(db, "p1", 201) == "program_monthly_budget_exhausted:main"


def test_an_open_campaign_counts_what_it_spent_when_that_is_more_than_its_cap(db):
    _add(db, "running", 100, held=400, settled=100, updated=LAST_MONTH)
    _use(monthly=1000)
    assert program_budget.check_admission(db, "p1", 500) is None
    assert program_budget.check_admission(db, "p1", 501) is not None


def test_a_submitted_campaign_is_not_counted(db):
    _add(db, "submitted", 5000)
    _use(monthly=1000)
    assert program_budget.check_admission(db, "p1", 1000) is None


def test_without_a_monthly_cap_only_the_lifetime_cap_applies(db):
    _add(db, "stopped", 900, settled=900, updated=THIS_MONTH)
    _use(cap=1000)
    assert program_budget.check_admission(db, "p1", 100) is None
    assert program_budget.check_admission(db, "p1", 101) == "program_budget_exhausted:main"


def test_the_lifetime_cap_is_still_checked_first_when_a_monthly_cap_is_set(db):
    _add(db, "stopped", 900, settled=900, updated=LAST_MONTH)
    _use(cap=1000, monthly=100_000)
    assert program_budget.check_admission(db, "p1", 101) == "program_budget_exhausted:main"


def test_the_monthly_cap_only_counts_the_programs_projects(db):
    _add(db, "running", 900, project="other")
    _use(monthly=1000, project_ids=["p1"])
    assert program_budget.check_admission(db, "p1", 1000) is None
    assert program_budget.check_admission(db, "other", 5000) is None  # not covered


def test_a_broken_configuration_refuses_everything(db):
    program_budget.mark_broken()
    assert program_budget.check_admission(db, "p1", 0) == "program_budget_unavailable"


def test_the_check_writes_nothing(db):
    _add(db, "running", 100)
    _use(monthly=1000)
    before = db.total_changes
    program_budget.check_admission(db, "p1", 10)
    assert db.total_changes == before


@pytest.mark.parametrize("bad", [-1, 100_000_001, 1.5, "100", True])
def test_bad_monthly_values_are_refused(bad):
    with pytest.raises(ValidationError):
        ProgramBudgetConfig.model_validate(
            {
                "schema": program_budget.PROGRAM_BUDGET_SCHEMA,
                "programs": [{"id": "m", "cap_cents": 1, "monthly_cap_cents": bad}],
            }
        )


@pytest.mark.parametrize("good", [0, 30_000, 100_000_000])
def test_good_monthly_values_are_accepted(good):
    config = ProgramBudgetConfig.model_validate(
        {
            "schema": program_budget.PROGRAM_BUDGET_SCHEMA,
            "programs": [{"id": "m", "cap_cents": 1, "monthly_cap_cents": good}],
        }
    )
    assert config.programs[0].monthly_cap_cents == good


def test_month_start_is_a_prefix_that_sorts_before_every_instant_of_the_month():
    start = program_budget._month_start(NOW)
    assert start == "2026-12-01T00:00:00"
    assert start <= FIRST_INSTANT < THIS_MONTH
    assert LAST_MONTH < start


def test_a_second_hold_is_refused_once_the_campaign_cap_is_used_up(tmp_path):
    """Two ready stages whose holds together exceed the campaign cap: the second is refused
    (held + settled + hold > cap, summed in one reservation transaction)."""
    from campaign_runner_harness import World, stage_spec

    world = World(tmp_path)
    env = world.env
    spec = env.spec(budget_cap_cents=10)
    spec["stages"] = [
        stage_spec(env, "a1", max_exposure_cents=6),
        stage_spec(env, "b2", max_exposure_cents=6),
    ]
    campaign = world.campaign(spec)
    world.tick_all(campaign["id"])
    stages = world.stages(campaign["id"])
    assert sorted(stages.values()).count("refused_budget") == 1
    row = world.row(
        "SELECT held_cents, settled_cents, budget_cap_cents FROM campaigns WHERE id=?",
        campaign["id"],
    )
    assert row["held_cents"] + row["settled_cents"] <= row["budget_cap_cents"]
