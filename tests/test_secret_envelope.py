"""Envelope custody with synthetic secrets and temporary directories; no real key store."""

import json
import os
import secrets
from datetime import UTC, datetime, timedelta

import pytest
from test_admin_configuration import create, secret
from test_admin_configuration import f as admin_fixture
from test_credential_access_leases import _payload
from test_input_delivery import _delivery
from test_protected_secrets import MARKER, approved, enroll, request, resolver, service

from tessera_control import os_secret_store, secret_envelope
from tessera_control.admin import AdminStore
from tessera_control.api import create_app
from tessera_control.credential_leases import (
    CredentialAccessLeaseStore,
    CustodySecretBackend,
    _FakeSecretBackend,
    production_secret_backend,
)
from tessera_control.os_secret_store import (
    DevelopmentMemoryStore,
    LinuxSealedStore,
    LinuxSecretService,
    MacOSKeychain,
    SecretStoreError,
    WindowsCredentialManager,
    platform_store,
)
from tessera_control.secret_envelope import (
    CONFIG_FILE,
    EnvelopeBlobStore,
    FileKekProvider,
    KekKeyring,
    KeychainKekProvider,
    MemoryKekProvider,
    SealedEnvelope,
    SecretBinding,
    SecretCustodyError,
    SystemdKekProvider,
    kek_provider,
    load_keyring,
    open_sealed,
    seal,
)
from tessera_control.store import Conflict, Forbidden, canonical_digest

BINDING = SecretBinding("org_a", "conn_a", "user_a", 1)
REFERENCE = "credential-ref:" + "a" * 32


@pytest.fixture
def f(tmp_path):
    return admin_fixture.__wrapped__(tmp_path)


def refused(code):
    return pytest.raises(SecretCustodyError, match=f"^{code}: ")


def ring(*ids, active=None, keys=None):
    providers = [MemoryKekProvider(i, (keys or {}).get(i)) for i in ids]
    return KekKeyring(providers, active or ids[0])


