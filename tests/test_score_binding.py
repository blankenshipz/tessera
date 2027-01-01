"""A gate score is bound to the locked plan and a verified receipt (ADR 0341; adversarial
review F-B1). Synthetic module and synthetic returns only."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from synthetic_module_fixture import insert_locked_synthetic_plan, install_synthetic, synthetic
from test_attempt_ledger_api import _agent
from test_research_module_governance import _approve, _post, _world
from test_research_split_checks import _fold, _lock

from tessera_control import attempt_ledger, attempt_ledger_commands
from tessera_control.campaign_receipt_read import VerifiedReceipt
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_module_state import get_state
from tessera_control.research_modules import reset_modules
from tessera_control.score_terms import (
    DECLARATION_VERSION,
    ScoreTermsRefused,
    check_pinned_inputs,
    check_pinned_inputs_all,
    declaration_bytes,
    declaration_digest,
    feeding_stage_keys,
    gate_stage_keys,
    periods_bytes,
    periods_digest,
    producing_attempt,
    series_bytes,
    series_digest,
)
from tessera_control.store import _connect


@pytest.fixture(autouse=True)
def _clean_modules(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_synthetic(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


# The synthetic plan's walk-forward range; ``Bound`` sets the test years.
WALK_FORWARD = {"start": "2000-01-01", "end": "2009-12-31"}

LOSING = [
    {"period": f"d{i:02d}", "gross_return": -0.002 + 0.001 * (i % 2), "turnover": 0.5}
    for i in range(60)
]
WINNING = [
    {"period": f"d{i:02d}", "gross_return": 0.004 + 0.001 * (i % 3), "turnover": 0.1}
    for i in range(60)
]

# Returns no gate stage writes, for the unplanned diagnostics of a fixture whose gate stage
# writes both series above.
OFF_GATE = [
    {"period": f"d{i:02d}", "gross_return": 0.001 - 0.002 * (i % 2), "turnover": 0.3}
    for i in range(60)
]


class Bound:
    def __init__(
        self,
        tmp_path,
        monkeypatch,
        *,
        scoring=None,
        with_module=True,
        program_module=True,
        test_years=(2005,),
    ):
        self.env, self.client, self.owner, self.human = _world(tmp_path)
        database = self.env.state / "tessera.sqlite3"
        # The synthetic module declares a split policy, so a scored stage will need a real,
        # stored fold lock for every test year the plan declares (gate-v2 H10). By default the
        # plan tests one year and every gate stage names that year's lock.
        plan = {"walk_forward": {**WALK_FORWARD, "test_years": list(test_years)}}
        if scoring is not None:
            plan["scoring"] = scoring
        ref = insert_locked_synthetic_plan(database, **plan)
        self.env.synthetic_config = {"experiment_ref": ref}
        # ``{year: lock id}``: one stored purged walk-forward fold lock per declared year.
        self.fold_locks = {year: _lock(self.env, _fold(year=year)) for year in test_years}
        # ``{stage key: [lock id, ...]}``: a stage named here with two or more locks declares
        # them as a lock set (``split_lock_ids``); a gate stage not named here names every fold
        # lock (one lock: ``split_lock_id``); a stage mapped to ``None`` has no gate_evidence.
        self.stage_locks: dict[str, list[str] | None] = {}
        enable = _post(
            self.client,
            "/modules/tessera.synthetic/enable",
            {"config": self.env.synthetic_config},
            self.human,
            "en",
        ).json()
        assert _approve(self.client, enable, self.owner, "en-a").status_code == 200
        program = {"name": "alpha"}
        if program_module:
            program["module_id"] = "tessera.synthetic"
        self.program = _post(self.client, "/attempt-programs", program, self.owner, "p")
        self.program = self.program.json()["id"]
        self.proposer = _agent(self.env, ["experiments:propose", "experiments:read"], "scorer")
        self.campaign = self._campaign()
        self.receipt_outputs: list[str] = []
        self.receipt_inputs: list[str] = []
        self.receipt_config_digest: str | None = self._current_config_digest()
        # A real receipt echoes the spec's experiment bindings; by default the stub binds the
        # module's locked plan (role "plan"), which every gate score requires (review m-3).
        self.receipt_experiments: list[dict] | None = None
        ref = (self.env.synthetic_config or {}).get("experiment_ref")
        if isinstance(ref, str) and "@" in ref:
            experiment_id, digest = ref.split("@", 1)
            self.receipt_experiments = [
                {"experiment_id": experiment_id, "content_digest": digest, "role": "plan"}
            ]
        self.receipt_status = "succeeded"
        # The status of each attempt of the one producing stage, in order.
        self.receipt_attempts: list[str] = ["succeeded"]
        self.producing_index = -1
        self.receipt_stage_key = "gate"
        # Further receipt stages, each ``{"stage_key", "outputs"}`` and optional ``"inputs"``
        # and ``"status"`` (default ``"succeeded"``), with one attempt.
        self.other_stages: list[dict] = []
        self.gate_stage_keys = frozenset({"gate"})
        if with_module:
            self._pin_module()
        monkeypatch.setattr(attempt_ledger_commands, "load_verified_receipt", self._receipt)
        monkeypatch.setattr(attempt_ledger, "load_verified_receipt", self._receipt)
        # The synthetic campaign spec has no gate_evidence stage; the stub names its gate keys.
        monkeypatch.setattr(
            attempt_ledger_commands,
            "_campaign_gate_stage_keys",
            lambda _spec: self.gate_stage_keys,
        )
        monkeypatch.setattr(attempt_ledger_commands, "_campaign_spec", self._spec)
        if with_module:
            self.count_run()

    def count_run(self):
        """What the runner's completion does: count the campaign on the module's programs."""
        connection = _connect(self.env.state / "tessera.sqlite3")
        try:
            attempt_ledger.record_campaign_run_attempts(connection, self.campaign)
            connection.commit()
        finally:
            connection.close()

    def _campaign(self):
        submitted = self.env.submit()
        return submitted.get("id") or submitted["campaign"]["id"]

    def _pin_module(self):
        connection = _connect(self.env.state / "tessera.sqlite3")
        try:
            row = connection.execute(
                "SELECT spec_json FROM campaigns WHERE id=?", (self.campaign,)
            ).fetchone()
            spec = json.loads(row["spec_json"]) | {"module_id": "tessera.synthetic"}
            connection.execute("DROP TRIGGER IF EXISTS campaigns_spec_immutable")
            connection.execute(
                "UPDATE campaigns SET spec_json=? WHERE id=?",
                (json.dumps(spec, sort_keys=True), self.campaign),
            )
            connection.commit()
        finally:
            connection.close()

    def _spec(self, _spec_json):
        """A stand-in parsed spec: each gate stage with the fold locks ``stage_locks`` names."""
        stages = []
        for key in sorted(self.gate_stage_keys):
            locks = self.stage_locks.get(key, sorted(self.fold_locks.values()))
            gate = None
            if locks is not None:
                gate = SimpleNamespace(
                    lock_ids=tuple(locks),
                    split_lock_ids=list(locks) if len(locks) > 1 else None,
                )
            stages.append(SimpleNamespace(key=key, gate_evidence=gate))
        return SimpleNamespace(stages=stages)

    def _current_config_digest(self):
        connection = _connect(self.env.state / "tessera.sqlite3")
        try:
            return get_state(connection, "tessera.synthetic")["config_digest"]
        finally:
            connection.close()

    def _receipt(self, _connection, _campaign_id):
        if self.receipt_outputs is None:
            return None
        io = [{"direction": "output", "sha256": digest} for digest in self.receipt_outputs]
        io += [{"direction": "input", "sha256": digest} for digest in self.receipt_inputs]
        attempts = [
            {"attempt": n + 1, "status": status, "io": []}
            for n, status in enumerate(self.receipt_attempts)
        ]
        attempts[self.producing_index]["io"] = io
        stage = {"stage_key": self.receipt_stage_key, "attempts": attempts}
        others = [
            {
                "stage_key": item["stage_key"],
                "attempts": [
                    {
                        "attempt": 1,
                        "status": item.get("status", "succeeded"),
                        "io": [{"direction": "output", "sha256": d} for d in item["outputs"]]
                        + [{"direction": "input", "sha256": d} for d in item.get("inputs", ())],
                    }
                ],
            }
            for item in self.other_stages
        ]
        receipt = {"status": self.receipt_status, "stages": [stage, *others]}
        if self.receipt_config_digest is not None:
            receipt["config_digest"] = self.receipt_config_digest
        if self.receipt_experiments is not None:
            receipt["experiments"] = self.receipt_experiments
        return VerifiedReceipt(receipt, "d" * 64, "2026-01-01T00:00:00Z")

    def from_another_stage(self, periods):
        """Make ``periods`` an output of a stage that is not a gate stage, so an unplanned
        diagnostic may score them (the gate stage's own output it may not)."""
        self.receipt_outputs = []
        self.other_stages = [{"stage_key": "nulls", "outputs": [periods_digest(periods)]}]

    def score(self, periods, *, key="s", compute=False, **terms):
        body = {
            "periods": periods,
            "campaign_id": self.campaign,
            **terms,
        }
        path = f"/attempt-programs/{self.program}/scores" + ("/compute" if compute else "")
        return _post(self.client, path, body, self.proposer, key)


def test_a_gate_score_needs_a_campaign(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    body = {"periods": WINNING, "n_resamples": 40}
    refused = _post(
        bound.client, f"/attempt-programs/{bound.program}/scores", body, bound.proposer, "g1"
    )
    assert refused.status_code == 422 or refused.json()["code"] == "invalid_request"
    assert refused.status_code != 201


def test_a_gate_score_needs_a_verified_receipt(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = None
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "receipt_missing")


def test_a_gate_score_takes_its_terms_from_the_locked_plan(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    recorded = bound.score(WINNING)
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    plan = {"bps_per_turn": 5.0, "kill_threshold": 0.0, "evidence_class": "replay"}
    assert stored["result"]["cost_model"]["bps_per_turn"] == plan["bps_per_turn"]
    assert stored["result"]["kill"]["threshold"] == plan["kill_threshold"]
    assert stored["evidence_class"] == plan["evidence_class"]
    assert stored["result"]["periods_per_year"] == 252
    assert stored["result"]["interval"]["n_resamples"] == 200
    assert stored["campaign_id"] == bound.campaign and stored["receipt_digest"] == "d" * 64
    # Repeating the plan's own values is allowed and gives the same score.
    again = bound.score(
        WINNING,
        key="s2",
        compute=True,
        bps_per_turn=5.0,
        evidence_class="replay",
        n_resamples=200,
        seed=0,
    )
    assert again.status_code == 200, again.text


@pytest.mark.parametrize(
    "terms",
    [
        {"bps_per_turn": 0.0},
        {"kill_threshold": -1000.0},
        {"evidence_class": "live"},
        {"evidence_class": "revised"},
        {"periods_per_year": 12},
        # R-4: the bootstrap is pre-registered, so a caller cannot search seeds.
        {"n_resamples": 40},
        {"seed": 1},
    ],
)
def test_a_gate_score_cannot_choose_its_own_terms(tmp_path, monkeypatch, terms):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(LOSING)]
    refused = bound.score(LOSING, **terms)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_terms_differ_from_plan")


@pytest.mark.parametrize("missing", ["n_resamples", "seed"])
def test_a_gate_score_needs_a_pre_registered_bootstrap(monkeypatch, missing):
    """R-4: a plan without the bootstrap terms gets no silent default. Module enable already
    refuses such a plan, so this reads the core check directly."""
    from tessera_control import research_experiments, research_module_state
    from tessera_control.score_terms import ScoreTermsRefused, plan_scoring_terms

    scoring = {
        "bps_per_turn": 5.0,
        "kill_threshold": 0.0,
        "evidence_class": "replay",
        "periods_per_year": 252,
        "n_resamples": 200,
        "seed": 0,
    }
    plan = {"extensions": {"synthetic": {"scoring": scoring}}}
    monkeypatch.setattr(
        research_module_state,
        "get_state",
        lambda _c, _m: {"config": {"experiment_ref": "rexp_x@" + "a" * 64}},
    )
    monkeypatch.setattr(
        research_experiments,
        "check_experiment_binding",
        lambda _c, _e, _d: {"content_json": json.dumps(plan)},
    )
    terms = plan_scoring_terms(None, "tessera.synthetic")
    assert (terms.n_resamples, terms.seed) == (200, 0)
    del scoring[missing]
    with pytest.raises(ScoreTermsRefused) as refused:
        plan_scoring_terms(None, "tessera.synthetic")
    assert refused.value.code == "scoring_terms_missing"


def test_a_plan_with_live_evidence_cannot_gate_score(monkeypatch):
    """GB-m4: core accepts only ``replay`` and ``revised`` evidence for a gate score."""
    from tessera_control import research_experiments, research_module_state
    from tessera_control.score_terms import ScoreTermsRefused, plan_scoring_terms

    scoring = {
        "bps_per_turn": 5.0,
        "kill_threshold": 0.0,
        "evidence_class": "live",
        "periods_per_year": 252,
        "n_resamples": 200,
        "seed": 0,
    }
    plan = {"extensions": {"synthetic": {"scoring": scoring}}}
    monkeypatch.setattr(
        research_module_state,
        "get_state",
        lambda _c, _m: {"config": {"experiment_ref": "rexp_x@" + "a" * 64}},
    )
    monkeypatch.setattr(
        research_experiments,
        "check_experiment_binding",
        lambda _c, _e, _d: {"content_json": json.dumps(plan)},
    )
    with pytest.raises(ScoreTermsRefused) as refused:
        plan_scoring_terms(None, "tessera.synthetic")
    assert refused.value.code == "scoring_terms_missing"
    scoring["evidence_class"] = "revised"
    assert plan_scoring_terms(None, "tessera.synthetic").evidence_class == "revised"


def test_a_losing_series_cannot_launder_its_kill_rule(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(LOSING)]
    recorded = bound.score(LOSING)
    assert recorded.status_code == 201, recorded.text
    result = recorded.json()["result"]
    assert result["net_sharpe"] < 0
    assert result["kill"]["fired"] is True


def test_the_returns_must_be_an_output_of_the_receipt(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    refused = bound.score(LOSING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")
    bound.receipt_outputs = []
    refused = bound.score(WINNING, key="s2")
    assert refused.json()["code"] == "score_output_unbound"


def test_a_campaign_with_no_module_cannot_be_gate_scored(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch, with_module=False)
    bound.receipt_outputs = [periods_digest(WINNING)]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "campaign_not_in_program")
    (tmp_path / "bare").mkdir(mode=0o700)
    bound = Bound(tmp_path / "bare", monkeypatch, with_module=False, program_module=False)
    bound.receipt_outputs = [periods_digest(WINNING)]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "campaign_not_in_program")


def test_a_module_less_program_cannot_gate_score_a_module_campaign(tmp_path, monkeypatch):
    """R-3: a module-less program has its own family, so N would restart; refused."""
    bound = Bound(tmp_path, monkeypatch, program_module=False)
    bound.receipt_outputs = [periods_digest(WINNING)]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "campaign_not_in_program")


def test_the_harness_must_pass_its_own_checks_under_the_plans_terms(tmp_path, monkeypatch):
    scoring = {
        "bps_per_turn": 5.0,
        "kill_threshold": 500.0,
        "evidence_class": "replay",
        "periods_per_year": 252,
        "n_resamples": 200,
        "seed": 0,
    }
    bound = Bound(tmp_path, monkeypatch, scoring=scoring)
    bound.receipt_outputs = [periods_digest(WINNING)]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "honesty_battery_failed")


