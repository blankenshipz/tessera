"""One synthetic strategy campaign, from ingested cuts to a stored gate score (S53c.3).

Real here: the plan lock, module enablement, split lock and attempt program go through their
routes; the cuts are adopted snapshots; the campaign runner, the local CPU provider, the worker's
input staging and output collection run in process; and both stage commands run as processes. The
strategy stage is ``entry.py`` beside the packages the Dockerfile copies, with ``python -I``.

Not real: there is no container. The harness's adapter stands in for Docker, so the image, its
mounts, its user and its lack of a network are not tested, and ``/inputs`` and ``/outputs`` in a
command are replaced by the directories Docker would mount there. The gate experiment is written
to the store as locked, as the other campaign tests do.

The gate criterion is the number of periods scored. The stage writes no lift over a baseline or a
null, so ``beat_baseline_and_null`` is met in form only, and nothing here says the strategy earns
anything. Synthetic data; no provider or paid call.

The run decides on every session of the panel that can: more than the 128 output paths a stage may
declare. The worker refuses outputs that hold any undeclared file, so the forecast files of all
sessions must be one output.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from campaign_runner_harness import ScriptedAdapter, World, dump
from fastapi.testclient import TestClient
from test_campaign_code_receipts import _grants_to, _receipt, _spec, _stage
from test_research_experiments import content as plan_content
from test_research_module_governance import DESKTOP_OWNER_LABEL, _approve, _post
from test_research_split_checks import _locked
from test_trading_strategy_runner_synthetic import CONNECTOR, SPEC
from test_trading_strategy_workload_files import image  # noqa: F401  (a fixture)
from trading_package import install_trading

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in (
    "tessera-trading",
    "tessera-trading-panel",
    "tessera-trading-forecast",
    "tessera-trading-book",
    "tessera-trading-historicaldata",
    "tessera-trading-securitymaster",
    "tessera-connector-edgar",
    "tessera-trading-strategy",
):
    if str(_PACKAGES / _name / "src") not in sys.path:
        sys.path.insert(0, str(_PACKAGES / _name / "src"))

from tessera_trading_panel import Panel, SynthSpec, planted_final_returns, synthesize  # noqa: E402
from tessera_trading_securitymaster.policy import FinalReturnPolicy  # noqa: E402
from tessera_trading_strategy import runner, score_client  # noqa: E402
from tessera_trading_strategy.errors import StrategyError  # noqa: E402
from tessera_trading_strategy.returns_writer import bps_per_turn  # noqa: E402

from tessera_control.api import create_app  # noqa: E402
from tessera_control.campaign_fetch_outputs import fetch  # noqa: E402
from tessera_control.dated_rows import (  # noqa: E402
    CutSource,
    DatedRowLog,
    NewObservation,
    write_cut,
)
from tessera_control.evaluation_models import reset_metric_categories  # noqa: E402
from tessera_control.plan_enforcement import (  # noqa: E402
    _UNENFORCED_POLICY_TERMS,
    UNENFORCED_SCORING_TERMS,
)
from tessera_control.research_module_state import get_state  # noqa: E402
from tessera_control.research_modules import reset_modules  # noqa: E402
from tessera_control.score_terms import producing_attempt  # noqa: E402
from tessera_control.snapshots import SnapshotStore  # noqa: E402
from tessera_control.split_policy import purged_walk_forward  # noqa: E402
from tessera_control.store import _connect  # noqa: E402
from tessera_control.workspace import capture_workspace, inventory_digest  # noqa: E402
from tessera_worker.service import DevelopmentWorkerService  # noqa: E402

MODULE = "tessera.trading"
STAGE = "strategy"  # the stage key a run without ``trials`` declares
POLICY_FILE = runner.MASTER_POLICY_FILE
RECORDED = "2024-01-01T00:00:00Z"
CUTS = 3  # one inline snapshot holds 16 MiB, and the panel's rows are about twice that
MAX_DECLARED_OUTPUTS = 128  # core's limit for one stage
KNOWN_BEFORE_THE_FOLD = "2010-01-04T00:00:00Z"


@pytest.fixture(autouse=True)
def _trading_installed(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_trading(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


class ProcessAdapter(ScriptedAdapter):
    """The harness's stand-in for Docker, but ``start`` runs the stage's own command."""

    def __init__(self, lib: Path, ran: list) -> None:
        super().__init__(0, {})
        self.lib, self.ran = lib, ran

    def start(self, operation):
        mounts = {
            "/inputs": operation.input_directory,
            "/outputs": operation.development_output.directory,
        }
        argv = list(operation.argv)
        if argv[0] == "/tessera/bin/run":  # workloads/trading-strategy/run, and its defaults
            entry = [sys.executable, "-I", str(self.lib / "entry.py")]
            argv = [*entry, "--inputs", "/inputs", "--outputs", "/outputs", *argv[1:]]
        for path, directory in mounts.items():
            argv = [
                str(directory) + word[len(path) :]
                if word == path or word.startswith(path + "/")
                else word
                for word in argv
            ]
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=600, env={"PATH": "/usr/bin:/bin"}
        )
        self.exit_code = done.returncode
        self.ran.append(done)
        return super().start(operation)


class ProcessWorld(World):
    def __init__(self, tmp_path: Path, lib: Path) -> None:
        super().__init__(tmp_path)
        self.lib, self.ran = lib, []

    def _service(self, config):
        adapter = ProcessAdapter(self.lib, self.ran)
        adapter.development_output_root = (
            config.development_output_root / "development-only-cpu-outputs" / "workspaces"
        )

        def finish(_):
            adapter.state = "exited"

        return DevelopmentWorkerService(config, channel=self.channel, adapter=adapter, sleep=finish)


def _log(path: Path, observations: list[NewObservation]) -> DatedRowLog:
    log = DatedRowLog(path)
    log.append(observations, recorded_at=RECORDED)
    return log


def _ingest(world: World, name: str, directory: Path, available_at: str | None = None) -> dict:
    """Adopt a directory as a snapshot; the stage input that delivers it as ``/inputs/<name>``."""
    if available_at is not None:  # a cut's own as_of says it
        manifest = json.dumps({"available_at": available_at})
        (directory / "dataset-manifest.json").write_text(manifest)
    capture = capture_workspace(directory.absolute())
    digest = inventory_digest(capture.inventory)
    env = world.env
    _, snapshot = SnapshotStore(env.state).adopt_snapshot(
        env.owner, env.project["id"], f"adopt-{name}", digest, capture
    )
    return {
        "kind": "snapshot",
        "name": name,
        "snapshot_id": snapshot["id"],
        "digest": snapshot["digest"],
        "data_class": "private_derived",
    }


def _ingest_panel(world: World, root: Path) -> tuple[list[dict], Panel]:
    """The synthetic panel as cuts, and the security master that has its delisting."""
    panel = synthesize(
        SynthSpec(
            seed=11,
            start="2010-01-04",
            sessions=420,
            names=24,
            arm="favourable",
            ic=0.4,
            shifts=(),
        )
    )
    as_of = panel.to_json()["as_of"]
    rows = sorted(panel.rows, key=lambda row: row.order)
    size = -(-len(rows) // CUTS)
    inputs = []
    for part in range(CUTS):
        log = _log(
            root / "logs" / f"rows{part}.jsonl",
            [
                NewObservation(
                    entity=row.entity,
                    field=row.field,
                    event_time=row.event_time,
                    known_at=row.known_at,
                    source=CONNECTOR,
                    payload_sha256="a" * 64,
                    value=row.value,
                    dimension=row.dimension,
                )
                for row in rows[part * size : (part + 1) * size]
            ],
        )
        directory = root / f"panel{part}"
        sources = [CutSource(CONNECTOR, "synthetic", "source")]
        write_cut(log, directory, as_of=as_of, mode="vintages", sources=sources)
        inputs.append(_ingest(world, f"panel{part}", directory))

    # The master, as real data has it, rather than the synthetic-only final-returns.json.
    (final,) = planted_final_returns(panel)
    seen = "2011-09-01T00:00:00Z"
    facts = [
        ("seen", seen, True),
        ("symbol", seen, "ZZZT"),
        ("status", seen, "delisted"),
        ("symbol_since", KNOWN_BEFORE_THE_FOLD, "ZZZT"),
        ("delisted_at", seen, final.last_session),
        ("price_entity", seen, final.entity),
        ("first_trade", KNOWN_BEFORE_THE_FOLD, 50.0),
        ("last_trade", f"{final.last_session}T00:00:00Z", 40.0),
    ]
    master = root / "master"
    _log(
        master / "vendor.jsonl",
        [
            NewObservation(
                entity="historicaldata.net:ZZZT",
                field=f"vendor.{name}",
                event_time=event_time,
                known_at=seen,
                source="trading.securitymaster.vendor",
                payload_sha256="b" * 64,
                value=value,
            )
            for name, event_time, value in facts
        ],
    )
    (master / POLICY_FILE).write_bytes(_policy())
    inputs.append(_ingest(world, runner.MASTER_DIR, master, as_of))
    return inputs, panel


def _policy() -> bytes:
    """The final-return policy file the plan pins, in the canonical form its digest is of."""
    policy = FinalReturnPolicy(policy_id="synthetic-e2e", description="Synthetic test policy.")
    text = json.dumps(policy.content(), sort_keys=True, separators=(",", ":"))
    assert sha256(text.encode()).hexdigest() == policy.digest
    return text.encode()


def _directory(root: Path, name: str, content: bytes) -> Path:
    root.mkdir()
    (root / name).write_bytes(content)
    return root


class Control:
    """The control app, with the plan locked, Trading enabled and a program, all by route."""

    def __init__(self, world: World) -> None:
        env = self.env = world.env
        self.client = TestClient(create_app(env.state), raise_server_exceptions=False)
        name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
        self.owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
        env.human()
        self.human = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}
        self.plan = self._lock_plan()
        config = {"experiment_ref": "@".join(self.plan)}
        proposal = self.post(f"/modules/{MODULE}/enable", {"config": config}, self.human, "en")
        approved = _approve(self.client, proposal, self.owner, "en-a")
        assert approved.status_code == 200, approved.text
        connection = _connect(env.state / "tessera.sqlite3")
        try:
            self.module = get_state(connection, MODULE)
        finally:
            connection.close()
        program = {"name": "strategy", "module_id": MODULE}
        self.program = self.post("/attempt-programs", program, self.owner, "prog")["id"]

    def post(self, path: str, body: dict, headers: dict, key: str) -> dict:
        response = _post(self.client, path, body, headers, key)
        assert response.status_code in (200, 201, 202), response.text
        return response.json()

    def get(self, path: str) -> dict:
        response = self.client.get(path, headers=self.owner)
        assert response.status_code == 200, response.text
        return response.json()

    def __call__(self, method: str, path: str, body: dict | None, key: str | None):
        """The transport of core's CLI and of ``score_client``: loopback there, in process here."""
        headers = self.owner if key is None else self.owner | {"Idempotency-Key": key}
        response = self.client.request(method, path, json=body, headers=headers)
        return response.status_code, response.json()

    def fetch_bytes(self, path: str):
        response = self.client.get(path, headers=self.owner)
        digest = response.headers.get("X-Tessera-Artifact-Sha256")
        return response.status_code, digest, response.content

    def _lock_plan(self) -> tuple[str, str]:
        import tessera_trading

        example = tessera_trading.example_experiment()
        spec = runner.load_run_settings(SPEC).spec
        extension = example | {
            "status": "LOCKED",
            "status_note": "Synthetic end-to-end test.",
            "walk_forward": example["walk_forward"]
            | {"start": "2010-01-01", "end": "2011-12-31", "test_years": [2011]},
            "sealed_holdout": {
                "description": "Synthetic: the year after the walk-forward.",
                "start": "2012-01-01",
                "end": "2012-12-31",
                "seal_waiver": "Synthetic: there is no holdout data to seal.",
            },
            # The master has no reason for the delisting, so its final return is an assumed one.
            "delisting_policy_ref": {
                "policy_digest": sha256(_policy()).hexdigest(),
                "accept_assumed": True,
            },
            "scoring": example["scoring"]
            | {
                "bps_per_turn": bps_per_turn(spec),
                "gate_stage": STAGE,
                "gate_output": "periods.json",
            },
        }
        # None of the terms core refuses to act on until it enforces them.
        assert not set(UNENFORCED_SCORING_TERMS) & set(extension["scoring"])
        for field in _UNENFORCED_POLICY_TERMS.values():
            parent, _, name = field.rpartition(".")
            assert name not in (extension[parent] if parent else extension)
        body = plan_content(
            dates={"start": "2010-01-01", "end": "2011-12-31", "test_dates": ["2011-01-03"]},
            extensions={"trading": extension},
            kill_conditions=[{"metric": "trading.net_sharpe", "comparison": "le", "threshold": 0}],
            title="Synthetic strategy plan",
        )
        created = self.post("/experiments", {"content": body}, self.human, "plan")
        version = created["version"]
        self.post(
            f"/experiments/versions/{version['id']}/lock",
            {"expected_content_digest": version["content_digest"]},
            self.owner,
            "plan-lock",
        )
        return created["id"], version["content_digest"]

    def lock_fold(self) -> str:
        """The plan's one fold, on the synthetic calendar: every weekday is a session."""
        first = date(2010, 1, 1)
        days = [first + timedelta(days=n) for n in range(3 * 365)]
        sessions = [day.isoformat() for day in days if day.weekday() < 5]
        fold = purged_walk_forward(
            sessions,
            test_start="2011-01-01",
            test_end="2011-12-31",
            embargo_sessions=3,
            label_horizon=1,
        )
        partitions = {name: {"keys": list(p.keys)} for name, p in fold.partitions().items()}
        partitions["holdout"] = {"keys": [d for d in sessions if d >= "2012-01-09"]}
        path = f"/projects/{self.env.project['id']}/split-locks"
        return self.post(path, {"name": "2011", "partitions": partitions}, self.owner, "fold")["id"]


