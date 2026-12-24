"""Start-time refusal of an owner principal's token on agent-side entry points (ADR 0202).

An agent-side process acts with its own ``agent`` credential, never the owner's. Before it binds,
ticks or writes anything, it asks the control plane who its configured token is (one ``GET /me``)
and refuses to start when the answer is a root owner, a person's session, any human-role
credential, or no usable answer at all. The server cannot catch this case itself: a request made
with the owner's token genuinely authenticates as the owner.

The answer must positively identify an agent: role ``agent`` and a kind in
:data:`AGENT_CREDENTIAL_KINDS`. ``worker`` is not one: a worker credential has the worker audience,
so ``GET /me`` never answers it, and no guarded entry point runs with one. An empty, partial or
unknown reply is ``agent_token_unverified``. The control plane always sends ``credential_id``; when
the key is present it must be a non-empty string. A reply without the key is still accepted on role
and kind alone, because existing clients' test doubles answer with only those two fields; the id is
not used for the decision, so its absence cannot make an owner or a person look like an agent.

A second deviation, for the same reason: the reasoning runtime's older test doubles answer every
unmatched path, ``GET /me`` included, with one authority-grant document. A reply with no identity
field at all (:data:`IDENTITY_FIELDS`) and the complete grant shape is accepted as such a double.
This cannot let an owner or a person through: the control plane builds every ``/me`` reply in one
place (``Store._credential_response``), which always sends ``role`` and ``kind``, for every
credential, and never sends grant fields. A reply with either key, whatever its value, is judged on
role and kind only, and the owner and person check comes first. What the rule does give up is a
refusal when something that is not the control plane's ``/me`` answers with a grant document; that
says nothing about whose token it is. Remove the rule once those doubles answer ``/me`` themselves.

The refusal carries only a fixed reason code, never the token or the control plane's reply. Every
guarded entry point exits with :data:`EXIT_CREDENTIAL_REFUSED` (78, ``EX_CONFIG``).

This module is neutral: it imports nothing from any Tessera package, so both the control package
(the A2A peer) and the agent package can share one guard without an import cycle.
"""

from __future__ import annotations

import asyncio
import sys

OWNER_CREDENTIAL_KINDS = frozenset({"local_owner", "human_session"})
AGENT_CREDENTIAL_KINDS = frozenset({"agent"})
IDENTITY_FIELDS = frozenset({"role", "kind", "credential_id", "principal_id"})
OWNER_CREDENTIAL_REFUSED = "owner_credential_refused"
AGENT_TOKEN_UNVERIFIED = "agent_token_unverified"
AGENT_TOKEN_MISSING = "agent_token_missing"
EXIT_CREDENTIAL_REFUSED = 78


