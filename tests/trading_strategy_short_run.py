"""Many short strategy runs on one synthetic panel, for tests of the strategy package.

The panel and its feature table are the slow part of a run and depend on neither the forecasts nor
the risk settings, so :class:`ShortRuns` builds each once and every later run gets the same object.
Everything else is the real :func:`run_strategy`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tessera_trading_strategy import runner
from tessera_trading_strategy.errors import StrategyError
from test_trading_strategy_runner_synthetic import SPEC, _export

SESSIONS = 31


def files(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(root.iterdir()) if path.is_file()}


class ShortRuns:
    """``base`` is the plain ridge run every other one is compared with."""

    def __init__(self, root: Path, patch: pytest.MonkeyPatch) -> None:
        self.inputs = _export(root, arm="favourable", ic=0.4)
        build = runner.panel_from_cut
        table = runner.build_feature_table
        builds, tables = {}, {}

        def panel_once(cuts, spec):
            key = (
                tuple(cut.resolve() for cut in cuts),
                spec.universe_size,
                spec.calendar,
                spec.synthetic,
            )
            if key not in builds:
                builds[key] = build(cuts, spec)
            return builds[key]

        def table_once(panel, sessions, *, final_returns):
            key = (id(panel), tuple(sessions), tuple(final_returns))
            if key not in tables:
                tables[key] = table(panel, sessions, final_returns=final_returns)
            return tables[key]

        patch.setattr(runner, "panel_from_cut", panel_once)
        patch.setattr(runner, "build_feature_table", table_once)
        spec = runner.load_run_settings(SPEC).spec
        decisions = runner.read_inputs(spec, self.inputs).decisions[:SESSIONS]
        self.spec = SPEC | {"end_date": decisions[-1]}
        self.outputs = root / "base"
        self.base = runner.run_strategy(self.spec, self.inputs, self.outputs)
        self.files = files(self.outputs)
        self.panel = next(iter(builds.values())).panel

    def inputs_with(self, root: Path, forecasts: dict[str, bytes]) -> Path:
        """The same inputs and a ``forecasts/`` directory of these files."""
        root.mkdir(exist_ok=True)
        for name in ("panel", runner.FINAL_RETURNS_FILE):
            (root / name).symlink_to(self.inputs / name)
        (root / "forecasts").mkdir()
        for name, content in forecasts.items():
            (root / "forecasts" / name).write_bytes(content)
        return root

    def periods(self, outputs: Path) -> list[dict]:
        return json.loads((outputs / "periods.json").read_bytes())


def refused(code: str, spec, inputs: Path, outputs: Path) -> str:
    """The run is refused with ``code`` and writes nothing."""
    with pytest.raises(StrategyError) as caught:
        runner.run_strategy(spec, inputs, outputs)
    assert caught.value.code == code, caught.value
    assert not outputs.exists()
    return caught.value.detail