def test_a_diagnostic_score_may_choose_terms_and_is_not_gate_evidence(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    body = {"periods": LOSING, "role": "diagnostic", "bps_per_turn": 0.0, "n_resamples": 40}
    recorded = _post(
        bound.client, f"/attempt-programs/{bound.program}/scores", body, bound.proposer, "d1"
    )
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    assert stored["role"] == "diagnostic" and stored["evidence_class"] == "replay"
    no_cost = {"periods": LOSING, "role": "diagnostic"}
    refused = _post(
        bound.client, f"/attempt-programs/{bound.program}/scores", no_cost, bound.proposer, "d2"
    )
    assert refused.status_code == 422 or refused.json()["code"] == "invalid_request"


def test_a_gate_score_is_bound_to_the_config_its_receipt_ran_under(tmp_path, monkeypatch):
    """R-1: a campaign that ran under another config (another plan) is not scored under the
    module's current plan, and a receipt that names no config digest never matches."""
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_config_digest = "e" * 64
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_plan_mismatch")
    bound.receipt_config_digest = None
    refused = bound.score(WINNING, key="s2")
    assert (refused.status_code, refused.json()["code"]) == (409, "score_plan_mismatch")


def test_a_gate_score_refuses_a_receipt_without_experiment_bindings(tmp_path, monkeypatch):
    """Review m-3: the config digest alone does not bind the plan; a receipt that carries no
    ``experiments`` section is refused rather than treated as binding it."""
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_experiments = None
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_plan_mismatch")
    assert "no experiment bindings" in refused.json()["detail"]


def test_a_gate_score_needs_the_receipt_to_bind_the_plan(tmp_path, monkeypatch):
    """R-1: the receipt's experiment bindings must include the plan's own binding."""
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    experiment_id, digest = bound.env.synthetic_config["experiment_ref"].split("@", 1)
    other = {"experiment_id": experiment_id, "content_digest": "f" * 64, "role": "gate"}
    bound.receipt_experiments = [other]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_plan_mismatch")
    diagnostic = {"experiment_id": experiment_id, "content_digest": digest, "role": "diagnostic"}
    bound.receipt_experiments = [diagnostic]
    refused = bound.score(WINNING, key="s2")
    assert refused.json()["code"] == "score_plan_mismatch"
    bound.receipt_experiments = [diagnostic, {**diagnostic, "role": "plan"}]
    recorded = bound.score(WINNING, key="s3")
    assert recorded.status_code == 201, recorded.text


def test_a_diagnostic_score_naming_a_campaign_gets_diagnostic_defaults(tmp_path, monkeypatch):
    """R-8: a diagnostic score that names a campaign and omits evidence_class is scored as
    ``replay``, not refused as invalid input."""
    bound = Bound(tmp_path, monkeypatch)
    bound.from_another_stage(LOSING)
    recorded = bound.score(LOSING, role="diagnostic", bps_per_turn=0.0)
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    assert stored["role"] == "diagnostic" and stored["evidence_class"] == "replay"
    assert stored["campaign_id"] == bound.campaign


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        ({"receipt_status": "failed"}, "not 'succeeded'"),
        ({"receipt_attempts": ["failed"]}, "has status 'failed'"),
        ({"receipt_attempts": ["failed", "succeeded"], "producing_index": 0}, "superseded"),
        ({"receipt_stage_key": "explore"}, "not a gate stage"),
    ],
)
def test_only_a_final_succeeded_gate_attempt_can_be_scored(tmp_path, monkeypatch, change, detail):
    """R-2: the returns must come from the final, succeeded attempt of a gate stage of a
    succeeded campaign; any other output is refused, naming the failed condition."""
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    for name, value in change.items():
        setattr(bound, name, value)
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")
    assert detail in refused.json()["detail"]
    # A retried gate stage whose final attempt succeeded is scored.
    bound.receipt_status, bound.receipt_attempts = "succeeded", ["failed", "succeeded"]
    bound.receipt_stage_key, bound.producing_index = "gate", -1
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


def test_producing_attempt_returns_the_final_gate_attempt():
    receipt = {
        "status": "succeeded",
        "stages": [
            {
                "stage_key": "gate",
                "attempts": [
                    {"attempt": 1, "status": "failed", "io": []},
                    {
                        "attempt": 2,
                        "status": "succeeded",
                        "io": [{"direction": "output", "sha256": "a" * 64}],
                    },
                ],
            }
        ],
    }
    key, attempt = producing_attempt(receipt, "a" * 64, {"gate"})
    assert (key, attempt["attempt"]) == ("gate", 2)
    with pytest.raises(ScoreTermsRefused, match="not a gate stage"):
        producing_attempt(receipt, "a" * 64, set())


def test_gate_stage_keys_reuses_the_gate_stage_rule():
    gate = SimpleNamespace(key="gate", gate_evidence=object())
    bound = SimpleNamespace(key="bound", gate_evidence=None)
    other = SimpleNamespace(key="explore", gate_evidence=None)
    binding = SimpleNamespace(role="gate", stage_keys=["bound"])
    spec = SimpleNamespace(stages=[gate, bound, other], experiments=[binding])
    assert gate_stage_keys(spec) == {"gate", "bound"}


def test_a_stored_gate_score_shows_the_plan_it_was_bound_to(tmp_path, monkeypatch):
    """R-7: the plan digest and experiment id are readable on the stored score and covered
    by its result digest; a diagnostic score has no binding."""
    bound = Bound(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    bound.receipt_outputs = [periods_digest(WINNING)]
    experiment_id, digest = bound.env.synthetic_config["experiment_ref"].split("@", 1)
    computed = bound.score(WINNING, key="c", compute=True)
    assert computed.status_code == 200, computed.text
    expected = {"plan_digest": digest, "experiment_id": experiment_id}
    assert computed.json()["binding"] == expected
    recorded = bound.score(WINNING, expected_result_digest=computed.json()["result_digest"])
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    assert stored["binding"] == expected and "binding" not in stored["result"]
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        row = connection.execute(
            "SELECT result_json FROM research_attempt_program_scores WHERE id=?", (stored["id"],)
        ).fetchone()
    finally:
        connection.close()
    assert json.loads(row["result_json"])["binding"] == expected
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"][0]["binding"] == expected
    diagnostic = bound.score(LOSING, key="d", role="diagnostic", bps_per_turn=0.0)
    assert diagnostic.status_code == 201, diagnostic.text
    assert diagnostic.json()["binding"] is None


def test_a_gate_score_needs_the_run_counted_in_the_programs_family(tmp_path, monkeypatch):
    """GB-B1: the program's family must hold the ``attempt`` entry the runner wrote for this
    campaign and receipt, so the deflated Sharpe's N includes the run being scored."""
    bound = Bound(tmp_path, monkeypatch, with_module=False)
    bound._pin_module()
    bound.receipt_outputs = [periods_digest(WINNING)]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "campaign_not_in_program")
    assert "not counted" in refused.json()["detail"]
    bound.count_run()
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


