"""Security and custody guides: the code facts they state, and false sentences that must stay gone.

Whole paragraphs are not pinned; a guide may be reworded freely.
"""

from pathlib import Path
from typing import get_args

import pytest
from provider_trust_fixture import install_trust

from tessera_agent.model_destinations import DEFAULT_PROVIDER, DESTINATIONS
from tessera_control.artifact_api import router as artifact_router
from tessera_control.cli import parser as control_parser
from tessera_control.concurrency_ceiling import (
    DEFAULT_PROJECT_CONCURRENCY_CEILING,
    HARD_PROJECT_CONCURRENCY_CAP,
    ConcurrencyCeilingError,
    concurrency_ceiling,
)
from tessera_control.provider_trust import builtin_policy, worker_admits_class
from tessera_control.route_access import ACCESS_ATTRIBUTE
from tessera_control.snapshot_releases import ReleaseSnapshot
from tessera_control.storage_retention_models import RetentionPolicy, scheduled_enabled

DOCS = Path(__file__).parents[1] / "docs"

FALSE_SENTENCES = {
    "input-delivery.md": (
        "Provider input tickets refuse `private_derived` releases",
        "private-derived bytes never reach a third-party provider",
        "Only a `local-cpu` grant without `egress` may use a `private_derived` release",
        "Salad receives no bytes",
    ),
    "artifact-quarantine.md": (
        "There is no raw artifact download or release endpoint yet",
        "one SQLite read snapshot",
    ),
    "workspace-adoption.md": (
        "Other classifications remain unimplemented",
        "an explicit public release",
    ),
    "provider-trust.md": ("Control caps project concurrency at 8",),
    "privacy.md": (
        "centralized deletion, retention scheduling",
        "No real OpenCode/provider integration is supported or claimed",
    ),
}


def guide(name: str) -> str:
    """The guide's text with line wrapping removed."""
    return " ".join((DOCS / name).read_text(encoding="utf-8").split())


@pytest.mark.parametrize(
    ("name", "sentence"), [(n, s) for n, found in FALSE_SENTENCES.items() for s in found]
)
def test_false_sentence_is_absent(name, sentence):
    assert sentence.lower() not in guide(name).lower()


def test_release_classifications():
    assert get_args(ReleaseSnapshot.model_fields["classification"].annotation) == (
        "public",
        "private_derived",
    )
    for name in ("input-delivery.md", "workspace-adoption.md", "execution-admission.md"):
        assert "`private_derived`" in guide(name), name


def test_private_derived_depends_on_provider_trust_not_on_a_public_release():
    assert builtin_policy().provider_for_worker("listed-worker") is None
    install_trust({"salad": (("public", "private_derived"), ["listed-worker"])})
    assert worker_admits_class("listed-worker", "private_derived")
    assert not worker_admits_class("unlisted-worker", "private_derived")
    assert worker_admits_class("unlisted-worker", "public")
    assert "(provider-trust.md)" in guide("input-delivery.md")


def test_released_artifact_routes_exist_are_owner_only_and_documented():
    base = "/artifact-manifests/{manifest_id}"
    routes = {
        (method, route.path): route
        for route in artifact_router.routes
        for method in getattr(route, "methods", ())
    }
    text = guide("artifact-quarantine.md")
    for method, path in (
        ("POST", f"{base}/custody-releases"),
        ("GET", f"{base}/released"),
        ("GET", f"{base}/artifacts/{{artifact_id}}/preview"),
        ("GET", f"{base}/artifacts/{{artifact_id}}/content"),
    ):
        assert getattr(routes[method, path], ACCESS_ATTRIBUTE)[method] == "owner"
        assert f"`{method} {path}`" in text


def test_project_concurrency_default_and_hard_cap():
    assert (DEFAULT_PROJECT_CONCURRENCY_CEILING, HARD_PROJECT_CONCURRENCY_CAP) == (8, 64)
    variable = "TESSERA_MAX_PROJECT_CONCURRENCY"
    assert concurrency_ceiling({}).value == 8
    assert concurrency_ceiling({variable: "64"}).value == 64
    for refused in ("0", "65"):
        with pytest.raises(ConcurrencyCeilingError):
            concurrency_ceiling({variable: refused})
    assert variable in guide("provider-trust.md")


def test_retention_is_schedulable_but_off_by_default():
    arguments = control_parser().parse_args(["retention", "scheduled", "--state-dir", "state"])
    assert arguments.action == "scheduled"
    policy = RetentionPolicy()
    assert not policy.auto_apply and not scheduled_enabled(policy)
    assert "`auto_apply`" in guide("privacy.md")


def test_anthropic_is_a_real_model_destination():
    assert DEFAULT_PROVIDER == "anthropic"
    assert DESTINATIONS["anthropic"].model_runtime_hosts == (("api.anthropic.com", 443),)
    assert "Anthropic Messages API" in guide("privacy.md")


def test_true_caveats_are_kept():
    assert "source-only developer alpha" in guide("privacy.md")
    assert "no Tessera-operated hosted service" in guide("privacy.md")
    assert "not a quarantine release" in guide("artifact-quarantine.md")
