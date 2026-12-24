"""Envelope custody for broker-held secrets: seal, open, re-wrap and store as private files.

Each secret version is encrypted with its own 256-bit data key (AES-256-GCM). The data key is
wrapped by a key-encryption key (KEK) that lives somewhere else: the macOS Keychain, a systemd
credential, or a root-owned file the operator names. Both layers authenticate the same binding
``(org_id, connection_id, owner principal or "service", secret_version)``, so a blob copied to
another organisation, connection, owner or version does not open.

Sealed blobs live in ``mcp-secrets/`` in the state directory (0700, files 0600, no symlinks,
atomic replace). Which KEKs exist is operator config in ``mcp-secret-custody.json``::

    {
      "active_kek": "kek-2",
      "keks": {
        "kek-2": {"source": "systemd", "name": "tessera-mcp-kek"},
        "kek-1": {"source": "file", "path": "/etc/tessera/mcp-kek-1"}
      }
    }

A KEK is 32 random bytes written as 64 hex characters or as standard base64. ``env`` is refused:
environment variables leak into child processes, crash reports and ``/proc``.

Limits: Python cannot guarantee memory erasure (owned buffers are wiped, library copies are not),
and unlinking a blob does not erase copies in filesystem snapshots or backups. Those stay openable
for as long as the KEK that wrapped them exists.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .os_secret_store import MacOSKeychain, SecretStoreError
from .salad_secrets import SecretBuffer

FORMAT = "tessera.secret-envelope.v1"
BLOB_DIR = "mcp-secrets"
CONFIG_FILE = "mcp-secret-custody.json"
SERVICE_OWNER = "service"
TEST_MODE_ENV = "TESSERA_SECRET_CUSTODY_TEST_MODE"

KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
MAX_PLAINTEXT_BYTES = 65536
MAX_BLOB_BYTES = 131072
MAX_KEK_FILE_BYTES = 4096
MAX_VERSION = 10**9

_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
_KEK_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_BLOB_NAME = re.compile(r"([a-f0-9]{64})\.v([1-9][0-9]{0,9})\.json")
_TEMP_PREFIX = ".tmp-"


class SecretCustodyError(SecretStoreError):
    """A custody refusal: a stable code and fixed text, never a path, key or secret."""

    def __init__(self, code: str, text: str):
        super().__init__()
        self.code = code
        self.args = (f"{code}: {text}",)


# -- which backends a state directory may use ---------------------------------------------------


def explicit_test_mode() -> bool:
    """True only when a test asked for it: the custody switch, or a running pytest test."""
    return os.environ.get(TEST_MODE_ENV) == "1" or "PYTEST_CURRENT_TEST" in os.environ


def is_production_state_dir(state_dir: Path | str) -> bool:
    """Every state directory is production unless test mode is explicit.

    A directory with a custody config is production even then, so a stray test switch cannot
    downgrade a configured host.
    """
    return not explicit_test_mode() or os.path.lexists(Path(state_dir) / CONFIG_FILE)


def is_non_production_backend(backend: Any) -> bool:
    return (
        bool(getattr(backend, "non_production", False))
        or getattr(backend, "status", None) == "development_memory_NON_PRODUCTION"
    )


def assert_production_backend_allowed(backend: Any, state_dir: Path | str) -> None:
    """Refuse a memory or fake backend for a production state directory."""
    if is_non_production_backend(backend) and is_production_state_dir(state_dir):
        raise SecretCustodyError(
            "non_production_backend_refused",
            "memory and fake secret backends are available only in explicit test mode",
        )


# -- binding and envelope -----------------------------------------------------------------------


def _canonical(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


@dataclass(frozen=True)
class SecretBinding:
    """What a sealed secret belongs to. ``owner_principal_id`` None means the service itself."""

    org_id: str
    connection_id: str
    owner_principal_id: str | None
    secret_version: int

    def __post_init__(self) -> None:
        if self.owner_principal_id == SERVICE_OWNER:
            object.__setattr__(self, "owner_principal_id", None)
        names = (self.org_id, self.connection_id, self.owner)
        if (
            not all(isinstance(name, str) and _IDENTIFIER.fullmatch(name) for name in names)
            or type(self.secret_version) is not int
            or not 1 <= self.secret_version <= MAX_VERSION
        ):
            raise SecretCustodyError("binding_invalid", "a complete, valid binding is required")

    @property
    def owner(self) -> str:
        return SERVICE_OWNER if self.owner_principal_id is None else self.owner_principal_id

    def fields(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "connection_id": self.connection_id,
            "owner": self.owner,
            "secret_version": self.secret_version,
        }

    def aad(self, layer: str, **extra: str) -> bytes:
        """Canonical JSON, so no two different bindings can serialise to the same bytes."""
        return _canonical({"format": FORMAT, "layer": layer, **self.fields(), **extra})

    @property
    def series(self) -> str:
        """File-name stem shared by every version of one connection's secret."""
        fields = self.fields()
        del fields["secret_version"]
        return hashlib.sha256(_canonical(fields)).hexdigest()

    @property
    def file_name(self) -> str:
        return f"{self.series}.v{self.secret_version}.json"


