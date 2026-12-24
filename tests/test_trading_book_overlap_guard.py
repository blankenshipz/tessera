"""Graded overlap control, sector and participation trims, and the renamed name-overlap check."""

from __future__ import annotations

import dataclasses
import math
import random
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from trading_package import trading

trading()
_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-book" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import tessera_trading_book as book  # noqa: E402
from tessera_trading_book import envelope  # noqa: E402

DAY = "2026-01-05"
CONFIG = book.OverlapGuardConfig(floor=0.2, normal_level=0.6, band_factor=3.0, gross_reduction=0.4)
OPTIONAL = dataclasses.replace(CONFIG, required=False)
TIERED = dataclasses.replace(CONFIG, tiers=(book.OverlapTier(0.4, 1.5, 0.3),))
UNUSABLE = [
    None, math.nan, math.inf, -math.inf, -0.01, 1.01, 10**400, "0.9", True, [0.9], Decimal("0.9"),
]  # fmt: skip


def _multipliers(overlap, config=CONFIG):
    found = book.assess_overlap(overlap, config)
    return found.band_multiplier, found.gross_multiplier


# Overlap: grading


@pytest.mark.parametrize("overlap", [0.6, 0.75, 1, 1.0])
def test_at_or_above_the_normal_level_nothing_changes(overlap):
    found = book.assess_overlap(overlap, CONFIG)
    assert (found.status, found.overlap) == ("normal", overlap)
    assert (found.band_multiplier, found.gross_multiplier) == (1.0, 1.0)
    assert found.reasons == ("overlap_at_or_above_normal",)
    assert (found.lower_level, found.upper_level) == (0.6, None)
    target, current = {"A": 0.5, "B": 0.3}, {"A": 0.4995, "C": 0.2}
    after = book.apply_overlap_adjustment(target, current, 0.001, found)
    assert after.weights == book.apply_band(target, current, 0.001).weights
    assert (after.forced_cuts, after.untradable, after.shortfall) == ({}, (), 0.0)


@pytest.mark.parametrize(
    ("overlap", "band", "gross"), [(0.5, 1.5, 0.9), (0.4, 2.0, 0.8), (0.3, 2.5, 0.7)]
)
def test_between_the_levels_the_adjustment_is_linear(overlap, band, gross):
    found = book.assess_overlap(overlap, CONFIG)
    assert found.status == "graded"
    assert found.band_multiplier == pytest.approx(band)
    assert found.gross_multiplier == pytest.approx(gross)
    assert (found.lower_level, found.upper_level) == (0.2, 0.6)
    assert found.reasons == ("overlap_between_levels", "band_widened", "gross_reduced")


@pytest.mark.parametrize("overlap", [0.2, 0.1, 0, 0.0])
def test_at_and_below_the_floor_the_full_adjustment_applies(overlap):
    found = book.assess_overlap(overlap, CONFIG)
    assert (found.status, found.overlap) == ("below_floor", overlap)
    assert (found.band_multiplier, found.gross_multiplier) == (3.0, 0.6)
    assert found.reasons == ("overlap_at_or_below_floor", "band_widened", "gross_reduced")
    assert (found.lower_level, found.upper_level) == (None, 0.2)
    assert book.widen_band(0.001, found) == 0.001 * 3.0
    assert book.scale_targets({"A": 0.5, "B": 0.25}, found) == {"A": 0.5 * 0.6, "B": 0.25 * 0.6}
    assert not any("hold" in r or "wind_down" in r for r in found.reasons)


def test_tiers_are_points_the_adjustment_passes_through():
    assert _multipliers(0.4, TIERED) == pytest.approx((1.5, 0.7))
    assert _multipliers(0.5, TIERED) == pytest.approx((1.25, 0.85))
    assert _multipliers(0.3, TIERED) == pytest.approx((2.25, 0.65))
    assert _multipliers(0.2, TIERED) == (3.0, 0.6)
    found = book.assess_overlap(0.5, TIERED)
    assert (found.lower_level, found.upper_level) == (0.4, 0.6)


