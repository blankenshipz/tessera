"""The records of the MCP connector hub: tenant-checked storage for the nine schema 106 tables.

The store records decisions and calls; it makes none. It holds no secret, opens no connection to
a third party and is not evidence that anything ran, except for a completed ledger row. The rules
themselves are in ``mcp_effects``, ``mcp_grant_rules``, ``mcp_taint_rules`` and
``mcp_idempotency``.

* **Tenant.** Every read and write is limited to the organization of the live credential, and
  project records to a project it may use. Another tenant's record does not exist (``NotFound``).
* **Who.** Connectors, snapshot reviews and policies change only by the root owner; connections,
  grants and approvals only by a person. An agent needs the ``mcp_tools`` scope, and
  only records its own calls and asks for approval.
* **One transaction.** State, event and idempotency record are written together.
* **A call** is written as ``intent`` before it is sent. In that same transaction its grant,
  daily quota, connection, connector, tool pin and approval are checked again, and the approval is
  used up. ``replayed`` is true when the call was already recorded: it must not be sent again.
* **Expiry** is read from the clock. A lapsed approval or sign-in is refused at once, and
  ``expire_lapsed`` records it when approvals or connections are next listed.

A refusal is a ``McpRefused`` with a stable ``code``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import sqlite3
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, StringConstraints, ValidationError

from .approval_trust import decision_provenance, require_decision_actor
from .external_agents import ExternalAgentStore, enforce_seat_rules
from .mcp_catalog import CatalogTool, get_entry, sealed_policy_hold, slugify, valid_exposed_name
from .mcp_effects import (
    CONNECTOR_QUARANTINED,
    HUMAN_REQUIRED,
    INVALID_RECORD,
    ApproverKind,
    ConnectorKind,
    EffectClass,
    Outcome,
    PrincipalKind,
    connector_state_refusal,
    effect_class_change_refusal,
)
from .mcp_grant_rules import (
    APPROVAL_REQUIRED,
    CONNECTION_NOT_ACTIVE,
    DELEGATOR_ACCESS_LOST,
    DELEGATOR_MISMATCH,
    EFFECT_ABOVE_CEILING,
    GRANT_EXPIRED,
    GRANT_INVALID,
    GRANT_QUOTA_EXCEEDED,
    GRANT_REVOKED,
    MCP_SCOPE,
    OWNER_ONLY,
    TOOL_NOT_ALLOWED,
    UNATTENDED_NOT_GRANTED,
    USER_DELEGATED_UNAVAILABLE,
    Decider,
    Decision,
    Grant,
    approval_refusal,
    grant_terms_problem,
)
from .mcp_idempotency import (
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    IDEMPOTENCY_KEY_REUSED,
    INVALID_TRANSITION,
    NAME_CONFLICTS_SEALED_POLICY,
    REFUSAL_CODES,
    IdempotencyMode,
)
from .mcp_taint_rules import (
    IDENTIFIER,
    inherit_labels,
    normalize_labels,
    result_labels,
    taint_approval_rules,
)
from .models import NonBlank200, StrictRequest, StrictRevision
from .store import (
    Conflict,
    Forbidden,
    NotFound,
    StoreError,
    _connect,
    _parse_utc,
    bounded_lock_wait,
    canonical_digest,
)

LOGGER = logging.getLogger(__name__)

# Codes of the records themselves. A call's refusals use the codes of ``mcp_idempotency``.
REVISION_CONFLICT = "mcp_revision_conflict"
DIGEST_MISMATCH = "mcp_digest_mismatch"
STATE_CONFLICT = "mcp_state_conflict"
NAME_TAKEN = "mcp_name_taken"
LOOSENING_UNCONFIRMED = "tool_policy_loosening"
APPROVAL_ALREADY_USED = "approval_already_used"
APPROVAL_MISMATCH = "approval_mismatch"
OAUTH_FLOW_INVALID = "oauth_flow_invalid"
ACCOUNT_MISMATCH = "external_account_mismatch"

OAUTH_FLOW_LIFETIME = timedelta(minutes=10)
MAX_APPROVAL_LIFETIME = timedelta(days=7)
# How long a listing may wait for a lock to record what lapsed before it goes on without.
LAPSED_LOCK_WAIT_SECONDS = 0.25
MAX_PAGE = 200
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
MAX_PREVIEW_BYTES = 16 * 1024
MAX_RESULT_BYTES = 64 * 1024
DRIFT_REASON = "schema_drift"
UPSTREAM_REVOCATION = ("not_attempted", "succeeded", "failed")

# What an operator or a health check may change. Admission, review and revocation are separate.
_CONNECTOR_MOVES = {
    ("draft", "pending_admission"),
    ("active", "degraded"),
    ("degraded", "active"),
    ("active", "quarantined"),
    ("degraded", "quarantined"),
    ("quarantined", "active"),
}
_CONNECTION_MOVES = {("active", "reauth_required"), ("reauth_required", "active")}


class McpRefused(Conflict):
    """A refusal with a stable code: nothing was changed."""

    coded_refusal = True  # the API adds ``code`` to the 409 body

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code


# -- requests ---------------------------------------------------------------------------------

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Ident = Annotated[str, StringConstraints(pattern=f"^{IDENTIFIER.pattern}$")]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Url = Annotated[str, StringConstraints(min_length=1, max_length=2048)]
Names = Annotated[list[NonBlank200], Field(max_length=512)]
Scopes = Annotated[list[NonBlank200], Field(max_length=100)]
Count = Annotated[int, Field(strict=True, ge=0, le=2**53)]
Flag = Annotated[bool, Field(strict=True)]
AuthModeName = Literal["none", "static_token", "oauth_pkce"]
Effect = Literal["read_only", "write_idempotent", "write_external", "destructive_or_financial"]
Kind = Literal["service_account", "user_delegated"]


class OAuthEndpoints(StrictRequest):
    metadata_url: Url
    authorization_url: Url
    token_url: Url
    revocation_url: Url


class CreateConnector(StrictRequest):
    """A catalog connector names its entry, which fixes the rest. A custom one gives it all."""

    kind: Literal["catalog", "custom"]
    auth_mode: AuthModeName
    catalog_key: NonBlank200 | None = None
    slug: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    display_name: NonBlank200 | None = None
    endpoint_url: Url | None = None
    egress_hosts: Annotated[list[NonBlank200], Field(min_length=1, max_length=32)] | None = None
    oauth_metadata: OAuthEndpoints | None = None


# An omitted field stays as it is.
class UpdateConnector(StrictRequest):
    expected_row_version: StrictRevision
    auth_mode: AuthModeName = None
    display_name: NonBlank200 = None
    endpoint_url: Url = None
    egress_hosts: Annotated[list[NonBlank200], Field(min_length=1, max_length=32)] = None
    oauth_metadata: OAuthEndpoints | None = None


class AdmitConnector(StrictRequest):
    expected_row_version: StrictRevision
    admission_digest: Digest


class MoveConnector(StrictRequest):
    state: Literal["pending_admission", "active", "degraded", "quarantined"]
    reason: Reason
    expected_row_version: StrictRevision | None = None


class Revoke(StrictRequest):
    """``upstream_revocation`` is what the caller observed when it asked the provider to revoke
    the token. The store does not contact the provider."""

    reason: Reason
    upstream_revocation: Literal["not_attempted", "succeeded", "failed"] = "not_attempted"


class RevokeConnector(Revoke):
    expected_row_version: StrictRevision | None = None


class RevokeOnly(StrictRequest):
    reason: Reason


class Handshake(StrictRequest):
    """The result of a real handshake. ``error_code`` is set exactly when it failed."""

    ok: Flag
    protocol_version: NonBlank200 | None = None
    error_code: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")] | None = None
    # When the session began. Given, the session is also kept as an event for reconciliation.
    started_at: NonBlank200 | None = None


class ReviewSnapshot(StrictRequest):
    decision: Literal["approve", "reject"]
    expected_catalog_sha256: Digest
    reason: Reason | None = None


class SetToolPolicy(StrictRequest):
    """An omitted field keeps the recorded value, or for a new policy takes the default."""

    snapshot_id: Ident
    upstream_name: Annotated[str, Field(min_length=1, max_length=256)]
    alias: Annotated[str, Field(min_length=1, max_length=64)] = None
    effect_class: Effect = None
    idempotency_mode: Literal["native", "marker_reconcile", "none"] = None
    approval_rule: Literal["default", "owner_relaxed"] = None
    data_class_out: Literal["public", "private_derived", "private"] = None
    cost_class: Literal["free", "metered_provider"] = None
    enabled: Flag = None
    confirm_loosening: Flag = False


class ToolPolicyChange(StrictRequest):
    upstream_name: Annotated[str, Field(min_length=1, max_length=256)]
    effect_class: Effect
    approval_rule: Literal["default", "owner_relaxed"]


class SetToolPolicies(StrictRequest):
    """Changes of several tools of the approved snapshot, all of them or none."""

    expected_row_version: StrictRevision
    tools: Annotated[list[ToolPolicyChange], Field(min_length=1, max_length=200)]
    confirm_loosening: Flag = False


class SecretMetadata(StrictRequest):
    """Which sealed secret a connection uses. Never the secret."""

    secret_version: StrictRevision
    kek_id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
    secret_blob_sha256: Digest
    secret_expires_at: NonBlank200 | None = None


class CreateConnection(StrictRequest):
    connector_id: Ident
    principal_kind: Kind
    external_account_label: NonBlank200
    external_account_hash: Digest | None = None
    granted_scopes: Scopes = Field(default_factory=list)
    secret: SecretMetadata | None = None


class ConfirmConnection(StrictRequest):
    expected_account_label: NonBlank200


class MoveConnection(StrictRequest):
    state: Literal["active", "reauth_required"]
    reason: Reason


class CreateGrant(StrictRequest):
    agent_principal_id: Ident
    connection_id: Ident
    tool_names: Annotated[Names, Field(min_length=1)] | None = None
    tool_class: Effect | None = None
    max_effect_class: Effect
    allow_unattended: Flag = False
    max_calls_per_day: Count
    expires_at: NonBlank200


class StartOAuthFlow(StrictRequest):
    """``connection_id`` signs in again to an existing connection; ``principal_kind`` makes a new
    pending one."""

    connector_id: Ident
    code_challenge: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]
    redirect_uri: Url
    requested_scopes: Scopes
    connection_id: Ident | None = None
    principal_kind: Kind | None = None


class OAuthExchange(StrictRequest):
    external_account_label: NonBlank200
    external_account_hash: Digest
    granted_scopes: Scopes
    secret: SecretMetadata


class RequestCallApproval(StrictRequest):
    """``args_preview`` is shown to the approver: the caller removes secrets from it first."""

    run_id: Ident
    grant_id: Ident
    exposed_name: NonBlank200
    args_sha256: Digest
    args_preview: dict[str, Any]
    effect_class: Effect
    taint_labels: Names = Field(default_factory=list)
    run_root_id: Ident
    expires_at: NonBlank200
    owner_decision_request_id: Ident | None = None


class DecideCallApproval(StrictRequest):
    decision: Literal["approve", "deny"]
    expected_args_sha256: Digest
    reason: Reason | None = None


class CallIntent(StrictRequest):
    """``effect_class`` is the class the call was evaluated at. ``taint_labels`` are labels the
    run inherits; the ones recorded for its root always count as well."""

    run_id: Ident
    run_root_id: Ident
    grant_id: Ident
    exposed_name: NonBlank200
    args_sha256: Digest
    effect_class: Effect
    snapshot_id: Ident
    tool_sha256: Digest
    on_behalf_of_principal_id: Ident | None = None
    taint_labels: Names = Field(default_factory=list)
    approval_id: Ident | None = None


class CompleteCall(StrictRequest):
    outcome: Literal["succeeded", "failed_definite", "outcome_unknown", "refused"]
    refusal_code: NonBlank200 | None = None
    result: Any = None
    egress_host: NonBlank200 | None = None
    request_bytes: Count | None = None
    response_bytes: Count | None = None


class RefusedCall(StrictRequest):
    run_id: Ident
    run_root_id: Ident
    exposed_name: NonBlank200
    refusal_code: NonBlank200
    args_sha256: Digest | None = None
    grant_id: Ident | None = None
    effect_class: Effect | None = None
    on_behalf_of_principal_id: Ident | None = None


# -- helpers ----------------------------------------------------------------------------------


def _stamp(value: datetime) -> str:
    """UTC with microseconds always written, so that stored times compare as text."""
    text = value.astimezone(UTC).isoformat(timespec="microseconds")
    return text.replace("+00:00", "Z")


def _now() -> str:
    return _stamp(datetime.now(UTC))


def _instant(value: str, what: str) -> str:
    try:
        return _stamp(_parse_utc(value))
    except (ValueError, OverflowError):
        raise StoreError(f"Invalid request: {what} must be a time with an offset.") from None


def _json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise StoreError("Invalid request: a value is not plain JSON.") from None


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _given(model: type[StrictRequest], payload: Any) -> dict[str, Any]:
    """The validated request with its defaults, less the ``None`` of a field that has none."""
    if not isinstance(payload, model):
        try:
            payload = model.model_validate(payload)
        except ValidationError as error:
            where = ".".join(str(part) for part in error.errors()[0]["loc"])
            raise StoreError(f"Invalid request: {where or 'body'}.") from None
    return payload.model_dump(mode="json")


_FLAGS = ("enabled", "quarantined", "allow_unattended")
_WITHHELD = frozenset({"org_id", "state_sha256"})


def _view(row: Mapping[str, Any], *, without: tuple[str, ...] = ()) -> dict[str, Any]:
    """A row as it is returned: JSON columns read, flags as booleans, no tenant id."""
    result = {}
    for name, value in dict(row).items():
        if name in _WITHHELD or name in without:
            continue
        if name.endswith("_json"):
            result[name.removesuffix("_json")] = None if value is None else json.loads(value)
        else:
            result[name] = bool(value) if name in _FLAGS else value
    return result


def _insert(connection: sqlite3.Connection, table: str, row: Mapping[str, Any]) -> None:
    connection.execute(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(':' + c for c in row)})",
        dict(row),
    )


def _update(
    connection: sqlite3.Connection, table: str, column: str, ident: str, **changes: Any
) -> None:
    sets = ", ".join(f"{name}=:{name}" for name in changes)
    connection.execute(
        f"UPDATE {table} SET {sets} WHERE {column}=:_ident", {**changes, "_ident": ident}
    )


def _cursor_of(row: Mapping[str, Any], column: str) -> str:
    place = json.dumps([row["created_at"], row[column]])
    return base64.urlsafe_b64encode(place.encode()).decode().rstrip("=")


def _place_of(cursor: str) -> tuple[str, str]:
    try:
        created, ident = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError, TypeError):
        raise StoreError("Invalid request: cursor.") from None
    if not isinstance(created, str) or not isinstance(ident, str):
        raise StoreError("Invalid request: cursor.")
    return created, ident


def _page(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    conditions: Mapping[str, Any],
    limit: int,
    cursor: str | None,
) -> tuple[list[sqlite3.Row], str | None]:
    """Newest first. ``conditions`` maps an SQL condition with one ``?`` to its value; one whose
    value is ``None`` is left out. The cursor names a place, so a new row skips and repeats none."""
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise StoreError("Invalid page bounds.")
    used = {text: value for text, value in conditions.items() if value is not None}
    where, values = list(used), list(used.values())
    if cursor is not None:
        where.append(f"(created_at, {column}) < (?, ?)")
        values += _place_of(cursor)
    rows = connection.execute(
        f"SELECT * FROM {table} WHERE {' AND '.join(where)} "
        f"ORDER BY created_at DESC, {column} DESC LIMIT ?",
        (*values, limit + 1),
    ).fetchall()
    more = len(rows) > limit
    return rows[:limit], _cursor_of(rows[limit - 1], column) if more else None


def grant_terms(row: Mapping[str, Any]) -> dict[str, Any]:
    """The canonical terms of a grant: everything that decides what it allows."""
    names = row["tool_names_json"]
    return {
        **{
            name: row[name]
            for name in (
                "org_id",
                "project_id",
                "agent_principal_id",
                "connection_id",
                "connector_id",
                "tool_class",
                "max_effect_class",
                "max_calls_per_day",
                "delegating_user_id",
                "granted_by",
                "expires_at",
            )
        },
        "tool_names": None if names is None else sorted(json.loads(names)),
        "allow_unattended": bool(row["allow_unattended"]),
    }


def grant_record(row: Mapping[str, Any]) -> Grant:
    """A stored grant as the decision rules read it."""
    names = row["tool_names_json"]
    return Grant(
        grant_id=row["grant_id"],
        org_id=row["org_id"],
        project_id=row["project_id"],
        agent_principal_id=row["agent_principal_id"],
        connection_id=row["connection_id"],
        connector_id=row["connector_id"],
        tool_names=None if names is None else frozenset(json.loads(names)),
        tool_class=row["tool_class"],
        max_effect_class=row["max_effect_class"],
        allow_unattended=bool(row["allow_unattended"]),
        max_calls_per_day=row["max_calls_per_day"],
        delegating_user_id=row["delegating_user_id"],
        granted_by=row["granted_by"],
        granted_at=_parse_utc(row["created_at"]),
        expires_at=_parse_utc(row["expires_at"]),
        status=row["status"],
    )


def admission_digest(row: Mapping[str, Any]) -> str:
    """What a person admits: where the connector connects to and how it signs in."""
    return canonical_digest(
        {
            name: row[name]
            for name in (
                "connector_id",
                "org_id",
                "slug",
                "kind",
                "catalog_key",
                "transport",
                "endpoint_url",
                "egress_policy_sha256",
                "auth_mode",
                "oauth_metadata_sha256",
            )
        }
    )


def _connector_facts(body: Mapping[str, Any]) -> dict[str, Any]:
    """The columns a connector is reached by. A catalog entry fixes them; a custom connector's
    are checked with the broker's own endpoint rules."""
    # Imported here: the control plane does not otherwise need the broker's HTTP stack.
    from tessera_mcp_broker.errors import BrokerError
    from tessera_mcp_broker.ssrf import ConnectorEndpoint, EgressAllowlist

    given = {name for name in ("slug", "endpoint_url", "egress_hosts", "oauth_metadata")
             if body.get(name) is not None}  # fmt: skip
    if body["kind"] == ConnectorKind.CATALOG:
        entry = get_entry(body["catalog_key"])
        if entry is None:
            raise StoreError("Invalid request: catalog_key names no catalog entry.")
        if given:
            raise StoreError(f"Invalid request: the catalog entry fixes {sorted(given)[0]}.")
        if body["auth_mode"] not in tuple(entry.auth_modes):
            raise StoreError("Invalid request: the catalog entry does not offer this auth_mode.")
        slug, url = entry.slug, entry.endpoint_url
        name = body.get("display_name") or entry.display_name
        hosts: list[str] = [f"{host}:{port}" for host, port in entry.egress_hosts]
        oauth = None
        if body["auth_mode"] == "oauth_pkce" and entry.oauth is not None:
            oauth = {field: getattr(entry.oauth, field) for field in OAuthEndpoints.model_fields}
    else:
        if body.get("catalog_key") is not None:
            raise StoreError("Invalid request: a custom connector has no catalog_key.")
        missing = [
            field
            for field in ("slug", "display_name", "endpoint_url", "egress_hosts")
            if body.get(field) is None
        ]
        if missing:
            raise StoreError(f"Invalid request: a custom connector needs {', '.join(missing)}.")
        slug, url, name = body["slug"], body["endpoint_url"], body["display_name"]
        hosts, oauth = body["egress_hosts"], body.get("oauth_metadata")
        if not any(c.isalnum() for c in slug) or slugify(slug) != slug:
            raise StoreError("Invalid request: slug is lower-case letters, digits and underscores.")
        if (body["auth_mode"] == "oauth_pkce") != (oauth is not None):
            raise StoreError("Invalid request: oauth_metadata goes with auth_mode oauth_pkce.")
    try:
        allowed = EgressAllowlist.parse(hosts)
        endpoint = ConnectorEndpoint.parse(url, allowed)
        for address in (oauth or {}).values():
            ConnectorEndpoint.parse(address, allowed)
    except BrokerError as error:
        raise StoreError(f"Invalid request: {error.message}.") from None
    policy = [{"host": entry.host, "port": entry.port} for entry in allowed.entries]
    return {
        "slug": slug,
        "display_name": name,
        "endpoint_url": endpoint.url,
        "egress_policy_json": _json(policy),
        "egress_policy_sha256": allowed.sha256,
        "auth_mode": body["auth_mode"],
        "oauth_metadata_json": None if oauth is None else _json(oauth),
        "oauth_metadata_sha256": None if oauth is None else canonical_digest(oauth),
    }