@dataclass(frozen=True)
class SealedEnvelope:
    """A sealed secret version. Every field is safe to store; none is plaintext."""

    binding: SecretBinding
    kek_id: str
    data_nonce: bytes
    ciphertext: bytes
    kek_nonce: bytes
    wrapped_dek: bytes

    def to_bytes(self) -> bytes:
        def text(raw: bytes) -> str:
            return base64.b64encode(raw).decode("ascii")

        return _canonical(
            {
                "format": FORMAT,
                **self.binding.fields(),
                "kek_id": self.kek_id,
                "data_nonce": text(self.data_nonce),
                "ciphertext": text(self.ciphertext),
                "kek_nonce": text(self.kek_nonce),
                "wrapped_dek": text(self.wrapped_dek),
            }
        )

    @classmethod
    def from_bytes(cls, raw: bytes) -> SealedEnvelope:
        envelope = None
        try:
            value = json.loads(raw)
            if value["format"] != FORMAT or not _KEK_ID.fullmatch(value["kek_id"]):
                raise ValueError

            def data(name: str) -> bytes:
                return base64.b64decode(value[name], validate=True)

            envelope = cls(
                binding=SecretBinding(
                    value["org_id"],
                    value["connection_id"],
                    value["owner"],
                    value["secret_version"],
                ),
                kek_id=value["kek_id"],
                data_nonce=data("data_nonce"),
                ciphertext=data("ciphertext"),
                kek_nonce=data("kek_nonce"),
                wrapped_dek=data("wrapped_dek"),
            )
            if (
                len(envelope.data_nonce) != NONCE_BYTES
                or len(envelope.kek_nonce) != NONCE_BYTES
                or len(envelope.wrapped_dek) != KEY_BYTES + TAG_BYTES
                or not TAG_BYTES < len(envelope.ciphertext) <= MAX_PLAINTEXT_BYTES + TAG_BYTES
                # Exactly one encoding is accepted: no extra or duplicate keys, no whitespace.
                or envelope.to_bytes() != raw
            ):
                envelope = None
        except (ValueError, KeyError, TypeError, RecursionError, SecretCustodyError):
            envelope = None
        if envelope is None:
            raise SecretCustodyError("blob_malformed", "the sealed blob is not a valid envelope")
        return envelope

    @property
    def blob_sha256(self) -> str:
        return hashlib.sha256(self.to_bytes()).hexdigest()

    def metadata(self) -> dict[str, Any]:
        return {
            "format": FORMAT,
            **self.binding.fields(),
            "kek_id": self.kek_id,
            "blob_sha256": self.blob_sha256,
        }


