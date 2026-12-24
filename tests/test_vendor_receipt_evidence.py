"""Compute vendor evidence on the campaign receipt, and receipts without any keep their bytes.

The receipts are built by ``build_receipt`` from recorded rows; no vendor is contacted. A receipt
labelled ``live`` here is a made-up value that tests the label's handling, not a live run.
"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from campaign_runner_harness import World
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_attempt_state_totality import FENCED
from test_campaign_receipt_contract import ATTEMPT_FIELDS
from test_compute_vendor_receipts import receipt as vendor_receipt
from vendor_campaign_fixture import admitted, registry, shared  # noqa: F401

from tessera_control import campaign_receipts
from tessera_control import compute_vendor_bridge as bridge
from tessera_control.campaign_provider_vendor import VendorRouteProvider
from tessera_control.campaign_receipt_reader import load_receipt
from tessera_control.campaign_receipts import (
    NON_FINAL_SETTLEMENT_BASES,
    _with_provider_fields,
    build_receipt,
)
from tessera_control.campaign_salad import CHARGE_DEADLINE_SECONDS
from tessera_control.compute_vendors import Termination
from tessera_control.store import _connect, canonical_digest

KIND = "vendor_live_receipt"
VENDOR_KEYS = {"compute_vendor", "vendor_receipt"}


def _bytes(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _entries(receipt) -> list[dict]:
    return [entry for stage in receipt["stages"] for entry in stage["attempts"]]


def _build(env, campaign_id, status="succeeded", **changes):
    """The receipt, with ``changes`` to the attempt's columns that are rolled back after it."""
    with closing(_connect(env.state / "tessera.sqlite3")) as db:
        # The attempts table's CHECK does not know the reserved vendor basis.
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute("BEGIN")
        for column, value in changes.items():
            db.execute(
                f"UPDATE campaign_stage_attempts SET {column}=? WHERE campaign_id=?",
                (value, campaign_id),
            )
        campaign = db.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
        try:
            return build_receipt(db, campaign, status)
        finally:
            db.rollback()


def _build_before(env, campaign_id, status, monkeypatch):
    """The same rows through the two expressions the builder used before vendor evidence."""
    with monkeypatch.context() as patch:
        patch.setattr(campaign_receipts, "_with_provider_fields", lambda a, b: {**a, **b})
        patch.setattr(
            campaign_receipts, "NON_FINAL_SETTLEMENT_BASES", frozenset({"guardian_bounded_hold"})
        )
        return _build(env, campaign_id, status)


# -- receipts without vendor evidence -----------------------------------------------------------


def test_a_worker_grant_receipt_keeps_its_bytes_and_its_keys(tmp_path, monkeypatch):
    world = World(tmp_path)
    spec = world.env.spec()
    campaign = world.campaign(spec | {"stages": spec["stages"][:1]})
    world.tick_all(campaign["id"])
    status = world.status(campaign["id"])
    now, digest = _build(world.env, campaign["id"], status)
    before, digest_before = _build_before(world.env, campaign["id"], status, monkeypatch)
    assert _bytes(now) == _bytes(before)
    assert digest == digest_before == canonical_digest(now)
    (entry,) = _entries(now)
    assert entry["evidence_kind"] == "run_receipt" and entry["settlement_final"] is True
    # The optional keys this attempt already had; a new one would change its bytes.
    assert set(entry) - ATTEMPT_FIELDS == {
        "image_provenance",
        "input_code",
        "input_code_files",
        "scratch",
    }


@pytest.mark.parametrize(
    ("bounded", "basis", "final"),
    [(False, "human_charge", True), (True, "guardian_bounded_hold", False)],
)
def test_a_salad_receipt_keeps_its_bytes(tmp_path, monkeypatch, bounded, basis, final):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    now = datetime.now(UTC).isoformat()
    world.run_to_outcome(**({"guardian_final": {**FENCED, "observed_at": now}} if bounded else {}))
    # A bounded hold may settle at once when the host is slow.
    world.tick_until(lambda: world.phase() in {"awaiting_charge", "settled"})
    if bounded:
        later = timedelta(seconds=CHARGE_DEADLINE_SECONDS + 1)
        world.runner.now = lambda: datetime.now(UTC) + later
    else:
        world.record_charge(13)
    world.tick_until(lambda: world.phase() == "settled")
    now, digest = _build(world.env, world.campaign_id)
    before, digest_before = _build_before(world.env, world.campaign_id, "succeeded", monkeypatch)
    assert _bytes(now) == _bytes(before) and digest == digest_before
    (entry,) = _entries(now)
    assert entry["evidence_kind"] == "salad_live_receipt"
    assert (entry["settlement_basis"], entry["settlement_final"]) == (basis, final)
    assert not VENDOR_KEYS & set(entry)


# -- a vendor attempt ---------------------------------------------------------------------------


class _Observed(VendorRouteProvider):
    """The provider with a vendor receipt to read, and able to prepare a stage."""

    receipt = None

    def prepare(self, rt, ctx, key):
        return "ready"

    def vendor_evidence(self, connection, attempt):
        return self.receipt


@pytest.fixture
def placed(shared, tmp_path_factory):  # noqa: F811
    """One admitted attempt for the whole module: these tests only read it."""
    return admitted(shared, tmp_path_factory, _Observed)


