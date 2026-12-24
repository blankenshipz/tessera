"""What a server declared when a human reviewed it, and how a later declaration differs.

Models see descriptions and schemas from an approved snapshot only. The full description is
hashed before it is cut to the review limit, so a change beyond the cut is still drift.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ._json import canonical_json, sha256_json, strict_loads
from .errors import (
    BrokerError,
    InvalidRequest,
    NameConflictsSealedPolicy,
    SnapshotInvalid,
    ToolNotPinned,
)
from .naming import (
    NAME_PATTERN,
    STATUS_OK,
    STATUS_SEALED,
    connector_slug,
    map_tool_names,
    module_id,
)
from .validation import is_supported_input_schema, run_check

SNAPSHOT_FORMAT = 1
MAX_TOOLS = 512
BUILD_TIMEOUT = 30.0  # seconds for a whole listing, with the start of the child process
MAX_DESCRIPTION_CHARS = 2048
MAX_UPSTREAM_NAME_LENGTH = 256
MAX_DIFFS = 100
MAX_DIFF_DEPTH = 64
STATUS_SCHEMA_UNSUPPORTED = "schema_unsupported"
_STATUSES = frozenset({STATUS_OK, STATUS_SEALED, STATUS_SCHEMA_UNSUPPORTED})
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _copy(value: Any) -> Any:
    return strict_loads(canonical_json(value))


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


# --- Snapshot ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class PinnedTool:
    """One tool as declared. Only a tool whose ``status`` is ``ok`` may be offered or called."""

    upstream_name: str
    exposed_name: str
    status: str
    aliased: bool
    description: str
    description_sha256: str
    description_truncated: bool
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    annotations: dict[str, Any] | None

    def declaration(self) -> dict[str, Any]:
        """The upstream declaration, with the full description represented by its hash."""
        return {
            "name": self.upstream_name,
            "description": self.description,
            "description_sha256": self.description_sha256,
            "inputSchema": self.input_schema,
            "outputSchema": self.output_schema,
            "annotations": self.annotations,
        }

    @property
    def tool_sha256(self) -> str:
        return sha256_json(self.declaration())

    def as_dict(self) -> dict[str, Any]:
        return _copy(
            {
                "upstream_name": self.upstream_name,
                "exposed_name": self.exposed_name,
                "status": self.status,
                "aliased": self.aliased,
                "description": self.description,
                "description_sha256": self.description_sha256,
                "description_truncated": self.description_truncated,
                "input_schema": self.input_schema,
                "output_schema": self.output_schema,
                "annotations": self.annotations,
                "tool_sha256": self.tool_sha256,
            }
        )


@dataclass(frozen=True)
class ConnectorSnapshot:
    """Everything a review approves. Treat the nested JSON values as read-only."""

    connector_id: str
    connector: str
    server_info: dict[str, Any]
    protocol_version: str
    oauth_metadata_digest: str | None
    tls_host_set: tuple[str, ...]
    upstream_catalog_sha256: str
    tools: tuple[PinnedTool, ...]

    @property
    def module_id(self) -> str:
        return module_id(self.connector)

    @property
    def exposed_to_upstream(self) -> Mapping[str, str]:
        """The names that may be offered. Held tools are left out."""
        return MappingProxyType(
            {tool.exposed_name: tool.upstream_name for tool in self.tools if tool.status == "ok"}
        )

    @property
    def held(self) -> tuple[PinnedTool, ...]:
        return tuple(tool for tool in self.tools if tool.status != STATUS_OK)

    def tool(self, exposed_name: str) -> PinnedTool:
        """The callable tool with this exposed name, or a refusal."""
        for tool in self.tools:
            if tool.exposed_name == exposed_name:
                if tool.status == STATUS_SEALED:
                    raise NameConflictsSealedPolicy(
                        "the tool is held until its owner assigns an alias"
                    )
                if tool.status != STATUS_OK:
                    raise ToolNotPinned("the tool is held: its input schema is not supported")
                return tool
        raise ToolNotPinned("the approved snapshot has no tool with this name")

    def _content(self) -> dict[str, Any]:
        return {
            "format": SNAPSHOT_FORMAT,
            "connector_id": self.connector_id,
            "connector": self.connector,
            "module_id": self.module_id,
            "server_info": self.server_info,
            "protocol_version": self.protocol_version,
            "oauth_metadata_digest": self.oauth_metadata_digest,
            "tls_host_set": list(self.tls_host_set),
            "upstream_catalog_sha256": self.upstream_catalog_sha256,
            "tools": [tool.as_dict() for tool in self.tools],
        }

    @property
    def snapshot_sha256(self) -> str:
        return sha256_json(self._content())

    def as_dict(self) -> dict[str, Any]:
        content = _copy(self._content())
        return {**content, "snapshot_sha256": sha256_json(content)}

    @classmethod
    def from_dict(cls, document: Any) -> ConnectorSnapshot:
        """Read a stored snapshot. Any altered, missing or extra field is refused."""
        try:
            document = _copy(document)
            snapshot = cls(
                connector_id=document["connector_id"],
                connector=document["connector"],
                server_info=document["server_info"],
                protocol_version=document["protocol_version"],
                oauth_metadata_digest=document["oauth_metadata_digest"],
                tls_host_set=tuple(document["tls_host_set"]),
                upstream_catalog_sha256=document["upstream_catalog_sha256"],
                tools=tuple(
                    PinnedTool(**{key: item[key] for key in item if key != "tool_sha256"})
                    for item in document["tools"]
                ),
            )
            snapshot._check()
            same = canonical_json(snapshot.as_dict()) == canonical_json(document)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise SnapshotInvalid("the stored snapshot is malformed") from None
        if not same:
            raise SnapshotInvalid("the stored snapshot does not match its own digests")
        return snapshot

    def _check(self) -> None:
        exposed = [tool.exposed_name for tool in self.tools]
        upstream = [tool.upstream_name for tool in self.tools]
        if not (
            isinstance(self.connector_id, str)
            and isinstance(self.server_info, dict)
            and isinstance(self.protocol_version, str)
            and (self.oauth_metadata_digest is None or _is_digest(self.oauth_metadata_digest))
            and _is_digest(self.upstream_catalog_sha256)
            and len(self.tools) <= MAX_TOOLS
            and len(set(exposed)) == len(exposed)
            and len(set(upstream)) == len(upstream)
            and all(NAME_PATTERN.match(name) for name in exposed)
            and all(
                tool.status in _STATUSES
                and isinstance(tool.upstream_name, str)
                and isinstance(tool.input_schema, dict)
                for tool in self.tools
            )
        ):
            raise ValueError("malformed snapshot")


def _optional_object(tool: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    value = tool.get(key)
    if value is not None and not isinstance(value, dict):
        raise SnapshotInvalid(f"a listed tool has a malformed {key}")
    return value


def _checked_declarations(tools: Iterable[Any]) -> list[dict[str, Any]]:
    """The reviewed fields of each listed tool, sorted by name. Other fields are ignored."""
    declared = []
    for tool in tools:
        if not isinstance(tool, dict):
            raise SnapshotInvalid("a listed tool is not an object")
        name, description = tool.get("name"), tool.get("description")
        if not isinstance(name, str) or not 1 <= len(name) <= MAX_UPSTREAM_NAME_LENGTH:
            raise SnapshotInvalid("a listed tool has no usable name")
        if description is not None and not isinstance(description, str):
            raise SnapshotInvalid("a listed tool has a malformed description")
        if not isinstance(tool.get("inputSchema"), dict):
            raise SnapshotInvalid("a listed tool has no input schema")
        declared.append(
            {
                "name": name,
                "description": description or "",
                "inputSchema": tool["inputSchema"],
                "outputSchema": _optional_object(tool, "outputSchema"),
                "annotations": _optional_object(tool, "annotations"),
            }
        )
        if len(declared) > MAX_TOOLS:
            raise SnapshotInvalid(f"the server lists more than {MAX_TOOLS} tools")
    if len({tool["name"] for tool in declared}) != len(declared):
        raise SnapshotInvalid("the server lists two tools with one name")
    try:
        return _copy(sorted(declared, key=lambda tool: tool["name"]))
    except (TypeError, ValueError, RecursionError):
        raise SnapshotInvalid("the tool list is not plain JSON") from None


def upstream_catalog_sha256(tools: Iterable[Mapping[str, Any]]) -> str:
    """The platform's own ``catalog_sha256`` over the full, uncut upstream declarations.

    Imported here, not at module level: the bridge module loads ``tessera_control``. Nothing in
    it opens a store or reads a credential when imported.
    """
    from tessera_agent.mcp_tool_bridge import ToolBridgeBlocked, catalog_sha256

    try:
        return catalog_sha256(
            [
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "input_schema": tool["inputSchema"],
                }
                for tool in tools
            ]
        )
    except ToolBridgeBlocked:
        raise SnapshotInvalid("the tool list is malformed") from None


def build_snapshot(
    *,
    connector_id: str,
    connector: str,
    server_info: Mapping[str, Any],
    protocol_version: str,
    tls_host_set: Iterable[str],
    tools: Iterable[Any],
    oauth_metadata_digest: str | None = None,
    aliases: Mapping[str, str] | None = None,
    pinned: ConnectorSnapshot | None = None,
) -> ConnectorSnapshot:
    """Build a snapshot from a handshake and a complete ``tools/list``.

    ``aliases`` maps upstream names to names the owner chose. ``pinned`` is the approved snapshot
    this one is compared with or succeeds; its names and aliases are kept.
    """
    if not isinstance(connector_id, str) or not connector_id:
        raise InvalidRequest("a connector id is required")
    if pinned is not None and pinned.connector_id != connector_id:
        raise InvalidRequest("the pinned snapshot belongs to another connector")
    if oauth_metadata_digest is not None and not _is_digest(oauth_metadata_digest):
        raise InvalidRequest("the OAuth metadata digest must be a lower-case SHA-256")
    declared = _checked_declarations(tools)
    listed = {tool["name"] for tool in declared}
    kept_names: dict[str, str] = {}
    kept_aliases: dict[str, str] = {}
    for old in pinned.tools if pinned is not None else ():
        kept_names[old.upstream_name] = old.exposed_name
        # An alias is passed as one again: it is what releases a name the sealed policy holds.
        if old.aliased and old.upstream_name in listed:
            kept_aliases[old.upstream_name] = old.exposed_name
    mapping = map_tool_names(
        connector_id,
        connector,
        listed,
        aliases={**kept_aliases, **(aliases or {})},
        pinned=kept_names,
    )
    names = {item.upstream_name: item for item in mapping.tools}
    pins = []
    for tool in declared:
        named, description = names[tool["name"]], tool["description"]
        status = named.status
        if status == STATUS_OK and not is_supported_input_schema(tool["inputSchema"]):
            status = STATUS_SCHEMA_UNSUPPORTED
        pins.append(
            PinnedTool(
                upstream_name=tool["name"],
                exposed_name=named.exposed_name,
                status=status,
                aliased=named.aliased,
                description=description[:MAX_DESCRIPTION_CHARS],
                description_sha256=hashlib.sha256(description.encode("utf-8")).hexdigest(),
                description_truncated=len(description) > MAX_DESCRIPTION_CHARS,
                input_schema=tool["inputSchema"],
                output_schema=tool["outputSchema"],
                annotations=tool["annotations"],
            )
        )
    return ConnectorSnapshot(
        connector_id=connector_id,
        connector=connector_slug(connector),
        server_info=_copy(dict(server_info)),
        protocol_version=protocol_version,
        oauth_metadata_digest=oauth_metadata_digest,
        tls_host_set=tuple(sorted(set(tls_host_set))),
        upstream_catalog_sha256=upstream_catalog_sha256(declared),
        tools=tuple(pins),
    )


async def build_snapshot_bounded(
    *,
    tls_host_set: Iterable[str],
    tools: Iterable[Any],
    aliases: Mapping[str, str] | None = None,
    pinned: ConnectorSnapshot | None = None,
    limit: float = BUILD_TIMEOUT,
    **fields: Any,
) -> ConnectorSnapshot:
    """``build_snapshot`` that cannot hold up the broker's other requests.

    A server wrote the schemas, and compiling one pattern can take very long. A thread cannot be
    stopped, so the whole build runs in a child process with one limit for the whole listing.
    """

    def encode() -> bytes:
        return canonical_json(
            {
                **fields,
                "tls_host_set": sorted(tls_host_set),
                "tools": list(tools),
                "aliases": None if aliases is None else dict(aliases),
                "pinned": None if pinned is None else pinned.as_dict(),
            }
        )

    # The threads only encode and decode JSON: their time is linear in the size.
    try:
        request = await asyncio.to_thread(encode)
    except (TypeError, ValueError, RecursionError):
        raise InvalidRequest("the snapshot request is not plain JSON") from None
    try:
        answer = await run_check("snapshot", request, limit=limit)
        if "snapshot" in answer:
            return await asyncio.to_thread(ConnectorSnapshot.from_dict, answer["snapshot"])
        error = answer["error"]
        kind = next(item for item in BrokerError.__subclasses__() if item.code == error["code"])
        refusal = kind(
            error["message"], request_sent=error["request_sent"], details=error["details"]
        )
    except TimeoutError:  # Before OSError, which is its base class.
        raise SnapshotInvalid("checking the server's tool list took too long") from None
    except OSError:
        raise SnapshotInvalid(
            "the process that checks the server's tool list could not be started"
        ) from None
    except (KeyError, StopIteration, TypeError, ValueError):
        raise SnapshotInvalid("the server's tool list could not be checked") from None
    raise refusal


# --- Drift -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldDiff:
    """One changed value. ``path`` is a JSON pointer without the leading slash."""

    path: str
    change: str  # added, removed or changed
    before: Any = None
    after: Any = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "change": self.change,
            "before": self.before,
            "after": self.after,
        }


@dataclass(frozen=True)
class ToolDrift:
    upstream_name: str
    exposed_name: str
    change: str  # changed or removed
    diffs: tuple[FieldDiff, ...] = ()
    diffs_truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "upstream_name": self.upstream_name,
            "exposed_name": self.exposed_name,
            "change": self.change,
            "diffs": [diff.as_dict() for diff in self.diffs],
            "diffs_truncated": self.diffs_truncated,
        }


@dataclass(frozen=True)
class DriftReport:
    """``connector_diffs`` quarantine the connector and ``tool_drift`` its tools. Added tools
    quarantine nothing: they are not offered until a human reviews them."""

    connector_diffs: tuple[FieldDiff, ...] = ()
    tool_drift: tuple[ToolDrift, ...] = ()
    added_tools: tuple[str, ...] = ()
    connector_changes: tuple[str, ...] = ()

    @property
    def quarantine_connector(self) -> bool:
        return bool(self.connector_changes)

    @property
    def quarantined_tools(self) -> tuple[str, ...]:
        """Exposed names of the tools to quarantine."""
        return tuple(item.exposed_name for item in self.tool_drift)

    @property
    def has_drift(self) -> bool:
        return bool(self.connector_changes or self.tool_drift or self.added_tools)

    def blocks(self, exposed_name: str) -> bool:
        return self.quarantine_connector or exposed_name in self.quarantined_tools

    def as_dict(self) -> dict[str, Any]:
        return {
            "has_drift": self.has_drift,
            "quarantine_connector": self.quarantine_connector,
            "connector_changes": list(self.connector_changes),
            "connector_diffs": [diff.as_dict() for diff in self.connector_diffs],
            "quarantined_tools": list(self.quarantined_tools),
            "tool_drift": [item.as_dict() for item in self.tool_drift],
            "added_tools": list(self.added_tools),
        }


def _same(before: Any, after: Any) -> bool:
    # Python says True == 1 and 1 == 1.0; their JSON differs.
    return canonical_json(before) == canonical_json(after)


def _diff(before: Any, after: Any, path: str, depth: int = 0) -> list[FieldDiff]:
    """Changed values, going into objects. A changed list, or a very deep object, is shown whole."""
    if _same(before, after):
        return []
    if not (isinstance(before, dict) and isinstance(after, dict)) or depth >= MAX_DIFF_DEPTH:
        return [FieldDiff(path, "changed", before, after)]
    diffs = []
    for key in sorted({*before, *after}):
        part = key.replace("~", "~0").replace("/", "~1")
        where = f"{path}/{part}" if path else part
        if key not in after:
            diffs.append(FieldDiff(where, "removed", before=before[key]))
        elif key not in before:
            diffs.append(FieldDiff(where, "added", after=after[key]))
        else:
            diffs += _diff(before[key], after[key], where, depth + 1)
    return diffs


def detect_drift(pinned: ConnectorSnapshot, live: ConnectorSnapshot) -> DriftReport:
    """Compare what a human approved with what the server declares now."""
    if pinned.connector_id != live.connector_id:
        raise InvalidRequest("the snapshots belong to different connectors")

    connector_diffs: list[FieldDiff] = []
    changes: list[str] = []
    for name, before, after in (
        ("server_info", pinned.server_info, live.server_info),
        ("protocol_version", pinned.protocol_version, live.protocol_version),
        ("oauth_metadata_digest", pinned.oauth_metadata_digest, live.oauth_metadata_digest),
        ("tls_host_set", sorted(pinned.tls_host_set), sorted(live.tls_host_set)),
    ):
        if not _same(before, after):
            changes.append(name)
            connector_diffs += _diff(before, after, name)

    live_tools = {tool.upstream_name: tool for tool in live.tools}
    drift = []
    for tool in pinned.tools:
        now = live_tools.pop(tool.upstream_name, None)
        if now is None:
            drift.append(ToolDrift(tool.upstream_name, tool.exposed_name, "removed"))
        elif now.tool_sha256 != tool.tool_sha256:
            diffs = _diff(tool.declaration(), now.declaration(), "")
            drift.append(
                ToolDrift(
                    tool.upstream_name,
                    tool.exposed_name,
                    "changed",
                    tuple(diffs[:MAX_DIFFS]),
                    len(diffs) > MAX_DIFFS,
                )
            )
    return DriftReport(
        connector_diffs=tuple(connector_diffs[:MAX_DIFFS]),
        tool_drift=tuple(drift),
        added_tools=tuple(sorted(live_tools)),
        connector_changes=tuple(changes),
    )


__all__ = [
    "MAX_DESCRIPTION_CHARS",
    "ConnectorSnapshot",
    "DriftReport",
    "FieldDiff",
    "PinnedTool",
    "ToolDrift",
    "build_snapshot",
    "build_snapshot_bounded",
    "detect_drift",
    "upstream_catalog_sha256",
]
