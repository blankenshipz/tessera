"""A fresh Trading-only instance, from plan lock to a receipt-bound gate score (change 3).

The outer test starts a fresh interpreter (the ``PROBE`` pattern of
``test_trading_optional_absent``) whose import path holds core's ``src``, the
``tessera-trading`` package source and the third-party libraries only: the installed
``tessera*`` distributions are left off the path, every other optional distribution is blocked,
and ``tessera.research_modules`` discovers Trading from a temporary ``dist-info`` whose
``entry_points.txt`` is built from ``packages/tessera-trading/pyproject.toml``. No ``pip`` and no
patched discovery. Inside, :func:`test_inner_trading_only_instance` drives a new state directory
through the HTTP API: no Salad provider, Trading discovered but not enabled, EXAMPLE and DRAFT
plans refused, a synthetic plan locked by the owner and the module enabled, a module-pinned
campaign with gate stages and split locks run on the local worker to a real receipt, and a gate
score recorded with only ``periods`` and ``campaign_id`` and bound to that receipt and plan.

Synthetic tickers, round fake numbers, no provider or paid call. The inner test runs only in the
fresh interpreter (``TESSERA_STANDALONE_INNER=1``). Run by name:
``pytest tests/test_trading_standalone_instance.py``.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import os
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
PACKAGE = ROOT / "packages" / "tessera-trading"
INNER = os.environ.get("TESSERA_STANDALONE_INNER") == "1"
MODULE = "tessera.trading"
NAMES = ("lift_vs_baseline", "lift_vs_null")
# A synthetic delisting-policy file (canonical JSON); not anyone's policy.
POLICY = b'{"policy_id":"synthetic-policy","version":"v0"}'
BLOCKED = (
    "tessera_trading_",  # the historicaldata and securitymaster distributions
    "tessera_connector_",
    "tessera_storage_",
)

# Installs the import blocker, then runs the inner test with pytest in this interpreter.
PROBE = r"""
import sys

BLOCKED = tuple(sys.argv[1].split(","))

class Block:
    def find_spec(self, name, path=None, target=None):
        if name.startswith(BLOCKED):
            raise ModuleNotFoundError("No module named " + repr(name))

sys.meta_path.insert(0, Block())
import pytest

inner = sys.argv[2] + "::" + sys.argv[3]
sys.exit(pytest.main(["-p", "no:cacheprovider", "-q", "-x", inner]))
"""


def _dist_info(site: Path) -> None:
    """A ``dist-info`` for tessera-trading built from its ``pyproject.toml``, as an install
    would write it (only the files ``importlib.metadata`` reads)."""
    project = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    info = site / f"{project['name'].replace('-', '_')}-{project['version']}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {project['name']}\nVersion: {project['version']}\n"
    )
    lines = []
    for group, entries in project["entry-points"].items():
        lines.append(f"[{group}]")
        lines.extend(f"{name} = {value}" for name, value in entries.items())
    (info / "entry_points.txt").write_text("\n".join(lines) + "\n")


def _site(tmp_path: Path) -> Path:
    """Third-party libraries, core's packages and tessera_trading only, each linked in."""
    site = tmp_path / "site"
    site.mkdir()
    purelib = Path(sysconfig.get_paths()["purelib"])
    for entry in purelib.iterdir():
        lowered = entry.name.lower()
        if lowered.startswith(("tessera", "__editable__", "_virtualenv")) or entry.suffix == ".pth":
            continue
        (site / entry.name).symlink_to(entry)
    for entry in (ROOT / "src").iterdir():
        if entry.is_dir() and entry.name.startswith("tessera_") and entry.suffix == "":
            (site / entry.name).symlink_to(entry)
    (site / "tessera_trading").symlink_to(PACKAGE / "src" / "tessera_trading")
    _dist_info(site)
    return site


def _run_inner(tmp_path: Path, name: str) -> None:
    """Run the inner test ``name`` in a fresh interpreter and require that it passed."""
    site = _site(tmp_path)
    result = subprocess.run(
        [sys.executable, "-S", "-c", PROBE, ",".join(BLOCKED), str(Path(__file__)), name],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            "PYTHONPATH": os.pathsep.join([str(TESTS), str(site)]),
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "TESSERA_STANDALONE_INNER": "1",
        },
        timeout=600,
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-6000:]
    assert "1 passed" in result.stdout, result.stdout[-3000:]


