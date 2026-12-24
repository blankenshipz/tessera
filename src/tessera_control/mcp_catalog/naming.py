"""Exposed names of MCP tools (§2.5 of the MCP connector hub specification)."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Collection, Iterable

from ..mcp_grant_rules import EXPOSED_NAME
from ..mcp_idempotency import NAME_CONFLICTS_SEALED_POLICY

MAX_NAME = 64
PREFIX = "mcp_"
_PROFILE_NAME = re.compile(r"[a-z][a-z0-9_]{1,63}")
_OTHER = re.compile(r"[^a-z0-9]+")


class NamingError(ValueError):
    """A tool that cannot be given a usable, unique exposed name."""


def slugify(value: str) -> str:
    """Lower case, every other character ``_``, runs collapsed.

    Underscores at either end are dropped so that joining slugs never doubles one.
    """
    slug = _OTHER.sub("_", value.lower()).strip("_") if isinstance(value, str) else ""
    if not slug:
        raise NamingError(f"{value!r} has no letter or digit to name it by")
    return slug


def valid_exposed_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and _PROFILE_NAME.fullmatch(name) is not None
        and EXPOSED_NAME.fullmatch(name) is not None
    )


def _suffixed(base: str, connector_id: str, upstream_name: str) -> str:
    digest = hashlib.sha256(f"{connector_id}\0{upstream_name}".encode()).hexdigest()[:6]
    return f"{base[: MAX_NAME - 7]}_{digest}"


def exposed_names(
    connector_id: str,
    connector_slug: str,
    upstream_names: Iterable[str],
    *,
    taken: Collection[str] = (),
) -> dict[str, str]:
    """Upstream name to exposed name, for all tools of one connector.

    ``taken`` holds the names other tools already have; a recorded mapping is immutable, so the
    new name gives way. Every member of a collision gets the suffix, which keeps the result
    independent of the order the server lists its tools in.
    """
    upstream = list(upstream_names)
    if len(set(upstream)) != len(upstream):
        raise NamingError("the server lists a tool name twice")
    prefix = PREFIX + slugify(connector_slug) + "_"
    plain = {name: prefix + slugify(name) for name in upstream}
    count = Counter(plain.values())
    found = {
        name: _suffixed(base, connector_id, name)
        if len(base) > MAX_NAME or count[base] > 1 or base in taken
        else base
        for name, base in plain.items()
    }
    names = set(found.values())
    if len(names) != len(found) or not names.isdisjoint(taken):
        raise NamingError("two tools have the same exposed name even with a suffix")
    if not all(valid_exposed_name(name) for name in names):
        raise NamingError("an exposed name is not usable in a profile")
    return found


def sealed_policy_hold(exposed_name: str) -> str | None:
    """``name_conflicts_sealed_policy`` if the platform's sealed predicate refuses this name.

    A held tool is never renamed automatically: the owner records an alias. The import is local
    because the agent package itself imports ``tessera_control``.
    """
    from tessera_agent.agent_policy import AgentPolicy, sealed_refusal

    # The predicate needs a policy; without sealed scopes or arguments only the name matters.
    policy = AgentPolicy(agent="mcp-catalog", project_id="mcp-catalog")
    refused = sealed_refusal(policy, exposed_name, {}) is not None
    return NAME_CONFLICTS_SEALED_POLICY if refused else None
