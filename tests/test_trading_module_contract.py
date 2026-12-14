"""The assertions that are about the real Trading module, kept apart from core's tests.

Core's module governance, experiment, pin and check tests run on the synthetic module in
``tests/synthetic_research_module`` and never need Trading. What is Trading's own is here:
its vocabulary, its experiment ref, its split policy and the check ids it requires. These
tests skip, by design, when the optional ``tessera-trading`` distribution is absent.
"""

from __future__ import annotations

import pytest
from test_research_experiments import _created, _lock, _world, content
from trading_package import SYNTHETIC_POLICY_REF, install_trading, trading

from tessera_control.evaluation_models import registered_metric_categories, reset_metric_categories
from tessera_control.research_experiments import (
    ExperimentBindingRefused,
    experiment_resolver,
    validate_experiment_content,
)
from tessera_control.research_modules import (
    _guard_snapshot,
    discover_installed,
    module_namespace,
    register_module,
    reset_modules,
    unregister_module,
)
from tessera_control.split_policy import purged_walk_forward
from tessera_control.store import canonical_digest


@pytest.fixture(autouse=True)
def _trading_installed(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_trading(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


def _trading_experiment(**changes):
    return trading().example_experiment() | {
        "status": "LOCKED",
        "status_note": "Synthetic test experiment.",
        "embargo_sessions": 9,
        "delisting_policy_ref": dict(SYNTHETIC_POLICY_REF),
        **changes,
    }


def test_trading_registers_only_its_own_vocabulary():
    installed = discover_installed()
    assert [item["manifest"].module_id for item in installed] == ["tessera.trading"]
    item = installed[0]
    before = registered_metric_categories()
    guard = _guard_snapshot()
    recorded = register_module(item["target"], plugin_name=item["plugin_name"])
    namespace = module_namespace(recorded.manifest.module_id) + "."
    assert namespace == "trading."
    assert all(name.startswith(namespace) for name in recorded.categories)
    assert "trading.rank_ic" in recorded.categories
    labels = {v.name: v.display_name for v in recorded.manifest.metric_vocabulary}
    assert labels["trading.rank_ic"] == "Rank IC"
    assert _guard_snapshot() == guard
    unregister_module(recorded.manifest.module_id)
    assert registered_metric_categories() == before


def test_every_check_trading_requires_is_one_core_can_verify():
    from tessera_control.research_checks import verifiable_checks

    required = set(trading().REQUIRED_CHECKS)
    assert required == {
        "purged_walk_forward",
        "lookahead_reidentification",
        "beat_baseline_and_null",
        "kill_rule",
    }
    assert required <= set(verifiable_checks())


def test_an_extension_validates_against_the_trading_model(monkeypatch):
    from tessera_control import research_modules

    # Not registered and (whatever this environment has installed) not discoverable.
    with monkeypatch.context() as patch:
        patch.setattr(research_modules, "_entry_points", lambda group: [])
        research_modules._DISCOVERY.clear()
        with pytest.raises(ValueError, match="no registered or installed module owns"):
            validate_experiment_content(content(extensions={"trading": _trading_experiment()}))
    research_modules._DISCOVERY.clear()
    register_module(trading())
    value, _ = validate_experiment_content(
        content(
            extensions={"trading": _trading_experiment()},
            metric_categories=["calibration", "trading.rank_ic"],
        )
    )
    assert value["extensions"]["trading"]["embargo_sessions"] == 9
    with pytest.raises(ValueError):
        validate_experiment_content(content(extensions={"trading": {"embargo_sessions": 1}}))


def test_the_plan_pins_the_delisting_policy_by_digest():
    register_module(trading())

    def validate(extension):
        return validate_experiment_content(
            content(extensions={"trading": extension}, metric_categories=["calibration"])
        )

    plan = _trading_experiment()
    assert plan["delisting_policy_ref"]["accept_assumed"] is False
    validate(plan)
    without = {k: v for k, v in plan.items() if k != "delisting_policy_ref"}
    with pytest.raises(ValueError):
        validate(without)
    for bad in ({"policy_digest": "not-a-digest"}, {"policy_digest": "A" * 64}):
        with pytest.raises(ValueError):
            validate({**plan, "delisting_policy_ref": {**plan["delisting_policy_ref"], **bad}})
    with pytest.raises(ValueError):  # accept_assumed is a plain boolean, never a string
        validate(
            {
                **plan,
                "delisting_policy_ref": {**plan["delisting_policy_ref"], "accept_assumed": "yes"},
            }
        )


def test_the_delisting_ref_description_no_longer_names_the_security_master():
    # The pinned policy may be price-only; the schema must not say the security master
    # has to apply it. Every gate stage receives and applies it instead.
    schema = trading().experiment_json_schema()
    description = " ".join(schema["$defs"]["DelistingPolicyRef"]["description"].split())
    assert "security master must use" not in description
    assert "every gate stage must receive and apply" in description
    assert "need not involve the security master" in description


# -- gate v2: optional scoring fields (series, criteria, declarations, diagnostics) ---------------

_SCORING_KEYS = {
    "bps_per_turn",
    "kill_threshold",
    "evidence_class",
    "periods_per_year",
    "n_resamples",
    "seed",
}
_CRITERION = {
    "name": "example_statistic",
    "statistic": "mean",
    "level": 0.9,
    "kill_when": "interval_low_le",
    "threshold": 0.0,
}


def _with_scoring(**changes):
    plan = _trading_experiment()
    return {**plan, "scoring": {**plan["scoring"], **changes}}


def test_a_plan_without_the_new_scoring_fields_dumps_the_same_keys():
    module = trading()
    for plan in (module.example_experiment(), _trading_experiment()):
        dumped = module.TradingExperiment.model_validate(plan).model_dump(mode="json")
        assert set(dumped["scoring"]) == _SCORING_KEYS
        assert dumped["scoring"] == plan["scoring"]
    from synthetic_module_fixture import synthetic

    stand_in = synthetic()
    example = stand_in.example_experiment()
    dumped = stand_in.SyntheticExperiment.model_validate(example).model_dump(mode="json")
    assert dumped["scoring"] == example["scoring"]


# The canonical digest of the whole validated example plan, captured at base commit
# de26032c. A model change that alters any dumped key or default moves it.
_EXAMPLE_PLAN_DIGEST = "edb9df42371dfc03937a9af0bf72abcfaa89ba092b2d586e3591d8a55332f0fc"


def test_the_whole_example_plan_digest_is_unchanged():
    module = trading()
    dumped = module.TradingExperiment.model_validate(module.example_experiment()).model_dump(
        mode="json"
    )
    assert canonical_digest(dumped) == _EXAMPLE_PLAN_DIGEST


def test_new_scoring_fields_validate_and_round_trip():
    module = trading()
    extra = {
        "series": {"kind": "reference_adjusted"},
        "criteria": [
            _CRITERION,
            {**_CRITERION, "name": "other", "block_size": 5, "kill_when": "estimate_le"},
        ],
        "declarations": [
            {"name": "example_exclusion", "kind": "row_exclusion", "rule_id": "example-rule"},
            {
                "name": "based",
                "kind": "row_exclusion",
                "rule_id": "example-rule",
                "basis": "delisting_policy",
            },
        ],
        "diagnostics": [
            {"label": "zero_cost", "bps_per_turn": 0.0},
            {"label": "high_cost", "bps_per_turn": 99.0, "series": "absolute"},
        ],
    }
    plan = _with_scoring(**extra)
    dumped = module.TradingExperiment.model_validate(plan).model_dump(mode="json")
    assert dumped["scoring"] == plan["scoring"]  # absent optional keys stay absent
    assert "block_size" not in dumped["scoring"]["criteria"][0]
    assert "basis" not in dumped["scoring"]["declarations"][0]
    assert "series" not in dumped["scoring"]["diagnostics"][0]
    again = module.TradingExperiment.model_validate(dumped).model_dump(mode="json")
    assert again == dumped
    register_module(module)
    validate_experiment_content(
        content(extensions={"trading": plan}, metric_categories=["calibration"])
    )
    from synthetic_module_fixture import synthetic

    stand_in = synthetic()
    example = stand_in.example_experiment()
    synthetic_plan = {**example, "scoring": {**example["scoring"], **extra}}
    assert (
        stand_in.SyntheticExperiment.model_validate(synthetic_plan).model_dump(mode="json")
        == synthetic_plan
    )


@pytest.mark.parametrize(
    "scoring",
    [
        {"series": {"kind": "absolute"}},
        {"criteria": []},
        {"criteria": [{**_CRITERION, "name": f"c{i}"} for i in range(9)]},
        {"criteria": [{**_CRITERION, "level": 0.5}]},
        {"criteria": [{**_CRITERION, "level": 1.0}]},
        {"criteria": [{**_CRITERION, "threshold": float("nan")}]},
        {"criteria": [{**_CRITERION, "threshold": float("inf")}]},
        {"criteria": [{**_CRITERION, "statistic": "median"}]},
        {"criteria": [{**_CRITERION, "kill_when": "estimate_ge"}]},
        {"criteria": [{**_CRITERION, "block_size": 0}]},
        {"criteria": [{**_CRITERION, "name": "Bad-Name"}]},
        {"declarations": [{"name": "x", "kind": "other", "rule_id": "example-rule"}]},
        {"diagnostics": [{"label": "x", "bps_per_turn": -1.0}]},
        {"diagnostics": [{"label": "x", "bps_per_turn": 1.0, "series": "other"}]},
        {"diagnostics": [{"label": f"d{i}", "bps_per_turn": 1.0} for i in range(33)]},
    ],
)
def test_malformed_new_scoring_fields_are_refused(scoring):
    with pytest.raises(ValueError):
        trading().TradingExperiment.model_validate(_with_scoring(**scoring))


def test_duplicate_criterion_names_are_refused():
    module = trading()
    with pytest.raises(ValueError, match="repeats a name"):
        module.TradingExperiment.model_validate(_with_scoring(criteria=[_CRITERION, _CRITERION]))
    declaration = {"name": "example_exclusion", "kind": "row_exclusion", "rule_id": "r"}
    with pytest.raises(ValueError, match="repeats a name"):
        module.TradingExperiment.model_validate(
            _with_scoring(declarations=[declaration, declaration])
        )
    diagnostic = {"label": "zero_cost", "bps_per_turn": 0.0}
    with pytest.raises(ValueError, match="repeats a name"):
        module.TradingExperiment.model_validate(
            _with_scoring(diagnostics=[diagnostic, {**diagnostic, "bps_per_turn": 1.0}])
        )


def test_a_diagnostic_labelled_gate_is_refused():
    module = trading()
    with pytest.raises(ValueError, match="labelled gate"):
        module.TradingExperiment.model_validate(
            _with_scoring(diagnostics=[{"label": "gate", "bps_per_turn": 0.0}])
        )
    from synthetic_module_fixture import synthetic

    stand_in = synthetic()
    example = stand_in.example_experiment()
    with pytest.raises(ValueError, match="labelled gate"):
        stand_in.SyntheticExperiment.model_validate(
            {
                **example,
                "scoring": {
                    **example["scoring"],
                    "diagnostics": [{"label": "gate", "bps_per_turn": 0.0}],
                },
            }
        )


def test_unknown_keys_in_a_criterion_are_refused():
    module = trading()
    for scoring in (
        {"criteria": [{**_CRITERION, "seed": 1}]},
        {"declarations": [{"name": "x", "kind": "row_exclusion", "rule_id": "r", "extra": 1}]},
        {"diagnostics": [{"label": "x", "bps_per_turn": 0.0, "n_resamples": 100}]},
        {"series": {"kind": "reference_adjusted", "scale": 1.0}},
    ):
        with pytest.raises(ValueError, match="Extra inputs are not permitted"):
            module.TradingExperiment.model_validate(_with_scoring(**scoring))


# -- gate v2 (R2): the plan may name the scored stage -----------------------------------------


def test_a_plan_without_gate_stage_dumps_the_same_scoring_keys():
    module = trading()
    plan = _trading_experiment()
    assert "gate_stage" not in plan["scoring"]
    dumped = module.TradingExperiment.model_validate(plan).model_dump(mode="json")
    assert set(dumped["scoring"]) == _SCORING_KEYS
    assert "gate_stage" not in dumped["scoring"]
    from synthetic_module_fixture import synthetic

    stand_in = synthetic()
    example = stand_in.example_experiment()
    dumped = stand_in.SyntheticExperiment.model_validate(example).model_dump(mode="json")
    assert "gate_stage" not in dumped["scoring"]


def test_gate_stage_validates_and_round_trips():
    module = trading()
    for stage in ("aggregate", "a", "example_stage-2", "s" * 32):
        plan = _with_scoring(gate_stage=stage)
        dumped = module.TradingExperiment.model_validate(plan).model_dump(mode="json")
        assert dumped["scoring"] == plan["scoring"]
        assert dumped["scoring"]["gate_stage"] == stage
        assert module.TradingExperiment.model_validate(dumped).model_dump(mode="json") == dumped
    schema = module.experiment_json_schema()
    assert "gate_stage" in schema["$defs"]["Scoring"]["properties"]
    from synthetic_module_fixture import synthetic

    stand_in = synthetic()
    example = stand_in.example_experiment()
    synthetic_plan = {**example, "scoring": {**example["scoring"], "gate_stage": "aggregate"}}
    assert (
        stand_in.SyntheticExperiment.model_validate(synthetic_plan).model_dump(mode="json")
        == synthetic_plan
    )


@pytest.mark.parametrize(
    "stage", ["", "Aggregate", "1stage", "has space", "s" * 33, "a.b", "stage\n", 7, ["a"]]
)
def test_a_malformed_gate_stage_is_refused(stage):
    with pytest.raises(ValueError):
        trading().TradingExperiment.model_validate(_with_scoring(gate_stage=stage))
    from synthetic_module_fixture import synthetic

    stand_in = synthetic()
    example = stand_in.example_experiment()
    with pytest.raises(ValueError):
        stand_in.SyntheticExperiment.model_validate(
            {**example, "scoring": {**example["scoring"], "gate_stage": stage}}
        )


def test_trading_reads_its_experiment_from_a_locked_experiment_ref(tmp_path):
    module = trading()
    register_module(module)
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "t1", extensions={"trading": _trading_experiment()})
    version = experiment["version"]
    resolve = experiment_resolver(env.state / "tessera.sqlite3")
    config = {"experiment_ref": f"{experiment['id']}@{version['content_digest']}"}
    with pytest.raises(ExperimentBindingRefused, match="experiment_not_locked"):
        module.load_experiment(config, resolve=resolve)
    with pytest.raises(ValueError, match="needs an experiment resolver"):
        module.load_experiment(config)
    _lock(client, version, owner, "t1-l")
    assert module.load_experiment(config, resolve=resolve)["embargo_sessions"] == 9
    assert module.split_policy(config, resolve=resolve)["embargo_sessions"] == 9
    with pytest.raises(ValueError):
        # A file path or hash is not a config option; only the locked ref is.
        module.TradingModuleConfig.model_validate(config | {"experiment_sha256": "0" * 64})


def test_an_example_trading_experiment_cannot_be_referenced(tmp_path):
    module = trading()
    register_module(module)
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "x1", extensions={"trading": module.example_experiment()})
    _lock(client, experiment["version"], owner, "x1-l")
    config = {"experiment_ref": f"{experiment['id']}@{experiment['version']['content_digest']}"}
    resolve = experiment_resolver(env.state / "tessera.sqlite3")
    with pytest.raises(ValueError, match="EXAMPLE"):
        module.load_experiment(config, resolve=resolve)


