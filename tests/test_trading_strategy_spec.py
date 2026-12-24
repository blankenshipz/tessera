"""The strategy spec, its digest and the package skeleton (tessera-trading-strategy)."""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from dataclasses import FrozenInstanceError, fields, replace
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-strategy"
if str(_PACKAGE / "src") not in sys.path:
    sys.path.insert(0, str(_PACKAGE / "src"))

import tessera_trading_strategy as strategy  # noqa: E402
from tessera_trading_strategy import (  # noqa: E402
    INVALID_STRATEGY_SPEC,
    SEALED_WINDOW_FORBIDDEN,
    StrategyError,
    StrategySpec,
    cli,
    load_strategy_spec,
    strategy_spec_digest,
    validate_date_not_sealed,
)

REQUIRED = {
    "target": "open_to_open_1d",
    "horizon": 1,
    "universe_size": 500,
    "max_excluded_label_share": 0.02,
    "max_unresolved_delisting_share": 0.01,
}


def _refused(code, call, *args, **kwargs) -> str:
    with pytest.raises(StrategyError) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code
    assert str(caught.value) == f"{code}: {caught.value.detail}"
    return caught.value.detail


def test_the_defaults_are_the_planned_baseline():
    spec = load_strategy_spec(REQUIRED)
    assert (spec.rank_buffer, spec.band_bps, spec.cost_bps_per_side) == (70, 10.0, 10.0)
    assert (spec.replay_policy, spec.calendar, spec.synthetic) == ("next_open", "nyse", False)
    assert (spec.sealed_window_start, spec.start_date, spec.end_date) == ("2023-01-01", None, None)
    assert (spec.model_kind, spec.seed) == ("ridge", 0)
    with pytest.raises(FrozenInstanceError):
        spec.seed = 1


@pytest.mark.parametrize("name", sorted(REQUIRED))
def test_a_missing_required_field_is_refused(name):
    data = {key: value for key, value in REQUIRED.items() if key != name}
    assert name in _refused(INVALID_STRATEGY_SPEC, load_strategy_spec, data)
    assert name in _refused(INVALID_STRATEGY_SPEC, StrategySpec, **data)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *[("max_excluded_label_share", v) for v in (-0.01, 1.01, None, "0.1", True)],
        *[("max_excluded_label_share", v) for v in (float("nan"), float("inf"))],
        pytest.param("max_excluded_label_share", 10**400, id="max_excluded_label_share-huge"),
        *[("max_unresolved_delisting_share", v) for v in (-0.01, 1.01, None, "0.1", True)],
        *[("max_unresolved_delisting_share", v) for v in (float("nan"), float("inf"))],
        *[("horizon", v) for v in (0, -1, 253, 1.0, True)],
        *[("universe_size", v) for v in (0, 10_001, "500")],
        *[("rank_buffer", v) for v in (49, 101, 70.0)],
        *[(name, v) for name in ("band_bps", "cost_bps_per_side") for v in (-1, 10_001, None)],
        *[("seed", v) for v in (-1, 0.5, False)],
        *[(name, v) for name in ("target", "model_kind") for v in ("", "Open", "a b", "a\n", 1)],
        *[("replay_policy", v) for v in ("same_close", "", None, [])],
        *[("calendar", v) for v in ("lse", None, [])],
        *[("synthetic", v) for v in (1, "true", None)],
        *[
            (name, v)
            for name in ("start_date", "end_date", "sealed_window_start")
            for v in ("2022-02-30", "20220103", "2022-01-03T00:00:00Z", "2022-1-3", 20220103)
        ],
    ],
)
def test_an_out_of_range_value_is_refused(name, value):
    assert name in _refused(INVALID_STRATEGY_SPEC, load_strategy_spec, REQUIRED | {name: value})


@pytest.mark.parametrize("share", [0, 0.0, 1, 1.0])
@pytest.mark.parametrize("name", ["max_excluded_label_share", "max_unresolved_delisting_share"])
def test_the_ends_of_a_share_range_are_accepted(name, share):
    assert getattr(load_strategy_spec(REQUIRED | {name: share}), name) == share


@pytest.mark.parametrize("day", ["2023-01-01", "2023-01-02", "2026-12-22"])
def test_sealed_dates_are_refused(day):
    _refused(SEALED_WINDOW_FORBIDDEN, validate_date_not_sealed, day)
    for name in ("start_date", "end_date"):
        for synthetic in (False, True):
            data = REQUIRED | {name: day, "synthetic": synthetic}
            _refused(SEALED_WINDOW_FORBIDDEN, load_strategy_spec, data)


def test_dates_before_the_sealed_window_are_accepted():
    assert validate_date_not_sealed("2022-12-31") == "2022-12-31"
    spec = load_strategy_spec(REQUIRED | {"start_date": "2010-01-04", "end_date": "2022-12-31"})
    assert (spec.start_date, spec.end_date) == ("2010-01-04", "2022-12-31")
    backwards = REQUIRED | {"start_date": "2012-01-04", "end_date": "2012-01-03"}
    assert "after end_date" in _refused(INVALID_STRATEGY_SPEC, load_strategy_spec, backwards)


