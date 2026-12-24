"""Deterministic names for third-party tools.

``mcp_<connector_slug>_<tool_slug>``, at most 64 characters. A name that is too long, or that two
tools would share, is cut and ends in ``_`` plus six hex characters of
``sha256(connector_id, NUL, upstream_name)``. Every member of a colliding group gets the suffix,
so the result does not depend on the order the server lists its tools in.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .errors import InvalidName, NameCollision, NameConflictsSealedPolicy

NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,63}\Z")
MAX_NAME_LENGTH = 64
SUFFIX_HEX = 6
PREFIX = "mcp_"
STATUS_OK = "ok"
STATUS_SEALED = "name_conflicts_sealed_policy"


@dataclass(frozen=True)
class ToolName:
    upstream_name: str
    exposed_name: str
    status: str = STATUS_OK
    aliased: bool = False


@dataclass(frozen=True)
class NameMapping:
    """An immutable mapping, sorted by upstream name. Held tools are listed but not offered."""

    module_id: str
    tools: tuple[ToolName, ...]

    @property
    def exposed_to_upstream(self) -> Mapping[str, str]:
        return MappingProxyType(
            {item.exposed_name: item.upstream_name for item in self.tools if item.status == "ok"}
        )

    @property
    def held(self) -> tuple[ToolName, ...]:
        return tuple(item for item in self.tools if item.status != STATUS_OK)


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def connector_slug(value: str) -> str:
    slug = slugify(value)
    if not slug or len(slug) > MAX_NAME_LENGTH:
        raise InvalidName("the connector name has no usable slug")
    return slug


def module_id(connector: str) -> str:
    return f"mcp.{connector_slug(connector)}"


def is_sealed_name(name: str) -> bool:
    """Ask the platform's own predicate.

    Imported here, not at module level: ``agent_policy`` loads the agent runtime and its stores.
    """
    from tessera_agent.agent_policy import AgentPolicy, sealed_refusal

    policy = AgentPolicy(agent="mcp-name-check", project_id="mcp-name-check")
    return sealed_refusal(policy, name, {}) is not None


def _suffixed(base: str, connector_id: str, upstream_name: str) -> str:
    digest = hashlib.sha256(f"{connector_id}\0{upstream_name}".encode()).hexdigest()[:SUFFIX_HEX]
    stem = base[: MAX_NAME_LENGTH - SUFFIX_HEX - 1].rstrip("_")
    return f"{stem}_{digest}"


def _checked_alias(alias: str) -> str:
    if not isinstance(alias, str) or not NAME_PATTERN.match(alias) or not alias.startswith(PREFIX):
        raise InvalidName("an alias must match [a-z][a-z0-9_]{1,63} and start with mcp_")
    if is_sealed_name(alias):
        raise NameConflictsSealedPolicy("the alias itself conflicts with the sealed-tool policy")
    return alias


def map_tool_names(
    connector_id: str,
    connector: str,
    upstream_names: Iterable[str],
    *,
    aliases: Mapping[str, str] | None = None,
    pinned: Mapping[str, str] | None = None,
) -> NameMapping:
    """Name every upstream tool.

    ``aliases`` maps upstream names to names the owner chose. ``pinned`` maps upstream names to
    the exposed names of an approved snapshot; those never change, so a new tool that would
    collide with one gets the suffix instead.
    """
    names = sorted(upstream_names)
    aliases, pinned = dict(aliases or {}), dict(pinned or {})
    if not connector_id or "\0" in connector_id:
        raise InvalidName("a connector id is required")
    if not all(isinstance(name, str) and name for name in names) or len(set(names)) != len(names):
        raise InvalidName("upstream tool names must be non-empty and unique")
    if not set(aliases) <= set(names):
        raise InvalidName("an alias names a tool the server does not list")

    slug = connector_slug(connector)
    bases = {name: f"{PREFIX}{slug}_{slugify(name)}".rstrip("_") for name in names}
    fixed: dict[str, str] = {}
    for name in names:
        if name in aliases:
            fixed[name] = _checked_alias(aliases[name])
        elif name in pinned:
            if not isinstance(pinned[name], str) or not NAME_PATTERN.match(pinned[name]):
                raise InvalidName("a pinned name is not a valid tool name")
            fixed[name] = pinned[name]
    free = [name for name in names if name not in fixed]
    # A pinned name stays taken while its tool is missing, so it cannot come to mean another tool.
    taken = set(fixed.values()) | set(pinned.values())

    suffixed = {name for name in free if len(bases[name]) > MAX_NAME_LENGTH or not slugify(name)}
    while True:
        chosen = {
            name: _suffixed(bases[name], connector_id, name) if name in suffixed else bases[name]
            for name in free
        }
        counts = Counter(chosen.values())
        clashing = {name for name in free if counts[chosen[name]] > 1 or chosen[name] in taken}
        if clashing <= suffixed:
            break
        suffixed |= clashing  # grows every round, so this ends
    exposed = {**chosen, **fixed}
    if clashing or len(set(exposed.values())) != len(exposed):
        raise NameCollision("two tools would share one name; assign an explicit alias")

    tools = []
    for name in names:
        # The uncut base is checked too: truncation must not hide a word the policy seals.
        conflict = name not in aliases and (
            is_sealed_name(exposed[name]) or is_sealed_name(bases[name])
        )
        tools.append(
            ToolName(name, exposed[name], STATUS_SEALED if conflict else STATUS_OK, name in aliases)
        )
    return NameMapping(module_id(connector), tuple(tools))


__all__ = [
    "NAME_PATTERN",
    "NameMapping",
    "ToolName",
    "connector_slug",
    "is_sealed_name",
    "map_tool_names",
    "module_id",
    "slugify",
]