@pytest.mark.parametrize("config", [CONFIG, TIERED])
def test_the_adjustment_never_shrinks_as_overlap_falls_and_is_deterministic(config):
    grid = [step / 1000 for step in range(1000, -1, -1)]
    found = [book.assess_overlap(x, config) for x in grid]
    assert found == [book.assess_overlap(x, config) for x in grid]
    for above, below in zip(found, found[1:], strict=False):
        assert below.band_multiplier >= above.band_multiplier
        assert below.gross_multiplier <= above.gross_multiplier
        # No jump: one step of 0.001 moves neither multiplier far.
        assert below.band_multiplier - above.band_multiplier < 0.02
    assert all(1.0 <= f.band_multiplier <= 3.0 and 0.6 <= f.gross_multiplier <= 1.0 for f in found)


# Overlap: fail closed


@pytest.mark.parametrize("overlap", UNUSABLE, ids=lambda v: str(v)[:8])
def test_an_unusable_overlap_gets_the_full_floor_adjustment_when_required(overlap):
    assert CONFIG.required is True  # the default
    found = book.assess_overlap(overlap, CONFIG)
    assert (found.status, found.overlap) == ("unavailable", None)
    assert (found.band_multiplier, found.gross_multiplier) == (3.0, 0.6)
    what = "overlap_missing" if overlap is None else "overlap_invalid"
    expected = (what, "floor_adjustment_applied", "band_widened", "gross_reduced")
    assert found.reasons == expected
    assert found.upper_level == CONFIG.floor


@pytest.mark.parametrize("overlap", UNUSABLE, ids=lambda v: str(v)[:8])
def test_an_unusable_overlap_that_is_not_required_cuts_nothing_and_says_so(overlap):
    found = book.assess_overlap(overlap, OPTIONAL)
    assert (found.status, found.overlap) == ("unavailable", None)
    assert (found.band_multiplier, found.gross_multiplier) == (1.0, 1.0)
    what = "overlap_missing" if overlap is None else "overlap_invalid"
    assert found.reasons == (what, "overlap_unavailable_not_required")
    # A usable value is still graded.
    assert book.assess_overlap(0.1, OPTIONAL) == book.assess_overlap(0.1, CONFIG)


@pytest.mark.parametrize(
    "bad",
    [
        {"floor": 0.6}, {"floor": 0.7}, {"floor": -0.1}, {"floor": math.nan},
        {"normal_level": 1.1}, {"normal_level": "1"}, {"band_factor": 0.9},
        {"band_factor": math.inf}, {"gross_reduction": 1.1}, {"gross_reduction": -0.1},
        {"required": None}, {"tiers": (0.4,)},
        {"tiers": (book.OverlapTier(0.2, 2.0, 0.2),)},  # on the floor
        {"tiers": (book.OverlapTier(0.7, 2.0, 0.2),)},  # over the normal level
        {"tiers": (book.OverlapTier(0.4, 4.0, 0.2),)},  # stronger than the floor
        {"tiers": (book.OverlapTier(0.4, 2.0, 0.2), book.OverlapTier(0.4, 2.0, 0.2))},
        {"tiers": (book.OverlapTier(0.3, 1.2, 0.1), book.OverlapTier(0.4, 2.0, 0.2))},
    ],
)  # fmt: skip
def test_a_bad_overlap_config_is_refused(bad):
    with pytest.raises(ValueError):
        dataclasses.replace(CONFIG, **bad)


def test_overlap_thresholds_have_no_default_and_results_cannot_add_exposure():
    with pytest.raises(TypeError):
        book.OverlapGuardConfig()
    for band, gross in ((0.5, 1.0), (1.0, 1.1), (math.nan, 1.0), (1.0, -0.1)):
        with pytest.raises(ValueError):
            book.OverlapAdjustment(0.5, "graded", band, gross, ())


# Overlap: applying it


def test_the_band_is_clamped_and_a_band_of_zero_stays_off():
    floor = book.assess_overlap(0.0, CONFIG)
    assert book.widen_band(0.5, floor) == 1.0
    assert book.widen_band(0.0, floor) == 0.0
    with pytest.raises(ValueError):
        book.widen_band(1.5, floor)