def test_an_owner_excluded_run_is_not_the_scored_run(tmp_path, monkeypatch):
    """Review m-1: ``n_trials`` drops an excluded ``attempt`` entry, so the scored run must not
    be counted through it; otherwise the owner could exclude the run and gate-score it at a
    lower N."""
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    accepted = bound.score(WINNING, key="before")
    assert accepted.status_code == 201, accepted.text
    budget_path = f"/attempt-programs/{bound.program}/budget"
    n_before = bound.client.get(budget_path, headers=bound.owner).json()["n_trials"]
    attempts = bound.client.get(
        f"/attempt-programs/{bound.program}/attempts", headers=bound.owner
    ).json()["attempts"]
    run = [a for a in attempts if a["kind"] == "attempt" and a["campaign_id"] == bound.campaign]
    assert len(run) == 1
    excluded = _post(
        bound.client,
        f"/attempt-programs/{bound.program}/exclusions",
        {"entry_id": run[0]["id"], "reason": "synthetic exclusion of the scored run"},
        bound.owner,
        "x",
    )
    assert excluded.status_code == 201, excluded.text
    assert bound.client.get(budget_path, headers=bound.owner).json()["n_trials"] == n_before - 1
    refused = bound.score(WINNING, key="after")
    assert (refused.status_code, refused.json()["code"]) == (409, "campaign_not_in_program")


def test_the_gate_stage_rule_reads_the_stored_campaign_spec(tmp_path, monkeypatch):
    """GB-B2: without the stub, the gate stages come from ``is_gate_stage`` on the campaign's
    stored spec. The synthetic spec has no gate stage, so its output is not gate evidence."""
    real = attempt_ledger_commands._campaign_gate_stage_keys
    real_spec = attempt_ledger_commands._campaign_spec
    bound = Bound(tmp_path, monkeypatch)
    monkeypatch.setattr(attempt_ledger_commands, "_campaign_gate_stage_keys", real)
    monkeypatch.setattr(attempt_ledger_commands, "_campaign_spec", real_spec)
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_stage_key = "train"
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_output_unbound")
    assert "not a gate stage" in refused.json()["detail"]


def test_a_gate_score_refuses_a_spec_that_also_bound_another_version_of_the_plan(
    tmp_path, monkeypatch
):
    """GB-M1: the config digest matches and the current plan is bound, but the spec also
    bound another version of the same plan; the run's terms are then ambiguous, so refuse."""
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    experiment_id, digest = bound.env.synthetic_config["experiment_ref"].split("@", 1)
    gate = {"experiment_id": experiment_id, "content_digest": digest, "role": "plan"}
    older = {"experiment_id": experiment_id, "content_digest": "f" * 64, "role": "plan"}
    bound.receipt_experiments = [older, gate]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_plan_mismatch")
    bound.receipt_experiments = [gate]
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


PINNED = "c" * 64


def _pin(monkeypatch, hook):
    from tessera_control.research_modules import get_module

    monkeypatch.setattr(
        get_module("tessera.synthetic").target, "gate_pinned_inputs", hook, raising=False
    )


def test_a_gate_score_needs_the_plans_pinned_inputs_on_the_producing_attempt(tmp_path, monkeypatch):
    """D-7: every digest the module's locked plan pins must be an input of the producing
    gate attempt; an output digest or an input of another attempt does not count."""
    bound = Bound(tmp_path, monkeypatch)
    seen = {}

    def hook(config, *, resolve):
        seen["config"], seen["resolve"] = config, resolve
        return {"delisting_policy": PINNED}

    _pin(monkeypatch, hook)
    bound.receipt_outputs = [periods_digest(WINNING), PINNED]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    assert "delisting_policy" in refused.json()["detail"]
    assert seen["config"] == bound.env.synthetic_config and callable(seen["resolve"])
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = [PINNED]
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


@pytest.mark.parametrize("pinned", [ValueError("plan unreadable"), {"delisting_policy": "x"}])
def test_a_failing_or_malformed_pin_hook_fails_closed(tmp_path, monkeypatch, pinned):
    bound = Bound(tmp_path, monkeypatch)

    def hook(_config, *, resolve):
        if isinstance(pinned, Exception):
            raise pinned
        return pinned

    _pin(monkeypatch, hook)
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = [PINNED]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")


def test_a_module_without_the_pin_hook_pins_nothing(tmp_path, monkeypatch):
    from tessera_control.research_modules import get_module

    bound = Bound(tmp_path, monkeypatch)
    assert not hasattr(get_module("tessera.synthetic").target, "gate_pinned_inputs")
    bound.receipt_outputs = [periods_digest(WINNING)]
    recorded = bound.score(WINNING)
    assert recorded.status_code == 201, recorded.text


def test_every_gate_stage_must_have_received_the_pinned_input(tmp_path, monkeypatch):
    """Spec 24.5: the pinned input must reach every gate stage's final attempt, not only the
    attempt that produced the returns."""
    bound = Bound(tmp_path, monkeypatch)
    _pin(monkeypatch, lambda _config, *, resolve: {"delisting_policy": PINNED})
    bound.gate_stage_keys = frozenset({"gate", "fold1"})
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = [PINNED]
    bound.other_stages = [{"stage_key": "fold1", "outputs": []}]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    assert "'fold1'" in refused.json()["detail"]
    assert "delisting_policy" in refused.json()["detail"]
    bound.other_stages = [{"stage_key": "fold1", "outputs": [], "inputs": [PINNED]}]
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


