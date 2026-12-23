"""Rates, quote arithmetic and the cap gate."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from compute_vendor_payloads import AMPLE, limits, spec

from tessera_control import compute_vendor_money as money
from tessera_control.compute_vendor_errors import CapExceeded
from tessera_control.compute_vendor_fixture import FakeComputeVendor
from tessera_control.compute_vendor_ops import bind_launch

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SPEC = spec()
BINDING = bind_launch("fake", "attempt", 0, SPEC, now=NOW)


def quote(rate="0.40", **options):
    options = {"storage_included": True, "limits": limits()} | options
    return money.build_quote(
        spec=SPEC,
        binding=BINDING,
        offer=None,
        hourly_rate=money.parse_rate_usd(rate),
        rate_basis="fake_list_price",
        manifest=FakeComputeVendor.manifest,
        now=NOW,
        **options,
    )


def refusal(call):
    with pytest.raises(CapExceeded) as caught:
        call()
    assert caught.value.code in money.REFUSALS
    return caught.value.code


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.69", "0.69"),
        (0.69, "0.69"),
        (0.1 + 0.2, "0.30000000000000004"),
        (1e-05, "0.00001"),
        (2, "2"),
        ("1000", "1000"),
        ("1000.01", None),
        (0, None),
        ("0", None),
        (-1, None),
        ("-1", None),
        ("+1", None),
        ("1e2", None),
        (" 1", None),
        ("01", None),
        ("1.", None),
        ("", None),
        ("$1", None),
        ("\u0661", None),
        (float("nan"), None),
        (float("inf"), None),
        ("NaN", None),
        (True, None),
        (None, None),
        ([], None),
        pytest.param(10**5000, None, id="huge-int"),
    ],
)
def test_parse_rate(value, expected):
    assert money.rate_text(money.parse_rate_usd(value)) == expected


def test_a_billed_amount_may_be_zero():
    assert money.parse_amount_usd(0) == 0 and money.parse_amount_usd(-0.01) is None


def test_ceiling_arithmetic():
    assert money.cents_ceil(Decimal("0.36"), 100) == 1  # exactly one cent
    assert money.cents_ceil(Decimal("0.36"), 101) == 2
    assert money.cents_ceil(Decimal("0.40"), 0) == 0
    # 20 GB x $0.10 for a whole month is exactly $2.
    assert money.storage_cents_ceil(20, Decimal("0.1"), 730 * 3600) == 200
    assert money.storage_cents_ceil(20, Decimal("0.1"), 1) == 1
    assert money.amount_cents_ceil(Decimal("0.0001")) == 1


def test_the_seconds_bound():
    deadline = NOW + timedelta(seconds=100)
    assert money.billed_seconds_bound(NOW, deadline, 60) == 160
    assert money.billed_seconds_bound(NOW + timedelta(seconds=0.5), deadline, 60) == 160
    assert money.billed_seconds_bound(deadline + timedelta(days=1), deadline, 60) == 60


def test_quote_arithmetic():
    found = quote(
        storage_included=False,
        storage_rate_usd_per_gb_month=Decimal("0.10"),
        limits=limits(reserve_cents=25),
    )
    # 900 s to provision + 3600 s to run + 60 s to stop.
    assert found.billed_seconds_bound == 4560
    assert (found.compute_cents, found.storage_cents) == (51, 1)
    assert found.max_exposure_cents == 51 + 1 + 25
    assert found.hourly_rate_usd == "0.40"


def test_an_unknown_disk_rate_is_an_unknown_exposure():
    found = quote(storage_included=False)
    assert found.compute_cents == 51 and found.max_exposure_cents is None
    assert refusal(lambda: money.enforce_caps(found, AMPLE, limits(), SPEC, NOW)) == (
        "exposure_unknown"
    )


def test_a_decision_names_the_cap_that_binds():
    caps = money.SpendCaps(1000, 900, per_arm_cents=100, arm_committed_cents=20)
    decision = money.enforce_caps(quote(), caps, limits(), SPEC, NOW)
    assert (decision.binding_cap, decision.binding_cap_cents) == ("per_arm_cap", 80)
    assert decision.expires_at == "2026-01-01T00:02:00Z"


def test_the_first_failing_rule_wins():
    """Break everything, then repair one rule at a time in the documented order."""
    found = replace(quote(), deadline_enforcement="caller_watchdog")
    late = NOW + timedelta(seconds=121)
    long = limits(max_runtime_seconds=3599, max_hourly_rate_cents=39, max_launch_cents=50)
    caps = None
    cents = money.SpendCaps(50, 50, per_arm_cents=60, arm_committed_cents=10)

    def gate(one, caps, bounds, now):
        return refusal(lambda: money.enforce_caps(one, caps, bounds, SPEC, now))

    unknown = replace(found, hourly_rate_usd=None, max_exposure_cents=None)
    assert gate(unknown, caps, long, late) == "rate_unknown"
    assert gate(replace(found, max_exposure_cents=None), caps, long, late) == "exposure_unknown"
    assert gate(found, caps, long, late) == "quote_stale"
    assert gate(replace(found, billed_seconds_bound=0), caps, long, NOW) == "duration_unbounded"
    assert gate(found, caps, long, NOW) == "runtime_cap_exceeded"
    bounds = long.model_copy(update={"max_runtime_seconds": 3600})
    assert gate(found, caps, bounds, NOW) == "caller_watchdog_not_allowed"
    bounds = bounds.model_copy(update={"allow_caller_watchdog_deadline": True})
    assert gate(found, caps, bounds, NOW) == "cap_missing"
    assert gate(found, cents, bounds, NOW) == "hourly_rate_cap_exceeded"
    bounds = bounds.model_copy(update={"max_hourly_rate_cents": 40})
    assert gate(found, cents, bounds, NOW) == "operator_launch_cap_exceeded"
    bounds = bounds.model_copy(update={"max_launch_cents": 51})
    assert gate(found, cents, bounds, NOW) == "per_launch_cap_exceeded"
    cents = replace(cents, per_launch_cents=51)
    assert gate(found, cents, bounds, NOW) == "per_arm_cap_exceeded"
    cents = replace(cents, per_arm_cents=61)
    assert gate(found, cents, bounds, NOW) == "remaining_budget_exceeded"
    cents = replace(cents, remaining_budget_cents=51)
    assert money.enforce_caps(found, cents, bounds, SPEC, NOW).max_exposure_cents == 51


def test_the_quoted_seconds_are_held_to_the_operators_runtime():
    """A spec that asks for little does not help when the deadline is far away."""
    bounds = limits(max_runtime_seconds=3600)
    longest = 3600 + money.MAX_PROVISIONING_ALLOWANCE_SECONDS

    def gate(seconds, **options):
        found = replace(quote(), billed_seconds_bound=seconds)
        return money.enforce_caps(found, AMPLE, bounds, SPEC, NOW, **options)

    # Without a vendor's margin the largest one is assumed.
    assert gate(longest + money.MAX_STOP_MARGIN_SECONDS)
    over = longest + money.MAX_STOP_MARGIN_SECONDS + 1
    assert refusal(lambda: gate(over)) == "runtime_cap_exceeded"
    assert gate(longest + 60, stop_margin_seconds=60)
    assert refusal(lambda: gate(longest + 61, stop_margin_seconds=60)) == "runtime_cap_exceeded"


@pytest.mark.parametrize(
    "change",
    [
        {"per_launch_cents": True},
        {"per_launch_cents": 0},
        {"per_launch_cents": None},
        {"per_launch_cents": 100.0},
        {"remaining_budget_cents": -1},
        {"remaining_budget_cents": "100"},
        {"per_arm_cents": True},
        {"arm_committed_cents": -1},
        {"arm_committed_cents": None},
    ],
)
def test_a_malformed_cap_is_a_missing_cap(change):
    caps = replace(AMPLE, **change)
    assert refusal(lambda: money.enforce_caps(quote(), caps, limits(), SPEC, NOW)) == "cap_missing"


def test_a_quote_for_another_spec_or_from_the_future_is_stale():
    other = spec(command=("other",))
    assert refusal(lambda: money.enforce_caps(quote(), AMPLE, limits(), other, NOW)) == (
        "quote_stale"
    )
    early = NOW - timedelta(seconds=1)
    assert refusal(lambda: money.enforce_caps(quote(), AMPLE, limits(), SPEC, early)) == (
        "quote_stale"
    )


def test_a_decision_holds_for_one_launch_only():
    found = quote()
    decision = money.enforce_caps(found, AMPLE, limits(), SPEC, NOW)
    money.check_decision(decision, SPEC, BINDING, found, NOW)
    other = bind_launch("fake", "attempt", 1, SPEC, now=NOW)
    for changed in (
        replace(decision, token="0" * 32),
        replace(decision, quote_digest="0" * 64),
        replace(decision, vendor_id="vast"),
        replace(decision, max_exposure_cents=1),
        replace(decision, binding_cap_cents=1),
        replace(decision, expires_at="never"),
    ):
        refusal(lambda changed=changed: money.check_decision(changed, SPEC, BINDING, found, NOW))
    refusal(lambda: money.check_decision(decision, SPEC, other, found, NOW))
    # Extending the decision does not extend the quote.
    extended = replace(decision, expires_at="2099-01-01T00:00:00Z")
    late = NOW + timedelta(seconds=121)
    refusal(lambda: money.check_decision(extended, SPEC, BINDING, found, late))


@pytest.mark.parametrize("reported", [None, "x", 0, 0.41, "0.4000001", True])
def test_a_launched_rate_above_the_quote_is_refused(reported):
    assert refusal(lambda: money.verify_launched_rate(quote(), reported)) == (
        "launched_rate_above_quote"
    )


@pytest.mark.parametrize("reported", [0.4, "0.40", 0.39])
def test_a_launched_rate_within_the_quote(reported):
    money.verify_launched_rate(quote(), reported)
