"""``data_contract_checks.check_spec``: a fold stage reads only the cuts its plan describes.

Synthetic connectors, fields and manifests only."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from campaign_fixture import Env
from test_availability_inputs import PINNED, _gate
from test_campaign_code_receipts import _spec as _spec_payload
from test_campaign_code_receipts import _stage as _stage_payload
from test_cut_manifest_reader import store_cut

from tessera_control import (
    plan_enforcement,
    research_module_state,
    research_modules,
    research_split_checks,
)
from tessera_control.availability import (
    DATED_ROWS_INVALID,
    PLAN_UNRESOLVABLE,
    AvailabilityRefused,
    check_spec_availability,
)
from tessera_control.campaign_models import SnapshotSource, StageOutputSource, parse_spec
from tessera_control.data_contract_checks import (
    CUT_FIELDS_NOT_PLANNED,
    CUT_MODE_NOT_PLANNED,
    check_spec,
)
from tessera_control.dated_rows import CUT_MANIFEST
from tessera_control.research_checks import RequiredCheckRefused
from tessera_control.research_data_commands import ResearchDataStore
from tessera_control.store import _connect

NEWS, PRICES = "synthetic.news", "synthetic.prices"
CONTRACT = {
    "cut_mode": "vintages",
    "cut_format": "segmented",
    "excluded_fields": {NEWS: ["news.tags", "news.tickers"]},
}
MODE_ONLY = {"cut_mode": "vintages", "cut_format": "segmented"}
FOLD = SimpleNamespace(split_lock_id="lock_1", split_lock_ids=None)
LOCK_SET = SimpleNamespace(split_lock_id=None, split_lock_ids=["lock_1", "lock_2"])


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


@pytest.fixture
def db(env):
    connection = _connect(env.state / "tessera.sqlite3")
    yield connection
    connection.close()


def _plan(monkeypatch, contract=None, *, ref="rexp_1@digest", error=None):
    """The module's config names the plan ``ref``, whose policy declares ``contract``."""

    def declared(connection, module_id):
        if error is not None:
            raise error
        return {"data_contract": contract}

    target = SimpleNamespace(split_policy=lambda config, resolve: {})
    monkeypatch.setattr(research_modules, "get_module", lambda _id: SimpleNamespace(target=target))
    monkeypatch.setattr(research_split_checks, "declared_split_policy", declared)
    monkeypatch.setattr(
        research_module_state, "get_state", lambda *_args: {"config": {"experiment_ref": ref}}
    )


def _cut(env, *, chunked=True, **claims) -> str:
    """A stored cut. A keyword of None leaves that key out of the manifest."""
    manifest = {
        "version": "tessera-dated-rows-v2",
        "kind": "as_of_cut",
        "mode": "vintages",
        "sources": [{"connector_id": NEWS}],
        "fields": {NEWS: ["news.title"]},
    }
    manifest = {k: v for k, v in (manifest | claims).items() if v is not None}
    return store_cut(env, {CUT_MANIFEST: json.dumps(manifest).encode()}, chunked=chunked)


def _snapshot(snapshot_id):
    return SnapshotSource(
        kind="snapshot", name="cut", snapshot_id=snapshot_id, digest="a" * 64, data_class="public"
    )


def _stage(key, *inputs, gate=None):
    return SimpleNamespace(key=key, inputs=inputs, gate_evidence=gate)


def _reads(stage):
    return StageOutputSource(kind="stage", name="up", stage=stage, outputs=["rows"])


def _spec(*stages, module_id="synthetic.module"):
    return SimpleNamespace(module_id=module_id, stages=stages)


def _fold(snapshot_id):
    return _spec(_stage("fold", _snapshot(snapshot_id), gate=FOLD))


def _refusal(db, spec):
    with pytest.raises(AvailabilityRefused) as refused:
        check_spec(db, spec)
    return refused.value.code


def test_no_contract_is_a_no_op(env, db, monkeypatch):
    latest = _cut(env, mode="latest", fields={NEWS: None})
    assert check_spec(db, None) is None
    _plan(monkeypatch, CONTRACT)
    assert check_spec(db, _spec(_fold(latest).stages[0], module_id=None)) is None
    _plan(monkeypatch, None)
    assert check_spec(db, _fold(latest)) is None