def _check_endpoint(connector: Mapping[str, Any], approved: Mapping[str, Any] | None) -> None:
    """Hold a stored connector to the rules its registration was held to, and to the hosts of its
    approved snapshot. The broker resolves the name and checks the addresses when it connects."""
    from tessera_mcp_broker.errors import BrokerError
    from tessera_mcp_broker.ssrf import ConnectorEndpoint, EgressAllowlist

    try:
        allowed = EgressAllowlist.parse(json.loads(connector["egress_policy_json"]))
        endpoint = ConnectorEndpoint.parse(connector["endpoint_url"], allowed)
    except BrokerError as error:
        raise McpRefused(INVALID_RECORD, f"{error.message}.") from None
    except (TypeError, ValueError):
        raise McpRefused(INVALID_RECORD, "the connector's egress policy is unreadable.") from None
    recorded = (connector["endpoint_url"], connector["egress_policy_sha256"])
    if (endpoint.url, allowed.sha256) != recorded:
        raise McpRefused(INVALID_RECORD, "the connector is not as it was registered.")
    if approved is not None:
        try:
            pinned = json.loads(approved["server_info_json"])["tls_host_set"]
        except (KeyError, TypeError, ValueError):
            pinned = None
        if not isinstance(pinned, list) or not all(isinstance(host, str) for host in pinned):
            raise McpRefused(INVALID_RECORD, "the connector's approved snapshot is unreadable.")
        if sorted(pinned) != sorted(allowed.hosts):
            raise McpRefused(
                INVALID_RECORD, "the connector's hosts are not those of its approved snapshot."
            )


def _catalog_tool(connector: Mapping[str, Any], upstream_name: str) -> CatalogTool | None:
    entry = get_entry(connector["catalog_key"])
    tools = () if entry is None else entry.tools
    return next((tool for tool in tools if tool.upstream_name == upstream_name), None)


def _snapshot_of(row: Mapping[str, Any], slug: str) -> Any:
    """The stored snapshot as the broker's own type, for comparison with a live one."""
    from tessera_mcp_broker.snapshot import ConnectorSnapshot, PinnedTool

    about = json.loads(row["server_info_json"])
    return ConnectorSnapshot(
        connector_id=row["connector_id"],
        connector=slug,
        server_info=about["server_info"],
        protocol_version=row["protocol_version"],
        oauth_metadata_digest=about["oauth_metadata_digest"],
        tls_host_set=tuple(about["tls_host_set"]),
        upstream_catalog_sha256=row["upstream_catalog_sha256"],
        tools=tuple(
            PinnedTool(**{key: value for key, value in tool.items() if key != "tool_sha256"})
            for tool in json.loads(row["tools_json"])
        ),
    )


def _person(actor: Mapping[str, Any]) -> None:
    """Every change of authority is a person's (``mcp_effects.ALWAYS_HUMAN_ADDITIONS``)."""
    if actor["role"] != "human":
        raise McpRefused(HUMAN_REQUIRED, "only a person may do this.")
    require_decision_actor(dict(actor), forbidden=Forbidden)


# -- the store --------------------------------------------------------------------------------


