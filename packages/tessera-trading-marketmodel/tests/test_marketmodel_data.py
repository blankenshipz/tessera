"""Token and label alignment, and the gate that keeps real data out."""

from __future__ import annotations

import random
from dataclasses import replace
from functools import lru_cache
from types import SimpleNamespace

import pytest
from tessera_trading_book import PlannerConfig
from tessera_trading_marketmodel import (
    Admission,
    MarketModelRefused,
    MarketModelSpec,
    ParityEvidence,
    admission,
    admit_panel,
    align_day,
    align_targets,
    align_tokens,
    check_batch,
    check_sessions,
    day_batch,
    is_synthetic,
    model_code_digest,
    recorded_flips,
    require_zero_flip_parity,
    token_batch,
    training_batch,
)
from tessera_trading_panel import (
    TOKEN_FIELDS,
    SynthSpec,
    build_batch,
    build_multi_label_series,
    planted_final_returns,
    synthesize,
    token_definition_digest,
)
from tessera_trading_parity import ParitySpec, create_history, spec_digest
from tessera_trading_parity import record as parity_record
from tessera_trading_parity.reference_model import reference_model

PARITY = ParitySpec("marketmodel-test", 1e-9, 0)
HARDWARE = {"device": "cpu"}
A, B = "a" * 64, "b" * 64


@lru_cache
def _panel():
    return synthesize(SynthSpec(seed=24, sessions=80, names=14))


@lru_cache
def _rows():
    return build_batch(_panel(), _panel().sessions[:30])


def _refused(call, *args, **kwargs) -> str:
    with pytest.raises(MarketModelRefused) as refused:
        call(*args, **kwargs)
    return refused.value.reason


def _align(rows, **changes):
    panel = _panel()
    given = {"as_of": panel.as_of, "calendar": panel.sessions, **changes}
    return align_tokens(rows, given.pop("sessions", panel.sessions[:30]), **given)


def _edited(session_index: int, **changes):
    """The rows with one field of one row changed; ``None`` removes it."""
    session = _panel().sessions[session_index]
    first, *others = _rows()[session]
    row = {k: v for k, v in {**first, **changes}.items() if v is not None}
    return {**_rows(), session: [row, *others]}


# -- tokens --------------------------------------------------------------------------------


def test_the_grid_holds_the_panel_rows_and_nothing_for_absent_stocks():
    batch = _align(_rows())
    days, stocks, width = batch.shape
    assert (days, width) == (30, len(TOKEN_FIELDS)) and stocks == len(batch.entities) > 0
    assert batch.entities == tuple(sorted(batch.entities))
    assert batch.data_label == "synthetic" and batch.token_digest == token_definition_digest()
    for session, rows in _rows().items():
        day = batch.session_index[session]
        held = {row["entity"]: row for row in rows}
        for entity, column in batch.entity_index.items():
            row = held.get(entity, {})
            if all(name in row for name in TOKEN_FIELDS):
                assert batch.mask[day][column]
                assert batch.values[day][column] == tuple(row[name] for name in TOKEN_FIELDS)
            else:
                assert not batch.mask[day][column] and not any(batch.values[day][column])
    assert any(map(any, batch.mask)) and not all(map(all, batch.mask))


def test_row_and_session_order_change_nothing():
    rng = random.Random(3)
    days = list(_rows().items())
    rng.shuffle(days)
    shuffled = {session: rng.sample(rows, len(rows)) for session, rows in days}
    assert _align(shuffled) == _align(_rows())
    assert _align(shuffled).digest == _align(_rows()).digest


def test_a_served_day_is_the_batch_row_of_that_day():
    panel, batch = _panel(), token_batch(_panel())
    for session in (panel.sessions[0], panel.sessions[20], panel.sessions[-1]):
        day, row = day_batch(panel, session), batch.session_index[session]
        for entity, index in day.entity_index.items():
            column = batch.entity_index[entity]
            assert day.mask[0][index] == batch.mask[row][column]
            assert day.values[0][index] == batch.values[row][column]
        assert sum(day.mask[0]) == sum(batch.mask[row])


