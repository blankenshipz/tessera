"""The broker's side of secret custody: an interface, a truthful default and a test double.

The production envelope store implements ``EnvelopeCustodyProtocol``. Until one is supplied the
service uses ``UnavailableCustody``, which refuses every secret and never pretends to hold one.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ._json import canonical_json
from .errors import CustodyUnavailable, InvalidRequest

SERVICE_OWNER = "service"
MIN_SCANNABLE_TOKEN = 8
MAX_TOKEN_LENGTH = 16 * 1024
# The variables that name a real control state directory.
STATE_DIR_VARIABLES = ("TESSERA_STATE_DIR", "TESSERA_CONTROL_STATE_DIR")


class SecretToken:
    """A connection token. It never appears in ``repr``, ``str``, pickles or comparisons."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        # Visible ASCII only: anything else could split the Authorization header.
        if (
            not isinstance(value, str)
            or not 1 <= len(value) <= MAX_TOKEN_LENGTH
            or not all("!" <= character <= "~" for character in value)
        ):
            raise CustodyUnavailable("the connection secret is not a usable bearer token")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "SecretToken(<redacted>)"

    def __reduce__(self):
        raise TypeError("a SecretToken cannot be serialized")


@dataclass(frozen=True)
class ConnectionSecretRef:
    """Names one sealed secret version. The same four fields are the envelope's bound data."""

    org_id: str
    connection_id: str
    owner_principal_id: str
    secret_version: int

    def __post_init__(self) -> None:
        for value in (self.org_id, self.connection_id, self.owner_principal_id):
            if not isinstance(value, str) or not 1 <= len(value) <= 200:
                raise InvalidRequest("a secret reference needs non-empty identifiers")
        if type(self.secret_version) is not int or self.secret_version < 1:
            raise InvalidRequest("a secret version is a positive integer")

    def associated_data(self) -> bytes:
        """Unambiguous bytes for the AEAD, so a blob moved to another connection cannot open."""
        return canonical_json(
            [self.org_id, self.connection_id, self.owner_principal_id, self.secret_version]
        )


@runtime_checkable
class EnvelopeCustodyProtocol(Protocol):
    """Opens a sealed connection secret, or raises ``CustodyUnavailable``."""

    @property
    def available(self) -> bool: ...

    def open_secret(self, reference: ConnectionSecretRef) -> SecretToken: ...


BrokerSecretResolver = EnvelopeCustodyProtocol


class UnavailableCustody:
    """The default: no custody backend is configured, and every request says so."""

    available = False

    def open_secret(self, reference: ConnectionSecretRef) -> SecretToken:
        raise CustodyUnavailable("no secret custody backend is configured for this broker")


class InMemoryTestCustody:
    """Tests only. Refuses to exist beside a configured control state directory."""

    available = True

    def __init__(
        self,
        secrets: Mapping[ConnectionSecretRef, str],
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        environment = os.environ if environ is None else environ
        if any(environment.get(name) for name in STATE_DIR_VARIABLES):
            raise CustodyUnavailable(
                "in-memory custody is for tests and is refused with a state directory configured"
            )
        self._secrets = {reference: SecretToken(value) for reference, value in secrets.items()}

    def open_secret(self, reference: ConnectionSecretRef) -> SecretToken:
        try:
            return self._secrets[reference]
        except KeyError:
            raise CustodyUnavailable("no secret is held for this connection version") from None


__all__ = [
    "BrokerSecretResolver",
    "ConnectionSecretRef",
    "EnvelopeCustodyProtocol",
    "InMemoryTestCustody",
    "SecretToken",
    "UnavailableCustody",
]