def private(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def configure(state, tmp_path, name="kek-one"):
    """A real systemd-source custody config; returns the credentials directory."""
    credentials = tmp_path / "credentials"
    credentials.mkdir(mode=0o700, exist_ok=True)
    private(credentials / name, secrets.token_hex(32).encode() + b"\n")
    config = {"active_kek": "k1", "keks": {"k1": {"source": "systemd", "name": name}}}
    private(state / CONFIG_FILE, json.dumps(config).encode())
    return credentials


# -- envelope -----------------------------------------------------------------------------------


def test_seal_uses_fresh_keys_and_metadata_has_no_plaintext():
    keyring = ring("k1")
    one, two = (seal(bytearray(MARKER), BINDING, keyring) for _ in range(2))
    for name in ("data_nonce", "kek_nonce", "ciphertext", "wrapped_dek"):
        assert getattr(one, name) != getattr(two, name)
    assert MARKER not in one.to_bytes() and MARKER.decode() not in json.dumps(one.metadata())
    assert SealedEnvelope.from_bytes(one.to_bytes()) == one
    with open_sealed(one, BINDING, keyring) as value:
        assert value.contains_in(MARKER)
    assert value.is_wiped()


@pytest.mark.parametrize(
    "other",
    [
        SecretBinding("org_b", "conn_a", "user_a", 1),
        SecretBinding("org_a", "conn_b", "user_a", 1),
        SecretBinding("org_a", "conn_a", "user_b", 1),
        SecretBinding("org_a", "conn_a", None, 1),
        SecretBinding("org_a", "conn_a", "user_a", 2),
    ],
)
def test_a_blob_moved_to_another_binding_does_not_open(tmp_path, other):
    keyring = ring("k1")
    store = EnvelopeBlobStore(tmp_path, keyring)
    store.put(bytearray(MARKER), BINDING)
    envelope = SealedEnvelope.from_bytes(
        (tmp_path / "mcp-secrets" / BINDING.file_name).read_bytes()
    )
    with refused("open_refused"):
        open_sealed(envelope, other, keyring)
    # Copied as is, and with its claimed binding rewritten to match the new place.
    target = tmp_path / "mcp-secrets" / other.file_name
    private(target, envelope.to_bytes())
    with refused("blob_misplaced"):
        store.open(other)
    forged = SealedEnvelope(**{**vars(envelope), "binding": other})
    private(target, forged.to_bytes())
    with refused("open_refused"):
        store.open(other)


def test_wrapped_key_cannot_move_between_blobs_or_kek_ids():
    same = secrets.token_bytes(32)
    keyring = ring("k1", "k2", keys={"k1": same, "k2": same})
    one = seal(bytearray(MARKER), BINDING, keyring)
    two = seal(bytearray(MARKER), SecretBinding("org_a", "conn_b", None, 1), keyring)
    swapped = {"kek_nonce": two.kek_nonce, "wrapped_dek": two.wrapped_dek}
    for change in (swapped, {"kek_id": "k2"}, {"ciphertext": two.ciphertext}):
        with refused("open_refused"):
            open_sealed(SealedEnvelope(**{**vars(one), **change}), BINDING, keyring)


def test_malformed_blobs_and_bindings_are_refused_without_echo():
    raw = seal(bytearray(MARKER), BINDING, ring("k1")).to_bytes()
    value = json.loads(raw)
    for bad in (
        b"",
        b"[]",
        b"\xff",
        raw + b" ",
        json.dumps(value).encode(),
        json.dumps({**value, "extra": 1}, sort_keys=True, separators=(",", ":")).encode(),
        raw.replace(b'"kek_id"', b'"kek_id":"k0","kek_id"', 1),
    ):
        with refused("blob_malformed"):
            SealedEnvelope.from_bytes(bad)
    for fields in (
        ("", "c", None, 1),
        ("o", "a/b", None, 1),
        ("o", "c", "", 1),
        ("o", "c", "u", 0),
    ):
        with refused("binding_invalid"):
            SecretBinding(*fields)
    assert SecretBinding("o", "c", "service", 1) == SecretBinding("o", "c", None, 1)


def test_missing_cryptography_is_a_clear_refusal(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)
    with refused("crypto_unavailable"):
        seal(bytearray(MARKER), BINDING, ring("k1"))


# -- KEK sources --------------------------------------------------------------------------------


def test_systemd_kek_checks_links_owner_mode_and_type(tmp_path, monkeypatch):
    directory = tmp_path / "credentials"
    directory.mkdir(mode=0o700)
    key = secrets.token_bytes(32)
    path = private(directory / "kek", key.hex().encode() + b"\n")
    provider = SystemdKekProvider("k1", "kek")
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    with refused("kek_unavailable"):
        provider.load()
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(directory))
    assert provider.load() == key
    path.chmod(0o400)
    assert provider.load() == key
    for mode in (0o440, 0o404, 0o620, 0o610):
        path.chmod(mode)
        with refused("kek_unavailable"):
            provider.load()
    path.chmod(0o600)
    (directory / "link").symlink_to(path)
    (tmp_path / "linked").symlink_to(directory)
    os.mkfifo(directory / "pipe", 0o600)
    for bad in (
        SystemdKekProvider("k1", "link"),
        SystemdKekProvider("k1", "pipe"),
        SystemdKekProvider("k1", "kek", credentials_dir=tmp_path / "linked"),
        SystemdKekProvider("k1", "kek", credentials_dir="relative"),
    ):
        with refused("kek_unavailable"):
            bad.load()
    os.link(path, directory / "hard")
    with refused("kek_unavailable"):
        provider.load()
    (directory / "hard").unlink()
    monkeypatch.setattr(secret_envelope.os, "geteuid", lambda: os.getuid() + 1)
    with refused("kek_unavailable"):
        provider.load()


def test_file_kek_is_root_owned_by_default_and_private(tmp_path):
    key = secrets.token_bytes(32)
    path = private(tmp_path / "kek", key.hex().encode())
    provider = FileKekProvider("k1", path, allow_current_uid=True)
    assert provider.load() == key
    if os.geteuid() != 0:
        with refused("kek_unavailable"):
            FileKekProvider("k1", path).load()
    for mode in (0o640, 0o604, 0o601):
        path.chmod(mode)
        with refused("kek_unavailable"):
            provider.load()
    path.chmod(0o600)
    (tmp_path / "link").symlink_to(path)
    (tmp_path / "dir").symlink_to(tmp_path)
    for bad in (tmp_path / "link", tmp_path / "dir" / "kek"):
        with refused("kek_unavailable"):
            FileKekProvider("k1", bad, allow_current_uid=True).load()
    for content in (b"short", b"00" * 32, b"zz" * 32):
        private(path, content)
        with refused("kek_malformed"):
            provider.load()


def test_env_memory_and_vague_kek_sources_are_refused():
    with refused("kek_source_env_refused"):
        kek_provider("k1", {"source": "env", "name": "TESSERA_COMPUTE_KEK"})
    with refused("non_production_backend_refused"):
        kek_provider("k1", {"source": "memory"})
    for spec in ({}, {"source": "file", "path": "x"}, {"source": "file", "path": "/x", "y": 1}, 3):
        with refused("kek_config_invalid"):
            kek_provider("k1", spec)