def _campaign(
    world: World, control: Control, inputs: list[dict], panel: Panel, root: Path
) -> tuple[dict, set[str]]:
    """``policy`` hands over the pinned policy file, as an output so that the receipt records the
    file's own digest; ``strategy`` is the gate stage and runs the image's entrypoint. Also
    returns the paths it declares."""
    env = world.env
    paths = [*runner.OUTPUT_FILES, runner.SETTINGS_FILE, runner.FORECASTS_FILE]
    spec_file = _directory(root / "spec", runner.SPEC_FILE, json.dumps(SPEC).encode())
    policy_file = _directory(root / "policy", POLICY_FILE, _policy())
    count = {"name": "periods_scored", "path": "run.json", "json_pointer": "/period_count"}
    policy = _stage(
        env,
        key="policy",
        # A stage's only input is /inputs itself; several are /inputs/<name>.
        argv=["cp", f"/inputs/{POLICY_FILE}", f"/outputs/{POLICY_FILE}"],
        inputs=[_ingest(world, "policy", policy_file, KNOWN_BEFORE_THE_FOLD)],
        outputs=[{"name": "policy", "path": POLICY_FILE, "kind": "other", "max_bytes": 4096}],
    )
    strategy = _stage(
        env,
        key=STAGE,
        argv=["/tessera/bin/run", "--spec", f"/inputs/spec/{runner.SPEC_FILE}"],
        inputs=[
            *inputs,
            _ingest(world, "spec", spec_file, KNOWN_BEFORE_THE_FOLD),
            {"kind": "stage", "name": "pinned", "stage": "policy", "outputs": ["policy"]},
        ],
        outputs=[
            {
                "name": f"output{number}",
                "path": path,
                "kind": "metrics" if path == runner.RUN_FILE else "other",
                "max_bytes": 2**20 if path == runner.FORECASTS_FILE else 65536,
            }
            for number, path in enumerate(paths)
        ],
        metrics=[count],
        max_duration_seconds=600,
        gate_evidence={
            "split_lock_id": control.lock_fold(),
            "seed": 0,
            "metrics": [{"name": count["name"], "partition": "test", "unit": "count"}],
            # They hold the test year, which only a declared test input may.
            "test_inputs": [item["name"] for item in inputs],
        },
    )
    criterion = {"metric": count["name"], "comparison": "gt", "threshold": 0, "stage_key": STAGE}
    gate, gate_digest = _locked(env, "gate", {"criteria": [criterion]})
    plan, plan_digest = control.plan
    document = _spec(env, policy, strategy) | {
        "module_id": MODULE,
        "module_digest": control.module["module_digest"],
        "config_digest": control.module["config_digest"],
        "as_of": panel.to_json()["as_of"],
        "experiments": [
            {"experiment_id": plan, "content_digest": plan_digest, "role": "plan"},
            {
                "experiment_id": gate,
                "content_digest": gate_digest,
                "role": "gate",
                "stage_keys": [STAGE],
            },
        ],
    }
    return document, set(paths)


