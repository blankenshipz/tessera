"""A spec that leaves out its budget cap gets the $25 default, pinned into its digest."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from test_campaign_models import _spec, _stage
from test_campaign_models_v2 import V1_DIGEST, _spec2

from tessera_control.campaign_models import (
    DEFAULT_CAMPAIGN_BUDGET_CAP_CENTS,
    CampaignSpec,
    CampaignSpecV2,
    parse_spec,
    spec_digest,
)


def _without_cap(spec: dict) -> dict:
    return {k: v for k, v in spec.items() if k != "budget_cap_cents"}


def test_the_default_is_twenty_five_dollars():
    assert DEFAULT_CAMPAIGN_BUDGET_CAP_CENTS == 2500


@pytest.mark.parametrize("make", [lambda: _spec(_stage("a")), lambda: _spec2()])
def test_an_omitted_cap_parses_as_the_default_and_is_in_the_dump(make):
    spec = parse_spec(_without_cap(make()))
    assert spec.budget_cap_cents == 2500
    assert spec.model_dump(mode="json")["budget_cap_cents"] == 2500
    assert isinstance(spec, CampaignSpec | CampaignSpecV2)


@pytest.mark.parametrize("make", [lambda: _spec(_stage("a")), lambda: _spec2()])
def test_the_filled_default_is_pinned_into_the_digest_and_stored_json(make):
    omitted = parse_spec(_without_cap(make()))
    explicit = parse_spec({**make(), "budget_cap_cents": 2500})
    assert spec_digest(omitted) == spec_digest(explicit)
    stored = json.dumps(omitted.model_dump(mode="json"), sort_keys=True)
    assert parse_spec(json.loads(stored)).budget_cap_cents == 2500
    assert spec_digest(parse_spec(json.loads(stored))) == spec_digest(omitted)


def test_a_spec_that_sets_its_own_cap_keeps_it_and_its_digest():
    spec = parse_spec(_spec(_stage("a"), budget_cap_cents=700))
    assert spec.budget_cap_cents == 700
    assert spec_digest(spec) != spec_digest(parse_spec(_without_cap(_spec(_stage("a")))))
    # The shared fixture sets 10; its digest is the one recorded before this change.
    assert spec_digest(parse_spec(_spec(_stage("a")))) == V1_DIGEST


def test_an_explicit_zero_is_kept_not_replaced_by_the_default():
    assert parse_spec(_spec2(budget_cap_cents=0)).budget_cap_cents == 0


@pytest.mark.parametrize("bad", [-1, 5001, 2.5, "100", None])
def test_explicit_bad_caps_are_still_refused(bad):
    with pytest.raises(ValidationError):
        parse_spec(_spec(_stage("a"), budget_cap_cents=bad))
    with pytest.raises(ValidationError):
        parse_spec(_spec2(budget_cap_cents=bad))
