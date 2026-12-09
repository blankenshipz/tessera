"""Loading an untrusted module manifest: size caps, reserved ids, platform route shadowing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from tessera_control.api import create_app
from tessera_control.store import initialize_state
from tessera_control.tool_registry import load_module_manifest, platform_registry
from tessera_control.tool_registry_loader import (
    MAX_ENTRY_SCHEMA_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_MANIFEST_TOOLS,
    ManifestRefused,
    check_module_manifest,
)
from tessera_control.tool_registry_models import ManifestEntry

SAMPLE = Path(__file__).parent / "fixtures" / "module_tool_manifest_sample.json"


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    state = tmp_path_factory.mktemp("loading") / "state"
    initialize_state(state)
    return create_app(state)


@pytest.fixture
def registry(app):
    return platform_registry(app)


def _entry(**overrides):
    base = {
        "name": "mod_sample_read",
        "method": "GET",
        "path": "/mod-sample/{sample_id}",
        "permission": "read",
        "input_schema": {"type": "object"},
        "mutates": False,
        "idempotent": True,
        "idempotency_key_required": False,
        "refusal_codes": ["forbidden", "not_found"],
    }
    return {**base, **overrides}


def _doc(*tools, **overrides):
    return {
        "manifest_version": 2,
        "module": "example.research",
        "tools": list(tools) or [_entry()],
        **overrides,
    }


def _refused(source, registry=None):
    with pytest.raises(ManifestRefused) as caught:
        load_module_manifest(source, registry)
    return caught.value


def test_oversized_file_is_refused_without_a_full_read(tmp_path):
    path = tmp_path / "big.json"
    pad = "x" * (MAX_MANIFEST_BYTES + 10)
    path.write_text(json.dumps(_doc(_entry(description=pad))))
    error = _refused(path)
    assert error.code == "manifest_too_large"
    assert str(error) == error.detail


def test_oversized_mapping_is_refused():
    pad = "x" * (MAX_MANIFEST_BYTES + 10)
    assert _refused(_doc(_entry(description=pad))).code == "manifest_too_large"


def test_invalid_json_is_refused(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json")
    assert _refused(path).code == "manifest_invalid"


def test_too_many_entries_are_refused_before_validation():
    tools = [{"name": f"t{i}"} for i in range(MAX_MANIFEST_TOOLS + 1)]
    assert _refused(_doc(*tools)).code == "manifest_too_many_tools"


def test_one_huge_schema_is_refused():
    huge = {"type": "object", "description": "y" * (MAX_ENTRY_SCHEMA_BYTES + 10)}
    assert _refused(_doc(_entry(input_schema=huge))).code == "manifest_entry_too_large"


def test_a_manifest_must_name_its_module():
    document = _doc()
    del document["module"]
    assert _refused(document).code == "manifest_module_required"
    assert _refused(_doc(module=7)).code == "manifest_module_required"


@pytest.mark.parametrize("module", ["platform", "Platform.x", "platform.programs"])
def test_platform_module_ids_are_reserved(module):
    assert _refused(_doc(module=module)).code == "manifest_reserved_module"


def test_an_entry_cannot_claim_the_platform_module():
    assert _refused(_doc(_entry(module="platform"))).code == "manifest_reserved_module"


def test_an_entry_module_must_match_the_document():
    assert _refused(_doc(_entry(module="other.mod"))).code == "manifest_module_mismatch"


def test_approve_route_under_a_neutral_name_is_refused(registry):
    before = registry.names()
    path = "/campaigns/{campaign_id}/approve"
    assert registry.entries_at("POST", path)[0].permission == "owner"
    loop = _entry(
        name="mod_neutral_action",
        method="POST",
        path=path,
        permission="propose",
        loop_callable=True,
        mutates=True,
        idempotent=False,
        idempotency_key_required=True,
    )
    assert _refused(_doc(loop), registry).code == "manifest_approval_path"
    quiet = {**loop, "loop_callable": False}
    assert _refused(_doc(quiet), registry).code == "manifest_platform_route"
    assert registry.names() == before


def test_platform_route_through_an_alias_is_refused(registry):
    before = registry.names()
    entry = _entry(path="/mod-other", aliases=["/projects"], permission="propose")
    assert _refused(_doc(entry), registry).code == "manifest_platform_route"
    assert registry.names() == before


def test_equal_permission_at_a_platform_get_route_is_admitted(registry):
    entry = _entry(path="/projects", permission="read")
    document = load_module_manifest(_doc(entry), registry)
    assert document.module == "example.research"
    assert "mod_sample_read" in registry.names()


def test_approval_path_rule_applies_to_the_model():
    with pytest.raises(ValidationError):
        ManifestEntry.model_validate(
            _entry(
                name="mod_neutral",
                method="POST",
                path="/x/{id}/Approve",
                permission="propose",
                loop_callable=True,
                mutates=True,
                idempotent=False,
                idempotency_key_required=True,
            )
        )
    assert (
        _refused(
            _doc(_entry(path="/x/{id}/approve", permission="propose", loop_callable=True))
        ).code
        == "manifest_approval_path"
    )


def test_the_sample_fixture_still_loads(registry):
    document = load_module_manifest(SAMPLE, registry)
    assert document.module == "example.research"
    assert check_module_manifest(SAMPLE).module == "example.research"
    assert len(document.tools) == 11


def test_renamed_path_parameters_still_match_a_platform_route(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    registry = platform_registry(create_app(state))
    before = registry.names()
    document = {
        "manifest_version": 2,
        "module": "example.research",
        "tools": [
            {
                "name": "example_campaign_mark",
                "method": "POST",
                "path": "/campaigns/{cid}/approve/",
                "permission": "propose",
                "input_schema": {"type": "object"},
                "mutates": True,
                "idempotent": True,
                "idempotency_key_required": True,
                "refusal_codes": ["forbidden"],
            }
        ],
    }
    with pytest.raises(ManifestRefused) as refused:
        load_module_manifest(document, registry)
    assert refused.value.code == "manifest_platform_route"
    assert registry.names() == before