def _aesgcm(key: bytearray) -> Any:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise SecretCustodyError(
            "crypto_unavailable", "the cryptography package is required for envelope custody"
        ) from None
    return AESGCM(key)


def _decrypt(key: bytearray, nonce: bytes, sealed: bytes, aad: bytes) -> bytearray:
    """Authenticated decryption into a buffer the caller owns and can wipe."""
    cipher = _aesgcm(key)
    out = bytearray(len(sealed) - TAG_BYTES)
    try:
        cipher.decrypt_into(nonce, sealed, aad, out)
    except Exception:  # noqa: BLE001 - one fixed answer for every authentication failure
        wipe(out)
        raise SecretCustodyError(
            "open_refused", "the sealed blob does not authenticate for this key and binding"
        ) from None
    return out


def wipe(value: bytearray) -> None:
    value[:] = bytes(len(value))


# -- KEK providers --------------------------------------------------------------------------------


class KekProvider(Protocol):
    """Where one KEK lives. ``load`` returns 32 bytes the caller owns and wipes."""

    kek_id: str
    source: str

    def load(self) -> bytearray: ...


def _checked_kek_id(kek_id: str) -> str:
    if not isinstance(kek_id, str) or not _KEK_ID.fullmatch(kek_id):
        raise SecretCustodyError("kek_config_invalid", "a KEK id is missing or invalid")
    return kek_id


def _decode_kek(raw: bytes | bytearray) -> bytearray:
    key = b""
    try:
        text = bytes(raw).decode("ascii").removesuffix("\n")
        if re.fullmatch(r"[A-Fa-f0-9]{64}", text):
            key = bytes.fromhex(text)
        else:
            key = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        pass
    if len(key) != KEY_BYTES or len(set(key)) == 1:
        raise SecretCustodyError(
            "kek_malformed", "a KEK must be 32 random bytes as 64 hex characters or base64"
        )
    return bytearray(key)


def _open_directory(path: Path) -> int:
    """Open an absolute directory one component at a time, refusing every symlink."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("absolute path required")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            following = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = following
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_at(directory: int, name: str, *, uids: Collection[int], limit: int) -> bytearray:
    """Read a regular, singly linked, owner-only file. Raises OSError or ValueError."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in uids
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077
            or not 0 < info.st_size <= limit
        ):
            raise ValueError("unsafe file")
        data = bytearray()
        while chunk := os.read(fd, limit + 1 - len(data)):
            data += chunk
        if len(data) != info.st_size:
            wipe(data)
            raise ValueError("file changed while reading")
        return data
    finally:
        os.close(fd)


def read_private_file(path: Path | str, *, uids: Collection[int], limit: int) -> bytearray:
    """Read an absolute path with no symlink in it, owned by one of ``uids``, mode & 077 == 0."""
    path = Path(path)
    directory = _open_directory(path.parent)
    try:
        return _read_at(directory, path.name, uids=uids, limit=limit)
    finally:
        os.close(directory)


class KeychainKekProvider:
    """A KEK in the macOS Keychain, through the native binding (never the ``security`` tool)."""

    source = "keychain"

    def __init__(self, kek_id: str, keychain: MacOSKeychain | None = None):
        self.kek_id = _checked_kek_id(kek_id)
        self._keychain = MacOSKeychain() if keychain is None else keychain
        digest = hashlib.sha256(b"tessera.mcp-kek:" + kek_id.encode()).hexdigest()
        self._reference = "credential-ref:" + digest[:32]

    def load(self) -> bytearray:
        with self._keychain.resolve(self._reference, 1) as value:
            return _decode_kek(value._buffer)

    def provision(self) -> None:
        """Generate and store a new KEK in process. An existing one is never replaced."""
        if self._keychain.exists(self._reference, 1):
            raise SecretCustodyError("kek_exists", "this KEK id already exists in the Keychain")
        value = bytearray(secrets.token_hex(KEY_BYTES), "ascii")
        try:
            self._keychain.put(self._reference, 1, value)
        finally:
            wipe(value)


