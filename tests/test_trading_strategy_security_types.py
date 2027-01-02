"""Security types in a strategy run: read from the inputs, applied everywhere, and recorded."""

from __future__ import annotations

import json

import pytest
from tessera_trading_panel import build_universes
from tessera_trading_strategy import daily, runner
from tessera_trading_strategy.errors import StrategyError
from tessera_trading_strategy.panel_builder import panel_from_cut
from test_trading_strategy_runner_synthetic import SPEC, _export

SPEC_OF = runner.load_run_settings(SPEC).spec


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    """The inputs directory of a synthetic panel, and the panel read without types."""
    root = _export(tmp_path_factory.mktemp("types"), arm="favourable", ic=0.4, sessions=340)
    return root, runner.read_inputs(SPEC_OF, root)


def _detail(code, call, *args, **options) -> str:
    with pytest.raises(StrategyError) as caught:
        call(*args, **options)
    assert caught.value.code == code
    return caught.value.detail


def test_types_go_on_the_panel_and_into_its_digest(exported):
    root, plain = exported
    cuts = runner.find_cuts(root)
    priced = {row.entity for row in plain.build.panel.rows if row.field == "close"}
    built = panel_from_cut(cuts, SPEC_OF, security_types=dict.fromkeys(priced, "CS"))
    assert built.panel.security_types == dict.fromkeys(sorted(priced), "CS")
    assert built.panel_digest != plain.build.panel_digest
    assert plain.build.panel.security_types is None
    stranger = {"nobody": "CS"}
    _detail("security_types_unmatched", panel_from_cut, cuts, SPEC_OF, security_types=stranger)


def test_a_run_leaves_the_fund_out_and_says_so(exported, tmp_path):
    root, plain = exported
    last = plain.decisions[-1]
    fund = build_universes(plain.build.panel, [last])[last].names[0]
    priced = {row.entity for row in plain.build.panel.rows if row.field == "close"}
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    for path in root.iterdir():
        (inputs / path.name).symlink_to(path)
    untyped = daily._input_files(inputs)
    assert untyped == daily._input_files(root)
    types = inputs / "types" / runner.SECURITY_TYPES_FILE
    types.parent.mkdir()
    types.write_text(json.dumps(dict.fromkeys(priced, "CS") | {fund: "ETF"}))
    assert daily._input_files(inputs) != untyped  # a paper day pins the file too

    outputs = tmp_path / "outputs"
    done = runner.run_strategy(SPEC, inputs, outputs)
    recorded = json.loads((outputs / runner.SETTINGS_FILE).read_bytes())["universe"]
    assert recorded["security_type_policy"] == "common_equity_only"
    assert recorded["weighting_policy"] == "dollar_volume"
    assert recorded["excluded_on_last_decision"] == {"etf": 1}
    total = recorded["excluded_name_sessions_total"]
    assert recorded["excluded_name_sessions"] == {"etf": total} and total == len(done.decisions)
    forecasts = runner.split_forecasts((outputs / runner.FORECASTS_FILE).read_bytes())
    assert forecasts and not any(fund.encode() in content for content in forecasts.values())

    (inputs / runner.SECURITY_TYPES_FILE).write_text("{}")
    assert "twice" in _detail("inputs_invalid", runner.read_inputs, SPEC_OF, inputs)
    types.unlink()
    assert "malformed" in _detail("inputs_invalid", runner.read_inputs, SPEC_OF, inputs)
