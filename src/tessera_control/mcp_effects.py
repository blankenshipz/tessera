"""Effect classes, involvement levels and lifecycle rules of MCP connectors.

Implements §2.6 and §4.1 (and the names of §3.1 and §4.3) of the MCP connector hub specification.
Pure values and functions over supplied records: no I/O, no database, no network. An unknown value
is never given a default: a parser returns ``None`` and every caller must refuse on it.

"MCP connector" is unrelated to the research-data ``Connector`` of ADR 0199 (ruling R1).
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Any, TypeVar

INVALID_RECORD = "invalid_record"
CONNECTOR_NOT_ACTIVE = "connector_not_active"
CONNECTOR_DEGRADED = "connector_degraded"
CONNECTOR_QUARANTINED = "connector_quarantined"
HUMAN_REQUIRED = "human_required"
BELOW_CATALOG_FLOOR = "below_catalog_floor"
STRUCTURAL_LIMIT_REQUIRED = "structural_limit_required"


class _Ordered(StrEnum):
    """A string enum ordered by definition, lowest first.

    Comparing with anything but the same enum raises: a plain ``str`` comparison would silently
    be alphabetical.
    """

    @property
    def rank(self) -> int:
        return list(type(self)).index(self)

    def _other_rank(self, other: object) -> int:
        if type(other) is not type(self):
            raise TypeError(f"{type(self).__name__} is only ordered against itself")
        return other.rank

    def __lt__(self, other: object) -> bool:
        return self.rank < self._other_rank(other)

    def __le__(self, other: object) -> bool:
        return self.rank <= self._other_rank(other)

    def __gt__(self, other: object) -> bool:
        return self.rank > self._other_rank(other)

    def __ge__(self, other: object) -> bool:
        return self.rank >= self._other_rank(other)


class EffectClass(_Ordered):
    """What a tool may do outside Tessera, least consequential first (§4.1)."""

    READ_ONLY = "read_only"
    WRITE_IDEMPOTENT = "write_idempotent"
    WRITE_EXTERNAL = "write_external"
    DESTRUCTIVE_OR_FINANCIAL = "destructive_or_financial"


class InvolvementLevel(_Ordered):
    """How much a person is involved, most restrictive first (§4.3).

    Only the names exist. The mapping to numbered levels is an open decision (§7.8), so a number
    does not parse.
    """

    HANDS_ON = "hands_on"
    ESCALATION = "escalation"
    AUTONOMOUS = "autonomous"


class Outcome(_Ordered):
    """The answer to one call, least permissive first."""

    REFUSE = "refuse"
    REQUIRE_APPROVAL = "require_approval"
    ALLOW = "allow"


class ApproverKind(StrEnum):
    """Who must approve: an owner, or the person whose connection is used (§3.4)."""

    OWNER = "owner"
    DELEGATOR = "delegator"


class PrincipalKind(StrEnum):
    """Whose permissions a connection carries (§3.1)."""

    SERVICE_ACCOUNT = "service_account"
    USER_DELEGATED = "user_delegated"


class ConnectorKind(StrEnum):
    CATALOG = "catalog"
    CUSTOM = "custom"


class ConnectionState(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    REAUTH_REQUIRED = "reauth_required"
    REVOKED = "revoked"


class ConnectorState(StrEnum):
    DRAFT = "draft"
    ADMITTED = "admitted"
    ACTIVE = "active"
    DEGRADED = "degraded"
    QUARANTINED = "quarantined"
    REVOKED = "revoked"

    @classmethod
    def _missing_(cls, value: object) -> ConnectorState | None:
        # The database calls the one step between draft and active ``pending_admission``. Neither
        # name lets a call through.
        return cls.ADMITTED if value == "pending_admission" else None


class CostClass(StrEnum):
    FREE = "free"
    METERED_PROVIDER = "metered_provider"


class DataClassOut(StrEnum):
    """Data classes an MCP result may carry. The registry's ``sealed`` and ``mixed`` are left out
    on purpose: no MCP tool may declare them, so they do not parse and the call is refused."""

    PUBLIC = "public"
    PRIVATE_DERIVED = "private_derived"
    PRIVATE = "private"


# §4.3: no level, grant or delegation automates these. Same shape as
# ``unattended_authority.ALWAYS_HUMAN``, which the wiring stream extends with them.
ALWAYS_HUMAN_ADDITIONS = (
    (
        "connector_change",
        "Registering, modifying, admitting or un-revoking an MCP connector.",
    ),
    ("connection_credential_change", "Creating, re-authorising or rotating a connection."),
    (
        "connector_grant_change",
        "Any grant, including granting a personal OAuth connection to an agent.",
    ),
    ("schema_drift_review", "Approving changed or new tools."),
    ("tool_policy_loosening", "Lowering an effect class or an approval requirement."),
    ("outcome_unknown_resolution", "Resolving an uncertain external write."),
)

_E = TypeVar("_E", bound=StrEnum)


def _parse(kind: type[_E], value: Any) -> _E | None:
    if not isinstance(value, str):
        return None
    try:
        return kind(value)
    except ValueError:
        return None


def parse_effect_class(value: Any) -> EffectClass | None:
    return _parse(EffectClass, value)


def parse_involvement(value: Any) -> InvolvementLevel | None:
    return _parse(InvolvementLevel, value)


def parse_principal_kind(value: Any) -> PrincipalKind | None:
    return _parse(PrincipalKind, value)


def parse_connector_kind(value: Any) -> ConnectorKind | None:
    return _parse(ConnectorKind, value)


def parse_connector_state(value: Any) -> ConnectorState | None:
    return _parse(ConnectorState, value)


def parse_connection_state(value: Any) -> ConnectionState | None:
    return _parse(ConnectionState, value)


def parse_cost_class(value: Any) -> CostClass | None:
    return _parse(CostClass, value)


def parse_data_class_out(value: Any) -> DataClassOut | None:
    return _parse(DataClassOut, value)


def lowest_effect_class(values: Iterable[Any]) -> EffectClass | None:
    """The lowest ceiling supplied; ``None`` (refuse) if any is unknown or none is supplied."""
    parsed = [parse_effect_class(value) for value in values]
    return None if not parsed or None in parsed else min(parsed)


def effective_involvement(values: Iterable[Any]) -> InvolvementLevel | None:
    """The most restrictive level supplied; ``None`` (refuse) if any is unknown or none is."""
    parsed = [parse_involvement(value) for value in values]
    return None if not parsed or None in parsed else min(parsed)


def classify_worst_case(possible: Iterable[Any]) -> EffectClass:
    """The class of a tool that can do several things: the worst of them (§4.1).

    A generic tool is classified by what it can do, never by what one call asks for. Unknown or
    absent effects are the worst case, which is also the default of a custom connector (§2.1).
    """
    parsed = [parse_effect_class(value) for value in possible]
    if not parsed or None in parsed:
        return EffectClass.DESTRUCTIVE_OR_FINANCIAL
    return max(parsed)


def effect_class_change_refusal(
    current: Any,
    proposed: Any,
    *,
    connector_kind: Any,
    catalog_floor: Any,
    actor_kind: Any,
    generic_tool: bool,
    structural_effect_limit: Any,
) -> str | None:
    """Why this change of a tool's effect class is refused, or ``None`` (§4.1).

    A person raises a class freely and is the only one who may lower it. No change, not even a
    raise of a damaged record, may end below the catalog floor. A custom connector has no floor
    (``catalog_floor`` must be ``None``). Lowering a generic tool needs a credential
    whose ``structural_effect_limit`` is at or below the proposed class: parsing statements is no
    limit, and neither is ``None`` or an unreadable value.

    The policy serves every connection of its connector, so this only checks that the change is
    justified for the connection it is made for. The decision on each call applies each
    connection's own limit (``mcp_grant_rules``).
    """
    old, new = parse_effect_class(current), parse_effect_class(proposed)
    kind, floor = parse_connector_kind(connector_kind), parse_effect_class(catalog_floor)
    if old is None or new is None or kind is None:
        return INVALID_RECORD
    if floor is None and (kind is ConnectorKind.CATALOG or catalog_floor is not None):
        return INVALID_RECORD
    if floor is not None and kind is ConnectorKind.CUSTOM:
        return INVALID_RECORD
    if actor_kind != "human":
        return HUMAN_REQUIRED
    if floor is not None and new < floor:
        return BELOW_CATALOG_FLOOR
    if new >= old:
        return None
    if generic_tool is not False:
        limit = parse_effect_class(structural_effect_limit)
        if limit is None or new < limit:
            return STRUCTURAL_LIMIT_REQUIRED
    return None


def connector_state_refusal(state: Any, effect: Any) -> str | None:
    """Why a connector in this state refuses a call of this effect class, or ``None`` (§2.6)."""
    parsed, effect_class = parse_connector_state(state), parse_effect_class(effect)
    if parsed is None or effect_class is None:
        return INVALID_RECORD
    if parsed is ConnectorState.ACTIVE:
        return None
    if parsed is ConnectorState.DEGRADED:
        return None if effect_class is EffectClass.READ_ONLY else CONNECTOR_DEGRADED
    if parsed is ConnectorState.QUARANTINED:
        return CONNECTOR_QUARANTINED
    return CONNECTOR_NOT_ACTIVE