def test_keychain_kek_goes_through_the_native_store():
    keychain = DevelopmentMemoryStore()  # Stands in for the native adapter's interface.
    provider = KeychainKekProvider("k1", keychain)
    with refused("kek_unavailable"):
        KekKeyring([provider], "k1").check()
    provider.provision()
    assert len(provider.load()) == 32
    with refused("kek_exists"):
        provider.provision()


# -- blob directory ---------------------------------------------------------------------------


def test_blob_store_is_private_never_overwrites_and_detects_replacement(tmp_path):
    store = EnvelopeBlobStore(tmp_path, ring("k1"))
    assert not store.exists(BINDING) and store.list() == []
    metadata = store.put(bytearray(MARKER), BINDING)
    directory = tmp_path / "mcp-secrets"
    path = directory / BINDING.file_name
    assert directory.stat().st_mode & 0o777 == 0o700 and path.stat().st_mode & 0o777 == 0o600
    assert os.listdir(directory) == [BINDING.file_name]
    with refused("version_exists"):
        store.put(bytearray(MARKER), BINDING)
    with store.open(BINDING, expected_sha256=metadata["blob_sha256"]) as value:
        assert value.contains_in(MARKER)
    with refused("blob_changed"):
        store.open(BINDING, expected_sha256="0" * 64)
    path.chmod(0o640)
    with refused("blob_unsafe"):
        store.open(BINDING)
    path.rename(tmp_path / "elsewhere")
    path.symlink_to(tmp_path / "elsewhere")
    with refused("blob_unsafe"):
        store.open(BINDING)
    directory.chmod(0o750)
    with refused("directory_unsafe"):
        store.list()
    directory.chmod(0o700)
    directory.rename(tmp_path / "moved")
    directory.symlink_to(tmp_path / "moved")
    with refused("directory_unsafe"):
        store.list()


