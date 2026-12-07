"""A gate score bound through the real path (re-review GB-M3).

``test_score_binding`` stubs ``load_verified_receipt`` and writes module state directly; here
nothing on the binding path is stubbed. The plan is locked and the module enabled through their
routes, a campaign pinned to the synthetic module runs to completion through the in-process
runner, and its returns output is written as ``periods_bytes``. The score is then accepted, and
the re-review blockers are refused against real receipts. Synthetic module and synthetic data
only; no provider or paid call."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from campaign_fixture import declare_snapshot_public
from campaign_runner_harness import dump
from fastapi.testclient import TestClient
from synthetic_module_fixture import install_synthetic, synthetic, synthetic_plan_content
from test_campaign_code_receipts import _spec, _stage
from test_research_experiments import content as plan_content
from test_research_module_governance import DESKTOP_OWNER_LABEL, _approve, _post
from test_research_split_checks import PLAN, _fold, _lock, _locked, _world

from tessera_control import availability
from tessera_control.api import create_app
from tessera_control.campaign_models import normalize, parse_spec_json
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.license_labels import effective_labels
from tessera_control.licensed_inputs import _snapshot_labeller
from tessera_control.licensed_labels import is_experimental_label
from tessera_control.research_module_state import get_state
from tessera_control.research_modules import register_module, reset_modules
from tessera_control.score_terms import periods_bytes
from tessera_control.snapshot_releases import SnapshotReleaseStore
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import _connect, canonical_digest
from tessera_control.workspace import capture_workspace, inventory_digest

MODULE = "tessera.synthetic"
NAMES = ("lift_vs_baseline", "lift_vs_null")
WINNING = [
    {"period": f"d{i:02d}", "gross_return": 0.004 + 0.001 * (i % 3), "turnover": 0.1}
    for i in range(60)
]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_synthetic(monkeypatch)
    register_module(synthetic())
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )
    yield
    reset_modules()
    reset_metric_categories()


class Real:
    """A fresh store: plan locked and module enabled through routes, a module program."""

    def __init__(self, tmp_path, *, program_module=True):
        self.world = _world(tmp_path)
        self.env = self.world.env
        self.client = TestClient(create_app(self.env.state), raise_server_exceptions=False)
        name, value = (self.env.state / "owner.header").read_text().strip().split(": ", 1)
        self.owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
        self.env.human()
        self.human = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}
        self.plan = self.lock_plan("p1")
        self.configure("enable", "en")
        body = {"name": "alpha", **({"module_id": MODULE} if program_module else {})}
        created = _post(self.client, "/attempt-programs", body, self.owner, "prog")
        assert created.status_code == 201, created.text
        self.program = created.json()["id"]
        self.env.agent(["experiments:propose", "experiments:read"], name="scorer")
        self.proposer = {
            "Authorization": "Bearer synthetic-scorer-token-" + "x" * 30,
            "X-Agent-Destination": "planner.local",
        }
        self.split_lock = _lock(self.env, _fold())

    def lock_plan(self, key, **scoring) -> tuple[str, str]:
        extension = synthetic_plan_content(
            walk_forward={**PLAN["walk_forward"]},
            sealed_holdout={**PLAN["sealed_holdout"]},
        )
        extension["scoring"] |= scoring
        kill = [{"metric": "synthetic.net_result", "comparison": "le", "threshold": 0}]
        body = plan_content(
            dates={"start": "2004-01-01", "end": "2006-12-31", "test_dates": ["2005-01-03"]},
            extensions={"synthetic": extension},
            kill_conditions=kill,
            title=f"Synthetic plan {key}",
        )
        created = _post(self.client, "/experiments", {"content": body}, self.human, key)
        assert created.status_code == 201, created.text
        version = created.json()["version"]
        locked = _post(
            self.client,
            f"/experiments/versions/{version['id']}/lock",
            {"expected_content_digest": version["content_digest"]},
            self.owner,
            key + "-lock",
        )
        assert locked.status_code == 200, locked.text
        return created.json()["id"], version["content_digest"]

    def configure(self, action, key):
        config = {"experiment_ref": f"{self.plan[0]}@{self.plan[1]}"}
        proposal = _post(
            self.client, f"/modules/{MODULE}/{action}", {"config": config}, self.human, key
        )
        assert proposal.status_code in (200, 201, 202), proposal.text
        approved = _approve(self.client, proposal.json(), self.owner, key + "-a")
        assert approved.status_code == 200, approved.text

    def module_status(self):
        """The digests a pinning spec names, as the enable/configure route stored them."""
        connection = _connect(self.env.state / "tessera.sqlite3")
        try:
            return get_state(connection, MODULE)
        finally:
            connection.close()

    def spec(self, *, diagnostic_input=None) -> dict:
        status = self.module_status()
        criteria = [
            {"metric": "lift_vs_baseline", "comparison": "gt", "threshold": 0, "stage_key": "gate"},
            {"metric": "lift_vs_null", "comparison": "gt", "threshold": 0},
        ]
        gate, gate_digest = _locked(self.env, "gate", {"criteria": criteria})
        outputs = [
            {"name": "result", "path": "data.json", "kind": "metrics", "max_bytes": 1024},
            {"name": "returns", "path": "periods.json", "kind": "other", "max_bytes": 16384},
        ]
        gate_stage = _stage(
            self.env,
            key="gate",
            outputs=outputs,
            metrics=[{"name": n, "path": "data.json", "json_pointer": f"/{n}"} for n in NAMES],
            gate_evidence={
                "split_lock_id": self.split_lock,
                "seed": 7,
                "metrics": [{"name": n, "partition": "test", "unit": "ratio"} for n in NAMES],
            },
        )
        stages = [gate_stage]
        if diagnostic_input is not None:
            diagnostic = _stage(self.env, key="diag", outputs=outputs)
            diagnostic["inputs"].append(diagnostic_input)
            stages.append(diagnostic)
        return _spec(self.env, *stages) | {
            "module_id": MODULE,
            "module_digest": status["module_digest"],
            "config_digest": status["config_digest"],
            "as_of": "2004-12-31T00:00:00Z",
            "experiments": [
                {"experiment_id": self.plan[0], "content_digest": self.plan[1], "role": "plan"},
                {
                    "experiment_id": gate,
                    "content_digest": gate_digest,
                    "role": "gate",
                    "stage_keys": ["gate"],
                },
            ],
        }

    def run(self, spec, scenarios) -> str:
        campaign = self.world.campaign(spec)
        self.world.scenarios = list(scenarios)
        self.world.tick_all(campaign["id"])
        return campaign["id"]

    def score(self, campaign_id, periods=WINNING, key="s"):
        body = {"periods": periods, "campaign_id": campaign_id}
        return _post(
            self.client, f"/attempt-programs/{self.program}/scores", body, self.proposer, key
        )


def _outputs(periods=WINNING) -> dict[str, str]:
    return {
        "data.json": json.dumps(dict.fromkeys(NAMES, 1.0)),
        "periods.json": periods_bytes(periods).decode("ascii"),
    }


def test_a_real_receipt_gate_score_is_accepted(tmp_path):
    real = Real(tmp_path)
    cid = real.run(real.spec(), [(0, _outputs())])
    assert real.world.status(cid) == "succeeded", dump(real.world, cid)
    scored = real.score(cid)
    assert scored.status_code == 201, scored.text
    assert scored.json()["binding"]["plan_digest"] == real.plan[1]


def _experimental_snapshot(real: Real) -> dict:
    """A released snapshot whose captured cut manifest declares a ``secmaster-experimental``
    source (the label is in the captured bytes, so the file-set integrity check holds)."""
    env = real.env
    root = real.world.tmp / "secmaster"
    root.mkdir()
    sources = [{"connector_id": "vendor.feed0", "licence_label": "secmaster-experimental"}]
    (root / "dated-rows.json").write_text(json.dumps({"sources": sources}))
    capture = capture_workspace(root.absolute())
    digest = inventory_digest(capture.inventory)
    _, snapshot = SnapshotStore(env.state).adopt_snapshot(
        env.owner, env.project["id"], "adopt-secmaster", digest, capture
    )
    payload = {
        "expected_digest": digest,
        "worker_principal_id": env.worker["id"],
        "classification": "public",
        "permits_worker_transfer": True,
        "rationale": "Synthetic experimental-labelled input release.",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
    }
    SnapshotReleaseStore(env.state).release_snapshot(
        env.owner, snapshot["id"], "release-secmaster", canonical_digest(payload), payload
    )
    declare_snapshot_public(env.state, snapshot["id"])
    return {
        "kind": "snapshot",
        "name": "master",
        "snapshot_id": snapshot["id"],
        "digest": snapshot["digest"],
        "data_class": "public",
    }


def _code_only(real: Real) -> dict:
    return {**_outputs(), "periods.json": "[]"}


def test_b1_a_module_less_program_is_refused_a_real_receipt_gate_score(tmp_path):
    real = Real(tmp_path, program_module=False)
    cid = real.run(real.spec(), [(0, _outputs())])
    assert real.world.status(cid) == "succeeded", dump(real.world, cid)
    refused = real.score(cid)
    assert (refused.status_code, refused.json()["code"]) == (409, "campaign_not_in_program")


def test_b2_returns_from_a_diagnostic_stage_on_experimental_data_are_refused(tmp_path):
    real = Real(tmp_path)
    labelled = _experimental_snapshot(real)
    spec = real.spec(diagnostic_input=labelled)
    # The gate stage writes other returns; only the diagnostic stage writes WINNING.
    cid = real.run(spec, [(0, _code_only(real)), (0, _outputs())])
    assert real.world.status(cid) == "succeeded", dump(real.world, cid)
    # The diagnostic stage's input really is experimental by the F-B4 labeller.
    connection = _connect(real.env.state / "tessera.sqlite3")
    try:
        row = connection.execute("SELECT spec_json FROM campaigns WHERE id=?", (cid,)).fetchone()
        labels = effective_labels(
            connection,
            normalize(parse_spec_json(row["spec_json"])),
            "diag",
            org_id="org_local",
            project_id=real.env.project["id"],
            snapshot_labeller=_snapshot_labeller,
        )
    finally:
        connection.close()
    assert any(is_experimental_label(label.removeprefix("declared:")) for label in labels["master"])
    refused = real.score(cid)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")
    assert "not a gate stage" in refused.json()["detail"]


def test_b2_returns_from_a_failed_attempt_are_refused(tmp_path):
    real = Real(tmp_path)
    cid = real.run(real.spec(), [(9, _outputs())] * 5)
    assert real.world.status(cid) != "succeeded", dump(real.world, cid)
    refused = real.score(cid)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] in ("score_output_unbound", "receipt_missing")


def test_m1_a_receipt_is_refused_after_the_plan_is_relocked_and_the_config_repointed(tmp_path):
    real = Real(tmp_path)
    cid = real.run(real.spec(), [(0, _outputs())])
    assert real.world.status(cid) == "succeeded", dump(real.world, cid)
    real.plan = real.lock_plan("p2", bps_per_turn=0.0, kill_threshold=-5.0)
    real.configure("configure", "cf")
    refused = real.score(cid)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_plan_mismatch")