def test_a_gate_stage_with_no_succeeded_final_attempt_fails_the_pin_check(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    _pin(monkeypatch, lambda _config, *, resolve: {"delisting_policy": PINNED})
    bound.gate_stage_keys = frozenset({"gate", "fold1"})
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = [PINNED]
    bound.other_stages = [
        {"stage_key": "fold1", "outputs": [], "inputs": [PINNED], "status": "failed"}
    ]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    assert "'fold1'" in refused.json()["detail"]
    # A gate stage the receipt does not record at all fails closed too.
    bound.other_stages = []
    refused = bound.score(WINNING, key="absent")
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    assert "'fold1'" in refused.json()["detail"]


def test_check_pinned_inputs_all_reads_each_gate_stages_final_attempt():
    def stage(key, *attempts):
        return {"stage_key": key, "attempts": list(attempts)}

    given = {"status": "succeeded", "io": [{"direction": "input", "sha256": PINNED}]}
    without = {"status": "succeeded", "io": [{"direction": "output", "sha256": PINNED}]}
    receipt = {"stages": [stage("a", given), stage("b", given, without), stage("c", without)]}
    pinned = {"policy": PINNED}
    check_pinned_inputs_all(receipt, {"a"}, pinned)
    check_pinned_inputs_all(receipt, {"a", "b", "c"}, {})
    with pytest.raises(ScoreTermsRefused, match="'b'"):
        check_pinned_inputs_all(receipt, {"a", "b"}, pinned)
    with pytest.raises(ScoreTermsRefused, match="'c'"):
        check_pinned_inputs_all(receipt, {"a", "c"}, pinned)


def test_check_pinned_inputs_reads_only_inputs():
    attempt = {"io": [{"direction": "output", "sha256": PINNED}]}
    with pytest.raises(ScoreTermsRefused, match="score_pinned_input_missing"):
        check_pinned_inputs(attempt, {"policy": PINNED})
    check_pinned_inputs({"io": [{"direction": "input", "sha256": PINNED}]}, {"policy": PINNED})
    check_pinned_inputs({"io": []}, {})


THREE_KEY_ROWS = [
    {"period": "d01", "gross_return": 0.01, "turnover": 0},
    {"period": "d02", "gross_return": -0.02, "turnover": 1},
]


def test_three_key_periods_bytes_are_unchanged():
    """Golden: the three-key canonical bytes (and so every existing returns digest) do not move
    when the reference fields are introduced. A ``None`` reference key counts as absent."""
    expected = (
        b'[{"gross_return":0.01,"period":"d01","turnover":0.0},'
        b'{"gross_return":-0.02,"period":"d02","turnover":1.0}]'
    )
    assert periods_bytes(THREE_KEY_ROWS) == expected
    absent = {"reference_return": None, "reference_scale": None}
    with_none = [row | absent for row in THREE_KEY_ROWS]
    assert periods_bytes(with_none) == expected
    assert periods_digest(with_none) == periods_digest(THREE_KEY_ROWS)


def test_five_key_periods_bytes_include_the_reference_fields():
    rows = [row | {"reference_return": 0.005, "reference_scale": 1} for row in THREE_KEY_ROWS]
    data = periods_bytes(rows)
    assert data == (
        b'[{"gross_return":0.01,"period":"d01","reference_return":0.005,'
        b'"reference_scale":1.0,"turnover":0.0},'
        b'{"gross_return":-0.02,"period":"d02","reference_return":0.005,'
        b'"reference_scale":1.0,"turnover":1.0}]'
    )
    assert periods_digest(rows) != periods_digest(THREE_KEY_ROWS)


@pytest.mark.parametrize(
    "second",
    [
        {},
        {"reference_return": 0.005},
        {"reference_scale": 1.0},
        {"reference_return": 0.005, "reference_scale": None},
    ],
)
def test_mixed_rows_are_refused(second):
    rows = [
        THREE_KEY_ROWS[0] | {"reference_return": 0.005, "reference_scale": 1.0},
        THREE_KEY_ROWS[1] | second,
    ]
    with pytest.raises(ValueError, match="both reference_return and reference_scale"):
        periods_bytes(rows)
    with pytest.raises(ValueError):
        periods_digest(rows)


def test_series_bytes_bind_the_name():
    rows = [{"period": "d01", "value": 0}, {"period": "d02", "value": 0.5}]
    assert series_bytes("example_statistic", rows) == (
        b'{"name":"example_statistic","rows":'
        b'[{"period":"d01","value":0.0},{"period":"d02","value":0.5}]}'
    )
    assert series_digest("example_statistic", rows) != series_digest("other_statistic", rows)
    with pytest.raises(ValueError):
        series_bytes("", rows)


def _declaration(**changes):
    base = {
        "version": DECLARATION_VERSION,
        "kind": "row_exclusion",
        "name": "example_exclusion",
        "rule_id": "example-rule",
        "stage_key": "fold0",
        "candidate_rows": 1000,
        "excluded_rows": 10,
        "excluded_digest": "a" * 64,
        "basis_digest": "b" * 64,
    }
    return {key: value for key, value in (base | changes).items() if value is not None}


def test_declaration_bytes_are_canonical_and_bind_the_stage():
    data = declaration_bytes(_declaration())
    assert json.loads(data) == _declaration()
    assert b'"candidate_rows":1000' in data and b" " not in data
    assert b"basis_digest" not in declaration_bytes(_declaration(basis_digest=None))
    assert declaration_digest(_declaration()) != declaration_digest(_declaration(stage_key="fold1"))


@pytest.mark.parametrize(
    "declaration",
    [
        _declaration() | {"extra": 1},
        _declaration() | {"excluded_rows_note": "x"},
        _declaration(stage_key=None),
        _declaration(version="tessera-stage-declaration-v0"),
        _declaration(candidate_rows=1000.0),
        _declaration(excluded_rows=True),
        _declaration(excluded_rows=-1),
        _declaration(excluded_digest="A" * 64),
        _declaration(basis_digest="b" * 63),
    ],
)
def test_declaration_bytes_refuse_unknown_keys(declaration):
    """Unknown keys, missing keys, another version, non-integer counts and malformed digests
    are refused: nothing is silently dropped from the bound bytes."""
    with pytest.raises(ValueError):
        declaration_bytes(declaration)


# C1: the optional plan terms (series, criteria, declarations, diagnostics).

EXTRA_TERMS = {
    "series": {"kind": "reference_adjusted"},
    "criteria": [
        {
            "name": "example_statistic",
            "statistic": "mean",
            "level": 0.9,
            "kill_when": "interval_low_le",
            "threshold": 0.0,
        },
        {
            "name": "other_statistic",
            "statistic": "mean",
            "level": 0.8,
            "block_size": 4,
            "kill_when": "estimate_le",
            "threshold": -1.0,
        },
    ],
    "declarations": [
        {"name": "example_exclusion", "kind": "row_exclusion", "rule_id": "example-rule"},
        {
            "name": "other_exclusion",
            "kind": "row_exclusion",
            "rule_id": "other-rule",
            "basis": "example_pin",
        },
    ],
    "diagnostics": [
        {"label": "zero_cost", "bps_per_turn": 0.0},
        {"label": "high_cost", "bps_per_turn": 99.0, "series": "absolute"},
    ],
}


def _example_scoring() -> dict:
    from synthetic_module_fixture import synthetic

    return dict(synthetic().example_experiment()["scoring"])


def _read_terms(bound):
    from tessera_control.score_terms import plan_scoring_terms

    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        return plan_scoring_terms(connection, "tessera.synthetic")
    finally:
        connection.close()


def _terms_of(monkeypatch, scoring):
    """Read ``scoring`` through ``plan_scoring_terms`` with the plan lookup stubbed, so a plan
    the module's own model would refuse at enable still reaches the core parser."""
    from tessera_control import research_experiments, research_module_state
    from tessera_control.score_terms import plan_scoring_terms

    plan = {"extensions": {"synthetic": {"scoring": scoring}}}
    monkeypatch.setattr(
        research_module_state,
        "get_state",
        lambda _c, _m: {"config": {"experiment_ref": "rexp_x@" + "a" * 64}},
    )
    monkeypatch.setattr(
        research_experiments,
        "check_experiment_binding",
        lambda _c, _e, _d: {"content_json": json.dumps(plan)},
    )
    return plan_scoring_terms(None, "tessera.synthetic")


def test_a_plan_without_the_new_terms_reads_as_before(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch, scoring=_example_scoring())
    terms = _read_terms(bound)
    assert (terms.series, terms.criteria, terms.declarations, terms.diagnostics) == (
        "absolute",
        (),
        (),
        (),
    )
    assert set(terms.as_dict()) == {
        "bps_per_turn",
        "kill_threshold",
        "evidence_class",
        "periods_per_year",
        "n_resamples",
        "seed",
        "experiment_id",
        "plan_digest",
    }


def test_the_plans_criteria_declarations_and_diagnostics_are_read(tmp_path, monkeypatch):
    from tessera_control.scoring_harness import StatisticCriterion

    bound = Bound(tmp_path, monkeypatch, scoring=_example_scoring() | EXTRA_TERMS)
    terms = _read_terms(bound)
    assert terms.series == "reference_adjusted"
    assert terms.criteria == (
        StatisticCriterion("example_statistic", "mean", 0.9, None, "interval_low_le", 0.0),
        StatisticCriterion("other_statistic", "mean", 0.8, 4, "estimate_le", -1.0),
    )
    assert [(d.name, d.kind, d.rule_id, d.basis) for d in terms.declarations] == [
        ("example_exclusion", "row_exclusion", "example-rule", None),
        ("other_exclusion", "row_exclusion", "other-rule", "example_pin"),
    ]
    assert [(d.label, d.bps_per_turn, d.series) for d in terms.diagnostics] == [
        ("zero_cost", 0.0, None),
        ("high_cost", 99.0, "absolute"),
    ]
    shown = terms.as_dict()
    assert shown["series"] == "reference_adjusted"
    assert shown["criteria"] == [
        {
            "name": "example_statistic",
            "statistic": "mean",
            "level": 0.9,
            "kill_when": "interval_low_le",
            "threshold": 0.0,
        },
        {
            "name": "other_statistic",
            "statistic": "mean",
            "level": 0.8,
            "block_size": 4,
            "kill_when": "estimate_le",
            "threshold": -1.0,
        },
    ]
    assert shown["declarations"] == EXTRA_TERMS["declarations"]
    assert shown["diagnostics"] == EXTRA_TERMS["diagnostics"]


def _criterion(**changes) -> dict:
    return dict(EXTRA_TERMS["criteria"][0]) | changes


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("criteria", [_criterion(level=0.5)]),
        ("criteria", [_criterion(level=1.0)]),
        ("criteria", [_criterion(level=True)]),
        ("criteria", [_criterion(statistic="median")]),
        ("criteria", [_criterion(kill_when="interval_high_ge")]),
        ("criteria", [_criterion(threshold=float("nan"))]),
        ("criteria", [_criterion(block_size=0)]),
        ("criteria", [_criterion(name="Not an identifier")]),
        ("criteria", [_criterion(seed=1)]),
        ("criteria", [_criterion(), _criterion()]),
        ("criteria", _criterion()),
        ("criteria", []),
        ("criteria", [_criterion(name=f"c{i}") for i in range(9)]),
        ("declarations", [{"name": "x", "kind": "other", "rule_id": "r"}]),
        ("declarations", [{"name": "x", "kind": "row_exclusion", "rule_id": ""}]),
        ("declarations", [{"name": "x", "kind": "row_exclusion", "rule_id": "r", "basis": 1}]),
        ("declarations", [{"name": "x", "kind": "row_exclusion", "rule_id": "r"}] * 2),
        ("declarations", [{"name": "x", "kind": "row_exclusion"}]),
        ("diagnostics", [{"label": "gate", "bps_per_turn": 0.0}]),
        ("diagnostics", [{"label": "x", "bps_per_turn": -1.0}]),
        ("diagnostics", [{"label": "x", "bps_per_turn": 0.0, "series": "other"}]),
        ("diagnostics", [{"label": "x", "bps_per_turn": 0.0}] * 2),
        ("diagnostics", [{"label": f"d{i}", "bps_per_turn": 0.0} for i in range(33)]),
        ("diagnostics", {"label": "x", "bps_per_turn": 0.0}),
    ],
)
def test_a_malformed_criterion_fails_closed(monkeypatch, key, value):
    """Bad level, unknown statistic, duplicate name, not a list, over the cap, unknown key: the
    gate refuses rather than reading part of the plan (also for declarations and diagnostics)."""
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | {key: value})
    assert refused.value.code == "scoring_terms_missing"
    assert f"scoring.{key} is invalid" in str(refused.value)


@pytest.mark.parametrize(
    "series",
    [{"kind": "other"}, {"kind": "reference_adjusted", "scale": 1.0}, "reference_adjusted", None],
)
def test_an_unknown_series_kind_fails_closed(monkeypatch, series):
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | {"series": series})
    assert refused.value.code == "scoring_terms_missing"
    assert "scoring.series is invalid" in str(refused.value)


# H3 (R2): the plan may name the scored stage.


def test_the_plans_gate_stage_is_read(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch, scoring=_example_scoring() | {"gate_stage": "aggregate"})
    terms = _read_terms(bound)
    assert terms.gate_stage == "aggregate"
    assert terms.as_dict()["gate_stage"] == "aggregate"
    assert _terms_of(monkeypatch, _example_scoring() | {"gate_stage": "s" * 32}).gate_stage == (
        "s" * 32
    )


@pytest.mark.parametrize(
    "stage", ["", "Aggregate", "1stage", "has space", "s" * 33, "a.b", "stage\n", 7, None, ["a"]]
)
def test_a_malformed_gate_stage_fails_closed(monkeypatch, stage):
    with pytest.raises(ScoreTermsRefused) as refused:
        _terms_of(monkeypatch, _example_scoring() | {"gate_stage": stage})
    assert refused.value.code == "scoring_terms_missing"
    assert "the plan's scoring.gate_stage is invalid" in str(refused.value)


def test_a_plan_without_gate_stage_reads_as_before(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch, scoring=_example_scoring())
    terms = _read_terms(bound)
    assert terms.gate_stage is None
    assert "gate_stage" not in terms.as_dict()
    assert _terms_of(monkeypatch, _example_scoring()).gate_stage is None


# C2: a gate score of a reference-adjusted series.

REFERENCED = [row | {"reference_return": 0.001, "reference_scale": 0.5} for row in WINNING]


def _referenced_plan() -> dict:
    return _example_scoring() | {"series": {"kind": "reference_adjusted"}}


def test_a_reference_adjusted_plan_scores_the_adjusted_series(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch, scoring=_referenced_plan())
    # The bound output is the five-key form of the returns; the three-key form is not it.
    assert periods_digest(REFERENCED) != periods_digest(WINNING)
    bound.receipt_outputs = [periods_digest(REFERENCED)]
    recorded = bound.score(REFERENCED)
    assert recorded.status_code == 201, recorded.text
    result = recorded.json()["result"]
    assert result["series"]["kind"] == "reference_adjusted"
    assert result["book_gross_returns"][0] == pytest.approx(0.004)
    assert result["reference_returns"][0] == pytest.approx(0.001)
    assert result["reference_scales"][0] == pytest.approx(0.5)
    # Row d00: 0.004 - 0.5 * 0.001 - 0.1 * 5 / 10000; the reference leg is not costed.
    assert result["gross_returns"][0] == pytest.approx(0.0035)
    assert result["net_returns"][0] == pytest.approx(0.00345)
    # The returns must be the five-key output: the three-key bytes of the same rows are not.
    bound.receipt_outputs = [periods_digest(WINNING)]
    unbound = bound.score(REFERENCED, key="s2")
    assert (unbound.status_code, unbound.json()["code"]) == (409, "score_output_unbound")


def test_a_reference_adjusted_plan_refuses_three_key_rows(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch, scoring=_referenced_plan())
    bound.receipt_outputs = [periods_digest(WINNING)]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_series_incomplete")


def test_an_absolute_plan_refuses_reference_rows(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(REFERENCED)]
    refused = bound.score(REFERENCED)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_series_unplanned")


@pytest.mark.parametrize(
    "change",
    [
        {"series": "absolute"},
        {"series": {"kind": "reference_adjusted"}},
        {"periods": REFERENCED[:-1] + WINNING[-1:]},
        {"periods": [WINNING[0] | {"reference_return": 0.001}] + WINNING[1:]},
        {"periods": [REFERENCED[0] | {"reference_scale": 101.0}] + REFERENCED[1:]},
    ],
)
def test_a_request_cannot_name_the_series(tmp_path, monkeypatch, change):
    """The series is the plan's: a request naming it, mixing row forms, or carrying one
    reference field without the other is refused by the model before any scoring."""
    bound = Bound(tmp_path, monkeypatch, scoring=_referenced_plan())
    bound.receipt_outputs = [periods_digest(REFERENCED)]
    body = {"periods": REFERENCED, "campaign_id": bound.campaign} | change
    refused = _post(
        bound.client, f"/attempt-programs/{bound.program}/scores", body, bound.proposer, "c2"
    )
    assert refused.status_code == 422 or refused.json()["code"] == "invalid_request"
    assert refused.status_code not in (200, 201)


