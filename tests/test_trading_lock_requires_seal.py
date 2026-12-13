"""A LOCKED plan must seal its holdout: the instance-config hook refuses a locked plan whose
``sealed_holdout.snapshot`` is null unless the plan sets ``sealed_holdout.seal_waiver``.
Stored plans still parse; a plan without the waiver keeps its digest.
Synthetic plans and placeholder digests only."""

from __future__ import annotations

import hashlib

import pytest
from trading_package import trading, trading_plan_content

from tessera_control.research_modules import InstanceConfigRefused

CONFIG = {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}
SNAPSHOT = {
    "snapshot_id": "snap-synthetic",
    "digest": hashlib.sha256(b"synthetic-sealed-snapshot").hexdigest(),
}
WAIVER = "Synthetic: the sealed window has no vendor cut yet."


def _holdout(**changes) -> dict:
    return trading().example_experiment()["sealed_holdout"] | changes


def _enable(plan: dict) -> None:
    trading().validate_instance_config(CONFIG, resolve=lambda *_args: dict(plan))


def test_locked_plan_without_snapshot_is_refused_at_enable():
    plan = trading_plan_content(sealed_holdout=_holdout())
    with pytest.raises(InstanceConfigRefused, match="sealed_holdout.snapshot") as refused:
        _enable(plan)
    assert refused.value.code == "plan_holdout_not_sealed"
    _enable(trading_plan_content(sealed_holdout=_holdout(snapshot=SNAPSHOT)))


def test_explicit_waiver_admits_it_and_seals_nothing():
    plan = trading_plan_content(sealed_holdout=_holdout(seal_waiver=WAIVER))
    _enable(plan)
    extension = trading().validate_experiment(plan)
    assert extension["sealed_holdout"]["seal_waiver"] == WAIVER
    assert extension["sealed_holdout"]["snapshot"] is None
    assert trading().plan_sealed_inputs(extension) == []
    # A waiver beside a snapshot would contradict itself.
    with pytest.raises(ValueError, match="seal_waiver"):
        trading().validate_experiment(
            trading_plan_content(sealed_holdout=_holdout(snapshot=SNAPSHOT, seal_waiver=WAIVER))
        )


def test_proposed_plan_without_snapshot_still_validates():
    for status in ("DRAFT", "LOCKED"):
        extension = trading().validate_experiment(
            trading_plan_content(status=status, sealed_holdout=_holdout())
        )
        assert extension["sealed_holdout"]["snapshot"] is None
        assert "seal_waiver" not in extension["sealed_holdout"]


@pytest.mark.parametrize("blank", [" ", "\n", "\t \r\n"])
def test_blank_waiver_is_refused(blank):
    # A waiver is a stated reason; whitespace states none.
    with pytest.raises(ValueError, match="seal_waiver"):
        trading().validate_experiment(
            trading_plan_content(sealed_holdout=_holdout(seal_waiver=blank))
        )