class SystemdKekProvider:
    """A KEK delivered by ``LoadCredential=`` or ``LoadCredentialEncrypted=``."""

    source = "systemd"

    def __init__(self, kek_id: str, name: str, *, credentials_dir: Path | str | None = None):
        self.kek_id = _checked_kek_id(kek_id)
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name):
            raise SecretCustodyError("kek_config_invalid", "the systemd credential name is invalid")
        self._name = name
        self._directory = credentials_dir

    def load(self) -> bytearray:
        directory = self._directory or os.environ.get("CREDENTIALS_DIRECTORY")
        if not directory:
            raise SecretCustodyError(
                "kek_unavailable", "no systemd credentials directory is present"
            )
        uids = {0, os.geteuid()}
        try:
            fd = _open_directory(Path(directory))
            try:
                info = os.fstat(fd)
                if info.st_uid not in uids or stat.S_IMODE(info.st_mode) & 0o022:
                    raise ValueError("unsafe directory")
                raw = _read_at(fd, self._name, uids=uids, limit=MAX_KEK_FILE_BYTES)
            finally:
                os.close(fd)
        except (OSError, ValueError):
            raise SecretCustodyError(
                "kek_unavailable",
                "the systemd credential must be a regular file owned by root or this user, "
                "without group or other access and without symlinks",
            ) from None
        try:
            return _decode_kek(raw)
        finally:
            wipe(raw)


class FileKekProvider:
    """A KEK in a root-owned 0600 file the operator names.

    ``compute_vendor_secrets.resolve_credential`` does the read. It also requires that the file
    belongs to the reading process, so in production this source works only for a root process.
    ``allow_current_uid`` is a test seam: no configuration or command line sets it.
    """

    source = "file"

    def __init__(self, kek_id: str, path: Path | str, *, allow_current_uid: bool = False):
        self.kek_id = _checked_kek_id(kek_id)
        self._path = str(path)
        self._uids = {0, os.geteuid()} if allow_current_uid else {0}

    def load(self) -> bytearray:
        from .compute_vendor_secrets import resolve_credential
        from .compute_vendors import CredentialRef, VendorUnavailable

        raw = bytearray()
        try:
            raw = read_private_file(self._path, uids=self._uids, limit=MAX_KEK_FILE_BYTES)
            credential = resolve_credential(CredentialRef(source="file", path=self._path))
            # The resolver opens the path again; both reads must have seen the same content.
            if not hmac.compare_digest(
                credential.reveal().encode("ascii"), bytes(raw).removesuffix(b"\n")
            ):
                raise ValueError("file changed while reading")
            return _decode_kek(raw)
        except (OSError, ValueError, VendorUnavailable):
            raise SecretCustodyError(
                "kek_unavailable",
                "the KEK file must be a root-owned regular file with mode 0600, without "
                "symlinks, read by a root process",
            ) from None
        finally:
            wipe(raw)


class MemoryKekProvider:
    """Test fake. Refused for every production state directory."""

    source = "memory"
    non_production = True

    def __init__(self, kek_id: str, key: bytes | None = None):
        self.kek_id = _checked_kek_id(kek_id)
        self._key = secrets.token_bytes(KEY_BYTES) if key is None else key

    def load(self) -> bytearray:
        return bytearray(self._key)