class McpConnectorStore(ExternalAgentStore):
    """Commands take the caller's principal and an idempotency key, and answer with a status and
    the record. Reads take the principal."""

    # -- shared -----------------------------------------------------------------------------
    def _agent(self, connection, actor, project_id) -> None:
        if actor["role"] != "agent":
            raise Forbidden("Only an enrolled agent makes MCP calls.")
        self._scope(connection, actor, MCP_SCOPE)
        self._project(connection, actor, project_id)

    def _member(self, connection, actor) -> None:
        """A person, or an agent that may use MCP tools: who a health check or a session may run
        for. What it reports comes from the server's own code, never from the caller."""
        if actor["role"] != "human":
            self._scope(connection, actor, MCP_SCOPE)

    @staticmethod
    def _find(connection, table, column, ident, org_id, what, project_id=None) -> dict[str, Any]:
        row = connection.execute(
            f"SELECT * FROM {table} WHERE {column}=? AND org_id=?", (ident, org_id)
        ).fetchone()
        if row is None or (project_id is not None and row["project_id"] != project_id):
            raise NotFound(f"{what} was not found.")
        return dict(row)

    def _connector(self, connection, actor, connector_id):
        return self._find(connection, "mcp_connectors", "connector_id", connector_id,
                          actor["org_id"], "MCP connector")  # fmt: skip

    def _connection(self, connection, actor, connection_id):
        return self._find(connection, "mcp_connections", "connection_id", connection_id,
                          actor["org_id"], "MCP connection")  # fmt: skip

    def _record(self, connection, actor, event, payload, project_id=None) -> None:
        """One audit event: in the project's history, or the operator's when no project owns it."""
        if actor["role"] == "human":
            payload = {**payload, **decision_provenance(actor)}
        if project_id is not None:
            self._event(connection, actor, project_id, None, f"mcp.{event}", 1, payload)
        else:
            self._audit(connection, actor, f"mcp.{event}", "allowed", payload)

    def _run(
        self,
        principal,
        key: str,
        path: str,
        request: Any,
        guard: Callable[[Any, Any], None],
        command: Callable[[Any, Any], tuple[int, dict[str, Any]]],
        *,
        method: str = "POST",
    ) -> tuple[int, dict[str, Any]]:
        def guarded(connection, actor):
            guard(connection, actor)
            return command(connection, actor)

        return self._mutate(
            principal, key, method, path, canonical_digest({"request": request}), guarded,
            replay_guard=lambda connection, actor, _: guard(connection, actor),
        )  # fmt: skip

    def _as_person(self, principal, key, path, request, command, *, project_id=None, method="POST"):
        def guard(connection, actor):
            _person(actor)
            if project_id is not None:
                self._project(connection, actor, project_id)

        return self._run(principal, key, path, request, guard, command, method=method)

    def _root_owner(self, actor) -> None:
        """What everyone in the organization relies on is changed only by the root owner."""
        _person(actor)
        if not self._is_root_owner(actor):
            raise McpRefused(OWNER_ONLY, "only the owner may change a connector.")

    def _as_owner(self, principal, key, path, request, command, *, method="POST"):
        return self._run(
            principal, key, path, request, lambda _, actor: self._root_owner(actor), command,
            method=method,
        )  # fmt: skip

    def _as_member(self, principal, key, path, request, command):
        return self._run(principal, key, path, request, self._member, command)

    def _read(self, principal, guard, reader):
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN")
            actor = self._actor(connection, principal)
            guard(connection, actor)
            return reader(connection, actor)
        finally:
            connection.close()

    def _read_as_person(self, principal, reader, project_id=None):
        def guard(connection, actor):
            _person(actor)
            if project_id is not None:
                self._project(connection, actor, project_id)

        return self._read(principal, guard, reader)

    def _read_call_audit(self, principal, reader, project_id):
        """The ledger holds everyone's calls, so only the root owner reads it. Anyone else is
        refused before the project is looked up."""

        def guard(connection, actor):
            _person(actor)
            if not self._is_root_owner(actor):
                raise Forbidden("Only the root owner may read the MCP call audit.")
            self._project(connection, actor, project_id)

        return self._read(principal, guard, reader)

    def _listing(self, principal, name, table, column, conditions, limit, cursor, view=_view,
                 project_id=None, read=None):  # fmt: skip
        def reader(connection, actor):
            owned = {"org_id=?": actor["org_id"], "project_id=?": project_id, **conditions}
            rows, following = _page(connection, table, column, owned, limit, cursor)
            return {name: [view(row) for row in rows], "next_cursor": following}

        return (read or self._read_as_person)(principal, reader, project_id)

    @contextmanager
    def _system(self) -> Iterator[sqlite3.Connection]:
        """A write no signed-in principal makes: a provider's callback, or recording expiry."""
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            held = connection.execute(
                "SELECT state FROM control_recovery WHERE singleton=1"
            ).fetchone()
            if held is None or held["state"] != "active":
                raise Forbidden("Control state is held after restore; mutations are disabled.")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    # -- connectors ---------------------------------------------------------------------------
    @staticmethod
    def _connector_view(row: Mapping[str, Any]) -> dict[str, Any]:
        """``current_admission_digest`` is what an admission of the row as it stands must name."""
        return {**_view(row), "current_admission_digest": admission_digest(row)}

    def create_connector(self, principal, key: str, payload: Any):
        body = _given(CreateConnector, payload)
        facts = _connector_facts(body)

        def command(connection, actor):
            taken = connection.execute(
                "SELECT 1 FROM mcp_connectors WHERE org_id=? AND slug=?",
                (actor["org_id"], facts["slug"]),
            ).fetchone()
            if taken is not None:
                raise McpRefused(NAME_TAKEN, "a connector with this slug exists.")
            now = _now()
            row = {
                "connector_id": _new_id("mcpconn"),
                "org_id": actor["org_id"],
                "kind": body["kind"],
                "catalog_key": body["catalog_key"],
                "transport": "streamable_http",
                **facts,
                "state": "draft",
                "created_by": actor["id"],
                "created_at": now,
                "updated_at": now,
                "row_version": 1,
            }
            _insert(connection, "mcp_connectors", row)
            self._record(connection, actor, "connector_created", {
                "connector_id": row["connector_id"], "slug": row["slug"], "kind": row["kind"],
                "egress_policy_sha256": row["egress_policy_sha256"],
            })  # fmt: skip
            stored = self._connector(connection, actor, row["connector_id"])
            return 201, self._connector_view(stored)

        return self._as_owner(principal, key, "/mcp-connectors", body, command)

    def get_connector(self, principal, connector_id: str) -> dict[str, Any]:
        return self._read_as_person(
            principal, lambda c, a: self._connector_view(self._connector(c, a, connector_id))
        )

    def list_connectors(self, principal, *, state=None, limit=50, cursor=None) -> dict[str, Any]:
        return self._listing(
            principal, "connectors", "mcp_connectors", "connector_id", {"state=?": state},
            limit, cursor, self._connector_view,
        )  # fmt: skip

    def _change_connector(self, connection, actor, before, event, **changes) -> dict[str, Any]:
        _update(
            connection, "mcp_connectors", "connector_id", before["connector_id"],
            **changes, updated_at=_now(), row_version=before["row_version"] + 1,
        )  # fmt: skip
        after = self._connector(connection, actor, before["connector_id"])
        self._record(connection, actor, event, {
            "connector_id": after["connector_id"], "from": before["state"],
            "state": after["state"], "reason": after["state_reason"],
            "admission_digest": after["admission_digest"], "row_version": after["row_version"],
        })  # fmt: skip
        return after

    @staticmethod
    def _new_version(connection, row) -> None:
        """What a person reads with the connector changed, so an older reading no longer counts."""
        _update(connection, "mcp_connectors", "connector_id", row["connector_id"],
                updated_at=_now(), row_version=row["row_version"] + 1)  # fmt: skip

    @staticmethod
    def _expect_version(row, expected) -> None:
        if expected is not None and row["row_version"] != expected:
            raise McpRefused(REVISION_CONFLICT, "the connector changed since it was read.")

    @staticmethod
    def _expect_unadmitted(row) -> None:
        if row["state"] not in ("draft", "pending_admission"):
            raise McpRefused(STATE_CONFLICT, f"the connector is {row['state']}.")

    def update_connector(self, principal, connector_id: str, key: str, payload: Any):
        """Change a connector nobody admitted yet. Afterwards it is fixed: register another."""
        body = _given(UpdateConnector, payload)

        def command(connection, actor):
            before = self._connector(connection, actor, connector_id)
            self._expect_version(before, body["expected_row_version"])
            self._expect_unadmitted(before)
            asked = {k: v for k, v in body.items() if v is not None}
            current = {"kind": before["kind"], "catalog_key": before["catalog_key"],
                       "auth_mode": before["auth_mode"],
                       "display_name": before["display_name"]}  # fmt: skip
            if before["kind"] == ConnectorKind.CUSTOM:
                hosts = json.loads(before["egress_policy_json"])
                oauth = before["oauth_metadata_json"]
                keeps_oauth = asked.get("auth_mode", before["auth_mode"]) == "oauth_pkce"
                current |= {
                    "slug": before["slug"],
                    "endpoint_url": before["endpoint_url"],
                    "egress_hosts": [f"{h['host']}:{h['port']}" for h in hosts],
                    "oauth_metadata": json.loads(oauth) if oauth and keeps_oauth else None,
                }
            facts = _connector_facts({**current, **asked})
            after = self._change_connector(connection, actor, before, "connector_updated", **facts)
            return 200, self._connector_view(after)

        return self._as_owner(
            principal, key, f"/mcp-connectors/{connector_id}", body, command, method="PUT"
        )

    def admit_connector(self, principal, connector_id: str, key: str, payload: Any):
        """A person admits exactly the record they read, named by its version and digest."""
        body = _given(AdmitConnector, payload)

        def command(connection, actor):
            before = self._connector(connection, actor, connector_id)
            self._expect_version(before, body["expected_row_version"])
            self._expect_unadmitted(before)
            if admission_digest(before) != body["admission_digest"]:
                raise McpRefused(DIGEST_MISMATCH, "the digest is not of this connector.")
            after = self._change_connector(
                connection, actor, before, "connector_admitted", state="active",
                state_reason=None, admission_digest=body["admission_digest"],
                admitted_by=actor["id"], admitted_at=_now(),
            )  # fmt: skip
            return 200, self._connector_view(after)

        return self._as_owner(
            principal, key, f"/mcp-connectors/{connector_id}/admit", body, command
        )

    def move_connector(self, principal, connector_id: str, key: str, payload: Any):
        """Submit for admission, degrade, recover or quarantine. Only the owner submits a
        connector or ends a quarantine, and never while a changed snapshot awaits review."""
        body = _given(MoveConnector, payload)

        def command(connection, actor):
            before = self._connector(connection, actor, connector_id)
            self._expect_version(before, body["expected_row_version"])
            step = (before["state"], body["state"])
            if step not in _CONNECTOR_MOVES:
                raise McpRefused(STATE_CONFLICT, f"the connector is {before['state']}.")
            if before["state"] in ("draft", "quarantined"):
                self._root_owner(actor)
            if before["state"] == "quarantined" and self._pending(connection, connector_id):
                raise McpRefused(CONNECTOR_QUARANTINED, "review the changed snapshot first.")
            after = self._change_connector(
                connection, actor, before, "connector_state_changed",
                state=body["state"], state_reason=body["reason"],
            )  # fmt: skip
            return 200, self._connector_view(after)

        return self._as_member(
            principal, key, f"/mcp-connectors/{connector_id}/state", body, command
        )

    def revoke_connector(self, principal, connector_id: str, key: str, payload: Any):
        """End a connector for good, with its connections and their grants."""
        body = _given(RevokeConnector, payload)

        def command(connection, actor):
            before = self._connector(connection, actor, connector_id)
            if before["state"] == "revoked":
                raise McpRefused(STATE_CONFLICT, "the connector is already revoked.")
            self._expect_version(before, body["expected_row_version"])
            held = connection.execute(
                "SELECT * FROM mcp_connections WHERE org_id=? AND connector_id=? "
                "AND state<>'revoked'",
                (actor["org_id"], connector_id),
            ).fetchall()
            grants = sum(
                self._end_connection(connection, actor, dict(row), body["reason"],
                                     body["upstream_revocation"])
                for row in held
            )  # fmt: skip
            after = self._change_connector(
                connection, actor, before, "connector_revoked",
                state="revoked", state_reason=body["reason"],
            )  # fmt: skip
            return 200, {
                **self._connector_view(after),
                "revoked_connections": len(held),
                "revoked_grants": grants,
                "upstream_revocation": body["upstream_revocation"],
            }

        return self._as_owner(
            principal, key, f"/mcp-connectors/{connector_id}/revoke", body, command
        )

    def record_handshake(self, principal, connector_id: str, key: str, payload: Any):
        """Keep the last real handshake. A failed one degrades an active connector and a good one
        restores a degraded one; neither touches any other state or the row version alone."""
        body = _given(Handshake, payload)
        if body["ok"] != (body["error_code"] is None):
            raise StoreError("Invalid request: error_code goes with a failed handshake.")
        started = body.pop("started_at")
        if started is not None:
            started = _instant(started, "started_at")

        def command(connection, actor):
            before = self._connector(connection, actor, connector_id)
            if before["state"] == "revoked":
                raise McpRefused(STATE_CONFLICT, "the connector is revoked.")
            now = _now()
            handshake = _json({**body, "at": now})
            if started is not None:
                self._record(connection, actor, "connector_session", {
                    "connector_id": connector_id, "started_at": started, "finished_at": now,
                    "ok": body["ok"], "error_code": body["error_code"],
                })  # fmt: skip
            step = {(True, "degraded"): "active", (False, "active"): "degraded"}
            state = step.get((body["ok"], before["state"]))
            if state is None:
                _update(connection, "mcp_connectors", "connector_id", connector_id,
                        last_handshake_json=handshake)  # fmt: skip
                after = self._connector(connection, actor, connector_id)
            else:
                after = self._change_connector(
                    connection, actor, before, "connector_state_changed", state=state,
                    state_reason=body["error_code"], last_handshake_json=handshake,
                )  # fmt: skip
            return 200, self._connector_view(after)

        return self._as_member(
            principal, key, f"/mcp-connectors/{connector_id}/handshakes",
            body if started is None else {**body, "started_at": started}, command,
        )  # fmt: skip

    # -- snapshots ----------------------------------------------------------------------------
    @staticmethod
    def _pending(connection, connector_id):
        return connection.execute(
            "SELECT * FROM mcp_tool_snapshots WHERE connector_id=? AND status='pending_review' "
            "ORDER BY seq DESC LIMIT 1",
            (connector_id,),
        ).fetchone()

    @staticmethod
    def _approved(connection, connector_id):
        return connection.execute(
            "SELECT * FROM mcp_tool_snapshots WHERE connector_id=? AND status='approved'",
            (connector_id,),
        ).fetchone()

    def record_snapshot(self, principal, connector_id: str, key: str, document: Any, *,
                        quarantine_connector: bool = False):  # fmt: skip
        """Record what the server declares now: ``ConnectorSnapshot.as_dict()`` of the broker.

        It is compared with the approved snapshot. A changed or removed tool is quarantined, and
        a change of the server itself quarantines the connector, in this same transaction. An
        added tool is only offered for review. Nothing is recorded twice: the answer names the
        snapshot that already says this. With ``quarantine_connector`` a changed or removed tool
        quarantines the whole connector too."""
        from tessera_mcp_broker.errors import BrokerError
        from tessera_mcp_broker.snapshot import ConnectorSnapshot, detect_drift

        try:
            live = ConnectorSnapshot.from_dict(document)
        except BrokerError as error:
            raise StoreError(f"Invalid request: {error.message}.") from None
        content = {
            "upstream_catalog_sha256": live.upstream_catalog_sha256,
            "server_info_json": _json({
                "server_info": live.server_info,
                "oauth_metadata_digest": live.oauth_metadata_digest,
                "tls_host_set": sorted(live.tls_host_set),
            }),
            "protocol_version": live.protocol_version,
            "tools_json": _json([tool.as_dict() for tool in live.tools]),
        }  # fmt: skip
        if len(content["tools_json"]) + len(content["server_info_json"]) > MAX_SNAPSHOT_BYTES:
            raise StoreError("Invalid request: the snapshot is too large.")

        def command(connection, actor):
            connector = self._connector(connection, actor, connector_id)
            if connector["state"] == "revoked":
                raise McpRefused(STATE_CONFLICT, "the connector is revoked.")
            if (live.connector_id, live.connector) != (connector_id, connector["slug"]):
                raise StoreError("Invalid request: the snapshot is of another connector.")
            approved, drift = self._approved(connection, connector_id), None
            if approved is not None:
                drift = detect_drift(_snapshot_of(approved, connector["slug"]), live)
                self._quarantine(connection, actor, connector, drift, quarantine_connector)
                held = connection.execute(
                    "SELECT 1 FROM mcp_tool_policies WHERE connector_id=? AND quarantined=1",
                    (connector_id,),
                ).fetchone()
                # A server that went back to what was approved still needs a person to say so.
                drifted_before = held is not None or connector["state_reason"] == DRIFT_REASON
                if not drift.has_drift and not drifted_before:
                    return 200, self._snapshot_answer(approved, drift, recorded=False)
            waiting = self._pending(connection, connector_id)
            if waiting is not None and all(waiting[k] == v for k, v in content.items()):
                return 200, self._snapshot_answer(waiting, drift, recorded=False)
            now = _now()
            seq = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM mcp_tool_snapshots WHERE connector_id=?",
                (connector_id,),
            ).fetchone()[0]
            row = {
                "snapshot_id": _new_id("mcpsnap"),
                "org_id": actor["org_id"],
                "connector_id": connector_id,
                "seq": seq,
                **content,
                "status": "pending_review",
                "captured_at": now,
                "reviewed_by": None,
                "reviewed_at": None,
                "created_at": now,
            }
            # Only the newest declaration can be reviewed.
            connection.execute(
                "UPDATE mcp_tool_snapshots SET status='superseded' "
                "WHERE connector_id=? AND status='pending_review'",
                (connector_id,),
            )
            _insert(connection, "mcp_tool_snapshots", row)
            self._record(connection, actor, "snapshot_recorded", {
                "connector_id": connector_id, "snapshot_id": row["snapshot_id"], "seq": seq,
                "upstream_catalog_sha256": row["upstream_catalog_sha256"],
            })  # fmt: skip
            return 201, self._snapshot_answer(row, drift, recorded=True)

        # The digest of the document stands for it; the document is not kept twice.
        request = {"snapshot_sha256": live.snapshot_sha256}
        if quarantine_connector:
            request["quarantine_connector"] = True
        return self._as_member(
            principal, key, f"/mcp-connectors/{connector_id}/snapshots", request, command
        )

    @staticmethod
    def _snapshot_answer(row, drift, *, recorded: bool) -> dict[str, Any]:
        """Without the tools: the answer is kept with the idempotency record."""
        found = {
            "has_drift": drift is not None and drift.has_drift,
            "connector_changes": [] if drift is None else list(drift.connector_changes),
            "quarantined_tools": []
            if drift is None
            else [item.upstream_name for item in drift.tool_drift],
            "added_tools": [] if drift is None else list(drift.added_tools),
        }
        return {**_view(row, without=("tools_json",)), "recorded": recorded, "drift": found}

    def _quarantine(self, connection, actor, connector, drift, whole) -> None:
        connector_id = connector["connector_id"]
        for item in drift.tool_drift:
            changed = connection.execute(
                "UPDATE mcp_tool_policies SET quarantined=1 "
                "WHERE connector_id=? AND upstream_name=? AND quarantined=0",
                (connector_id, item.upstream_name),
            ).rowcount
            if changed:
                self._record(connection, actor, "tool_quarantined", {
                    "connector_id": connector_id, "upstream_name": item.upstream_name,
                    "change": item.change,
                })  # fmt: skip
        drifted = drift.quarantine_connector or (whole and drift.tool_drift)
        if drifted and connector["state"] in ("active", "degraded"):
            self._change_connector(
                connection, actor, connector, "connector_state_changed",
                state="quarantined", state_reason=DRIFT_REASON,
            )  # fmt: skip

    def list_snapshots(self, principal, connector_id: str, *, status=None, limit=50, cursor=None):
        def view(row):
            return _view(row, without=("tools_json",))

        self.get_connector(principal, connector_id)  # another tenant's connector is not found
        return self._listing(
            principal, "snapshots", "mcp_tool_snapshots", "snapshot_id",
            {"connector_id=?": connector_id, "status=?": status}, limit, cursor, view,
        )  # fmt: skip

    def get_snapshot(self, principal, connector_id: str, snapshot_id: str) -> dict[str, Any]:
        """One snapshot with its tools."""
        return self._read_as_person(
            principal, lambda c, a: _view(self._snapshot(c, a, connector_id, snapshot_id))
        )

    def _snapshot(self, connection, actor, connector_id, snapshot_id):
        row = self._find(connection, "mcp_tool_snapshots", "snapshot_id", snapshot_id,
                         actor["org_id"], "MCP tool snapshot")  # fmt: skip
        if row["connector_id"] != connector_id:
            raise NotFound("MCP tool snapshot was not found.")
        return row

    def review_snapshot(self, principal, connector_id: str, snapshot_id: str, key: str,
                        payload: Any):  # fmt: skip
        """Approve or reject what a person read. Approval replaces the approved snapshot, pins
        every tool that is still declared to it and ends their quarantine; a tool that is gone
        stays quarantined, and an added one has no policy until a person sets one."""
        body = _given(ReviewSnapshot, payload)

        def command(connection, actor):
            connector = self._connector(connection, actor, connector_id)
            if connector["state"] == "revoked":
                raise McpRefused(STATE_CONFLICT, "the connector is revoked.")
            row = self._snapshot(connection, actor, connector_id, snapshot_id)
            if row["status"] != "pending_review":
                raise McpRefused(STATE_CONFLICT, f"the snapshot is {row['status']}.")
            if row["upstream_catalog_sha256"] != body["expected_catalog_sha256"]:
                raise McpRefused(DIGEST_MISMATCH, "the digest is not of this snapshot.")
            approve = body["decision"] == "approve"
            if approve:
                connection.execute(
                    "UPDATE mcp_tool_snapshots SET status='superseded' "
                    "WHERE connector_id=? AND status='approved'",
                    (connector_id,),
                )
            _update(
                connection, "mcp_tool_snapshots", "snapshot_id", snapshot_id,
                status="approved" if approve else "rejected",
                reviewed_by=actor["id"], reviewed_at=_now(),
            )  # fmt: skip
            if approve:
                self._repin(connection, connector_id, snapshot_id, json.loads(row["tools_json"]))
                if (connector["state"], connector["state_reason"]) == ("quarantined", DRIFT_REASON):
                    self._change_connector(
                        connection, actor, connector, "connector_state_changed",
                        state="active", state_reason="snapshot_approved",
                    )  # fmt: skip
                else:
                    self._new_version(connection, connector)
            self._record(connection, actor, "snapshot_reviewed", {
                "connector_id": connector_id, "snapshot_id": snapshot_id,
                "decision": body["decision"],
                "upstream_catalog_sha256": row["upstream_catalog_sha256"],
                "reason": body["reason"],
            })  # fmt: skip
            after = self._snapshot(connection, actor, connector_id, snapshot_id)
            return 200, _view(after, without=("tools_json",))

        path = f"/mcp-connectors/{connector_id}/snapshots/{snapshot_id}/review"
        return self._as_owner(principal, key, path, body, command)

    @staticmethod
    def _repin(connection, connector_id, snapshot_id, tools) -> None:
        declared = {tool["upstream_name"]: tool for tool in tools}
        rows = connection.execute(
            "SELECT policy_id, upstream_name FROM mcp_tool_policies WHERE connector_id=?",
            (connector_id,),
        ).fetchall()
        for policy in rows:
            tool = declared.get(policy["upstream_name"])
            # An unsupported schema cannot be checked against, so its tool stays held.
            if tool is None or tool["status"] == "schema_unsupported":
                changes: dict[str, Any] = {"quarantined": 1}
            else:
                changes = {
                    "snapshot_id": snapshot_id,
                    "tool_sha256": tool["tool_sha256"],
                    "quarantined": 0,
                }
            _update(connection, "mcp_tool_policies", "policy_id", policy["policy_id"], **changes)

    # -- tool policies ------------------------------------------------------------------------
    def set_tool_policy(self, principal, connector_id: str, key: str, payload: Any, *,
                        structural_effect_limit: str | None = None):  # fmt: skip
        """Create or change how one tool of the approved snapshot may be used.

        A change that allows more is refused unless ``confirm_loosening`` is set, and the answer
        lists it in ``loosened``. ``structural_effect_limit`` is what the caller verified about
        the credential of the connection the change is made for; it is never a request field."""
        body = _given(SetToolPolicy, payload)

        def command(connection, actor):
            made, stored = self._write_policy(
                connection, actor, connector_id, body, structural_effect_limit
            )
            return 201 if made else 200, stored

        return self._as_owner(
            principal, key, f"/mcp-connectors/{connector_id}/tool-policy",
            {**body, "structural_effect_limit": structural_effect_limit}, command, method="PUT",
        )  # fmt: skip

    def set_tool_policies(self, principal, connector_id: str, key: str, payload: Any):
        """``set_tool_policy`` for several tools of the connector as it was read, in one
        transaction: one refusal leaves every tool as it was."""
        body = _given(SetToolPolicies, payload)
        names = [tool["upstream_name"] for tool in body["tools"]]
        if len(set(names)) != len(names):
            raise StoreError("Invalid request: a tool is named twice.")

        def command(connection, actor):
            connector = self._connector(connection, actor, connector_id)
            self._expect_version(connector, body["expected_row_version"])
            approved = self._approved(connection, connector_id)
            if approved is None:
                raise McpRefused(STATE_CONFLICT, "a policy needs the approved snapshot.")
            stored = [
                self._write_policy(
                    connection, actor, connector_id,
                    _given(SetToolPolicy, {
                        **tool, "snapshot_id": approved["snapshot_id"],
                        "confirm_loosening": body["confirm_loosening"],
                    }),
                    None,
                )[1]
                for tool in body["tools"]
            ]  # fmt: skip
            self._new_version(connection, connector)
            return 200, {
                "connector_id": connector_id,
                "row_version": connector["row_version"] + 1,
                "tool_policies": stored,
            }

        return self._as_owner(
            principal, key, f"/mcp-connectors/{connector_id}/tool-policies", body, command,
            method="PUT",
        )  # fmt: skip

    def _write_policy(self, connection, actor, connector_id, body, structural_effect_limit):
        """Create or change one policy; whether it is new, and the record."""
        connector = self._connector(connection, actor, connector_id)
        snapshot = self._snapshot(connection, actor, connector_id, body["snapshot_id"])
        if connector["state"] == "revoked" or snapshot["status"] != "approved":
            raise McpRefused(STATE_CONFLICT, "a policy needs the approved snapshot.")
        tool = next(
            (t for t in json.loads(snapshot["tools_json"])
             if t["upstream_name"] == body["upstream_name"]),
            None,
        )  # fmt: skip
        if tool is None:
            raise NotFound("The approved snapshot has no such tool.")
        if tool["status"] == "schema_unsupported":
            raise McpRefused(TOOL_NOT_ALLOWED, "the tool's input schema is not supported.")
        found = connection.execute(
            "SELECT * FROM mcp_tool_policies WHERE connector_id=? AND upstream_name=?",
            (connector_id, body["upstream_name"]),
        ).fetchone()
        before = None if found is None else dict(found)
        baseline, floor, generic = self._policy_baseline(connector, body["upstream_name"])
        current = baseline if before is None else before
        after = {name: current[name] if body[name] is None else body[name] for name in baseline}
        if (
            connector["kind"] == ConnectorKind.CATALOG
            and after["idempotency_mode"] != baseline["idempotency_mode"]
        ):
            raise StoreError("Invalid request: the catalog entry fixes idempotency_mode.")
        code = effect_class_change_refusal(
            current["effect_class"], after["effect_class"], connector_kind=connector["kind"],
            catalog_floor=floor, actor_kind="human", generic_tool=generic,
            structural_effect_limit=structural_effect_limit,
        )  # fmt: skip
        if code is not None:
            raise McpRefused(code, "the tool's effect class may not be set to this.")
        loosened = _loosened(current, after)
        if loosened and not body["confirm_loosening"]:
            raise McpRefused(
                LOOSENING_UNCONFIRMED, f"confirm that this allows more: {', '.join(loosened)}."
            )
        after |= {"enabled": int(after["enabled"]), "set_by": actor["id"], "set_at": _now()}
        if before is None:
            exposed = self._exposed_name(connection, actor, tool, body["alias"])
            policy_id = _new_id("mcppol")
            _insert(connection, "mcp_tool_policies", {
                "policy_id": policy_id, "org_id": actor["org_id"],
                "connector_id": connector_id, "snapshot_id": snapshot["snapshot_id"],
                "upstream_name": tool["upstream_name"], "exposed_name": exposed,
                "alias_set_by": actor["id"] if body["alias"] or tool["aliased"] else None,
                "tool_sha256": tool["tool_sha256"], "quarantined": 0,
                "created_at": after["set_at"], **after,
            })  # fmt: skip
        else:
            if body["alias"] not in (None, before["exposed_name"]):
                raise McpRefused(NAME_TAKEN, "the tool already has a name, which is fixed.")
            policy_id = before["policy_id"]
            _update(connection, "mcp_tool_policies", "policy_id", policy_id, **after)
        stored = self._find(connection, "mcp_tool_policies", "policy_id", policy_id,
                            actor["org_id"], "MCP tool policy")  # fmt: skip
        self._record(connection, actor, "tool_policy_set", {
            "connector_id": connector_id, "policy_id": policy_id,
            "exposed_name": stored["exposed_name"], "effect_class": stored["effect_class"],
            "approval_rule": stored["approval_rule"], "enabled": bool(stored["enabled"]),
            "loosened": loosened,
        })  # fmt: skip
        return before is None, {**_view(stored), "loosened": loosened}

    @staticmethod
    def _policy_baseline(connector, upstream_name):
        """What a tool starts from, its catalog floor and whether it is generic. A tool the
        catalog does not know, like any tool of a custom connector, starts at the worst case."""
        worst = {
            "effect_class": EffectClass.DESTRUCTIVE_OR_FINANCIAL.value,
            "idempotency_mode": IdempotencyMode.NONE.value,
            "approval_rule": "default",
            "data_class_out": "private",
            "cost_class": "metered_provider",
            "enabled": True,
        }
        if connector["kind"] == ConnectorKind.CUSTOM:
            return worst, None, False
        tool = _catalog_tool(connector, upstream_name)
        if tool is None:
            return worst, worst["effect_class"], True
        reviewed = {
            "effect_class": tool.effect_class.value,
            "idempotency_mode": tool.idempotency_mode.value,
            "data_class_out": tool.data_class_out.value,
            "cost_class": tool.cost_class.value,
        }
        return {**worst, **reviewed}, tool.catalog_floor.value, tool.generic

    @staticmethod
    def _exposed_name(connection, actor, tool, alias) -> str:
        name = alias or tool["exposed_name"]
        if not valid_exposed_name(name):
            raise StoreError("Invalid request: alias must be mcp_ and up to 60 of a-z, 0-9 and _.")
        if sealed_policy_hold(name) is not None:
            raise McpRefused(
                NAME_CONFLICTS_SEALED_POLICY, "the tool is held until it is given an alias."
            )
        taken = connection.execute(
            "SELECT 1 FROM mcp_tool_policies WHERE org_id=? AND exposed_name=?",
            (actor["org_id"], name),
        ).fetchone()
        if taken is not None:
            raise McpRefused(NAME_TAKEN, "another tool has this name.")
        return name

    def list_tool_policies(self, principal, connector_id: str, *, limit=MAX_PAGE, cursor=None):
        self.get_connector(principal, connector_id)
        return self._listing(
            principal, "tool_policies", "mcp_tool_policies", "policy_id",
            {"connector_id=?": connector_id}, limit, cursor,
        )  # fmt: skip

    # -- connections --------------------------------------------------------------------------
    @staticmethod
    def _takes_connections(connector: Mapping[str, Any]) -> None:
        if connector["state"] not in ("active", "degraded"):
            raise McpRefused(STATE_CONFLICT, f"the connector is {connector['state']}.")

    def _new_connection(self, connection, actor, connector_id, kind, **columns) -> dict[str, Any]:
        connector = self._connector(connection, actor, connector_id)
        self._takes_connections(connector)
        personal = kind == PrincipalKind.USER_DELEGATED
        if personal and connector["kind"] == ConnectorKind.CUSTOM:
            raise McpRefused(
                USER_DELEGATED_UNAVAILABLE, "a custom connector has no personal connections."
            )
        row = {
            "connection_id": _new_id("mcplink"),
            "org_id": actor["org_id"],
            "connector_id": connector_id,
            "principal_kind": kind,
            # Only its own person makes a personal connection.
            "owner_principal_id": actor["id"] if personal else None,
            "state": "pending",
            "created_by": actor["id"],
            "created_at": _now(),
            **columns,
        }
        _insert(connection, "mcp_connections", row)
        self._record(connection, actor, "connection_created", {
            "connection_id": row["connection_id"], "connector_id": connector_id,
            "principal_kind": kind,
        })  # fmt: skip
        return row

    def create_connection(self, principal, key: str, payload: Any):
        """Record an account enrolled outside OAuth, not yet usable. The secret stays sealed
        elsewhere; only its metadata is given."""
        body = _given(CreateConnection, payload)

        def command(connection, actor):
            connector = self._connector(connection, actor, body["connector_id"])
            if connector["auth_mode"] == "oauth_pkce":
                raise McpRefused(STATE_CONFLICT, "this connector signs in with OAuth.")
            if (connector["auth_mode"] == "none") != (body["secret"] is None):
                raise StoreError("Invalid request: secret goes with a connector that needs one.")
            _check_endpoint(connector, self._approved(connection, body["connector_id"]))
            row = self._new_connection(
                connection, actor, body["connector_id"], body["principal_kind"],
                external_account_label=body["external_account_label"],
                external_account_hash=body["external_account_hash"],
                granted_scopes_json=_json(body["granted_scopes"]), **_secret(body["secret"]),
            )  # fmt: skip
            return 201, _view(self._connection(connection, actor, row["connection_id"]))

        return self._as_person(principal, key, "/mcp-connections", body, command)

    def confirm_connection(self, principal, connection_id: str, key: str, payload: Any):
        """The person who made the connection confirms the account it reaches. The connector is
        held to the rules of registration again, because it may have changed since. Repeating a
        recorded confirmation answers from the record and checks nothing again."""
        body = _given(ConfirmConnection, payload)

        def command(connection, actor):
            row = self._connection(connection, actor, connection_id)
            if row["created_by"] != actor["id"]:
                raise NotFound("MCP connection was not found.")
            connector = self._connector(connection, actor, row["connector_id"])
            if row["state"] != "pending" or connector["auth_mode"] == "oauth_pkce":
                raise McpRefused(STATE_CONFLICT, "the connection does not await this confirmation.")
            self._takes_connections(connector)
            _check_endpoint(connector, self._approved(connection, row["connector_id"]))
            self._activate(connection, actor, row, body["expected_account_label"])
            return 200, _view(self._connection(connection, actor, connection_id))

        return self._as_person(
            principal, key, f"/mcp-connections/{connection_id}/confirm", body, command
        )

    def _activate(self, connection, actor, row, expected_label) -> None:
        if row["external_account_label"] != expected_label:
            raise McpRefused(ACCOUNT_MISMATCH, "the connection reaches another account.")
        _update(connection, "mcp_connections", "connection_id", row["connection_id"],
                state="active", confirmed_at=_now())  # fmt: skip
        self._record(connection, actor, "connection_confirmed", {
            "connection_id": row["connection_id"], "connector_id": row["connector_id"],
            "secret_version": row["secret_version"],
        })  # fmt: skip

    def get_connection(self, principal, connection_id: str) -> dict[str, Any]:
        return self._read_as_person(
            principal, lambda c, a: _view(self._connection(c, a, connection_id))
        )

    def list_connections(self, principal, *, connector_id=None, state=None, limit=50, cursor=None):
        return self._listing(
            principal, "connections", "mcp_connections", "connection_id",
            {"connector_id=?": connector_id, "state=?": state}, limit, cursor,
        )  # fmt: skip

    def move_connection(self, principal, connection_id: str, key: str, payload: Any):
        """``reauth_required`` stops its use at once. Only a person makes it active again, and
        not a connection that signs in with OAuth: that needs a new sign-in."""
        body = _given(MoveConnection, payload)

        def command(connection, actor):
            row = self._connection(connection, actor, connection_id)
            if (row["state"], body["state"]) not in _CONNECTION_MOVES:
                raise McpRefused(STATE_CONFLICT, f"the connection is {row['state']}.")
            if body["state"] == "active":
                _person(actor)
                if row["owner_principal_id"] not in (None, actor["id"]):
                    raise McpRefused(DELEGATOR_MISMATCH, "only its own person may do this.")
                connector = self._connector(connection, actor, row["connector_id"])
                if connector["auth_mode"] == "oauth_pkce":
                    raise McpRefused(STATE_CONFLICT, "sign in again to use this connection.")
            _update(connection, "mcp_connections", "connection_id", connection_id,
                    state=body["state"])  # fmt: skip
            self._record(connection, actor, "connection_state_changed", {
                "connection_id": connection_id, "from": row["state"], "state": body["state"],
                "reason": body["reason"],
            })  # fmt: skip
            return 200, _view(self._connection(connection, actor, connection_id))

        return self._as_member(
            principal, key, f"/mcp-connections/{connection_id}/state", body, command
        )

    def _end_connection(self, connection, actor, row, reason, upstream) -> int:
        """Revoke a connection with its grants and unfinished sign-ins; how many grants."""
        now, ident = _now(), row["connection_id"]
        ended = {"revoked_at": now, "revoked_by": actor["id"], "revoke_reason": reason}
        _update(connection, "mcp_connections", "connection_id", ident, state="revoked", **ended)
        grants = connection.execute(
            "SELECT * FROM mcp_grants WHERE org_id=? AND connection_id=? AND status='active'",
            (actor["org_id"], ident),
        ).fetchall()
        for grant in grants:
            self._end_grant(connection, actor, grant, ended)
        connection.execute(
            "UPDATE mcp_oauth_flows SET status='failed' "
            "WHERE connection_id=? AND status IN ('pending', 'exchanged')",
            (ident,),
        )
        self._record(connection, actor, "connection_revoked", {
            "connection_id": ident, "connector_id": row["connector_id"], "reason": reason,
            "revoked_grants": len(grants), "upstream_revocation": upstream,
        })  # fmt: skip
        return len(grants)

    def revoke_connection(self, principal, connection_id: str, key: str, payload: Any):
        """End a connection and every grant on it. ``upstream_revocation`` repeats what the caller
        observed at the provider, so a failure there is not hidden."""
        body = _given(Revoke, payload)

        def command(connection, actor):
            row = self._connection(connection, actor, connection_id)
            if row["state"] == "revoked":
                raise McpRefused(STATE_CONFLICT, "the connection is already revoked.")
            upstream = body["upstream_revocation"]
            grants = self._end_connection(connection, actor, row, body["reason"], upstream)
            after = _view(self._connection(connection, actor, connection_id))
            return 200, {**after, "revoked_grants": grants, "upstream_revocation": upstream}

        return self._as_person(
            principal, key, f"/mcp-connections/{connection_id}/revoke", body, command
        )

    # -- grants -------------------------------------------------------------------------------
    @staticmethod
    def _grant_view(row: Mapping[str, Any]) -> dict[str, Any]:
        return {**_view(row), "expired": row["expires_at"] <= _now()}

    def create_grant(self, principal, project_id: str, key: str, payload: Any):
        """Let one agent use one connection in one project. A person decides it; for a personal
        connection only its own person. ``tool_class`` selects by recorded effect class."""
        body = _given(CreateGrant, payload)

        def command(connection, actor):
            link = self._connection(connection, actor, body["connection_id"])
            if link["state"] != "active":
                raise McpRefused(CONNECTION_NOT_ACTIVE, f"the connection is {link['state']}.")
            if link["owner_principal_id"] not in (None, actor["id"]):
                raise McpRefused(DELEGATOR_MISMATCH, "only its own person may grant it.")
            self._check_grantee(connection, actor, project_id, body["agent_principal_id"])
            names = body["tool_names"]
            if names is not None:
                names = sorted(set(names))
                self._check_tools(connection, link["connector_id"], names)
            row = {
                "grant_id": _new_id("mcpgrant"),
                "org_id": actor["org_id"],
                "project_id": project_id,
                "agent_principal_id": body["agent_principal_id"],
                "connection_id": link["connection_id"],
                "connector_id": link["connector_id"],
                "tool_names_json": None if names is None else _json(names),
                "tool_class": body["tool_class"],
                "max_effect_class": body["max_effect_class"],
                "allow_unattended": int(body["allow_unattended"]),
                "max_calls_per_day": body["max_calls_per_day"],
                "delegating_user_id": link["owner_principal_id"],
                "granted_by": actor["id"],
                "expires_at": _instant(body["expires_at"], "expires_at"),
                "status": "active",
                "created_at": _now(),
            }
            problem = grant_terms_problem(grant_record(row))
            if problem is not None:
                raise McpRefused(GRANT_INVALID, f"{problem}.")
            row["terms_sha256"] = canonical_digest(grant_terms(row))
            _insert(connection, "mcp_grants", row)
            self._record(connection, actor, "grant_created", _grant_event(row), project_id)
            stored = self._grant(connection, actor, project_id, row["grant_id"])
            return 201, self._grant_view(stored)

        return self._as_person(
            principal, key, f"/projects/{project_id}/mcp-grants", body, command,
            project_id=project_id,
        )  # fmt: skip

    @staticmethod
    def _check_grantee(connection, actor, project_id, agent_id) -> None:
        agent = connection.execute(
            "SELECT c.id FROM principals p JOIN credentials c ON c.principal_id=p.id "
            "WHERE p.id=? AND p.org_id=? AND p.role='agent' AND c.kind='agent' "
            "AND c.project_id=? AND p.revoked_at IS NULL AND c.revoked_at IS NULL",
            (agent_id, actor["org_id"], project_id),
        ).fetchone()
        if agent is None:
            raise NotFound("The agent was not found in this project.")
        enforce_seat_rules(connection, agent["id"])

    @staticmethod
    def _check_tools(connection, connector_id, names) -> None:
        known = {
            row["exposed_name"]
            for row in connection.execute(
                "SELECT exposed_name FROM mcp_tool_policies WHERE connector_id=?", (connector_id,)
            )
        }
        unknown = [name for name in names if name not in known]
        if unknown:
            raise McpRefused(TOOL_NOT_ALLOWED, f"the connector has no tool {unknown[0]!r}.")

    def _grant(self, connection, actor, project_id, grant_id):
        return self._find(connection, "mcp_grants", "grant_id", grant_id, actor["org_id"],
                          "MCP grant", project_id)  # fmt: skip

    def list_grants(self, principal, project_id: str, *, connection_id=None, status=None,
                    limit=50, cursor=None):  # fmt: skip
        return self._listing(
            principal, "grants", "mcp_grants", "grant_id",
            {"connection_id=?": connection_id, "status=?": status}, limit, cursor,
            self._grant_view, project_id,
        )  # fmt: skip

    def _end_grant(self, connection, actor, grant, ended) -> None:
        _update(connection, "mcp_grants", "grant_id", grant["grant_id"], status="revoked", **ended)
        self._record(connection, actor, "grant_revoked", {
            "grant_id": grant["grant_id"], "terms_sha256": grant["terms_sha256"],
            "reason": ended["revoke_reason"],
        }, grant["project_id"])  # fmt: skip

    def revoke_grant(self, principal, project_id: str, grant_id: str, key: str, payload: Any):
        body = _given(RevokeOnly, payload)

        def command(connection, actor):
            row = self._grant(connection, actor, project_id, grant_id)
            if row["status"] != "active":
                raise McpRefused(GRANT_REVOKED, "the grant is already revoked.")
            self._end_grant(connection, actor, row, {
                "revoked_at": _now(), "revoked_by": actor["id"], "revoke_reason": body["reason"],
            })  # fmt: skip
            return 200, self._grant_view(self._grant(connection, actor, project_id, grant_id))

        return self._as_person(
            principal, key, f"/projects/{project_id}/mcp-grants/{grant_id}/revoke", body, command,
            project_id=project_id,
        )  # fmt: skip

    def active_grants(self, principal, project_id: str, exposed_name: str) -> list[dict[str, Any]]:
        """The calling agent's live grants that select this tool, each with ``calls_today``. An
        empty list means no call. Selecting a tool is not yet permission: the caller evaluates
        the grant with ``evaluate_call``."""

        def reader(connection, actor):
            tool = connection.execute(
                "SELECT * FROM mcp_tool_policies WHERE org_id=? AND exposed_name=?",
                (actor["org_id"], exposed_name),
            ).fetchone()
            if tool is None:
                return []
            rows = connection.execute(
                "SELECT * FROM mcp_grants WHERE org_id=? AND project_id=? AND "
                "agent_principal_id=? AND connector_id=? AND status='active' AND expires_at>? "
                "ORDER BY created_at, grant_id",
                (actor["org_id"], project_id, actor["id"], tool["connector_id"], _now()),
            )
            return [
                {
                    **self._grant_view(row),
                    "calls_today": self._calls_today(connection, row["grant_id"]),
                }
                for row in rows
                if _selects(row, tool)
            ]

        return self._read(principal, lambda c, a: self._agent(c, a, project_id), reader)

    @staticmethod
    def _calls_today(connection, grant_id) -> int:
        """Calls let through under the grant since midnight UTC. Refused ones do not count."""
        return connection.execute(
            "SELECT COUNT(*) FROM mcp_call_ledger "
            "WHERE grant_id=? AND created_at>=? AND outcome<>'refused'",
            (grant_id, datetime.now(UTC).date().isoformat()),
        ).fetchone()[0]

    # -- OAuth sign-in ------------------------------------------------------------------------
    def start_oauth_flow(self, principal, key: str, state: str, nonce: str, payload: Any):
        """Begin a sign-in for the calling person. ``nonce`` is held only by the browser that
        started it. Only one digest, of ``state`` and ``nonce`` together, is kept."""
        body = _given(StartOAuthFlow, payload)
        if (body["connection_id"] is None) == (body["principal_kind"] is None):
            raise StoreError("Invalid request: give either connection_id or principal_kind.")
        digest = _state_digest(state, nonce)

        def command(connection, actor):
            connector = self._connector(connection, actor, body["connector_id"])
            if connector["auth_mode"] != "oauth_pkce":
                raise McpRefused(STATE_CONFLICT, "this connector does not sign in with OAuth.")
            if body["connection_id"] is None:
                link = self._new_connection(
                    connection, actor, body["connector_id"], body["principal_kind"]
                )
            else:
                link = self._connection(connection, actor, body["connection_id"])
                # A personal connection is signed in again only by its own person.
                if link["owner_principal_id"] not in (None, actor["id"]):
                    raise NotFound("MCP connection was not found.")
                if link["connector_id"] != body["connector_id"]:
                    raise NotFound("MCP connection was not found.")
                if connector["state"] not in ("active", "degraded") or link["state"] == "revoked":
                    raise McpRefused(STATE_CONFLICT, "the connector or connection is not in use.")
            started = datetime.now(UTC)
            row = {
                "flow_id": _new_id("mcpflow"),
                "org_id": actor["org_id"],
                "state_sha256": digest,
                "connector_id": body["connector_id"],
                "connection_id": link["connection_id"],
                "initiating_principal_id": actor["id"],
                "code_challenge": body["code_challenge"],
                "redirect_uri": body["redirect_uri"],
                "requested_scopes_json": _json(body["requested_scopes"]),
                "external_account_label": None,
                "status": "pending",
                "expires_at": _stamp(started + OAUTH_FLOW_LIFETIME),
                "created_at": _stamp(started),
                "consumed_at": None,
            }
            try:
                _insert(connection, "mcp_oauth_flows", row)
            except sqlite3.IntegrityError:
                raise McpRefused(OAUTH_FLOW_INVALID, "this state was already used.") from None
            self._record(connection, actor, "oauth_started", {
                "flow_id": row["flow_id"], "connection_id": row["connection_id"],
                "connector_id": row["connector_id"],
            })  # fmt: skip
            return 201, _view(row)

        path = f"/mcp-connectors/{body['connector_id']}/oauth/start"
        return self._as_person(principal, key, path, {**body, "state_sha256": digest}, command)

    def consume_oauth_state(self, state: str, nonce: str | None) -> dict[str, Any]:
        """The sign-in a provider's callback belongs to, once and within ten minutes. The callback
        has no signed-in caller, so every failure gives the same refusal. Without the nonce of the
        browser that started it the sign-in is not found, and stays usable for that browser."""
        with self._system() as connection:
            now = _now()
            row = connection.execute(
                "UPDATE mcp_oauth_flows SET consumed_at=? WHERE state_sha256=? "
                "AND status='pending' AND consumed_at IS NULL AND expires_at>? RETURNING *",
                (now, _state_digest(state, nonce), now),
            ).fetchall()
            if not row:
                raise McpRefused(OAUTH_FLOW_INVALID, "the sign-in is unknown, used or expired.")
            self._flow_event(connection, row[0], "oauth_state_used")
            return _view(row[0])

    def _flow_event(self, connection, flow, event) -> None:
        """Attributed to the person who started the sign-in, with what caused it in the name."""
        actor = {"org_id": flow["org_id"], "id": flow["initiating_principal_id"]}
        self._audit(connection, actor, f"mcp.{event}", "allowed", {
            "flow_id": flow["flow_id"], "connection_id": flow["connection_id"],
        })  # fmt: skip

    def record_oauth_exchange(self, flow_id: str, payload: Any) -> dict[str, Any]:
        """The broker exchanged the code and sealed the tokens. The connection is not usable until
        the person confirms the account; signing in again must reach the same account."""
        body = _given(OAuthExchange, payload)
        with self._system() as connection:
            flow = self._used_flow(connection, flow_id)
            link = connection.execute(
                "SELECT * FROM mcp_connections WHERE connection_id=?", (flow["connection_id"],)
            ).fetchone()
            # An account nobody confirmed binds nothing.
            known = link["external_account_hash"] if link["confirmed_at"] else None
            matches = known in (None, body["external_account_hash"])
            if matches:
                _update(
                    connection, "mcp_connections", "connection_id", link["connection_id"],
                    state="pending" if link["state"] == "pending" else "reauth_required",
                    external_account_label=body["external_account_label"],
                    external_account_hash=body["external_account_hash"],
                    granted_scopes_json=_json(body["granted_scopes"]), **_secret(body["secret"]),
                )  # fmt: skip
                _update(connection, "mcp_oauth_flows", "flow_id", flow_id, status="exchanged",
                        external_account_label=body["external_account_label"])  # fmt: skip
                self._flow_event(connection, flow, "oauth_exchanged")
            else:
                _update(connection, "mcp_oauth_flows", "flow_id", flow_id, status="failed")
                self._flow_event(connection, flow, "oauth_account_mismatch")
            after = connection.execute(
                "SELECT * FROM mcp_oauth_flows WHERE flow_id=?", (flow_id,)
            ).fetchone()
        if not matches:
            raise McpRefused(ACCOUNT_MISMATCH, "the sign-in reached another account.")
        return _view(after)

    def fail_oauth_flow(self, flow_id: str) -> dict[str, Any]:
        """The provider or the broker refused the exchange. The connection is unchanged."""
        with self._system() as connection:
            flow = self._used_flow(connection, flow_id)
            _update(connection, "mcp_oauth_flows", "flow_id", flow_id, status="failed")
            self._flow_event(connection, flow, "oauth_failed")
            return {**_view(flow), "status": "failed"}

    @staticmethod
    def _used_flow(connection, flow_id):
        flow = connection.execute(
            "SELECT * FROM mcp_oauth_flows WHERE flow_id=? AND status='pending' "
            "AND consumed_at IS NOT NULL",
            (flow_id,),
        ).fetchone()
        if flow is None:
            raise McpRefused(OAUTH_FLOW_INVALID, "the sign-in does not await an exchange.")
        return flow

    def confirm_oauth_flow(self, principal, flow_id: str, key: str, payload: Any):
        """The person who started the sign-in confirms the account shown to them."""
        body = _given(ConfirmConnection, payload)

        def command(connection, actor):
            flow = self._find(connection, "mcp_oauth_flows", "flow_id", flow_id, actor["org_id"],
                              "MCP sign-in")  # fmt: skip
            if flow["initiating_principal_id"] != actor["id"]:
                raise NotFound("MCP sign-in was not found.")
            if flow["status"] != "exchanged":
                raise McpRefused(OAUTH_FLOW_INVALID, "the sign-in does not await confirmation.")
            newer = connection.execute(
                "SELECT 1 FROM mcp_oauth_flows WHERE connection_id=? AND flow_id<>? "
                "AND status='exchanged' AND consumed_at>?",
                (flow["connection_id"], flow_id, flow["consumed_at"]),
            ).fetchone()
            if newer is not None:
                raise McpRefused(OAUTH_FLOW_INVALID, "a later sign-in replaced this one.")
            if flow["external_account_label"] != body["expected_account_label"]:
                raise McpRefused(ACCOUNT_MISMATCH, "the sign-in reached another account.")
            link = self._connection(connection, actor, flow["connection_id"])
            self._activate(connection, actor, link, body["expected_account_label"])
            _update(connection, "mcp_oauth_flows", "flow_id", flow_id, status="confirmed")
            return 200, _view(self._connection(connection, actor, link["connection_id"]))

        return self._as_person(principal, key, f"/mcp-oauth-flows/{flow_id}/confirm", body, command)

    def expire_lapsed(self) -> dict[str, int]:
        """Record as ``expired`` the approvals and sign-ins whose time has passed. They were
        already refused; this only makes the records say so."""
        now = _now()
        with self._system() as connection:
            approvals = connection.execute(
                "UPDATE mcp_call_approvals SET status='expired' "
                "WHERE status IN ('pending', 'approved') AND expires_at<=?",
                (now,),
            ).rowcount
            flows = connection.execute(
                "UPDATE mcp_oauth_flows SET status='expired' "
                "WHERE status='pending' AND consumed_at IS NULL AND expires_at<=?",
                (now,),
            ).rowcount
        return {"approvals": approvals, "oauth_flows": flows}

    def record_lapsed(self) -> None:
        """``expire_lapsed`` for the listings: it takes the write lock only when something lapsed.
        A failure is logged and not raised, because what lapsed already reads as expired. A held
        lock is such a failure after a short wait; a later listing records what lapsed."""
        now = _now()
        try:
            with bounded_lock_wait(LAPSED_LOCK_WAIT_SECONDS):
                connection = _connect(self.database_path)
                try:
                    lapsed = connection.execute(
                        "SELECT EXISTS (SELECT 1 FROM mcp_call_approvals "
                        "WHERE status IN ('pending', 'approved') AND expires_at<=?) "
                        "OR EXISTS (SELECT 1 FROM mcp_oauth_flows "
                        "WHERE status='pending' AND consumed_at IS NULL AND expires_at<=?)",
                        (now, now),
                    ).fetchone()[0]
                finally:
                    connection.close()
                if lapsed:
                    self.expire_lapsed()
        except (sqlite3.Error, StoreError) as problem:
            LOGGER.warning("lapsed MCP records were not updated: %s", type(problem).__name__)

    # -- call approvals -----------------------------------------------------------------------
    @staticmethod
    def _approval_view(row: Mapping[str, Any]) -> dict[str, Any]:
        """A lapsed approval reads as ``expired`` before that is recorded."""
        lapsed = row["status"] in ("pending", "approved") and row["expires_at"] <= _now()
        return {**_view(row), **({"status": "expired"} if lapsed else {})}

    def _approval(self, connection, actor, project_id, approval_id):
        return self._find(connection, "mcp_call_approvals", "approval_id", approval_id,
                          actor["org_id"], "MCP call approval", project_id)  # fmt: skip

    def request_call_approval(self, principal, project_id: str, key: str, payload: Any):
        """An agent asks a person to approve one exact call. The grant decides the connection, and
        so who must approve; the answer's ``call_id`` becomes the call's."""
        body = _given(RequestCallApproval, payload)
        preview = _json(body["args_preview"])
        if len(preview.encode()) > MAX_PREVIEW_BYTES:
            raise StoreError("Invalid request: args_preview is too large.")
        expires = _instant(body["expires_at"], "expires_at")

        def command(connection, actor):
            now = datetime.now(UTC)
            if not _stamp(now) < expires <= _stamp(now + MAX_APPROVAL_LIFETIME):
                raise StoreError("Invalid request: expires_at must be within 7 days from now.")
            _, link, _, tool = self._usable(connection, actor, project_id, body)
            self._check_request(connection, actor, project_id, body["owner_decision_request_id"])
            labels = self._labels(connection, actor, project_id, body)
            row = {
                "approval_id": _new_id("mcpappr"),
                "org_id": actor["org_id"],
                "project_id": project_id,
                "run_id": body["run_id"],
                "call_id": _new_id("mcpcall"),
                "agent_principal_id": actor["id"],
                "connection_id": link["connection_id"],
                "connector_id": link["connector_id"],
                "exposed_name": tool["exposed_name"],
                "args_sha256": body["args_sha256"],
                "args_preview_json": preview,
                "snapshot_id": tool["snapshot_id"],
                "tool_sha256": tool["tool_sha256"],
                "effect_class": body["effect_class"],
                "taint_labels_json": _json(sorted(labels)),
                "required_approver_id": link["owner_principal_id"],
                "owner_decision_request_id": body["owner_decision_request_id"],
                "status": "pending",
                "expires_at": expires,
                "created_at": _stamp(now),
            }
            _insert(connection, "mcp_call_approvals", row)
            self._record(
                connection, actor, "call_approval_requested", _approval_event(row), project_id
            )
            stored = self._approval(connection, actor, project_id, row["approval_id"])
            return 201, self._approval_view(stored)

        return self._run(
            principal, key, f"/projects/{project_id}/agent-tool-approvals", body,
            lambda c, a: self._agent(c, a, project_id), command,
        )  # fmt: skip

    @staticmethod
    def _check_request(connection, actor, project_id, request_id) -> None:
        """The linked inbox request must be the agent's own, in this project."""
        if request_id is None:
            return
        found = connection.execute(
            "SELECT 1 FROM owner_decision_requests "
            "WHERE request_id=? AND org_id=? AND project_id=? AND requested_by=?",
            (request_id, actor["org_id"], project_id, actor["id"]),
        ).fetchone()
        if found is None:
            raise NotFound("Owner decision request was not found.")

    def get_call_approval(self, principal, project_id: str, approval_id: str) -> dict[str, Any]:
        """For a person, or for the agent that asked."""

        def guard(connection, actor):
            if actor["role"] == "human":
                self._project(connection, actor, project_id)
            else:
                self._agent(connection, actor, project_id)

        def reader(connection, actor):
            row = self._approval(connection, actor, project_id, approval_id)
            if actor["role"] != "human" and row["agent_principal_id"] != actor["id"]:
                raise NotFound("MCP call approval was not found.")
            return self._approval_view(row)

        return self._read(principal, guard, reader)

    def list_call_approvals(self, principal, project_id: str, *, status=None, limit=50,
                            cursor=None):  # fmt: skip
        conditions: dict[str, Any] = {"status=?": status}
        if status in ("pending", "approved"):
            conditions["expires_at>?"] = _now()
        elif status == "expired":
            conditions = {
                "(status='expired' OR (status IN ('pending', 'approved') AND expires_at<=?))": (
                    _now()
                )
            }
        return self._listing(
            principal, "approvals", "mcp_call_approvals", "approval_id", conditions, limit,
            cursor, self._approval_view, project_id,
        )  # fmt: skip

    def decide_call_approval(self, principal, project_id: str, approval_id: str, key: str,
                             payload: Any):  # fmt: skip
        """A person approves or denies the exact arguments they read. For a personal connection
        only its own person decides, and nobody decides their own call."""
        body = _given(DecideCallApproval, payload)

        def guard(connection, actor):
            self._project(connection, actor, project_id)
            if actor["role"] == "human":
                require_decision_actor(dict(actor), forbidden=Forbidden)

        def command(connection, actor):
            row = self._approval(connection, actor, project_id, approval_id)
            needed = row["required_approver_id"]
            code = approval_refusal(
                Decision(
                    Outcome.REQUIRE_APPROVAL, APPROVAL_REQUIRED, (),
                    required_approver=ApproverKind.DELEGATOR if needed else ApproverKind.OWNER,
                    required_approver_id=needed,
                ),
                # Every person's credential is an owner's; an agent's is neither.
                Decider(actor["id"], actor["role"], actor["role"] == "human"),
                row["agent_principal_id"],
            )  # fmt: skip
            if code is not None:
                raise McpRefused(code, "this principal may not decide this call.")
            status = self._approval_view(row)["status"]
            if status == "expired":
                raise McpRefused(APPROVAL_EXPIRED, "the approval was not given in time.")
            if status != "pending":
                raise McpRefused(STATE_CONFLICT, f"the approval is already {status}.")
            if row["args_sha256"] != body["expected_args_sha256"]:
                raise McpRefused(DIGEST_MISMATCH, "the digest is not of this call's arguments.")
            _update(
                connection, "mcp_call_approvals", "approval_id", approval_id,
                status="approved" if body["decision"] == "approve" else "denied",
                decided_by=actor["id"], decided_at=_now(), decision_reason=body["reason"],
            )  # fmt: skip
            after = self._approval(connection, actor, project_id, approval_id)
            if after["owner_decision_request_id"] is not None:
                from .owner_inbox import settle_linked_request

                settle_linked_request(
                    connection, actor, after["owner_decision_request_id"],
                    f"The call was {after['status']} ({approval_id}).",
                )  # fmt: skip
            self._record(connection, actor, "call_approval_decided", {
                **_approval_event(after), "status": after["status"],
            }, project_id)  # fmt: skip
            return 200, self._approval_view(after)

        path = f"/projects/{project_id}/agent-tool-approvals/{approval_id}/decide"
        return self._run(principal, key, path, body, guard, command)

    def _use_approval(self, connection, actor, project_id, call) -> str:
        """Use an approval up for exactly this call; its ``call_id``."""
        row = self._approval(connection, actor, project_id, call["approval_id"])
        status = self._approval_view(row)["status"]
        refused = {
            "pending": (APPROVAL_REQUIRED, "nobody has approved the call yet."),
            "denied": (APPROVAL_DENIED, "the approver denied the call."),
            "expired": (APPROVAL_EXPIRED, "the approval was not used in time."),
            "consumed": (APPROVAL_ALREADY_USED, "the approval was already used."),
        }.get(status)
        if refused is not None:
            raise McpRefused(*refused)
        for name in ("agent_principal_id", "run_id", "connection_id", "exposed_name",
                     "args_sha256", "snapshot_id", "tool_sha256", "effect_class"):  # fmt: skip
            if row[name] != call[name]:
                raise McpRefused(APPROVAL_MISMATCH, f"another {name} was approved.")
        # The write lock is held, so no other call can have used it since it was read.
        _update(connection, "mcp_call_approvals", "approval_id", row["approval_id"],
                status="consumed", consumed_at=_now())  # fmt: skip
        return row["call_id"]

    # -- calls --------------------------------------------------------------------------------
    def _usable(self, connection, actor, project_id, body):
        """The grant, connection, connector and tool policy of a call, if all are still in use.

        The connection comes from the grant and the pin from the policy, never from the caller.
        This repeats what may change after ``evaluate_call``; it does not replace it."""
        grant = self._grant(connection, actor, project_id, body["grant_id"])
        if grant["agent_principal_id"] != actor["id"]:
            raise NotFound("MCP grant was not found.")
        if grant["status"] != "active":
            raise McpRefused(GRANT_REVOKED, "the grant is revoked.")
        if grant["expires_at"] <= _now():
            raise McpRefused(GRANT_EXPIRED, "the grant has expired.")
        link = self._connection(connection, actor, grant["connection_id"])
        connector = self._connector(connection, actor, grant["connector_id"])
        if link["state"] != "active":
            raise McpRefused(CONNECTION_NOT_ACTIVE, f"the connection is {link['state']}.")
        code = connector_state_refusal(connector["state"], body["effect_class"])
        if code is not None:
            raise McpRefused(code, f"the connector is {connector['state']}.")
        tool = connection.execute(
            "SELECT * FROM mcp_tool_policies WHERE org_id=? AND connector_id=? AND exposed_name=?",
            (actor["org_id"], grant["connector_id"], body["exposed_name"]),
        ).fetchone()
        if tool is None or not tool["enabled"] or not _selects(grant, tool):
            raise McpRefused(TOOL_NOT_ALLOWED, "the tool is disabled or not granted.")
        if tool["quarantined"]:
            raise McpRefused(CONNECTOR_QUARANTINED, "the tool awaits review.")
        effect = EffectClass(body["effect_class"])
        if effect < EffectClass(tool["effect_class"]):
            raise McpRefused(TOOL_NOT_ALLOWED, "the call was evaluated below the tool's class.")
        if effect > EffectClass(grant["max_effect_class"]):
            raise McpRefused(EFFECT_ABOVE_CEILING, "the grant does not reach this effect.")
        owner = link["owner_principal_id"]
        if owner is not None:
            if effect is EffectClass.DESTRUCTIVE_OR_FINANCIAL:
                raise McpRefused(USER_DELEGATED_UNAVAILABLE, "not on a personal connection.")
            if not _has_access(connection, actor["org_id"], project_id, owner):
                raise McpRefused(DELEGATOR_ACCESS_LOST, "its person no longer has access.")
        return grant, link, connector, dict(tool)

    @staticmethod
    def _stored_labels(connection, org_id, project_id, run_root_id) -> frozenset[str]:
        rows = connection.execute(
            "SELECT label FROM mcp_run_taint WHERE run_root_id=? AND org_id=? AND project_id=?",
            (run_root_id, org_id, project_id),
        )
        return normalize_labels([row["label"] for row in rows])

    @staticmethod
    def _expect_own_run(connection, actor, project_id, run_root_id) -> None:
        """Refuse, before anything is sent, a call whose result could not be labelled because
        another tenant or project labelled the same run id."""
        foreign = connection.execute(
            "SELECT 1 FROM mcp_run_taint WHERE run_root_id=? AND (org_id<>? OR project_id<>?)",
            (run_root_id, actor["org_id"], project_id),
        ).fetchone()
        if foreign is not None:
            raise McpRefused(STATE_CONFLICT, "the run id cannot be used here.")

    def _labels(self, connection, actor, project_id, body) -> frozenset[str]:
        stored = self._stored_labels(connection, actor["org_id"], project_id, body["run_root_id"])
        return inherit_labels(stored, body["taint_labels"])

    @staticmethod
    def _ledger_by_key(connection, org_id, project_id, key):
        return connection.execute(
            "SELECT * FROM mcp_call_ledger WHERE project_id=? AND idempotency_key=? AND org_id=?",
            (project_id, key, org_id),
        ).fetchone()

    @staticmethod
    def _check_replay(row, actor, body) -> None:
        same = (row["acting_agent_id"], row["tool_name"], row["args_sha256"]) == (
            actor["id"], body["exposed_name"], body["args_sha256"],
        )  # fmt: skip
        if not same:
            raise McpRefused(IDEMPOTENCY_KEY_REUSED, "the key was used for another call.")

    def replayed_call(self, principal, project_id: str, key: str, payload: Any):
        """The call already recorded under this key with its result, or ``None``. The same key
        with another tool, arguments or agent is refused."""
        body = _given(CallIntent, payload)

        def reader(connection, actor):
            row = self._ledger_by_key(connection, actor["org_id"], project_id, key)
            if row is None:
                return None
            self._check_replay(row, actor, body)
            return _view(row)

        return self._read(principal, lambda c, a: self._agent(c, a, project_id), reader)

    def recorded_call(self, principal, project_id: str, key: str, exposed_name: str,
                      args_sha256: str) -> dict[str, Any] | None:  # fmt: skip
        """``replayed_call`` by the key, tool and arguments alone, before a grant is chosen."""
        body = {"exposed_name": exposed_name, "args_sha256": args_sha256}

        def reader(connection, actor):
            row = self._ledger_by_key(connection, actor["org_id"], project_id, key)
            if row is None:
                return None
            self._check_replay(row, actor, body)
            return _view(row)

        return self._read(principal, lambda c, a: self._agent(c, a, project_id), reader)

    def key_recorded(self, principal, project_id: str, key: str) -> bool:
        """Whether the calling agent already recorded a call under this key."""

        def reader(connection, actor):
            row = self._ledger_by_key(connection, actor["org_id"], project_id, key)
            return row is not None and row["acting_agent_id"] == actor["id"]

        return self._read(principal, lambda c, a: self._agent_of(c, a, project_id), reader)

    def _agent_of(self, connection, actor, project_id) -> None:
        """An agent of the project. Whether it holds the scope is for the caller to decide."""
        if actor["role"] != "agent":
            raise Forbidden("Only an enrolled agent makes MCP calls.")
        self._project(connection, actor, project_id)

    def call_records(
        self, principal, project_id: str, exposed_name: str, *, run_id: str, run_root_id: str,
        args_sha256: str, run_context: Callable[[sqlite3.Connection, Any], Any],
    ) -> dict[str, Any]:  # fmt: skip
        """Everything one decision about a call reads, from one snapshot of the database.

        ``candidates`` are the calling agent's own grants in this project that select the tool.
        When none of them is live the newest ended one is given, so that the refusal can say why.
        ``run`` is what ``run_context`` read on the same connection. A missing ``mcp_tools`` scope
        shows in ``scopes``; it does not raise."""

        def reader(connection, actor):
            org = actor["org_id"]
            scope = connection.execute(
                "SELECT * FROM external_agent_scopes WHERE credential_id=?",
                (actor["credential_id"],),
            ).fetchone()
            found: dict[str, Any] = {
                "org_id": org,
                "agent_id": actor["id"],
                "scopes": frozenset(() if scope is None else json.loads(scope["actions_json"])),
                "enrolled_destination": None if scope is None else scope["destination"],
                "presented_destination": actor.get("agent_destination"),
                "labels": self._stored_labels(connection, org, project_id, run_root_id),
                "run": run_context(connection, actor),
                "tool": None, "connector": None, "snapshot": None, "baseline": None,
                "candidates": [], "earlier": [], "approvals": [],
            }  # fmt: skip
            tool = connection.execute(
                "SELECT * FROM mcp_tool_policies WHERE org_id=? AND exposed_name=?",
                (org, exposed_name),
            ).fetchone()
            if tool is None:
                return found
            connector = self._connector(connection, actor, tool["connector_id"])
            approved = self._approved(connection, tool["connector_id"])
            _, floor, generic = self._policy_baseline(connector, tool["upstream_name"])
            grants = [
                row
                for row in connection.execute(
                    "SELECT * FROM mcp_grants WHERE org_id=? AND project_id=? AND "
                    "agent_principal_id=? AND connector_id=? ORDER BY created_at, grant_id",
                    (org, project_id, actor["id"], tool["connector_id"]),
                )
                if _selects(row, tool)
            ]
            now = _now()
            live = [row for row in grants if row["status"] == "active" and row["expires_at"] > now]
            for row in live or grants[-1:]:
                link = self._connection(connection, actor, row["connection_id"])
                owner = link["owner_principal_id"]
                found["candidates"].append({
                    "grant": grant_record(row),
                    "connection": link,
                    "calls_today": self._calls_today(connection, row["grant_id"]),
                    "delegator_has_access": None if owner is None
                    else _has_access(connection, org, project_id, owner),
                })  # fmt: skip
            mine = (org, project_id, actor["id"], exposed_name, args_sha256)
            found |= {
                "tool": dict(tool),
                "connector": connector,
                "snapshot": None if approved is None else dict(approved),
                "baseline": {"catalog_floor": floor, "generic": generic},
                "policies": self._policy_names(connection, tool["connector_id"]),
                "earlier": [dict(row) for row in connection.execute(
                    "SELECT call_id, outcome, effect_class FROM mcp_call_ledger WHERE org_id=? "
                    "AND project_id=? AND acting_agent_id=? AND tool_name=? AND args_sha256=? "
                    "AND run_root_id=? AND outcome<>'refused' ORDER BY created_at, call_id",
                    (*mine, run_root_id),
                )],
                "approvals": [self._approval_view(row) for row in connection.execute(
                    "SELECT * FROM mcp_call_approvals WHERE org_id=? AND project_id=? "
                    "AND agent_principal_id=? AND exposed_name=? AND args_sha256=? AND run_id=? "
                    "ORDER BY created_at DESC, approval_id DESC",
                    (*mine, run_id),
                )],
            }  # fmt: skip
            return found

        return self._read(principal, lambda c, a: self._agent_of(c, a, project_id), reader)

    @staticmethod
    def _policy_names(connection, connector_id) -> dict[str, str]:
        """Upstream names and the names a person gave them, which a snapshot does not record."""
        return {
            row["upstream_name"]: row["exposed_name"]
            for row in connection.execute(
                "SELECT upstream_name, exposed_name FROM mcp_tool_policies WHERE connector_id=?",
                (connector_id,),
            )
        }

    def connector_source(self, principal, connector_id: str,
                         connection_id: str | None = None) -> dict[str, Any]:  # fmt: skip
        """What a health check or sync of a connector needs: its record, approved snapshot and
        the connection to sign in with. Without ``connection_id`` that is a service connection; a
        personal one is used only when its own person names it."""

        def reader(connection, actor):
            connector = self._connector(connection, actor, connector_id)
            if connection_id is not None:
                link = self._connection(connection, actor, connection_id)
                if link["connector_id"] != connector_id or link["owner_principal_id"] not in (
                    None, actor["id"],
                ):  # fmt: skip
                    raise NotFound("MCP connection was not found.")
            else:
                row = connection.execute(
                    "SELECT * FROM mcp_connections WHERE org_id=? AND connector_id=? "
                    "AND state='active' AND owner_principal_id IS NULL "
                    "ORDER BY created_at DESC, connection_id LIMIT 1",
                    (actor["org_id"], connector_id),
                ).fetchone()
                link = None if row is None else dict(row)
            approved = self._approved(connection, connector_id)
            return {
                "connector": connector,
                "connection": link,
                "snapshot": None if approved is None else dict(approved),
                "policies": self._policy_names(connection, connector_id),
            }

        return self._read(principal, self._member, reader)

    def offered_tools(self, principal, connector_id: str) -> dict[str, Any]:
        """The approved snapshot of a connector in use with the policies that may be offered:
        enabled, not quarantined and pinned to exactly that snapshot. For a person."""

        def reader(connection, actor):
            connector = self._connector(connection, actor, connector_id)
            code = connector_state_refusal(connector["state"], EffectClass.READ_ONLY)
            if code is not None:
                raise McpRefused(code, f"the connector is {connector['state']}.")
            approved = self._approved(connection, connector_id)
            if approved is None:
                raise McpRefused(STATE_CONFLICT, "the connector has no approved snapshot.")
            rows = self._offered_policies(connection, connector_id, approved)
            return {
                "connector": connector,
                "snapshot": dict(approved),
                "policies": [dict(row) for row in rows],
            }

        return self._read_as_person(principal, reader)

    def granted_tools(self, principal, project_id: str) -> list[dict[str, Any]]:
        """What the calling agent may be offered in this project, one entry for each connector in
        the shape of ``offered_tools``: only tools that a live grant of its own selects, over a
        connection in use. Being offered a tool is not yet permission to call it."""

        def reader(connection, actor):
            grants: dict[str, list[Any]] = {}
            for row in connection.execute(
                "SELECT g.* FROM mcp_grants g JOIN mcp_connections c "
                "ON c.connection_id=g.connection_id AND c.org_id=g.org_id "
                "WHERE g.org_id=? AND g.project_id=? AND g.agent_principal_id=? "
                "AND g.status='active' AND g.expires_at>? AND c.state='active' "
                "ORDER BY g.connector_id, g.grant_id",
                (actor["org_id"], project_id, actor["id"], _now()),
            ):
                grants.setdefault(row["connector_id"], []).append(row)
            offers = []
            for connector_id, held in grants.items():
                connector = self._connector(connection, actor, connector_id)
                approved = self._approved(connection, connector_id)
                if approved is None or connector_state_refusal(
                    connector["state"], EffectClass.READ_ONLY
                ):
                    continue
                policies = [
                    dict(row)
                    for row in self._offered_policies(connection, connector_id, approved)
                    if any(_selects(grant, row) for grant in held)
                ]
                if policies:
                    offers.append({
                        "connector": _pick(connector, "connector_id", "slug", "display_name",
                                           "kind"),
                        "snapshot": _pick(dict(approved), "snapshot_id", "seq", "tools_json",
                                          "upstream_catalog_sha256"),
                        "policies": policies,
                    })  # fmt: skip
            return offers

        return self._read(principal, lambda c, a: self._agent(c, a, project_id), reader)

    @staticmethod
    def _offered_policies(connection, connector_id, approved):
        return connection.execute(
            "SELECT * FROM mcp_tool_policies WHERE connector_id=? AND snapshot_id=? "
            "AND enabled=1 AND quarantined=0 ORDER BY exposed_name",
            (connector_id, approved["snapshot_id"]),
        )

    def record_denied_call(self, principal, project_id: str, key: str, payload: Any):
        """Audit a refusal that the ledger has no place for, such as a missing ``mcp_tools``
        scope. ``payload`` holds ids, digests and the code only."""
        about = _pick(payload, "run_id", "run_root_id", "tool_name", "args_sha256", "refusal_code")

        def command(connection, actor):
            self._audit(connection, actor, "mcp.call_denied", "denied", about,
                        project_id=project_id)  # fmt: skip
            return 200, about

        return self._run(
            principal, key, f"/projects/{project_id}/mcp-calls/denied", about,
            lambda c, a: self._agent_of(c, a, project_id), command,
        )  # fmt: skip

    def egress_sessions(self, principal, since: str, until: str) -> list[dict[str, Any]]:
        """When the broker was at work for each connector: calls, and recorded handshakes, that
        overlap the period. ``connected`` says that a connection was certainly made."""
        begin, end = _instant(since, "since"), _instant(until, "until")

        def reader(connection, actor):
            org = actor["org_id"]
            endpoints = {
                row["connector_id"]: urlsplit(row["endpoint_url"])
                for row in connection.execute(
                    "SELECT connector_id, endpoint_url FROM mcp_connectors WHERE org_id=?", (org,)
                )
            }
            found = [
                {"kind": "call", "id": row["call_id"], "connector_id": row["connector_id"],
                 "started_at": row["started_at"], "finished_at": row["finished_at"],
                 "connected": row["egress_host"] is not None}
                for row in connection.execute(
                    "SELECT * FROM mcp_call_ledger WHERE org_id=? AND connector_id IS NOT NULL "
                    "AND idempotency_mode IS NOT NULL AND started_at<=? "
                    "AND (finished_at IS NULL OR finished_at>=?) ORDER BY started_at, call_id",
                    (org, end, begin),
                )
            ]  # fmt: skip
            for row in connection.execute(
                "SELECT cursor, payload_json FROM operator_audit_events WHERE org_id=? "
                "AND event_type='mcp.connector_session' "
                "AND json_extract(payload_json,'$.started_at')<=? "
                "AND json_extract(payload_json,'$.finished_at')>=? ORDER BY cursor",
                (org, end, begin),
            ):
                about = json.loads(row["payload_json"])
                found.append({"kind": "handshake", "id": str(row["cursor"]),
                              "connected": about["ok"],
                              **_pick(about, "connector_id", "started_at",
                                      "finished_at")})  # fmt: skip
            return [
                {
                    **item,
                    "host": endpoints[item["connector_id"]].hostname,
                    "port": endpoints[item["connector_id"]].port or 443,
                }
                for item in found
                if item["connector_id"] in endpoints
            ]

        return self._read_as_person(principal, reader)

    def record_call_intent(self, principal, project_id: str, key: str | None, payload: Any):
        """Record a call before it is sent; ``{"call": ..., "replayed": ...}``.

        Send only when ``replayed`` is false. A replay answers with the call as it stands now and
        its result. ``key`` may be left out only for a read."""
        body = _given(CallIntent, payload)
        if key is None and body["effect_class"] != EffectClass.READ_ONLY:
            raise StoreError("Invalid request: a call that writes needs an idempotency key.")
        if key is not None:
            found = self.replayed_call(principal, project_id, key, body)
            if found is not None:
                return 200, {"call": found, "replayed": True}
        written: list[str] = []

        def command(connection, actor):
            if key is not None:
                other = self._ledger_by_key(connection, actor["org_id"], project_id, key)
                if other is not None:  # another agent recorded it since
                    raise McpRefused(IDEMPOTENCY_KEY_REUSED, "the key was used for another call.")
            row = self._intent(connection, actor, project_id, key, body)
            _insert(connection, "mcp_call_ledger", row)
            _update(connection, "mcp_connectors", "connector_id", row["connector_id"],
                    last_used_at=row["started_at"])  # fmt: skip
            self._record(connection, actor, "call_intent", _call_event(row), project_id)
            written.append(row["call_id"])
            return 201, {"call_id": row["call_id"]}

        request = {name: body[name] for name in ("exposed_name", "args_sha256")}
        status, answer = self._run(
            principal, key or _new_id("mcp-read"), f"/projects/{project_id}/mcp-calls", request,
            lambda c, a: self._agent(c, a, project_id), command,
        )  # fmt: skip
        call = self._own_call(principal, project_id, answer["call_id"])
        # A second request that waited for the first one's lock ran no command of its own.
        return (status if written else 200), {"call": call, "replayed": not written}

    def _intent(self, connection, actor, project_id, key, body) -> dict[str, Any]:
        grant, link, connector, tool = self._usable(connection, actor, project_id, body)
        if (body["snapshot_id"], body["tool_sha256"]) != (tool["snapshot_id"], tool["tool_sha256"]):
            raise McpRefused(DIGEST_MISMATCH, "the tool was pinned again since the call was made.")
        if self._calls_today(connection, grant["grant_id"]) >= grant["max_calls_per_day"]:
            raise McpRefused(GRANT_QUOTA_EXCEEDED, "the grant's daily quota is used.")
        owner, behalf = link["owner_principal_id"], body["on_behalf_of_principal_id"]
        reads = body["effect_class"] == EffectClass.READ_ONLY
        if owner is not None and behalf is not None and behalf != owner:
            raise McpRefused(DELEGATOR_MISMATCH, "the run is on behalf of someone else.")
        if owner is not None and behalf is None and not (reads and grant["allow_unattended"]):
            raise McpRefused(UNATTENDED_NOT_GRANTED, "nobody is present for this call.")
        self._expect_own_run(connection, actor, project_id, body["run_root_id"])
        labels = self._labels(connection, actor, project_id, body)
        call_id = _new_id("mcpcall")
        if body["approval_id"] is not None:
            call_id = self._use_approval(connection, actor, project_id, {
                **body, "agent_principal_id": actor["id"], "connection_id": link["connection_id"],
            })  # fmt: skip
        elif (
            body["effect_class"] == EffectClass.DESTRUCTIVE_OR_FINANCIAL
            or (not reads and (owner is not None or connector["kind"] == ConnectorKind.CUSTOM))
            or taint_approval_rules(labels, body["effect_class"], link["connection_id"])
        ):
            # These are never relaxed, and taint may have been added since the call was evaluated.
            raise McpRefused(APPROVAL_REQUIRED, "a person must approve this call first.")
        now = _now()
        return {
            "call_id": call_id,
            "org_id": actor["org_id"],
            "project_id": project_id,
            "run_id": body["run_id"],
            "run_root_id": body["run_root_id"],
            "acting_agent_id": actor["id"],
            "delegating_user_id": grant["delegating_user_id"],
            "on_behalf_of_principal_id": behalf,
            "connection_principal_kind": link["principal_kind"],
            "connector_id": link["connector_id"],
            "connection_id": link["connection_id"],
            "grant_id": grant["grant_id"],
            "tool_name": tool["exposed_name"],
            "upstream_tool_name": tool["upstream_name"],
            "snapshot_id": tool["snapshot_id"],
            "tool_sha256": tool["tool_sha256"],
            "args_sha256": body["args_sha256"],
            "idempotency_key": key,
            "idempotency_mode": tool["idempotency_mode"],
            "effect_class": body["effect_class"],
            "taint_labels_json": _json(sorted(labels)),
            "approval_id": body["approval_id"],
            "outcome": "intent",
            "started_at": now,
            "created_at": now,
        }

    def _call(self, connection, actor, project_id, call_id):
        row = self._find(connection, "mcp_call_ledger", "call_id", call_id, actor["org_id"],
                         "MCP call", project_id)  # fmt: skip
        if actor["role"] != "human" and row["acting_agent_id"] != actor["id"]:
            raise NotFound("MCP call was not found.")
        return row

    def _own_call(self, principal, project_id, call_id) -> dict[str, Any]:
        return self._read(
            principal,
            lambda c, a: self._agent(c, a, project_id),
            lambda c, a: _view(self._call(c, a, project_id, call_id)),
        )

    def complete_call(self, principal, project_id: str, call_id: str, payload: Any):
        """Record how a call ended, once, for the agent that made it or a person.

        ``refused`` is for a call stopped after its intent and before it was sent. Every other
        outcome taints the run in this same transaction, as the result may have reached it.
        ``outcome_unknown`` is final here too: record it only when no resend will settle it."""
        body = _given(CompleteCall, payload)
        if (body["outcome"] == "refused") != (body["refusal_code"] is not None):
            raise StoreError("Invalid request: refusal_code goes with a refused call.")
        _check_code(body["refusal_code"])
        result = None if body["result"] is None else _json(body["result"])
        if result is not None and body["outcome"] == "refused":
            raise StoreError("Invalid request: a refused call has no result.")
        if result is not None and len(result.encode()) > MAX_RESULT_BYTES:
            raise StoreError("Invalid request: the result is too large.")
        ended = {
            "outcome": body["outcome"],
            "refusal_code": body["refusal_code"],
            "result_json": result,
            "result_sha256": None
            if result is None
            else hashlib.sha256(result.encode()).hexdigest(),
            **{name: body[name] for name in ("egress_host", "request_bytes", "response_bytes")},
        }

        def guard(connection, actor):
            if actor["role"] == "human":
                _person(actor)
                self._project(connection, actor, project_id)
            else:
                self._agent(connection, actor, project_id)

        def command(connection, actor):
            row = self._call(connection, actor, project_id, call_id)
            if row["outcome"] != "intent":
                raise McpRefused(INVALID_TRANSITION, f"the call already {row['outcome']}.")
            _update(connection, "mcp_call_ledger", "call_id", call_id, **ended, finished_at=_now())
            if body["outcome"] != "refused":
                tool = connection.execute(
                    "SELECT data_class_out FROM mcp_tool_policies WHERE org_id=? "
                    "AND exposed_name=?",
                    (row["org_id"], row["tool_name"]),
                ).fetchone()
                labels = result_labels(
                    row["connection_id"], row["connection_principal_kind"],
                    None if tool is None else tool["data_class_out"],
                )  # fmt: skip
                self._add_taint(connection, row, row["run_root_id"], labels, call_id)
            after = self._call(connection, actor, project_id, call_id)
            self._record(connection, actor, "call_completed", _call_event(after), project_id)
            return 200, _view(after, without=("result_json",))

        # The same report again is answered from the record; another one reaches the refusal.
        return self._run(
            principal, f"complete-{canonical_digest(ended)}",
            f"/projects/{project_id}/mcp-calls/{call_id}/complete", ended, guard, command,
        )  # fmt: skip

    def record_refused_call(self, principal, project_id: str, key: str, payload: Any):
        """Record a call that was refused before it was sent. It does not take the call's
        idempotency key: the same call may still be made, for example once it is approved."""
        body = _given(RefusedCall, payload)
        _check_code(body["refusal_code"])

        def command(connection, actor):
            known: dict[str, Any] = {}
            if body["grant_id"] is not None:
                grant = self._grant(connection, actor, project_id, body["grant_id"])
                if grant["agent_principal_id"] != actor["id"]:
                    raise NotFound("MCP grant was not found.")
                link = self._connection(connection, actor, grant["connection_id"])
                known = {
                    "grant_id": grant["grant_id"],
                    "delegating_user_id": grant["delegating_user_id"],
                    "connector_id": grant["connector_id"],
                    "connection_id": grant["connection_id"],
                    "connection_principal_kind": link["principal_kind"],
                }
            now = _now()
            stored = self._stored_labels(
                connection, actor["org_id"], project_id, body["run_root_id"]
            )
            row = {
                "call_id": _new_id("mcpcall"),
                "org_id": actor["org_id"],
                "project_id": project_id,
                "run_id": body["run_id"],
                "run_root_id": body["run_root_id"],
                "acting_agent_id": actor["id"],
                "on_behalf_of_principal_id": body["on_behalf_of_principal_id"],
                **known,
                "tool_name": body["exposed_name"],
                "args_sha256": body["args_sha256"],
                "effect_class": body["effect_class"],
                "taint_labels_json": _json(sorted(stored)),
                "outcome": "refused",
                "refusal_code": body["refusal_code"],
                "started_at": now,
                "finished_at": now,
                "created_at": now,
            }
            _insert(connection, "mcp_call_ledger", row)
            after = self._call(connection, actor, project_id, row["call_id"])
            self._record(connection, actor, "call_refused", _call_event(after), project_id)
            return 201, _view(after)

        return self._run(
            principal, key, f"/projects/{project_id}/mcp-calls/refused", body,
            lambda c, a: self._agent(c, a, project_id), command,
        )  # fmt: skip

    def list_calls(self, principal, project_id: str, *, agent_id=None, person_id=None,
                   connector_id=None, outcome=None, limit=50, cursor=None):  # fmt: skip
        """The ledger, newest first, for the root owner only. ``person_id`` finds calls made with
        that person's account or on their behalf. Results are left out; ``result_sha256`` names
        them."""

        def view(row):
            return _view(row, without=("result_json",))

        return self._listing(
            principal, "calls", "mcp_call_ledger", "call_id",
            {
                "acting_agent_id=?": agent_id,
                "? IN (delegating_user_id, on_behalf_of_principal_id)": person_id,
                "connector_id=?": connector_id,
                "outcome=?": outcome,
            },
            limit, cursor, view, project_id, self._read_call_audit,
        )  # fmt: skip

    # -- run taint ----------------------------------------------------------------------------
    @staticmethod
    def _add_taint(connection, owner, run_root_id, labels, source_call_id) -> list[str]:
        """Add labels to a run; the ones that were new. ``owner`` names its tenant and project."""
        now, added = _now(), []
        tenant = (owner["org_id"], owner["project_id"])
        for label in sorted(normalize_labels(labels)):
            held = connection.execute(
                "SELECT 1 FROM mcp_run_taint "
                "WHERE run_root_id=? AND label=? AND org_id=? AND project_id=?",
                (run_root_id, label, *tenant),
            ).fetchone()
            if held is not None:
                continue
            try:
                _insert(connection, "mcp_run_taint", {
                    "org_id": tenant[0], "project_id": tenant[1], "run_root_id": run_root_id,
                    "label": label, "source_call_id": source_call_id, "set_at": now,
                    "created_at": now,
                })  # fmt: skip
            except sqlite3.IntegrityError:
                # The key names no tenant, so another one's row is in the way. This label cannot
                # be recorded here, so the run must not go on unlabelled.
                raise McpRefused(STATE_CONFLICT, "the run id cannot be used here.") from None
            added.append(label)
        return added

    def add_run_taint(self, principal, project_id: str, run_root_id: str, key: str, labels: Any):
        """Add labels a run inherits, from a parent run or a note it read. None is ever removed."""
        wanted = sorted(normalize_labels(labels))

        def command(connection, actor):
            owner = {"org_id": actor["org_id"], "project_id": project_id}
            added = self._add_taint(connection, owner, run_root_id, wanted, None)
            if added:
                self._record(connection, actor, "run_tainted", {
                    "run_root_id": run_root_id, "labels": added,
                }, project_id)  # fmt: skip
            held = self._stored_labels(connection, actor["org_id"], project_id, run_root_id)
            return 200, {"run_root_id": run_root_id, "labels": sorted(held), "added": added}

        if not isinstance(run_root_id, str) or IDENTIFIER.fullmatch(run_root_id) is None:
            raise StoreError("Invalid request: run_root_id.")
        return self._run(
            principal, key, f"/projects/{project_id}/mcp-run-taint/{run_root_id}", wanted,
            lambda c, a: self._agent(c, a, project_id), command,
        )  # fmt: skip

    def run_taint(self, principal, project_id: str, run_root_id: str) -> frozenset[str]:
        def guard(connection, actor):
            if actor["role"] == "human":
                self._project(connection, actor, project_id)
            else:
                self._agent(connection, actor, project_id)

        return self._read(
            principal, guard,
            lambda c, a: self._stored_labels(c, a["org_id"], project_id, run_root_id),
        )  # fmt: skip


