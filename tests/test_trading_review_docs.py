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