def test_a_module_that_names_no_plan_is_a_no_op_and_an_unreadable_plan_is_refused(
    env, db, monkeypatch
):
    error = RequiredCheckRefused("required_check_failed", "purged_walk_forward", "no plan")
    spec = _fold(_cut(env))
    _plan(monkeypatch, error=error, ref=None)
    assert check_spec(db, spec) is None
    _plan(monkeypatch, error=error)
    assert _refusal(db, spec) == PLAN_UNRESOLVABLE


@pytest.mark.parametrize("contract", [CONTRACT, MODE_ONLY])
def test_a_compliant_vintages_cut_is_admitted(env, db, monkeypatch, contract):
    _plan(monkeypatch, contract)
    assert check_spec(db, _fold(_cut(env))) is None


@pytest.mark.parametrize("chunked", [False, True])
def test_the_wrong_mode_is_refused(env, db, monkeypatch, chunked):
    cut = _cut(env, chunked=chunked, mode="latest")
    _plan(monkeypatch, CONTRACT)
    assert _refusal(db, _fold(cut)) == CUT_MODE_NOT_PLANNED
    _plan(monkeypatch, {**CONTRACT, "cut_mode": "latest"})
    assert check_spec(db, _fold(cut)) is None
    assert _refusal(db, _fold(_cut(env))) == CUT_MODE_NOT_PLANNED


def test_an_excluded_field_and_an_unfiltered_cut_are_refused(env, db, monkeypatch):
    _plan(monkeypatch, CONTRACT)
    carried = _cut(env, fields={NEWS: ["news.tags", "news.title"]})
    assert _refusal(db, _fold(carried)) == CUT_FIELDS_NOT_PLANNED
    assert _refusal(db, _fold(_cut(env, fields={NEWS: None}))) == CUT_FIELDS_NOT_PLANNED


def test_exclusions_are_by_connector(env, db, monkeypatch):
    _plan(monkeypatch, CONTRACT)
    prices = [{"connector_id": PRICES}]
    # The same field name, or no filter at all, on a connector without exclusions.
    for fields in ({PRICES: ["news.tags"]}, {PRICES: None}):
        assert check_spec(db, _fold(_cut(env, sources=prices, fields=fields))) is None
    both = [{"connector_id": NEWS}, *prices]
    merged = _cut(env, sources=both, fields={NEWS: ["news.title"], PRICES: None})
    assert check_spec(db, _fold(merged)) is None
    merged = _cut(env, sources=both, fields={NEWS: None, PRICES: ["close"]})
    assert _refusal(db, _fold(merged)) == CUT_FIELDS_NOT_PLANNED


def test_a_v1_manifest_without_a_mode_is_latest_and_states_no_field_filter(env, db, monkeypatch):
    v1 = {"version": "tessera-dated-rows-v1", "fields": None, "chunked": False}
    _plan(monkeypatch, MODE_ONLY)
    assert _refusal(db, _fold(_cut(env, **v1, mode=None))) == CUT_MODE_NOT_PLANNED
    assert check_spec(db, _fold(_cut(env, **v1))) is None
    _plan(monkeypatch, {**MODE_ONLY, "cut_mode": "latest"})
    assert check_spec(db, _fold(_cut(env, **v1, mode=None))) is None
    _plan(monkeypatch, CONTRACT)
    assert _refusal(db, _fold(_cut(env, **v1))) == CUT_FIELDS_NOT_PLANNED
    # No source named: the excluded connector cannot be ruled out.
    assert _refusal(db, _fold(_cut(env, **v1, sources=[]))) == CUT_FIELDS_NOT_PLANNED
    prices = _cut(env, **v1, sources=[{"connector_id": PRICES}])
    assert check_spec(db, _fold(prices)) is None