# -- small rules ------------------------------------------------------------------------------

_DATA_ORDER = ("public", "private_derived", "private")


def _loosened(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """The fields of a policy change that allow more, or claim less, than before."""
    found = {
        "effect_class": EffectClass(after["effect_class"]) < EffectClass(before["effect_class"]),
        "approval_rule": (before["approval_rule"], after["approval_rule"])
        == ("default", "owner_relaxed"),
        "idempotency_mode": after["idempotency_mode"] not in ("none", before["idempotency_mode"]),
        "data_class_out": _DATA_ORDER.index(after["data_class_out"])
        < _DATA_ORDER.index(before["data_class_out"]),
        "cost_class": (before["cost_class"], after["cost_class"]) == ("metered_provider", "free"),
    }
    return [name for name, loosens in found.items() if loosens]


def _secret(secret: Mapping[str, Any] | None) -> dict[str, Any]:
    if secret is None:
        return {}
    expires = secret["secret_expires_at"]
    return {
        **secret,
        "secret_expires_at": None if expires is None else _instant(expires, "secret_expires_at"),
    }


def _state_digest(state: Any, nonce: Any) -> str:
    for value in (state, nonce):
        if not isinstance(value, str) or not value.isascii() or not 32 <= len(value) <= 512:
            raise McpRefused(OAUTH_FLOW_INVALID, "the sign-in is unknown, used or expired.")
    # Digests of a fixed length, so that no other pair joins to the same bytes.
    parts = (hashlib.sha256(value.encode()).digest() for value in (state, nonce))
    return hashlib.sha256(b"".join(parts)).hexdigest()


def _selects(grant: Mapping[str, Any], tool: Mapping[str, Any]) -> bool:
    """A grant names tools, or a class: every tool with that recorded effect class."""
    if grant["tool_names_json"] is not None:
        return tool["exposed_name"] in json.loads(grant["tool_names_json"])
    return grant["tool_class"] == tool["effect_class"]


def _has_access(connection, org_id, project_id, person_id) -> bool:
    """Whether a person is still enrolled with access to the project. An expired session is not
    lost access; a revoked one is."""
    return (
        connection.execute(
            "SELECT 1 FROM principals p JOIN credentials c ON c.principal_id=p.id "
            "WHERE p.id=? AND p.org_id=? AND p.role='human' AND p.revoked_at IS NULL "
            "AND c.revoked_at IS NULL AND (c.project_id IS NULL OR c.project_id=?)",
            (person_id, org_id, project_id),
        ).fetchone()
        is not None
    )


def _check_code(code: str | None) -> None:
    if code is not None and code not in REFUSAL_CODES:
        raise StoreError("Invalid request: refusal_code is not a known code.")


# Events carry ids, digests and decisions: never arguments, results or account labels.
def _pick(row: Mapping[str, Any], *names: str) -> dict[str, Any]:
    return {name: dict(row).get(name) for name in names}


def _grant_event(row: Mapping[str, Any]) -> dict[str, Any]:
    return _pick(row, "grant_id", "agent_principal_id", "connection_id", "connector_id",
                 "max_effect_class", "max_calls_per_day", "terms_sha256", "expires_at")  # fmt: skip


def _approval_event(row: Mapping[str, Any]) -> dict[str, Any]:
    return _pick(row, "approval_id", "call_id", "run_id", "connection_id", "exposed_name",
                 "effect_class", "args_sha256", "tool_sha256", "expires_at")  # fmt: skip


def _call_event(row: Mapping[str, Any]) -> dict[str, Any]:
    return _pick(row, "call_id", "run_id", "grant_id", "connection_id", "connector_id",
                 "tool_name", "effect_class", "args_sha256", "approval_id", "outcome",
                 "refusal_code", "result_sha256")  # fmt: skip


__all__ = [
    "McpConnectorStore",
    "McpRefused",
    "admission_digest",
    "grant_record",
    "grant_terms",
]