def kek_provider(
    kek_id: str, spec: Mapping[str, Any], *, credentials_dir: Path | str | None = None
) -> KekProvider:
    """The provider for one configured KEK: exactly one named source, nothing discovered."""
    source = spec.get("source") if isinstance(spec, Mapping) else None
    if source == "env":
        raise SecretCustodyError(
            "kek_source_env_refused", "a KEK may not come from an environment variable"
        )
    if source in ("memory", "fake"):
        raise SecretCustodyError(
            "non_production_backend_refused", "memory and fake KEKs cannot be configured"
        )
    keys = set(spec) if isinstance(spec, Mapping) else set()
    if source == "keychain" and keys == {"source"}:
        return KeychainKekProvider(kek_id)
    if source == "systemd" and keys == {"source", "name"}:
        return SystemdKekProvider(kek_id, spec["name"], credentials_dir=credentials_dir)
    if (
        source == "file"
        and keys == {"source", "path"}
        and isinstance(spec["path"], str)
        and spec["path"].startswith("/")
    ):
        return FileKekProvider(kek_id, spec["path"])
    raise SecretCustodyError(
        "kek_config_invalid",
        "a KEK takes one source: keychain, systemd with a name, or file with an absolute path",
    )


class KekKeyring:
    """The KEKs a process may unwrap with, and the one it wraps new data keys with."""

    def __init__(self, providers: Collection[KekProvider], active_kek_id: str):
        self._providers = {provider.kek_id: provider for provider in providers}
        if len(self._providers) != len(providers) or active_kek_id not in self._providers:
            raise SecretCustodyError(
                "kek_config_invalid", "KEK ids must be unique and include the active one"
            )
        self.active_kek_id = active_kek_id

    def assert_allowed(self, state_dir: Path | str) -> None:
        for provider in self._providers.values():
            assert_production_backend_allowed(provider, state_dir)

    @contextmanager
    def key(self, kek_id: str) -> Iterator[bytearray]:
        """The KEK's bytes, wiped when the block ends."""
        provider = self._providers.get(kek_id)
        if provider is None:
            raise SecretCustodyError("kek_unknown", "the KEK that wrapped this blob is not loaded")
        try:
            value = provider.load()
        except SecretCustodyError:
            raise
        except SecretStoreError:
            raise SecretCustodyError(
                "kek_unavailable", "the KEK store is locked, denied or has no such key"
            ) from None
        try:
            if len(value) != KEY_BYTES:
                raise SecretCustodyError("kek_malformed", "a KEK must be 32 bytes")
            yield value
        finally:
            wipe(value)

    def check(self) -> None:
        """Prove that the active KEK loads now; nothing is returned."""
        with self.key(self.active_kek_id):
            pass


def load_keyring(
    state_dir: Path | str, *, credentials_dir: Path | str | None = None
) -> KekKeyring | None:
    """The operator's keyring, or None when no KEK source is configured. Reads no KEK."""
    path = Path(state_dir).absolute() / CONFIG_FILE
    if not os.path.lexists(path):
        return None
    try:
        # The state directory itself may be reached through a link; the config file may not be.
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            raw = _read_at(directory, path.name, uids={0, os.geteuid()}, limit=MAX_BLOB_BYTES)
        finally:
            os.close(directory)
        value = json.loads(raw)
        if set(value) != {"active_kek", "keks"} or not isinstance(value["keks"], dict):
            raise ValueError("closed config required")
        active, keks = value["active_kek"], value["keks"]
        if not isinstance(active, str):
            raise ValueError("active KEK required")
    except (OSError, ValueError, TypeError, RecursionError):
        raise SecretCustodyError(
            "kek_config_invalid",
            f"{CONFIG_FILE} must be a private regular file with active_kek and keks",
        ) from None
    providers = [
        kek_provider(kek_id, spec, credentials_dir=credentials_dir) for kek_id, spec in keks.items()
    ]
    return KekKeyring(providers, active)


# -- seal, open, re-wrap ------------------------------------------------------------------------


def _wrap(
    keyring: KekKeyring, kek_id: str, binding: SecretBinding, dek: bytearray
) -> tuple[bytes, bytes]:
    nonce = os.urandom(NONCE_BYTES)
    with keyring.key(kek_id) as kek:
        return nonce, _aesgcm(kek).encrypt(nonce, dek, binding.aad("dek", kek_id=kek_id))


