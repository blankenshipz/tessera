"""Admission of the one planned holdout opening (``holdout_admission``): each of the seven
conditions, alone, decides; and only two refusals are lifted. The required checks always run:
no test here stubs them, and the last section runs them for the real Trading module.

Synthetic fixtures only. The synthetic plan format has no gate card yet, so its hooks add one
from ``CardWorld.policy``, and ``plan_enforcement``'s format-only terms are emptied per test.
``CardWorld`` is shared with the other holdout lifecycle suites: a trained model and later states
are built once per process, and every test starts from a restored copy of the database.
"""

from __future__ import annotations

import copy
import json
import shutil
import tempfile
from pathlib import Path

import pytest
from campaign_runner_harness import dump
from synthetic_module_fixture import synthetic
from test_campaign_holdout import PLANNED_SCOPE, _adopt, _stage, _world
from test_cut_manifest_reader import store_cut
from test_research_split_checks import NOW, PLAN, _enable_synthetic, _fold, _lock, _locked
from trading_package import trading, trading_plan_content

from tessera_control import campaign_providers as cp
from tessera_control import (
    campaign_store,
    dated_rows_segments,
    holdout_admission,
    plan_enforcement,
)
from tessera_control.availability import check_spec_availability
from tessera_control.campaign_models import normalize, parse_spec
from tessera_control.dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    DatedRowLog,
    NewObservation,
    write_cut,
    write_log_export,
)
from tessera_control.research_checks import RequiredCheckRefused, check_required_checks
from tessera_control.research_module_state import validate_module_config
from tessera_control.research_modules import (
    register_module,
    reset_modules,
    stamp_registered_config,
)
from tessera_control.store import Conflict, _connect, canonical_digest

STRICT = ("lookahead_reidentification",)
WINDOW = (PLAN["sealed_holdout"]["start"], PLAN["sealed_holdout"]["end"])
SEALED_START = f"{WINDOW[0]}T00:00:00Z"
CUT_AS_OF = "2008-01-05T00:00:00Z"
AS_OF = "2008-02-01T00:00:00Z"
CONNECTOR, OTHER_CONNECTOR = "local.files", "vendor.news"
STATISTIC = {"metric": "test_score", "report": ["test_periods"], "model_inputs": ["model"]}
GATE_CARD = {
    "version": "tessera-holdout-gate-card-v1",
    "statistic": {
        "metric": "test_score",
        "definition": "Synthetic score.",
        "comparison": "gt",
        "threshold": 1.0,
    },
    "periods_metric": "test_periods",
    "min_periods": 700,
    "alpha_slice": "holdout",
    "frozen_from": {"model": {"stage": "train", "output": "data.json"}},
    "on_fail": "programme_stop",
    "on_fail_text": "Stop.",
    "on_pass_text": "Continue.",
    "post_score_release": {"connectors": [CONNECTOR, OTHER_CONNECTOR], "after": "scored"},
}
ALLOCATION = {
    "total_alpha": 0.1,
    "slices": [{"label": "walk", "alpha": 0.04}, {"label": "holdout", "alpha": 0.06}],
}


def write_window_cut(world, name: str, *, as_of=CUT_AS_OF, mode="latest", **bounds) -> dict:
    """The files of a v1 inline cut of one row dated 2007-06-01 (``bounds``: floor, bound)."""
    log = DatedRowLog(world.tmp / f"{name}.log")
    known = "2007-06-02T00:00:00Z"
    log.append(
        [
            NewObservation(
                entity="e1",
                field="close",
                event_time="2007-06-01T21:00:00Z",
                known_at=known,
                source=CONNECTOR,
                payload_sha256="b" * 64,
                value=1.0,
            )
        ],
        recorded_at=known,
    )
    write_cut(log, world.tmp / f"{name}-cut", as_of=as_of, mode=mode, **bounds)
    return {p: (world.tmp / f"{name}-cut" / p).read_bytes() for p in (CUT_MANIFEST, CUT_ROWS)}


def dated(available_at: str, name: str) -> dict[str, bytes]:
    body = {"available_at": available_at, "name": name}
    return {"dataset-manifest.json": json.dumps(body).encode()}


