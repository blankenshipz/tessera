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


# -- sealed_holdout.connectors (ADR 0345) ---------------------------------------------------


def _holdout_dump(**holdout) -> dict:
    card = json.loads(EXAMPLE.read_text("utf-8"))
    card["sealed_holdout"] = {**card["sealed_holdout"], **holdout}
    return TradingExperiment.model_validate(card).model_dump(mode="json")


def test_connectors_are_omitted_when_unset_and_the_digest_is_kept():
    from tessera_control.store import canonical_digest

    card = json.loads(EXAMPLE.read_text("utf-8"))
    assert "connectors" not in _holdout_dump()["sealed_holdout"]
    assert "connectors" not in _holdout_dump(connectors=None)["sealed_holdout"]
    assert canonical_digest(_holdout_dump(connectors=None)) == canonical_digest(
        TradingExperiment.model_validate(card).model_dump(mode="json")
    )
    assert tessera_trading.plan_sealed_windows(card) == []


def test_connectors_are_dumped_and_declare_one_window_each():
    dump = _holdout_dump(connectors=["example.connector", "other_vendor"])
    holdout = dump["sealed_holdout"]
    assert holdout["connectors"] == ["example.connector", "other_vendor"]
    assert tessera_trading.plan_sealed_windows(dump) == [
        {
            "name": "sealed_holdout",
            "connector_id": connector,
            "start": holdout["start"],
            "end": holdout["end"],
        }
        for connector in ("example.connector", "other_vendor")
    ]
    assert "pinned_inputs" not in dump and "test_input_tail" not in dump


@pytest.mark.parametrize(
    "connectors",
    [
        [],
        [""],
        ["a.b", "a.b"],
        ["Bad-Id"],
        ["example-connector"],
        ["a." + "b" * 200],
        [f"c{i}" for i in range(17)],
        "a.b",
    ],
)
def test_bad_connectors_are_refused(connectors):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _holdout_dump(connectors=connectors)


def test_sixteen_connectors_are_allowed():
    names = [f"c{i}" for i in range(16)]
    assert _holdout_dump(connectors=names)["sealed_holdout"]["connectors"] == names


def test_the_sealed_holdout_has_a_single_model_serializer():
    model = TradingExperiment.model_fields["sealed_holdout"].annotation
    assert len(model.__pydantic_decorators__.model_serializers) == 1


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2010-06-31", "2010-12-31"),
        ("2010-01-01", "2010-02-30"),
        ("9999-99-99", "9999-99-99"),
        ("2010-12-31", "2010-01-01"),
    ],
)
def test_connectors_need_real_ordered_calendar_days(start, end):
    """ADR 0345, review P1-1: core reads a window as two real UTC days, so a plan naming
    connectors with an impossible or reversed day is refused by the model."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="sealed_holdout.connectors needs start"):
        _holdout_dump(start=start, end=end, connectors=["example.connector"])


def test_an_impossible_day_without_connectors_still_parses():
    """``Day`` stays a pattern: tightening it would make an already-locked plan with an
    impossible day fail ``plan_sealed_inputs`` and so make every seal unreadable."""
    dump = _holdout_dump(start="2010-06-31", end="2010-12-31")
    assert dump["sealed_holdout"]["start"] == "2010-06-31"
    assert tessera_trading.plan_sealed_windows(dump) == []


# -- sealed_holdout.statistic (ADR 0343) ------------------------------------------------------

PIN_SNAPSHOT = {"snapshot_id": "snap_example", "digest": "b" * 64}
STATISTIC = {"metric": "holdout_net_sharpe", "model_inputs": ["model"]}


def _card(**holdout) -> dict:
    card = json.loads(EXAMPLE.read_text("utf-8"))
    card["sealed_holdout"] = {**card["sealed_holdout"], **holdout}
    return card


def _policy(card: dict) -> dict:
    dumped = TradingExperiment.model_validate(card).model_dump(mode="json")
    dumped["status"] = "LOCKED"
    # An owner-chosen policy digest (any but the placeholder, resolver default or example).
    dumped["delisting_policy_ref"] = {**dumped["delisting_policy_ref"], "policy_digest": "c" * 64}
    ref = {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    return tessera_trading.split_policy(ref, resolve=lambda *_: dumped)


def test_plan_without_statistic_keeps_digest_and_split_policy():
    from tessera_control.store import canonical_digest

    scoped = _card(snapshot=PIN_SNAPSHOT, claim_scope="example/holdout")
    plain = TradingExperiment.model_validate(scoped).model_dump(mode="json")
    explicit = TradingExperiment.model_validate(
        _card(snapshot=PIN_SNAPSHOT, claim_scope="example/holdout", statistic=None)
    ).model_dump(mode="json")
    assert "statistic" not in plain["sealed_holdout"]
    assert canonical_digest(plain) == canonical_digest(explicit)
    policy = _policy(scoped)
    assert set(policy["holdout"]) == {"start", "end", "snapshot", "claim_scope"}


def test_statistic_dumps_and_reaches_the_split_policy():
    card = _card(snapshot=PIN_SNAPSHOT, claim_scope="example/holdout", statistic=STATISTIC)
    dumped = TradingExperiment.model_validate(card).model_dump(mode="json")
    assert dumped["sealed_holdout"]["statistic"] == STATISTIC
    empty = _card(
        snapshot=PIN_SNAPSHOT,
        claim_scope="example/holdout",
        statistic={**STATISTIC, "report": []},
    )
    assert TradingExperiment.model_validate(empty).model_dump(mode="json") == dumped
    assert _policy(card)["holdout"]["statistic"] == STATISTIC


def test_statistic_requires_claim_scope_and_valid_names():
    with pytest.raises(ValueError, match="statistic requires sealed_holdout.claim_scope"):
        TradingExperiment.model_validate(_card(snapshot=PIN_SNAPSHOT, statistic=STATISTIC))
    scoped = {"snapshot": PIN_SNAPSHOT, "claim_scope": "example/holdout"}
    for bad in (
        {**STATISTIC, "model_inputs": []},
        {**STATISTIC, "model_inputs": ["model", "model"]},
        {**STATISTIC, "report": ["holdout_net_sharpe"]},
        {**STATISTIC, "report": ["n", "n"]},
        {**STATISTIC, "report": [f"m{i}" for i in range(9)]},
        {**STATISTIC, "model_inputs": [f"m{i}" for i in range(9)]},
        {**STATISTIC, "other": 1},
    ):
        with pytest.raises(ValueError):
            TradingExperiment.model_validate(_card(**scoped, statistic=bad))


def test_the_holdout_has_a_single_model_serializer():
    from tessera_trading import HoldoutStatistic, SealedHoldout

    assert len(SealedHoldout.__pydantic_decorators__.model_serializers) == 1
    assert len(HoldoutStatistic.__pydantic_decorators__.model_serializers) == 1
