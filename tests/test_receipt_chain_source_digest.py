"""The offline reader reports a chained input that cites another digest than its producer has.

A re-measure revises the producer's receipt (ADR 0253), so a differing digest is reported by
``ReceiptChain.source_link_checks`` rather than refused while loading.
"""

from __future__ import annotations

import json

import pytest
from test_campaign_receipt_contract import _build_chained

from tessera_control import campaign_provider_worker as worker
from tessera_control.campaign_receipt_reader import (
    ReceiptContractError,
    load_receipt,
    load_receipt_chain,
)
from tessera_control.receipt_agent_view import agent_receipt_response
from tessera_control.store import canonical_digest

_BUILT: list[str] = []


@pytest.fixture
def segments(tmp_path) -> list[dict]:
    """Two linked receipt responses from the real control plane, built once and copied."""
    if not _BUILT:
        try:
            _BUILT.append(json.dumps(_build_chained(tmp_path)))
        finally:
            worker.register_from_config(None)
    return json.loads(_BUILT[0])


def _revised(response: dict, **fields) -> dict:
    """The response of a later revision of the same campaign's receipt."""
    receipt = response["receipt"] | fields
    return response | {"receipt": receipt, "receipt_digest": canonical_digest(receipt)}


def _statuses(chain, *args) -> list[str]:
    return [check.status for check in chain.source_link_checks(*args)]


def test_a_link_that_cites_the_given_receipt_matches(segments):
    first, second = segments
    chain = load_receipt_chain([first, second])
    [check] = chain.source_link_checks()
    assert check.status == "match"
    assert check.campaign_id == second["campaign_id"]
    assert check.item == chain.receipts[1].chained_inputs[0]
    assert check.cited_digest == check.source_digest == first["receipt_digest"]
    # The bare receipt has the same digest, recomputed from its body.
    assert _statuses(load_receipt_chain([first["receipt"], second["receipt"]])) == ["match"]
    assert load_receipt_chain([first]).source_link_checks() == ()


def test_a_link_that_cites_an_unknown_digest_is_a_mismatch_and_still_loads(segments):
    first, second = segments
    second["receipt"]["chained_inputs"][0]["source_receipt_sha256"] = "0" * 64
    chain = load_receipt_chain([first, second["receipt"]])
    [check] = chain.source_link_checks()
    assert check.status == "mismatch"
    assert (check.cited_digest, check.source_digest) == ("0" * 64, first["receipt_digest"])
    assert _statuses(chain, [first]) == ["mismatch"]  # nor does an earlier receipt explain it


def test_a_link_to_a_receipt_since_revised_is_superseded_once_the_old_one_is_given(segments):
    first, second = segments
    chain = load_receipt_chain([_revised(first, note="re-measured"), second])
    assert _statuses(chain) == ["mismatch"]  # nothing given proves a revision
    assert _statuses(chain, [first]) == ["superseded"]
    assert _statuses(chain, [load_receipt(first)]) == ["superseded"]
    # Another revision, or the consumer's own receipt, does not explain the cited digest.
    assert _statuses(chain, [_revised(first, note="another"), second]) == ["mismatch"]
    with pytest.raises(ReceiptContractError, match="list of receipts"):
        chain.source_link_checks(first)


def test_a_producer_that_was_not_given_is_missing(segments):
    _, second = segments
    [check] = load_receipt_chain([second]).source_link_checks()
    assert check.status == "missing" and check.source_digest is None


def test_a_redacted_producer_is_compared_only_by_the_digest_its_response_states(segments):
    first, second = segments
    view = agent_receipt_response(first)
    assert _statuses(load_receipt_chain([view, second])) == ["match"]
    bare = load_receipt_chain([view["receipt"], second])
    [check] = bare.source_link_checks()
    assert check.status == "unverifiable" and check.source_digest is None