class CardWorld:
    """A module whose locked plan pins ``cut`` as its sealed holdout under a gate card, and one
    succeeded campaign that trained ``model`` under that plan, on its one fold and under a
    locked gate."""

    MODULE = "tessera.synthetic"

    def __init__(self, root: Path) -> None:
        self.world = _world(root)
        self.env = self.world.env
        self.env.human()
        self.database = self.env.state / "tessera.sqlite3"
        self.saved: dict[str, Path] = {}
        self.values: dict[str, dict] = {}
        self.world.default_scenario = (0, {"data.json": json.dumps({"score": 3, "periods": 800})})
        window = {"event_floor": WINDOW[0], "event_bound": WINDOW[1]}
        self.cut = _adopt(self.world, "holdout", write_window_cut(self.world, "h", **window))
        # Known before the first test day; and after it, but before the sealed window.
        self.panel = _adopt(self.world, "panel", dated("2004-06-01T00:00:00Z", "panel"))
        self.history = _adopt(self.world, "history", dated("2006-06-01T00:00:00Z", "history"))
        self.reset()

    def reset(self) -> None:
        self.policy = {"gate_card": copy.deepcopy(GATE_CARD), "allocation": ALLOCATION}
        self.pins = {"history": self.history[1]}
        self.holdout_pin = None

    def install(self, patch: pytest.MonkeyPatch) -> None:
        """Process-wide settings one test needs; ``patch`` and the caller undo them."""
        from provider_trust_fixture import DERIVED, install_trust

        worker = self.env.worker["id"]
        cp.configure_providers({"local_docker": {"worker_principal_id": worker}})
        install_trust({"local-docker": (DERIVED, [worker])})
        self.install_module(patch)
        # S27 removes these entries for good; until then a gate-card plan stays refused.
        patch.setattr(plan_enforcement, "_UNENFORCED_POLICY_TERMS", {})

    @staticmethod
    def module():
        return synthetic()

    def install_module(self, patch: pytest.MonkeyPatch) -> None:
        module = self.module()
        real_policy, real_seals = module.split_policy, module.plan_sealed_inputs

        def split_policy(config=None, *, resolve=None):
            policy = real_policy(config, resolve=resolve)
            if self.policy["gate_card"] is not None:
                policy["holdout"]["gate_card"] = copy.deepcopy(self.policy["gate_card"])
                policy["error_budget_allocation"] = self.policy["allocation"]
            if "statistic" in self.policy:
                policy["holdout"].pop("statistic")
            if "data_contract" in self.policy:
                policy["data_contract"] = self.policy["data_contract"]
            if self.holdout_pin is not None:
                policy["holdout"]["snapshot"] = self.pin()
            return policy

        def plan_sealed_inputs(extension):
            seals = real_seals(extension)
            if self.holdout_pin is not None:
                seals.append({"name": "repinned", **self.pin()})
            return seals

        patch.setattr(module, "split_policy", split_policy)
        patch.setattr(module, "plan_sealed_inputs", plan_sealed_inputs)
        patch.setattr(
            module,
            "gate_pinned_inputs",
            lambda config=None, *, resolve=None: self.pins,
            raising=False,
        )

    def pin(self) -> dict[str, str]:
        return dict(zip(("snapshot_id", "digest"), self.holdout_pin, strict=True))

    # -- states, built on first use and restored from a file afterwards --

    def save(self, name: str, **values) -> None:
        self.saved[name] = self.world.tmp / f"state-{name}.sqlite3"
        shutil.copyfile(self.database, self.saved[name])
        self.values[name] = values

    def restore(self, name: str) -> dict:
        shutil.copyfile(self.saved[name], self.database)
        self.world.restart_runner()
        return self.values[name]

    def lock_plan(self) -> None:
        self.enable(
            {
                **PLAN["sealed_holdout"],
                "snapshot": dict(zip(("snapshot_id", "digest"), self.cut, strict=True)),
                "claim_scope": PLANNED_SCOPE,
                "statistic": STATISTIC,
                "connectors": [CONNECTOR, OTHER_CONNECTOR],
            }
        )
        # What the training campaign needs to pass the module's required checks.
        self.fold_lock = _lock(self.env, _fold())
        criteria = [{"metric": "fit", "comparison": "gt", "threshold": 0, "stage_key": "train"}]
        self.gate = _locked(self.env, "gate", {"criteria": criteria})

    def enable(self, sealed_holdout: dict) -> None:
        self.recorded, self.config_digest, self.ref = _enable_synthetic(
            self.env, sealed_holdout=sealed_holdout
        )

    def train(self) -> None:
        self.source = self.world.campaign(self.training_spec())["id"]
        self.world.tick_all(self.source)
        assert self.world.status(self.source) == "succeeded", dump(self.world, self.source)
        self.model = self.world.row(
            "SELECT sha256 FROM campaign_stage_io WHERE campaign_id=? AND direction='output'",
            self.source,
        )["sha256"]
        self.save("trained")

    def approved(self) -> str:
        """The planned holdout campaign, submitted and approved; nothing has run."""
        if "approved" not in self.saved:
            self.restore("trained")
            self.save("approved", campaign=self.world.campaign(self.spec())["id"])
        return self.restore("approved")["campaign"]

    def scored(self) -> str:
        if "scored" not in self.saved:
            campaign = self.approved()
            self.world.tick_all(campaign)
            assert self.world.status(campaign) == "succeeded", dump(self.world, campaign)
            self.save("scored", campaign=campaign)
        return self.restore("scored")["campaign"]

    def opened(self) -> str:
        """The approved campaign holding its open claim, with no attempt and no release."""
        from tessera_control.campaign_holdout import open_claim

        campaign = self.approved()
        normal = normalize(parse_spec(self.spec()))
        with self.env.store.runner_connection() as connection:
            row = connection.execute("SELECT * FROM campaigns WHERE id=?", (campaign,)).fetchone()
            approval = connection.execute(
                "SELECT * FROM campaign_approvals WHERE campaign_id=?", (campaign,)
            ).fetchone()
            held, _claim = open_claim(
                connection, dict(row), dict(approval), normal.stages[0], AS_OF, spec=normal
            )
            assert held
        return campaign

    # -- specs --

    def _pinned(self, name: str, as_of: str, stage: dict) -> dict:
        return {
            "version": 2,
            "name": name,
            "budget_cap_cents": 10,
            "deadline_seconds": 3600,
            "module_id": self.MODULE,
            "module_digest": self.recorded.digest,
            "config_digest": self.config_digest,
            "as_of": as_of,
            "experiments": [
                {"role": "plan", "experiment_id": self.ref[0], "content_digest": self.ref[1]}
            ],
            "stages": [stage],
        }

    def training_spec(self, name: str = "train") -> dict:
        evidence = {
            "split_lock_id": self.fold_lock,
            "seed": 7,
            "metrics": [{"name": "fit", "partition": "test", "unit": "ratio"}],
        }
        panel = [snapshot("panel", self.panel)]
        stage = _stage("train", panel, "fit", gate_evidence=evidence)
        spec = self._pinned(name, SEALED_START, stage)
        gate = dict(zip(("experiment_id", "content_digest"), self.gate, strict=True))
        spec["experiments"].append({"role": "gate", "stage_keys": ["train"], **gate})
        return spec

    def spec(self, name: str = "holdout") -> dict:
        """The exact single-stage spec the plan pre-registered."""
        cut = self.holdout_pin or self.cut
        inputs = [
            snapshot("labels", cut),
            {
                "kind": "artifact",
                "name": "model",
                "campaign_id": self.source,
                "stage": "train",
                "output": "result",
                "sha256": self.model,
            },
            snapshot("history", self.history),
        ]
        metrics = [
            {"name": "test_score", "path": "data.json", "json_pointer": "/score"},
            {"name": "test_periods", "path": "data.json", "json_pointer": "/periods"},
        ]
        holdout = {"input": "labels", "partition_digest": cut[1], "claim_scope": PLANNED_SCOPE}
        evaluation = {"final": True, "holdout": holdout}
        stage = _stage("final", inputs, "test_score", metrics=metrics, evaluation=evaluation)
        return self._pinned(name, AS_OF, stage)

    # -- reads --

    def connect(self):
        return _connect(self.database)

    def claims(self) -> list[dict]:
        return [
            dict(row)
            for row in self.env.query("SELECT * FROM campaign_holdout_claims ORDER BY opened_at")
        ]

    def admit(self, spec: dict) -> str:
        """``check_spec_availability`` with the module's strict check: a code, or ``admitted``."""
        connection = self.connect()
        try:
            check_spec_availability(connection, parse_spec(spec), STRICT)
        except Conflict as refused:
            return refused.code
        finally:
            connection.close()
        return "admitted"

    def store_v2(self, *, floor=WINDOW[0], bound=WINDOW[1], verified=True, **extra) -> tuple:
        """A segmented cut of both connectors, with the platform's verification record."""
        manifest = json.dumps(
            {
                "version": "tessera-dated-rows-v2",
                "kind": "as_of_cut",
                "mode": "latest",
                "as_of": CUT_AS_OF,
                "event_bound": bound,
                "event_floor": floor,
                "row_date_coverage": {
                    "first": "2007-06-01T21:00:00Z",
                    "last": "2007-06-01T21:00:00Z",
                    "rows": 2,
                },
                "segments_root": "c" * 64,
                **extra,
            }
        ).encode()
        files = {CUT_MANIFEST: manifest, **segments()}
        ident = store_cut(self.env, files, chunked=False)
        if verified:
            self.verify(ident, manifest)
        digest = self.world.row("SELECT digest FROM source_snapshots WHERE id=?", ident)["digest"]
        return ident, digest

    def verify(self, ident: str, manifest: bytes, root: str = "c" * 64) -> None:
        import hashlib

        self.env.execute(
            "INSERT INTO research_cut_verifications VALUES (?,'[]',?,?,'v1',2,?,?,'{}')",
            ident,
            hashlib.sha256(manifest).hexdigest(),
            root,
            CUT_AS_OF,
            CUT_AS_OF,
        )


