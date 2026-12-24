"""docs/admin-api-errors.md and the OpenAPI document match the administration routes."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tessera_control import admin_api
from tessera_control.api import create_app
from tessera_control.store import initialize_state

ROOT = Path(__file__).resolve().parents[1]
DOC = (ROOT / "docs/admin-api-errors.md").read_text(encoding="utf-8")
STATUSES = {"400", "401", "403", "404", "409", "422"}


@pytest.fixture(scope="module")
def spec(tmp_path_factory):
    state = tmp_path_factory.mktemp("openapi") / "control"
    initialize_state(state)
    return create_app(state).openapi()


def operations(spec):
    return {
        f"{method.upper()} {path}": operation
        for path, item in spec["paths"].items()
        if path.startswith(("/admin/projects/", "/admin/provider-trust"))
        for method, operation in item.items()
    }


def section(title):
    return DOC.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def test_every_admin_route_declares_the_coded_error_bodies(spec):
    found = operations(spec)
    assert len(found) == 8
    schemas = spec["components"]["schemas"]
    for name, operation in found.items():
        assert STATUSES <= set(operation["responses"]), name
        for status in STATUSES:
            content = operation["responses"][status]["content"]["application/json"]
            model = content["schema"]["$ref"].rsplit("/", 1)[1]
            reload = (name, status) == ("POST /admin/provider-trust/reload", "409")
            assert model == ("ProviderTrustReloadRefusal" if reload else "AdminRefusal"), name
            assert set(schemas[model]["required"]) == {"detail", "code"}
            for field in ("detail", "code"):
                assert schemas[model]["properties"][field]["type"] == "string"


def test_success_schemas_are_kept(spec):
    found = operations(spec)
    prefix = "/admin/projects/{project_id}/records"
    for name, model in {
        f"GET {prefix}": "AdminWorkspace",
        f"POST {prefix}": "AdminRecord",
        f"POST {prefix}/{{ident}}/commands": "AdminRecord",
        f"GET {prefix}/{{ident}}/enrollment": "AdminRecord",
        f"GET {prefix}/{{ident}}/salad-setup": "SaladSetupView",
    }.items():
        schema = found[name]["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema["$ref"].endswith(f"/{model}")
    assert all("200" in operation["responses"] for operation in found.values())


def test_the_documented_routes_are_the_served_routes(spec):
    documented = re.findall(r"^\| `([A-Z]+ /admin/[^`]+)` \|", section("Routes covered"), re.M)
    assert len(documented) == len(set(documented))
    assert set(documented) == set(operations(spec))


def test_the_documented_codes_are_the_implemented_codes():
    rows = re.findall(r"^\| (\d{3}) \| `([a-z0-9_]+)` \|", section("Statuses and codes"), re.M)
    assert len(rows) == len(set(rows))
    assert {(int(status), code) for status, code in rows} == admin_api.documented_codes()
    assert {status for status, _ in rows} == STATUSES


def test_the_documented_credential_advice_matches_the_access_rules():
    """The behaviour itself is pinned by request in tests/test_admin_api_errors.py."""
    rows = {
        code: line
        for line in section("Statuses and codes").splitlines()
        for code in re.findall(r"^\| \d{3} \| `([a-z0-9_]+)` \|", line)
    }
    assert "a worker credential on a route that is not owner-only" in rows["unauthorized"]
    assert "a worker's" in rows["owner_route_denied"]
    assert "a worker credential included" in rows["automation_label_not_owner"]
    assert "Only the root owner reviews" in rows["independent_review_required"]
    assert "then have the root owner review it" in rows["independent_review_required"]


def test_every_mapped_message_is_still_raised_by_the_administration_code():
    """A reworded message would silently fall back to the generic code."""
    constants = set()
    for name in ("admin.py", "admin_api.py", "admin_secrets.py"):
        tree = ast.parse((ROOT / "src/tessera_control" / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                for argument in node.exc.args:
                    if isinstance(argument, ast.Constant):
                        constants.add(argument.value)
                    elif isinstance(argument, ast.Name) and hasattr(admin_api, argument.id):
                        constants.add(getattr(admin_api, argument.id))
    assert {message for _, message in admin_api.MESSAGE_CODES} <= constants


def test_the_page_is_safe_to_publish():
    hosts = set(re.findall(r"https?://([^/\s\"`)]+)", DOC))
    assert hosts == {"control.example"}
    assert set(re.findall(r"Bearer ([^\"`\s]+)", DOC)) == {"<token>"}
    assert not re.search(r"/(home|workspace|Users|root|tmp)/", DOC)
