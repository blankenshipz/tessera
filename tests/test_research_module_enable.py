"""Installed modules are discovered; only approved instance state enables them (ADR 0192)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from synthetic_module_fixture import install_synthetic
from test_campaign_models_v2 import _spec2, _stage2
from test_module_hook_compat import V2_DIGEST_V080

from tessera_control.campaign_models import parse_spec, spec_digest
from tessera_control.credential_lease_models import OpaqueSecretRef
from tessera_control.evaluation_models import registered_metric_categories, reset_metric_categories
from tessera_control.migrations import LATEST_SCHEMA_VERSION, RESEARCH_MODULES_SCHEMA_VERSION
from tessera_control.research_models import StrictResearchRequest
from tessera_control.research_module_state import (
    canonical_digest,
    validate_module_config,
)
from tessera_control.research_modules import (
    configure_modules,
    discover_installed,
    manifest_digest,
    module_ids,
    reset_modules,
)
from tessera_control.store import _connect, initialize_state, migrate_state, utc_now


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


@pytest.fixture
def synthetic(monkeypatch):
    return install_synthetic(monkeypatch)


def test_configure_modules_without_state_registers_nothing_and_synthetic_is_not_live(synthetic):
    # Synthetic is installed (its own distribution) but must stay inert.
    installed = discover_installed()
    assert any(item["manifest"].module_id == "tessera.synthetic" for item in installed)
    assert configure_modules() == ()
    assert module_ids() == ()
    assert registered_metric_categories() == {}
    # Existing unpinned specs still digest the same.
    assert spec_digest(parse_spec(_spec2(_stage2("a")))) == V2_DIGEST_V080


def test_synthetic_manifest_omits_an_empty_config_schema(synthetic):
    dumped = synthetic.manifest().model_dump(mode="json")
    assert "config_schema" not in dumped
    assert manifest_digest(synthetic.manifest()) == manifest_digest(synthetic.manifest())


def test_empty_instance_state_enables_nothing(tmp_path: Path):
    database, _header = initialize_state(tmp_path / "state")
    assert configure_modules(database_path=database) == ()
    assert module_ids() == ()


def test_enabled_row_activates_the_module_and_a_digest_mismatch_does_not(tmp_path: Path, synthetic):
    database, _header = initialize_state(tmp_path / "state")
    inst = next(
        item for item in discover_installed() if item["manifest"].module_id == "tessera.synthetic"
    )
    from synthetic_module_fixture import insert_locked_synthetic_plan

    config = {"experiment_ref": insert_locked_synthetic_plan(database)}
    _config, config_digest = validate_module_config(synthetic.config_model(), config)
    connection = _connect(database)
    try:
        connection.execute(
            """INSERT INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json,
             config_digest, revision, updated_at, updated_by)
            VALUES (?, 1, ?, ?, ?, ?, 1, ?, ?)""",
            (
                "tessera.synthetic",
                inst["manifest"].module_version,
                inst["digest"],
                json.dumps(config),
                config_digest,
                utc_now(),
                "test",
            ),
        )
        connection.commit()
    finally:
        connection.close()
    assert configure_modules(database_path=database) == ("tessera.synthetic",)
    assert "synthetic.rank_ic" in registered_metric_categories()
    reset_modules()
    reset_metric_categories()
    # A stale digest leaves the module installed but not enabled.
    connection = _connect(database)
    try:
        connection.execute(
            "UPDATE research_module_state SET module_digest=? WHERE module_id=?",
            ("a" * 64, "tessera.synthetic"),
        )
        connection.commit()
    finally:
        connection.close()
    assert configure_modules(database_path=database) == ()
    assert registered_metric_categories() == {}
    # H-4: a config naming a plan that is not the current locked version does not activate.
    missing = {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    _missing, missing_digest = validate_module_config(synthetic.config_model(), missing)
    connection = _connect(database)
    try:
        connection.execute(
            "UPDATE research_module_state SET module_digest=?, config_json=?, config_digest=? "
            "WHERE module_id=?",
            (inst["digest"], json.dumps(missing), missing_digest, "tessera.synthetic"),
        )
        connection.commit()
        from tessera_control.research_module_state import enabled_rows

        row = next(r for r in enabled_rows(connection) if r["module_id"] == "tessera.synthetic")
        from tessera_control.research_modules import activation_problem

        assert activation_problem(inst, row, connection) == "config_refused:experiment_missing"
    finally:
        connection.close()
    assert configure_modules(database_path=database) == ()
    # L-9 / M-8: the skipped activation is audited with its reason.
    connection = _connect(database)
    try:
        rows = connection.execute(
            "SELECT payload_json FROM operator_audit_events WHERE event_type=?",
            ("research_module.activation_skipped",),
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == 2
    assert "digest_mismatch" in rows[0][0]
    assert "config_refused:experiment_missing" in rows[1][0]


def test_configure_modules_can_skip_the_activation_audit(tmp_path: Path):
    database, _header = initialize_state(tmp_path / "state")
    connection = _connect(database)
    try:  # enabled, but no such module is installed: it cannot activate
        connection.execute(
            """INSERT INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json,
             config_digest, revision, updated_at, updated_by)
            VALUES (?, 1, ?, ?, ?, ?, 1, ?, ?)""",
            ("tessera.absent", "0.0.0", "a" * 64, "{}", "b" * 64, utc_now(), "test"),
        )
        connection.commit()
    finally:
        connection.close()

    def skipped() -> int:
        connection = _connect(database)
        try:
            return connection.execute(
                "SELECT COUNT(*) FROM operator_audit_events WHERE event_type=?",
                ("research_module.activation_skipped",),
            ).fetchone()[0]
        finally:
            connection.close()

    assert configure_modules(database_path=database, audit_skips=False) == ()
    assert skipped() == 0
    assert configure_modules(database_path=database) == ()
    assert skipped() == 1


def test_unpinned_spec_omits_config_digest():
    dumped = parse_spec(_spec2(_stage2("a"))).model_dump(mode="json")
    assert "config_digest" not in dumped
    assert spec_digest(parse_spec(_spec2(_stage2("a")))) == V2_DIGEST_V080


def test_schema_93_migrates_to_research_module_tables(tmp_path: Path):
    state = tmp_path / "state"
    database, _header = initialize_state(state)
    connection = _connect(database)
    try:
        connection.execute("DROP TABLE research_module_delegated_decisions")
        connection.execute("DROP TABLE research_module_proposals")
        connection.execute("DROP TABLE research_module_state")
        connection.execute("UPDATE schema_meta SET schema_version=93")
        connection.commit()
    finally:
        connection.close()
    assert RESEARCH_MODULES_SCHEMA_VERSION == 94 <= LATEST_SCHEMA_VERSION
    assert migrate_state(state) == LATEST_SCHEMA_VERSION
    connection = _connect(database)
    try:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'research_module%'"
            )
        }
        assert names == {
            "research_module_state",
            "research_module_proposals",
            "research_module_delegated_decisions",
        }
    finally:
        connection.close()
    assert migrate_state(state) == LATEST_SCHEMA_VERSION


def test_validate_module_config_fills_defaults_and_rejects_inline_secrets():
    class Sample(StrictResearchRequest):
        name: str = "default"
        token: OpaqueSecretRef | None = None

    filled, digest = validate_module_config(Sample, {})
    assert filled == {"name": "default", "token": None}
    assert digest == canonical_digest(filled)
    again, again_digest = validate_module_config(Sample, {"name": "default"})
    assert again_digest == digest
    with pytest.raises(ValueError, match="invalid module config"):
        validate_module_config(Sample, {"token": "not a valid ref"})
    refs, _ = validate_module_config(Sample, {"token": "vault:alpha"})
    assert refs["token"] == "vault:alpha"


def test_optional_config_digest_is_omitted_and_requires_a_module_pin():
    dumped = parse_spec(_spec2(_stage2("a"))).model_dump(mode="json")
    assert "config_digest" not in dumped
    assert spec_digest(parse_spec(_spec2(_stage2("a")))) == V2_DIGEST_V080
    with pytest.raises(ValueError, match="config_digest requires"):
        parse_spec(_spec2(_stage2("a"), config_digest="a" * 64))
    pinned = parse_spec(
        _spec2(
            _stage2("a"),
            module_id="tessera.synthetic",
            module_digest="b" * 64,
            config_digest="c" * 64,
        )
    )
    assert pinned.config_digest == "c" * 64
    assert pinned.model_dump(mode="json")["config_digest"] == "c" * 64
    assert spec_digest(pinned) != V2_DIGEST_V080


# -- M-3: secret-looking config fields must be OpaqueSecretRef, at any depth ---------------


def test_secret_like_fields_must_be_secret_refs_at_any_depth():
    class Plain(StrictResearchRequest):
        api_key: str = ""

    class Inner(StrictResearchRequest):
        password: str | None = None

    class Nested(StrictResearchRequest):
        vendor: Inner = Inner()

    class Listed(StrictResearchRequest):
        tokens: list[str] = []

    for model in (Plain, Nested, Listed):
        with pytest.raises(ValueError, match="must be secret refs"):
            validate_module_config(model, {})

    class InnerRef(StrictResearchRequest):
        password: OpaqueSecretRef | None = None

    class Good(StrictResearchRequest):
        api_key: OpaqueSecretRef | None = None
        vendor: InnerRef = InnerRef()
        tokens: list[OpaqueSecretRef] = []
        lookback_sessions: int = 252

    filled, _ = validate_module_config(
        Good, {"api_key": "vault:a", "vendor": {"password": "vault:b"}, "tokens": ["vault:c"]}
    )
    assert filled["vendor"]["password"] == "vault:b"
    with pytest.raises(ValueError, match="invalid module config"):
        validate_module_config(Good, {"vendor": {"password": "raw secret value"}})


# -- M-8: a row whose config no longer validates is not activated ---------------------------


def test_activation_refuses_a_config_the_installed_model_rejects(tmp_path: Path, synthetic):
    from tessera_control.research_modules import activation_problem, installed_module

    item = installed_module("tessera.synthetic")
    row = {
        "module_id": "tessera.synthetic",
        "module_digest": item["digest"],
        "config": {"unexpected": 1},
        "config_digest": canonical_digest({"unexpected": 1}),
    }
    assert activation_problem(item, row) == "config_invalid"
    good, digest = validate_module_config(
        synthetic.config_model(), {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    )
    assert activation_problem(item, {**row, "config": good, "config_digest": "0" * 64}) == (
        "config_digest_mismatch"
    )
    assert activation_problem(item, {**row, "config": good, "config_digest": digest}) is None
    assert activation_problem(None, row) == "not_installed"


# -- M-13: a schema version is claimed once; a collision fails loudly -----------------------


def test_research_module_migration_key_is_claimed_exactly_once():
    import inspect

    from tessera_control import migrations

    assert migrations.MIGRATIONS[RESEARCH_MODULES_SCHEMA_VERSION - 1] is (
        migrations.migrate_research_modules_schema
    )
    assert "MIGRATIONS.setdefault(RESEARCH_MODULES_SCHEMA_VERSION" not in inspect.getsource(
        migrations
    )
    before = dict(migrations.MIGRATIONS)
    with pytest.raises(RuntimeError, match="already claimed"):
        migrations.claim_schema_version(RESEARCH_MODULES_SCHEMA_VERSION - 1, lambda c: None)
    assert migrations.MIGRATIONS == before


def test_configure_modules_without_a_database_registers_nothing_and_creates_none(tmp_path: Path):
    """`serve` configures modules before the state directory is checked (regression)."""
    from tessera_control.research_modules import configure_modules, module_ids

    missing = tmp_path / "absent" / "tessera.sqlite3"
    assert configure_modules(database_path=missing) == module_ids()
    assert not missing.exists() and not missing.parent.exists()


# -- review 2, M-9: wider secret names and no free-form fields ------------------------------


def test_more_secret_names_and_free_form_fields_are_refused():
    from typing import Any

    class Auth(StrictResearchRequest):
        auth_header: str = ""

    class Bearer(StrictResearchRequest):
        bearer: str = ""

    class Dsn(StrictResearchRequest):
        database_dsn: str = ""

    class Key(StrictResearchRequest):
        vendor_key: str = ""

    class Loose(StrictResearchRequest):
        extra: dict[str, Any] = {}

    class Anything(StrictResearchRequest):
        payload: Any = None

    class Strings(StrictResearchRequest):
        headers: dict[str, str] = {}

    for model in (Auth, Bearer, Dsn, Key, Loose, Anything, Strings):
        with pytest.raises(ValueError, match="must be secret refs"):
            validate_module_config(model, {})

    class Fine(StrictResearchRequest):
        lookback_sessions: int = 10
        sort_order: str = "asc"

    filled, _ = validate_module_config(Fine, {})
    assert filled == {"lookback_sessions": 10, "sort_order": "asc"}


# -- R5: a module's coded refusal reason is relayed; any other hook error stays bare --------


class _Hook:
    """A stub module target whose instance-config hook raises ``error``."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def validate_instance_config(self, config, *, resolve):
        raise self.error