def test_a_gross_cut_smaller_than_the_band_in_each_name_is_still_made():
    names = [f"S{i:03d}" for i in range(500)]
    held = dict.fromkeys(names, 0.002)
    floor = book.assess_overlap(None, CONFIG)
    scaled, band = book.scale_targets(held, floor), book.widen_band(0.001, floor)
    assert math.fsum(book.apply_band(scaled, held, band).weights.values()) == pytest.approx(1.0)
    result = book.apply_overlap_adjustment(held, held, 0.001, floor)
    after = result.weights
    assert math.fsum(after.values()) == pytest.approx(0.6)
    # The result says what was done, and that the band alone would not have done it.
    assert result.scaled_target == scaled and result.effective_band == band
    assert result.gross_limit == pytest.approx(0.6) and result.shortfall == 0.0
    assert result.forced_cuts == pytest.approx(dict.fromkeys(names, 0.0008))
    # Doing it again from the smaller book does not cut a second time.
    again = book.apply_overlap_adjustment(held, after, 0.001, floor)
    assert math.fsum(again.weights.values()) == pytest.approx(0.6)
    assert again.forced_cuts == {}


def _gross(weights):
    return math.fsum(weights.values())


def _random_books(rng):
    return tuple({s: rng.random() / 8 for s in "ABCDEFGH" if rng.random() < 0.9} for _ in "tc")


@pytest.mark.parametrize("seed", range(30))
def test_the_adjusted_gross_never_exceeds_the_scaled_target_and_the_drift_not_yet_removed(seed):
    rng = random.Random(seed)
    target, current = _random_books(rng)
    band, found = rng.random() * 0.05, book.assess_overlap(rng.random() * 0.6, CONFIG)
    after = book.apply_overlap_adjustment(target, current, band, found)
    drift = max(0.0, _gross(book.apply_band(target, current, band).weights) - _gross(target))
    share = (1.0 - found.gross_multiplier) / 0.4
    allowed = _gross(target) * found.gross_multiplier + (1.0 - share) * drift
    assert after.gross_limit == pytest.approx(allowed)
    assert _gross(after.weights) <= allowed + 1e-9
    assert set(after.weights) <= set(target) and after.shortfall == 0.0
    # At the floor no drift is left, so the scaled target is the limit.
    floor = book.apply_overlap_adjustment(target, current, band, book.assess_overlap(0.2, CONFIG))
    assert _gross(floor.weights) <= _gross(target) * 0.6 + 1e-9


NAMES = [f"S{i:03d}" for i in range(500)]


def test_the_applied_book_does_not_jump_at_the_normal_level():
    target, held = dict.fromkeys(NAMES, 0.0012), dict.fromkeys(NAMES, 0.002)

    def gross(overlap):
        found = book.assess_overlap(overlap, CONFIG)
        return _gross(book.apply_overlap_adjustment(target, held, 0.001, found).weights)

    # The ordinary band leaves the drift, and so does an overlap just below the normal level.
    assert gross(0.6) == gross(0.6000001) == pytest.approx(1.0)
    assert 1.0 - 1e-5 < gross(0.5999999) < 1.0
    assert gross(0.4) == pytest.approx(0.48 + 0.4 / 2)
    assert gross(0.2) == gross(None) == pytest.approx(0.36)
    path = [gross(step / 1000) for step in range(700, 100, -1)]
    assert all(0.0 <= a - b < 0.002 for a, b in zip(path, path[1:], strict=False))


LATE_CUT = dataclasses.replace(CONFIG, tiers=(book.OverlapTier(0.4, 2.5, 0.0),))
EARLY_CUT = dataclasses.replace(CONFIG, tiers=(book.OverlapTier(0.4, 1.0, 0.35),))
BAND_ONLY = dataclasses.replace(CONFIG, gross_reduction=0.0)