@pytest.mark.skipif(INNER, reason="the outer launcher does not run inside the fresh interpreter")
def test_fresh_trading_only_instance_from_plan_lock_to_receipt_bound_gate_score(tmp_path):
    _run_inner(tmp_path, "test_inner_trading_only_instance")


@pytest.mark.skipif(INNER, reason="the outer launcher does not run inside the fresh interpreter")
def test_fresh_trading_only_instance_runs_a_two_year_walk_forward(tmp_path):
    _run_inner(tmp_path, "test_inner_two_year_walk_forward")


@pytest.mark.skipif(INNER, reason="the outer launcher does not run inside the fresh interpreter")
def test_the_standalone_operator_example_loads_and_has_no_salad_provider(tmp_path):
    from tessera_control.campaign_provider_worker import ProvidersFile
    from tessera_control.campaign_providers import load_providers_file

    example = ROOT / "docs" / "examples" / "trading-standalone.operator.example.json"
    copy = tmp_path / "providers.json"  # the loader reads only an owner-only (0600) file
    copy.write_bytes(example.read_bytes())
    copy.chmod(0o600)
    document = load_providers_file(copy)
    parsed = ProvidersFile.model_validate(document)
    assert parsed.local_docker is not None
    assert parsed.local_docker.worker_principal_id == "<worker-principal-id>"
    assert parsed.self_hosted == []
    assert not [key for key in document if "salad" in key.lower()]
    assert parsed.salad_profiles is None and parsed.salad_credential_directory is None


# --- the inner test: runs only in the fresh interpreter ------------------------------------


