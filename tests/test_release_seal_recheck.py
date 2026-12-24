"""Audit P2-25: ``release_snapshot`` checks the seals in the transaction that writes the release.

A person's own ``POST /snapshots/{id}/releases`` is bound as well. The one exception is the
campaign's holdout stage releasing the partition it holds the open claim on. Synthetic fixtures
only (``CardWorld``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from campaign_runner_harness import dump
from fastapi.testclient import TestClient
from synthetic_module_fixture import synthetic
from test_campaign_holdout import _adopt, _claims, _spec
from test_cut_manifest_reader import store_cut
from test_holdout_admission_exemption import card, snapshot  # noqa: F401 (card is a fixture)

from tessera_control import campaign_runner as cr
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL


def _release(card, pair: tuple[str, str], key: str):  # noqa: F811
    name, value = (card.env.state / "owner.header").read_text().strip().split(": ", 1)
    body = {
        "expected_digest": pair[1],
        "worker_principal_id": card.env.worker["id"],
        "classification": "private_derived",
        "permits_worker_transfer": True,
        "rationale": "Synthetic manual release.",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
    }
    client = TestClient(create_app(card.env.state), raise_server_exceptions=False)
    headers = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL, "Idempotency-Key": key}
    return client.post(f"/snapshots/{pair[0]}/releases", json=body, headers=headers)


def _releases(card, pair: tuple[str, str]) -> int:  # noqa: F811
    return card.world.row(
        "SELECT COUNT(*) AS n FROM snapshot_releases WHERE snapshot_id=?", pair[0]
    )["n"]


def _refused(card, pair: tuple[str, str], key: str, code: str) -> None:  # noqa: F811
    before = _releases(card, pair)
    response = _release(card, pair, key)
    assert response.status_code == 409, response.text
    assert code in response.json()["detail"], response.text
    assert _releases(card, pair) == before


def _pair(card, files: dict[str, bytes]) -> tuple[str, str]:  # noqa: F811
    ident = store_cut(card.env, files, chunked=False)
    row = card.world.row("SELECT digest FROM source_snapshots WHERE id=?", ident)
    return ident, row["digest"]


def _files(card, pair: tuple[str, str]) -> dict[str, bytes]:  # noqa: F811
    return {
        row["relative_path"]: bytes(row["content"])
        for row in card.env.query("SELECT * FROM snapshot_files WHERE snapshot_id=?", pair[0])
    }


# -- a release by hand ------------------------------------------------------------------------


def test_a_manual_release_is_bound_by_plan_seals(card):  # noqa: F811
    sealed = "plan_sealed_input_refused"
    response = _release(card, card.cut, "sealed")
    assert response.status_code == 409 and response.json()["code"] == sealed, response.text
    assert _releases(card, card.cut) == 0
    # The same bytes again, and one sealed file among others.
    files = _files(card, card.cut)
    _refused(card, _pair(card, files), "same-bytes", sealed)
    _refused(card, _pair(card, {**files, "note.txt": b"x"}), "copy", sealed)
    # Data no plan seals is released as before.
    before = _releases(card, card.panel)  # the training campaign's own, revoked
    ordinary = _release(card, card.panel, "ordinary")
    assert ordinary.status_code == 201, ordinary.text
    assert _releases(card, card.panel) == before + 1


@pytest.mark.parametrize("phase", ["approved", "opened", "scored"])
def test_a_person_never_releases_the_partition_whatever_its_claim(card, phase):  # noqa: F811
    getattr(card, phase)()
    before = _releases(card, card.cut)
    response = _release(card, card.cut, f"by-hand-{phase}")
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "plan_sealed_input_refused"
    assert _releases(card, card.cut) == before


def test_a_declared_partition_no_plan_seals_is_bound_too(card):  # noqa: F811
    """ADR 0068: sealed in its project from the approval of a spec that declares it."""
    pair = _pair(card, {"labels.csv": b"id,label\n7,1\n"})
    submitted = card.env.submit(spec=_spec(card.env, pair, name="plain"))
    assert _release(card, pair, "before").status_code == 201  # only submitted
    card.restore("trained")
    pair = _pair(card, {"labels.csv": b"id,label\n7,1\n"})
    submitted = card.env.submit(spec=_spec(card.env, pair, name="plain"))
    card.env.approve(submitted)
    _refused(card, pair, "after", "sealed_partition")


def test_unreadable_seals_release_nothing(card, monkeypatch):  # noqa: F811
    def broken(_extension):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(synthetic(), "plan_sealed_inputs", broken)
    _refused(card, card.panel, "unreadable", "plan_seal_unreadable")


def test_an_unreadable_inventory_releases_nothing(card):  # noqa: F811
    pair = _pair(card, {"a.txt": b"a"})
    card.env.execute(
        "UPDATE source_snapshots SET manifest_json='{\"entries\": [{}]}' WHERE id=?", pair[0]
    )
    response = _release(card, pair, "inventory")
    assert response.status_code == 409, response.text
    assert _releases(card, pair) == 0


# -- a campaign's release ---------------------------------------------------------------------


def _fails_unreleased(card, campaign: str, code: str) -> None:  # noqa: F811
    card.world.tick_all(campaign, worker=False)
    assert card.world.status(campaign) == "failed", dump(card.world, campaign)
    steps = [r for r in card.env.intents(campaign) if r["step"] == "release_snapshot"]
    assert steps and {row["status"] for row in steps} == {"failed"}, dump(card.world, campaign)
    assert all(a["release_id"] is None for a in card.world.attempts(campaign))
    details = " ".join(str(a["failure_detail"]) for a in card.world.attempts(campaign))
    assert code in details, dump(card.world, campaign)


def test_a_plan_locked_after_the_runners_recheck_still_refuses(card, monkeypatch):  # noqa: F811
    """The audit's reproduction: X is pinned between the seal re-check and the release."""
    pair = _adopt(card.world, "late-pin", {"late.txt": b"late"})
    spec = _spec(card.env, pair, name="late")
    spec["stages"] = [{**spec["stages"][0], "inputs": [snapshot("code", pair)]}]
    campaign = card.world.campaign(spec)["id"]
    original = cr.CampaignRunner._ensure_release
    pinned: list[bool] = []

    def ensure(self, *args):
        pinned.append(True)
        card.holdout_pin = pair
        return original(self, *args)

    monkeypatch.setattr(cr.CampaignRunner, "_ensure_release", ensure)
    _fails_unreleased(card, campaign, "plan_sealed_input_refused")
    assert pinned and _releases(card, pair) == 0