@pytest.mark.parametrize("config", [CONFIG, TIERED, LATE_CUT, EARLY_CUT, BAND_ONLY])
@pytest.mark.parametrize("seed", range(12))
def test_lower_overlap_never_means_more_exposure(seed, config):
    rng = random.Random(seed)
    target, current = _random_books(rng)
    band = rng.random() * 0.04
    halted = [s for s in "ABCDEFGH" if rng.random() < 0.2 * (seed % 2)]

    def applied(overlap):
        found = book.assess_overlap(overlap, config)
        return book.apply_overlap_adjustment(target, current, band, found, untradable=halted)

    normal = applied(0.6).weights
    before = normal
    for step in range(600, 190, -5):
        after = applied(step / 1000).weights
        assert _gross(after) <= _gross(before) + 1e-9
        assert all(w <= normal[s] + 1e-9 for s, w in after.items())
        before = after
    # Continuous in every name at the normal level.
    close = applied(0.6 - 1e-9).weights
    assert {s: close.get(s, 0.0) for s in normal} == pytest.approx(normal, abs=1e-7)


def test_gross_over_the_limit_comes_out_of_names_above_their_scaled_target_first():
    found = book.assess_overlap(0.55, CONFIG)
    target, current = {"A": 0.40, "U": 0.40}, {"A": 0.45, "U": 0.351}
    after = book.apply_overlap_adjustment(target, current, 0.05, found)
    assert after.scaled_target == pytest.approx({"A": 0.38, "U": 0.38})
    assert after.gross_limit == pytest.approx(0.760875)
    # U is below its scaled target, so A alone pays for the cut.
    assert after.weights["U"] == 0.351
    assert after.weights["A"] == pytest.approx(0.409875)
    assert after.suppressed_buys == ("U",)

    # Two names above share the cut by how far above they are; the one below is not sold.
    target = {"A": 0.3, "B": 0.3, "U": 0.3}
    current = {"A": 0.34, "B": 0.32, "U": 0.255}
    after = book.apply_overlap_adjustment(target, current, 0.05, found)
    assert _gross(after.weights) == pytest.approx(after.gross_limit)
    assert after.weights["U"] == 0.255
    ratio = (after.weights["A"] - 0.285) / (after.weights["B"] - 0.285)
    assert ratio == pytest.approx(0.04 / 0.02)

    # Room for a name that cannot trade: A falls to its scaled target, then both are cut alike.
    target, current = {"A": 0.3, "U": 0.3, "H": 0.1}, {"A": 0.34, "U": 0.26, "H": 0.3}
    after = book.apply_overlap_adjustment(target, current, 0.05, found, untradable=["H"])
    assert after.weights["H"] == 0.3 and after.shortfall == 0.0
    assert _gross(after.weights) == pytest.approx(after.gross_limit)
    assert after.weights["A"] / after.weights["U"] == pytest.approx(0.285 / 0.26)


@pytest.mark.parametrize("seed", range(60))
def test_no_name_is_sold_below_its_scaled_target_and_a_repeat_only_removes_drift(seed):
    rng = random.Random(seed)
    target, current = _random_books(rng)
    band, found = rng.random() * 0.05, book.assess_overlap(rng.random() * 0.6, CONFIG)
    for _ in range(4):
        after = book.apply_overlap_adjustment(target, current, band, found)
        for name, goal in after.scaled_target.items():
            assert after.weights.get(name, 0.0) >= min(current.get(name, 0.0), goal) - 1e-9
        again = book.apply_overlap_adjustment(target, after.weights, band, found)
        for name, weight in after.weights.items():
            left = again.weights.get(name, 0.0)
            assert min(weight, after.scaled_target[name]) - 1e-9 <= left <= weight + 1e-9
        current = after.weights


def test_a_band_only_config_holds_back_buys_and_leaves_sales_to_the_ordinary_band():
    floor = book.assess_overlap(0.0, BAND_ONLY)
    assert (floor.gross_multiplier, floor.reduction_share) == (1.0, 0.0)
    target = {"A": 0.3, "B": 0.3, "C": 0.3}
    current = {"A": 0.32, "B": 0.305, "C": 0.28}
    after = book.apply_overlap_adjustment(target, current, 0.01, floor)
    # A is sold as usual, B is dust as usual, and only the wider band holds back the buy of C.
    assert after.weights == {"A": 0.3, "B": 0.305, "C": 0.28}
    assert after.suppressed_buys == ("C",) and after.effective_band == pytest.approx(0.03)
    assert book.apply_band(target, current, 0.01).weights["C"] == 0.3