def test_only_fold_stages_and_the_stages_feeding_one_are_checked(env, db, monkeypatch):
    _plan(monkeypatch, CONTRACT)
    raw = _stage("raw", _snapshot(_cut(env, mode="latest")))
    middle = _stage("middle", _reads("raw"))
    assert check_spec(db, _spec(raw, middle)) is None
    apart = _stage("fold", _snapshot(_cut(env)), gate=FOLD)
    assert check_spec(db, _spec(raw, middle, apart)) is None
    for gate in (FOLD, LOCK_SET):
        spec = _spec(raw, middle, _stage("fold", _reads("middle"), gate=gate))
        assert _refusal(db, spec) == CUT_MODE_NOT_PLANNED


def test_a_snapshot_that_is_not_a_cut_is_not_checked(env, db, monkeypatch):
    _plan(monkeypatch, CONTRACT)
    assert check_spec(db, _fold(store_cut(env, {"prices.csv": b"x"}, chunked=False))) is None


def test_a_listed_but_unreadable_manifest_is_refused(env, db, monkeypatch):
    _plan(monkeypatch, CONTRACT)
    missing = _cut(env)
    db.execute("DELETE FROM snapshot_chunks WHERE owner_id=?", (missing,))
    damaged = [store_cut(env, {CUT_MANIFEST: raw}, chunked=True) for raw in (b"{", b"[]")]
    for snapshot in (missing, *damaged):
        assert _refusal(db, _fold(snapshot)) == DATED_ROWS_INVALID


# -- a spec without as_of: the dry run checks the contract itself ------------------------------


def _payload(env, snapshot_id, *, gated=True, pinned=True):
    """A campaign without ``as_of`` whose one stage, of a fold if ``gated``, reads the cut."""
    stage = _stage_payload(env, **(_gate(env) if gated else {}))
    stage["inputs"][0] |= {"name": "cut", "snapshot_id": snapshot_id}
    return _spec_payload(env, stage) | (PINNED if pinned else {})


def _dry_run(env, payload):
    answer = ResearchDataStore(env.state).check_availability(env.owner, payload)
    assert answer["admitted"] is (answer["code"] is None)
    return answer["code"]


@pytest.fixture
def enforced(monkeypatch):
    """Core as it is once ``plan_enforcement`` stops refusing every plan with a contract."""
    monkeypatch.delitem(plan_enforcement._UNENFORCED_POLICY_TERMS, "data_contract")


def test_the_dry_run_checks_the_contract_of_a_spec_without_as_of(env, db, monkeypatch, enforced):
    good, latest = _cut(env), _cut(env, mode="latest")
    tagged = _cut(env, fields={NEWS: ["news.tags"]})
    _plan(monkeypatch, CONTRACT)
    assert _dry_run(env, _payload(env, good)) is None
    assert _dry_run(env, _payload(env, latest)) == CUT_MODE_NOT_PLANNED
    assert _dry_run(env, _payload(env, tagged)) == CUT_FIELDS_NOT_PLANNED
    # Only a fold stage of a pinned module whose plan declares a contract is bound by it.
    assert _dry_run(env, _payload(env, latest, gated=False)) is None
    assert _dry_run(env, _payload(env, latest, pinned=False)) is None
    _plan(monkeypatch, None)
    assert _dry_run(env, _payload(env, latest)) is None


def test_without_as_of_an_earlier_refusal_keeps_its_code(env, db, monkeypatch):
    latest = _payload(env, _cut(env, mode="latest"))
    _plan(monkeypatch, CONTRACT)
    # Core still refuses every plan that declares a contract, before any as_of rule.
    assert _dry_run(env, latest) == plan_enforcement.PLAN_TERMS_NOT_ENFORCED
    monkeypatch.delitem(plan_enforcement._UNENFORCED_POLICY_TERMS, "data_contract")
    monkeypatch.setattr(
        research_modules, "pinned_required_checks", lambda _spec: ("lookahead_reidentification",)
    )
    assert _dry_run(env, latest) == "as_of_required"


def test_without_as_of_the_seam_admission_calls_does_not_check_the_contract(
    env, db, monkeypatch, enforced
):
    """Why the dry run checks it itself. Submit and approve call only this seam, so they need the
    same check before ``plan_enforcement`` lets a contract through."""
    spec = parse_spec(_payload(env, _cut(env, mode="latest")))
    _plan(monkeypatch, CONTRACT)
    assert check_spec_availability(db, spec) is None
    assert _refusal(db, spec) == CUT_MODE_NOT_PLANNED