def test_failed_write_leaves_no_blob_or_temporary(tmp_path, monkeypatch):
    store = EnvelopeBlobStore(tmp_path, ring("k1"))

    def fail(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(secret_envelope.os, "replace", fail)
    with refused("write_failed"):
        store.put(bytearray(MARKER), BINDING)
    assert os.listdir(tmp_path / "mcp-secrets") == []


def test_rotation_rewraps_without_decrypting_or_writing_plaintext(tmp_path, monkeypatch):
    keys = {name: secrets.token_bytes(32) for name in ("k1", "k2")}
    old = EnvelopeBlobStore(tmp_path, ring("k1", keys=keys))
    second = SecretBinding("org_a", "conn_b", None, 3)
    before = {b: old.put(bytearray(MARKER), b) for b in (BINDING, second)}
    path = tmp_path / "mcp-secrets" / BINDING.file_name
    first = SealedEnvelope.from_bytes(path.read_bytes())

    layers, written = [], []
    decrypt, write = secret_envelope._decrypt, EnvelopeBlobStore._write

    def spy(key, nonce, sealed, aad):
        layers.append(json.loads(aad)["layer"])
        return decrypt(key, nonce, sealed, aad)

    def record(directory, name, data):
        written.append(data)
        write(directory, name, data)

    monkeypatch.setattr(secret_envelope, "_decrypt", spy)
    monkeypatch.setattr(EnvelopeBlobStore, "_write", staticmethod(record))
    both = EnvelopeBlobStore(tmp_path, ring("k1", "k2", active="k2", keys=keys))
    report = both.rewrap_all()
    assert len(report.rewrapped) == 2 and not report.failed
    assert set(layers) == {"dek"} and len(written) == 2
    assert not any(MARKER in data for data in written)
    monkeypatch.undo()

    after = SealedEnvelope.from_bytes(path.read_bytes())
    assert after.ciphertext == first.ciphertext and after.wrapped_dek != first.wrapped_dek
    assert after.binding == BINDING and after.kek_id == "k2"
    assert both.inspect(BINDING)["blob_sha256"] != before[BINDING]["blob_sha256"]
    assert len(both.rewrap_all().already_current) == 2
    new_only = EnvelopeBlobStore(tmp_path, ring("k2", keys=keys))
    for binding in (BINDING, second):
        with new_only.open(binding) as value:
            assert value.contains_in(MARKER)
    with refused("kek_unknown"):
        old.open(BINDING)


def test_rotation_reports_failures_and_refuses_a_reused_key(tmp_path):
    key = secrets.token_bytes(32)
    keys = {"k1": key, "k2": key}
    EnvelopeBlobStore(tmp_path, ring("k1", keys=keys)).put(bytearray(MARKER), BINDING)
    report = EnvelopeBlobStore(tmp_path, ring("k1", "k2", active="k2", keys=keys)).rewrap_all()
    assert report.failed == {BINDING.file_name: "kek_reused"}
    report = EnvelopeBlobStore(tmp_path, ring("k3")).rewrap_all()
    assert report.failed == {BINDING.file_name: "kek_unknown"}


def test_destroy_and_orphan_purge(tmp_path):
    store = EnvelopeBlobStore(tmp_path, ring("k1"))
    versions = [SecretBinding("org_a", "conn_a", "user_a", v) for v in (1, 2, 3)]
    other = SecretBinding("org_a", "conn_b", "user_a", 1)
    for binding in (*versions, other):
        store.put(bytearray(MARKER), binding)
    leftover = private(tmp_path / "mcp-secrets" / ".tmp-crash", b"x")
    with refused("blob_missing"):
        store.purge_orphans(SecretBinding("org_a", "conn_a", "user_a", 9))
    keyless = EnvelopeBlobStore(tmp_path)
    assert [d["secret_version"] for d in keyless.purge_orphans(versions[1])] == [1]
    assert store.exists(versions[2]) and store.exists(other) and not leftover.exists()
    assert len(keyless.purge_orphans(versions[1], include_newer=True)) == 1
    receipt = keyless.destroy(versions[1])
    assert receipt["destroyed"] and len(receipt["blob_sha256"]) == 64
    assert not store.exists(versions[1])
    with refused("blob_missing"):
        keyless.destroy(versions[1])
    # A damaged blob can still be destroyed.
    private(tmp_path / "mcp-secrets" / other.file_name, b"damaged")
    assert keyless.destroy(other)["destroyed"]


# -- platform store and production guard ----------------------------------------------------


def test_linux_store_needs_a_configured_and_loadable_kek(tmp_path, monkeypatch):
    monkeypatch.setattr(os_secret_store.sys, "platform", "linux")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    for store in (platform_store(), platform_store(state)):
        assert type(store) is LinuxSecretService and not store.available
    credentials = configure(state, tmp_path)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    with refused("kek_unavailable"):
        platform_store(state)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials))
    store = platform_store(state)
    assert type(store) is LinuxSealedStore and store.available
    store.put(REFERENCE, 1, bytearray(MARKER))
    with pytest.raises(SecretStoreError):
        store.put(REFERENCE, 1, bytearray(MARKER))
    with platform_store(state).resolve(REFERENCE, 1) as value:
        assert value.contains_in(MARKER)
    store.delete(REFERENCE, 1)
    store.delete(REFERENCE, 1)
    assert not store.exists(REFERENCE, 1)
    monkeypatch.setattr(os_secret_store.sys, "platform", "win32")
    assert type(platform_store(state)) is WindowsCredentialManager
    with refused("custody_unavailable"):
        EnvelopeBlobStore(state)


def test_custody_config_must_be_private_and_closed(tmp_path):
    path = private(tmp_path / CONFIG_FILE, b"{}")
    with refused("kek_config_invalid"):
        load_keyring(tmp_path)
    good = {"active_kek": "k1", "keks": {"k1": {"source": "systemd", "name": "kek"}}}
    private(path, json.dumps(good).encode())
    assert load_keyring(tmp_path).active_kek_id == "k1"
    path.chmod(0o644)
    with refused("kek_config_invalid"):
        load_keyring(tmp_path)
    good["keks"]["k1"] = {"source": "env", "name": "X"}
    private(path, json.dumps(good).encode())
    with refused("kek_source_env_refused"):
        load_keyring(tmp_path)


@pytest.mark.parametrize("production", ["no_test_mode", "configured"])
def test_fake_and_memory_backends_are_refused_in_production(f, tmp_path, monkeypatch, production):
    store, actor, memory, record, _ = enroll(f)
    state = f["state"]
    if production == "configured":
        configure(state, tmp_path)
    else:
        monkeypatch.delenv("PYTEST_CURRENT_TEST")
        monkeypatch.delenv(secret_envelope.TEST_MODE_ENV, raising=False)
    with refused("non_production_backend_refused"):
        resolver(store, actor, memory, record).resolve(record["reference"], 1)
    with refused("non_production_backend_refused"):
        store.health(actor, request(record, "health"), memory)
    with refused("non_production_backend_refused"):
        CustodySecretBackend(memory, state)
    with refused("non_production_backend_refused"):
        EnvelopeBlobStore(state, ring("k1"))
    req = request(approved(f))
    store.claim(actor, req)
    value = bytearray(MARKER)
    with refused("non_production_backend_refused"):
        store.finish(actor, req, value, memory)
    assert not any(value)