def test_names_that_cannot_trade_keep_their_weight_and_the_others_make_room():
    floor = book.assess_overlap(None, CONFIG)
    held = {"H": 0.5, "B": 0.5}
    after = book.apply_overlap_adjustment(held, held, 0.001, floor, untradable=["H"])
    assert after.weights == pytest.approx({"H": 0.5, "B": 0.1})
    assert after.untradable == ("H",) and after.shortfall == 0.0
    # The band alone lets B fall to its scaled target of 0.3; the rest makes room for H.
    assert after.forced_cuts == pytest.approx({"B": 0.2})

    held = {"H": 0.8, "B": 0.2}
    after = book.apply_overlap_adjustment(held, held, 0.001, floor, untradable=["H"])
    assert after.weights == {"H": 0.8}
    assert after.gross_limit == pytest.approx(0.6) and after.shortfall == pytest.approx(0.2)

    # Not sold when the target leaves it out, and not opened when it is not held.
    after = book.apply_overlap_adjustment(
        {"B": 0.5, "N": 0.5}, {"H": 0.3, "B": 0.5}, 0.001, floor, untradable=["H", "N"]
    )
    assert after.weights == pytest.approx({"H": 0.3, "B": 0.3})
    # A buy cut short to make room is not one the band held back.
    after = book.apply_overlap_adjustment(
        {"H": 0.2, "B": 0.8}, {"H": 0.4, "B": 0.1}, 0.001, floor, untradable=["H"]
    )
    assert after.weights == pytest.approx({"H": 0.4, "B": 0.2}) and after.suppressed_buys == ()
    # At the normal level too, and without borrowing.
    normal = book.assess_overlap(1.0, CONFIG)
    after = book.apply_overlap_adjustment(
        {"B": 1.0}, {"H": 0.4, "B": 0.6}, 0.001, normal, untradable=["H"]
    )
    assert after.weights == pytest.approx({"H": 0.4, "B": 0.6})
    with pytest.raises(ValueError, match="untradable"):
        book.apply_overlap_adjustment(held, held, 0.001, floor, untradable="H")


def test_a_full_gross_reduction_goes_to_cash():
    config = dataclasses.replace(CONFIG, gross_reduction=1.0)
    found = book.assess_overlap(None, config)
    assert book.apply_overlap_adjustment({"A": 0.5}, {"A": 0.5}, 0.001, found).weights == {}


# Sector and participation trims


def _trim(proposed, limits, *, positions=None, sectors=None, adv_usd=None, **prices):
    positions = proposed if positions is None else positions
    return book.apply_limit_trims(
        period=DAY,
        positions=positions,
        prices={**dict.fromkeys({*positions, *proposed}, 10.0), **prices},
        limits=limits,
        proposed=proposed,
        sectors=sectors,
        adv_usd=adv_usd,
    )


SECTOR = book.TrimLimits(max_sector_weight=0.3)
VOLUME = book.TrimLimits(max_participation=0.1, capital_usd=1e6)


def test_a_sector_over_its_cap_is_scaled_and_the_others_are_left_alone():
    weights = {"A": 0.4, "B": 0.2, "C": 0.25, "D": 0.1}
    sectors = {"A": "tech", "B": "tech", "C": "energy"}
    output = _trim(weights, SECTOR, sectors=sectors)
    assert output.weights == pytest.approx({"A": 0.2, "B": 0.1, "C": 0.25, "D": 0.1})
    assert output.weights["C"] == 0.25 and output.weights["D"] == 0.1
    assert output.capped_sectors == ("tech",) and output.unclassified == ("D",)
    assert output.unresolved == {"max_sector_weight:unclassified:D": 0.1}
    assert output.capped_names == ()
    (record,) = output.interventions
    assert isinstance(record, book.InterventionRecord)
    assert (record.period, record.reason) == (DAY, "max_sector_weight:tech")
    assert (record.pre_weights, record.post_weights) == (weights, output.weights)
    assert record.trim_amounts == pytest.approx({"A": 0.2, "B": 0.1})
    assert record.fallback_mode is None
    # The same cut as the plan's own sector limit.
    shaped, _ = book.shape_to_limits(
        weights, book.BookLimits(max_sector_weight=0.3), sectors=sectors
    )
    assert output.weights == pytest.approx(shaped)


