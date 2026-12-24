"""Shape and validation of a catalog entry (§2.1 to §2.3, §4.1, §4.2).

The connector modules hold plain data; ``load_entry`` turns one into a ``CatalogEntry`` or raises
``CatalogError``. Nothing is defaulted: a missing, unknown or unexpected field is refused.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from ..mcp_effects import (
    CostClass,
    DataClassOut,
    EffectClass,
    classify_worst_case,
    parse_cost_class,
    parse_data_class_out,
    parse_effect_class,
)
from ..mcp_idempotency import IdempotencyMode, parse_idempotency_mode
from .naming import NamingError, exposed_names, slugify, valid_exposed_name

TRANSPORT = "streamable_http"
HTTPS_PORT = 443
MAX_EGRESS_HOSTS = 32
_KEY = re.compile(r"[a-z][a-z0-9-]{0,31}")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?=.{{1,253}}\Z){_LABEL}(?:\.{_LABEL})+")
_EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net")


class CatalogError(ValueError):
    """A catalog entry that must not be used."""


class AuthMode(StrEnum):
    NONE = "none"
    STATIC_TOKEN = "static_token"
    OAUTH_PKCE = "oauth_pkce"


@dataclass(frozen=True)
class ReconcileProbe:
    """How a read-only tool settles an uncertain write (§4.2).

    ``absent_when`` is what makes absence provable. Anything short of it is inconclusive, and the
    call parks for the owner instead of being sent again.
    """

    upstream_tool: str
    marker_field: str
    found_when: str
    absent_when: str


@dataclass(frozen=True)
class CatalogTool:
    """``effect_class`` is the worst of ``possible_effects``. ``catalog_floor`` is the lowest class
    an owner may set; it is below ``effect_class`` only for a generic tool, whose class may drop
    when the credential itself is limited (§4.1)."""

    upstream_name: str
    exposed_name: str
    alias: str | None
    summary: str
    possible_effects: tuple[EffectClass, ...]
    effect_class: EffectClass
    catalog_floor: EffectClass
    generic: bool
    idempotency_mode: IdempotencyMode
    data_class_out: DataClassOut
    cost_class: CostClass
    reconcile_probe: ReconcileProbe | None


@dataclass(frozen=True)
class OAuthMetadata:
    metadata_url: str
    authorization_url: str
    token_url: str
    revocation_url: str


@dataclass(frozen=True)
class CatalogEntry:
    catalog_key: str
    slug: str
    display_name: str
    transport: str
    endpoint_url: str
    egress_hosts: tuple[tuple[str, int], ...]
    auth_modes: tuple[AuthMode, ...]
    oauth: OAuthMetadata | None
    tools: tuple[CatalogTool, ...]

    @property
    def module_id(self) -> str:
        return f"mcp.{self.slug}"


_ENTRY_FIELDS = frozenset(CatalogEntry.__dataclass_fields__)
_OAUTH_FIELDS = frozenset(OAuthMetadata.__dataclass_fields__)
_PROBE_FIELDS = frozenset(ReconcileProbe.__dataclass_fields__)
_TOOL_FIELDS = frozenset(CatalogTool.__dataclass_fields__) - {"exposed_name", "effect_class"}


def _fields(raw: Any, expected: frozenset[str], what: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping) or set(raw) != expected:
        raise CatalogError(f"{what} does not have exactly the fields {sorted(expected)}")
    return raw


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{what} is not text")
    return value


def _items(value: Any, what: str) -> tuple[Any, ...]:
    if not isinstance(value, list | tuple) or not value:
        raise CatalogError(f"{what} is not a non-empty list")
    return tuple(value)


def _known(value: Any, what: str) -> Any:
    if value is None:
        raise CatalogError(f"{what} is unknown")
    return value


def check_host(host: Any) -> str:
    """A DNS name under a reserved example domain. Catalog files name no real host (§7.7)."""
    if not isinstance(host, str):
        raise CatalogError("a host is not text")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise CatalogError(f"{host!r} is an IP literal")
    if _HOST.fullmatch(host) is None:
        raise CatalogError(f"{host!r} is not a lower-case DNS name")
    if not host.endswith(".example") and not any(
        host == domain or host.endswith("." + domain) for domain in _EXAMPLE_DOMAINS
    ):
        raise CatalogError(f"{host!r} is not under a reserved example domain")
    return host


def check_url(url: Any) -> str:
    """The host of an HTTPS URL on port 443 with nothing but a path."""
    if not isinstance(url, str):
        raise CatalogError("a URL is not text")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise CatalogError(f"{url!r} is not a URL") from error
    if parts.scheme != "https":
        raise CatalogError(f"{url!r} is not https")
    if port not in (None, HTTPS_PORT):
        raise CatalogError(f"{url!r} is not on port 443")
    if "@" in parts.netloc or "?" in url or "#" in url or re.search(r"[\s\\]", url):
        raise CatalogError(f"{url!r} holds more than a host and a path")
    return check_host(parts.hostname)


def _egress(raw: Any) -> tuple[tuple[str, int], ...]:
    pairs = _items(raw, "egress_hosts")
    if len(pairs) > MAX_EGRESS_HOSTS:
        raise CatalogError("more than 32 egress hosts")
    for pair in pairs:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise CatalogError("an egress host is not a host and port")
        check_host(pair[0])
        if type(pair[1]) is not int or pair[1] != HTTPS_PORT:
            raise CatalogError("an egress port is not 443")
    if len(set(pairs)) != len(pairs):
        raise CatalogError("an egress host is listed twice")
    return pairs


def _probe(raw: Any) -> ReconcileProbe:
    fields = _fields(raw, _PROBE_FIELDS, "a reconcile probe")
    return ReconcileProbe(**{name: _text(value, name) for name, value in fields.items()})


def _tool(raw: Mapping[str, Any], exposed_name: str) -> CatalogTool:
    name = raw["upstream_name"]
    effects = tuple(
        _known(parse_effect_class(value), f"an effect class of {name}")
        for value in _items(raw["possible_effects"], f"possible_effects of {name}")
    )
    effect = classify_worst_case(effects)
    floor = _known(parse_effect_class(raw["catalog_floor"]), f"the catalog floor of {name}")
    if type(raw["generic"]) is not bool:
        raise CatalogError(f"whether {name} is generic is not recorded")
    if raw["generic"] and effect is not EffectClass.DESTRUCTIVE_OR_FINANCIAL:
        raise CatalogError(f"{name} is generic, so its worst case is destructive_or_financial")
    if floor > effect or (floor < effect and not raw["generic"]):
        raise CatalogError(f"the catalog floor of {name} does not match its effect class")
    mode = _known(
        parse_idempotency_mode(raw["idempotency_mode"]), f"the idempotency mode of {name}"
    )
    probe = None if raw["reconcile_probe"] is None else _probe(raw["reconcile_probe"])
    if (mode is IdempotencyMode.MARKER_RECONCILE) != (probe is not None):
        raise CatalogError(f"{name} needs a probe exactly when its mode is marker_reconcile")
    return CatalogTool(
        upstream_name=name,
        exposed_name=exposed_name,
        alias=raw["alias"],
        summary=_text(raw["summary"], f"the summary of {name}"),
        possible_effects=effects,
        effect_class=effect,
        catalog_floor=floor,
        generic=raw["generic"],
        idempotency_mode=mode,
        data_class_out=_known(
            parse_data_class_out(raw["data_class_out"]), f"the data class of {name}"
        ),
        cost_class=_known(parse_cost_class(raw["cost_class"]), f"the cost class of {name}"),
        reconcile_probe=probe,
    )


def _tools(raw: Any, key: str, slug: str) -> tuple[CatalogTool, ...]:
    rows = [_fields(item, _TOOL_FIELDS, "a tool") for item in _items(raw, "tools")]
    upstream = [_text(row["upstream_name"], "an upstream name") for row in rows]
    try:
        names = exposed_names(key, slug, upstream)
    except NamingError as error:
        raise CatalogError(str(error)) from error
    for row in rows:
        if row["alias"] is not None:
            if not valid_exposed_name(row["alias"]):
                raise CatalogError(f"the alias of {row['upstream_name']} is not usable")
            names[row["upstream_name"]] = row["alias"]
    if len(set(names.values())) != len(names):
        raise CatalogError("two tools have the same exposed name")
    tools = tuple(_tool(row, names[row["upstream_name"]]) for row in rows)
    effects = {tool.upstream_name: tool.effect_class for tool in tools}
    for tool in tools:
        probe = tool.reconcile_probe
        if probe and effects.get(probe.upstream_tool) is not EffectClass.READ_ONLY:
            raise CatalogError(f"the probe of {tool.upstream_name} is not a read-only tool")
    return tools


def load_entry(raw: Any) -> CatalogEntry:
    """One validated entry, or ``CatalogError``."""
    fields = _fields(raw, _ENTRY_FIELDS, "a catalog entry")
    key, slug = fields["catalog_key"], fields["slug"]
    if not isinstance(key, str) or _KEY.fullmatch(key) is None:
        raise CatalogError("the catalog key is not usable")
    if not isinstance(slug, str) or not re.search("[a-z0-9]", slug) or slugify(slug) != slug:
        raise CatalogError("the connector slug is not in its normal form")
    if fields["transport"] != TRANSPORT:
        raise CatalogError("the only transport is streamable_http")
    modes = _items(fields["auth_modes"], "auth_modes")
    if any(mode not in tuple(AuthMode) for mode in modes) or len(set(modes)) != len(modes):
        raise CatalogError("an authentication mode is unknown or repeated")
    egress = _egress(fields["egress_hosts"])
    reached = {check_url(fields["endpoint_url"])}
    oauth = None
    if (AuthMode.OAUTH_PKCE in modes) != (fields["oauth"] is not None):
        raise CatalogError("OAuth metadata is recorded exactly when oauth_pkce is offered")
    if fields["oauth"] is not None:
        oauth = OAuthMetadata(**_fields(fields["oauth"], _OAUTH_FIELDS, "OAuth metadata"))
        reached |= {check_url(getattr(oauth, name)) for name in _OAUTH_FIELDS}
    if reached != {host for host, _ in egress}:
        raise CatalogError("egress_hosts are not exactly the endpoint and OAuth hosts")
    return CatalogEntry(
        catalog_key=key,
        slug=slug,
        display_name=_text(fields["display_name"], "display_name"),
        transport=TRANSPORT,
        endpoint_url=fields["endpoint_url"],
        egress_hosts=egress,
        auth_modes=tuple(AuthMode(mode) for mode in modes),
        oauth=oauth,
        tools=_tools(fields["tools"], key, slug),
    )