def test_a_stock_that_lacks_a_token_is_absent_and_listed():
    batch = _align(_edited(20, volume_ratio=None))
    session, entity = _panel().sessions[20], _rows()[_panel().sessions[20]][0]["entity"]
    assert (session, entity) in batch.incomplete
    assert not batch.mask[20][batch.entity_index[entity]]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"close": 101.5}, "token_not_invariant"),
        ({"adj_close": 101.5}, "token_not_invariant"),
        ({"signal": 0.1}, "token_not_invariant"),
        ({"session": "2024-01-02"}, "session_misaligned"),
        ({"known_at": "2030-01-01T00:00:00Z"}, "token_lookahead"),
        ({"decision_time": "2024-01-03T01:00:00Z"}, "session_misaligned"),
        ({"decision_time": "2099-01-01T00:00:00Z"}, "token_lookahead"),
        ({"decision_time": "2024-01-03"}, "time_malformed"),
        ({"range": float("nan")}, "value_invalid"),
        ({"data_label": "other"}, "data_label_mixed"),
        ({"entity": ""}, "row_invalid"),
    ],
)
def test_a_bad_row_is_refused(changes, reason):
    assert _refused(_align, _edited(20, **changes)) == reason


def test_a_repeated_row_is_refused():
    session = _panel().sessions[20]
    rows = _rows()[session]
    assert _refused(_align, {**_rows(), session: [*rows, rows[0]]}) == "row_repeated"


def test_missing_skipped_and_disordered_sessions_are_refused():
    days, rows = _panel().sessions, _rows()
    assert _refused(_align, {d: rows[d] for d in days[:29]}) == "session_missing"
    assert _refused(_align, rows, sessions=days[:29]) == "session_misaligned"
    gap = (*days[:10], *days[11:30])
    assert _refused(_align, {d: rows[d] for d in gap}, sessions=gap) == "session_misaligned"
    assert _refused(check_sessions, days[:3][::-1]) == "session_misaligned"
    assert _refused(check_sessions, (days[0], days[0])) == "session_misaligned"
    assert _refused(check_sessions, ()) == "session_missing"
    assert _refused(check_sessions, ("2023-12-29",), days) == "session_misaligned"


def test_tokens_decided_after_the_cut_or_of_another_definition_are_refused():
    early = _panel().decision_time(_panel().sessions[28])
    assert _refused(_align, _rows(), as_of=early) == "token_lookahead"
    assert _refused(_align, _rows(), token_digest=A) == "token_digest_mismatch"


def test_a_served_day_can_be_held_to_an_outside_clock():
    panel, session = _panel(), _panel().sessions[20]
    rows, decided = _rows()[session], panel.decision_time(session)
    assert align_day(session, rows) == align_day(session, rows, as_of=decided)
    later = panel.decision_time(panel.sessions[21])
    assert align_day(session, rows, as_of=later).as_of == later
    early = panel.decision_time(panel.sessions[19])
    assert _refused(align_day, session, rows, as_of=early) == "token_lookahead"
    assert align_day(session, [], as_of=early).as_of == early


# -- labels --------------------------------------------------------------------------------


@lru_cache
def _labels():
    panel = _panel()
    finals = planted_final_returns(panel)
    days = panel.sessions[40:50]
    return {h: build_multi_label_series(panel, days, h, final_returns=finals) for h in (1, 5)}


def _targets(labels=None, **changes):
    panel = _panel()
    batch = token_batch(panel, panel.sessions[40:50])
    return align_targets(batch, labels or _labels(), calendar=panel.sessions, **changes)


def test_labels_land_on_their_stock_and_session():
    targets = _targets()
    for horizon in (1, 5):
        assert targets.count(horizon) > 0 and targets.not_matured[horizon] == ()
        for session, item in _labels()[horizon].items():
            row = targets.sessions.index(session)
            for label in item.labels:
                column = targets.entities.index(label.entity)
                if targets.mask[horizon][row][column]:
                    assert targets.values[horizon][row][column] == label.value
    assert targets.values[1] != targets.values[5]


