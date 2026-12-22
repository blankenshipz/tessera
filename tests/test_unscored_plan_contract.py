"""``scoring.unscored``: the plan marker for a study that takes no score.

Present only as ``true``; it excludes every key that describes a score and a sealed-holdout
claim; the core reads it strictly. Placeholder plan values only."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from test_score_binding import _terms_of
from test_trading_lock_requires_seal import SNAPSHOT, _holdout
from test_trading_plan_format_v103 import NEW_TERMS
from trading_package import trading, trading_plan_content

from tessera_control.score_terms import (
    SCORING_TERMS_MISSING,
    UNSCORED_EXCLUDES,
    ScoreTermsRefused,
)

BASE = trading().example_experiment()["scoring"]
EXCLUDED = {
    "gate_stage": "score",
    "gate_output": "periods.json",
    "series": {"kind": "reference_adjusted"},
    "criteria": [
        {
            "name": "example_series",
            "statistic": "mean",
            "level": 0.9,
            "kill_when": "interval_low_le",
            "threshold": 0.0,
        }
    ],
    "declarations": [{"name": "exclusions", "kind": "row_exclusion", "rule_id": "example-rule"}],
    "diagnostics": [{"label": "example_cost", "bps_per_turn": 1.0}],
    "prerequisites": [{"label": "example_cost", "stage": "score", "output": "example.json"}],
}

# Keys that only validate on an ordinary plan alongside another excluded key.
PAIRED = {"gate_output": ("gate_stage",), "prerequisites": ("diagnostics",)}


def _validate(**scoring):
    model = trading().experiment_extension_model()
    return model.model_validate(trading_plan_content(scoring={**BASE, **scoring}))


def test_the_marker_validates_as_true_and_dumps():
    dumped = _validate(unscored=True).model_dump(mode="json")
    assert dumped["scoring"]["unscored"] is True


@pytest.mark.parametrize("value", [False, 1, "true", None])
def test_only_true_is_a_marker(value):
    if value is None:  # an explicit null is the unset default: omitted from the dump
        assert "unscored" not in _validate(unscored=None).model_dump(mode="json")["scoring"]
        return
    with pytest.raises(ValidationError):
        _validate(unscored=value)


@pytest.mark.parametrize("key", sorted(EXCLUDED))
def test_the_marker_excludes_every_key_that_describes_a_score(key):
    paired = {k: EXCLUDED[k] for k in PAIRED.get(key, ())}
    _validate(**paired, **{key: EXCLUDED[key]})  # valid on an ordinary plan
    with pytest.raises(ValidationError, match=f"excludes scoring.{key}"):
        _validate(unscored=True, **{key: EXCLUDED[key]})


def test_an_unscored_plan_authorises_no_sealed_holdout_claim():
    model = trading().experiment_extension_model()
    claimed = _holdout(snapshot=SNAPSHOT, claim_scope="final")
    model.model_validate(trading_plan_content(sealed_holdout=claimed))
    plan = trading_plan_content(sealed_holdout=claimed, scoring={**BASE, "unscored": True})
    with pytest.raises(ValidationError, match="no sealed-holdout claim"):
        model.model_validate(plan)


@pytest.mark.parametrize("value", [False, 1, "true", None])
def test_the_core_refuses_a_marker_that_is_not_true(monkeypatch, value):
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, {**BASE, "unscored": value})
    assert refused.value.code == SCORING_TERMS_MISSING
    assert "scoring.unscored" in str(refused.value)


@pytest.mark.parametrize("key", sorted(EXCLUDED | NEW_TERMS))
def test_the_core_refuses_a_marker_beside_a_score_key(monkeypatch, key):
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, {**BASE, "unscored": True, key: (EXCLUDED | NEW_TERMS)[key]})
    assert refused.value.code == SCORING_TERMS_MISSING
    assert "scoring.unscored" in str(refused.value)


def test_the_core_and_trading_exclude_the_same_scoring_keys():
    """The package keeps its own copy (it does not import core internals); they must agree."""
    assert trading().UNSCORED_EXCLUDES == UNSCORED_EXCLUDES
    # ``test_trading_plan_format_v103`` checks the module's side of ``NEW_TERMS``.
    assert set(UNSCORED_EXCLUDES) == set(EXCLUDED | NEW_TERMS)
