"""Order state machine, idempotency keys, report chain and execution modes."""

import ast
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal as D
from pathlib import Path

import pytest
from trading_execution_builders import at, broker, order

# isort: split
import tessera_trading_execution as package
from tessera_trading_execution import (
    TRANSITIONS,
    ExecutionMode,
    ExecutionRefused,
    IdempotencyConflict,
    InvalidTransition,
    LiveGate,
    OrderManager,
    OrderStatus,
    Rejection,
    report_problems,
    require_simulated_mode,
)

WHY = [Rejection("synthetic_reason", "a synthetic reason")]
S = OrderStatus


def in_state(status: OrderStatus) -> tuple[OrderManager, str]:
    manager = OrderManager()
    record, _ = manager.submit(order())
    key = record.order_id
    if status is S.REJECTED:
        manager.reject(key, at(0), WHY)
    elif status is not S.NEW:
        manager.accept(key, at(0))
        if status is S.PARTIALLY_FILLED:
            manager.fill(key, at(0), quantity=40, price=D(10), reference_price=D(10))
        elif status is S.FILLED:
            manager.fill(key, at(0), quantity=100, price=D(10), reference_price=D(10))
        elif status is S.CANCELED:
            manager.cancel(key, at(0))
        elif status is S.EXPIRED:
            manager.expire(key, at(0))
    assert manager.get(key).status is status
    return manager, key


def move(manager: OrderManager, key: str, target: OrderStatus) -> None:
    left = max(1, manager.get(key).leaves_quantity)
    if target is S.ACCEPTED:
        manager.accept(key, at(0))
    elif target is S.REJECTED:
        manager.reject(key, at(0), WHY)
    elif target is S.CANCELED:
        manager.cancel(key, at(0))
    elif target is S.EXPIRED:
        manager.expire(key, at(0))
    else:
        # From a terminal state the size does not matter: the state is checked first.
        size = left if target is S.FILLED else max(1, left - 1)
        manager.fill(key, at(0), quantity=size, price=D(10), reference_price=D(10))


@pytest.mark.parametrize("status", list(S))
@pytest.mark.parametrize("target", [s for s in S if s is not S.NEW])
def test_every_transition_is_allowed_or_refused_by_the_table(status, target):
    manager, key = in_state(status)
    before = manager.get(key), manager.reports
    if target in TRANSITIONS[status]:
        move(manager, key, target)
        assert manager.get(key).status is target
        assert len(manager.reports) == len(before[1]) + 1
    else:
        with pytest.raises(InvalidTransition):
            move(manager, key, target)
        assert (manager.get(key), manager.reports) == before
    assert report_problems(manager.reports) == []


def test_terminal_states_are_exactly_the_four_named_ones():
    assert {s for s in S if s.terminal} == {S.FILLED, S.CANCELED, S.REJECTED, S.EXPIRED}


def test_an_overfill_and_a_fill_past_the_limit_are_refused():
    manager, key = in_state(S.PARTIALLY_FILLED)
    with pytest.raises(ExecutionRefused, match="order_overfill"):
        manager.fill(key, at(0), quantity=61, price=D(10), reference_price=D(10))
    limited, _ = manager.submit(order("limited", limit_price=10))
    manager.accept(limited.order_id, at(0))
    with pytest.raises(ExecutionRefused, match="limit_price_violated"):
        manager.fill(
            limited.order_id, at(0), quantity=1, price=D("10.000001"), reference_price=D(10)
        )


@pytest.mark.parametrize(
    ("spread", "impact", "code"),
    [
        (0, 0, "fill_cost_mismatch"),
        (100, "0.000001", "fill_cost_mismatch"),
        (101, -1, "input_invalid"),
    ],
)
def test_costs_that_do_not_explain_the_price_are_refused(spread, impact, code):
    manager, key = in_state(S.ACCEPTED)
    before = manager.get(key), manager.reports
    costs = {"spread_cost": D(spread), "impact_cost": D(impact)}
    with pytest.raises(ExecutionRefused, match=code):
        manager.fill(key, at(0), quantity=100, price=D(10), reference_price=D(9), **costs)
    assert (manager.get(key), manager.reports) == before
    manager.fill(key, at(0), quantity=100, price=D(10), reference_price=D(9), spread_cost=D(100))


def test_a_report_whose_costs_do_not_explain_its_price_is_found():
    reports = list(in_state(S.FILLED)[0].reports)
    wrong = replace(reports[2], fill=replace(reports[2].fill, reference_price=D(9)))
    # Rehashed, so that only the identity gives it away.
    reports[2] = replace(wrong, report_digest=wrong.computed_digest())
    [problem] = report_problems(reports)
    assert "slippage" in problem


def test_average_price_is_weighted_by_shares():
    manager, key = in_state(S.PARTIALLY_FILLED)  # 40 at 10
    manager.fill(key, at(0), quantity=60, price=D(20), reference_price=D(20))
    assert manager.get(key).average_price == D(16)
    assert manager.get(key).leaves_quantity == 0


