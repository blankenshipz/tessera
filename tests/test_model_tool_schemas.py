"""The tool list an agent loop hands its model (ADR 0340): compact, deterministic and complete.
The manifest's ``input_schema`` (ADR 0339) stays authoritative; these tests check that the
model's copy is small, says the same thing and is what the loop actually sends. Synthetic, no
network, no model provider."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_loop_support import ALL_TOOLS, Harness, limits, read

from tessera_agent.agent_loop import FakeProvider, loop_tool_manifest
from tessera_agent.agent_supervisor import registry_from_manifest
from tessera_agent.model_tool_schemas import (
    NOTATION_LEGEND,
    NOTATION_THRESHOLD,
    model_tools,
    render_notation,
    strip_annotations,
)
from tessera_control.tool_registry_platform import LOOP_CALLABLE_TOOLS

ROOT = Path(__file__).resolve().parents[1]
COMMITTED = ROOT / "docs" / "agent-tools" / "platform-agent-manifest.json"
TEMPLATE = ROOT / "deploy" / "remote-agent-platform" / "agents" / "chem-researcher.json"
CAMPAIGN_TOOLS = ("tessera_submit_campaign", "tessera_validate_campaign_spec")
# The chem-researcher tool list was 95,876 bytes per model call with full inlined schemas
# (ADR 0339) and is about 44 KB compacted, 7 KB of it the memory, context, question and
# self-description tools; the bound leaves room for small additions only.
TOOL_LIST_BOUND = 46_000
TOOL_BOUND = 24_000


def _size(value) -> int:
    # The provider request's own serialization (``AnthropicMessagesReasoning``).
    return len(json.dumps(value, separators=(",", ":")).encode())


@pytest.fixture(scope="module")
def registry():
    return registry_from_manifest(json.loads(COMMITTED.read_text(encoding="utf-8")))


def _offered(registry, names) -> list[dict]:
    return model_tools(registry.spec(name).entry for name in sorted(names))


def _template_tools() -> list[str]:
    return list(json.loads(TEMPLATE.read_text(encoding="utf-8"))["tools"])


def _loop_names(registry) -> list[str]:
    names = []
    for name in sorted(LOOP_CALLABLE_TOOLS):
        try:
            registry.spec(name)
        except Exception:  # noqa: BLE001 - a module tool this host's copy does not list
            continue
        names.append(name)
    return names


# -- size ---------------------------------------------------------------------------------------


def test_the_chem_researcher_tool_list_stays_small(registry):
    tools = _offered(registry, _template_tools())
    assert len(tools) == len(set(_template_tools())) > 30
    assert _size(tools) < TOOL_LIST_BOUND, _size(tools)
    assert max(_size(tool) for tool in tools) < TOOL_BOUND
    by_name = {tool["name"]: tool for tool in tools}
    # The identical spec schema is described once; the second tool points at the first.
    assert NOTATION_LEGEND in by_name["tessera_submit_campaign"]["description"]
    validate = by_name["tessera_validate_campaign_spec"]["description"]
    assert NOTATION_LEGEND not in validate and "tessera_submit_campaign's arguments" in validate
    assert _size(by_name["tessera_validate_campaign_spec"]) < 1_000


def test_the_model_copy_is_deterministic_and_leaves_the_manifest_alone(registry):
    names = _template_tools()
    before = json.dumps(
        [registry.spec(n).entry.input_schema for n in sorted(names)], sort_keys=True
    )
    first, second = _offered(registry, names), _offered(registry, list(reversed(names)))
    assert json.dumps(first) == json.dumps(second)
    after = json.dumps([registry.spec(n).entry.input_schema for n in sorted(names)], sort_keys=True)
    assert before == after


def test_validate_alone_carries_its_own_notation(registry):
    (tool,) = _offered(registry, ["tessera_validate_campaign_spec"])
    assert NOTATION_LEGEND in tool["description"]


# -- the JSON Schema copy validates exactly as the full schema ---------------------------------


def _samples(schema: dict) -> list:
    properties = schema.get("properties") or {}
    required = list(schema.get("required") or [])
    filled = {}
    for name, sub in properties.items():
        kind = sub.get("type") if isinstance(sub, dict) else None
        filled[name] = {
            "string": "x",
            "integer": 1,
            "number": 1.5,
            "boolean": True,
            "array": [],
            "object": {},
        }.get(kind if isinstance(kind, str) else "", "x")
    minimal = {name: filled[name] for name in required if name in filled}
    out = [{}, [], "x", None, minimal, filled, {**filled, "unexpected_key": 1}]
    for name in properties:
        for bad in ("", -1, 10**12, None, [None], {"k": None}, "x" * 5000):
            out.append({**filled, name: bad})
    return out


def test_stripped_json_schemas_accept_and_refuse_as_the_full_schema(registry):
    jsonschema = pytest.importorskip("jsonschema")
    checked = 0
    for name in _loop_names(registry):
        full = dict(registry.spec(name).entry.input_schema)
        (tool,) = model_tools([registry.spec(name).entry])
        if NOTATION_LEGEND in tool["description"]:
            continue
        sent = tool["input_schema"]
        assert sent == strip_annotations(full), name
        jsonschema.Draft202012Validator.check_schema(sent)
        for sample in _samples(full):
            assert jsonschema.Draft202012Validator(full).is_valid(sample) == (
                jsonschema.Draft202012Validator(sent).is_valid(sample)
            ), (name, sample)
        checked += 1
    assert checked > 25


def test_stripping_keeps_instance_data_and_fields_called_title():
    schema = {
        "title": "T",
        "type": "object",
        "properties": {
            "title": {"title": "Title", "type": "string"},
            "meta": {"type": "object", "default": {"title": "kept"}},
            "kind": {"enum": [{"title": "kept"}]},
        },
        "required": ["title"],
    }
    assert strip_annotations(schema) == {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "meta": {"type": "object", "default": {"title": "kept"}},
            "kind": {"enum": [{"title": "kept"}]},
        },
        "required": ["title"],
    }


# -- the notation says everything the schema constrains ----------------------------------------


def test_notation_pins_its_syntax():
    schema = {
        "type": "object",
        "properties": {
            "a": {"type": "string", "minLength": 1, "maxLength": 5, "pattern": "^x$"},
            "b": {"anyOf": [{"type": "integer", "minimum": 0}, {"type": "null"}], "default": None},
            "c": {"type": "array", "items": {"$ref": "#/$defs/C"}, "maxItems": 3},
            "d": {"const": "USD", "type": "string", "description": "Only USD."},
            "e": {"type": "object", "additionalProperties": {"type": "number"}},
        },
        "required": ["a", "c"],
        "additionalProperties": False,
        "$defs": {
            "C": {
                "type": "object",
                "description": "One C.",
                "properties": {"k": {"enum": ["p", "q"], "type": "string"}},
                "required": ["k"],
                "additionalProperties": False,
            },
            "Unused": {"type": "boolean"},
        },
    }
    assert render_notation(schema).splitlines() == [
        'Arguments = {a: str{1,5} ~ "^x$", b?: (int>=0 | null) = null, c: [C]{,3}, '
        'd?: "USD" /* Only USD. */, e?: {[other key]: num}}',
        'C = {k: ("p" | "q")}  // One C.',
        "Unused = bool",
    ]


def test_an_unknown_keyword_keeps_the_json_schema():
    big = {
        "type": "object",
        "properties": {f"f{i}": {"type": "string", "maxLength": 10} for i in range(200)},
        "if": {"required": ["f0"]},
        "then": {"required": ["f1"]},
    }
    assert _size(big) > NOTATION_THRESHOLD
    entry = SimpleNamespace(name="t", side_effects="x", permission="read", input_schema=big)
    (tool,) = model_tools([entry])
    assert tool["input_schema"] == big and tool["description"] == "x"


def _nodes(node, path=""):
    if isinstance(node, dict):
        yield path, node
        for key, value in node.items():
            if key in ("default", "const", "enum", "required", "discriminator"):
                continue
            if key in ("properties", "patternProperties", "$defs"):
                for name, sub in value.items():
                    yield from _nodes(sub, f"{path}/{key}/{name}")
            else:
                yield from _nodes(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _nodes(value, f"{path}/{index}")


def _literal(value) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


def test_every_definition_field_and_constraint_appears_in_the_notation(registry):
    rendered = 0
    for name in _loop_names(registry):
        full = dict(registry.spec(name).entry.input_schema)
        (tool,) = model_tools([registry.spec(name).entry])
        if NOTATION_LEGEND not in tool["description"]:
            continue
        rendered += 1
        text = tool["description"].split(NOTATION_LEGEND + "\n", 1)[1]
        lines = {line.split(" = ", 1)[0]: line for line in text.splitlines()}
        assert set(lines) == {"Arguments", *full.get("$defs", {})}, name
        # The model's input_schema names the same top-level arguments and rules.
        outline = tool["input_schema"]
        assert set(outline["properties"]) == set(full["properties"]), name
        assert outline.get("required", []) == full.get("required", []), name
        assert outline.get("additionalProperties") == full.get("additionalProperties"), name
        for def_name, line in lines.items():
            body = full if def_name == "Arguments" else full["$defs"][def_name]
            for path, node in _nodes({k: v for k, v in body.items() if k != "$defs"}):
                where = (name, def_name, path)
                if "pattern" in node:
                    assert _literal(node["pattern"]) in line, where
                for key in (
                    "minLength",
                    "maxLength",
                    "minItems",
                    "maxItems",
                    "minimum",
                    "maximum",
                    "exclusiveMinimum",
                    "exclusiveMaximum",
                    "multipleOf",
                    "minProperties",
                    "maxProperties",
                ):
                    if key in node:
                        assert re.search(rf"[{{,=<>%]{re.escape(_literal(node[key]))}\b", line), (
                            where,
                            key,
                        )
                for value in node.get("enum", ()):
                    assert _literal(value) in line, where
                if "const" in node:
                    assert _literal(node["const"]) in line, where
                if "$ref" in node:
                    assert node["$ref"].rsplit("/", 1)[1] in line, where
                if "format" in node:
                    assert f"<{node['format']}>" in line, where
                if "uniqueItems" in node and node["uniqueItems"]:
                    assert " unique" in line, where
                if isinstance(node.get("discriminator"), dict):
                    assert f"by {node['discriminator']['propertyName']}" in line, where
                for field, sub in (node.get("properties") or {}).items():
                    mark = ":" if field in (node.get("required") or []) else "?:"
                    assert re.search(rf"[{{ ]{re.escape(field)}{re.escape(mark)} ", line), (
                        where,
                        field,
                    )
                    if isinstance(sub, dict) and "default" in sub:
                        assert f" = {_literal(sub['default'])}" in line, (where, field)
                for pattern in node.get("patternProperties") or {}:
                    assert f"[key ~ {_literal(pattern)}]" in line, where
                extra = node.get("additionalProperties")
                if node.get("type") == "object" and extra is not False:
                    assert "..." in line or "[other key]" in line, where
                if isinstance(node.get("description"), str) and node["description"].strip():
                    first = " ".join(node["description"].split())[:40]
                    assert first in line, where
    assert rendered >= 2, rendered


# -- the loop sends exactly this list, the same on every step ----------------------------------


class Recording(FakeProvider):
    def __init__(self, script):
        super().__init__(script)
        self.offered = []

    def step(self, messages, tools):
        self.offered.append(json.loads(json.dumps(tools)))
        return super().step(messages, tools)


def test_the_loop_offers_the_model_copy_on_every_step(tmp_path):
    h = Harness(tmp_path)
    provider = Recording([{"tool_calls": [read()]}, {"text": "done"}])
    out = h.loop(None, provider=provider).start(
        "run-tools", "Go.", allowlist=ALL_TOOLS, limits=limits()
    )
    assert out.state == "completed"
    names = [tool["name"] for tool in provider.offered[0]]
    assert names == sorted(names) and set(ALL_TOOLS) <= set(names)
    expected = model_tools(h.registry.spec(name).entry for name in names)
    assert provider.offered == [expected, expected]


def test_loop_local_schemas_are_sent_without_titles_only():
    for entry in loop_tool_manifest()["tools"]:
        spec = SimpleNamespace(
            name=entry["name"],
            side_effects=entry.get("side_effects"),
            permission=entry.get("permission", "read"),
            input_schema=entry["input_schema"],
        )
        (tool,) = model_tools([spec])
        assert tool["input_schema"] == strip_annotations(entry["input_schema"])
