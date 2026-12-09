"""Compatibility path for the shared owner-credential start guard (ADR 0202).

The guard lives in :mod:`tessera_control.agent_credential_guard` so that the control package's
A2A peer can share it without importing the agent package. This module re-exports it unchanged.
"""

from tessera_control.agent_credential_guard import (
    AGENT_TOKEN_MISSING,
    AGENT_TOKEN_UNVERIFIED,
    EXIT_CREDENTIAL_REFUSED,
    OWNER_CREDENTIAL_KINDS,
    OWNER_CREDENTIAL_REFUSED,
    AgentCredentialRefused,
    AsyncWhoami,
    WhoamiEndpoint,
    check_agent_credential,
    refuse_owner_credential,
)

__all__ = [
    "AGENT_TOKEN_MISSING",
    "AGENT_TOKEN_UNVERIFIED",
    "EXIT_CREDENTIAL_REFUSED",
    "OWNER_CREDENTIAL_KINDS",
    "OWNER_CREDENTIAL_REFUSED",
    "AgentCredentialRefused",
    "AsyncWhoami",
    "WhoamiEndpoint",
    "check_agent_credential",
    "refuse_owner_credential",
]