def test_the_holdout_stage_releases_only_under_its_own_open_claim(card, monkeypatch):  # noqa: F811
    campaign = card.approved()
    with monkeypatch.context() as skipped:
        # A runner that forgot to open the claim: the release itself refuses.
        skipped.setattr(cr.CampaignRunner, "_open_holdout", lambda *_args: True)
        _fails_unreleased(card, campaign, "holdout_claim_not_planned")
        assert _claims(card.world) == []

    # With the claim open the same stage releases it, once, and scores.
    campaign = card.scored()
    done = [r for r in card.env.intents(campaign) if r["step"] == "release_snapshot"]
    assert [row["status"] for row in done] == ["done"]
    assert card.claims()[0]["released_at"] is not None


def test_a_holdout_stage_no_longer_planned_is_refused_at_the_release(card, monkeypatch):  # noqa: F811
    """The plan's card changed after the claim opened and before the release."""
    campaign = card.approved()
    original = cr.CampaignRunner._ensure_release

    def ensure(self, *args):
        card.policy["gate_card"]["frozen_from"]["model"]["stage"] = "tune"
        return original(self, *args)

    monkeypatch.setattr(cr.CampaignRunner, "_ensure_release", ensure)
    _fails_unreleased(card, campaign, "holdout_model_not_frozen")
    # Nothing was exposed, so the claim consumed nothing.
    (claim,) = card.claims()
    assert (claim["status"], claim["released_at"]) == ("voided", None)