# -- journal and lease integration ------------------------------------------------------------


def test_enrolment_and_trusted_resolver_use_the_sealed_store(f, tmp_path, monkeypatch):
    monkeypatch.setattr(os_secret_store.sys, "platform", "linux")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(configure(f["state"], tmp_path)))
    spec = secret(
        backend="os_keychain", purpose="mcp_connection", provider="none", audience="mcp_broker"
    )
    create(f, {**spec, "audience": "monitor"}, "human_session", status=422)
    monkeypatch.setattr(
        "test_protected_secrets.proposal", lambda f: create(f, spec, "human_session")
    )
    store, actor = service(f)
    _, _, backend, record, _ = enroll(f, platform_store(f["state"]))
    assert record["custody"] == "linux_sealed_envelope" and record["state"] == "active"
    assert MARKER not in store.database_path.read_bytes()
    use = {"purpose": "mcp_connection", "audience": "mcp_broker"}
    with resolver(store, actor, backend, record, **use).resolve(record["reference"], 1) as value:
        assert value.contains_in(MARKER)
    with pytest.raises(Forbidden):
        resolver(store, actor, backend, record).resolve(record["reference"], 1)


def _enrolled_lease(tmp_path, monkeypatch, *, project=None):
    """A lease naming an enrolled reference, over a sealed store. The enrolment record is
    written directly: the enrolment flow itself is covered above."""
    monkeypatch.setattr(os_secret_store.sys, "platform", "linux")
    state, _, owner, worker, grant, lease = _delivery(tmp_path)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(configure(state, tmp_path)))
    record = {
        "id": "admin_" + "0" * 32,
        "state": "active",
        "version": 1,
        "reference": REFERENCE,
        "spec": {"expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
    }

    def save(**changes):
        from tessera_control.store import _connect

        with _connect(state / "tessera.sqlite3") as db:
            if project is not None:
                db.execute(
                    "INSERT OR IGNORE INTO projects (id, org_id, name, created_at) "
                    "SELECT ?, org_id, 'other', created_at FROM projects WHERE id=?",
                    (project, grant["project_id"]),
                )
            AdminStore._audit(
                db,
                owner,
                "admin.state",
                "allowed",
                record | changes,
                project_id=project or grant["project_id"],
            )

    save()
    store = CredentialAccessLeaseStore(state)
    payload = _payload(lease, secret_ref=REFERENCE + ":1")
    _, access = store.create(owner, grant["id"], "access", canonical_digest(payload), payload)
    return state, store, worker, access, save


def test_production_lease_backend_resolves_and_is_fenced(tmp_path, monkeypatch):
    state, store, worker, access, save = _enrolled_lease(tmp_path, monkeypatch)
    platform_store(state).put(REFERENCE, 1, bytearray(MARKER))
    backend = production_secret_backend(state)
    handle = store.issue_handle(worker, access["id"], backend)["handle"]
    assert handle not in repr(vars(backend))
    with backend.resolve(handle) as value:
        assert value.contains_in(MARKER)
    other = store.issue_handle(worker, access["id"], backend)["handle"]
    backend.revoke(access["id"])
    with pytest.raises(Forbidden):
        backend.resolve(other)
    # Revoking the enrolment stops handles already issued, and new ones.
    handle = store.issue_handle(worker, access["id"], backend)["handle"]
    save(state="revoked")
    with pytest.raises(Forbidden):
        backend.resolve(handle)
    with pytest.raises(Conflict, match="current enrolled secret"):
        store.issue_handle(worker, access["id"], backend)
    # A configured host refuses the fake backend even in test mode.
    for fake in (_FakeSecretBackend(), create_app(state).state.fake_secret_backend):
        with pytest.raises(Conflict, match="non_production_backend_refused"):
            store.issue_handle(worker, access["id"], fake)


def test_lease_cannot_name_another_projects_secret(tmp_path, monkeypatch):
    state, store, worker, access, _ = _enrolled_lease(
        tmp_path, monkeypatch, project="project_other"
    )
    with pytest.raises(Conflict, match="current enrolled secret"):
        store.issue_handle(worker, access["id"], production_secret_backend(state))


def test_no_production_lease_backend_without_custody(tmp_path, monkeypatch):
    monkeypatch.setattr(os_secret_store.sys, "platform", "linux")
    with refused("custody_unavailable"):
        production_secret_backend(tmp_path)
    assert MacOSKeychain.available and not WindowsCredentialManager.available
