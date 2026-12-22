"""Shared test configuration.

Approval-trust policy (see ``tessera_control.approval_trust``, ADR 0202) admits the
root ``local_owner`` credential by principal and records an unlabelled decision as
``owner_unlabelled``. Most suites drive decisions with the owner credential and were
written when a label was required, so by default every owner authentication in the
test process is labelled ``pytest``. Tests that exercise the policy itself opt out with
``@pytest.mark.real_owner_trust`` and then see the production behaviour.
"""

from __future__ import annotations

import os
import sys

import pytest

from tessera_control.approval_trust import AUTOMATION_KEY
from tessera_control.store import Store

# Off by default: a schema version raised without its migration must fail the suite, not be
# papered over. Set to 1 only while working on a change stacked on migrations not merged yet.
BRIDGE_ENV = "TESSERA_ALLOW_UNLANDED_MIGRATION_BRIDGE"


def _bridge_allowed() -> bool:
    return os.environ.get(BRIDGE_ENV) == "1"


def _bridge_unlanded_migrations() -> None:
    """Pass-through steps for schema versions whose migrations live on changes not merged yet.

    Does nothing unless ``TESSERA_ALLOW_UNLANDED_MIGRATION_BRIDGE=1``. Even then it cannot mask
    a gap in the source: ``tessera_control.migrations`` checks its own chain at import, before
    this can run. It only fills versions a test session adds after the import.

    A change that owns a reserved schema number above the base's latest cannot migrate an old
    database on its own: the versions in between belong to other changes. Until they land, tests
    that walk the whole chain get a version bump for each missing step (data is not touched), so
    the chain is contiguous. A real migration registered by the source always wins (``setdefault``)
    and this does nothing once the chain has no gap. Tests only; the product code has no such
    shim.
    """
    if not _bridge_allowed():
        return
    from tessera_control import migrations

    def bump(target):
        def step(connection):
            connection.execute(
                "UPDATE schema_meta SET schema_version=? WHERE singleton=1", (target,)
            )

        return step

    for version in range(1, migrations.LATEST_SCHEMA_VERSION):
        if version not in migrations.MIGRATIONS and version >= 80:
            migrations.MIGRATIONS[version] = bump(version + 1)


# -- optional distributions -----------------------------------------------------------------
# The Trading packages, the EDGAR, FRED and Tiingo connectors and the R2 storage provider are
# separate distributions: a plain ``tessera-control`` install has none of them. The suite proves
# core works without them by blocking their import: set ``TESSERA_TEST_ABSENT_PACKAGES`` to a
# comma-separated list of top-level package names (prefix match, so ``tessera_trading`` also
# blocks ``tessera_trading_securitymaster``). A test module that cannot import one of them is
# skipped, not failed; everything else must pass.

OPTIONAL_PACKAGES = (
    "tessera_trading",
    "tessera_connector_edgar",
    "tessera_connector_fred",
    "tessera_connector_tiingo",
    "tessera_storage_cloudflare_r2",
)


class _BlockedPackages:
    """A meta-path finder that makes the named packages unimportable."""

    def __init__(self, names):
        self.names = tuple(names)

    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith(self.names):
            raise ModuleNotFoundError(f"No module named {fullname!r} (blocked by the test run)")
        return None


def _block_absent_packages() -> None:
    names = [n.strip() for n in os.environ.get("TESSERA_TEST_ABSENT_PACKAGES", "").split(",")]
    names = [n for n in names if n]
    if not names:
        return
    for loaded in [m for m in sys.modules if m.startswith(tuple(names))]:
        del sys.modules[loaded]
    sys.meta_path.insert(0, _BlockedPackages(names))


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    """A test module that needs an optional distribution that is not importable is skipped."""
    outcome = yield
    report = outcome.get_result()
    if not report.failed or not os.environ.get("TESSERA_TEST_ABSENT_PACKAGES"):
        return
    text = str(report.longrepr)
    for name in OPTIONAL_PACKAGES:
        if f"No module named '{name}" in text:
            report.outcome = "skipped"
            report.longrepr = (
                str(collector.path),
                0,
                f"Skipped: optional package {name} is absent",
            )
            return


