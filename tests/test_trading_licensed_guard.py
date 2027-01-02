# ruff: noqa: F811
"""Trading data is licensed: never placed public, nor computed on Salad by default.

The labels the Trading packages declare (``historicaldata-net-license`` for vendor rows,
``secmaster-experimental`` for the built security master) are licensed labels. This file pins the
three rules at the three enforcement layers, with the trading labels rather than a generic
vendor label: classification (never ``public``), the admission gate (Salad and unregistered
providers refused at submit, approve, reserve, dispatch, tickets and routes unless the owner
approved a licence policy for shared compute; the operator's own capacity is not), and a
behaviour test that the gate holds whatever the trust settings say.
"""

from __future__ import annotations

import pytest
from campaign_fixture import Env
from tessera_trading_historicaldata._common import DEFAULT_LICENCE_LABEL as VENDOR_LABEL
from tessera_trading_securitymaster._scope import LICENCE_LABEL as DERIVED_LABEL
from test_license_labels import extra_snapshot, snap, spec_of, stage, up
from test_licensed_inputs import _db, _declare_cut, _on, _scope

from tessera_control import licensed_inputs, provider_trust
from tessera_control.campaign_store import CampaignStore
from tessera_control.data_class import admit_provider_input
from tessera_control.licensed_inputs import (
    LICENSED_INPUT_REFUSED,
    LicensedInputRefused,
    LicensedSnapshotRefused,
)
from tessera_control.licensed_labels import PUBLIC_LICENCE_LABELS, is_licensed_label
from tessera_control.platform_artifacts_storage import (
    PlatformArtifactsSettings,
    PlatformArtifactsStorage,
)
from tessera_control.storage_providers import StorageUnavailable

TRADING_LABELS = (VENDOR_LABEL, DERIVED_LABEL)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_the_trading_labels_are_licensed_and_not_on_the_public_list():
    assert set(TRADING_LABELS) == {"historicaldata-net-license", "secmaster-experimental"}
    for label in TRADING_LABELS:
        assert is_licensed_label(label) and label not in PUBLIC_LICENCE_LABELS
    # The public list is a closed, reviewed set: a new entry must be a deliberate change.
    assert PUBLIC_LICENCE_LABELS == {
        "unlabelled",
        "us-gov-public",
        "public-domain",
        "cc0",
        "synthetic",
    }


# -- placement: classified by the declared label, never public ------------------------------------


@pytest.mark.parametrize("label", TRADING_LABELS)
def test_a_trading_connector_is_never_placed_public(tmp_path, label):
    cid = "trading.feed"
    unlisted = PlatformArtifactsStorage(
        tmp_path / "a", None, PlatformArtifactsSettings(), licence_label_of=lambda _c: label
    )
    with pytest.raises(StorageUnavailable, match="licensed_connector_not_configured"):
        unlisted._connector_class(cid)  # not listed in licensed_connectors: nothing is placed
    listed = PlatformArtifactsStorage(
        tmp_path / "b",
        None,
        PlatformArtifactsSettings(licensed_connectors={cid: label}),
        licence_label_of=lambda _c: label,
    )
    placed = listed._connector_class(cid)
    assert placed["data_class"] == "licensed" and placed["retention_class"] == "dated_licensed"
    assert placed["licence_label"] == label
    mislabelled = PlatformArtifactsStorage(
        tmp_path / "c",
        None,
        PlatformArtifactsSettings(licensed_connectors={cid: "synthetic"}),
        licence_label_of=lambda _c: label,
    )
    with pytest.raises(StorageUnavailable, match="licence_label_mismatch"):
        mislabelled._connector_class(cid)  # a config cannot downgrade the declared licence


def test_an_unloadable_connector_is_never_placed(tmp_path):
    storage = PlatformArtifactsStorage(
        tmp_path,
        None,
        PlatformArtifactsSettings(licensed_connectors={"trading.gone": VENDOR_LABEL}),
    )
    with pytest.raises(StorageUnavailable, match="licensed_connector_unknown"):
        storage._connector_class("trading.gone")


# -- admission: submit, approve, reserve, dispatch, tickets, routes -------------------------------


@pytest.mark.parametrize("label", TRADING_LABELS)
def test_salad_and_unregistered_providers_are_refused_trading_data(env, label):
    _declare_cut(env, env.snapshot_id, [label])
    with _db(env) as db:
        assert licensed_inputs.snapshot_licensed_labels(db, env.snapshot_id) == [label]
        with pytest.raises(LicensedSnapshotRefused) as refused:
            provider_trust.provider_admits(db, "salad", env.worker["id"], env.snapshot_id)
        assert refused.value.code == LICENSED_INPUT_REFUSED
        for provider in ("not-registered", None):
            with pytest.raises(LicensedSnapshotRefused):
                licensed_inputs.require_snapshot_allowed(db, provider, env.snapshot_id)
        licensed_inputs.require_snapshot_allowed(
            db, "local-docker", env.snapshot_id
        )  # operator's own
        for target in ("salad_container", "salad_inference"):
            with pytest.raises(LicensedSnapshotRefused, match=LICENSED_INPUT_REFUSED):
                admit_provider_input(db, target, env.snapshot_id, env.worker["id"])


@pytest.mark.parametrize("label", TRADING_LABELS)
def test_derived_stage_inputs_are_refused_for_salad_through_lineage(env, label):
    other = extra_snapshot(env)
    _declare_cut(env, other, [label])
    spec = spec_of(env, [stage("s1", [snap(env, "a", other)]), stage("s2", [up("one", "s1")])])
    spec = _on(spec, "s2", "salad")
    with _db(env) as db:
        with pytest.raises(LicensedInputRefused) as refused:
            CampaignStore.check_stage_inputs(
                db, spec.stage("s2"), None, spec=spec, scope=_scope(env)
            )
    assert refused.value.labels == [label]


# -- the gate holds even when the trust settings would admit everything ---------------------------


@pytest.mark.parametrize("label", TRADING_LABELS)
def test_the_gate_refuses_before_and_regardless_of_the_trust_settings(env, label, monkeypatch):
    """Behaviour, not source text (review F-m8): with every trust check answering yes, the
    licensed gate still refuses Salad at the stage entry point, directly and through lineage."""
    other = extra_snapshot(env)
    _declare_cut(env, other, [label])
    monkeypatch.setattr(provider_trust, "provider_admits_class", lambda *a, **k: True)
    monkeypatch.setattr(provider_trust, "provider_admits", lambda *a, **k: None)
    direct = _on(spec_of(env, [stage("s1", [snap(env, "a", other)])]), "s1", "salad")
    chained = _on(
        spec_of(env, [stage("s1", [snap(env, "a", other)]), stage("s2", [up("one", "s1")])]),
        "s2",
        "salad",
    )
    for spec, key in ((direct, "s1"), (chained, "s2")):
        with _db(env) as db:
            with pytest.raises(LicensedInputRefused) as refused:
                CampaignStore.check_stage_inputs(
                    db, spec.stage(key), None, spec=spec, scope=_scope(env)
                )
        assert refused.value.labels == [label]
        # The operator's own capacity is still allowed to compute on it.
        own = _on(spec, key, "local-docker")
        with _db(env) as db:
            licensed_inputs.require_stage_allowed(db, own.stage(key), own, _scope(env))