def _unwrap(keyring: KekKeyring, envelope: SealedEnvelope, binding: SecretBinding) -> bytearray:
    aad = binding.aad("dek", kek_id=envelope.kek_id)
    with keyring.key(envelope.kek_id) as kek:
        return _decrypt(kek, envelope.kek_nonce, envelope.wrapped_dek, aad)


def seal(value: bytearray, binding: SecretBinding, keyring: KekKeyring) -> SealedEnvelope:
    """Seal under a fresh data key. The caller still owns, and wipes, ``value``."""
    if type(value) is not bytearray or not 0 < len(value) <= MAX_PLAINTEXT_BYTES:
        raise SecretCustodyError("secret_invalid", "a secret of an allowed size is required")
    dek = bytearray(os.urandom(KEY_BYTES))
    try:
        data_nonce = os.urandom(NONCE_BYTES)
        ciphertext = _aesgcm(dek).encrypt(data_nonce, value, binding.aad("data"))
        kek_nonce, wrapped = _wrap(keyring, keyring.active_kek_id, binding, dek)
    finally:
        wipe(dek)
    return SealedEnvelope(
        binding, keyring.active_kek_id, data_nonce, ciphertext, kek_nonce, wrapped
    )


def open_sealed(
    envelope: SealedEnvelope, binding: SecretBinding, keyring: KekKeyring
) -> SecretBuffer:
    """Open for the binding the *caller* expects; the blob's own claim is never trusted."""
    dek = _unwrap(keyring, envelope, binding)
    try:
        return SecretBuffer(
            _decrypt(dek, envelope.data_nonce, envelope.ciphertext, binding.aad("data"))
        )
    finally:
        wipe(dek)


def rewrap(envelope: SealedEnvelope, keyring: KekKeyring) -> SealedEnvelope:
    """Wrap the same data key with the active KEK. The secret itself is never decrypted."""
    binding, new_id = envelope.binding, keyring.active_kek_id
    if envelope.kek_id == new_id:
        return envelope
    with keyring.key(envelope.kek_id) as old, keyring.key(new_id) as new:
        if hmac.compare_digest(old, new):
            raise SecretCustodyError("kek_reused", "the new KEK has the same key as the old one")
    dek = _unwrap(keyring, envelope, binding)
    check = bytearray()
    try:
        kek_nonce, wrapped = _wrap(keyring, new_id, binding, dek)
        renewed = SealedEnvelope(
            binding, new_id, envelope.data_nonce, envelope.ciphertext, kek_nonce, wrapped
        )
        check = _unwrap(keyring, renewed, binding)
        if not hmac.compare_digest(check, dek):
            raise SecretCustodyError("rewrap_failed", "the re-wrapped data key did not verify")
        return renewed
    finally:
        wipe(dek)
        wipe(check)


# -- blob directory -------------------------------------------------------------------------------


@dataclass
class RotationReport:
    """What a rotation did, by blob file name. ``failed`` maps a name to its refusal code."""

    active_kek_id: str
    rewrapped: list[str] = field(default_factory=list)
    already_current: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    def metadata(self) -> dict[str, Any]:
        return asdict(self)