# C3: statistic evidence bound to the producing attempt, and the either-fires verdict.

CRITERION = {
    "name": "example_statistic",
    "statistic": "mean",
    "level": 0.9,
    "kill_when": "interval_low_le",
    "threshold": 0.0,
}
POSITIVE = [
    {"period": row["period"], "value": 0.05 + 0.01 * (i % 3)} for i, row in enumerate(WINNING)
]
NEGATIVE = [
    {"period": row["period"], "value": -0.05 - 0.01 * (i % 3)} for i, row in enumerate(WINNING)
]


def _subdir(tmp_path, name):
    path = tmp_path / name
    path.mkdir()
    return path


def _criteria_plan() -> dict:
    return _example_scoring() | {"criteria": [dict(CRITERION)]}


def _evidence_bound(tmp_path, monkeypatch, rows=POSITIVE):
    bound = Bound(tmp_path, monkeypatch, scoring=_criteria_plan())
    bound.receipt_outputs = [
        periods_digest(WINNING),
        series_digest("example_statistic", rows),
    ]
    return bound


def test_a_gate_score_needs_every_planned_series(tmp_path, monkeypatch):
    bound = _evidence_bound(tmp_path, monkeypatch)
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_evidence_missing")


def test_an_unplanned_series_is_refused(tmp_path, monkeypatch):
    # A series the plan does not declare, beside the planned one.
    bound = _evidence_bound(tmp_path, monkeypatch)
    extra = {"example_statistic": POSITIVE, "other_statistic": POSITIVE}
    refused = bound.score(WINNING, evidence_series=extra)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_evidence_unplanned")
    # Any series under a plan that declares no criteria.
    plain = Bound(_subdir(tmp_path, "plain"), monkeypatch)
    plain.receipt_outputs = [
        periods_digest(WINNING),
        series_digest("example_statistic", POSITIVE),
    ]
    refused = plain.score(WINNING, evidence_series={"example_statistic": POSITIVE})
    assert (refused.status_code, refused.json()["code"]) == (409, "score_evidence_unplanned")
    # A diagnostic has no plan criteria to apply the series to.
    refused = plain.score(
        WINNING,
        key="d",
        role="diagnostic",
        bps_per_turn=5.0,
        evidence_series={"example_statistic": POSITIVE},
    )
    assert (refused.status_code, refused.json()["code"]) == (409, "score_evidence_unplanned")


def test_a_series_not_output_by_the_producing_attempt_is_refused(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch, scoring=_criteria_plan())
    bound.receipt_outputs = [periods_digest(WINNING)]
    body = {"example_statistic": POSITIVE}
    refused = bound.score(WINNING, evidence_series=body)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_evidence_unbound")
    # The series is an output of another (gate) stage, not of the attempt that made the returns.
    bound.other_stages = [
        {"stage_key": "other", "outputs": [series_digest("example_statistic", POSITIVE)]}
    ]
    bound.gate_stage_keys = frozenset({"gate", "other"})
    refused = bound.score(WINNING, key="s2", evidence_series=body)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_evidence_unbound")
    # The same rows under another name are other bytes: one file cannot serve two criteria.
    bound.other_stages = []
    bound.receipt_outputs = [periods_digest(WINNING), series_digest("other_name", POSITIVE)]
    refused = bound.score(WINNING, key="s3", evidence_series=body)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_evidence_unbound")


@pytest.mark.parametrize(
    "rows",
    [
        POSITIVE[:-1],
        [POSITIVE[1], POSITIVE[0], *POSITIVE[2:]],
        [{"period": "x", "value": 0.05}, *POSITIVE[1:]],
    ],
    ids=["dropped", "reordered", "renamed"],
)
def test_a_series_with_other_periods_is_refused(tmp_path, monkeypatch, rows):
    # Bound to the producer, so only the alignment is wrong.
    bound = _evidence_bound(tmp_path, monkeypatch, rows=rows)
    refused = bound.score(WINNING, evidence_series={"example_statistic": rows})
    assert (refused.status_code, refused.json()["code"]) == (409, "score_evidence_misaligned")


def test_a_winning_series_with_a_failing_statistic_is_killed(tmp_path, monkeypatch):
    bound = _evidence_bound(tmp_path, monkeypatch, rows=NEGATIVE)
    recorded = bound.score(WINNING, evidence_series={"example_statistic": NEGATIVE})
    assert recorded.status_code == 201, recorded.text
    result = recorded.json()["result"]
    assert result["kill"]["fired"] is False
    assert result["killed"] is True
    assert result["detects_edge"] is False
    [criterion] = result["criteria"]
    assert (criterion["name"], criterion["fired"]) == ("example_statistic", True)


def test_a_winning_series_with_a_passing_statistic_is_not_killed(tmp_path, monkeypatch):
    bound = _evidence_bound(tmp_path, monkeypatch)
    recorded = bound.score(WINNING, evidence_series={"example_statistic": POSITIVE})
    assert recorded.status_code == 201, recorded.text
    result = recorded.json()["result"]
    assert (result["killed"], result["criteria"][0]["fired"]) == (False, False)


def test_the_stored_score_names_the_evidence_digest(tmp_path, monkeypatch):
    bound = _evidence_bound(tmp_path, monkeypatch)
    body = {"example_statistic": POSITIVE}
    computed = bound.score(WINNING, compute=True, evidence_series=body)
    assert computed.status_code == 200, computed.text
    recorded = bound.score(
        WINNING,
        evidence_series=body,
        expected_result_digest=computed.json()["result_digest"],
    )
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    assert stored["binding"]["evidence"] == {
        "example_statistic": series_digest("example_statistic", POSITIVE)
    }
    # The series and the plan's criteria are part of the input digest.
    plain = Bound(_subdir(tmp_path, "plain"), monkeypatch)
    plain.receipt_outputs = [periods_digest(WINNING)]
    absolute = plain.score(WINNING, compute=True).json()
    assert "evidence" not in (absolute["binding"] or {})
    assert "criteria" not in absolute["result"] and "killed" not in absolute["result"]


@pytest.mark.parametrize(
    "change",
    [
        {"level": 0.5},
        {"block_size": 2},
        {"threshold": -1.0},
        {"criteria": [CRITERION]},
        {"evidence_series": {"example_statistic": [*POSITIVE[:2]]}},
        {"evidence_series": {"Bad": POSITIVE}},
        {"evidence_series": {"example_statistic": [POSITIVE[0] | {"seed": 1}, *POSITIVE[1:]]}},
    ],
)
def test_a_request_cannot_choose_the_criterion_level_or_seed(tmp_path, monkeypatch, change):
    """A criterion's terms are not request keys (422); the bootstrap seed is the plan's."""
    bound = _evidence_bound(tmp_path, monkeypatch)
    body = {
        "periods": WINNING,
        "campaign_id": bound.campaign,
        "evidence_series": {"example_statistic": POSITIVE},
    } | change
    refused = _post(
        bound.client, f"/attempt-programs/{bound.program}/scores", body, bound.proposer, "c3"
    )
    assert refused.status_code == 422 or refused.json()["code"] == "invalid_request"
    assert refused.status_code not in (200, 201)


def test_a_seed_other_than_the_plans_is_refused_with_evidence(tmp_path, monkeypatch):
    bound = _evidence_bound(tmp_path, monkeypatch)
    plan_seed = _criteria_plan()["seed"]
    refused = bound.score(
        WINNING, seed=plan_seed + 1, evidence_series={"example_statistic": POSITIVE}
    )
    assert (refused.status_code, refused.json()["code"]) == (409, "score_terms_differ_from_plan")


# C5: every gate stage's declaration file, bound to that stage and to the plan.

PLAN_DECLARATION = {"name": "example_exclusion", "kind": "row_exclusion", "rule_id": "example-rule"}


def _stage_declaration(stage_key, **changes):
    return _declaration(**({"stage_key": stage_key, "basis_digest": None} | changes))


def _declarations_bound(tmp_path, monkeypatch, *, basis=None, stages=("gate",)):
    declared = dict(PLAN_DECLARATION) | ({} if basis is None else {"basis": basis})
    bound = Bound(tmp_path, monkeypatch, scoring=_example_scoring() | {"declarations": [declared]})
    bound.gate_stage_keys = frozenset(stages)
    return bound


def _bind_outputs(bound, declarations):
    """Make each declaration an output of its own stage (the gate stage also outputs the
    returns); every other gate stage is a receipt stage of its own."""
    by_stage: dict[str, list[str]] = {}
    for item in declarations:
        by_stage.setdefault(item["stage_key"], []).append(declaration_digest(item))
    bound.receipt_outputs = [periods_digest(WINNING), *by_stage.pop("gate", [])]
    bound.other_stages = [
        {"stage_key": key, "outputs": outputs, "inputs": list(bound.receipt_inputs)}
        for key, outputs in sorted(by_stage.items())
    ]


def test_a_gate_score_needs_a_declaration_from_every_gate_stage(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch, stages=("gate", "fold1"))
    gate, fold = _stage_declaration("gate"), _stage_declaration("fold1")
    _bind_outputs(bound, [gate, fold])
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_declaration_missing")
    # The producing stage's declaration alone is not enough: the other gate stage needs one.
    refused = bound.score(WINNING, key="one", declarations=[gate])
    assert (refused.status_code, refused.json()["code"]) == (409, "score_declaration_missing")
    assert "'fold1'" in refused.json()["detail"]
    recorded = bound.score(WINNING, key="ok", declarations=[gate, fold])
    assert recorded.status_code == 201, recorded.text


def test_a_declaration_not_output_by_its_stage_is_refused(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch, stages=("gate", "fold1"))
    gate, fold = _stage_declaration("gate"), _stage_declaration("fold1")
    # fold1's file is an output of the gate stage, not of fold1.
    bound.receipt_outputs = [
        periods_digest(WINNING),
        declaration_digest(gate),
        declaration_digest(fold),
    ]
    bound.other_stages = [{"stage_key": "fold1", "outputs": []}]
    refused = bound.score(WINNING, declarations=[gate, fold])
    assert (refused.status_code, refused.json()["code"]) == (409, "score_declaration_unbound")
    assert "'fold1'" in refused.json()["detail"]
    # One stage's file offered for another: the stage key is inside the bytes.
    bound.other_stages = [{"stage_key": "fold1", "outputs": [declaration_digest(gate)]}]
    bound.receipt_outputs = [periods_digest(WINNING), declaration_digest(gate)]
    relabelled = gate | {"stage_key": "fold1"}
    refused = bound.score(WINNING, key="swap", declarations=[gate, relabelled])
    assert (refused.status_code, refused.json()["code"]) == (409, "score_declaration_unbound")
    # An output of a final attempt that did not succeed does not count.
    bound.other_stages = [
        {"stage_key": "fold1", "outputs": [declaration_digest(fold)], "status": "failed"}
    ]
    refused = bound.score(WINNING, key="failed", declarations=[gate, fold])
    assert (refused.status_code, refused.json()["code"]) == (409, "score_declaration_unbound")