def segments() -> dict[str, bytes]:
    return {
        f"segments/{CONNECTOR}/2007-06.jsonl": b"prices\n",
        f"segments/{OTHER_CONNECTOR}/2007-06.jsonl": b"news\n",
    }


def snapshot(name: str, pair: tuple[str, str]) -> dict:
    return {
        "kind": "snapshot",
        "name": name,
        "snapshot_id": pair[0],
        "digest": pair[1],
        "data_class": "private_derived",
    }


class TradingCardWorld(CardWorld):
    """``CardWorld`` under the real ``tessera.trading`` module: its own locked plan declares the
    gate card, the error budget and the pinned input, so no module hook is patched."""

    MODULE = "tessera.trading"

    @staticmethod
    def module():
        return trading()

    def install_module(self, patch: pytest.MonkeyPatch) -> None:
        pass

    def enable(self, sealed_holdout: dict) -> None:
        module = self.module()
        self.recorded = register_module(module)
        example = module.example_experiment()
        extension = trading_plan_content(
            walk_forward={**example["walk_forward"], **PLAN["walk_forward"]},
            sealed_holdout={
                **example["sealed_holdout"],
                **sealed_holdout,
                "gate_card": copy.deepcopy(GATE_CARD),
            },
            error_budget_allocation=ALLOCATION,
            pinned_inputs={"history": self.history[1]},
        )
        kill = [{"metric": "trading.net_sharpe", "comparison": "le", "threshold": 0}]
        self.ref = _locked(
            self.env, "plan", {"kill_conditions": kill, "extensions": {"trading": extension}}
        )
        config = {"experiment_ref": "@".join(self.ref)}
        _, self.config_digest = validate_module_config(module.config_model(), config)
        stamp_registered_config(self.MODULE, self.config_digest)
        self.env.execute(
            """INSERT INTO research_module_state (module_id, enabled, module_version,
            module_digest, config_json, config_digest, revision, updated_at, updated_by)
            VALUES (?, 1, ?, ?, ?, ?, 1, ?, 'test')""",
            self.MODULE,
            self.recorded.manifest.module_version,
            self.recorded.digest,
            json.dumps(config),
            self.config_digest,
            NOW,
        )