def test_a_synthetic_campaign_ends_in_a_score_bound_to_the_stage_output(tmp_path, image):  # noqa: F811
    world = ProcessWorld(tmp_path, image)
    _grants_to(world)
    control = Control(world)
    root = tmp_path / "ingest"
    root.mkdir()
    inputs, panel = _ingest_panel(world, root)
    spec, declared = _campaign(world, control, inputs, panel, root)

    campaign = world.campaign(spec)["id"]
    world.tick_all(campaign)
    commands = [(done.returncode, done.stderr[-2000:]) for done in world.ran]
    assert world.status(campaign) == "succeeded", (dump(world, campaign), commands)
    assert commands == [(0, ""), (0, "")]

    # Collect the outputs as the operator does. The receipt names the bytes the stage wrote, as
    # the entrypoint printed them, and those are the bytes control kept.
    printed = json.loads(world.ran[1].stdout)
    fetch(control, campaign, tmp_path / "fetched", STAGE)
    receipt = _receipt(world, campaign)
    (stage,) = [item for item in receipt["stages"] if item["stage_key"] == STAGE]
    (attempt,) = stage["attempts"]
    recorded = {i["path"]: i["sha256"] for i in attempt["io"] if i["direction"] == "output"}
    assert set(recorded) == declared
    assert len(declared) == 9 < MAX_DECLARED_OUTPUTS // 2
    # A fetched file has its output's name; the run's own names are the declared paths.
    outputs = tmp_path / "outputs"
    (stage_spec,) = [item for item in spec["stages"] if item["key"] == STAGE]
    for output in stage_spec["outputs"]:
        path = outputs / output["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((tmp_path / "fetched" / STAGE / output["name"]).read_bytes())
    returned = {name: recorded[name] for name in runner.OUTPUT_FILES}
    assert returned == printed["outputs"] == runner.verify_outputs(outputs)

    # The trial declaration is one of those outputs, and it is of this stage.
    trials = json.loads((outputs / "trial_count.json").read_bytes())
    assert (trials["kind"], trials["configurations_tried"]) == ("trial_count", 1)
    assert trials["stage_key"] == STAGE
    # The run used all three cuts, and the master: with the delisted name's final return, only its
    # last session, which has no next open to enter at, is left without a label.
    assert len(json.loads((outputs / "run.json").read_bytes())["cut_ids"]) == CUTS
    left_out = json.loads((outputs / "exclusions.json").read_bytes())["exclusions"]
    (final,) = planted_final_returns(panel)
    unlabelled = {i["session"] for i in left_out["labels"] if i["entity"] == final.entity}
    assert unlabelled == {final.last_session}
    assert left_out["final_returns_unmatched"] == left_out["held_without_final_return"] == []

    # compute, then record, by the client the operator's command uses.
    returns = score_client.read_bound_returns(outputs)
    assert returns.digest == recorded["periods.json"]

    def submit(bound, key):
        return score_client.submit_score(
            bound,
            program_id=control.program,
            campaign_id=campaign,
            idempotency_key=key,
            transport=control,
        )

    submitted = submit(returns, "score")
    assert submitted["periods_digest"] == recorded["periods.json"]

    # The stored score, read back: this receipt, this plan, this stage, all of its periods.
    scores = f"/attempt-programs/{control.program}/scores"
    (stored,) = control.get(scores)["scores"]
    assert stored["id"] == submitted["score_id"]
    assert stored["result_digest"] == submitted["result_digest"]
    assert (stored["role"], stored["campaign_id"]) == ("gate", campaign)
    row = world.row("SELECT receipt_digest FROM campaign_receipts WHERE campaign_id=?", campaign)
    assert stored["receipt_digest"] == row["receipt_digest"]
    assert stored["binding"]["plan_digest"] == control.plan[1]
    assert producing_attempt(receipt, submitted["periods_digest"], {STAGE})[0] == STAGE
    assert printed["periods"] == len(returns.periods) > MAX_DECLARED_OUTPUTS
    bundle = (outputs / runner.FORECASTS_FILE).read_bytes()
    assert len(runner.split_forecasts(bundle)) == len(returns.periods)

    # One changed return is no output of the stage: refused, and no second score.
    first = returns.periods[0]
    changed = [first | {"gross_return": first["gross_return"] + 0.01}, *returns.periods[1:]]
    with pytest.raises(StrategyError) as refused:
        submit(SimpleNamespace(periods=changed, digest=""), "changed")
    assert refused.value.code == "score_output_unbound"
    assert len(control.get(scores)["scores"]) == 1
    computes = control.get(f"/attempt-programs/{control.program}/score-computes")["computes"]
    assert sorted(item["outcome"] for item in computes) == ["computed", "refused"]