def _with_upstream_fit(bound, monkeypatch):
    """The stand-in spec plus a ``fit`` stage with no gate evidence feeding ``gate`` through a
    stage input (review F2-M2)."""
    stand_in = bound._spec

    def spec(spec_json):
        parsed = stand_in(spec_json)
        for stage in parsed.stages:
            if stage.key == "gate":
                stage.inputs = [SimpleNamespace(kind="stage", name="model", stage="fit")]
        fit = SimpleNamespace(key="fit", gate_evidence=None, inputs=[])
        return SimpleNamespace(stages=[*parsed.stages, fit])

    monkeypatch.setattr(attempt_ledger_commands, "_campaign_spec", spec)


def test_an_upstream_stage_feeding_a_gate_stage_owes_a_declaration(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch)
    _with_upstream_fit(bound, monkeypatch)
    gate, fit = _stage_declaration("gate"), _stage_declaration("fit")
    _bind_outputs(bound, [gate, fit])
    refused = bound.score(WINNING, declarations=[gate])
    assert (refused.status_code, refused.json()["code"]) == (409, "score_declaration_missing")
    assert "'fit'" in refused.json()["detail"]
    recorded = bound.score(WINNING, key="ok", declarations=[gate, fit])
    assert recorded.status_code == 201, recorded.text