def _observe(attempt, **changes):
    values = {
        "vendor_id": "runpod",
        "attempt_ref": attempt["id"],
        "evidence_class": "live",
        "observation": {"state": "exited"},
    }
    return vendor_receipt(**(values | changes))


def test_without_vendor_evidence_the_keys_are_absent(placed, monkeypatch):
    world, _, campaign_id = placed
    now, digest = _build(world.env, campaign_id, "failed")
    before, digest_before = _build_before(world.env, campaign_id, "failed", monkeypatch)
    assert _bytes(now) == _bytes(before) and digest == digest_before
    (entry,) = _entries(now)
    assert not VENDOR_KEYS & set(entry)
    assert entry["evidence_kind"] is None and entry["evidence_digest"] is None


def test_a_live_vendor_receipt_is_the_attempts_evidence(placed):
    world, provider, campaign_id = placed
    without, _ = _build(world.env, campaign_id, "failed")
    (attempt,) = world.attempts(campaign_id)
    provider.receipt = seen = _observe(attempt)
    receipt, digest = _build(world.env, campaign_id, "failed")
    (entry,) = _entries(receipt)
    assert (entry["evidence_kind"], entry["evidence_digest"]) == (KIND, seen.digest)
    assert entry["vendor_receipt"] == {
        "digest": seen.digest,
        "evidence_class": "live",
        "launch_token": seen.token,
    }
    assert set(entry) - set(_entries(without)[0]) == VENDOR_KEYS
    loaded = load_receipt(
        {"campaign_id": campaign_id, "receipt": receipt, "receipt_digest": digest}
    )
    assert loaded.digest_verified
    (view,) = loaded.stage("a").attempts
    assert (view.evidence_kind, view.evidence_digest) == (KIND, seen.digest)


def test_a_synthetic_vendor_receipt_is_labelled_and_is_not_evidence(placed):
    world, provider, campaign_id = placed
    (attempt,) = world.attempts(campaign_id)
    provider.receipt = _observe(attempt, evidence_class="synthetic")
    (entry,) = _entries(_build(world.env, campaign_id, "failed")[0])
    assert entry["vendor_receipt"]["evidence_class"] == "synthetic"
    assert entry["evidence_kind"] is None and entry["evidence_digest"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "launch"},
        {"kind": "launch_plan", "evidence_class": "dry_run"},
        {"observation": None},
        {"vendor_id": "vast"},
        {"attempt_ref": "another-attempt"},
    ],
)
def test_a_receipt_of_anything_else_is_left_out(placed, changes):
    world, provider, campaign_id = placed
    (attempt,) = world.attempts(campaign_id)
    provider.receipt = _observe(attempt, **changes)
    (entry,) = _entries(_build(world.env, campaign_id, "failed")[0])
    assert "vendor_receipt" not in entry and entry["evidence_kind"] is None


def test_vendor_evidence_never_replaces_a_run_receipt(placed):
    world, provider, campaign_id = placed
    (attempt,) = world.attempts(campaign_id)
    provider.receipt = seen = _observe(attempt)
    receipt, _ = _build(world.env, campaign_id, "failed", run_receipt_digest="r" * 64)
    (entry,) = _entries(receipt)
    assert (entry["evidence_kind"], entry["evidence_digest"]) == ("run_receipt", "r" * 64)
    assert entry["vendor_receipt"]["digest"] == seen.digest


def test_vendor_evidence_without_a_digest_is_dropped():
    core = {"evidence_kind": None, "evidence_digest": None}
    assert _with_provider_fields(core, {"evidence_kind": KIND, "x": 1}) == core | {"x": 1}


# -- settlement finality ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("basis", "final"),
    [
        ("guardian_bounded_hold", False),
        ("vendor_bounded_hold", False),
        ("provider_billed", True),
        ("unclaimed_zero", True),
        ("human_reconcile", True),
        (None, True),
    ],
)
def test_settlement_final_follows_the_basis(placed, basis, final):
    world, _, campaign_id = placed
    (entry,) = _entries(_build(world.env, campaign_id, "failed", settlement_basis=basis)[0])
    assert (entry["settlement_basis"], entry["settlement_final"]) == (basis, final)


def test_the_non_final_bases():
    assert NON_FINAL_SETTLEMENT_BASES == {"guardian_bounded_hold", "vendor_bounded_hold"}


# -- the bridge ---------------------------------------------------------------------------------


def test_an_observation_carries_the_evidence_it_is_given():
    from test_compute_vendor_bridge import observed

    seen = observed("exited", Termination("completed", 0))
    mapped = bridge.observation_of(seen, evidence_kind=KIND, evidence_digest="a" * 64)
    assert (mapped.outcome, mapped.evidence_kind) == ("succeeded", KIND)
    assert mapped.evidence_digest == "a" * 64
    for bad in (
        {"evidence_kind": KIND},
        {"evidence_digest": "a" * 64},
        {"evidence_kind": KIND, "evidence_digest": "short"},
        {"evidence_kind": "run_receipt", "evidence_digest": "a" * 64},
    ):
        with pytest.raises(ValueError, match="vendor evidence"):
            bridge.observation_of(seen, **bad)


def test_the_builder_and_the_bridge_name_the_same_kind():
    assert campaign_receipts.VENDOR_EVIDENCE_KIND == bridge.VENDOR_EVIDENCE_KIND == KIND
