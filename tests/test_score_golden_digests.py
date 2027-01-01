"""A plan without the gate-statistics terms scores to exactly the bytes it did before them.

``GOLDEN`` was computed at 414b25b6, before ``scoring.cost``, ``stress``, ``capacity``,
``min_dsr_probability``, ``effective_trials``, ``concentration``, the slice tests and
``trial_count`` were read by core. A stored score's digest must never move. Synthetic only."""

from __future__ import annotations

import pytest
from test_score_binding import (  # noqa: F401 - _clean_modules is an autouse fixture
    CRITERION,
    LOSING,
    PLAN_DECLARATION,
    POSITIVE,
    WINNING,
    Bound,
    _clean_modules,
    _example_scoring,
    _read_terms,
    _stage_declaration,
)

from tessera_control.attempt_ledger import score_result_as_dict
from tessera_control.attempt_ledger_commands import _DIGESTED
from tessera_control.score_terms import declaration_digest, periods_digest, series_digest
from tessera_control.scoring_harness import CostModel, StatisticCriterion, score_period_returns
from tessera_control.store import canonical_digest

REFERENCED = [
    row | {"reference_return": 0.001 * (i % 4 - 1), "reference_scale": 0.5 + 0.1 * (i % 2)}
    for i, row in enumerate(WINNING)
]
BLOCKED = {**CRITERION, "name": "other_statistic", "block_size": 4, "kill_when": "estimate_le"}
DECLARED = _stage_declaration("gate")
# case -> (extra scoring terms, periods, extra request keys, digests the producer also outputs)
CASES = {
    "plain": ({}, WINNING, {}, []),
    "killed": ({}, LOSING, {}, []),
    "criteria": (
        {"criteria": [dict(CRITERION), BLOCKED]},
        WINNING,
        {"evidence_series": {"example_statistic": POSITIVE, "other_statistic": POSITIVE}},
        [series_digest(name, POSITIVE) for name in ("example_statistic", "other_statistic")],
    ),
    "declarations": (
        {"declarations": [dict(PLAN_DECLARATION)]},
        WINNING,
        {"declarations": [DECLARED]},
        [declaration_digest(DECLARED)],
    ),
    "reference_adjusted": ({"series": {"kind": "reference_adjusted"}}, REFERENCED, {}, []),
    "gate_stage": ({"gate_stage": "gate"}, WINNING, {}, []),
    "diagnostic": (
        {"diagnostics": [{"label": "high_cost", "bps_per_turn": 99.0}]},
        WINNING,
        {"role": "diagnostic", "label": "high_cost"},
        [],
    ),
}
GOLDEN: dict[str, dict[str, str]] = {
    "plain": {
        "result": "c262428d126a5a28d92f52f35a47f460e3291db50b76b51b1e4b332a794a76e5",
        "input_digest": "b8411d8b85a1f00ba47d12adde0dd2709d30535faa0b2bf1e2750e2829259a90",
        "result_digest": "a23ec89ce6f9df826b38bc417c387b904d7831fff65b6d15267c3887270e7e24",
        "terms": "681ad06e444c78504dc6e1d73db34a9e0affadd07abc0a84422f655d6bdcb5a5",
    },
    "killed": {
        "result": "6d9d5d43cb3ee67fb7b1180a14417cf3f419c07db743221db776b4aba688cb86",
        "input_digest": "119068e289551cdcddab74ca81301054a40a9015016d4e48d1853a537be4188b",
        "result_digest": "855f40848d880bb97e1420061d559ea3945fc35519641ed3cde83bbf95214bea",
        "terms": "681ad06e444c78504dc6e1d73db34a9e0affadd07abc0a84422f655d6bdcb5a5",
    },
    "criteria": {
        "result": "70e47e5139d6c477635cc3d44c061a0503a3b927228e2d9605452c8182b722ee",
        "input_digest": "2ac324f5622b0c37b81f9da8a9a51adeb2dd6ee32fc600dbd7eefb86fbd12324",
        "result_digest": "1cf80c26366c866bb1fa6394a42f34a6cf0e1b991bec825f48a344c4d907c74a",
        "terms": "76b5b82db2e84f1a9d6517e20d24e062e91077baa5800c7d5d73e3fc0d6ab455",
    },
    "declarations": {
        "result": "c262428d126a5a28d92f52f35a47f460e3291db50b76b51b1e4b332a794a76e5",
        "input_digest": "bc62297969b0c2f4978972e1ff88a58e4619f74b62226727cae4e90bf057a7fb",
        "result_digest": "5acb78538bcee5560b56e486bfcf4167dc7974793abc190706a04562ad782e87",
        "terms": "c08614b00800d7aabdc55f26d7c486e5918e36a2a0947b83b35eb9184db4f174",
    },
    "reference_adjusted": {
        "result": "a2edea2c5ad5dd5818a38f5b380b1327e52314e073e665e992caf01cebcc6053",
        "input_digest": "3e4045e8ec7d3377df00c9335d95133c27c627db7752c169c6ff3f9841a3f215",
        "result_digest": "a87cbdbac3582187d1982d64476c3dc0b5f6d29344b4b62234bd7779d8df7c7c",
        "terms": "ac6f67e8eb3fefff493d32e0d8fcf3151e5f821eef5ca4180a681027b9c64493",
    },
    "gate_stage": {
        "result": "c262428d126a5a28d92f52f35a47f460e3291db50b76b51b1e4b332a794a76e5",
        "input_digest": "e7b54cabe06f61a6025839f9bc0af4cb872ad04f39ed1be0c228addd8c9e4ae8",
        "result_digest": "3bccbf97579237d039d331ee5840454a39d0434dff243982f68c650729d3a3a0",
        "terms": "87398e2f32d9d19380dd6193631734c3fb6197fdcf3afa09ff9db20c5c93b394",
    },
    "diagnostic": {
        "result": "32eab64a9b9b19c121c7c825d941a2324fbc01936f4d91a5527aad99e2ee9ba0",
        "input_digest": "18e1b0c4955e467b24caaf34f04b2d8f4bed6fc7c8223f587578b0d7d3c441f1",
        "result_digest": "f91e8655a4a06dd92ab4a4d32a4f62a1c007e848293835949f490f62753f3fc5",
        "terms": "57ac78f7a23360bdedbde54810630d5306eb718453c551114ab17c2204ff38af",
    },
}
HARNESS_GOLDEN: dict[str, str] = {
    "gate": "eb17e58d4731caab21378de7d2cd44e4a61599584613d7d92e582625d864774e",
    "reference": "bae3ed8d9e8a3e9012878dac3b4d4a98a7207f02272d55172415cef5ba431563",
    "criteria": "d673dd55dfd106930f32645eb5dddae7aefcf4c69bd917acd85e4d54cc2e5ea6",
    "diagnostic": "67f70dcdc82247f55eb9df17f151fd51eebb0b39aee6653550aacbd99135678f",
}