def test_an_upstream_stage_feeding_a_gate_stage_needs_the_pinned_input(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    _with_upstream_fit(bound, monkeypatch)
    _pin(monkeypatch, lambda _config, *, resolve: {"delisting_policy": PINNED})
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = [PINNED]
    bound.other_stages = [{"stage_key": "fit", "outputs": []}]
    refused = bound.score(WINNING)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    assert "'fit'" in refused.json()["detail"]
    bound.other_stages = [{"stage_key": "fit", "outputs": [], "inputs": [PINNED]}]
    recorded = bound.score(WINNING, key="ok")
    assert recorded.status_code == 201, recorded.text


def test_the_upstream_stage_that_writes_the_pinned_file_owes_only_other_pins(tmp_path, monkeypatch):
    # The upstream stage that outputs the pinned policy is its producer, not a receiver
    # (review F2-fix1); it still owes any other pin, and a gate stage never gets the exemption.
    bound = Bound(tmp_path, monkeypatch)
    _with_upstream_fit(bound, monkeypatch)
    other = "e" * 64
    _pin(monkeypatch, lambda _config, *, resolve: {"delisting_policy": PINNED})
    bound.receipt_outputs = [periods_digest(WINNING)]
    bound.receipt_inputs = [PINNED]
    bound.other_stages = [{"stage_key": "fit", "outputs": [PINNED]}]
    recorded = bound.score(WINNING)
    assert recorded.status_code == 201, recorded.text
    _pin(monkeypatch, lambda _config, *, resolve: {"delisting_policy": PINNED, "other": other})
    bound.receipt_inputs = [PINNED, other]
    refused = bound.score(WINNING, key="two")
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    assert "'fit'" in refused.json()["detail"] and "other" in refused.json()["detail"]
    assert "delisting_policy" not in refused.json()["detail"]
    bound.gate_stage_keys = frozenset({"gate", "fit"})
    bound.other_stages = [{"stage_key": "fit", "outputs": [PINNED], "inputs": [other]}]
    refused = bound.score(WINNING, key="three")
    assert (refused.status_code, refused.json()["code"]) == (409, "score_pinned_input_missing")
    assert "'fit'" in refused.json()["detail"]


def test_feeding_stage_keys_closes_over_stage_inputs():
    def stage(key, *feeds, gate=None):
        inputs = [SimpleNamespace(kind="stage", name=f"i{n}", stage=s) for n, s in enumerate(feeds)]
        inputs.append(SimpleNamespace(kind="snapshot", name="raw"))
        return SimpleNamespace(key=key, gate_evidence=gate, inputs=inputs)

    spec = SimpleNamespace(
        stages=[
            stage("gate", "fit", gate=object()),
            stage("fit", "prep"),
            stage("prep", "missing"),
            stage("explore", "prep"),
        ],
        experiments=[],
    )
    assert feeding_stage_keys(spec, gate_stage_keys(spec)) == {"gate", "fit", "prep"}
    assert feeding_stage_keys(spec, frozenset()) == frozenset()


def test_a_declaration_with_another_rule_is_refused(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch)
    for n, change in enumerate([{"rule_id": "other-rule"}, {"kind": "other_kind"}]):
        declaration = _stage_declaration("gate", **change)
        _bind_outputs(bound, [declaration])
        refused = bound.score(WINNING, key=f"r{n}", declarations=[declaration])
        assert (refused.status_code, refused.json()["code"]) == (
            409,
            "score_declaration_rule_mismatch",
        )


def test_a_declaration_whose_basis_is_not_the_pinned_input_is_refused(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch, basis="example_pin")
    bound.receipt_inputs = [PINNED]
    # The module pins no input of that name: the basis cannot be checked, so it fails closed.
    declaration = _stage_declaration("gate", basis_digest=PINNED)
    _bind_outputs(bound, [declaration])
    refused = bound.score(WINNING, key="nopin", declarations=[declaration])
    assert (refused.status_code, refused.json()["code"]) == (
        409,
        "score_declaration_basis_mismatch",
    )
    _pin(monkeypatch, lambda _config, *, resolve: {"example_pin": PINNED})
    for n, basis in enumerate([None, "e" * 64]):
        other = _stage_declaration("gate", basis_digest=basis)
        _bind_outputs(bound, [other])
        refused = bound.score(WINNING, key=f"b{n}", declarations=[other])
        assert (refused.status_code, refused.json()["code"]) == (
            409,
            "score_declaration_basis_mismatch",
        )
    _bind_outputs(bound, [declaration])
    recorded = bound.score(WINNING, key="ok", declarations=[declaration])
    assert recorded.status_code == 201, recorded.text


def test_excluded_rows_cannot_exceed_candidates(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch)
    declaration = _stage_declaration("gate", candidate_rows=10, excluded_rows=11)
    _bind_outputs(bound, [declaration])
    refused = bound.score(WINNING, declarations=[declaration])
    assert (refused.status_code, refused.json()["code"]) == (409, "score_input_invalid")


@pytest.mark.parametrize(
    "case",
    ["unplanned_name", "not_a_gate_stage", "duplicate", "wrong_version", "plan_has_none"],
)
def test_a_declaration_the_plan_does_not_ask_for_is_refused(tmp_path, monkeypatch, case):
    gate = _stage_declaration("gate")
    if case == "plan_has_none":
        bound = Bound(tmp_path, monkeypatch)
        submitted = [gate]
    else:
        bound = _declarations_bound(tmp_path, monkeypatch)
        submitted = {
            "unplanned_name": [gate, _stage_declaration("gate", name="other_exclusion")],
            "not_a_gate_stage": [gate, _stage_declaration("other")],
            "duplicate": [gate, gate],
            "wrong_version": [_stage_declaration("gate", version="other-version")],
        }[case]
    _bind_outputs(bound, [gate])
    refused = bound.score(WINNING, declarations=submitted)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_input_invalid")


def test_a_diagnostic_cannot_carry_declarations(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch)
    gate = _stage_declaration("gate")
    _bind_outputs(bound, [gate])
    refused = bound.score(WINNING, role="diagnostic", bps_per_turn=5.0, declarations=[gate])
    assert (refused.status_code, refused.json()["code"]) == (409, "score_input_invalid")


@pytest.mark.parametrize(
    "change",
    [
        {"candidate_rows": 10.0},
        {"excluded_rows": -1},
        {"excluded_rows": "1"},
        {"excluded_digest": "A" * 64},
        {"extra": 1},
    ],
)
def test_a_malformed_declaration_is_refused_by_the_model(tmp_path, monkeypatch, change):
    bound = _declarations_bound(tmp_path, monkeypatch)
    gate = _stage_declaration("gate")
    _bind_outputs(bound, [gate])
    refused = bound.score(WINNING, declarations=[gate | change])
    assert refused.status_code == 422 or refused.json()["code"] == "invalid_request"
    assert refused.status_code not in (200, 201)


def test_zero_excluded_rows_is_accepted_and_visible(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch)
    declaration = _stage_declaration("gate", excluded_rows=0)
    _bind_outputs(bound, [declaration])
    recorded = bound.score(WINNING, declarations=[declaration])
    assert recorded.status_code == 201, recorded.text
    [shown] = recorded.json()["binding"]["declarations"]
    assert (shown["candidate_rows"], shown["excluded_rows"]) == (1000, 0)


def test_the_stored_score_lists_the_declarations(tmp_path, monkeypatch):
    bound = _declarations_bound(tmp_path, monkeypatch, stages=("gate", "fold1"))
    gate, fold = _stage_declaration("gate"), _stage_declaration("fold1", excluded_rows=20)
    _bind_outputs(bound, [gate, fold])
    computed = bound.score(WINNING, compute=True, declarations=[fold, gate])
    assert computed.status_code == 200, computed.text
    recorded = bound.score(
        WINNING,
        declarations=[gate, fold],
        expected_result_digest=computed.json()["result_digest"],
    )
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    expected = [
        {
            "name": "example_exclusion",
            "stage_key": key,
            "digest": declaration_digest(item),
            "rule_id": "example-rule",
            "candidate_rows": 1000,
            "excluded_rows": item["excluded_rows"],
        }
        for key, item in (("fold1", fold), ("gate", gate))
    ]
    assert stored["binding"]["declarations"] == expected
    # A plan without declarations binds none and its input digest does not change.
    plain = Bound(_subdir(tmp_path, "plain"), monkeypatch)
    plain.receipt_outputs = [periods_digest(WINNING)]
    absolute = plain.score(WINNING, compute=True).json()
    assert "declarations" not in (absolute["binding"] or {})


# D1: labelled diagnostics; a diagnostic never carries a binding.


def _diagnostic_result(periods=LOSING):
    from tessera_control.scoring_harness import CostModel, score_period_returns

    return score_period_returns(
        periods,
        cost_model=CostModel(bps_per_turn=0.0),
        evidence_class="replay",
        n_trials=None,
        role="diagnostic",
        n_resamples=40,
        seed=0,
    )


def test_a_diagnostic_never_carries_a_binding(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.from_another_stage(LOSING)
    recorded = bound.score(LOSING, role="diagnostic", bps_per_turn=0.0, n_resamples=40)
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["binding"] is None
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        with pytest.raises(attempt_ledger.StoreError) as raised:
            attempt_ledger.record_score(
                connection,
                bound.program,
                _diagnostic_result(),
                actor={"role": "human"},
                input_digest="a" * 64,
                binding={"plan_digest": "a" * 64, "experiment_id": "example"},
            )
        # Nor may a gate result carry diagnostic information.
        gate_result = SimpleNamespace(role="gate")
        with pytest.raises(attempt_ledger.StoreError) as labelled:
            attempt_ledger.record_score(
                connection,
                bound.program,
                gate_result,
                actor={"role": "human"},
                input_digest="a" * 64,
                diagnostic={"label": "x", "planned": False, "source_bound": False},
            )
        count = connection.execute(
            "SELECT COUNT(*) FROM research_attempt_program_scores WHERE program_id=?",
            (bound.program,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert raised.value.code == "score_input_invalid"
    assert labelled.value.code == "score_input_invalid"
    assert count == 1


def test_a_labelled_diagnostic_is_stored_with_its_label(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.from_another_stage(LOSING)
    computed = bound.score(
        LOSING, key="c", compute=True, role="diagnostic", bps_per_turn=0.0, label="zero_cost"
    )
    assert computed.status_code == 200, computed.text
    recorded = bound.score(
        LOSING,
        role="diagnostic",
        bps_per_turn=0.0,
        label="zero_cost",
        expected_result_digest=computed.json()["result_digest"],
    )
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    expected = {"label": "zero_cost", "planned": False, "source_bound": True}
    assert stored["result"]["diagnostic"] == expected
    assert stored["binding"] is None
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"][0]["result"]["diagnostic"] == expected
    assert listed.json()["scores"][0]["result_digest"] == computed.json()["result_digest"]
    # Without a campaign the label is kept and the returns are bound to nothing.
    body = {"periods": LOSING, "role": "diagnostic", "bps_per_turn": 0.0, "label": "ad_hoc"}
    loose = _post(
        bound.client, f"/attempt-programs/{bound.program}/scores", body, bound.proposer, "l"
    )
    assert loose.status_code == 201, loose.text
    assert loose.json()["result"]["diagnostic"] == {
        "label": "ad_hoc",
        "planned": False,
        "source_bound": False,
    }
    # An unlabelled diagnostic with no campaign keeps exactly the old result keys.
    plain = {"periods": LOSING, "role": "diagnostic", "bps_per_turn": 0.0}
    old = _post(
        bound.client, f"/attempt-programs/{bound.program}/scores", plain, bound.proposer, "o"
    )
    assert old.status_code == 201, old.text
    assert "diagnostic" not in old.json()["result"]


@pytest.mark.parametrize(
    "change",
    [
        {"label": "zero_cost"},
        {"role": "diagnostic", "bps_per_turn": 0.0, "label": "gate"},
        {"series": "absolute"},
        {"label": "Not An Identifier", "role": "diagnostic", "bps_per_turn": 0.0},
        {"role": "diagnostic", "bps_per_turn": 0.0, "series": "other"},
    ],
)
def test_a_gate_score_cannot_carry_a_label(tmp_path, monkeypatch, change):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    refused = bound.score(WINNING, **change)
    assert refused.status_code not in (200, 201)
    assert refused.status_code == 422 or refused.json()["code"] == "invalid_request"


@pytest.mark.parametrize(
    "change",
    [
        {"label": "zero_cost"},
        {"series": "reference_adjusted"},
        {"role": "diagnostic", "bps_per_turn": 0.0, "label": "gate"},
        {"role": "diagnostic", "bps_per_turn": 0.0, "series": "other"},
    ],
)
def test_the_command_refuses_a_label_or_series_the_model_would_have(tmp_path, monkeypatch, change):
    """Fail closed below the request model too: the store command checks the same rules."""
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    store = attempt_ledger_commands.AttemptLedgerStore(bound.env.state)
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        body = {"periods": WINNING, "campaign_id": bound.campaign, "role": "gate"} | change
        with pytest.raises(attempt_ledger_commands.AttemptLedgerRefused) as raised:
            store._compute_score(connection, bound.program, body)
    finally:
        connection.close()
    assert raised.value.code == "score_input_invalid"


def test_a_diagnostic_of_the_gate_series_at_zero_cost_does_not_change_the_gate_score(
    tmp_path, monkeypatch
):
    # Only a diagnostic the plan declares may read the gate stage's output.
    bound = _planned(tmp_path, monkeypatch, periods=WINNING)
    gate = bound.score(WINNING, key="g")
    assert gate.status_code == 201, gate.text
    gate_score = gate.json()
    diagnostic = bound.score(WINNING, key="d", role="diagnostic", label="zero_cost")
    assert diagnostic.status_code == 201, diagnostic.text
    assert diagnostic.json()["result"]["diagnostic"]["source_bound"] is True
    assert diagnostic.json()["binding"] is None
    again = bound.client.get(
        f"/attempt-programs/{bound.program}/scores/{gate_score['id']}", headers=bound.proposer
    )
    assert again.status_code == 200, again.text
    assert again.json()["result_digest"] == gate_score["result_digest"]
    assert again.json()["binding"] == gate_score["binding"]


def test_a_diagnostic_on_reference_rows_can_score_the_raw_and_unit_scale_series(
    tmp_path, monkeypatch
):
    # The plan is absolute; a diagnostic may still look at the reference-adjusted views.
    bound = Bound(tmp_path, monkeypatch)
    bound.from_another_stage(REFERENCED)
    results = {}
    for n, series in enumerate(("absolute", "reference_adjusted", "reference_unit_scale")):
        recorded = bound.score(
            REFERENCED,
            key=f"r{n}",
            role="diagnostic",
            bps_per_turn=0.0,
            n_resamples=40,
            series=series,
            label=f"view_{n}",
        )
        assert recorded.status_code == 201, recorded.text
        assert recorded.json()["binding"] is None
        results[series] = recorded.json()["result"]
    # Row d00: gross 0.004, reference 0.001 at scale 0.5 (or 1 for the unit scale).
    assert results["absolute"]["gross_returns"][0] == pytest.approx(0.004)
    assert "series" not in results["absolute"]
    assert results["reference_adjusted"]["gross_returns"][0] == pytest.approx(0.0035)
    assert results["reference_adjusted"]["series"]["kind"] == "reference_adjusted"
    assert results["reference_unit_scale"]["gross_returns"][0] == pytest.approx(0.003)
    assert results["reference_unit_scale"]["series"]["kind"] == "reference_unit_scale"
    for result in results.values():
        assert result["diagnostic"]["source_bound"] is True
    # A reference view of three-key rows has no reference leg: refused, not guessed.
    refused = bound.score(
        WINNING, key="r9", role="diagnostic", bps_per_turn=0.0, series="reference_adjusted"
    )
    # The harness's own refusal (a 400 with its stable code), as for any harness refusal.
    assert (refused.status_code, refused.json()["code"]) == (400, "score_series_incomplete")


def test_source_bound_is_false_for_periods_the_receipt_does_not_hold(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    recorded = bound.score(LOSING, role="diagnostic", bps_per_turn=0.0, n_resamples=40)
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["result"]["diagnostic"] == {
        "label": None,
        "planned": False,
        "source_bound": False,
    }


def test_bound_anywhere_reads_only_final_succeeded_outputs():
    from tessera_control.score_terms import bound_anywhere

    digest = "a" * 64

    def receipt(status="succeeded", attempts=("succeeded",), index=-1):
        rows = [{"status": s, "io": []} for s in attempts]
        rows[index]["io"] = [{"direction": "output", "sha256": digest}]
        return {"status": status, "stages": [{"stage_key": "any", "attempts": rows}]}

    assert bound_anywhere(receipt(), digest) is True
    assert bound_anywhere(receipt(status="failed"), digest) is False
    assert bound_anywhere(receipt(attempts=("failed",)), digest) is False
    assert bound_anywhere(receipt(attempts=("succeeded", "succeeded"), index=0), digest) is False
    io = [{"direction": "input", "sha256": digest}]
    inputs = {
        "status": "succeeded",
        "stages": [{"stage_key": "any", "attempts": [{"status": "succeeded", "io": io}]}],
    }
    assert bound_anywhere(inputs, digest) is False
    assert bound_anywhere({"status": "succeeded", "stages": "junk"}, digest) is False


PLANNED_DIAGNOSTICS = {
    "diagnostics": [
        {"label": "zero_cost", "bps_per_turn": 0.0},
        {"label": "high_cost", "bps_per_turn": 99.0, "series": "absolute"},
    ]
}


def _planned(tmp_path, monkeypatch, periods=LOSING):
    bound = Bound(tmp_path, monkeypatch, scoring=_example_scoring() | PLANNED_DIAGNOSTICS)
    bound.receipt_outputs = [periods_digest(periods)]
    return bound


def _without_diagnostic(result):
    return {key: value for key, value in result.items() if key != "diagnostic"}


def test_a_planned_diagnostic_takes_its_cost_from_the_plan(tmp_path, monkeypatch):
    bound = _planned(tmp_path, monkeypatch)
    bound.from_another_stage(LOSING)
    planned = bound.score(LOSING, key="p", role="diagnostic", label="high_cost")
    assert planned.status_code == 201, planned.text
    stored = planned.json()
    assert stored["result"]["diagnostic"] == {
        "label": "high_cost",
        "planned": True,
        "source_bound": True,
    }
    # The same score asked for by hand with the plan's terms: identical apart from the label.
    by_hand = bound.score(
        LOSING,
        key="h",
        role="diagnostic",
        bps_per_turn=99.0,
        n_resamples=200,
        seed=0,
        periods_per_year=252,
        kill_threshold=0.0,
        evidence_class="replay",
    )
    assert by_hand.status_code == 201, by_hand.text
    assert by_hand.json()["result"]["diagnostic"]["planned"] is False
    assert _without_diagnostic(stored["result"]) == _without_diagnostic(by_hand.json()["result"])
    assert stored["input_digest"] == by_hand.json()["input_digest"]
    # Repeating the plan's terms exactly is accepted.
    repeated = bound.score(
        LOSING, key="r", role="diagnostic", label="high_cost", bps_per_turn=99.0, seed=0
    )
    assert repeated.status_code == 201, repeated.text
    assert repeated.json()["result_digest"] == stored["result_digest"]


@pytest.mark.parametrize(
    "change",
    [
        {"bps_per_turn": 5.0},
        {"seed": 1},
        {"n_resamples": 40},
        {"periods_per_year": 12},
        {"kill_threshold": 1.0},
        {"evidence_class": "revised"},
        {"series": "reference_adjusted"},
    ],
)
def test_a_planned_diagnostic_cannot_change_its_cost_or_seed(tmp_path, monkeypatch, change):
    bound = _planned(tmp_path, monkeypatch)
    refused = bound.score(LOSING, role="diagnostic", label="high_cost", **change)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "score_terms_differ_from_plan"
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"] == []


def test_an_undeclared_label_is_ad_hoc_and_marked_unplanned(tmp_path, monkeypatch):
    bound = _planned(tmp_path, monkeypatch)
    bound.from_another_stage(LOSING)
    ad_hoc = bound.score(
        LOSING, key="a", role="diagnostic", label="other_cost", bps_per_turn=7.0, seed=3
    )
    assert ad_hoc.status_code == 201, ad_hoc.text
    assert ad_hoc.json()["result"]["diagnostic"] == {
        "label": "other_cost",
        "planned": False,
        "source_bound": True,
    }
    # Without a planned label there is no cost to take: refused, not defaulted.
    no_cost = bound.score(LOSING, key="n", role="diagnostic", label="other_cost")
    assert no_cost.status_code == 400, no_cost.text
    assert no_cost.json()["code"] == "score_input_invalid"
    # The model still needs a cost from a diagnostic without both a label and a campaign.
    body = {"periods": LOSING, "role": "diagnostic", "label": "zero_cost"}
    loose = _post(
        bound.client, f"/attempt-programs/{bound.program}/scores", body, bound.proposer, "l"
    )
    assert loose.status_code == 422, loose.text


def test_a_planned_diagnostic_needs_the_receipt_to_bind_the_current_plan(tmp_path, monkeypatch):
    """Review m-a: after the module is re-locked to another plan, a campaign that ran under the
    old one cannot take the new plan's diagnostic terms or be stored as planned."""
    bound = _planned(tmp_path, monkeypatch)
    current = bound.receipt_config_digest
    bound.receipt_config_digest = "e" * 64
    refused = bound.score(LOSING, key="m", role="diagnostic", label="high_cost")
    assert (refused.status_code, refused.json()["code"]) == (409, "score_plan_mismatch")
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"] == []
    # A receipt that binds the current plan still takes the planned terms.
    bound.receipt_config_digest = current
    planned = bound.score(LOSING, key="p", role="diagnostic", label="high_cost")
    assert planned.status_code == 201, planned.text
    assert planned.json()["result"]["diagnostic"]["planned"] is True


def test_a_labelled_diagnostic_fails_closed_when_the_plan_cannot_be_read(tmp_path, monkeypatch):
    bound = _planned(tmp_path, monkeypatch)

    def unreadable(_connection, _module_id):
        raise ScoreTermsRefused("scoring_terms_missing", "the plan cannot be read")

    monkeypatch.setattr(attempt_ledger_commands, "plan_scoring_terms", unreadable)
    refused = bound.score(LOSING, role="diagnostic", label="zero_cost", bps_per_turn=0.0)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "scoring_terms_missing"


def test_a_planned_diagnostic_is_still_role_diagnostic_and_unbound(tmp_path, monkeypatch):
    bound = _planned(tmp_path, monkeypatch, periods=WINNING)
    gate = bound.score(WINNING, key="g")
    assert gate.status_code == 201, gate.text
    planned = bound.score(WINNING, key="d", role="diagnostic", label="zero_cost")
    assert planned.status_code == 201, planned.text
    stored = planned.json()
    assert stored["role"] == "diagnostic"
    assert stored["binding"] is None
    assert stored["result"]["diagnostic"]["planned"] is True
    again = bound.client.get(
        f"/attempt-programs/{bound.program}/scores/{gate.json()['id']}", headers=bound.proposer
    )
    assert again.json()["result_digest"] == gate.json()["result_digest"]
    # Directly, too: a planned diagnostic result cannot be stored with a binding.
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        with pytest.raises(attempt_ledger.StoreError) as raised:
            attempt_ledger.record_score(
                connection,
                bound.program,
                _diagnostic_result(WINNING),
                actor={"role": "human"},
                input_digest="a" * 64,
                binding={"plan_digest": "a" * 64, "experiment_id": "example"},
                diagnostic={"label": "zero_cost", "planned": True, "source_bound": True},
            )
    finally:
        connection.close()
    assert raised.value.code == "score_input_invalid"


# -- the planned scored stage (gate-v2 H4, change plan 12.2 rule 1) ------------------------------


def _staged(tmp_path, monkeypatch, *, gate_stage="aggregate"):
    """Two gate stages: ``gate`` (the stub's producing stage) and ``aggregate``. The plan names
    ``gate_stage`` when it is not ``None``."""
    scoring = _example_scoring()
    if gate_stage is not None:
        scoring["gate_stage"] = gate_stage
    bound = Bound(tmp_path, monkeypatch, scoring=scoring)
    bound.gate_stage_keys = frozenset({"gate", "aggregate"})
    return bound


def test_a_planned_gate_stage_is_the_only_scoreable_stage(tmp_path, monkeypatch):
    bound = _staged(tmp_path, monkeypatch)
    # The returns are an output of ``gate``, a gate stage the plan does not score.
    bound.receipt_outputs = [periods_digest(WINNING)]
    for key, compute in (("c", True), ("r", False)):
        refused = bound.score(WINNING, key=key, compute=compute)
        assert (refused.status_code, refused.json()["code"]) == (409, "score_stage_not_planned")
        assert "'gate'" in refused.json()["detail"]
        assert "'aggregate'" in refused.json()["detail"]
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"] == []


def test_the_planned_stages_output_is_scored_and_named_in_the_binding(tmp_path, monkeypatch):
    bound = _staged(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    bound.receipt_outputs = []
    bound.other_stages = [{"stage_key": "aggregate", "outputs": [periods_digest(WINNING)]}]
    experiment_id, digest = bound.env.synthetic_config["experiment_ref"].split("@", 1)
    expected = {"plan_digest": digest, "experiment_id": experiment_id, "stage_key": "aggregate"}
    computed = bound.score(WINNING, key="c", compute=True)
    assert computed.status_code == 200, computed.text
    assert computed.json()["binding"] == expected
    recorded = bound.score(WINNING, expected_result_digest=computed.json()["result_digest"])
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["binding"] == expected
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"][0]["binding"] == expected


def test_without_a_planned_stage_any_gate_stage_scores_as_before(tmp_path, monkeypatch):
    bound = _staged(tmp_path, monkeypatch, gate_stage=None)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    experiment_id, digest = bound.env.synthetic_config["experiment_ref"].split("@", 1)
    expected = {"plan_digest": digest, "experiment_id": experiment_id}
    bound.receipt_outputs = [periods_digest(WINNING)]
    first = bound.score(WINNING, key="g")
    assert first.status_code == 201, first.text
    assert first.json()["binding"] == expected
    bound.receipt_outputs = []
    bound.other_stages = [{"stage_key": "aggregate", "outputs": [periods_digest(WINNING)]}]
    second = bound.score(WINNING, key="a")
    assert second.status_code == 201, second.text
    assert second.json()["binding"] == expected


def test_a_fold_output_can_still_be_scored_as_a_diagnostic(tmp_path, monkeypatch):
    bound = _staged(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(LOSING)]
    recorded = bound.score(LOSING, key="d", role="diagnostic", bps_per_turn=0.0, n_resamples=40)
    assert recorded.status_code == 201, recorded.text
    stored = recorded.json()
    assert stored["role"] == "diagnostic"
    assert stored["binding"] is None
    assert stored["result"]["diagnostic"]["source_bound"] is True


# -- the scored stage covers every fold (gate-v2 H10, change plan 12.2 rule 2) -----------------


def _lock_digests(bound, lock_ids):
    connection = _connect(bound.env.state / "tessera.sqlite3")
    try:
        return [
            {
                "lock_id": lock_id,
                "membership_digest": connection.execute(
                    "SELECT membership_digest FROM gate_split_locks WHERE id=?", (lock_id,)
                ).fetchone()[0],
            }
            for lock_id in lock_ids
        ]
    finally:
        connection.close()


def _two_year(tmp_path, monkeypatch):
    """A plan testing two years: ``gate`` holds the first year's fold lock and ``aggregate``
    names both locks as a set."""
    bound = Bound(tmp_path, monkeypatch, test_years=(2005, 2006))
    bound.gate_stage_keys = frozenset({"gate", "aggregate"})
    bound.stage_locks = {
        "gate": [bound.fold_locks[2005]],
        "aggregate": sorted(bound.fold_locks.values()),
    }
    return bound


def test_a_single_folds_stage_cannot_be_the_gate_score_of_a_multi_year_plan(tmp_path, monkeypatch):
    bound = _two_year(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    for key, compute in (("c", True), ("r", False)):
        refused = bound.score(WINNING, key=key, compute=compute)
        assert (refused.status_code, refused.json()["code"]) == (409, "score_stage_partial")
        assert "[2005]" in refused.json()["detail"]
        assert "[2005, 2006]" in refused.json()["detail"]
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"] == []


def test_a_one_year_plan_scores_its_single_fold_stage(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    bound.receipt_outputs = [periods_digest(WINNING)]
    experiment_id, digest = bound.env.synthetic_config["experiment_ref"].split("@", 1)
    recorded = bound.score(WINNING)
    assert recorded.status_code == 201, recorded.text
    # A single-lock stage adds nothing to the binding, so existing bindings do not move.
    assert recorded.json()["binding"] == {"plan_digest": digest, "experiment_id": experiment_id}


@pytest.mark.parametrize("case", ["policy_raises", "lock_missing", "no_gate_evidence"])
def test_an_unreadable_split_policy_refuses_the_score(tmp_path, monkeypatch, case):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    if case == "policy_raises":

        def unreadable(*_args, **_kwargs):
            raise RuntimeError("synthetic: the policy cannot be read")

        monkeypatch.setattr(synthetic(), "split_policy", unreadable)
    elif case == "lock_missing":
        bound.stage_locks = {"gate": ["split_lock_absent"]}
    else:
        bound.stage_locks = {"gate": None}
    refused = bound.score(WINNING, compute=True)
    assert (refused.status_code, refused.json()["code"]) == (409, "score_stage_partial")


def test_a_module_without_a_split_policy_is_not_checked(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch, test_years=(2005, 2006))
    # The stage has no gate_evidence in a two-year plan, which would refuse, but a module
    # without the hook declares no folds to cover.
    bound.stage_locks = {"gate": None}
    monkeypatch.delattr(synthetic(), "split_policy")
    bound.receipt_outputs = [periods_digest(WINNING)]
    recorded = bound.score(WINNING)
    assert recorded.status_code == 201, recorded.text
    assert "split_locks" not in recorded.json()["binding"]


def test_the_stage_covering_every_year_is_scored_and_its_locks_are_stored(tmp_path, monkeypatch):
    bound = _two_year(tmp_path, monkeypatch)
    bound.proposer = bound.owner  # only the instance owner is shown a private plan's reference
    bound.receipt_outputs = []
    bound.other_stages = [{"stage_key": "aggregate", "outputs": [periods_digest(WINNING)]}]
    experiment_id, digest = bound.env.synthetic_config["experiment_ref"].split("@", 1)
    expected = {
        "plan_digest": digest,
        "experiment_id": experiment_id,
        "stage_key": "aggregate",
        "split_locks": _lock_digests(bound, sorted(bound.fold_locks.values())),
    }
    computed = bound.score(WINNING, key="c", compute=True)
    assert computed.status_code == 200, computed.text
    assert computed.json()["binding"] == expected
    recorded = bound.score(WINNING, expected_result_digest=computed.json()["result_digest"])
    assert recorded.status_code == 201, recorded.text
    assert recorded.json()["binding"] == expected
    listed = bound.client.get(f"/attempt-programs/{bound.program}/scores", headers=bound.proposer)
    assert listed.json()["scores"][0]["binding"] == expected


def test_a_single_lock_score_response_has_no_split_locks_key(tmp_path, monkeypatch):
    bound = Bound(tmp_path, monkeypatch)
    bound.receipt_outputs = [periods_digest(WINNING)]
    recorded = bound.score(WINNING)
    assert recorded.status_code == 201, recorded.text
    # An absent lock list is dropped from the response, not sent as ``null``.
    assert "split_locks" not in recorded.json()["binding"]