_BUILT: dict[type[CardWorld], CardWorld] = {}


def _built(kind: type[CardWorld]) -> CardWorld:
    if kind not in _BUILT:
        root = tempfile.TemporaryDirectory(prefix="holdout-card-")
        reset_modules()
        with pytest.MonkeyPatch.context() as patch:
            card = kind(Path(root.name))
            card.root = root  # removed with the process
            card.install(patch)
            card.lock_plan()
            card.train()
        _BUILT[kind] = card
    return _BUILT[kind]


def _ready(kind: type[CardWorld], monkeypatch) -> CardWorld:
    card = _built(kind)
    reset_modules()
    card.reset()
    card.install(monkeypatch)
    register_module(card.module())
    stamp_registered_config(card.MODULE, card.config_digest)
    card.restore("trained")
    return card


@pytest.fixture
def card(monkeypatch):
    """The shared world at its ``trained`` state, with this test's process-wide settings."""
    yield _ready(CardWorld, monkeypatch)
    reset_modules()


@pytest.fixture
def trading_card(monkeypatch):
    """``card`` under the real Trading module and its four required checks."""
    yield _ready(TradingCardWorld, monkeypatch)
    reset_modules()


def _final(spec: dict) -> dict:
    return spec["stages"][0]


def _input(spec: dict, name: str) -> dict:
    return next(item for item in _final(spec)["inputs"] if item["name"] == name)


# -- the exact spec is admitted ----------------------------------------------------------------


def test_the_exact_spec_is_admitted_and_only_the_exemption_lifts_the_two_refusals(
    card, monkeypatch
):
    spec = card.spec()
    assert card.admit(spec) == "admitted"
    # An input after the first test day but before the sealed window is lifted too.
    monkeypatch.setattr(holdout_admission, "exemption_applies", lambda *_args: False)
    assert card.admit(spec) == "as_of_after_sealed_window_start"
    early = card.spec()
    early["as_of"] = SEALED_START
    _final(early)["inputs"] = [_input(early, "history")]
    del _final(early)["evaluation"]
    assert card.admit(early) == "input_after_plan_test_start"
    # The same input in a campaign that opens no holdout stays refused with the exemption.
    monkeypatch.undo()
    with pytest.MonkeyPatch.context() as patch:
        card.install(patch)
        assert card.admit(early) == "input_after_plan_test_start"


def test_the_exact_spec_passes_the_store_and_a_gate_card_plan_is_still_switched_off(
    card, monkeypatch
):
    assert card.approved()
    card.restore("trained")
    terms = {"holdout_gate_card": "sealed_holdout.gate_card"}
    monkeypatch.setattr(plan_enforcement, "_UNENFORCED_POLICY_TERMS", terms)
    assert card.admit(card.spec()) == "plan_terms_not_enforced"


def test_a_segmented_cut_needs_its_verification_record(card, monkeypatch):
    monkeypatch.setattr(
        dated_rows_segments,
        "available_at",
        lambda _connection, _snapshot, raw: (
            CUT_AS_OF if json.loads(raw)["version"].endswith("v2") else None
        ),
    )
    card.holdout_pin = card.store_v2()
    assert card.admit(card.spec()) == "admitted"
    card.holdout_pin = card.store_v2(verified=False, note="unverified")
    assert card.admit(card.spec()) == "holdout_input_window_mismatch"
    # A record of other manifest bytes, or of another segments root, covers nothing.
    card.verify(card.holdout_pin[0], b"other")
    assert card.admit(card.spec()) == "holdout_input_window_mismatch"
    card.holdout_pin = card.store_v2(verified=False, segments_root="d" * 64)
    raw = card.world.row(
        "SELECT content FROM snapshot_files WHERE snapshot_id=? AND relative_path=?",
        card.holdout_pin[0],
        CUT_MANIFEST,
    )["content"]
    card.verify(card.holdout_pin[0], bytes(raw))
    assert card.admit(card.spec()) == "holdout_input_window_mismatch"
    card.holdout_pin = card.store_v2(bound="2008-01-01")
    assert card.admit(card.spec()) == "holdout_input_window_mismatch"


