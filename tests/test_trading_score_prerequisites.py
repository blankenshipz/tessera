"""Trading's ``scoring.prerequisites`` (ADR 0344): optional, omitted when unset (the example
plan keeps its dump and digest), validated against the plan's own diagnostics, excluded by
``scoring.unscored``, and read by core the same way. Placeholder plan values only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

tessera_trading = pytest.importorskip("tessera_trading")

from pydantic import ValidationError  # noqa: E402
from test_score_binding import _terms_of  # noqa: E402

from tessera_control.score_terms import UNSCORED_EXCLUDES  # noqa: E402
from tessera_control.store import canonical_digest  # noqa: E402

EXAMPLE = Path(tessera_trading.__file__).with_name("example_experiment.json")
DIAGNOSTICS = [
    {"label": "null_shuffle", "bps_per_turn": 0.0},
    {"label": "planted_signal", "bps_per_turn": 0.0},
]
PREREQUISITES = [
    {"label": "null_shuffle", "stage": "nulls", "output": "out/null.json", "detects_edge": False},
    {"label": "planted_signal", "stage": "planted", "output": "out/planted.json"},
]


def _card() -> dict:
    return json.loads(EXAMPLE.read_text("utf-8"))


def _dump(**scoring) -> dict:
    card = _card()
    card["scoring"] = {**card["scoring"], **scoring}
    return tessera_trading.TradingExperiment.model_validate(card).model_dump(mode="json")


def test_the_example_plan_keeps_its_dump_and_digest():
    card = _card()
    assert "prerequisites" not in card["scoring"]
    dump = tessera_trading.TradingExperiment.model_validate(card).model_dump(mode="json")
    assert "prerequisites" not in dump["scoring"]
    assert canonical_digest(dump) == canonical_digest(_dump())
    assert "prerequisites" not in _dump(prerequisites=None)["scoring"]


def test_declared_prerequisites_stay_in_the_dump_and_core_reads_them(monkeypatch):
    dump = _dump(diagnostics=DIAGNOSTICS, prerequisites=PREREQUISITES)
    assert dump["scoring"]["prerequisites"] == PREREQUISITES
    read = _terms_of(monkeypatch, dump["scoring"])
    assert [item.as_dict() for item in read.prerequisites] == PREREQUISITES


@pytest.mark.parametrize(
    "prerequisites",
    [
        [{"label": "not_planned", "stage": "nulls", "output": "out/null.json"}],
        [{"label": "null_shuffle", "stage": "nulls"}],
        [{"label": "null_shuffle", "stage": "nulls", "output": "../null.json"}],
        [{"label": "null_shuffle", "stage": "nulls", "output": "o", "detects_edge": 1}],
        [{"label": "null_shuffle", "stage": "nulls", "output": "o", "killed": False}],
        [PREREQUISITES[0], PREREQUISITES[0]],
        [PREREQUISITES[0]] * 9,
        [],
    ],
)
def test_an_invalid_prerequisite_is_refused(prerequisites):
    with pytest.raises(ValidationError):
        _dump(diagnostics=DIAGNOSTICS, prerequisites=prerequisites)


def test_unscored_excludes_prerequisites_in_trading_and_core():
    assert "prerequisites" in tessera_trading.UNSCORED_EXCLUDES
    assert tessera_trading.UNSCORED_EXCLUDES == UNSCORED_EXCLUDES
    with pytest.raises(ValidationError, match="scoring.unscored excludes scoring.prerequisites"):
        _dump(unscored=True, prerequisites=PREREQUISITES)
