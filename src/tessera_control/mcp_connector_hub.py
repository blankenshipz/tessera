"""The MCP connector hub as its HTTP routes offer it: records shaped for the clients, who may see
and decide what, tests of a server, and signing in.

``McpConnectorStore`` keeps the records and applies the rules of each change. This adds:

* **Tiers.** The *owner* is the root owner, who alone registers, admits and revokes connectors,
  reviews their snapshots, sets their tool policies and registers connections that do not sign in
  with OAuth. Any other person sees and changes only personal connections of their own, the grants
  on them and the approvals they must give. What someone may not see does not exist
  (``NotFound``); a decision that is not theirs is refused with a code. Who owns a connection,
  grant or approval never changes, so checking it before the command is safe.
* **Views.** Every answer names its fields one by one. No secret metadata, account hash, sign-in
  state or result leaves this module. Text from a server or an account stays untrusted data.
* **The broker.** Testing, signing in and revoking upstream need the broker process. Without it,
  or when it does not offer an operation, they say so; nothing is reported that did not happen.

Operations asked of the broker beside ``capture_snapshot``, each naming a sealed secret only by
reference. A broker that does not know one refuses it, and that refusal is what the caller sees:

``oauth_begin``     ``{connector, oauth, flow_ref, redirect_uri}`` to ``{client_id,
                    code_challenge, scopes}``. The broker keeps the PKCE verifier.
``oauth_exchange``  ``{connector, oauth, flow_ref, redirect_uri, code, secret_ref}`` to the
                    fields of ``OAuthExchange``. The broker seals the tokens.
``revoke_secret``   ``{connector, oauth, secret_ref}`` to ``{upstream_revocation}``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit

from .mcp_broker_adapter import _broker_source, _digest_key, sync_connector
from .mcp_broker_client import BROKER_UNAVAILABLE, BrokerFailure, McpBrokerWire
from .mcp_catalog import get_entry
from .mcp_connector_store import (
    OAUTH_FLOW_INVALID,
    STATE_CONFLICT,
    UPSTREAM_REVOCATION,
    CreateConnector,
    McpConnectorStore,
    McpRefused,
    OAuthExchange,
    Revoke,
    RevokeConnector,
    _given,
    _now,
    _view,
    admission_digest,
)
from .mcp_grant_rules import OWNER_ONLY
from .mcp_idempotency import IDEMPOTENCY_KEY_REUSED
from .mcp_sign_in_cookie import CALLBACK_PATH, cookie_name, new_nonce
from .store import NotFound, StoreError, canonical_digest

LOGGER = logging.getLogger(__name__)

OAUTH_UNAVAILABLE = "oauth_unavailable"
OAUTH_REDIRECT_UNAVAILABLE = "oauth_redirect_unavailable"
APPROVAL_RULE_UNSUPPORTED = "approval_rule_unsupported"
MAX_SNAPSHOTS = 100

# The clients' names of the approval rules, and the recorded ones.
_RULES = {"default": "default", "relaxed": "owner_relaxed"}
_RULE_NAMES = {recorded: name for name, recorded in _RULES.items()}

_JOINED = """SELECT t.*, k.display_name AS connector_name, l.principal_kind AS link_kind,
    l.owner_principal_id, e.label AS owner_display_name
    FROM {table} t
    LEFT JOIN mcp_connectors k ON k.connector_id=t.connector_id AND k.org_id=t.org_id
    LEFT JOIN mcp_connections l ON l.connection_id=t.connection_id AND l.org_id=t.org_id
    LEFT JOIN enrolled_people e ON e.principal_id=l.owner_principal_id AND e.org_id=l.org_id"""


def no_broker(_line: bytes) -> bytes:
    """The exchange of a control plane that was started without a broker."""
    raise BrokerFailure(BROKER_UNAVAILABLE, "no MCP broker is configured", request_sent=False)


def redirect_uri(origin: str) -> str:
    """The callback address under an origin: HTTPS, or plain HTTP on loopback."""
    parts = urlsplit(origin)
    local = parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")
    extra = parts.username or parts.password or parts.query or parts.fragment
    if (
        not (parts.scheme == "https" or local)
        or not parts.hostname
        or extra
        or parts.path not in ("", "/")
    ):
        raise ValueError("the sign-in origin must be https://HOST, or http:// on loopback")
    return f"{parts.scheme}://{parts.netloc}{CALLBACK_PATH}"


def _some(row: Mapping[str, Any], *names: str) -> dict[str, Any]:
    return {name: row[name] for name in names}


def _declared_tool(tool: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": tool["upstream_name"],
        **_some(tool, "description", "description_truncated", "input_schema", "output_schema"),
        "annotations": tool["annotations"],
    }


class McpConnectorHub(McpConnectorStore):
    """``broker`` reaches the broker process; ``origin`` is where browsers reach the callback."""

    def __init__(self, state_dir: Any, broker: McpBrokerWire | None = None,
                 origin: str | None = None) -> None:  # fmt: skip
        super().__init__(state_dir)
        self.broker = broker or McpBrokerWire(no_broker)
        self._redirect_uri = None if origin is None else redirect_uri(origin)

    # -- shared -----------------------------------------------------------------------------
    def _lines(self, connection, table, column, conditions, offset, limit):
        """One page, newest first, and where the next one starts. ``conditions`` maps an SQL
        condition with one ``?`` to its value; one whose value is ``None`` is left out."""
        used = {text: value for text, value in conditions.items() if value is not None}
        rows = connection.execute(
            f"{_JOINED.format(table=table)} WHERE {' AND '.join(used)} "
            f"ORDER BY t.created_at DESC, t.{column} DESC LIMIT ? OFFSET ?",
            (*used.values(), limit + 1, offset),
        ).fetchall()
        following = offset + limit if len(rows) > limit else None
        return [_view(row) for row in rows[:limit]], following

    def _own(self, actor) -> str | None:
        """Whose records the caller is limited to; ``None`` for the owner."""
        return None if self._is_root_owner(actor) else actor["id"]

    def _visible_link(self, connection, actor, connection_id) -> dict[str, Any]:
        link = self._connection(connection, actor, connection_id)
        if self._own(actor) not in (None, link["owner_principal_id"]):
            raise NotFound("MCP connection was not found.")
        return link

    def _earlier(self, principal, key, method, path) -> tuple[str, dict[str, Any]] | None:
        """The request digest and answer recorded under this key, if there is one."""

        def reader(connection, actor):
            return connection.execute(
                "SELECT request_digest, response_json FROM idempotency WHERE principal_id=? "
                "AND org_id=? AND idempotency_key=? AND method=? AND path=?",
                (actor["id"], actor["org_id"], key, method, path),
            ).fetchone()

        row = self._read_as_person(principal, reader)
        return None if row is None else (row["request_digest"], json.loads(row["response_json"]))

    # -- connectors ---------------------------------------------------------------------------
    @staticmethod
    def _connector_record(row: Mapping[str, Any]) -> dict[str, Any]:
        """``admission_digest`` is what was admitted or, before that, what an admission of the
        record as it stands must name."""
        oauth = json.loads(row["oauth_metadata_json"] or "{}")
        handshake = json.loads(row["last_handshake_json"] or "null")
        return {
            **_some(row, "connector_id", "slug", "display_name", "kind", "catalog_key", "state",
                    "state_reason", "endpoint_url", "auth_mode", "egress_policy_sha256",
                    "admitted_by", "admitted_at", "last_used_at", "created_at", "updated_at"),
            "revision": row["row_version"],
            "oauth_authorization_endpoint": oauth.get("authorization_url"),
            "egress_destinations": json.loads(row["egress_policy_json"]),
            "admission_digest": row["admission_digest"] or admission_digest(row),
            "last_handshake": None if handshake is None else {
                "ok": handshake["ok"], "at": handshake["at"], "error": handshake["error_code"],
                "protocol_version": handshake["protocol_version"],
            },
        }  # fmt: skip

    def _tool_records(self, connection, connector) -> list[dict[str, Any]]:
        """The approved tools with their policies, or what waits for a first approval. A tool
        nobody set a policy for is shown at its starting class and is not enabled."""
        connector_id = connector["connector_id"]
        shown = self._approved(connection, connector_id) or self._pending(connection, connector_id)
        declared = {} if shown is None else {
            tool["upstream_name"]: tool for tool in json.loads(shown["tools_json"])
        }  # fmt: skip
        policies = {
            row["upstream_name"]: row
            for row in connection.execute(
                "SELECT * FROM mcp_tool_policies WHERE connector_id=? ORDER BY exposed_name",
                (connector_id,),
            )
        }
        found = []
        for name in (*declared, *(name for name in policies if name not in declared)):
            tool, policy = declared.get(name), policies.get(name)
            terms = policy or self._policy_baseline(connector, name)[0]
            found.append({
                "upstream_name": name,
                "exposed_name": (policy or tool)["exposed_name"],
                "description": None if tool is None else tool["description"],
                "status": "not_declared" if tool is None else tool["status"],
                **_some(terms, "effect_class", "idempotency_mode", "data_class_out", "cost_class"),
                "approval_rule": _RULE_NAMES[terms["approval_rule"]],
                "policy_set": policy is not None,
                "enabled": policy is not None and bool(policy["enabled"]),
                "quarantined": policy is not None and bool(policy["quarantined"]),
            })  # fmt: skip
        return found

    def connectors(self, principal) -> dict[str, Any]:
        def reader(connection, actor):
            rows = connection.execute(
                "SELECT * FROM mcp_connectors WHERE org_id=? ORDER BY created_at DESC, "
                "connector_id DESC",
                (actor["org_id"],),
            )
            return {"connectors": [self._connector_record(row) for row in rows]}

        return self._read_as_person(principal, reader)

    def connector(self, principal, connector_id: str) -> dict[str, Any]:
        def reader(connection, actor):
            row = self._connector(connection, actor, connector_id)
            return {**self._connector_record(row), "tools": self._tool_records(connection, row)}

        return self._read_as_person(principal, reader)

    def register(self, principal, key: str, body: Mapping[str, Any]):
        """A catalog entry signs in with OAuth where it can; a custom server never does."""
        if body["kind"] == "catalog":
            entry = get_entry(body["catalog_key"])
            if entry is None:
                raise StoreError("Invalid request: catalog_key names no catalog entry.")
            modes = [str(mode) for mode in entry.auth_modes]
            mode = "oauth_pkce" if "oauth_pkce" in modes else modes[0]
            wanted = {**body, "auth_mode": mode}
        else:
            hosts = [f"{item['host']}:{item['port']}" for item in body["egress_destinations"]]
            wanted = {k: v for k, v in body.items() if k != "egress_destinations"}
            wanted["egress_hosts"] = hosts
        status, made = self.create_connector(principal, key, _given(CreateConnector, wanted))
        return status, self.connector(principal, made["connector_id"])

    def admit(self, principal, connector_id: str, key: str, body: Mapping[str, Any]):
        status, _ = self.admit_connector(principal, connector_id, key, {
            "expected_row_version": body["expected_revision"],
            "admission_digest": body["expected_admission_digest"],
        })  # fmt: skip
        return status, self.connector(principal, connector_id)

    def set_policies(self, principal, connector_id: str, key: str, body: Mapping[str, Any]):
        if any(tool["approval_rule"] not in _RULES for tool in body["tools"]):
            raise McpRefused(
                APPROVAL_RULE_UNSUPPORTED,
                "no stricter rule than default is recorded; raise the effect class instead.",
            )
        status, done = self.set_tool_policies(principal, connector_id, key, {
            "expected_row_version": body["expected_revision"],
            "confirm_loosening": body["confirm_loosening"] or False,
            "tools": [
                {**tool, "approval_rule": _RULES[tool["approval_rule"]]} for tool in body["tools"]
            ],
        })  # fmt: skip
        return status, {
            "connector_id": connector_id,
            "revision": done["row_version"],
            "tools": [
                {
                    **_some(row, "upstream_name", "exposed_name", "effect_class",
                            "idempotency_mode", "enabled", "quarantined", "loosened"),
                    "approval_rule": _RULE_NAMES[row["approval_rule"]],
                }
                for row in done["tool_policies"]
            ],
        }  # fmt: skip

    # -- snapshots and tests ------------------------------------------------------------------
    @staticmethod
    def _snapshot_record(row: Mapping[str, Any]) -> dict[str, Any]:
        """The tools are given for the snapshots a review compares: the approved and pending."""
        about = json.loads(row["server_info_json"])
        record = {
            **_some(row, "snapshot_id", "connector_id", "seq", "status", "captured_at",
                    "reviewed_by", "reviewed_at", "upstream_catalog_sha256", "protocol_version"),
            "server_info": about["server_info"],
            "oauth_metadata_sha256": about["oauth_metadata_digest"],
            "tls_host_set": about["tls_host_set"],
        }  # fmt: skip
        if row["status"] in ("approved", "pending_review"):
            record["tools"] = [_declared_tool(tool) for tool in json.loads(row["tools_json"])]
        return record

    def snapshots(self, principal, connector_id: str) -> dict[str, Any]:
        """The approved snapshot and the newest others."""

        def reader(connection, actor):
            self._connector(connection, actor, connector_id)
            rows = connection.execute(
                "SELECT * FROM (SELECT * FROM mcp_tool_snapshots WHERE org_id=? AND "
                "connector_id=? ORDER BY status='approved' DESC, seq DESC LIMIT ?) "
                "ORDER BY seq DESC",
                (actor["org_id"], connector_id, MAX_SNAPSHOTS),
            )
            return {"snapshots": [self._snapshot_record(row) for row in rows]}

        return self._read_as_person(principal, reader)

    def review(self, principal, connector_id: str, snapshot_id: str, key: str, body):
        status, _ = self.review_snapshot(principal, connector_id, snapshot_id, key, body)
        row = self._read_as_person(
            principal, lambda c, a: self._snapshot(c, a, connector_id, snapshot_id)
        )
        return status, self._snapshot_record(row)

    def test(self, principal, connector_id: str, key: str, connection_id: str | None):
        """Handshake and tool list, compared with what was approved. No tool is called.

        ``ok`` is false when the server or the broker did not answer properly; ``error`` is a code
        and never the server's text. The same key answers from the record."""
        path = f"/mcp-connectors/{connector_id}/test"
        request = {"connection_id": connection_id}
        earlier = self._earlier(principal, key, "POST", path)
        if earlier is None:
            found = sync_connector(
                self, self.broker, principal, connector_id, key,
                connection_id=connection_id, before_admission=True,
            )  # fmt: skip
            snapshot = found["snapshot"] or {}
            outcome = {
                "ok": found["ok"], "error": found["error_code"], "state": found["state"],
                "snapshot_id": snapshot.get("snapshot_id"),
                "snapshot_status": snapshot.get("status"), "drift": snapshot.get("drift"),
            }  # fmt: skip
        else:
            digest, outcome = earlier
            if digest != canonical_digest({"request": request}):
                raise McpRefused(IDEMPOTENCY_KEY_REUSED, "the key was used for another test.")

        def command(connection, actor):
            self._connector(connection, actor, connector_id)
            self._record(connection, actor, "connector_tested", {
                "connector_id": connector_id, "ok": outcome["ok"], "error_code": outcome["error"],
                "snapshot_id": outcome["snapshot_id"],
            })  # fmt: skip
            return 200, outcome

        status, outcome = self._as_person(principal, key, path, request, command)
        if outcome["snapshot_id"] is None:
            return status, {**outcome, "server_info": None, "protocol_version": None, "tools": None}
        row = self.get_snapshot(principal, connector_id, outcome["snapshot_id"])
        return status, {
            **outcome,
            "server_info": row["server_info"]["server_info"],
            "protocol_version": row["protocol_version"],
            "tools": [_some(_declared_tool(tool), "name", "description") for tool in row["tools"]],
        }

    # -- connections --------------------------------------------------------------------------
    @staticmethod
    def _connection_record(row: Mapping[str, Any]) -> dict[str, Any]:
        return _some(
            row, "connection_id", "connector_id", "principal_kind", "owner_principal_id",
            "owner_display_name", "state", "external_account_label", "granted_scopes",
            "secret_expires_at", "created_at", "confirmed_at", "revoked_at",
        )  # fmt: skip

    def _link_record(self, principal, connection_id: str) -> dict[str, Any]:
        def reader(connection, actor):
            wanted = {"t.org_id=?": actor["org_id"], "t.connection_id=?": connection_id}
            ((row,), _) = self._lines(connection, "mcp_connections", "connection_id", wanted, 0, 1)
            return self._connection_record(row)

        return self._read_as_person(principal, reader)

    def connections(self, principal, *, connector_id=None, offset=0, limit=100):
        """``pending_flow`` is a finished sign-in that waits for the caller's confirmation. Only
        the person who started it sees it."""

        def reader(connection, actor):
            rows, following = self._lines(
                connection, "mcp_connections", "connection_id",
                {"t.org_id=?": actor["org_id"], "t.connector_id=?": connector_id,
                 "t.owner_principal_id=?": self._own(actor)}, offset, limit,
            )  # fmt: skip
            found = []
            for row in rows:
                flow = connection.execute(
                    "SELECT * FROM mcp_oauth_flows WHERE connection_id=? AND status='exchanged' "
                    "ORDER BY consumed_at DESC LIMIT 1",
                    (row["connection_id"],),
                ).fetchone()
                if flow is not None and flow["initiating_principal_id"] == actor["id"]:
                    row["pending_flow"] = _some(
                        flow, "flow_id", "external_account_label", "initiating_principal_id"
                    )
                found.append(
                    {**self._connection_record(row), "pending_flow": row.get("pending_flow")}
                )
            return {"connections": found, "next_offset": following}

        listed = self._read_as_person(principal, reader)
        self.record_lapsed()
        return listed

    def _owner_connects(self, principal) -> None:
        """Only the root owner registers a connection without a sign-in, whatever its kind."""

        def check(connection, actor):
            if self._own(actor) is not None:
                raise McpRefused(OWNER_ONLY, "only the owner registers a connection.")

        self._read_as_person(principal, check)

    def add_connection(self, principal, key: str, body: Mapping[str, Any]):
        """A pending connection of a connector that does not sign in with OAuth. It names a sealed
        secret by its metadata; no secret is taken, checked or opened here."""
        self._owner_connects(principal)
        status, made = self.create_connection(principal, key, body)
        return status, self._link_record(principal, made["connection_id"])

    def confirm_account(self, principal, connection_id: str, key: str, body: Mapping[str, Any]):
        self._owner_connects(principal)
        status, _ = self.confirm_connection(principal, connection_id, key, body)
        return status, self._link_record(principal, connection_id)

    def _repeated_revocation(self, principal, key, path, model, body) -> str | None:
        """What was observed upstream when this same revocation was recorded, so that repeating it
        contacts nobody. Another request under the key is refused."""
        earlier = self._earlier(principal, key, "POST", path)
        if earlier is None:
            return None
        for seen in UPSTREAM_REVOCATION:
            request = _given(model, {**body, "upstream_revocation": seen})
            if canonical_digest({"request": request}) == earlier[0]:
                return seen
        raise McpRefused(IDEMPOTENCY_KEY_REUSED, "the key was used for another revocation.")

    def _revoke_upstream(self, principal, key, connector, link) -> str:
        """Ask the broker to revoke and destroy one secret; what was observed.

        The connection is taken out of use first: a slow provider must not keep it alive."""
        if link["secret_version"] is None:
            return "not_attempted"
        if link["state"] == "active":
            self.move_connection(
                principal, link["connection_id"],
                _digest_key("mcp-revoking", key, link["connection_id"]),
                {"state": "reauth_required", "reason": "revocation_started"},
            )  # fmt: skip
        oauth = connector["auth_mode"] == "oauth_pkce"
        try:
            seen = self.broker.request("revoke_secret", {
                **_broker_source(connector, link),
                "oauth": json.loads(connector["oauth_metadata_json"] or "null"),
            }).get("upstream_revocation")  # fmt: skip
        except BrokerFailure as failure:
            LOGGER.warning("the MCP broker did not revoke a secret: %s", failure.code)
            seen = None
        if seen in UPSTREAM_REVOCATION:
            return seen
        # A static token has nothing to revoke at the provider through a protocol.
        return "failed" if oauth else "not_attempted"

    def end_connection(self, principal, connection_id: str, key: str, body: Mapping[str, Any]):
        def reader(connection, actor):
            link = self._visible_link(connection, actor, connection_id)
            return link, self._connector(connection, actor, link["connector_id"])

        link, connector = self._read_as_person(principal, reader)
        path = f"/mcp-connections/{connection_id}/revoke"
        seen = self._repeated_revocation(principal, key, path, Revoke, body)
        if seen is None and link["state"] != "revoked":
            seen = self._revoke_upstream(principal, key, connector, link)
        status, done = self.revoke_connection(
            principal, connection_id, key, {**body, "upstream_revocation": seen or "not_attempted"}
        )
        return status, {
            **self._link_record(principal, connection_id),
            **_some(done, "revoked_grants", "upstream_revocation"),
        }

    def end_connector(self, principal, connector_id: str, key: str, body: Mapping[str, Any]):
        wanted = {"reason": body["reason"], "expected_row_version": body["expected_revision"]}

        def reader(connection, actor):
            self._root_owner(actor)  # before the broker is asked to revoke anyone's secret
            links = connection.execute(
                "SELECT * FROM mcp_connections WHERE org_id=? AND connector_id=? "
                "AND state<>'revoked' ORDER BY created_at, connection_id",
                (actor["org_id"], connector_id),
            )
            return self._connector(connection, actor, connector_id), [dict(row) for row in links]

        connector, links = self._read_as_person(principal, reader)
        path = f"/mcp-connectors/{connector_id}/revoke"
        seen = self._repeated_revocation(principal, key, path, RevokeConnector, wanted)
        if seen is None:
            if connector["state"] != "revoked":
                self._expect_version(connector, body["expected_revision"])
            each = {self._revoke_upstream(principal, key, connector, link) for link in links}
            seen = next((s for s in ("failed", "succeeded") if s in each), "not_attempted")
        status, done = self.revoke_connector(
            principal, connector_id, key, {**wanted, "upstream_revocation": seen}
        )
        return status, {
            **self.connector(principal, connector_id),
            **_some(done, "revoked_connections", "revoked_grants", "upstream_revocation"),
        }

    @property
    def callback_is_https(self) -> bool:
        return (self._redirect_uri or "").startswith("https://")

    # -- signing in ---------------------------------------------------------------------------
    def start_sign_in(self, principal, connector_id: str, key: str, body: Mapping[str, Any]):
        """Where the person signs in. The address holds the one-time ``state``, which is not kept,
        so it is given once: the same key again is refused, and a new sign-in is started.

        The third value is the name and value of the cookie that only the caller's browser gets.
        The callback does nothing without it."""
        kind, connection_id = body["principal_kind"], body["connection_id"]

        def reader(connection, actor):
            connector = self._connector(connection, actor, connector_id)
            if connector["auth_mode"] != "oauth_pkce":
                raise McpRefused(STATE_CONFLICT, "this connector does not sign in with OAuth.")
            if connector["state"] not in ("active", "degraded"):
                raise McpRefused(STATE_CONFLICT, f"the connector is {connector['state']}.")
            if connection_id is not None:
                link = self._visible_link(connection, actor, connection_id)
                if link["connector_id"] != connector_id:
                    raise NotFound("MCP connection was not found.")
                if link["principal_kind"] != kind:
                    raise StoreError("Invalid request: principal_kind is not the connection's.")
            elif kind == "service_account" and self._own(actor) is not None:
                raise McpRefused(OWNER_ONLY, "only the owner connects a service account.")
            return connector

        connector = self._read_as_person(principal, reader)
        if self._redirect_uri is None:
            raise McpRefused(
                OAUTH_REDIRECT_UNAVAILABLE, "no address is configured for the provider's reply."
            )
        oauth = json.loads(connector["oauth_metadata_json"])
        state, nonce = secrets.token_urlsafe(32), new_nonce()
        try:
            begun = self.broker.request("oauth_begin", {
                "connector": _broker_source(connector, None)["connector"],
                "oauth": oauth,
                "flow_ref": hashlib.sha256(state.encode()).hexdigest(),
                "redirect_uri": self._redirect_uri,
            })  # fmt: skip
        except BrokerFailure as failure:
            raise McpRefused(
                OAUTH_UNAVAILABLE, f"the MCP broker cannot start a sign-in ({failure.code})."
            ) from None
        client, scopes = begun.get("client_id"), begun.get("scopes")
        if not isinstance(client, str) or not client or not isinstance(scopes, list):
            raise McpRefused(OAUTH_UNAVAILABLE, "the MCP broker gave no usable sign-in.")
        target = (
            {"principal_kind": kind} if connection_id is None else {"connection_id": connection_id}
        )
        status, flow = self.start_oauth_flow(principal, key, state, nonce, {
            "connector_id": connector_id, "code_challenge": begun.get("code_challenge"),
            "redirect_uri": self._redirect_uri, "requested_scopes": scopes, **target,
        })  # fmt: skip
        query = {
            "response_type": "code",
            "client_id": client,
            "redirect_uri": self._redirect_uri,
            "state": state,
            "code_challenge": begun["code_challenge"],
            "code_challenge_method": "S256",
            "resource": connector["endpoint_url"],
            **({"scope": " ".join(scopes)} if scopes else {}),
        }
        return (
            status,
            {
                **_some(flow, "flow_id", "connection_id", "connector_id", "expires_at"),
                "authorization_url": f"{oauth['authorization_url']}?{urlencode(query)}",
            },
            (cookie_name(state), nonce),
        )

    def finish_sign_in(self, state: Any, code: Any, error: Any, nonce: str | None) -> None:
        """What a provider's reply leads to. It says nothing to the caller, who is not signed in;
        the person sees the account when they refresh their connections, and confirms it. A reply
        in another browser than the one that started (``nonce``) uses nothing up."""
        try:
            flow = self.consume_oauth_state(state, nonce)
        except StoreError:
            return
        try:
            if error is not None or not isinstance(code, str) or not 1 <= len(code) <= 4096:
                raise McpRefused(OAUTH_FLOW_INVALID, "the provider gave no code.")
            exchanged = self._exchange_code(flow, state, code)
            self.record_oauth_exchange(flow["flow_id"], exchanged)
        except Exception as problem:  # noqa: BLE001 - its text could quote the code
            LOGGER.warning("an MCP sign-in was not completed: %s", type(problem).__name__)
            try:
                self.fail_oauth_flow(flow["flow_id"])
            except StoreError:
                pass  # already recorded as failed

    def _exchange_code(self, flow, state: str, code: str) -> dict[str, Any]:
        with self._system() as connection:
            link = dict(connection.execute(
                "SELECT * FROM mcp_connections WHERE connection_id=?", (flow["connection_id"],)
            ).fetchone())  # fmt: skip
            connector = dict(connection.execute(
                "SELECT * FROM mcp_connectors WHERE connector_id=?", (flow["connector_id"],)
            ).fetchone())  # fmt: skip
        version = (link["secret_version"] or 0) + 1
        answer = _given(OAuthExchange, self.broker.request("oauth_exchange", {
            **_broker_source(connector, {**link, "secret_version": version}),
            "oauth": json.loads(connector["oauth_metadata_json"]),
            "flow_ref": hashlib.sha256(state.encode()).hexdigest(),
            "redirect_uri": flow["redirect_uri"],
            "code": code,
        }))  # fmt: skip
        if answer["secret"]["secret_version"] != version:
            raise StoreError("The broker sealed another secret version.")
        return answer

    def confirm_sign_in(self, principal, flow_id: str, key: str, body: Mapping[str, Any]):
        status, link = self.confirm_oauth_flow(principal, flow_id, key, body)
        return status, self._link_record(principal, link["connection_id"])

    # -- grants -------------------------------------------------------------------------------
    @staticmethod
    def _grant_record(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            **_some(row, "grant_id", "project_id", "agent_principal_id", "connection_id",
                    "connector_id", "tool_names", "tool_class", "max_effect_class",
                    "allow_unattended", "max_calls_per_day", "delegating_user_id", "granted_by",
                    "terms_sha256", "status", "created_at", "expires_at", "revoked_at",
                    "revoked_by", "revoke_reason"),
            "expired": row["expires_at"] <= _now(),
        }  # fmt: skip

    def grants(self, principal, project_id: str, *, connection_id=None, status=None, offset=0,
               limit=100):  # fmt: skip
        def reader(connection, actor):
            rows, following = self._lines(
                connection, "mcp_grants", "grant_id",
                {"t.org_id=?": actor["org_id"], "t.project_id=?": project_id,
                 "t.connection_id=?": connection_id, "t.status=?": status,
                 "t.delegating_user_id=?": self._own(actor)}, offset, limit,
            )  # fmt: skip
            return {"grants": [self._grant_record(row) for row in rows], "next_offset": following}

        return self._read_as_person(principal, reader, project_id)

    def add_grant(self, principal, project_id: str, key: str, body: Mapping[str, Any]):
        def check(connection, actor):
            link = self._connection(connection, actor, body["connection_id"])
            if link["owner_principal_id"] is None and self._own(actor) is not None:
                raise McpRefused(OWNER_ONLY, "only the owner grants a service connection.")

        self._read_as_person(principal, check, project_id)
        status, made = self.create_grant(principal, project_id, key, body)
        return status, self._grant_record(made)

    def end_grant(self, principal, project_id: str, grant_id: str, key: str, body):
        def check(connection, actor):
            row = self._grant(connection, actor, project_id, grant_id)
            if self._own(actor) not in (None, row["delegating_user_id"]):
                raise NotFound("MCP grant was not found.")

        self._read_as_person(principal, check, project_id)
        status, done = self.revoke_grant(principal, project_id, grant_id, key, body)
        return status, self._grant_record(done)

    # -- approvals and calls ------------------------------------------------------------------
    def _approval_record(self, row: Mapping[str, Any]) -> dict[str, Any]:
        lapsed = row["status"] in ("pending", "approved") and row["expires_at"] <= _now()
        return {
            **_some(row, "approval_id", "project_id", "run_id", "call_id", "agent_principal_id",
                    "connector_id", "connector_name", "connection_id", "owner_principal_id",
                    "owner_display_name", "exposed_name", "effect_class", "args_preview",
                    "args_sha256", "taint_labels", "required_approver_id", "decided_by",
                    "decided_at", "decision_reason", "created_at", "expires_at"),
            "connection_principal_kind": row["link_kind"],
            "delegating_user_id": row["owner_principal_id"],
            "status": "expired" if lapsed else row["status"],
        }  # fmt: skip

    def approvals(self, principal, project_id: str, *, status="pending", offset=0, limit=100):
        conditions: dict[str, Any] = {"t.status=?": status}
        if status in ("pending", "approved"):
            conditions["t.expires_at>?"] = _now()
        elif status == "expired":
            conditions = {"(t.status='expired' OR (t.status IN ('pending', 'approved') "
                          "AND t.expires_at<=?))": _now()}  # fmt: skip

        def reader(connection, actor):
            rows, following = self._lines(
                connection, "mcp_call_approvals", "approval_id",
                {"t.org_id=?": actor["org_id"], "t.project_id=?": project_id, **conditions,
                 "t.required_approver_id=?": self._own(actor)}, offset, limit,
            )  # fmt: skip
            found = [self._approval_record(row) for row in rows]
            return {"approvals": found, "next_offset": following}

        listed = self._read_as_person(principal, reader, project_id)
        self.record_lapsed()
        return listed

    def decide(self, principal, project_id: str, approval_id: str, key: str, body):
        """An approval of a service connection's call is the owner's. The store refuses anyone
        but its own person for a personal one, and an agent for either."""

        def check(connection, actor):
            row = self._approval(connection, actor, project_id, approval_id)
            if row["required_approver_id"] is None and self._own(actor) is not None:
                raise McpRefused(OWNER_ONLY, "only the owner may decide this call.")

        self._read_as_person(principal, check, project_id)
        status, _ = self.decide_call_approval(principal, project_id, approval_id, key, body)

        def reader(connection, actor):
            wanted = {"t.org_id=?": actor["org_id"], "t.approval_id=?": approval_id}
            ((row,), _) = self._lines(connection, "mcp_call_approvals", "approval_id", wanted, 0, 1)
            return self._approval_record(row)

        return status, self._read_as_person(principal, reader, project_id)

    def calls(self, principal, project_id: str, *, agent_id=None, person_id=None,
              connector_id=None, outcome=None, offset=0, limit=100):  # fmt: skip
        """The ledger, refusals included, for the root owner only. It names arguments and results
        only by digest."""

        def reader(connection, actor):
            rows, following = self._lines(
                connection, "mcp_call_ledger", "call_id",
                {"t.org_id=?": actor["org_id"], "t.project_id=?": project_id,
                 "t.acting_agent_id=?": agent_id,
                 "? IN (t.delegating_user_id, t.on_behalf_of_principal_id)": person_id,
                 "t.connector_id=?": connector_id, "t.outcome=?": outcome}, offset, limit,
            )  # fmt: skip
            found = [
                _some(row, "call_id", "project_id", "run_id", "run_root_id", "acting_agent_id",
                      "on_behalf_of_principal_id", "delegating_user_id",
                      "connection_principal_kind", "owner_principal_id", "owner_display_name",
                      "connector_id", "connector_name", "connection_id", "grant_id", "approval_id",
                      "tool_name", "upstream_tool_name", "effect_class", "taint_labels",
                      "args_sha256", "result_sha256", "outcome", "refusal_code", "egress_host",
                      "request_bytes", "response_bytes", "started_at", "finished_at")
                for row in rows
            ]  # fmt: skip
            return {"calls": found, "next_offset": following}

        return self._read_call_audit(principal, reader, project_id)


__all__ = ["CALLBACK_PATH", "McpConnectorHub", "no_broker", "redirect_uri"]