# -- one condition broken at a time ------------------------------------------------------------


def _second_stage(spec):
    first = _stage("before", [_input(spec, "history")], "x")
    spec["stages"].insert(0, first)


def _gate_binding(spec):
    gate = {"role": "gate", "experiment_id": "rexp_" + "a" * 32, "content_digest": "a" * 64}
    spec["experiments"].append(gate)


def _gate_evidence(spec):
    _final(spec)["gate_evidence"] = {
        "split_lock_id": "split_lock_example",
        "seed": 1,
        "metrics": [{"name": "test_score", "partition": "test", "unit": "session"}],
    }


def _scope(spec):
    _final(spec)["evaluation"]["holdout"]["claim_scope"] = "example/other"


SPEC_CASES = {
    "1-second-stage": (_second_stage, "holdout_campaign_not_single_stage"),
    "1-gate-binding": (_gate_binding, "holdout_campaign_not_single_stage"),
    "1-gate-evidence": (_gate_evidence, "holdout_stage_is_fold_stage"),
    "2-no-binding": (lambda s: s.pop("experiments"), "holdout_claim_not_planned"),
    "2-other-version": (
        lambda s: s["experiments"][0].update(content_digest="a" * 64),
        "holdout_claim_not_planned",
    ),
    "3-other-scope": (_scope, "holdout_claim_not_planned"),
    "3-missing-report": (lambda s: _final(s)["metrics"].pop(), "holdout_statistic_not_planned"),
    "5-other-sha256": (
        lambda s: _input(s, "model").update(sha256="a" * 64),
        "holdout_model_not_frozen",
    ),
    "5-other-output": (
        lambda s: _input(s, "model").update(output="extra"),
        "holdout_model_not_frozen",
    ),
    "5-other-stage": (
        lambda s: _input(s, "model").update(stage="tune"),
        "holdout_model_not_frozen",
    ),
    "5-other-campaign": (
        lambda s: _input(s, "model").update(campaign_id="campaign_none"),
        "holdout_model_not_frozen",
    ),
    "7-before-the-cut": (
        lambda s: s.update(as_of="2008-01-04T23:59:59Z"),
        "input_not_yet_available",
    ),
    "7-in-the-future": (
        lambda s: s.update(as_of="2099-01-01T00:00:00Z"),
        "as_of_after_sealed_window_start",
    ),
    "7-no-as-of": (lambda s: s.pop("as_of"), "as_of_required"),
}


@pytest.mark.parametrize("case", SPEC_CASES)
def test_a_spec_breaking_one_condition_is_refused_with_its_code(card, case):
    change, code = SPEC_CASES[case]
    spec = card.spec()
    change(spec)
    assert card.admit(spec) == code


def test_a_plan_without_a_gate_card_or_statistic_opens_nothing(card):
    card.policy["gate_card"] = None
    assert card.admit(card.spec()) == "holdout_gate_card_missing"
    card.policy["statistic"] = None
    assert card.admit(card.spec()) == "holdout_gate_card_missing"


def test_a_holdout_input_that_is_not_a_cut_of_the_window_alone_is_refused(card, tmp_path):
    world = card.world

    def adopt(name: str, files: dict[str, bytes]) -> str:
        card.holdout_pin = _adopt(world, f"cond4-{name}", files)
        return card.admit(card.spec())

    floor, bound = {"event_floor": WINDOW[0]}, {"event_bound": WINDOW[1]}
    assert adopt("whole", write_window_cut(world, "w", **floor, **bound, mode="vintages")) == (
        "admitted"
    )
    wide = {
        "early": {**bound, "event_floor": "2006-12-31"},
        "late": {**floor, "event_bound": "2008-01-01"},
        "nofloor": bound,
        "unbounded": {},
    }
    for name, bounds in wide.items():
        got = adopt(name, write_window_cut(world, name, **bounds))
        assert got == "holdout_input_window_mismatch", name
    assert adopt("plain", dated(CUT_AS_OF, "plain")) == "holdout_input_window_mismatch"
    log = DatedRowLog(world.tmp / "w.log")
    write_log_export(log, tmp_path / "export")
    exported = {p: (tmp_path / "export" / p).read_bytes() for p in (CUT_MANIFEST, CUT_ROWS)}
    assert adopt("export", exported) == "holdout_input_window_mismatch"


def test_the_cut_mode_must_be_the_plans_data_contract(card):
    contract = {"cut_mode": "vintages", "cut_format": "inline"}
    card.policy["data_contract"] = contract
    assert card.admit(card.spec()) == "holdout_input_window_mismatch"
    card.policy["data_contract"] = {**contract, "cut_mode": "latest"}
    assert card.admit(card.spec()) == "admitted"


def _source_change(card, change) -> None:
    row = card.world.row("SELECT spec_json FROM campaigns WHERE id=?", card.source)
    spec = json.loads(row["spec_json"])
    change(spec)
    card.env.execute("UPDATE campaigns SET spec_json=? WHERE id=?", json.dumps(spec), card.source)