def test_each_sector_in_breach_has_its_own_record():
    output = _trim(
        {"A": 0.5, "B": 0.5}, SECTOR, sectors={"A": "tech", "B": "energy", "Z": "unused"}
    )
    assert output.weights == {"A": 0.3, "B": 0.3}
    assert output.capped_sectors == ("energy", "tech")
    reasons = [r.reason for r in output.interventions]
    assert reasons == ["max_sector_weight:energy", "max_sector_weight:tech"]


def test_without_a_sector_mapping_every_name_is_reported_unclassified():
    output = _trim({"A": 0.6, "B": 0.4}, SECTOR)
    assert output.weights == {"A": 0.6, "B": 0.4} and output.unclassified == ("A", "B")
    assert output.interventions == ()
    assert output.unresolved == {
        "max_sector_weight:unclassified:A": 0.6,
        "max_sector_weight:unclassified:B": 0.4,
    }
    assert _trim({"A": 0.6}, book.TrimLimits()).unclassified == ()  # no cap, nothing to cover
    with pytest.raises(ValueError, match="sector of 'A'"):
        _trim({"A": 0.6}, SECTOR, sectors={"A": None})


@pytest.mark.parametrize("sectors", [None, {}, {"M": "tech"}])
def test_a_name_without_a_sector_may_not_grow_and_is_reported(sectors):
    opened = _trim({"A": 0.9}, SECTOR, positions={}, sectors=sectors)
    assert opened.weights == {} and opened.unclassified == ("A",) and opened.unresolved == {}
    (record,) = opened.interventions
    assert record.reason == "sector_unavailable" and record.trim_amounts == {"A": 0.9}

    grown = _trim({"A": 0.5, "B": 0.1}, SECTOR, positions={"A": 0.2, "B": 0.3}, sectors=sectors)
    assert grown.weights == {"A": 0.2, "B": 0.1}  # B's sale goes on
    assert [r.reason for r in grown.interventions] == ["sector_unavailable"]
    assert grown.unresolved == {
        "max_sector_weight:unclassified:A": 0.2,
        "max_sector_weight:unclassified:B": 0.1,
    }


def test_a_position_over_its_share_of_volume_is_cut_to_it():
    adv = {"A": 1e6, "B": 3e6}
    output = _trim({"A": 0.5, "B": 0.2}, VOLUME, adv_usd=adv)
    assert output.weights == pytest.approx({"A": 0.1, "B": 0.2})
    assert output.capped_names == ("A",) and output.unresolved == {}
    (record,) = output.interventions
    assert record.reason == "max_participation"
    assert record.pre_weights == {"A": 0.5, "B": 0.2} and record.post_weights == output.weights
    assert record.trim_amounts == pytest.approx({"A": 0.4})


@pytest.mark.parametrize("adv", [None, {}, {"A": 0.0, "B": 0, "C": 0.0}, {"A": None}])
def test_a_name_without_volume_may_not_grow_and_is_reported(adv):
    positions = {"A": 0.2, "B": 0.3}
    output = _trim({"A": 0.4, "B": 0.1, "C": 0.2}, VOLUME, positions=positions, adv_usd=adv)
    assert output.weights == {"A": 0.2, "B": 0.1}  # A stays, B's sale goes on, C is not opened
    assert output.adv_unavailable == ("A", "B", "C") and output.capped_names == ()
    assert [r.reason for r in output.interventions] == ["adv_unavailable"]
    assert output.unresolved == {"max_participation:A": 0.2, "max_participation:B": 0.1}


def test_invalid_volumes_and_limits_are_refused():
    for volume in (math.nan, math.inf, -1.0, "1", "", False, True, 10**400):
        with pytest.raises(ValueError, match="ADV of 'A'"):
            _trim({"A": 0.4}, VOLUME, adv_usd={"A": volume})
    for bad in (
        {"max_participation": 0.1},
        {"max_sector_weight": 1.1},
        {"max_participation": -0.1, "capital_usd": 1.0},
        {"capital_usd": 0.0},
    ):
        with pytest.raises(ValueError):
            book.TrimLimits(**bad)
    assert {f.default for f in dataclasses.fields(book.TrimLimits)} == {None}


