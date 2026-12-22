"""Doc pins for the merge-review notes: each test asserts the key phrase a review asked the
docs to state, so a later edit cannot silently drop it."""

from __future__ import annotations

from pathlib import Path

DOCS = Path(__file__).resolve().parents[1] / "docs"


def _doc(name: str) -> str:
    return " ".join((DOCS / name).read_text(encoding="utf-8").split())


def test_module_doc_names_the_occupied_claim_failure_class():
    text = _doc("trading-module-v1.md")
    assert (
        "the attempt fails with failure class `holdout_already_claimed` and an unprefixed "
        '"claimed ..." detail' in text
    )
    assert "fails it with `sealed_partition` and a reason starting `holdout_already_claimed:`" in (
        text
    )
    assert (
        "the attempt fails with failure class `holdout_already_claimed` itself and an "
        'unprefixed "claimed ..." detail' in text
    )


def test_fold_inputs_doc_states_the_two_file_rule():
    text = _doc("trading-fold-inputs.md")
    assert "its snapshot holds only `dated-rows.json` and `dated-rows.jsonl`" in text
    assert "`test_input_snapshot_not_bare_cut`" in text
    decision = _doc("decisions/0348-event-bounded-cuts-and-test-input-tail.md")
    assert "An event-bounded snapshot holds only `dated-rows.json` and `dated-rows.jsonl`" in (
        decision
    )


def test_module_doc_links_fold_inputs_and_names_test_input_tail():
    text = _doc("trading-module-v1.md")
    assert "`test_input_tail` (`days`, `horizon_sessions`)" in text
    assert "[Trading fold inputs](trading-fold-inputs.md)" in text
    assert "(decisions/0348-event-bounded-cuts-and-test-input-tail.md)" in text
    assert "[Trading fold inputs](trading-fold-inputs.md)" in _doc("README.md")


def test_read_surfaces_doc_states_the_dry_run_and_waiver_limits():
    text = " ".join(_doc("trading-read-surfaces.md").split())
    assert "`valid: true` does not mean the plan will lock or activate" in text
    assert "`sealed_holdout.seal_waiver` pins no sealed snapshot, so it has no entry in plan" in (
        text
    )