def test_the_seal_can_move_earlier_but_never_later():
    _refused(SEALED_WINDOW_FORBIDDEN, validate_date_not_sealed, "2021-01-01", "2021-01-01")
    _refused(SEALED_WINDOW_FORBIDDEN, validate_date_not_sealed, "2023-01-01", "2030-01-01")
    earlier = REQUIRED | {"sealed_window_start": "2021-01-01"}
    assert load_strategy_spec(earlier | {"end_date": "2020-12-31"}).end_date == "2020-12-31"
    _refused(SEALED_WINDOW_FORBIDDEN, load_strategy_spec, earlier | {"end_date": "2021-01-01"})
    later = REQUIRED | {"sealed_window_start": "2023-01-02"}
    _refused(SEALED_WINDOW_FORBIDDEN, load_strategy_spec, later)


def test_the_rows_calendar_is_for_synthetic_data_only():
    rows = REQUIRED | {"calendar": "rows"}
    assert "synthetic" in _refused(INVALID_STRATEGY_SPEC, load_strategy_spec, rows)
    assert load_strategy_spec(rows | {"synthetic": True}).calendar == "rows"


def test_the_digest_is_stable_and_covers_every_field():
    spec = load_strategy_spec(REQUIRED | {"synthetic": True})
    # Pinned: a changed value means recorded spec digests no longer match.
    assert (
        strategy_spec_digest(spec)
        == "046622bced8426261568da720f2647c5a2393a9df202702b250dceb359702da6"
    )
    reordered = dict(reversed(list(REQUIRED.items()))) | {"synthetic": True, "band_bps": 10}
    assert strategy_spec_digest(load_strategy_spec(reordered)) == strategy_spec_digest(spec)

    changes = {
        "target": "open_to_open_5d",
        "horizon": 5,
        "universe_size": 499,
        "max_excluded_label_share": 0.03,
        "max_unresolved_delisting_share": 0.02,
        "rank_buffer": 71,
        "band_bps": 11.0,
        "cost_bps_per_side": 11.0,
        "calendar": "rows",
        "synthetic": False,
        "sealed_window_start": "2022-01-01",
        "start_date": "2010-01-04",
        "end_date": "2020-12-31",
        "model_kind": "random_ranking",
        "seed": 1,
        "forecast_source": {"layout": "files"},
        "limits": {"max_gross": 0.9},
        "envelope": {"version": "v1", "effective_date": "2010-01-04"},
        "guard": {"max_drawdown": 0.1},
    }
    # replay_policy has a single accepted value, so it is changed behind the validator's back.
    assert set(changes) | {"replay_policy"} == {f.name for f in fields(StrategySpec)}
    digests = [strategy_spec_digest(replace(spec, **{k: v})) for k, v in changes.items()]
    other_policy = replace(spec)
    object.__setattr__(other_policy, "replay_policy", "other")
    digests += [strategy_spec_digest(other_policy), strategy_spec_digest(spec)]
    assert len(set(digests)) == len(changes) + 2


def test_a_spec_file_loads_like_a_mapping_and_a_bad_one_is_refused(tmp_path):
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(REQUIRED), "utf-8")
    assert load_strategy_spec(path) == load_strategy_spec(str(path)) == StrategySpec(**REQUIRED)
    for text in ("{", "[]", "null", '{"seed": 1, "seed": 2}', '{"unheard_of": 1}'):
        path.write_text(text, "utf-8")
        _refused(INVALID_STRATEGY_SPEC, load_strategy_spec, path)
    path.write_bytes(b"\xff")
    _refused(INVALID_STRATEGY_SPEC, load_strategy_spec, path)
    _refused(INVALID_STRATEGY_SPEC, load_strategy_spec, tmp_path / "absent.json")


def test_the_distribution_declares_its_peers_and_a_command_that_mounts(capsys):
    project = tomllib.loads((_PACKAGE / "pyproject.toml").read_text("utf-8"))["project"]
    assert project["name"] == _PACKAGE.name and project["version"] == "0.1.0"
    assert project["dependencies"] == [
        "tessera-trading",
        "tessera-trading-panel",
        "tessera-trading-forecast",
        "tessera-trading-book",
        "tessera-trading-historicaldata",
        "tessera-trading-securitymaster",
    ]
    assert project["entry-points"] == {
        "tessera.trading.cli": {"strategy": "tessera_trading_strategy.cli:add_parser"}
    }
    assert all(hasattr(strategy, name) for name in strategy.__all__)

    root = argparse.ArgumentParser()
    cli.add_parser(root.add_subparsers(required=True))
    arguments = root.parse_args(["strategy"])
    assert arguments.handler(arguments) == 2
    assert capsys.readouterr().err.startswith("strategy_not_implemented:")