@pytest.mark.parametrize("price", [math.nan, math.inf, -1.0, "10", True, 10**400])
def test_an_invalid_price_is_refused_as_when_marking_positions(price):
    with pytest.raises(ValueError, match="price of 'A'"):
        _trim({"A": 0.9}, book.TrimLimits(), positions={"A": 0.1}, A=price)
    with pytest.raises(ValueError, match="price of 'A'"):
        book.price_moves(["A"], {"A": 10.0}, {"A": price})


@pytest.mark.parametrize("planned", [{}, {"A": 0.1}])
def test_a_planned_sale_of_an_unpriced_name_does_not_hide_a_breach(planned):
    sectors, held = dict.fromkeys("AB", "tech"), {"A": 0.5, "B": 0.3}
    output = _trim({**planned, "B": 0.3}, SECTOR, positions=held, sectors=sectors, A=None)
    assert output.weights == planned  # B makes room; A is neither opened nor raised
    assert output.capped_sectors == ("tech",)
    assert output.unresolved == {"max_sector_weight:tech": 0.5}

    held = {"A": 0.2, "B": 0.3}
    output = _trim({**planned, "B": 0.3}, SECTOR, positions=held, sectors=sectors, A=None)
    assert output.weights == pytest.approx({**planned, "B": 0.1}) and output.unresolved == {}

    adv = {"A": 1e6, "B": 1e9}
    output = _trim({**planned, "B": 0.3}, VOLUME, positions=held, adv_usd=adv, A=None)
    assert output.unresolved == {"max_participation:A": 0.2}
    output = _trim({**planned, "B": 0.3}, SECTOR, positions=held, sectors={"B": "tech"}, A=None)
    assert output.unclassified == ("A",)
    assert output.unresolved == {"max_sector_weight:unclassified:A": 0.2}


def test_an_unpriced_name_is_not_trimmed_and_the_breach_left_is_reported():
    sectors = dict.fromkeys("AB", "tech")
    output = _trim({"A": 0.25, "B": 0.2}, SECTOR, sectors=sectors, A=None)
    assert output.weights == pytest.approx({"A": 0.25, "B": 0.05}) and output.unresolved == {}

    output = _trim({"A": 0.4, "B": 0.2}, SECTOR, sectors=sectors, A=None)
    assert output.weights == {"A": 0.4}
    # Trimmed for the cap, but still over it.
    assert output.capped_sectors == ("tech",)
    assert output.unresolved == {"max_sector_weight:tech": 0.4}

    output = _trim({"A": 0.4}, SECTOR, sectors=sectors, A=None)
    assert output.weights == {"A": 0.4} and output.interventions == ()
    assert output.capped_sectors == () and output.unresolved == {"max_sector_weight:tech": 0.4}

    output = _trim({"A": 0.4}, VOLUME, adv_usd={"A": 1e6}, A=None)
    assert output.weights == {"A": 0.4} and output.capped_names == ()
    assert output.unresolved == {"max_participation:A": 0.4}

    output = _trim({"A": 0.4}, book.TrimLimits(), positions={"A": 0.3}, A=None)
    assert output.weights == {"A": 0.3}  # not allowed to grow either
    assert [r.reason for r in output.interventions] == ["unpriced"]


def test_the_trims_run_on_what_the_guard_returns_and_chain_like_its_records():
    held = {"A": 0.6, "B": 0.3}
    prices = dict.fromkeys(held, 10.0)
    guarded, _ = book.apply_guard(
        period=DAY,
        positions=held,
        prices=prices,
        previous_prices=prices,
        limits=book.GuardLimits(max_position_weight=0.5),
        state=book.GuardState(),
    )
    trimmed = _trim(guarded.weights, SECTOR, positions=held, sectors=dict.fromkeys(held, "tech"))
    assert isinstance(trimmed, book.GuardOutput)
    first, second = guarded.interventions + trimmed.interventions
    assert first.post_weights == second.pre_weights
    # One record holds one output, so join the two to keep the guard's own cuts.
    output = book.GuardOutput(
        trimmed.period,
        trimmed.weights,
        guarded.interventions + trimmed.interventions,
        {**guarded.unresolved, **trimmed.unresolved},
    )
    sealed = book.chain_record(book.PlanVsActualRecord(DAY, None, output, (), ()), None)
    assert book.verify_chain([sealed])
    reasons = [r["reason"] for r in sealed.to_dict()["guard_output"]["interventions"]]
    assert reasons == ["max_position_weight", "max_sector_weight:tech"]