def _observed(tmp_path, monkeypatch, case):
    """The digests of one case, with the random ids (campaign, program, experiment) replaced
    by fixed text; everything else in the digested body is deterministic."""
    extra, periods, request, outputs = CASES[case]
    bound = Bound(tmp_path, monkeypatch, scoring=_example_scoring() | extra)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    bound.receipt_outputs = [periods_digest(periods), *outputs]
    computed = bound.score(periods, compute=True, **request)
    assert computed.status_code == 200, computed.text
    body = computed.json()
    recorded = bound.score(periods, expected_result_digest=body["result_digest"], **request)
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["result_digest"] == body["result_digest"]
    assert body["result_digest"] == canonical_digest({name: body[name] for name in _DIGESTED})
    fixed = {name: body[name] for name in _DIGESTED} | {"campaign_id": "c", "program_id": "p"}
    if fixed["binding"] is not None:
        fixed["binding"] = fixed["binding"] | {"experiment_id": "e"}
    terms = _read_terms(bound).as_dict() | {"experiment_id": "e"}
    return {
        "result": canonical_digest(body["result"]),
        "input_digest": body["input_digest"],
        "result_digest": canonical_digest(fixed),
        "terms": canonical_digest(terms),
    }


def _harness(case):
    kwargs = {"cost_model": CostModel(5.0), "n_resamples": 60, "seed": 7, "n_trials": 3}
    rows = WINNING
    if case == "reference":
        rows, kwargs["series"] = REFERENCED, "reference_adjusted"
    if case == "criteria":
        criterion = StatisticCriterion("x", "mean", 0.9, None, "interval_low_le", 0.0)
        kwargs["criteria"] = [(criterion, [row["value"] for row in POSITIVE])]
    if case == "diagnostic":
        kwargs |= {"role": "diagnostic", "n_trials": None}
    return canonical_digest(score_result_as_dict(score_period_returns(rows, **kwargs)))


@pytest.mark.parametrize("case", list(CASES))
def test_a_plan_without_the_new_terms_scores_to_the_same_bytes(tmp_path, monkeypatch, case):
    assert _observed(tmp_path, monkeypatch, case) == GOLDEN[case]


@pytest.mark.parametrize("case", ["gate", "reference", "criteria", "diagnostic"])
def test_the_harness_result_is_unchanged_without_the_new_terms(case):
    assert _harness(case) == HARNESS_GOLDEN[case]