class EnvelopeBlobStore:
    """Sealed blobs in one private directory. A keyring is needed only to seal, open or rotate."""

    def __init__(
        self,
        state_dir: Path | str,
        keyring: KekKeyring | None = None,
        *,
        directory_name: str = BLOB_DIR,
    ):
        if sys.platform == "win32":
            raise SecretCustodyError(
                "custody_unavailable", "envelope custody is unavailable on Windows"
            )
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", directory_name):
            raise SecretCustodyError("directory_invalid", "the blob directory name is invalid")
        self.state_dir = Path(state_dir).absolute()
        self._directory = self.state_dir / directory_name
        self._keyring = keyring
        if keyring is not None:
            keyring.assert_allowed(self.state_dir)

    @property
    def keyring(self) -> KekKeyring:
        if self._keyring is None:
            raise SecretCustodyError("custody_unavailable", "no KEK source is configured")
        return self._keyring

    @contextmanager
    def _locked(self, *, write: bool, create: bool = False) -> Iterator[int | None]:
        """The checked directory's descriptor under an advisory lock; None when it is absent."""
        import fcntl

        fd = None
        try:
            if create and not os.path.lexists(self._directory):
                # The process that reads the blobs must own them, so root cannot create the
                # directory inside another user's state directory.
                if os.stat(self.state_dir).st_uid != os.geteuid():
                    raise ValueError("state directory owner")
                try:
                    os.mkdir(self._directory, 0o700)
                except FileExistsError:
                    pass
            try:
                fd = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                if create:
                    raise
            if fd is not None:
                info = os.fstat(fd)
                if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise ValueError("unsafe directory")
                fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        except (OSError, ValueError):
            if fd is not None:
                os.close(fd)
            raise SecretCustodyError(
                "directory_unsafe",
                "the sealed blob directory must be a real directory owned by this user with "
                "mode 0700",
            ) from None
        try:
            yield fd
        finally:
            if fd is not None:
                os.close(fd)

    @staticmethod
    def _read(directory: int | None, name: str) -> bytes:
        try:
            if directory is None:
                raise FileNotFoundError
            return bytes(_read_at(directory, name, uids={os.geteuid()}, limit=MAX_BLOB_BYTES))
        except FileNotFoundError:
            raise SecretCustodyError("blob_missing", "no such sealed secret version") from None
        except (OSError, ValueError):
            raise SecretCustodyError(
                "blob_unsafe",
                "a sealed blob must be a regular file owned by this user with mode 0600",
            ) from None

    @classmethod
    def _envelope(cls, directory: int | None, name: str) -> SealedEnvelope:
        envelope = SealedEnvelope.from_bytes(cls._read(directory, name))
        if envelope.binding.file_name != name:
            raise SecretCustodyError("blob_misplaced", "the sealed blob belongs to another binding")
        return envelope

    @staticmethod
    def _write(directory: int, name: str, data: bytes) -> None:
        temporary = _TEMP_PREFIX + secrets.token_hex(16)
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except OSError:
                    pass  # The next purge removes a leftover temporary (it holds ciphertext).
                raise
            os.fsync(directory)
        except OSError:
            raise SecretCustodyError("write_failed", "the sealed blob was not stored") from None

    @staticmethod
    def _names(directory: int | None) -> list[str]:
        if directory is None:
            return []
        return sorted(name for name in os.listdir(directory) if _BLOB_NAME.fullmatch(name))

    @staticmethod
    def _present(directory: int | None, name: str) -> bool:
        if directory is None:
            return False
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False

    def put(self, value: bytearray, binding: SecretBinding) -> dict[str, Any]:
        """Seal and store a new version. An existing version is never overwritten."""
        envelope = seal(value, binding, self.keyring)
        with self._locked(write=True, create=True) as directory:
            if self._present(directory, binding.file_name):
                raise SecretCustodyError("version_exists", "this secret version already exists")
            self._write(directory, binding.file_name, envelope.to_bytes())
            return self._envelope(directory, binding.file_name).metadata()

    def exists(self, binding: SecretBinding) -> bool:
        """True for a well-formed blob; an unsafe or malformed one raises."""
        try:
            self.inspect(binding)
            return True
        except SecretCustodyError as error:
            if error.code == "blob_missing":
                return False
            raise

    def inspect(self, binding: SecretBinding) -> dict[str, Any]:
        """Metadata only; needs no KEK."""
        with self._locked(write=False) as directory:
            return self._envelope(directory, binding.file_name).metadata()

    def open(self, binding: SecretBinding, *, expected_sha256: str | None = None) -> SecretBuffer:
        """The secret in a wipeable buffer. Pass the recorded hash to detect a replaced blob."""
        with self._locked(write=False) as directory:
            envelope = self._envelope(directory, binding.file_name)
        if expected_sha256 is not None and not hmac.compare_digest(
            envelope.blob_sha256.encode(), expected_sha256.encode()
        ):
            raise SecretCustodyError("blob_changed", "the sealed blob is not the recorded one")
        return open_sealed(envelope, binding, self.keyring)

    def list(self) -> list[dict[str, Any]]:
        """Metadata of every blob; one unreadable blob is reported, not hidden."""
        found = []
        with self._locked(write=False) as directory:
            for name in self._names(directory):
                try:
                    found.append(self._envelope(directory, name).metadata())
                except SecretCustodyError as error:
                    found.append({"blob": name, "error": error.code})
        return found

    def _rewrap(self, directory: int | None, name: str) -> tuple[bool, dict[str, Any]]:
        before = self._envelope(directory, name)
        after = rewrap(before, self.keyring)
        if after is before:
            return False, before.metadata()
        self._write(directory, name, after.to_bytes())
        stored = self._envelope(directory, name)
        if stored != after:
            raise SecretCustodyError("rewrap_failed", "the re-wrapped blob did not read back")
        return True, stored.metadata()

    def rewrap_blob(self, binding: SecretBinding) -> dict[str, Any]:
        """Re-wrap one version with the active KEK; returns its new metadata."""
        with self._locked(write=True) as directory:
            return self._rewrap(directory, binding.file_name)[1]

    def rewrap_all(self) -> RotationReport:
        """Re-wrap every blob with the active KEK. Safe to repeat; keep the old KEK until no
        blob is reported as failed."""
        report = RotationReport(self.keyring.active_kek_id)
        self.keyring.check()
        with self._locked(write=True) as directory:
            for name in self._names(directory):
                try:
                    changed, _ = self._rewrap(directory, name)
                    (report.rewrapped if changed else report.already_current).append(name)
                except SecretCustodyError as error:
                    report.failed[name] = error.code
        return report

    def _unlink(self, directory: int, name: str) -> dict[str, Any]:
        """Remove one blob. A malformed blob can still be destroyed; its hash is recorded."""
        digest = None
        try:
            digest = hashlib.sha256(self._read(directory, name)).hexdigest()
        except SecretCustodyError as error:
            if error.code == "blob_missing":
                raise
        try:
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
        except OSError:
            raise SecretCustodyError(
                "destroy_failed", "the sealed blob may not be removed"
            ) from None
        return {
            "secret_version": int(_BLOB_NAME.fullmatch(name)[2]),
            "blob_sha256": digest,
            "destroyed": True,
        }

    def destroy(self, binding: SecretBinding) -> dict[str, Any]:
        """Unlink one version. Needs no KEK, so a secret can be revoked after a KEK is lost."""
        with self._locked(write=True) as directory:
            if directory is None:
                raise SecretCustodyError("blob_missing", "no such sealed secret version")
            return {**binding.fields(), **self._unlink(directory, binding.file_name)}

    def purge_orphans(
        self, current: SecretBinding, *, include_newer: bool = False
    ) -> list[dict[str, Any]]:
        """Destroy versions of one secret that ``current`` superseded.

        Newer versions stay unless asked for: a refresh writes the new blob before the recorded
        version advances, so a newer blob may be about to become current. Nothing is removed
        when the current version itself is missing or unsafe.
        """
        destroyed = []
        with self._locked(write=True) as directory:
            self._envelope(directory, current.file_name)
            for name in self._names(directory):
                series, version = _BLOB_NAME.fullmatch(name).groups()
                newer = int(version) > current.secret_version
                if (
                    series == current.series
                    and int(version) != current.secret_version
                    and (include_newer or not newer)
                ):
                    destroyed.append(self._unlink(directory, name))
            for name in os.listdir(directory):
                # Writers hold the lock, so a temporary seen here was left by a crash.
                if name.startswith(_TEMP_PREFIX):
                    os.unlink(name, dir_fd=directory)
        return destroyed