def test_a_model_not_trained_under_this_plan_before_the_window_is_not_frozen(card):
    frozen = card.policy["gate_card"]["frozen_from"]["model"]
    for change in ({"stage": "tune"}, {"output": "other.json"}):
        card.policy["gate_card"]["frozen_from"]["model"] = {**frozen, **change}
        assert card.admit(card.spec()) == "holdout_model_not_frozen", change
    card.policy["gate_card"]["frozen_from"]["model"] = frozen
    assert card.admit(card.spec()) == "admitted"
    for change in (
        lambda s: s.update(as_of="2007-01-01T00:00:01Z"),
        lambda s: s["experiments"][0].update(content_digest="a" * 64),
        lambda s: s.pop("experiments"),
        lambda s: s.pop("as_of"),
        lambda s: s.update(version=99),  # a source spec this version cannot read
    ):
        card.restore("trained")
        _source_change(card, change)
        assert card.admit(card.spec()) == "holdout_model_not_frozen"
    card.restore("trained")
    card.env.execute(
        "UPDATE campaign_stage_attempts SET status='failed_permanent' WHERE campaign_id=?",
        card.source,
    )
    assert card.admit(card.spec()) == "holdout_model_not_frozen"
    # The same bytes as a snapshot name no stage that trained them.
    card.restore("trained")
    spec = card.spec()
    _final(spec)["inputs"][1] = snapshot("model", card.panel)
    assert card.admit(spec) == "holdout_model_not_frozen"


def test_every_other_input_is_pinned_and_known_before_the_window(card):
    spec = card.spec()
    _final(spec)["inputs"].append(snapshot("extra", card.panel))
    assert card.admit(spec) == "holdout_inputs_not_planned"
    card.pins["extra"] = card.panel[1]
    assert card.admit(spec) == "admitted"
    edge = store_cut(card.env, dated(SEALED_START, "edge"), chunked=False)
    late = store_cut(card.env, dated("2007-01-01T00:00:01Z", "late"), chunked=False)
    silent = store_cut(card.env, {"notes.txt": b"undated"}, chunked=False)
    for ident, code in (
        (edge, "admitted"),
        (late, "as_of_after_sealed_window_start"),
        (silent, "available_at_required"),
    ):
        digest = card.world.row("SELECT digest FROM source_snapshots WHERE id=?", ident)["digest"]
        card.pins["extra"] = digest
        _final(spec)["inputs"][-1] = snapshot("extra", (ident, digest))
        assert card.admit(spec) == code


def test_unreadable_plan_seals_refuse(card, monkeypatch):
    def broken(_extension):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(synthetic(), "plan_sealed_inputs", broken)
    assert card.admit(card.spec()) == "plan_seal_unreadable"


# -- every other check still runs --------------------------------------------------------------


def _submitted(card, spec: dict) -> Conflict:
    with pytest.raises(Conflict) as refused:
        card.env.submit(spec=spec)
    return refused.value


def _problem_codes(refused: Conflict) -> set[str]:
    return {problem.code for problem in refused.problems}


def test_the_seal_tier_licence_and_claim_checks_still_refuse_the_exempt_spec(card, monkeypatch):
    from test_licensed_inputs import _declare_cut

    from tessera_control import licensed_inputs
    from tessera_control.licensed_labels import EXPERIMENTAL_LABEL_SUFFIX

    # A copy of the sealed snapshot is not the plan's holdout input.
    files = card.env.query("SELECT * FROM snapshot_files WHERE snapshot_id=?", card.cut[0])
    copied = {row["relative_path"]: bytes(row["content"]) for row in files}
    ident = store_cut(card.env, {**copied, "note.txt": b"x"}, chunked=False)
    digest = card.world.row("SELECT digest FROM source_snapshots WHERE id=?", ident)["digest"]
    spec = card.spec()
    _final(spec)["inputs"][0] = snapshot("labels", (ident, digest))
    _final(spec)["evaluation"]["holdout"]["partition_digest"] = digest
    # No plan pins the copy's digest, so it is not exempt at all: the dates and the fold and gate
    # checks refuse it, and so does the seal check, on its own.
    refused = _submitted(card, spec)
    assert refused.code == "as_of_after_sealed_window_start"
    assert {"required_check_failed", "plan_sealed_input_refused"} <= _problem_codes(refused)

    # Tier: the destination must be allowed the data's recorded class.
    from provider_trust_fixture import DERIVED, install_trust

    install_trust({"local-docker": (["public"], [card.env.worker["id"]])})
    assert "private_derived" in str(_submitted(card, card.spec()))
    install_trust({"local-docker": (DERIVED, [card.env.worker["id"]])})

    # Licence.
    def licensed(*_args, **_kwargs):
        raise Conflict("license_label: synthetic")

    with monkeypatch.context() as patch:
        patch.setattr(licensed_inputs, "require_stage_allowed", licensed)
        assert "license_label" in str(_submitted(card, card.spec()))

    # Experimental data is never gate evidence, and the planned holdout stage is.
    history = store_cut(card.env, dated("2006-06-01T00:00:00Z", "exp"), chunked=False)
    pair = (
        history,
        card.world.row("SELECT digest FROM source_snapshots WHERE id=?", history)["digest"],
    )
    _declare_cut(card.env, history, ["synthetic" + EXPERIMENTAL_LABEL_SUFFIX])
    card.pins["history"] = pair[1]
    spec = card.spec()
    _final(spec)["inputs"][2] = snapshot("history", pair)
    connection = card.connect()
    try:
        normal = normalize(parse_spec(spec))
        scope = (card.env.owner["org_id"], card.env.project["id"])
        with pytest.raises(Conflict, match="experimental"):
            campaign_store.CampaignStore.check_stage_inputs(
                connection, normal.stage("final"), None, spec=normal, scope=scope
            )
    finally:
        connection.close()