def pytest_configure(config):
    _block_absent_packages()
    _bridge_unlanded_migrations()
    config.addinivalue_line(
        "markers", "real_owner_trust: do not auto-label owner credentials as test automation"
    )
    config.addinivalue_line(
        "markers", "real_main_only: keep deploy-upgrade's main-only source checkout guard"
    )


@pytest.fixture(autouse=True)
def _deploy_source_on_main(request, monkeypatch):
    """Deploy tests run from temporary plans, not a checkout of main at the plan's commit; the
    main-only guard (ADR 0261) is checked by tests marked ``real_main_only``."""
    if request.node.get_closest_marker("real_main_only"):
        return
    from tessera_control import deploy_upgrade

    monkeypatch.setattr(deploy_upgrade, "main_only_refusals", lambda plan: [])


@pytest.fixture(autouse=True)
def _label_owner_as_test_automation(request, monkeypatch):
    if request.node.get_closest_marker("real_owner_trust"):
        return
    original = Store.authenticate

    def authenticate(self, token):
        actor = original(self, token)
        if actor.get("kind") == "local_owner" and not actor.get(AUTOMATION_KEY):
            actor[AUTOMATION_KEY] = "pytest"
        return actor

    monkeypatch.setattr(Store, "authenticate", authenticate)


@pytest.fixture(autouse=True)
def _provider_trust_default():
    """Every test starts and ends on the fail-closed builtin provider trust setting."""
    from tessera_control.provider_trust import reset_policy

    reset_policy()
    yield
    reset_policy()


@pytest.fixture
def trust_policy():
    """Install a trust setting: ``trust_policy({provider: (classes, [worker ids])})``."""
    from provider_trust_fixture import install_trust

    return install_trust


@pytest.fixture
def trust_any_worker():
    """Install a trust setting that binds every worker principal to one provider."""
    from provider_trust_fixture import install_trust_any_worker

    return install_trust_any_worker


@pytest.fixture(autouse=True)
def _campaign_providers_default():
    """Provider registrations are process-wide: restore the defaults after every test."""
    yield
    from tessera_control import campaign_provider_worker as worker
    from tessera_control.campaign_provider_salad import register_provider_instance
    from tessera_control.campaign_providers import unregister_provider

    register_provider_instance(None)
    for provider_id in sorted(worker._REGISTERED - {worker.LOCAL_DOCKER_PROVIDER}):
        unregister_provider(provider_id)
    worker._REGISTERED.intersection_update({worker.LOCAL_DOCKER_PROVIDER})
    worker.register_from_config(None)


@pytest.fixture(autouse=True)
def _stand_in_for_unlanded_schema_versions(monkeypatch):
    """Tests only: a version this tree skips is bridged by a no-op advance, when
    ``TESSERA_ALLOW_UNLANDED_MIGRATION_BRIDGE=1`` (see ``_bridge_unlanded_migrations``).

    Schema versions are reserved by the number allocator ahead of the merges that bring their
    migrations (80 and 81 here). Production code never skips a version: a database at 79 is
    refused as unsupported until those migrations are registered. This fixture lets the
    migration tests walk the chain in the meantime, and does nothing once every version below
    the latest has a real migration."""
    if not _bridge_allowed():
        return
    from tessera_control import migrations

    def advance(next_version):
        def step(connection):
            connection.execute(
                "UPDATE schema_meta SET schema_version=? WHERE singleton=1", (next_version,)
            )

        # Each stand-in is its own function, so the registry's "registered once" check holds.
        step.__qualname__ = f"stand_in_for_unlanded_schema_version_{next_version - 1}"
        return step

    for version in range(79, migrations.LATEST_SCHEMA_VERSION):
        if version not in migrations.MIGRATIONS:
            monkeypatch.setitem(migrations.MIGRATIONS, version, advance(version + 1))
