"""Admission checks for an untrusted module tool manifest (ADR 0201).

``check_module_manifest`` bounds a manifest's size, requires it to name its own module,
refuses the reserved ``platform`` and ``mcp.`` module ids (and tool names that start with
``mcp_``) and refuses entries that would shadow a platform route under a weaker permission.
Every refusal is a ``ManifestRefused`` with a stable code.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .tool_registry_models import ManifestDocument, canonical_json_bytes
from .tool_registry_platform import route_permission

if TYPE_CHECKING:
    from .tool_registry import ToolRegistry

# A full module manifest is about 60 tools at roughly 6 KB each (the vendored sample is 11
# tools, ~69 KB on disk, largest entry schemas ~1.3 KB), so these admit it with wide margin.
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_MANIFEST_TOOLS = 512
MAX_ENTRY_SCHEMA_BYTES = 256 * 1024

_SCHEMA_FIELDS = ("input_schema", "output_schema", "mcp_input_schema")


class ManifestRefused(ValueError):
    """A module manifest was refused; ``code`` is stable, ``str(error)`` is the detail."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _reserved(module: str) -> bool:
    return module.lower().startswith("platform")


def _connector_module(module: str) -> bool:
    """Whether the id is one only ``mcp_broker_adapter`` gives, for an approved snapshot."""
    return module.lower() == "mcp" or module.lower().startswith("mcp.")


def _read(source: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(source, Mapping):
        try:
            size = len(canonical_json_bytes(source))
        except (TypeError, ValueError) as exc:
            raise ManifestRefused(
                "manifest_invalid", "The manifest is not valid JSON data."
            ) from exc
        if size > MAX_MANIFEST_BYTES:
            raise ManifestRefused("manifest_too_large", "The manifest exceeds the size limit.")
        return dict(source)
    path = Path(source)
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise ManifestRefused("manifest_too_large", "The manifest exceeds the size limit.")
        with path.open("rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise ManifestRefused("manifest_invalid", "The manifest file cannot be read.") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestRefused("manifest_too_large", "The manifest exceeds the size limit.")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ManifestRefused("manifest_invalid", "The manifest is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise ManifestRefused("manifest_invalid", "The manifest must be a JSON object.")
    return data


def _check_shape(data: dict[str, Any], *, connector: bool = False) -> list[Any]:
    module = data.get("module")
    if not isinstance(module, str) or not module.strip():
        raise ManifestRefused("manifest_module_required", "A module manifest must name its module.")
    if _reserved(module):
        raise ManifestRefused("manifest_reserved_module", "The platform module id is reserved.")
    if _connector_module(module) != connector:
        raise ManifestRefused(
            "manifest_reserved_module", "Module ids that start with mcp. are for MCP connectors."
        )
    tools = data.get("tools")
    if not isinstance(tools, list):
        raise ManifestRefused("manifest_invalid", "The manifest needs a tools list.")
    if len(tools) > MAX_MANIFEST_TOOLS:
        raise ManifestRefused(
            "manifest_too_many_tools", f"A manifest holds at most {MAX_MANIFEST_TOOLS} tools."
        )
    for tool in tools:
        if not isinstance(tool, dict):
            raise ManifestRefused("manifest_invalid", "Every tool entry must be an object.")
        if str(tool.get("name", "")).startswith("mcp_") != connector:
            raise ManifestRefused(
                "manifest_reserved_name", "Tool names that start with mcp_ are for MCP connectors."
            )
        own = tool.get("module")
        if own is not None:
            if not isinstance(own, str) or _reserved(own):
                raise ManifestRefused(
                    "manifest_reserved_module", "A tool entry cannot claim the platform module."
                )
            if own != module:
                # Simplest honest rule: one manifest, one module.
                raise ManifestRefused(
                    "manifest_module_mismatch", "A tool entry's module must match the manifest's."
                )
        try:
            size = len(canonical_json_bytes({k: tool.get(k) for k in _SCHEMA_FIELDS}))
        except (TypeError, ValueError) as exc:
            raise ManifestRefused(
                "manifest_invalid", "A tool entry is not valid JSON data."
            ) from exc
        if size > MAX_ENTRY_SCHEMA_BYTES:
            raise ManifestRefused(
                "manifest_entry_too_large", "A tool entry's schemas exceed the size limit."
            )
        texts = [str(tool.get("name", "")), str(tool.get("path", ""))]
        aliases = tool.get("aliases")
        if isinstance(aliases, list):
            texts.extend(str(alias) for alias in aliases)
        if (
            tool.get("loop_callable")
            and tool.get("permission") != "decide_delegated"
            and any("approve" in text.lower() for text in texts)
        ):
            raise ManifestRefused(
                "manifest_approval_path",
                "Only a decide_delegated entry may be loop-callable on an approval route.",
            )
    return tools


def _check_platform_routes(document: ManifestDocument, registry: ToolRegistry) -> None:
    for entry in document.tools:
        for path in (entry.path, *entry.aliases):
            platform = [
                other
                for other in registry.entries_at(entry.method, path)
                if other.module == "platform" or other.module.startswith("platform.")
            ]
            if platform:
                weaker = any(other.permission != entry.permission for other in platform)
            elif registry.serves(entry.method, path):
                weaker = route_permission(entry.method, path) != entry.permission
            else:
                continue
            if weaker:
                raise ManifestRefused(
                    "manifest_platform_route",
                    f"{entry.name} declares {entry.method} {path}, a platform route, "
                    "with a different permission.",
                )


def check_module_manifest(
    source: str | Path | Mapping[str, Any],
    registry: ToolRegistry | None = None,
    *,
    connector: bool = False,
) -> ManifestDocument:
    """``connector`` is set only by the generator of MCP connector manifests, whose module id and
    tool names nothing else may use."""
    data = _read(source)
    _check_shape(data, connector=connector)
    document = ManifestDocument.model_validate(data)
    if registry is not None:
        _check_platform_routes(document, registry)
    return document
