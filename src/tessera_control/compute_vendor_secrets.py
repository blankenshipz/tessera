"""A compute vendor's API key: where it may come from, and a holder that does not leak it.

The operator file names exactly one source per vendor. Nothing is discovered: no environment
variable, file or credential directory is read unless the file names it. A refusal is fixed
text without the path, the variable name or the value.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from .compute_vendor_errors import redact
from .compute_vendors import CredentialRef, VendorUnavailable

MAX_CREDENTIAL_BYTES = 4096
CredentialSource = Literal["file", "systemd", "env", "synthetic"]


class VendorCredential:
    """An API key. Only a transport calls ``reveal``; it does not print, pickle or compare."""

    __slots__ = ("_value", "source")

    def __init__(self, value: str, *, source: CredentialSource):
        if (
            not isinstance(value, str)
            or not 0 < len(value) <= MAX_CREDENTIAL_BYTES
            or any(not 33 <= ord(char) <= 126 for char in value)
        ):
            raise ValueError("a printable credential without spaces is required")
        if source not in ("file", "systemd", "env", "synthetic"):
            raise ValueError("unknown credential source")
        self._value = value
        self.source = source

    def reveal(self) -> str:
        return self._value

    def redact(self, text: str) -> str:
        return redact(text, (self._value,))

    def __repr__(self) -> str:
        return "<VendorCredential redacted>"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return repr(self)

    # Identity comparison only, and not usable as a key: neither can become a value oracle.
    __hash__ = None  # type: ignore[assignment]

    def __reduce__(self):
        raise TypeError("vendor credentials are not serializable")

    def __reduce_ex__(self, protocol):
        raise TypeError("vendor credentials are not serializable")


def resolve_credential(
    ref: CredentialRef, *, environ: Mapping[str, str] | None = None
) -> VendorCredential:
    environ = os.environ if environ is None else environ
    credential = None
    try:
        if ref.source == "env":
            value = environ[ref.name or ""]
        elif ref.source == "systemd":
            value = _systemd(environ, ref.name or "")
        else:
            from .salad_live_check import _private_bytes

            value = _text(_private_bytes(ref.path, MAX_CREDENTIAL_BYTES))
        credential = VendorCredential(value, source=ref.source)
    except (OSError, ValueError, KeyError):
        pass
    if credential is None:
        raise VendorUnavailable("credential unavailable")
    return credential


def _text(raw: bytes) -> str:
    return raw.decode("ascii").removesuffix("\n")


def _systemd(environ: Mapping[str, str], name: str) -> str:
    """``$CREDENTIALS_DIRECTORY/<name>``. systemd writes these root-owned and read-only, so the
    owner-only rule for operator files does not fit; no group write and nothing for others."""
    directory = Path(environ["CREDENTIALS_DIRECTORY"])
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("credential directory")
    fd = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in (0, os.geteuid())
            or stat.S_IMODE(info.st_mode) & 0o037
            or not 0 < info.st_size <= MAX_CREDENTIAL_BYTES
        ):
            raise ValueError("credential file")
        return _text(os.read(fd, MAX_CREDENTIAL_BYTES))
    finally:
        os.close(fd)
