"""The nested wait budgets in front of a provider create are asserted (ADR 0235)."""

import subprocess
import sys

import pytest

from tessera_control import salad_presend as presend
from tessera_control.salad_presend import BudgetNestingError, check_budget_nesting
from tessera_control.salad_server import BUDGET_DEFERRALS, budget_table

# row index -> (override that breaks it, the inner name the error must carry)
BREAKS = [
    (dict(IPC_TIMEOUT_SECONDS=13), "IPC_TIMEOUT_SECONDS"),
    (
        dict(PREFLIGHT_READ_TOTAL_SECONDS=4),
        "PREFLIGHT_READ_TOTAL_SECONDS+PREFLIGHT_INTENT_WRITE_SECONDS",
    ),
    (dict(PREFLIGHT_INTENT_MAX_AGE_SECONDS=6), "PREFLIGHT_INTENT_MAX_AGE_SECONDS"),
    (
        dict(USE_TIME_RECHECK_MARGIN_SECONDS=4),
        "PREFLIGHT_READ_TOTAL_SECONDS+USE_TIME_RECHECK_MARGIN_SECONDS",
    ),
    (dict(ADMIN_LOOP_FRESH_SECONDS=3), "ADMIN_LOOP_FRESH_SECONDS"),
]


def test_the_real_table_passes_and_has_every_row():
    rows = budget_table()
    check_budget_nesting(rows)
    assert len(rows) == 6
    assert all(inner <= outer for _, inner, _, outer in rows)


@pytest.mark.parametrize(("override", "inner"), BREAKS)
def test_an_override_above_its_outer_bound_names_the_inner_constant(override, inner):
    with pytest.raises(BudgetNestingError) as raised:
        check_budget_nesting(budget_table(**override))
    assert inner in str(raised.value)
    assert issubclass(BudgetNestingError, AssertionError)


def test_equal_fits_and_a_negative_or_non_number_does_not():
    check_budget_nesting([("a", 2, "b", 2)])
    for bad in ([("a", -1, "b", 2)], [("a", "1", "b", 2)], [("a", 1, "b", None)]):
        with pytest.raises(BudgetNestingError):
            check_budget_nesting(bad)


def test_the_first_failing_row_is_the_one_named():
    rows = [("a", 1, "b", 2), ("c", 3, "d", 2), ("e", 9, "f", 1)]
    with pytest.raises(BudgetNestingError, match="c=3"):
        check_budget_nesting(rows)


def test_an_unknown_override_name_is_a_key_error():
    with pytest.raises(KeyError):
        budget_table(NOT_A_CONSTANT=1)


def test_deferrals_name_the_two_deliberately_unnested_waits():
    assert set(BUDGET_DEFERRALS.values()) == {
        presend.PREFLIGHT_STALE_AFTER_READY,
        presend.GUARDIAN_NOT_READY,
    }
    assert len(BUDGET_DEFERRALS) == 2
    assert set(BUDGET_DEFERRALS.values()) <= presend.SERVER_PRESEND


def test_an_inverted_constant_fails_the_module_at_import():
    """In a fresh interpreter (a reload here would swap classes under other tests): an inner
    wait patched above its outer bound makes ``salad_server`` refuse to import."""
    code = (
        "from tessera_control import salad_http\n"
        "salad_http.PREFLIGHT_READ_TOTAL_SECONDS = 4\n"
        "try:\n"
        "    import tessera_control.salad_server\n"
        "except AssertionError as error:\n"
        "    print(type(error).__name__, error)\n"
        "else:\n"
        "    print('imported')\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True
    ).stdout
    assert out.startswith("BudgetNestingError") and "PREFLIGHT_READ_TOTAL_SECONDS" in out