def test_a_label_that_has_not_matured_is_refused():
    panel = _panel()
    days = panel.sessions[40:50]
    batch = token_batch(panel, days, as_of=panel.decision_time(days[-1]))
    assert _refused(align_targets, batch, _labels(), calendar=panel.sessions) == "label_lookahead"
    late = token_batch(panel, days)
    early = panel.decision_time(days[-1])
    assert _refused(align_targets, late, _labels(), calendar=panel.sessions, as_of=early) == (
        "token_lookahead"
    )


def test_misaligned_labels_are_refused():
    labels, days = _labels(), _panel().sessions[40:50]
    short = {**labels, 5: {d: labels[5][d] for d in days[1:]}}
    assert _refused(_targets, short) == "label_session_missing"
    assert _targets(short, not_matured={5: [days[0]]}).not_matured[5] == (days[0],)
    assert _refused(_targets, labels, not_matured={5: [days[0]]}) == "label_misaligned"
    assert _refused(_targets, {1: labels[1]}) == "horizon_unsupported"
    assert _refused(_targets, {1: labels[5], 5: labels[5]}) == "label_misaligned"
    moved = {**labels[1], days[0]: labels[1][days[1]]}
    assert _refused(_targets, {**labels, 1: moved}) == "label_misaligned"
    item = labels[1][days[0]]
    wrong_exit = replace(item.labels[0], exit_session=days[5])
    held = replace(item, labels=(wrong_exit, *item.labels[1:]))
    assert _refused(_targets, {**labels, 1: {**labels[1], days[0]: held}}) == "label_misaligned"
    twice = replace(item, labels=(item.labels[0], *item.labels))
    assert _refused(_targets, {**labels, 1: {**labels[1], days[0]: twice}}) == "label_misaligned"
    real = replace(item, labels=(replace(item.labels[0], data_label=None),))
    assert _refused(_targets, {**labels, 1: {**labels[1], days[0]: real}}) == "data_label_mixed"


def test_a_training_batch_uses_only_labels_matured_by_its_cut():
    panel = _panel()
    days = panel.sessions[40:54]
    as_of = panel.decision_time(days[-1])
    batch, targets = training_batch(
        panel, days, as_of=as_of, final_returns=planted_final_returns(panel)
    )
    assert batch.sessions == targets.sessions == days
    # The window of session t closes at the decision time of t + 1 + horizon.
    assert targets.not_matured == {1: days[-2:], 5: days[-6:]}
    for horizon in (1, 5):
        assert targets.count(horizon) > 0
        for row, session in enumerate(days):
            matured = session not in targets.not_matured[horizon]
            assert any(targets.mask[horizon][row]) is matured


def test_a_session_without_any_label_still_waits_for_its_window():
    # Too early for a beta, so every stock is excluded; that is no outcome before the window closes.
    panel = _panel()
    days = panel.sessions[5:15]
    _, targets = training_batch(panel, days, as_of=panel.decision_time(days[-1]))
    assert targets.count(5) == 0
    assert targets.not_matured == {1: days[-2:], 5: days[-6:]}


# -- admission -----------------------------------------------------------------------------


def _real():
    """The synthetic panel stripped of its label: to the gate, real data."""
    return replace(_panel(), label=None, truth=None, sources=({"connector_id": "vendor.x"},))


def test_a_synthetic_panel_is_admitted_with_or_without_its_planted_truth():
    panel = _panel()
    for purpose in ("training", "evaluation"):
        found = admit_panel(panel, purpose=purpose, synthetic=True)
        assert (found.panel_digest, found.data_label) == (panel.digest, "synthetic")
    assert is_synthetic(panel.truncated(panel.sessions[40]))
    assert _refused(admit_panel, panel, purpose="live") == "purpose_unknown"
    assert _refused(admit_panel, {"label": "synthetic"}, purpose="training") == "panel_invalid"