@pytest.mark.skipif(not INNER, reason="runs only in the fresh interpreter the outer test starts")
def test_inner_trading_only_instance(tmp_path, monkeypatch):
    import tessera_trading
    from campaign_runner_harness import dump
    from fastapi.testclient import TestClient
    from test_campaign_code_receipts import _spec, _stage
    from test_license_labels import extra_snapshot, snap
    from test_research_experiments import content as plan_content
    from test_research_module_governance import DESKTOP_OWNER_LABEL, _approve, _post
    from test_research_split_checks import PLAN, _fold, _lock, _locked, _world

    from tessera_control import availability, research_modules
    from tessera_control.api import create_app
    from tessera_control.campaign_models import normalize, parse_spec
    from tessera_control.campaign_store import CampaignStore, Conflict, LicenseRefused
    from tessera_control.experimental_inputs import ExperimentalInputRefused
    from tessera_control.migrations import LATEST_SCHEMA_VERSION
    from tessera_control.research_experiments import locked_experiment_extension
    from tessera_control.research_module_state import get_state
    from tessera_control.score_terms import periods_bytes
    from tessera_control.store import _connect

    assert Path(tessera_trading.__file__).resolve().is_relative_to(PACKAGE / "src")
    assert not [m for m in sys.modules if m.startswith(BLOCKED)]
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: "2004-06-01T00:00:00Z"
    )

    # 1. A new state directory, created and migrated; Trading discovered, not enabled.
    world = _world(tmp_path)
    env = world.env
    database = env.state / "tessera.sqlite3"
    connection = _connect(database)
    try:
        version = connection.execute("SELECT schema_version FROM schema_meta").fetchone()[0]
        assert version == LATEST_SCHEMA_VERSION
        assert get_state(connection, MODULE) is None
    finally:
        connection.close()
    discovered = {item["plugin_name"]: item for item in research_modules.discover_all()}
    assert set(discovered) == {"trading"}, discovered
    assert discovered["trading"]["broken"] is None
    assert discovered["trading"]["manifest"].module_id == MODULE
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    _assert_no_salad(env, client, owner)
    env.human()
    human = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}

    # The plan pins a synthetic delisting-policy file by its sha256. An upstream stage writes it;
    # each gate stage receives it as a stage input, so the receipt records the file's own sha256.
    policy_digest = hashlib.sha256(POLICY).hexdigest()
    policy_input = {
        "kind": "stage",
        "name": "delisting_policy",
        "stage": "policy",
        "outputs": ["policy"],
    }

    # The plan pins a second synthetic snapshot as its sealed holdout, with no claim scope:
    # from the lock on, no stage of any campaign may read it.
    sealed = extra_snapshot(env)
    connection = _connect(database)
    try:
        # extra_snapshot copies the fixture's manifest, so give the sealed snapshot files of its
        # own: a plan seals by file hash too, and real holdout data shares none with the code.
        manifest = json.loads(
            connection.execute(
                "SELECT manifest_json FROM source_snapshots WHERE id=?", (sealed,)
            ).fetchone()[0]
        )
        for number, entry in enumerate(manifest["entries"]):
            entry["sha256"] = hashlib.sha256(f"sealed-holdout-{number}".encode()).hexdigest()
        connection.execute(
            "UPDATE source_snapshots SET manifest_json=? WHERE id=?",
            (json.dumps(manifest), sealed),
        )
        connection.commit()
        sealed_digest = connection.execute(
            "SELECT digest FROM source_snapshots WHERE id=?", (sealed,)
        ).fetchone()[0]
    finally:
        connection.close()
    assert sealed_digest != env.snapshot_digest
    holdout_pin = {"snapshot_id": sealed, "digest": sealed_digest}

    def extension(**changes):
        example = tessera_trading.example_experiment()
        return (
            example
            | {
                "status": "LOCKED",
                "status_note": "Synthetic test experiment.",
                "delisting_policy_ref": {"policy_digest": policy_digest, "accept_assumed": False},
                "walk_forward": {**example["walk_forward"], **PLAN["walk_forward"]},
                "sealed_holdout": {
                    **example["sealed_holdout"],
                    **PLAN["sealed_holdout"],
                    "snapshot": holdout_pin,
                },
            }
            | changes
        )

    def lock_plan(key, ext):
        body = plan_content(
            dates={"start": "2004-01-01", "end": "2006-12-31", "test_dates": ["2005-01-03"]},
            extensions={"trading": ext},
            kill_conditions=[{"metric": NAMES[1], "comparison": "le", "threshold": 0}],
            title=f"Synthetic Trading plan {key}",
        )
        created = _post(client, "/experiments", {"content": body}, human, key)
        if created.status_code != 201:
            return created
        version = created.json()["version"]
        locked = _post(
            client,
            f"/experiments/versions/{version['id']}/lock",
            {"expected_content_digest": version["content_digest"]},
            owner,
            key + "-lock",
        )
        if locked.status_code != 200:
            return locked
        return created.json()["id"], version["content_digest"]

    def configure(action, key, plan):
        config = {"experiment_ref": f"{plan[0]}@{plan[1]}"}
        proposal = _post(client, f"/modules/{MODULE}/{action}", {"config": config}, human, key)
        if proposal.status_code not in (200, 201, 202):
            return proposal
        return _approve(client, proposal.json(), owner, key + "-a")

    # 2. The EXAMPLE plan and a DRAFT plan cannot enable the module. The Trading extension
    # validates against the installed (not enabled) module, so the experiment can be created;
    # whether it is refused at create/lock or at enable, it is refused for its own status.
    # The API reports ``module_config_refused`` with the module's own coded reason
    # (``config_refused:plan_status_*``); the module's hook, run over the same database,
    # gives the same reason.
    reasons = {
        "EXAMPLE": ("must not be the EXAMPLE", "config_refused:plan_status_example"),
        "DRAFT": ("must have status LOCKED", "config_refused:plan_status_not_locked"),
    }
    for status, (reason, coded) in reasons.items():
        attempt = lock_plan(status.lower(), extension(status=status))
        assert isinstance(attempt, tuple), attempt.text
        refused = configure("enable", f"en-{status.lower()}", attempt)
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "module_config_refused", refused.text
        assert coded in refused.json()["detail"], refused.text
        connection = _connect(database)
        try:
            with pytest.raises(ValueError, match=reason):
                tessera_trading.validate_instance_config(
                    {"experiment_ref": f"{attempt[0]}@{attempt[1]}"},
                    resolve=functools.partial(locked_experiment_extension, connection),
                )
        finally:
            connection.close()
    # A LOCKED plan whose sealed holdout names no snapshot (and states no waiver) is refused
    # through the propose/approve route with the module's coded reason.
    unsealed_holdout = {**extension()["sealed_holdout"], "snapshot": None}
    unsealed = lock_plan("unsealed", extension(sealed_holdout=unsealed_holdout))
    assert isinstance(unsealed, tuple), unsealed.text
    refused = configure("enable", "en-unsealed", unsealed)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "module_config_refused", refused.text
    assert "config_refused:plan_holdout_not_sealed" in refused.json()["detail"], refused.text
    connection = _connect(database)
    try:
        assert get_state(connection, MODULE) is None
    finally:
        connection.close()

    # 3. A synthetic plan locked through the owner API; the module enabled against it.
    plan = lock_plan("p1", extension())
    assert isinstance(plan, tuple), plan.text
    enabled = configure("enable", "en", plan)
    assert enabled.status_code == 200, enabled.text
    connection = _connect(database)
    try:
        status = get_state(connection, MODULE)
    finally:
        connection.close()
    assert status and status["enabled"]

    created = _post(
        client, "/attempt-programs", {"name": "alpha", "module_id": MODULE}, owner, "prog"
    )
    assert created.status_code == 201, created.text
    program = created.json()["id"]
    env.agent(["experiments:propose", "experiments:read"], name="scorer")
    proposer = {
        "Authorization": "Bearer synthetic-scorer-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }

    # 4. A module-pinned campaign: one gate stage per plan test year, each with its split lock
    # and the pinned delisting policy as an input, run on the local worker to a receipt.
    test_years = PLAN["walk_forward"]["test_years"]
    locks = {year: _lock(env, _fold(year=year)) for year in test_years}

    def spec(*, extra_inputs=(), provider=None, pinned=True):
        criteria = [
            {"metric": n, "comparison": "gt", "threshold": 0, "stage_key": "gate0"} for n in NAMES
        ][:1] + [{"metric": NAMES[1], "comparison": "gt", "threshold": 0}]
        gate, gate_digest = _locked(env, "gate", {"criteria": criteria})
        outputs = [
            {"name": "result", "path": "data.json", "kind": "metrics", "max_bytes": 1024},
            {"name": "returns", "path": "periods.json", "kind": "other", "max_bytes": 16384},
        ]
        policy_outputs = [
            {"name": "policy", "path": "policy.json", "kind": "other", "max_bytes": 1024}
        ]
        stages = [_stage(env, key="policy", outputs=policy_outputs)]
        for index, year in enumerate(test_years):
            stage = _stage(
                env,
                key=f"gate{index}",
                outputs=outputs,
                metrics=[{"name": n, "path": "data.json", "json_pointer": f"/{n}"} for n in NAMES],
                gate_evidence={
                    "split_lock_id": locks[year],
                    "seed": 7,
                    "metrics": [{"name": n, "partition": "test", "unit": "ratio"} for n in NAMES],
                },
            )
            stage["inputs"].extend([*([policy_input] if pinned else []), *extra_inputs])
            if provider is not None:
                stage["provider"] = provider
            stages.append(stage)
        return _spec(env, *stages) | {
            "module_id": MODULE,
            "module_digest": status["module_digest"],
            "config_digest": status["config_digest"],
            "as_of": "2004-12-31T00:00:00Z",
            "experiments": [
                {"experiment_id": plan[0], "content_digest": plan[1], "role": "plan"},
                {
                    "experiment_id": gate,
                    "content_digest": gate_digest,
                    "role": "gate",
                    "stage_keys": ["gate0"],
                },
            ],
        }

    returns = [
        {"period": f"d{i:02d}", "gross_return": 0.004 + 0.001 * (i % 3), "turnover": 0.1}
        for i in range(60)
    ]
    outputs = {
        "data.json": json.dumps(dict.fromkeys(NAMES, 1.0)),
        "periods.json": periods_bytes(returns).decode("ascii"),
    }
    campaign = world.campaign(spec())
    world.scenarios = [(0, {"policy.json": POLICY.decode()})] + [(0, outputs)] * len(test_years)
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    receipt_row = world.row(
        "SELECT receipt_json, receipt_digest FROM campaign_receipts WHERE campaign_id=?",
        campaign["id"],
    )
    assert receipt_row is not None
    receipt = json.loads(receipt_row["receipt_json"])
    assert receipt["config_digest"] == status["config_digest"]

    # 5. A gate score from only the periods and the campaign id, bound to the receipt and plan.
    def score(periods, key):
        body = {"periods": periods, "campaign_id": campaign["id"]}
        return _post(client, f"/attempt-programs/{program}/scores", body, proposer, key)

    changed = [dict(item, gross_return=item["gross_return"] + 0.01) for item in returns]
    refused = score(changed, "s-changed")
    assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")
    recorded = score(returns, "s")
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    assert stored["campaign_id"] == campaign["id"]
    assert stored["receipt_digest"] == receipt_row["receipt_digest"]
    assert stored["binding"] == {"experiment_id": plan[0], "plan_digest": plan[1]}

    # 6a. A different bps_per_turn from the plan's.
    plan_bps = extension()["scoring"]["bps_per_turn"]
    refused = _post(
        client,
        f"/attempt-programs/{program}/scores",
        {"periods": returns, "campaign_id": campaign["id"], "bps_per_turn": plan_bps + 1.0},
        proposer,
        "s-bps",
    )
    assert (refused.status_code, refused.json()["code"]) == (409, "score_terms_differ_from_plan")

    # 6b. A licensed-labelled input on a stage sent to the third-party provider id ``salad``
    # (not registered on this instance) is refused by the check that submit, approve and the
    # runner's reserve all run. A spec naming ``salad`` for this docker stage fails spec
    # validation first (no such runtime), so the stage is moved after parsing.
    licensed = extra_snapshot(env)
    _declare_cut(database, licensed, "synthetic-vendor-licence")
    parsed = normalize(parse_spec(spec(extra_inputs=[snap(env, "licensed", licensed)])))
    parsed = dataclasses.replace(
        parsed,
        stages=tuple(
            dataclasses.replace(s, provider="salad") if s.key == "gate0" else s
            for s in parsed.stages
        ),
    )
    connection = _connect(database)
    try:
        with pytest.raises(LicenseRefused) as caught:
            CampaignStore.check_stage_inputs(
                connection,
                parsed.stage("gate0"),
                None,
                spec=parsed,
                scope=(env.owner["org_id"], env.project["id"]),
            )
    finally:
        connection.close()
    assert caught.value.code == "licensed_input_refused"
    assert caught.value.labels == ["synthetic-vendor-licence"]

    # 6c. A gate stage that did not receive the plan's pinned delisting policy: the campaign
    # runs, but its returns cannot be gate-scored.
    unpinned = world.campaign(spec(pinned=False))
    world.scenarios = [(0, {"policy.json": POLICY.decode()})] + [(0, outputs)] * len(test_years)
    world.tick_all(unpinned["id"])
    assert world.status(unpinned["id"]) == "succeeded", dump(world, unpinned["id"])
    refused = _post(
        client,
        f"/attempt-programs/{program}/scores",
        {"periods": returns, "campaign_id": unpinned["id"]},
        proposer,
        "s-unpinned",
    )
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")

    # 6d. The plan's pinned holdout snapshot as an ordinary input of a gate stage is refused at
    # submit, although no campaign has declared it a holdout.
    sealed_input = snap(env, "sealed", sealed, sealed_digest) | {"data_class": "private_derived"}
    with pytest.raises(Conflict) as refused:
        env.submit(spec=spec(extra_inputs=[sealed_input]))
    assert getattr(refused.value, "code", None) == "plan_sealed_input_refused", str(refused.value)

    # 6e. A final stage declaring it as its holdout is refused too: the plan has no claim scope,
    # so it authorises no holdout stage.
    holdout_spec = spec()
    holdout_spec["stages"].append(
        _stage(
            env,
            key="holdout",
            metrics=[{"name": "holdout_score", "path": "data.json", "json_pointer": "/score"}],
            evaluation={
                "final": True,
                "holdout": {
                    "input": "sealed",
                    "partition_digest": sealed_digest,
                    "claim_scope": "example/holdout",
                },
            },
        )
    )
    holdout_spec["stages"][-1]["inputs"].append(sealed_input)
    with pytest.raises(Conflict) as refused:
        env.submit(spec=holdout_spec)
    assert refused.value.code == "holdout_claim_not_planned", refused.value

    # 6f. An ``-experimental`` input in a gate stage is refused at submit.
    # Last, as it labels the fixture's own (public) snapshot.
    _declare_cut(database, env.snapshot_id, "secmaster-experimental")
    with pytest.raises(ExperimentalInputRefused) as caught:
        env.submit(spec=spec(extra_inputs=[snap(env, "experimental", env.snapshot_id)]))
    assert "experimental_input_refused" in str(caught.value)
    assert caught.value.labels == ["secmaster-experimental"]


@pytest.mark.skipif(not INNER, reason="runs only in the fresh interpreter the outer test starts")
def test_inner_two_year_walk_forward(tmp_path, monkeypatch):
    """A two-year walk-forward: one stage per fold with a dated training and test cut, and an
    aggregating stage over both fold locks, admitted and run to ``succeeded``. A separate
    state directory from :func:`test_inner_trading_only_instance`, whose one-year plan and
    final ``-experimental`` label it leaves untouched."""
    from campaign_runner_harness import dump
    from test_research_module_governance import _post

    from tessera_control.score_terms import periods_bytes

    instance = _two_year_instance(tmp_path, monkeypatch)
    world = instance.world

    def returns(base):
        return [
            {"period": f"d{i:02d}", "gross_return": base + 0.001 * (i % 3), "turnover": 0.1}
            for i in range(60)
        ]

    def outputs(base):
        return {
            "data.json": json.dumps(dict.fromkeys(NAMES, 1.0)),
            "periods.json": periods_bytes(returns(base)).decode("ascii"),
        }

    campaign = world.campaign(_two_year_spec(instance))
    world.scenarios = [
        (0, {"policy.json": POLICY.decode()}),
        (0, outputs(0.001)),
        (0, outputs(0.002)),
        (0, outputs(0.004)),
    ]
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == "succeeded", dump(world, campaign["id"])
    assert world.stages(campaign["id"]) == dict.fromkeys(
        ("policy", "gate0", "gate1", "aggregate"), "succeeded"
    )

    # Score it. The fold stages and the aggregate wrote different period values, so each
    # periods file has its own digest and names exactly one producing stage.
    def score(base, key):
        body = {"periods": returns(base), "campaign_id": campaign["id"]}
        return _post(
            instance.client,
            f"/attempt-programs/{instance.program}/scores",
            body,
            instance.proposer,
            key,
        )

    recorded = score(0.004, "two-s")
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["binding"] == {
        "experiment_id": instance.plan[0],
        "plan_digest": instance.plan[1],
        "stage_key": "aggregate",
        "split_locks": [
            {"lock_id": lock_id, "membership_digest": _membership_digest(world, lock_id)}
            for lock_id in sorted(instance.locks.values())
        ],
    }
    # One fold's returns: the plan names its scored stage (``scoring.gate_stage``), and that
    # check runs before the fold-coverage check, so this is ``score_stage_not_planned``.
    # ``score_stage_partial`` on a real receipt is not reachable while the plan names
    # ``gate_stage``; it stays covered by the score-stage unit tests.
    refused = score(0.001, "two-s-fold")
    assert (refused.status_code, refused.json()["code"]) == (409, "score_stage_not_planned")

    # A fold stage given the other fold's test cut as an ordinary (training) input: that cut
    # becomes available after gate0's training end, so submit refuses it.
    from tessera_control.availability import AvailabilityRefused

    with pytest.raises(AvailabilityRefused) as caught:
        instance.env.submit(spec=_two_year_spec(instance, swap_test_cut=True))
    assert caught.value.code == "as_of_after_fold_train_end", str(caught.value)


def _membership_digest(world, lock_id) -> str:
    return world.row("SELECT membership_digest FROM gate_split_locks WHERE id=?", lock_id)[
        "membership_digest"
    ]


def _two_year_instance(tmp_path, monkeypatch):
    """Steps 1 and 3 of the one-year inner test in short form, for a two-year plan: a new
    state directory, a Trading plan locked through the API with ``scoring.gate_stage`` naming
    the aggregating stage, the module enabled, a program and a scorer agent, one split lock per
    test year, and a training and a test cut per fold dated from that fold's stored lock."""
    from types import SimpleNamespace

    import tessera_trading
    from fastapi.testclient import TestClient
    from test_research_experiments import content as plan_content
    from test_research_module_governance import DESKTOP_OWNER_LABEL, _approve, _post
    from test_research_split_checks import PLAN, _fold, _lock, _world

    from tessera_control import availability
    from tessera_control.api import create_app
    from tessera_control.research_module_state import get_state
    from tessera_control.store import _connect

    world = _world(tmp_path)
    env = world.env
    database = env.state / "tessera.sqlite3"
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    env.human()
    human = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}

    years = [2005, 2006]
    example = tessera_trading.example_experiment()
    extension = example | {
        "status": "LOCKED",
        "status_note": "Synthetic two-year test experiment.",
        "delisting_policy_ref": {
            "policy_digest": hashlib.sha256(POLICY).hexdigest(),
            "accept_assumed": False,
        },
        "walk_forward": {**example["walk_forward"], **PLAN["walk_forward"], "test_years": years},
        "sealed_holdout": {**example["sealed_holdout"], **PLAN["sealed_holdout"]},
        "scoring": {**example["scoring"], "gate_stage": "aggregate"},
    }
    extension["sealed_holdout"].pop("snapshot", None)
    extension["sealed_holdout"]["seal_waiver"] = "Synthetic: this plan seals no holdout."
    body = plan_content(
        dates={"start": "2004-01-01", "end": "2006-12-31", "test_dates": ["2005-01-03"]},
        extensions={"trading": extension},
        kill_conditions=[{"metric": NAMES[1], "comparison": "le", "threshold": 0}],
        title="Synthetic two-year Trading plan",
    )
    created = _post(client, "/experiments", {"content": body}, human, "two")
    assert created.status_code == 201, created.text
    version = created.json()["version"]
    locked = _post(
        client,
        f"/experiments/versions/{version['id']}/lock",
        {"expected_content_digest": version["content_digest"]},
        owner,
        "two-lock",
    )
    assert locked.status_code == 200, locked.text
    plan = (created.json()["id"], version["content_digest"])
    config = {"experiment_ref": f"{plan[0]}@{plan[1]}"}
    proposal = _post(client, f"/modules/{MODULE}/enable", {"config": config}, human, "two-en")
    assert proposal.status_code in (200, 201, 202), proposal.text
    enabled = _approve(client, proposal.json(), owner, "two-en-a")
    assert enabled.status_code == 200, enabled.text

    created = _post(
        client, "/attempt-programs", {"name": "two-year", "module_id": MODULE}, owner, "two-p"
    )
    assert created.status_code == 201, created.text
    program = created.json()["id"]
    env.agent(["experiments:propose", "experiments:read"], name="scorer")
    proposer = {
        "Authorization": "Bearer synthetic-scorer-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }

    locks = {year: _lock(env, _fold(year=year)) for year in years}
    dates = {env.snapshot_id: "2004-06-01T00:00:00Z"}
    cuts = {}
    connection = _connect(database)
    try:
        status = get_state(connection, MODULE)
        for year in years:
            last = {}
            for partition in ("train", "test"):
                last[partition] = connection.execute(
                    "SELECT MAX(member_key) FROM gate_split_lock_members "
                    "WHERE lock_id=? AND partition=?",
                    (locks[year], partition),
                ).fetchone()[0]
            for partition in ("train", "test"):
                ident, digest = _dated_cut(connection, env, f"{partition}-{year}")
                dates[ident] = f"{last[partition]}T12:00:00Z"
                cuts[(year, partition)] = (ident, digest)
    finally:
        connection.close()
    assert status and status["enabled"]
    monkeypatch.setattr(
        availability, "snapshot_available_at", lambda connection, sid: dates.get(sid)
    )
    return SimpleNamespace(
        world=world,
        env=env,
        client=client,
        owner=owner,
        human=human,
        proposer=proposer,
        program=program,
        plan=plan,
        status=status,
        locks=locks,
        cuts=cuts,
        dates=dates,
        years=years,
    )


def _dated_cut(connection, env, name) -> tuple[str, str]:
    """A cut snapshot: the fixture snapshot's row and files under a new id, its manifest given
    one synthetic exclusion so it has its own digest, recomputed the way the runner verifies it.
    (``extra_snapshot`` stores a random digest, which the runner's integrity check refuses.)"""
    import uuid

    manifest = json.loads(
        connection.execute(
            "SELECT manifest_json FROM source_snapshots WHERE id=?", (env.snapshot_id,)
        ).fetchone()[0]
    )
    manifest["exclusions"] = [
        *manifest["exclusions"],
        {"relative_path": f"synthetic-{name}", "reason": "synthetic cut marker"},
    ]
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    ident, digest = "snapshot_" + uuid.uuid4().hex, hashlib.sha256(canonical.encode()).hexdigest()
    connection.execute(
        "INSERT INTO source_snapshots SELECT ?, project_id, ?, ?, created_at, "
        "actor_principal_id FROM source_snapshots WHERE id=?",
        (ident, digest, canonical, env.snapshot_id),
    )
    connection.execute(
        "INSERT INTO snapshot_files (snapshot_id, relative_path, content) "
        "SELECT ?, relative_path, content FROM snapshot_files WHERE snapshot_id=?",
        (ident, env.snapshot_id),
    )
    return ident, digest


def _two_year_spec(instance, *, swap_test_cut=False) -> dict:
    """Stages ``policy``, ``gate0``/``gate1`` (one fold lock each, seed 7, a ``train`` and a
    ``test`` cut, the latter declared in ``test_inputs``) and ``aggregate`` over both locks
    (seed 8, so its anchor binding does not collide with ``gate0``'s on the first lock).
    ``swap_test_cut`` gives ``gate0`` the other fold's test cut as an ordinary input."""
    from test_campaign_code_receipts import _spec, _stage
    from test_license_labels import snap
    from test_research_split_checks import _locked

    env, years, locks, cuts = instance.env, instance.years, instance.locks, instance.cuts
    criteria = [{"metric": NAMES[1], "comparison": "gt", "threshold": 0}]
    gate, gate_digest = _locked(env, "gate", {"criteria": criteria})
    outputs = [
        {"name": "result", "path": "data.json", "kind": "metrics", "max_bytes": 1024},
        {"name": "returns", "path": "periods.json", "kind": "other", "max_bytes": 16384},
    ]
    metrics = [{"name": n, "path": "data.json", "json_pointer": f"/{n}"} for n in NAMES]
    declared = [{"name": n, "partition": "test", "unit": "ratio"} for n in NAMES]
    policy_input = {
        "kind": "stage",
        "name": "delisting_policy",
        "stage": "policy",
        "outputs": ["policy"],
    }
    policy_outputs = [{"name": "policy", "path": "policy.json", "kind": "other", "max_bytes": 1024}]

    def cut(name, key):
        # The cuts are copies of the fixture row with no recorded public class.
        return snap(env, name, *cuts[key]) | {"data_class": "private_derived"}

    stages = [_stage(env, key="policy", outputs=policy_outputs)]
    for index, year in enumerate(years):
        stage = _stage(
            env,
            key=f"gate{index}",
            outputs=outputs,
            metrics=metrics,
            gate_evidence={
                "split_lock_id": locks[year],
                "seed": 7,
                "metrics": declared,
                "test_inputs": ["test"],
            },
        )
        stage["inputs"].extend(
            [
                policy_input,
                cut("train", (year, "train")),
                cut("test", (year, "test")),
            ]
        )
        if swap_test_cut and index == 0:
            stage["inputs"].append(cut("later_test", (years[1], "test")))
        stages.append(stage)
    aggregate = _stage(
        env,
        key="aggregate",
        outputs=outputs,
        metrics=metrics,
        gate_evidence={
            "split_lock_ids": sorted(locks.values()),
            "seed": 8,
            "metrics": declared,
        },
    )
    aggregate["inputs"].extend(
        [
            policy_input,
            *(
                {
                    "kind": "stage",
                    "name": f"returns{i}",
                    "stage": f"gate{i}",
                    "outputs": ["returns"],
                }
                for i in range(len(years))
            ),
        ]
    )
    stages.append(aggregate)
    return _spec(env, *stages) | {
        "module_id": MODULE,
        "module_digest": instance.status["module_digest"],
        "config_digest": instance.status["config_digest"],
        "as_of": "2007-01-01T00:00:00Z",
        "experiments": [
            {"experiment_id": instance.plan[0], "content_digest": instance.plan[1], "role": "plan"},
            {
                "experiment_id": gate,
                "content_digest": gate_digest,
                "role": "gate",
                "stage_keys": ["aggregate"],
            },
        ],
    }


def _declare_cut(database, snapshot_id, label) -> None:
    """A dated-rows cut manifest whose one synthetic source declares ``label``. (Not imported
    from ``test_licensed_inputs``: importing that module registers a Salad provider.)"""
    from tessera_control.store import _connect

    source = {"connector_id": "synthetic.feed", "licence_label": label, "known_at_basis": "x"}
    connection = _connect(database)
    try:
        connection.execute(
            "INSERT INTO snapshot_files (snapshot_id, relative_path, content) VALUES (?,?,?)",
            (snapshot_id, "dated-rows.json", json.dumps({"sources": [source]}).encode()),
        )
    finally:
        connection.close()


def _assert_no_salad(env, client, owner) -> None:
    """Show that the in-process app's provider registry holds no Salad provider.

    It does not show what a served instance registers: ``serve`` loads every built-in
    provider module, so the remote provider is registered there and, with no profiles in the
    operator file, refuses every stage sent to it.
    """
    from tessera_control import campaign_providers

    assert not [p for p in campaign_providers.provider_ids() if "salad" in p.lower()]