@pytest.mark.parametrize("seed", range(80))
def test_the_trims_only_cut_and_meet_every_cap_they_can(seed):
    rng = random.Random(seed)

    def some_book():
        raw = {s: rng.random() for s in "ABCDEFGH" if rng.random() < 0.8}
        total = math.fsum(raw.values()) * 1.0001 or 1.0
        return {s: w / total for s, w in raw.items()}

    held, proposed = some_book(), some_book()
    limits = book.TrimLimits(rng.random() * 0.5, rng.random() * 0.2, 1e6)
    sectors = {s: rng.choice("xy") for s in "ABCDEFGH" if rng.random() < 0.8}
    adv = {s: rng.choice([0.0, rng.random() * 5e6]) for s in "ABCDEFGH" if rng.random() < 0.9}
    prices = {s: rng.choice([None, 10.0, 12.0]) for s in "ABCDEFGH"}
    call = {"positions": held, "sectors": sectors, "adv_usd": adv, **prices}
    output = _trim(proposed, limits, **call)
    assert output == _trim(proposed, limits, **call)

    assert set(output.weights) <= set(proposed)
    assert all(w <= proposed[s] for s, w in output.weights.items())
    running = proposed
    for record in output.interventions:
        assert record.pre_weights == running
        assert record.trim_amounts and all(cut > 0.0 for cut in record.trim_amounts.values())
        running = record.post_weights
    assert running == output.weights

    for name, weight in output.weights.items():
        if prices[name] is None or not adv.get(name):
            assert weight <= held.get(name, 0.0)
        elif f"max_participation:{name}" not in output.unresolved:
            assert weight * 1e6 <= limits.max_participation * adv[name] + 1e-3
        if prices[name] is not None and adv.get(name):
            assert f"max_participation:{name}" not in output.unresolved
    for sector in "xy":
        # A held name that cannot trade counts at its current weight, whatever was proposed.
        real = {**output.weights, **{s: w for s, w in held.items() if prices[s] is None}}
        members = [s for s in real if sectors.get(s) == sector]
        total = math.fsum(real[s] for s in members)
        if total > limits.max_sector_weight + 1e-9:  # only names that cannot trade are left
            assert output.unresolved[f"max_sector_weight:{sector}"] == pytest.approx(total)
            assert all(prices[s] is None for s in members)
    stuck = {s for s in held if prices[s] is None}
    assert set(output.unclassified) == (set(proposed) | stuck) - set(sectors)
    for name in output.unclassified:
        assert output.weights.get(name, 0.0) <= held.get(name, 0.0)
        reported = f"max_sector_weight:unclassified:{name}" in output.unresolved
        assert reported is (name in output.weights or name in stuck)


# The name-overlap check


@pytest.mark.parametrize(
    "rule", [None, book.LowOverlapRule(0.5, 0.25), book.LowOverlapRule(1.0, 1.0)]
)
@pytest.mark.parametrize("targets", ["", "ABCD", "ABX", "AXY", "XYZ"])
@pytest.mark.parametrize("holdings", ["", "ABCD"])
def test_the_name_overlap_check_is_the_same_under_both_names(holdings, targets, rule):
    new = book.check_name_overlap([*holdings], [*targets], rule)
    assert new == book.check_low_overlap([*holdings], [*targets], rule)
    assert new.enabled is (rule is not None)


def test_both_names_refuse_the_same_input_and_the_exports_are_complete():
    for check in (book.check_name_overlap, book.check_low_overlap, envelope.check_low_overlap):
        with pytest.raises(ValueError, match="holdings"):
            check("ABCD", ["A"], book.LowOverlapRule(0.5, 0.25))
    assert book.__all__ == sorted(book.__all__)
    assert all(hasattr(book, name) for name in book.__all__)
