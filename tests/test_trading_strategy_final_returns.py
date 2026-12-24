"""Master final returns under the panel's price entities (tessera-trading-strategy)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-strategy",
    "tessera-trading-panel",
    "tessera-trading-securitymaster",
    "tessera-trading-historicaldata",
    "tessera-connector-edgar",
    "tessera-trading",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_panel.labels import FinalReturn  # noqa: E402
from tessera_trading_securitymaster.master import Event, Lifecycle, Security  # noqa: E402
from tessera_trading_securitymaster.policy import DEFAULT_POLICY  # noqa: E402
from tessera_trading_strategy.errors import (  # noqa: E402
    EXCLUDED_LABEL_SHARE_EXCEEDED,
    INVALID_STRATEGY_SPEC,
    StrategyError,
)
from tessera_trading_strategy.identity import (  # noqa: E402
    INVALID_FINAL_RETURN,
    MISSING_LAST_TRADE_DATE,
    NEEDS_REVIEW,
    SHARED_PRICE_ENTITY,
    UNKNOWN_PRICE_ENTITY,
    FinalReturnExclusion,
    check_excluded_label_share,
    delisted_final_price,
    final_returns_from_master,
)

KNOWN = "2016-01-01T00:00:00Z"
LAST = "2015-06-30"


def _sid(number: int) -> str:
    return f"sm_{number:016x}"


def _lc(name: str) -> str:
    return f"historicaldata.net:lc:{name}"


def _lifecycle(name: str) -> Lifecycle:
    return Lifecycle(
        entity=f"historicaldata.net:{name}", symbol=name, price_entity=_lc(name), known_at=KNOWN
    )


def _security(number: int, *names: str, review: bool = False, **details) -> Security:
    """Ended when it has ``details``, else listed. The master's own classes, invented facts."""
    security = Security(_sid(number), names[0], [_lifecycle(name) for name in names])
    if details:
        facts = {"last_close": 50.0, "last_trade_date": LAST} | details
        security.events.append(Event("delisting", "2015-07-01", facts, KNOWN, (), "high", review))
    return security


def _master(*securities: Security) -> SimpleNamespace:
    """What ``final_return`` and the glue read of a ``SecurityMaster``."""
    held = {security.security_id: security for security in securities}
    return SimpleNamespace(as_of=None, securities=held, resolutions={}, get=lambda sid: held[sid])


def _run(master, *names: str, **kwargs):
    return final_returns_from_master(master, DEFAULT_POLICY, map(_lc, names), **kwargs)


FINAL = {"reason": "acquired", "final_price": 55.0}
ASSUMED = {"reason": "bankruptcy_or_for_cause"}


def test_final_and_assumed_returns_are_named_by_price_entity():
    master = _master(
        _security(1, "ZFIN", **FINAL),
        _security(2, "ASSM", **ASSUMED),
        _security(3, "LIVE"),
        _security(4, "MOVE", reason="exchange_move"),
    )
    result = _run(master, "ZFIN", "ASSM", "LIVE", "MOVE")
    assumed, final = result.returns
    assert assumed == FinalReturn(_lc("ASSM"), LAST, -0.30, "assumed_performance")
    assert (final.entity, final.last_session, final.basis) == (
        _lc("ZFIN"),
        LAST,
        "owner_final_price",
    )
    assert final.value == pytest.approx(0.10)
    # A listed name and an exchange move have no final return and are not exclusions.
    assert result.exclusions == () and result.excluded_count == 0


def test_the_last_lifecycle_names_the_entity():
    result = _run(_master(_security(1, "OLD", "NEW", **ASSUMED)), "OLD", "NEW")
    assert [item.entity for item in result.returns] == [_lc("NEW")]


def test_needs_review_is_excluded_and_counted():
    master = _master(
        # A reviewable event: the master still gives the number, and it must not be used.
        _security(1, "REVW", review=True, **FINAL),
        # No last close to compute a return on.
        _security(2, "NOCL", reason="acquired", last_close=None),
        _security(3, "GOOD", **FINAL),
    )
    result = _run(master, "REVW", "NOCL", "GOOD")
    assert [item.entity for item in result.returns] == [_lc("GOOD")]
    assert result.exclusions == (
        FinalReturnExclusion(_sid(1), _lc("REVW"), NEEDS_REVIEW, "owner_final_price"),
        FinalReturnExclusion(_sid(2), _lc("NOCL"), NEEDS_REVIEW, "no_last_close"),
    )
    assert result.exclusion_counts == {NEEDS_REVIEW: 2}