class AgentCredentialRefused(Exception):
    """The configured token is not a usable agent credential; ``code`` is a fixed reason code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


WHOAMI_PATH = "/me"
EXTERNAL_AGENT_STATUS_PATH = "/external-agent/status"
EXTERNAL_AGENT_PROVENANCE = "external_agent_caller_attested"


def _is_legacy_grant_double(me: dict) -> bool:
    """True for the grant document older test doubles answer ``/me`` with (module docstring)."""
    bounds = me.get("bounds")
    return (
        IDENTITY_FIELDS.isdisjoint(me)
        and {"revision", "epoch", "status", "effective_status", "remaining_budget_cents"} <= set(me)
        and isinstance(bounds, dict)
        and isinstance(bounds.get("subject_credential_id"), str)
        and bool(bounds["subject_credential_id"])
    )


def check_agent_credential(control) -> dict:
    """Return who ``control``'s token is when it is an agent credential, else refuse.

    ``control`` is any client with ``call(method, path)`` bound to the token being checked. The
    answer is the ``GET /me`` reply. The control plane refuses ``/me`` to an enrolled external-agent
    credential by design; when ``/me`` cannot be read, the token's own
    ``GET /external-agent/status`` is the proof instead, because that route answers only an
    agent-role credential with an enrolled external-agent scope (never an owner or a person).
    Anything else (transport, HTTP status, malformed reply) is unverified: the start fails closed
    rather than guessing.
    """
    try:
        me = control.call("GET", WHOAMI_PATH)
    except Exception:  # noqa: BLE001 - who the token is stays unknown unless the scope proves it
        return _enrolled_external_agent(control)
    if not isinstance(me, dict):
        raise AgentCredentialRefused(AGENT_TOKEN_UNVERIFIED)
    kind, role = me.get("kind"), me.get("role")
    if not isinstance(kind, str):
        kind = None  # malformed (possibly unhashable): never an allowed kind
    if kind in OWNER_CREDENTIAL_KINDS or role == "human":
        raise AgentCredentialRefused(OWNER_CREDENTIAL_REFUSED)
    if _is_legacy_grant_double(me):
        return me
    if role != "agent" or kind not in AGENT_CREDENTIAL_KINDS:
        raise AgentCredentialRefused(AGENT_TOKEN_UNVERIFIED)
    if "credential_id" in me and not (isinstance(me["credential_id"], str) and me["credential_id"]):
        raise AgentCredentialRefused(AGENT_TOKEN_UNVERIFIED)
    return me


def _enrolled_external_agent(control) -> dict:
    try:
        status = control.call("GET", EXTERNAL_AGENT_STATUS_PATH)
    except Exception:  # noqa: BLE001 - neither route says who the token is: fail closed
        raise AgentCredentialRefused(AGENT_TOKEN_UNVERIFIED) from None
    if (
        not isinstance(status, dict)
        or status.get("provenance") != EXTERNAL_AGENT_PROVENANCE
        or not isinstance(status.get("credential_id"), str)
        or not status["credential_id"]
    ):
        raise AgentCredentialRefused(AGENT_TOKEN_UNVERIFIED)
    return status


def refuse_owner_credential(control, program: str) -> int | None:
    """Run :func:`check_agent_credential`; on refusal print one fixed line and return 78.

    Returns ``None`` when the credential is a plain agent credential and the start may proceed.
    ``control`` may also be an :class:`AgentCredentialRefused` already raised while building the
    client (a missing or malformed token), which is reported the same way.
    """
    try:
        if isinstance(control, AgentCredentialRefused):
            raise control
        check_agent_credential(control)
    except AgentCredentialRefused as refused:
        print(f"{program}: configuration error ({refused.code})", file=sys.stderr)
        return EXIT_CREDENTIAL_REFUSED
    return None


class AsyncWhoami:
    """Adapt an async client's ``me()`` and ``status()`` (``ControlClient``) to ``call``."""

    def __init__(self, client):
        self._reads = {WHOAMI_PATH: client.me, EXTERNAL_AGENT_STATUS_PATH: client.status}

    def call(self, method: str, path: str):
        if method != "GET" or path not in self._reads:
            raise ValueError("only the whoami reads are allowed")
        return asyncio.run(self._reads[path]())


class WhoamiEndpoint:
    """Whoami-only control client: ``GET /me`` or ``GET /external-agent/status``, nothing else.

    Built only from an explicit, credential-free control URL (TLS off-host). A missing token
    raises ``agent_token_missing``; a token with whitespace or control characters raises
    ``agent_token_unverified``. Neither the token nor any reply body is ever put in an error.
    """

    def __init__(self, control_url, token, destination=None, *, verify=True, transport=None):
        from urllib.parse import urlsplit

        if not isinstance(token, str) or not token:
            raise AgentCredentialRefused(AGENT_TOKEN_MISSING)
        if len(token) > 8192 or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
            raise AgentCredentialRefused(AGENT_TOKEN_UNVERIFIED)
        url = urlsplit(control_url) if isinstance(control_url, str) else None
        if (
            url is None
            or url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or (url.scheme == "http" and url.hostname not in {"127.0.0.1", "localhost", "::1"})
        ):
            raise AgentCredentialRefused(AGENT_TOKEN_UNVERIFIED)
        self._origin = control_url.rstrip("/")
        self._headers = {"Authorization": "Bearer " + token}
        if destination:
            self._headers["X-Agent-Destination"] = destination
        self._verify, self._transport = verify, transport

    def call(self, method: str, path: str):
        import httpx

        if method != "GET" or path not in {WHOAMI_PATH, EXTERNAL_AGENT_STATUS_PATH}:
            raise ValueError("only the whoami reads are allowed")
        with httpx.Client(
            timeout=10,
            trust_env=False,
            follow_redirects=False,
            verify=self._verify,
            transport=self._transport,
        ) as client:
            response = client.get(self._origin + path, headers=self._headers)
        if response.status_code != 200 or len(response.content) > 65536:
            raise ValueError("whoami unavailable")
        return response.json()
