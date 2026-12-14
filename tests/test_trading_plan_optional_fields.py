"""A Trading plan's omit-when-unset fields stay omitted, and present ones stay in the dump.

Pydantic keeps one model_serializer per class. Two lanes each added an optional plan field
(pinned_inputs and test_input_tail) with its own serializer; the second silently replaced
the first. This pins both together, so a plan that sets neither keeps its digest.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import tessera_trading
from tessera_trading import TradingExperiment

EXAMPLE = Path(tessera_trading.__file__).with_name("example_experiment.json")
PIN = {"feature_code": "a" * 64}


def _dump(**extra) -> dict:
    card = json.loads(EXAMPLE.read_text("utf-8"))
    card.pop("pinned_inputs", None)
    card.pop("test_input_tail", None)
    card.update(extra)
    return TradingExperiment.model_validate(card).model_dump(mode="json")


def _tail(horizon: int) -> dict:
    return {"days": 35, "horizon_sessions": horizon}


@pytest.fixture(scope="module")
def horizon() -> int:
    return json.loads(EXAMPLE.read_text("utf-8"))["label_horizon_sessions"]


def test_neither_field_is_in_the_dump_when_unset():
    dump = _dump()
    assert "pinned_inputs" not in dump
    assert "test_input_tail" not in dump


def test_empty_pins_and_null_tail_are_omitted():
    dump = _dump(pinned_inputs={}, test_input_tail=None)
    assert "pinned_inputs" not in dump
    assert "test_input_tail" not in dump


def test_pins_alone_leave_the_tail_out():
    dump = _dump(pinned_inputs=PIN)
    assert dump["pinned_inputs"] == PIN
    assert "test_input_tail" not in dump


def test_a_tail_alone_leaves_the_pins_out(horizon):
    dump = _dump(test_input_tail=_tail(horizon))
    assert dump["test_input_tail"] == _tail(horizon)
    assert "pinned_inputs" not in dump


def test_both_fields_are_dumped_together(horizon):
    dump = _dump(pinned_inputs=PIN, test_input_tail=_tail(horizon))
    assert dump["pinned_inputs"] == PIN
    assert dump["test_input_tail"] == _tail(horizon)


def test_the_model_has_a_single_model_serializer():
    assert len(TradingExperiment.__pydantic_decorators__.model_serializers) == 1