def test_trading_split_policy_feeds_the_base_split_kind():
    from trading_package import trading_plan_content

    config = {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    policy = trading().split_policy(config, resolve=lambda *_: trading_plan_content())
    assert policy["kind"] == "purged_walk_forward"
    fold = purged_walk_forward(
        [f"2001-01-{day:02d}" for day in range(1, 31)],
        test_start="2001-01-21",
        test_end="2001-01-30",
        embargo_sessions=policy["embargo_sessions"],
        label_horizon=policy["label_horizon_sessions"],
    )
    assert len(fold.embargo) == policy["embargo_sessions"]
    assert fold.purged == ()


def test_the_synthetic_stand_in_has_the_same_shape_as_trading():
    """Core's tests run on the stand-in, so it must keep Trading's interface and checks."""
    from synthetic_module_fixture import synthetic

    stand_in, real = synthetic(), trading()
    assert stand_in.REQUIRED_CHECKS == real.REQUIRED_CHECKS
    assert stand_in.manifest().interfaces == real.manifest().interfaces
    assert stand_in.manifest().required_checks == real.manifest().required_checks
    assert stand_in.split_policy_kind() == real.split_policy_kind()
    assert set(stand_in.manifest().model_dump()) == set(real.manifest().model_dump())
    assert set(stand_in.example_experiment()) <= set(real.example_experiment())
    assert [n.split(".", 1)[1] for n in stand_in.SYNTHETIC_METRIC_CATEGORIES] <= [
        n.split(".", 1)[1] for n in real.TRADING_METRIC_CATEGORIES
    ]


# -- gate v2: the sealed holdout's claim scope and the plan-seal hook ------------------------

_PIN = {"snapshot_id": "snap_example", "digest": "a" * 64}


def _with_holdout(**changes):
    plan = _trading_experiment()
    return {**plan, "sealed_holdout": {**plan["sealed_holdout"], **changes}}


def test_a_plan_without_claim_scope_dumps_the_same_holdout_keys():
    module = trading()
    for plan in (module.example_experiment(), _trading_experiment(), _with_holdout(snapshot=_PIN)):
        dumped = module.TradingExperiment.model_validate(plan).model_dump(mode="json")
        assert "claim_scope" not in dumped["sealed_holdout"]
        # ``snapshot`` keeps dumping as before, ``null`` included.
        assert "snapshot" in dumped["sealed_holdout"]
        assert dumped["sealed_holdout"] == {"snapshot": None, **plan["sealed_holdout"]}
    scoped = _with_holdout(snapshot=_PIN, claim_scope="example/holdout")
    dumped = module.TradingExperiment.model_validate(scoped).model_dump(mode="json")
    assert dumped["sealed_holdout"]["claim_scope"] == "example/holdout"
    policy = module.split_policy(
        {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}, resolve=lambda *_: dumped
    )
    assert policy["holdout"]["claim_scope"] == "example/holdout"
    assert policy["holdout"]["snapshot"] == _PIN

    from synthetic_module_fixture import synthetic

    stand_in = synthetic()
    example = stand_in.example_experiment()
    dumped = stand_in.SyntheticExperiment.model_validate(example).model_dump(mode="json")
    assert dumped["sealed_holdout"] == example["sealed_holdout"]


def test_claim_scope_needs_a_pinned_snapshot():
    from synthetic_module_fixture import synthetic, synthetic_plan_content

    module = trading()
    with pytest.raises(ValueError, match="claim_scope requires"):
        module.TradingExperiment.model_validate(_with_holdout(claim_scope="example/holdout"))
    for bad in ("", "Example", "-x", "a" * 129, "has space"):
        with pytest.raises(ValueError):
            module.TradingExperiment.model_validate(_with_holdout(snapshot=_PIN, claim_scope=bad))

    stand_in = synthetic()
    holdout = {**stand_in.example_experiment()["sealed_holdout"], "claim_scope": "example/holdout"}
    with pytest.raises(ValueError, match="claim_scope requires"):
        stand_in.SyntheticExperiment.model_validate(synthetic_plan_content(sealed_holdout=holdout))


def test_plan_sealed_inputs_names_the_pinned_snapshot_and_nothing_else():
    from synthetic_module_fixture import synthetic, synthetic_plan_content

    module = trading()
    pinned = [{"name": "sealed_holdout", **_PIN}]
    assert module.plan_sealed_inputs(_trading_experiment()) == []
    assert module.plan_sealed_inputs(_with_holdout(snapshot=_PIN)) == pinned
    assert (
        module.plan_sealed_inputs(_with_holdout(snapshot=_PIN, claim_scope="example/holdout"))
        == pinned
    )
    # Pure over the extension: not LOCKED is still read (core chooses which versions count).
    draft = {**_with_holdout(snapshot=_PIN), "status": "DRAFT"}
    assert module.plan_sealed_inputs(draft) == pinned
    # A malformed extension raises so core can fail closed; it is never read as "no seal".
    for bad in ({}, {**_trading_experiment(), "unknown": 1}, _with_holdout(snapshot={"x": 1})):
        with pytest.raises(ValueError):
            module.plan_sealed_inputs(bad)

    stand_in = synthetic()
    assert stand_in.plan_sealed_inputs(synthetic_plan_content()) == []
    holdout = {**stand_in.example_experiment()["sealed_holdout"], "snapshot": _PIN}
    assert stand_in.plan_sealed_inputs(synthetic_plan_content(sealed_holdout=holdout)) == pinned
