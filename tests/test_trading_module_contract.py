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
