"""Trading parity: the batch and single-date feature builders agree exactly, and a planted
disagreement is reported as a pipeline defect."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()  # the book imports it
ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-parity",
    "tessera-trading-panel",
    "tessera-trading-forecast",
    "tessera-trading-book",
    "tessera-trading-historicaldata",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_panel import Panel, PanelRefused, SynthSpec, synthesize  # noqa: E402
from tessera_trading_panel.features import build_batch, build_single_date  # noqa: E402
from tessera_trading_parity.spec import ParityRefused  # noqa: E402

control = importlib.import_module("tessera_trading_parity.tabular_control")


@pytest.fixture(scope="module")
def panel() -> Panel:
    return synthesize(SynthSpec(seed=7))


def _around_events(panel: Panel) -> list[str]:
    """The sessions before, on and after each planted split, dividend and restatement."""
    chosen: set[int] = set()
    for event in panel.truth["events"]:
        if event["kind"] in ("split", "dividend", "restatement"):
            at = panel.index(event["session"])
            chosen.update((at - 1, at, at + 1))
    assert len(chosen) > 6
    return [panel.sessions[index] for index in sorted(chosen)]


@pytest.mark.parametrize("spec", [SynthSpec(seed=7), SynthSpec(seed=11, sessions=90, names=16)])
def test_the_builders_agree_on_every_session(spec):
    panel = synthesize(spec)
    result = control.tabular_control(panel)
    assert result.mismatches == ()
    assert result.agreed and result.classification == "ok" and result.action is None
    assert result.sessions_checked == panel.sessions
    rows = build_batch(panel)
    assert result.rows_compared == sum(map(len, rows.values())) > spec.sessions


def test_a_subset_and_any_order_of_sessions_agree(panel):
    subset = _around_events(panel)
    forward = control.tabular_control(panel, subset)
    assert forward.agreed and forward.sessions_checked == tuple(subset)
    shuffled = subset[1::2] + subset[::2]
    for order in (subset[::-1], shuffled, iter(subset)):
        assert control.tabular_control(panel, order) == forward
    # A session's rows do not depend on which other sessions were asked for.
    whole = build_batch(panel)
    assert repr(build_batch(panel, subset)) == repr({s: whole[s] for s in subset})


def test_builder_options_reach_both_builders(panel):
    sessions = panel.sessions[-3:]
    every_field = control.tabular_control(panel, sessions).batch_digest
    result = control.tabular_control(panel, sessions, fields=iter(["total_return"]))
    assert result.agreed and result.batch_digest != every_field


def _drop_row(rows):
    del rows[2]


def _add_row(rows):
    rows.append({**rows[-1], "entity": "synthetic:zz"})


def _swap_rows(rows):
    rows[0], rows[1] = rows[1], rows[0]


def _nudge_weight(rows):
    rows[2]["weight"] += 2**-50


def _drop_field(rows):
    del rows[2]["weight"]


def _add_field(rows):
    rows[2]["extra"] = 1.0


def _reorder_fields(rows):
    rows[2]["weight"] = rows[2].pop("weight")


@pytest.mark.parametrize(
    ("change", "code", "field"),
    [
        (_drop_row, "row_missing_in_single", None),
        (_add_row, "row_missing_in_batch", None),
        (_swap_rows, "row_order_differs", None),
        (_nudge_weight, "value_differs", "weight"),
        (_drop_field, "field_missing_in_single", "weight"),
        (_add_field, "field_missing_in_batch", "extra"),
        (_reorder_fields, "field_order_differs", None),
    ],
)
def test_one_planted_difference_is_one_coded_pipeline_defect(
    panel, monkeypatch, change, code, field
):
    sessions = panel.sessions[-3:]

    def perturbed(panel, session, **kwargs):
        rows = build_single_date(panel, session, **kwargs)
        if session == sessions[1]:
            change(rows)
        return rows

    monkeypatch.setattr(control, "build_single_date", perturbed)
    result = control.tabular_control(panel, sessions)
    assert not result.agreed
    assert result.classification == "pipeline_defect"
    assert result.action == "pipeline_defect_fix_before_baseline_lock"
    (mismatch,) = result.mismatches
    assert (mismatch.code, mismatch.session, mismatch.field) == (code, sessions[1], field)
    assert mismatch.batch != mismatch.single


def test_signed_zero_is_a_difference(panel, monkeypatch):
    session = panel.sessions[-1]

    def with_weight(rows, zero):
        rows[0]["weight"] = zero
        return rows

    monkeypatch.setattr(
        control,
        "build_batch",
        lambda p, s, **k: {session: with_weight(build_single_date(p, session, **k), 0.0)},
    )
    monkeypatch.setattr(
        control,
        "build_single_date",
        lambda p, s, **k: with_weight(build_single_date(p, s, **k), -0.0),
    )
    (mismatch,) = control.tabular_control(panel, [session]).mismatches
    assert (mismatch.code, mismatch.batch, mismatch.single) == ("value_differs", "0.0", "-0.0")


def test_a_lost_session_or_a_one_sided_refusal_is_a_pipeline_defect(panel, monkeypatch):
    sessions = panel.sessions[-2:]
    with monkeypatch.context() as patch:
        patch.setattr(control, "build_batch", lambda p, s, **k: build_batch(p, s[:1], **k))
        result = control.tabular_control(panel, sessions)
    assert result.classification == "pipeline_defect"
    codes = {mismatch.code for mismatch in result.mismatches}
    assert codes == {"session_keys_differ", "row_missing_in_batch"}

    def refuses(panel, session, **kwargs):
        raise PanelRefused("value_invalid", session)

    monkeypatch.setattr(control, "build_single_date", refuses)
    result = control.tabular_control(panel, sessions)
    assert [m.code for m in result.mismatches] == ["single_refused"] * 2
    assert result.classification == "pipeline_defect"


def test_bad_requests_are_refused_not_reported_as_defects(panel):
    session = panel.sessions[-1]
    for sessions, code in (([session, session], "session_repeated"), (["x"], "session_unknown")):
        with pytest.raises(PanelRefused) as refused:
            control.tabular_control(panel, sessions)
        assert refused.value.code == code
    with pytest.raises(ParityRefused) as empty:
        control.tabular_control(panel, [])
    assert empty.value.code == "nothing_compared"