def test_a_synthetic_claim_the_panel_contradicts_is_refused():
    contradicted = "synthetic_marker_contradicted"
    panel, real = _panel(), _real()
    assert _refused(admit_panel, real, purpose="training", synthetic=True) == contradicted
    assert _refused(admit_panel, panel, purpose="training", synthetic=False) == contradicted
    vendor = {"connector_id": "vendor.x", "licence_label": "licensed"}
    for sources in ((vendor,), (*panel.sources, vendor), ()):
        relabelled = replace(panel, sources=sources)
        assert _refused(admit_panel, relabelled, purpose="training") == contradicted


def test_real_data_without_parity_evidence_never_reaches_a_batch():
    for purpose in ("training", "evaluation"):
        assert _refused(admit_panel, _real(), purpose=purpose) == "parity_required"
    session = _panel().sessions[40]
    for call, *given in ((training_batch,), (token_batch,), (token_batch, [session])):
        assert _refused(call, _real(), *given) == "parity_required"
    assert _refused(day_batch, _real(), session) == "parity_required"


def test_every_batch_of_a_panel_carries_its_admission():
    panel = _panel()
    batch, targets = training_batch(panel, panel.sessions[40:50])
    assert batch.admission == targets.admission == admit_panel(panel, purpose="training")
    assert batch.admission.mode == "synthetic"
    assert check_batch(batch, targets) == batch.admission
    empty = token_batch(panel, panel.sessions[:2])
    assert empty.entities == () and check_batch(empty).panel_digest == panel.digest


def test_real_rows_give_no_batch_that_labels_or_training_accept():
    """The way around the gate: align real rows directly, then dress the batch up as synthetic."""
    panel, real = _panel(), _real()
    days = panel.sessions[40:50]
    rows = build_batch(real, days)
    given = {"as_of": real.as_of, "calendar": real.sessions}
    admitted = admit_panel(panel, purpose="training")
    # Rows without the synthetic label are refused under a synthetic panel's admission.
    assert _refused(align_tokens, rows, days, **given, admission=admitted) == "data_label_mixed"

    def reason(batch):
        found = _refused(align_targets, batch, _labels(), calendar=panel.sessions)
        assert _refused(check_batch, batch) == found
        return found

    bare = align_tokens(rows, days, **given)
    assert bare.data_label is None and reason(bare) == "admission_required"
    assert reason(replace(bare, data_label="synthetic")) == "admission_required"
    assert reason(replace(bare, admission=admitted)) == "data_label_mixed"
    dressed = replace(bare, data_label="synthetic", admission=admitted)
    assert reason(dressed) == "batch_invalid"
    # Synthetic rows without their panel have no admission either.
    assert reason(align_tokens(build_batch(panel, days), days, **given)) == "admission_required"


def test_only_the_gate_issues_an_admission():
    panel = _panel()
    batch = token_batch(panel, panel.sessions[40:50])
    held = batch.admission
    by_hand = Admission(panel.digest, "synthetic", "training")
    assert by_hand == held  # the same statement, but nobody checked it
    for forged in (None, by_hand, replace(held, panel_digest=A), replace(held, mode="real"), {}):
        changed = replace(batch, admission=forged)
        assert _refused(check_batch, changed) == "admission_required"
        if forged is not None:
            assert _refused(_align, _rows(), admission=forged) == "admission_required"


def test_targets_must_be_admitted_and_of_the_same_panel():
    panel = _panel()
    days = panel.sessions[40:50]
    batch, targets = training_batch(panel, days)
    assert _refused(check_batch, batch, replace(targets)) == "batch_invalid"
    assert _refused(check_batch, batch, {}) == "batch_invalid"
    other = panel.truncated(panel.sessions[60])
    assert _refused(check_batch, batch, training_batch(other, days)[1]) == "admission_required"


@pytest.fixture(scope="module")
def draft():
    """One passing draft, of the reference model. The tests give it the digests they need."""
    return parity_record.build_record(
        PARITY,
        model_factory=reference_model,
        panel=_panel(),
        code_digest=A,
        hardware=HARDWARE,
        planner=PlannerConfig(cost_bps_per_side=5.0),
    ).payload