def _refusal(error: BaseException):
    import sqlite3

    from tessera_control.research_modules import instance_config_refusal

    connection = sqlite3.connect(":memory:")
    try:
        return instance_config_refusal(_Hook(error), {}, connection)
    finally:
        connection.close()


def test_a_coded_hook_refusal_is_relayed_with_its_detail():
    from tessera_control.research_modules import InstanceConfigRefused

    error = InstanceConfigRefused("example_reason", "an example detail")
    assert isinstance(error, ValueError)
    assert str(error) == "example_reason: an example detail"
    assert _refusal(error) == ("config_refused:example_reason", "an example detail")


def test_an_uncoded_hook_error_stays_bare():
    marker = "MARKER-should-not-leak"
    refusal = _refusal(ValueError(f"config holds {marker}"))
    assert refusal == ("config_refused", None)
    assert marker not in repr(refusal)


def test_a_malformed_refusal_code_degrades_to_bare():
    from tessera_control.research_modules import InstanceConfigRefused

    for code in ("Bad_code", "1starts_with_digit", "has-dash", "x" * 65, "", "a b"):
        assert _refusal(InstanceConfigRefused(code, "an example detail")) == (
            "config_refused",
            None,
        ), code


def test_a_long_or_multiline_detail_is_cut():
    from tessera_control.research_modules import InstanceConfigRefused

    problem, detail = _refusal(InstanceConfigRefused("example_reason", "first line\nsecond line"))
    assert (problem, detail) == ("config_refused:example_reason", "first line")
    _, detail = _refusal(InstanceConfigRefused("example_reason", "y" * 500))
    assert detail == "y" * 200
    _, detail = _refusal(InstanceConfigRefused("example_reason", ""))
    assert detail == ""


def test_the_activation_problem_carries_the_code_and_no_detail(tmp_path: Path, synthetic):
    import sqlite3

    from tessera_control.research_modules import (
        InstanceConfigRefused,
        activation_problem,
        installed_module,
        instance_config_problem,
    )

    item = installed_module("tessera.synthetic")
    good, digest = validate_module_config(
        synthetic.config_model(), {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    )
    row = {
        "module_id": "tessera.synthetic",
        "module_digest": item["digest"],
        "config": good,
        "config_digest": digest,
    }
    stub = _Hook(InstanceConfigRefused("example_reason", "an example detail"))
    connection = sqlite3.connect(":memory:")
    try:
        assert (
            activation_problem({**item, "target": stub}, row, connection)
            == "config_refused:example_reason"
        )
        assert instance_config_problem(stub, good, connection) == "config_refused:example_reason"
        bare = _Hook(ValueError("anything"))
        assert activation_problem({**item, "target": bare}, row, connection) == "config_refused"
    finally:
        connection.close()
