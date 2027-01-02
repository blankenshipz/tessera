"""Trading panel: the universe's security-type filter, its audit counts and its weighting."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-panel",
    "tessera-trading-historicaldata",
    "tessera-trading-securitymaster",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_panel import (  # noqa: E402
    SECURITY_TYPES,
    Panel,
    PanelRefused,
    PitRow,
    SessionStamp,
    Universe,
    UniverseRule,
    build_batch,
    build_universes,
    check_future_events,
    normalize_security_type,
    synthesize,
    universe_at,
)
from tessera_trading_panel import cli as panel_cli  # noqa: E402
from tessera_trading_panel.synth import SynthSpec  # noqa: E402
from tessera_trading_securitymaster.master import SecurityMaster  # noqa: E402

DAYS = tuple(f"2026-01-{day:02d}" for day in (5, 6, 7, 8, 9, 12))
# Entity -> (vendor type, dollar volume). The funds are the most heavily traded, as in life.
NAMES = {
    "SPYX": ("ETF", 1000),
    "AAA": ("CS", 400),
    "NOTE": ("ETN", 300),
    "BBB": ("Common Stock", 200),
    "FORN": ("ADRC", 150),
    "FUND": ("CEF", 120),
    "PREF": ("PFD", 110),
    "WARR": ("WARRANT", 109),
    "UNIT": ("UNIT", 108),
    "RGHT": ("RIGHT", 107),
    "MUTU": ("mutual fund", 106),
    "MYST": ("equity", 105),
    "GONE": (None, 104),
    "CCC": ("CS", 100),
}
TYPES = {name: kind for name, (kind, _) in NAMES.items() if kind is not None}
RULE = UniverseRule(size=5, window=2, min_observations=1, lookback=3)
REMOVED = {
    "adr": 1,
    "closed_end_fund": 1,
    "etf": 1,
    "etn": 1,
    "mutual_fund": 1,
    "preferred": 1,
    "right": 1,
    "unit": 1,
    "unknown": 2,
    "warrant": 1,
}


def _panel(**changes) -> Panel:
    rows = [
        PitRow(name, field, f"{day}T00:00:00Z", f"{day}T22:00:00Z", value, "1d")
        for name, (_, volume) in NAMES.items()
        for day in DAYS
        for field, value in (("close", 1.0), ("volume.provisional", volume), ("volume", volume))
    ]
    stamps = tuple(SessionStamp(day, f"{day}T23:00:00Z") for day in DAYS)
    options = {"as_of": f"{DAYS[-1]}T23:00:00Z", "replay_policy": "provisional_all", "sources": ()}
    return Panel(stamps=stamps, rows=tuple(rows), **{**options, **changes})


def _at(rule=RULE, types=TYPES) -> Universe:
    return universe_at(_panel(security_types=types).view(DAYS[-1]), rule)


def _code(call, *args, **options) -> str:
    with pytest.raises(PanelRefused) as error:
        call(*args, **options)
    return error.value.code


@pytest.mark.parametrize(
    ("label", "kind"),
    [
        ("CS", "common_stock"),
        ("common_equity", "common_stock"),
        ("Common-Stock", "common_stock"),
        ("Exchange Traded Fund", "etf"),
        ("ETN", "etn"),
        ("ADRC", "adr"),
        ("Closed-End Fund", "closed_end_fund"),
        ("FUND", "fund"),
        ("Preferred Stock", "preferred"),
        ("rights", "right"),
        # Broad or missing labels are not guessed to be common stock.
        ("equity", "unknown"),
        ("stock", "unknown"),
        ("", "unknown"),
        (None, "unknown"),
    ],
)
def test_vendor_labels_are_normalised(label, kind):
    assert normalize_security_type(label) == kind


def test_canonical_names_are_their_own_labels():
    assert [normalize_security_type(kind) for kind in SECURITY_TYPES] == list(SECURITY_TYPES)


def test_with_types_only_common_stock_is_kept_and_the_rest_counted():
    found = _at()
    assert found.names == ("AAA", "BBB", "CCC")
    assert found.security_type_policy == "common_equity_only"
    assert found.excluded_by_security_type == REMOVED
    assert found.security_types.total == len(NAMES) - 3
    # The benchmark is reweighted over what is left.
    assert found.weights == pytest.approx({"AAA": 4 / 7, "BBB": 2 / 7, "CCC": 1 / 7})


def test_the_json_carries_the_audit_and_the_weighting():
    out = json.loads(json.dumps(_at().to_json()))
    assert [member["entity"] for member in out["members"]] == ["AAA", "BBB", "CCC"]
    assert set(out["members"][0]) == {"entity", "dollar_volume", "weight"}
    assert out["excluded_by_security_type"] == REMOVED
    assert out["excluded_by_security_type_total"] == 11
    assert out["security_type_policy"] == "common_equity_only"
    assert out["security_type_rule"] == {
        "allowed": ["common_stock"],
        "excluded": [],
        "unknown": "exclude",
    }
    assert out["weighting_policy"] == "dollar_volume"


def test_without_types_nothing_changes():
    found = universe_at(_panel().view(DAYS[-1]), RULE)
    assert found.names == ("SPYX", "AAA", "NOTE", "BBB", "FORN")
    out = found.to_json()
    assert out["security_type_policy"] == "not_applied"
    assert out["excluded_by_security_type"] == {} and "security_type_rule" not in out
    assert "security_types" not in _panel().to_json()
    # A universe built by hand, as before this field existed.
    bare = Universe(DAYS[0], ())
    assert bare.security_type_policy == "not_applied" and hash(bare) == hash(Universe(DAYS[0], ()))


@pytest.mark.parametrize(
    "asked",
    [
        {"security_type_policy": "common_equity_only"},
        {"allowed_security_types": ("etf",)},
        {"excluded_security_types": ("etf",)},
        {"security_type_policy": "all", "excluded_security_types": ("etf",)},
        {"unknown_security_type": "refuse"},
    ],
)
def test_a_filter_that_was_asked_for_is_never_skipped(asked):
    view = _panel().view(DAYS[-1])
    assert _code(universe_at, view, replace(RULE, **asked)) == "security_types_missing"


def test_the_policy_all_needs_no_types_and_says_so():
    rule = replace(RULE, security_type_policy="all")
    for types in (None, TYPES):
        found = _at(rule, types)
        assert found.names == ("SPYX", "AAA", "NOTE", "BBB", "FORN")
        assert found.security_type_policy == "all" and found.excluded_by_security_type == {}


def test_overrides():
    custom = _at(replace(RULE, allowed_security_types=["ADR", "cs"]))
    assert custom.names == ("AAA", "BBB", "FORN", "CCC")
    assert custom.security_type_policy == "custom"
    assert custom.to_json()["security_type_rule"]["allowed"] == ["adr", "common_stock"]
    no_etf = _at(replace(RULE, security_type_policy="all", excluded_security_types=("ETF",)))
    assert no_etf.names == ("AAA", "NOTE", "BBB", "FORN", "FUND")
    assert no_etf.excluded_by_security_type == {"etf": 1}


def test_unknown_types_can_be_kept_or_refused():
    kept = _at(replace(RULE, unknown_security_type="include"))
    assert kept.names == ("AAA", "BBB", "MYST", "GONE", "CCC")
    assert "unknown" not in kept.excluded_by_security_type
    refuse = replace(RULE, unknown_security_type="refuse")
    assert _code(_at, refuse) == "security_type_unknown"
    known = {**TYPES, "MYST": "CS", "GONE": "ETF"}
    assert _at(refuse, known).names == ("AAA", "BBB", "MYST", "CCC")


def test_a_universe_with_no_common_stock_is_empty_not_an_error():
    found = _at(types=dict.fromkeys(NAMES, "ETF"))
    assert found.members == () and found.excluded_by_security_type == {"etf": len(NAMES)}


@pytest.mark.parametrize(
    "bad",
    [
        {"security_type_policy": "common"},
        {"allowed_security_types": ()},
        {"allowed_security_types": "etf"},
        {"allowed_security_types": ("equity",)},
        {"allowed_security_types": ("etf",), "excluded_security_types": ("ETF",)},
        {"allowed_security_types": ("etf",), "security_type_policy": "all"},
        {"excluded_security_types": (1,)},
        {"unknown_security_type": "drop"},
        {"weighting_policy": "market_cap"},
        {"weighting_policy": None},
    ],
)
def test_a_bad_rule_is_refused(bad):
    assert _code(UniverseRule, **bad) == "parameter_invalid"


@pytest.mark.parametrize("bad", [{}, [], {"A": None}, {"": "CS"}, {1: "CS"}])
def test_bad_types_are_refused(bad):
    assert _code(_panel, security_types=bad) == "security_types_malformed"
    assert _code(universe_at, _panel().view(DAYS[0]), RULE, bad) == "security_types_malformed"


def test_equal_weights_choose_the_same_members():
    equal = _at(replace(RULE, weighting_policy="equal"))
    assert equal.names == _at().names
    assert equal.weights == pytest.approx(dict.fromkeys(equal.names, 1 / 3))
    assert equal.to_json()["weighting_policy"] == "equal"


def test_types_travel_with_the_panel():
    panel = _panel(security_types=TYPES)
    again = Panel.from_bytes(panel.canonical_bytes())
    assert again.security_types == TYPES and again.digest == panel.digest != _panel().digest
    assert panel.truncated(DAYS[1]).security_types == TYPES
    swept = build_universes(panel, rule=RULE)
    for day in DAYS:
        assert swept[day] == universe_at(panel.view(day), RULE)
    given = build_universes(_panel(), rule=RULE, security_types=TYPES)
    assert given[DAYS[-1]].names == ("AAA", "BBB", "CCC")


def test_features_use_the_filtered_universe_and_stay_invariant():
    plain = synthesize(SynthSpec(seed=7))
    session = plain.sessions[len(plain.sessions) // 2]
    names = build_universes(plain, [session])[session].names
    entities = {row.entity for row in plain.rows}
    panel = replace(plain, security_types=dict.fromkeys(entities, "CS") | {names[0]: "ETF"})
    rows = build_batch(panel, [session])[session]
    assert names[0] not in {row["entity"] for row in rows} and rows
    assert sum(row["weight"] for row in rows) == pytest.approx(1)
    assert check_future_events(panel, session).passed


def _cli(monkeypatch, *arguments) -> int:
    monkeypatch.setattr(panel_cli, "_scope_problem", lambda _: None)
    return panel_cli.main(["panel", "universe", *map(str, arguments)])


def test_the_command_prints_the_audit(tmp_path, monkeypatch, capsys):
    panel, types = tmp_path / "panel.json", tmp_path / "types.json"
    panel.write_bytes(_panel().canonical_bytes())
    types.write_text(json.dumps(TYPES))
    assert _cli(monkeypatch, "--panel", panel, "--security-types", types) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["session"] == DAYS[-1] and len(found["members"]) == 3
    assert found["excluded_by_security_type"] == REMOVED
    options = ("--allow-security-type", "etf", "--weighting", "equal", "--size", "1")
    assert _cli(monkeypatch, "--panel", panel, "--security-types", types, *options) == 0
    found = json.loads(capsys.readouterr().out)
    assert [member["entity"] for member in found["members"]] == ["SPYX"]
    strict = ("--security-type-policy", "common_equity_only")
    assert _cli(monkeypatch, "--panel", panel, *strict) == 2
    assert capsys.readouterr().err.startswith("security_types_missing:")
    types.write_text("[")
    assert _cli(monkeypatch, "--panel", panel, "--security-types", types) == 2
    assert capsys.readouterr().err.startswith("security_types_malformed:")


def test_the_security_master_gives_types_by_price_entity():
    def security(*lifecycles):
        return SimpleNamespace(
            lifecycles=[
                SimpleNamespace(price_entities=entities, type=kind, flags=flags)
                for entities, kind, flags in lifecycles
            ]
        )

    master = SimpleNamespace(
        securities={
            "sm_a": security((("lc:a", "old:a"), "CS", [])),
            "sm_b": security((("lc:b",), "ETF", []), (("lc:c",), "", [])),
            # What the identity rule disputes is not stated.
            "sm_c": security((("lc:d",), "CS", ["vendor_type_conflict"])),
            # Two securities in one price file, of different types.
            "sm_d": security((("lc:e",), "CS", [])),
            "sm_e": security((("lc:e",), "ETF", [])),
        }
    )
    assert SecurityMaster.security_types(master) == {
        "lc:a": "CS",
        "lc:b": "ETF",
        "lc:c": "",
        "lc:d": "",
        "lc:e": "",
        "old:a": "CS",
    }