def test_a_claimed_partition_is_refused_though_the_spec_is_exempt(card):
    card.scored()
    assert card.admit(card.spec("again")) == "admitted"
    assert _submitted(card, card.spec("again")).code == "holdout_already_claimed"


def test_a_plan_sealed_holdout_stage_is_a_gate_stage(card, monkeypatch):
    from tessera_control.experimental_inputs import is_gate_stage

    normal = normalize(parse_spec(card.spec()))
    # The training stage without the walk-forward evidence that makes it a gate stage.
    ordinary = card.training_spec()
    del ordinary["stages"][0]["gate_evidence"]
    ordinary["experiments"].pop()
    training = normalize(parse_spec(ordinary))
    connection = card.connect()
    try:
        assert is_gate_stage(normal, normal.stages[0], connection) is True
        assert is_gate_stage(training, training.stages[0], connection) is False
        # Only the locked plans say so: a holdout no plan pins is not gate evidence.
        assert is_gate_stage(normal, normal.stages[0]) is False
        module = synthetic()
        monkeypatch.setattr(module, "plan_sealed_inputs", lambda _extension: [])
        assert is_gate_stage(normal, normal.stages[0], connection) is False
        monkeypatch.setattr(module, "plan_sealed_inputs", lambda _extension: "broken")
        assert is_gate_stage(normal, normal.stages[0], connection) is True  # fail closed
    finally:
        connection.close()


def test_the_four_codes_are_typed_409_codes(card):
    from tessera_control.campaign_holdout import HTTP_REFUSAL_CODES

    codes = {
        "holdout_gate_card_missing",
        "holdout_input_window_mismatch",
        "holdout_model_not_frozen",
        "holdout_campaign_not_single_stage",
    }
    assert codes <= HTTP_REFUSAL_CODES
    spec = card.spec()
    _second_stage(spec)
    refused = _submitted(card, spec)
    assert refused.code == "holdout_campaign_not_single_stage"
    body = {"spec": spec}
    from fastapi.testclient import TestClient

    from tessera_control.api import create_app

    name, value = (card.env.state / "owner.header").read_text().strip().split(": ", 1)
    response = TestClient(create_app(card.env.state)).post(
        f"/projects/{card.env.project['id']}/campaigns",
        json=body,
        headers={name: value, "Idempotency-Key": "http-" + canonical_digest(body)[:8]},
    )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "holdout_campaign_not_single_stage"


# -- the real Trading module and its four required checks --------------------------------------

TRADING_CHECKS = (
    "purged_walk_forward",
    "lookahead_reidentification",
    "beat_baseline_and_null",
    "kill_rule",
)
FOLD_AND_GATE = ("purged_walk_forward", "beat_baseline_and_null")


def _verdicts(card, spec: dict) -> dict[str, str]:
    """Each Trading check that refuses ``spec`` through ``check_required_checks``, called without
    ``check_spec_availability`` before it, with its code (and reason, when it has only one)."""
    found = {}
    connection = card.connect()
    try:
        for check in trading().REQUIRED_CHECKS:
            try:
                check_required_checks(connection, parse_spec(spec), (check,))
            except RequiredCheckRefused as refused:
                assert refused.check == check
                assert str(refused).startswith(f"{refused.code}: {check}: ")
                found[check] = refused.code
                if refused.code == "required_check_failed":
                    found[check] = str(refused).split(": ")[2]
    finally:
        connection.close()
    return found


def test_the_planned_trading_holdout_is_admitted_by_all_four_checks_and_runs(trading_card):
    assert trading().REQUIRED_CHECKS == TRADING_CHECKS
    assert tuple(trading_card.recorded.manifest.required_checks) == TRADING_CHECKS
    spec = trading_card.spec()
    assert spec["module_id"] == "tessera.trading"
    assert trading_card.admit(spec) == "admitted"
    assert _verdicts(trading_card, spec) == {}
    # Submitted, approved and run with nothing stubbed: the one opening is scored.
    campaign = trading_card.scored()
    (claim,) = trading_card.claims()
    assert (claim["campaign_id"], claim["status"]) == (campaign, "scored")


def _no_evidence(spec):
    del _final(spec)["gate_evidence"]
    del spec["experiments"][-1]["stage_keys"]  # they may name gate stages only


def _no_gate(spec):
    spec["experiments"].pop()


def _neither(spec):
    _no_evidence(spec)
    _no_gate(spec)


