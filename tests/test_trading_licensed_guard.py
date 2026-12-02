# ruff: noqa: F811
"""Trading data is licensed: never placed public, never computed on Salad.

The labels the Trading packages declare (``historicaldata-net-license`` for vendor rows,
``secmaster-experimental`` for the built security master) are licensed labels. This file pins the
three rules at the three enforcement layers, with the trading labels rather than a generic
vendor label: classification (never ``public``), the admission gate (Salad and unregistered
providers refused at submit, approve, reserve, dispatch, tickets and routes; the operator's
own capacity is not), and a structural tripwire so a new call path cannot skip the gate.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from campaign_fixture import Env
from tessera_trading_historicaldata._common import DEFAULT_LICENCE_LABEL as VENDOR_LABEL
from tessera_trading_securitymaster._scope import LICENCE_LABEL as DERIVED_LABEL
from test_license_labels import extra_snapshot, snap, spec_of, stage, up
from test_licensed_inputs import _db, _declare_cut, _on, _scope

from tessera_control import campaign_store, licensed_inputs, provider_trust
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
SRC = Path(inspect.getsourcefile(campaign_store)).parent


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


# -- tripwire: every dispatch path goes through the two gates -------------------------------------


def _code(function) -> str:
    """The source after the docstring, comments dropped."""
    source = inspect.getsource(function).split('"""', 2)[-1]
    return "\n".join(line.split("#")[0] for line in source.splitlines())


def test_the_gate_runs_before_the_trust_settings_in_both_entry_points():
    stage = _code(CampaignStore.check_stage_inputs)
    assert stage.index("require_stage_allowed(") < stage.index("stage_worker(")
    assert stage.index("require_stage_allowed(") < stage.index("provider_admits(")
    admits = _code(provider_trust.provider_admits)
    assert admits.index("require_snapshot_allowed(") < admits.index("_effective(")


def test_no_dispatch_path_bypasses_the_gate():
    """Every module that admits stage inputs for a provider calls ``check_stage_inputs`` or
    ``provider_admits`` (each of which runs the licensed gate first). A new module that
    lists a provider and leases or routes without either must be added here on purpose."""
    expected = {
        "campaign_placement.py": "check_stage_inputs",
        "campaign_heavy_remote.py": "check_stage_inputs",
        "campaign_standing.py": "check_stage_inputs",
        "campaign_submissions.py": "check_stage_inputs",
        "campaign_runner.py": "provider_admits",
        "data_class.py": "provider_admits",
    }
    for name, symbol in expected.items():
        assert symbol in (SRC / name).read_text(), name
    gate_callers = {
        path.name
        for path in SRC.glob("*.py")
        if "require_stage_allowed(" in path.read_text()
        or "require_snapshot_allowed(" in path.read_text()
    }
    assert {"campaign_store.py", "provider_trust.py"} <= gate_callers
    # Salad adapters never read snapshot data on their own: they lease only after placement
    # (which ran check_stage_inputs) and never import the licensed-label vocabulary to bypass it.
    for name in ("campaign_provider_salad.py", "campaign_heavy_remote.py"):
        assert "PUBLIC_LICENCE_LABELS" not in (SRC / name).read_text(), name