def test_the_guard_and_the_prices_reach_the_master():
    target = _security(
        1,
        "STKT",
        reason="acquired",
        consideration="stock",
        exchange_ratio=0.5,
        acquirer_security=_sid(2),
    )
    target.events.append(Event("merger", "2015-07-01", {}, KNOWN, (), "high", False))
    master = _master(target, _security(2, "ACQR"))
    [unpriced] = _run(master, "STKT").exclusions
    assert (unpriced.reason, unpriced.detail) == (NEEDS_REVIEW, "deal_stock_price_unavailable")
    [priced] = _run(master, "STKT", prices=lambda *_: 120.0).returns
    assert priced.value == pytest.approx(0.2) and priced.basis == "deal_stock"
    guard = SimpleNamespace(refusal=lambda _security: ("identity_check_missing", "no report"))
    [refused] = _run(master, "STKT", prices=lambda *_: 120.0, guard=guard).exclusions
    assert (refused.reason, refused.detail) == (NEEDS_REVIEW, "identity_check_missing")


def test_an_unknown_or_missing_price_entity_is_excluded_and_counted():
    bare = _security(2, "BARE", **FINAL)
    bare.lifecycles.clear()
    result = _run(_master(_security(1, "GONE", **FINAL), bare), "OTHER")
    assert result.returns == ()
    assert result.exclusions == (
        FinalReturnExclusion(_sid(1), _lc("GONE"), UNKNOWN_PRICE_ENTITY, _lc("GONE")),
        FinalReturnExclusion(_sid(2), None, UNKNOWN_PRICE_ENTITY, "no price entity"),
    )
    assert result.exclusion_counts == {UNKNOWN_PRICE_ENTITY: 2}


def test_an_entity_shared_by_two_securities_is_excluded():
    # Two pieces of one split vendor file; the second is still listed.
    result = _run(_master(_security(1, "SPLT", **FINAL), _security(2, "SPLT")), "SPLT")
    assert result.returns == ()
    assert result.exclusion_counts == {SHARED_PRICE_ENTITY: 1}


def test_an_unusable_value_or_day_is_excluded():
    master = _master(
        _security(1, "NANP", reason="acquired", final_price=float("nan")),
        _security(2, "NEGP", reason="acquired", final_price=-1.0),
        _security(3, "NODY", **ASSUMED, last_trade_date=None),
    )
    result = _run(master, "NANP", "NEGP", "NODY")
    assert result.returns == ()
    assert result.exclusion_counts == {INVALID_FINAL_RETURN: 2, MISSING_LAST_TRADE_DATE: 1}


def test_an_excluded_share_above_the_maximum_is_refused():
    master = _master(_security(1, "GONE", **FINAL), _security(2, "GOOD", **FINAL))
    # 1 of 50 is exactly the maximum, 1 of 49 is above it.
    at_most = _run(master, "GOOD", max_excluded_label_share=0.02, total_label_count=50)
    assert at_most.excluded_count == 1
    with pytest.raises(StrategyError) as caught:
        _run(master, "GOOD", max_excluded_label_share=0.02, total_label_count=49)
    assert caught.value.code == EXCLUDED_LABEL_SHARE_EXCEEDED
    assert "1 of 49" in caught.value.detail
    with pytest.raises(ValueError, match="go together"):
        _run(master, "GOOD", max_excluded_label_share=0.02)


def test_the_share_check_edges():
    check_excluded_label_share(0, 0, 0.0)
    with pytest.raises(StrategyError) as caught:
        check_excluded_label_share(1, 0, 1.0)
    assert caught.value.code == EXCLUDED_LABEL_SHARE_EXCEEDED
    for share in (float("nan"), -0.1, 1.1, True, None):
        with pytest.raises(StrategyError) as caught:
            check_excluded_label_share(0, 10, share)
        assert caught.value.code == INVALID_STRATEGY_SPEC
    for counts in ((-1, 10), (0, -1), (0.5, 10)):
        with pytest.raises(ValueError, match="whole number"):
            check_excluded_label_share(*counts, 0.1)


def test_the_delisted_final_price():
    assert delisted_final_price(20.0, -0.30) == pytest.approx(14.0)
    assert delisted_final_price(20.0, 0.10) == pytest.approx(22.0)
    assert delisted_final_price(20.0, 0.0) == 20.0
    assert delisted_final_price(20.0, -1.0) == 0.0
    for price, value in ((0.0, 0.1), (float("nan"), 0.1), (20.0, -1.01), (20.0, float("inf"))):
        with pytest.raises(ValueError):
            delisted_final_price(price, value)
