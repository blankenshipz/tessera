"""Registered metric categories keep every core name valid (ADR 0192)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tessera_control.evaluation_models import (
    CORE_METRIC_CATEGORIES,
    METRIC_CATEGORY_DISPLAY_NAMES,
    MetricGate,
    register_metric_category,
    registered_metric_categories,
    reset_metric_categories,
)


@pytest.fixture(autouse=True)
def _clean_categories():
    reset_metric_categories()
    yield
    reset_metric_categories()


def _gate(category: str) -> MetricGate:
    return MetricGate(
        id="g",
        category=category,
        variant_id="v",
        metric="synthetic_score",
        unit="fraction",
        split_digest="d" * 64,
        training_examples=8 if category == "few_shot_curve" else None,
        procedure="Synthetic fixture; no scientific measurement",
        comparison="ge",
        threshold=0.5,
        minimum_samples=2,
    )


def test_every_core_metric_category_stays_valid_and_unnamed_names_are_refused():
    assert len(CORE_METRIC_CATEGORIES) == 11
    for category in sorted(CORE_METRIC_CATEGORIES):
        assert _gate(category).category == category
    assert METRIC_CATEGORY_DISPLAY_NAMES["scaffold_ood"]
    assert METRIC_CATEGORY_DISPLAY_NAMES["ingredient_holdout"]
    assert METRIC_CATEGORY_DISPLAY_NAMES["family_holdout"]
    with pytest.raises(ValidationError):
        _gate("trading.rank_ic")
    with pytest.raises(ValidationError):
        _gate("not_a_category")


def test_modules_register_namespaced_categories_and_cannot_replace_core_names():
    register_metric_category("trading.rank_ic", display_name="Rank IC")
    assert _gate("trading.rank_ic").category == "trading.rank_ic"
    assert registered_metric_categories()["trading.rank_ic"] == "Rank IC"
    with pytest.raises(ValueError, match="namespaced"):
        register_metric_category("rank_ic")
    with pytest.raises(ValueError, match="core"):
        register_metric_category("scaffold_ood")
    with pytest.raises(ValueError, match="already registered"):
        register_metric_category("trading.rank_ic")


# -- M-6: the public schema and introspection stay the v0.80.0 core enum ------------------


def test_core_literal_alias_and_published_schema_are_the_core_enum():
    from typing import get_args

    from tessera_control.evaluation_models import CORE_METRIC_CATEGORY_ORDER, CoreMetricCategory

    assert get_args(CoreMetricCategory) == CORE_METRIC_CATEGORY_ORDER
    assert set(CORE_METRIC_CATEGORY_ORDER) == CORE_METRIC_CATEGORIES
    register_metric_category("trading.rank_ic", display_name="Rank IC")
    category = MetricGate.model_json_schema()["properties"]["category"]
    assert category == {
        "enum": list(CORE_METRIC_CATEGORY_ORDER),
        "title": "Category",
        "type": "string",
    }


# Digests of the published JSON Schemas at the v0.83.0 base (08a583a): unchanged by default.
BASE_SCHEMA_DIGESTS = {
    "EvaluationProtocol": "2e2ce9bb3678ec9a8963ca5dac8331497587ae3cf21a08039a67608ad31ba647",
    "EvaluationRecord": "3d0c6b5d9d8e347e512746edff7c52e6437db6f62496fd326fdf0cea80196664",
    "MetricGate": "2c3496d4460ab78667ef6da5b874c2f1c2711a8368a52c755dd610049d9bff7e",
    "ProgramReview": "f3154cc748b8d5376af4728a2c3b36719292ffc358cec376d2aaac3897b18723",
    "SaladGateTemplate": "57afd9c34f57ff235d90faa403ffea8e4a22262146e7978d7a68f83dd17ed8e2",
}


def test_published_category_schemas_are_byte_identical_to_the_base():
    import hashlib
    import json

    from tessera_control.campaign_models import SaladGateTemplate
    from tessera_control.evaluation_models import EvaluationProtocol, EvaluationRecord
    from tessera_control.programs import ProgramReview

    models = (EvaluationProtocol, EvaluationRecord, MetricGate, ProgramReview, SaladGateTemplate)
    for model in models:
        text = json.dumps(model.model_json_schema(), sort_keys=True).encode()
        assert hashlib.sha256(text).hexdigest() == BASE_SCHEMA_DIGESTS[model.__name__]


# -- H-6: stored records stay readable when their module is disabled or not loaded ---------


def test_stored_reads_accept_namespaced_categories_without_the_module():
    from tessera_control.evaluation_models import stored_metric_categories

    with pytest.raises(ValidationError):
        _gate("trading.rank_ic")
    with stored_metric_categories():
        assert _gate("trading.rank_ic").category == "trading.rank_ic"
        with pytest.raises(ValidationError):
            _gate("not_a_category")
    with pytest.raises(ValidationError):  # strict again outside the block
        _gate("trading.rank_ic")


def test_stored_specs_reviews_and_mcp_parse_in_stored_mode(monkeypatch):
    """Every stored-read path validates in stored mode; new writes stay strict."""
    from tessera_control import campaign_models, programs
    from tessera_control.campaign_models import SaladGateTemplate, parse_spec_json
    from tessera_control.evaluation_models import _CATEGORY_MODE, stored_metric_categories

    template = {
        "category": "trading.rank_ic",
        "metric": "rank_ic",
        "unit": "correlation",
        "procedure": "Synthetic fixture; no scientific measurement",
        "comparison": "ge",
        "threshold": 0.5,
        "statistic": "mean",
        "minimum_replicates": 2,
        "minimum_samples": 2,
    }
    with pytest.raises(ValidationError):
        SaladGateTemplate.model_validate(template)
    with stored_metric_categories():
        assert SaladGateTemplate.model_validate(template).category == "trading.rank_ic"

    seen: list[str] = []

    class _Adapter:
        def validate_json(self, text):
            seen.append(_CATEGORY_MODE.get())
            raise ValueError("stop")

    monkeypatch.setattr(campaign_models, "_SPEC_ADAPTER", _Adapter())
    for providers in (False, True):
        with pytest.raises(ValueError, match="stop"):
            parse_spec_json("{}", providers=providers)
    assert seen == ["stored", "strict"]

    class _Review:
        @staticmethod
        def model_validate(scope):
            return _CATEGORY_MODE.get()

    monkeypatch.setattr(programs, "ProgramReview", _Review)
    assert programs._stored_review({}) == "stored"


def test_mcp_local_validation_reads_in_stored_mode():
    import inspect

    from tessera_mcp import server

    source = inspect.getsource(server._render_and_parse)
    assert "stored_metric_categories()" in source
