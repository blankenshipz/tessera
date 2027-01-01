"""Planned score prerequisites (ADR 0344): a plan may require stored planned diagnostics, from
a named stage and output, before a gate compute or record. Synthetic module, synthetic returns
and placeholder values only."""

from __future__ import annotations

import pytest
from test_score_binding import (  # noqa: F401 - fixture
    LOSING,
    WINNING,
    Bound,
    _clean_modules,
    _connect,
    _example_scoring,
    _read_terms,
    _terms_of,
)

from tessera_control.score_terms import (
    SCORING_TERMS_MISSING,
    UNSCORED_EXCLUDES,
    ScoreTermsRefused,
    periods_digest,
)

# A planted series that clears the bar, and one that does not; both distinct from the gate's.
PLANTED = [
    {"period": f"p{i:02d}", "gross_return": 0.004 + 0.001 * (i % 3), "turnover": 0.1}
    for i in range(60)
]
PLANTED_FLAT = [
    {"period": f"p{i:02d}", "gross_return": -0.002 + 0.001 * (i % 2), "turnover": 0.5}
    for i in range(60)
]
DIAGNOSTICS = [
    {"label": "null_shuffle", "bps_per_turn": 0.0},
    {"label": "planted_signal", "bps_per_turn": 0.0},
]
PREREQUISITES = [
    {"label": "null_shuffle", "stage": "nulls", "output": "out/null.json", "detects_edge": False},
    {
        "label": "planted_signal",
        "stage": "planted",
        "output": "out/planted.json",
        "detects_edge": True,
    },
]


class PathBound(Bound):
    """``Bound`` whose receipt outputs carry paths: ``{(stage key, sha256): path}``."""

    def __init__(self, *args, **kwargs):
        self.paths: dict[tuple[str, str], str] = {}
        super().__init__(*args, **kwargs)

    def _receipt(self, connection, campaign_id):
        verified = super()._receipt(connection, campaign_id)
        if verified is None:
            return None
        for stage in verified.receipt["stages"]:
            for attempt in stage["attempts"]:
                for item in attempt["io"]:
                    path = self.paths.get((stage["stage_key"], item["sha256"]))
                    if item["direction"] == "output" and path is not None:
                        item["path"] = path
        return verified


def _planned(tmp_path, monkeypatch, *, planted=PLANTED, prerequisites=PREREQUISITES):
    scoring = _example_scoring() | {"diagnostics": DIAGNOSTICS}
    if prerequisites is not None:
        scoring["prerequisites"] = prerequisites
    bound = PathBound(tmp_path, monkeypatch, scoring=scoring)
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.other_stages = [
        {"stage_key": "nulls", "outputs": [periods_digest(LOSING)]},
        {"stage_key": "planted", "outputs": [periods_digest(planted)]},
    ]
    bound.paths = {
        ("gate", periods_digest(WINNING)): "out/returns.json",
        ("nulls", periods_digest(LOSING)): "out/null.json",
        ("planted", periods_digest(planted)): "out/planted.json",
    }
    return bound


def _codes(bound: Bound) -> list[str | None]:
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        rows = connection.execute(
            "SELECT outcome, refusal_code FROM research_attempt_score_computes ORDER BY rowid"
        ).fetchall()
    finally:
        connection.close()
    return [row["refusal_code"] or row["outcome"] for row in rows]


def _diagnose(bound: Bound, periods, label: str, key: str):
    stored = bound.score(periods, key=key, role="diagnostic", label=label)
    assert stored.status_code == 201, stored.text
    return stored.json()


def test_plan_without_prerequisites_keeps_digest_and_binding(tmp_path, monkeypatch):
    bound = _planned(tmp_path, monkeypatch, prerequisites=None)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    assert "prerequisites" not in _read_terms(bound).as_dict()
    assert _read_terms(bound).prerequisites == ()
    diagnostic = _diagnose(bound, LOSING, "null_shuffle", "d1")
    assert diagnostic["result"]["diagnostic"] == {
        "label": "null_shuffle",
        "planned": True,
        "source_bound": True,
    }
    gate = bound.score(WINNING, key="g1")
    assert gate.status_code == 201, gate.text
    assert "prerequisites" not in gate.json()["binding"]
    assert set(gate.json()["binding"]) <= {
        "plan_digest",
        "experiment_id",
        "stage_key",
        "split_locks",
        "evidence",
        "declarations",
    }


@pytest.mark.parametrize(
    "prerequisites",
    [
        [{"label": "not_planned", "stage": "nulls", "output": "out/null.json"}],
        [{"label": "null_shuffle", "output": "out/null.json"}],
        [{"label": "null_shuffle", "stage": "nulls"}],
        [{"label": "null_shuffle", "stage": "", "output": "out/null.json"}],
        [{"label": "null_shuffle", "stage": "nulls", "output": ""}],
        [{"label": "null_shuffle", "stage": "nulls", "output": "../null.json"}],
        [{"label": "null_shuffle", "stage": "nulls", "output": " out/null.json"}],
        [{"label": "null_shuffle", "stage": "nulls", "output": "o", "detects_edge": "yes"}],
        [{"label": "null_shuffle", "stage": "nulls", "output": "o", "killed": False}],
        [PREREQUISITES[0], PREREQUISITES[0]],
        [PREREQUISITES[0]] * 9,
        [],
        {"label": "null_shuffle"},
    ],
)
def test_label_must_be_a_planned_diagnostic(monkeypatch, prerequisites):
    scoring = _example_scoring() | {"diagnostics": DIAGNOSTICS, "prerequisites": prerequisites}
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, scoring)
    assert refused.value.code == SCORING_TERMS_MISSING
    assert "scoring.prerequisites" in str(refused.value)
    read = _terms_of(
        monkeypatch,
        _example_scoring() | {"diagnostics": DIAGNOSTICS, "prerequisites": PREREQUISITES},
    )
    assert [item.as_dict() for item in read.prerequisites] == PREREQUISITES
    assert read.as_dict()["prerequisites"] == PREREQUISITES