def _unplanned_holdout(spec):
    """A final stage opening a holdout that no plan seals."""
    _neither(spec)
    panel = _input(spec, "panel")
    holdout = {"input": "panel", "partition_digest": panel["digest"], "claim_scope": "example/own"}
    _final(spec)["evaluation"] = {"final": True, "holdout": holdout}


NO_FOLD, NO_GATE = "split_evidence_missing", "gate_not_bound"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_no_evidence, dict(zip(FOLD_AND_GATE, (NO_FOLD, "criteria_unmeasured"), strict=True))),
        (_no_gate, {"beat_baseline_and_null": NO_GATE}),
        (_neither, dict(zip(FOLD_AND_GATE, (NO_FOLD, NO_GATE), strict=True))),
        (_unplanned_holdout, dict(zip(FOLD_AND_GATE, (NO_FOLD, NO_GATE), strict=True))),
    ],
    ids=["no-fold-evidence", "no-gate", "neither", "a-holdout-no-plan-seals"],
)
def test_any_other_trading_campaign_still_needs_its_folds_and_its_gate(
    trading_card, change, expected
):
    spec = trading_card.training_spec("ordinary")
    assert _verdicts(trading_card, spec) == {}
    change(spec)
    assert _verdicts(trading_card, spec) == expected
    refused = _submitted(trading_card, spec)
    assert isinstance(refused, RequiredCheckRefused)
    assert (refused.code, refused.check) == ("required_check_failed", next(iter(expected)))


def _retyped_policy(change):
    """The Trading module's policy with ``change`` applied to what its plan declares."""

    def setup(monkeypatch):
        real = trading().split_policy

        def split_policy(config=None, *, resolve=None):
            policy = real(config, resolve=resolve)
            change(policy)
            return policy

        monkeypatch.setattr(trading(), "split_policy", split_policy)

    return setup


def _other_plan(spec):
    spec["experiments"][0]["content_digest"] = "a" * 64


# How the planned opening is broken: a spec change, a plan change, and the code both the fold
# and the gate check then give.
BROKEN = {
    "no-gate-card": (
        None,
        _retyped_policy(lambda policy: policy["holdout"].pop("gate_card")),
        "holdout_gate_card_missing",
    ),
    "unreadable-policy": (
        None,
        _retyped_policy(lambda policy: policy.pop("embargo_sessions")),
        "holdout_claim_not_planned",
    ),
    "another-plan-version": (_other_plan, None, "holdout_claim_not_planned"),
    "a-gate-binding": (_gate_binding, None, "holdout_campaign_not_single_stage"),
    "a-second-stage": (_second_stage, None, "holdout_campaign_not_single_stage"),
    "gate-evidence": (_gate_evidence, None, "holdout_stage_is_fold_stage"),
    "another-scope": (_scope, None, "holdout_claim_not_planned"),
    "another-model": (
        lambda s: _input(s, "model").update(sha256="a" * 64),
        None,
        "holdout_model_not_frozen",
    ),
    "no-as-of": (lambda s: s.pop("as_of"), None, "as_of_required"),
}


@pytest.mark.parametrize("case", BROKEN)
def test_a_broken_trading_holdout_is_refused_by_each_check_on_its_own(
    trading_card, monkeypatch, case
):
    """The verifiers do not rely on ``check_spec_availability`` having refused it first."""
    change, setup, code = BROKEN[case]
    spec = trading_card.spec()
    if change is not None:
        change(spec)
    if setup is not None:
        setup(monkeypatch)
    expected = dict.fromkeys(FOLD_AND_GATE, code)
    if case == "another-plan-version":
        expected["kill_rule"] = "plan_not_bound"
    assert _verdicts(trading_card, spec) == expected
    refused = _submitted(trading_card, spec)
    assert refused.code == code
    assert trading_card.claims() == []


def test_the_fold_check_reads_the_plan_even_for_an_exempt_holdout(trading_card, monkeypatch):
    """Its own plan-term and split-policy checks run whatever the exemption answers."""
    spec = trading_card.spec()
    monkeypatch.setattr(holdout_admission, "exemption_applies", lambda *_args: True)
    assert _verdicts(trading_card, spec) == {}
    with monkeypatch.context() as patch:
        _retyped_policy(lambda policy: policy.pop("embargo_sessions"))(patch)
        assert _verdicts(trading_card, spec) == {"purged_walk_forward": "split_policy_unavailable"}
    terms = {"holdout_gate_card": "sealed_holdout.gate_card"}
    monkeypatch.setattr(plan_enforcement, "_UNENFORCED_POLICY_TERMS", terms)
    assert _verdicts(trading_card, spec) == {"purged_walk_forward": "plan_terms_not_enforced"}


def test_a_check_keeps_the_holdout_refusals_http_code(trading_card):
    """A module may require the fold check without the as-of check, so the check's own refusal
    must carry the typed code of the condition to the 409 body."""
    spec = trading_card.spec()
    _gate_binding(spec)
    connection = trading_card.connect()
    try:
        for check in FOLD_AND_GATE:
            with pytest.raises(RequiredCheckRefused) as refused:
                check_required_checks(connection, parse_spec(spec), (check,))
            assert refused.value.coded_refusal is True
    finally:
        connection.close()