def _evidence(tmp_path, draft, horizon, *, spec=None, **figures) -> ParityEvidence:
    code = model_code_digest(A, spec or MarketModelSpec(), horizon, B)
    payload = {**draft, "code_digest": code, **figures}
    payload["blocked_by"] = parity_record._blocked_by(payload, PARITY)
    payload["classification"] = parity_record._classification(payload)
    payload["verdict"] = "blocked" if payload["blocked_by"] else "pass"
    history = tmp_path / f"h{horizon}-{len(list(tmp_path.iterdir()))}.jsonl"
    create_history(history)
    record = parity_record.append_run(history, parity_record._sealed(payload))
    return ParityEvidence(record, history, A, B, HARDWARE, spec_digest(PARITY))


def test_real_training_stays_closed_even_with_complete_parity_evidence(tmp_path, draft):
    parity = {h: _evidence(tmp_path, draft, h) for h in (1, 5)}
    assert set(require_zero_flip_parity(MarketModelSpec(), parity)) == {1, 5}
    for purpose in ("training", "evaluation"):
        with pytest.raises(MarketModelRefused) as refused:
            admit_panel(_real(), purpose=purpose, parity=parity)
        assert refused.value.reason == "real_training_closed"
        assert "baseline qualification" in refused.value.detail


def test_parity_evidence_must_be_for_this_very_model(tmp_path, draft):
    good = {h: _evidence(tmp_path, draft, h) for h in (1, 5)}

    def reason(parity, spec=None):
        return _refused(admit_panel, _real(), purpose="training", parity=parity, spec=spec)

    assert reason({1: good[1]}) == "parity_required"
    assert reason({1: good[5], 5: good[1]}) == "parity_code_changed"
    assert reason(good, MarketModelSpec(n_layers=3)) == "parity_code_changed"
    other = {h: replace(item, weights_digest=A) for h, item in good.items()}
    assert reason(other) == "parity_code_changed"
    assert reason({**good, 5: other[5]}) == "parity_required"
    moved = {h: replace(item, hardware={"device": "gpu"}) for h, item in good.items()}
    assert reason(moved) == "parity_hardware_changed"
    looser = {h: replace(item, expected_spec_digest=A) for h, item in good.items()}
    assert reason(looser) == "parity_spec_changed"
    unpinned = {h: replace(item, expected_spec_digest=None) for h, item in good.items()}
    assert reason(unpinned) == "parity_required"
    lost = {h: replace(item, history=tmp_path / "absent") for h, item in good.items()}
    assert reason(lost) == "parity_history_missing"


def test_a_blocked_record_is_refused(tmp_path, draft):
    comparison = {**draft["comparison"], "max_abs_difference": 1.0}
    comparison["train_serve_bitwise_equal"] = False
    parity = {h: _evidence(tmp_path, draft, h, comparison=comparison) for h in (1, 5)}
    assert _refused(admit_panel, _real(), purpose="training", parity=parity) == "parity_blocked"


def test_flips_are_counted_again_whatever_the_verdict_says(tmp_path, draft, monkeypatch):
    assert recorded_flips(draft) == 0
    first, *others = draft["perturbations"]
    comparison, *rest = first["comparisons"]
    flipped = {
        "flips": {**draft["flips"], "count": 2},
        "comparison": {
            **draft["comparison"],
            "rerun_flips": {**draft["comparison"]["rerun_flips"], "total": 3},
        },
        "perturbations": [
            {**first, "comparisons": [{**comparison, "flips": 4}, *rest]},
            *others,
        ],
    }
    for name, count in (("flips", 2), ("comparison", 3), ("perturbations", 4)):
        payload = {**draft, name: flipped[name]}
        assert recorded_flips(payload) == count
        parity = {h: _evidence(tmp_path, draft, h) for h in (1, 5)}
        with monkeypatch.context() as patch:
            # A hook that let the record through would still not open the gate.
            passed = SimpleNamespace(payload=payload)
            patch.setattr(admission, "require_parity_pass", lambda *a, _p=passed, **k: _p)
            assert _refused(admit_panel, _real(), purpose="training", parity=parity) == (
                "parity_flips"
            )
    empty = {**draft, "flips": {**draft["flips"], "compared": 0}}
    assert _refused(recorded_flips, empty) == "parity_nothing_compared"