def test_gate_compute_refused_until_diagnostic_is_stored(tmp_path, monkeypatch):
    bound = _planned(tmp_path, monkeypatch)
    missing = bound.score(WINNING, compute=True)
    assert missing.status_code == 409, missing.text
    assert missing.json()["code"] == "score_prerequisite_missing"
    record = bound.score(WINNING, key="g0")
    assert (record.status_code, record.json()["code"]) == (409, "score_prerequisite_missing")
    null = _diagnose(bound, LOSING, "null_shuffle", "d1")
    assert null["result"]["diagnostic"] == {
        "label": "null_shuffle",
        "planned": True,
        "source_bound": True,
        "source_stage": "nulls",
        "source_output": "out/null.json",
    }
    assert null["result"]["detects_edge"] is False
    still = bound.score(WINNING, compute=True)
    assert still.json()["code"] == "score_prerequisite_missing"
    assert "planted_signal" in still.json()["detail"]
    planted = _diagnose(bound, PLANTED, "planted_signal", "d2")
    assert planted["result"]["detects_edge"] is True
    computed = bound.score(WINNING, compute=True)
    assert computed.status_code == 200, computed.text
    expected = [
        {
            "label": "null_shuffle",
            "score_id": null["id"],
            "result_digest": null["result_digest"],
            "stage_key": "nulls",
            "output": "out/null.json",
        },
        {
            "label": "planted_signal",
            "score_id": planted["id"],
            "result_digest": planted["result_digest"],
            "stage_key": "planted",
            "output": "out/planted.json",
        },
    ]
    assert computed.json()["binding"]["prerequisites"] == expected
    recorded = bound.score(
        WINNING, key="g1", expected_result_digest=computed.json()["result_digest"]
    )
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["binding"]["prerequisites"] == expected
    assert recorded.json()["plan_computes_before"] == 1
    # Both refused computes were recorded; the refused records were not.
    assert _codes(bound) == ["score_prerequisite_missing", "score_prerequisite_missing", "computed"]


def test_failed_condition_refuses_compute_and_record(tmp_path, monkeypatch):
    bound = _planned(tmp_path, monkeypatch, planted=PLANTED_FLAT)
    _diagnose(bound, LOSING, "null_shuffle", "d1")
    flat = _diagnose(bound, PLANTED_FLAT, "planted_signal", "d2")
    assert flat["result"]["detects_edge"] is False
    computed = bound.score(WINNING, compute=True)
    assert (computed.status_code, computed.json()["code"]) == (409, "score_prerequisite_failed")
    recorded = bound.score(WINNING, key="g1")
    assert (recorded.status_code, recorded.json()["code"]) == (409, "score_prerequisite_failed")
    assert _codes(bound) == ["score_prerequisite_failed"]


def test_ad_hoc_or_unbound_diagnostic_does_not_satisfy(tmp_path, monkeypatch):
    bound = _planned(tmp_path, monkeypatch)
    _diagnose(bound, PLANTED, "planted_signal", "d0")
    # Planned label, but the returns come from another stage and output.
    elsewhere = _diagnose(bound, WINNING, "null_shuffle", "d1")
    assert elsewhere["result"]["diagnostic"]["source_stage"] == "gate"
    assert elsewhere["result"]["diagnostic"]["source_output"] == "out/returns.json"
    # Planned label, but the returns are not an output of the run.
    unbound = _diagnose(bound, PLANTED_FLAT, "null_shuffle", "d2")
    assert unbound["result"]["diagnostic"]["source_bound"] is False
    assert unbound["result"]["diagnostic"]["source_stage"] is None
    # The same label with no campaign is ad hoc.
    ad_hoc = bound.score(
        LOSING,
        key="d3",
        role="diagnostic",
        label="null_shuffle",
        bps_per_turn=0.0,
        campaign_id=None,
    )
    assert ad_hoc.status_code == 201, ad_hoc.text
    assert ad_hoc.json()["result"]["diagnostic"]["planned"] is False
    refused = bound.score(WINNING, compute=True)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_prerequisite_missing")
    assert "null_shuffle" in refused.json()["detail"]


def test_unscored_plan_excludes_prerequisites(monkeypatch):
    assert "prerequisites" in UNSCORED_EXCLUDES
    base = {key: value for key, value in _example_scoring().items() if key not in UNSCORED_EXCLUDES}
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, base | {"unscored": True, "prerequisites": PREREQUISITES})
    assert refused.value.code == SCORING_TERMS_MISSING
    assert "scoring.unscored" in str(refused.value)