def test_records_are_frozen():
    manager, key = in_state(S.ACCEPTED)
    for record in (manager.get(key), manager.get(key).intent, manager.reports[0]):
        with pytest.raises(FrozenInstanceError):
            record.symbol = "SYNB"


@pytest.mark.parametrize(
    "changes",
    [
        {"quantity": 0},
        {"quantity": -5},
        {"quantity": 1.5},
        {"quantity": True},
        {"side": "borrow"},
        {"order_type": "limit"},
        {"order_type": "market", "limit_price": 10},
        {"limit_price": 0},
        {"limit_price": "0.0000001"},
        {"limit_price": "nan"},
        {"time_in_force": "forever"},
        {"submitted_at": "2030-01-02 14:30"},
        {"symbol": ""},
        {"key": " padded"},
    ],
)
def test_a_malformed_intent_is_refused(changes):
    with pytest.raises(ExecutionRefused) as error:
        order(**changes)
    assert error.value.code == "input_invalid"


def test_the_same_key_and_terms_return_the_existing_record():
    paper = broker()
    first = paper.submit(order())
    reports = paper.reports
    # A retry sent later is still the same order, and it writes nothing.
    assert paper.submit(order(submitted_at=at(0, "14:10:00"))) == first
    assert paper.reports == reports


@pytest.mark.parametrize(
    "changes", [{"quantity": 101}, {"side": "sell"}, {"limit_price": 9}, {"time_in_force": "gtc"}]
)
def test_the_same_key_with_other_terms_is_refused(changes):
    paper = broker()
    paper.submit(order())
    reports = paper.reports
    with pytest.raises(IdempotencyConflict) as error:
        paper.submit(order(**changes))
    assert error.value.rejection.code == "idempotency_conflict"
    assert paper.reports == reports


def test_a_rejected_order_keeps_its_key():
    paper = broker(limits={"max_order_notional": 1})
    first = paper.submit(order())
    assert first.status is S.REJECTED
    assert paper.submit(order()) == first


def test_sequences_count_up_by_one_and_link():
    manager, _ = in_state(S.FILLED)
    second, _ = manager.submit(order("k2"))
    manager.accept(second.order_id, at(0))
    assert [r.sequence for r in manager.reports] == [1, 2, 3, 4, 5]
    assert manager.fills[0].sequence == 3
    for earlier, later in zip(manager.reports, manager.reports[1:], strict=False):
        assert later.previous_digest == earlier.report_digest
    assert all(r.simulated for r in manager.reports)


def test_a_changed_dropped_or_reordered_report_is_found():
    reports = list(in_state(S.FILLED)[0].reports)
    assert report_problems(reports) == []
    changed = replace(reports[1], accepted_quantity=7)
    assert any("changed" in p for p in report_problems([reports[0], changed, reports[2]]))
    assert report_problems([reports[0], reports[2]])
    assert report_problems([reports[1], reports[0], reports[2]])
    # Rehashing the edited report does not hide it from the one after.
    rehashed = replace(changed, report_digest=changed.computed_digest())
    assert report_problems([reports[0], rehashed, reports[2]])


@pytest.mark.parametrize("mode", ["paper", "shadow_live", ExecutionMode.SHADOW_LIVE])
def test_simulated_modes_are_accepted(mode):
    assert require_simulated_mode(mode) == mode


@pytest.mark.parametrize(
    ("mode", "gate", "code"),
    [
        ("live", None, "live_mode_not_available"),
        (ExecutionMode.LIVE, LiveGate(), "live_mode_not_available"),
        ("live", LiveGate(registered_plugin="future"), "live_mode_not_available"),
        ("live", LiveGate(live_plugin_enabled=1), "live_mode_not_available"),
        ("live", LiveGate(live_plugin_enabled=True), "live_plugin_not_registered"),
        ("live", LiveGate(True, "future"), "live_execution_not_implemented"),
        ("real_money", LiveGate(True, "future"), "execution_mode_unknown"),
        ("LIVE", None, "execution_mode_unknown"),
        ("", None, "execution_mode_unknown"),
        (None, None, "execution_mode_unknown"),
        ([], None, "execution_mode_unknown"),
    ],
)
def test_live_and_unknown_modes_always_fail(mode, gate, code):
    with pytest.raises(ExecutionRefused) as error:
        require_simulated_mode(mode, gate)
    assert error.value.rejection.code == code
    assert error.value.rejection.requires_escalation is True


def test_no_object_can_be_built_in_live_mode():
    for build in (lambda: OrderManager("live"), lambda: broker(mode="live")):
        with pytest.raises(ExecutionRefused, match="live_mode_not_available"):
            build()


def test_the_package_imports_only_what_it_needs():
    """An allowlist, so a network, process or broker module cannot arrive unnoticed."""
    allowed = {
        *("__future__", "argparse", "bisect", "collections", "dataclasses", "datetime"),
        *("decimal", "enum", "hashlib", "importlib", "json", "os", "pathlib", "sys", "typing"),
        *("tessera_trading", "tessera_trading_book"),
        "tessera_control",  # the command line's enabled check, imported on use
    }
    found = set()
    for path in Path(package.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Import):
                found |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and not node.level:
                found.add(node.module.split(".")[0])
    assert found <= allowed
