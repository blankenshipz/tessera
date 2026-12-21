"""the Cloudflare R2 storage plugin, against an in-memory R2 (no network)."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from importlib.metadata import EntryPoint
from pathlib import Path

import httpx
import pytest

R2_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-storage-cloudflare-r2" / "src"
if str(R2_SRC) not in sys.path:
    sys.path.insert(0, str(R2_SRC))

import tessera_storage_cloudflare_r2 as r2  # noqa: E402
from fake_r2 import ACCOUNT, BUCKET, KEY_ID, SECRET, FakeR2  # noqa: E402
from tessera_storage_cloudflare_r2 import (  # noqa: E402
    CloudflareR2StorageProvider,
    R2Client,
    R2Credentials,
    R2DatedDataStorage,
    R2StorageError,
)
from tessera_storage_cloudflare_r2.sigv4 import EMPTY_SHA256, sign  # noqa: E402
from test_research_data_api import _agent, _decide, _ingest, _post, _world  # noqa: E402

from tessera_control import platform_artifacts_storage, storage_providers  # noqa: E402
from tessera_control.dated_data_store import LocalDatedDataStorage  # noqa: E402
from tessera_control.research_data_config import write_private  # noqa: E402
from tessera_control.storage_providers import StorageUnavailable, resolve_storage  # noqa: E402

SECRET_VALUES = (ACCOUNT, KEY_ID, SECRET)
ENTRY = EntryPoint(
    "cloudflare.r2",
    "tessera_storage_cloudflare_r2:CloudflareR2StorageProvider",
    "tessera.storage_providers",
)


@pytest.fixture
def fake(monkeypatch):
    server = FakeR2()
    monkeypatch.setattr(r2, "TRANSPORT", server.transport())
    monkeypatch.setattr(storage_providers, "_entry_points", lambda group: [ENTRY])
    return server


@pytest.fixture
def labels(monkeypatch):
    """Declared connector licence labels for direct storage tests (no installed connector):
    ``labels["a.b"] = "unlabelled"``. A connector missing here cannot be classified."""
    declared: dict[str, str] = {}

    def declared_licence_label(connector_id: str) -> str:
        if connector_id not in declared:
            raise StorageUnavailable("licensed_connector_unknown: cannot be classified")
        return declared[connector_id]

    monkeypatch.setattr(
        platform_artifacts_storage, "declared_licence_label", declared_licence_label
    )
    return declared


def _client(server: FakeR2) -> R2Client:
    return R2Client(R2Credentials(ACCOUNT, KEY_ID, SECRET), BUCKET, transport=server.transport())


def _no_secret(text: str) -> None:
    for value in SECRET_VALUES:
        assert value not in text


# -- SigV4 -----------------------------------------------------------------------------------

AWS_KEY, AWS_SECRET = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


@pytest.mark.parametrize(
    ("method", "path", "query", "headers", "payload", "signature"),
    [
        (  # AWS S3 SigV4 docs: GET object with a Range header
            "GET",
            "/test.txt",
            None,
            {"host": "examplebucket.s3.amazonaws.com", "range": "bytes=0-9"},
            EMPTY_SHA256,
            "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
        ),
        (  # AWS S3 SigV4 docs: PUT object
            "PUT",
            "/test$file.text",
            None,
            {
                "host": "examplebucket.s3.amazonaws.com",
                "date": "Fri, 24 May 2013 00:00:00 GMT",
                "x-amz-storage-class": "REDUCED_REDUNDANCY",
            },
            hashlib.sha256(b"Welcome to Amazon S3.").hexdigest(),
            "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd",
        ),
        (  # AWS S3 SigV4 docs: GET bucket lifecycle
            "GET",
            "/",
            {"lifecycle": ""},
            {"host": "examplebucket.s3.amazonaws.com"},
            EMPTY_SHA256,
            "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543",
        ),
        (  # AWS S3 SigV4 docs: list objects
            "GET",
            "/",
            {"max-keys": "2", "prefix": "J"},
            {"host": "examplebucket.s3.amazonaws.com"},
            EMPTY_SHA256,
            "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
        ),
    ],
)
def test_sigv4_matches_the_published_aws_s3_vectors(
    method, path, query, headers, payload, signature
):
    signed = sign(
        method=method,
        path=path,
        query=query,
        headers=headers,
        payload_sha256=payload,
        access_key_id=AWS_KEY,
        secret_access_key=AWS_SECRET,
        region="us-east-1",
        service="s3",
        timestamp="20130524T000000Z",
    )
    assert signed["authorization"].endswith("Signature=" + signature)
    assert f"Credential={AWS_KEY}/20130524/us-east-1/s3/aws4_request" in signed["authorization"]


def test_sigv4_matches_the_aws_get_vanilla_vector():
    signed = sign(
        method="GET",
        path="/",
        query=None,
        headers={"host": "example.amazonaws.com"},
        payload_sha256=EMPTY_SHA256,
        access_key_id="AKIDEXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        service="service",
        timestamp="20150830T123600Z",
        s3=False,
    )
    assert signed["authorization"].endswith(
        "Signature=5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"
    )


def test_requests_go_path_style_to_the_account_endpoint_signed_for_r2():
    server = FakeR2()
    client = _client(server)
    client.put("p/v1/x.bin", b"abc")
    request = server.requests[-1]
    assert str(request.url) == f"https://{ACCOUNT}.r2.cloudflarestorage.com/{BUCKET}/p/v1/x.bin"
    assert "/auto/s3/aws4_request" in request.headers["authorization"]
    assert request.headers["x-amz-content-sha256"] == hashlib.sha256(b"abc").hexdigest()
    assert request.headers["x-amz-meta-tessera-sha256"] == hashlib.sha256(b"abc").hexdigest()
    eu = R2Client(
        R2Credentials(ACCOUNT, KEY_ID, SECRET),
        BUCKET,
        jurisdiction="eu",
        transport=FakeR2(host=f"{ACCOUNT}.eu.r2.cloudflarestorage.com").transport(),
    )
    assert eu.put("k", b"1") is not None


def test_a_wrong_secret_is_refused_by_the_server_and_the_error_redacts_it():
    server = FakeR2(secret="a-different-secret")
    with pytest.raises(R2StorageError) as caught:
        _client(server).put("k", b"x")
    assert caught.value.why == "HTTP 403"
    _no_secret(str(caught.value))
    _no_secret(repr(_client(server)) + repr(R2Credentials(ACCOUNT, KEY_ID, SECRET)))


def test_transport_errors_never_leak_the_endpoint_or_account():
    server = FakeR2(raise_transport=True)
    with pytest.raises(R2StorageError) as caught:
        _client(server).head("k")
    assert "ConnectError" in str(caught.value)
    _no_secret(str(caught.value))
    assert "cloudflarestorage" not in str(caught.value)


# -- client round trip and fail-closed reads -------------------------------------------------


def test_put_get_round_trip_and_write_once():
    server = FakeR2()
    client = _client(server)
    assert client.put("a/b", b"hello", create_only=True)
    assert client.put("a/b", b"other", create_only=True) is None  # 412: kept the first
    assert client.get("a/b", expected_sha256=hashlib.sha256(b"hello").hexdigest()) == b"hello"
    info = client.head("a/b")
    assert info.size == 5 and info.sha256 == hashlib.sha256(b"hello").hexdigest()
    assert client.head("missing") is None


def test_digest_mismatch_fails_closed():
    server = FakeR2()
    client = _client(server)
    client.put("a/b", b"hello")
    server.corrupt("a/b", b"hellO")
    with pytest.raises(R2StorageError, match="sha256 mismatch"):
        client.get("a/b")
    client.put("c", b"x")
    with pytest.raises(R2StorageError, match="sha256 mismatch"):
        client.get("c", expected_sha256="0" * 64)
    server.objects["d"] = (b"no digest", {"etag": '"1"'})
    with pytest.raises(R2StorageError, match="no recorded sha256"):
        client.get("d")


def test_conditional_replace_refuses_a_stale_etag():
    server = FakeR2()
    client = _client(server)
    client.put("log", b"one\n")
    with pytest.raises(R2StorageError, match="412"):
        client.put("log", b"one\ntwo\n", if_match='"stale"')


@pytest.mark.parametrize(
    ("creds", "text"),
    [
        (("not-hex", KEY_ID, SECRET), "account_id"),
        ((ACCOUNT, "", SECRET), "access_key_id"),
        ((ACCOUNT, KEY_ID, "has space"), "secret_access_key"),
    ],
)
def test_invalid_credentials_fail_closed_without_echoing_them(creds, text):
    with pytest.raises(StorageUnavailable, match=text) as caught:
        R2Credentials(*creds)
    assert "has space" not in str(caught.value) and "not-hex" not in str(caught.value)


# -- the provider through resolve_storage ----------------------------------------------------


def _secrets(state, values=SECRET_VALUES):
    directory = state / "research-data-secrets"
    directory.mkdir(mode=0o700, exist_ok=True)
    for name, value in zip(("r2-account-id", "r2-key-id", "r2-secret"), values, strict=True):
        write_private(directory / name, value + "\n")


STORAGE = {
    "provider": "cloudflare.r2",
    "settings": {"bucket": BUCKET, "prefix": "garage"},
    "secrets": {
        "account_id": "credential-ref:r2-account-id",
        "access_key_id": "credential-ref:r2-key-id",
        "secret_access_key": "credential-ref:r2-secret",
    },
}


def test_entry_point_discovery_and_manifest(fake, tmp_path):
    found = {p.provider_id: p for p in storage_providers.discover_storage_providers()}
    assert found["cloudflare.r2"].provider is CloudflareR2StorageProvider
    manifest = CloudflareR2StorageProvider.manifest.to_json()
    assert manifest["secret_names"] == ["account_id", "access_key_id", "secret_access_key"]
    assert manifest["supports_object_lock"] is False and manifest["immutable_custody"] is False
    assert {"remote_replica", "hashed_verify", "append_only_logs"} <= set(manifest["capabilities"])
    assert manifest["config_schema"]["required"] == ["bucket"]
    assert "account_id" not in manifest["config_schema"]["properties"]


def test_resolve_opens_r2_from_secret_refs_only(fake, tmp_path):
    from tessera_control.research_data_config import ResearchDataConfig

    _secrets(tmp_path)
    config = ResearchDataConfig.model_validate(
        {"data_root": str(tmp_path / "d"), "storage": STORAGE}
    )
    storage = resolve_storage(tmp_path, config)
    assert isinstance(storage, R2DatedDataStorage) and storage.prefix == "garage"
    _no_secret(repr(storage))
    missing = dict(
        STORAGE, secrets={k: v for k, v in STORAGE["secrets"].items() if k != "account_id"}
    )
    config = ResearchDataConfig.model_validate(
        {"data_root": str(tmp_path / "d"), "storage": missing}
    )
    with pytest.raises(StorageUnavailable, match="no secret ref for account_id"):
        resolve_storage(tmp_path, config)
    for bad in ({"bucket": "UPPER"}, {"bucket": BUCKET, "region": "x"}, {}):
        config = ResearchDataConfig.model_validate(
            {"data_root": str(tmp_path / "d"), "storage": dict(STORAGE, settings=bad)}
        )
        with pytest.raises(StorageUnavailable, match="settings are invalid"):
            resolve_storage(tmp_path, config)


def test_bad_secret_file_contents_are_redacted(fake, tmp_path):
    from tessera_control.research_data_config import ResearchDataConfig

    _secrets(tmp_path, ("zz-not-an-account-zz", KEY_ID, SECRET))
    config = ResearchDataConfig.model_validate(
        {"data_root": str(tmp_path / "d"), "storage": STORAGE}
    )
    with pytest.raises(StorageUnavailable) as caught:
        resolve_storage(tmp_path, config)
    assert "zz-not-an-account-zz" not in str(caught.value)
    _no_secret(str(caught.value))


# -- the data API on R2, end to end ----------------------------------------------------------


def _r2_world(tmp_path, fake):
    env, client, owner = _world(tmp_path)
    path = env.state / "research-data.json"
    config = json.loads(path.read_text())
    config["storage"] = STORAGE
    write_private(path, json.dumps(config))
    _secrets(env.state)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    return env, client, owner, proposer


def test_ingest_and_cut_replicate_to_r2_and_read_back_through_the_cache(fake, tmp_path):
    env, client, owner, proposer = _r2_world(tmp_path, fake)
    listed = client.get("/data/storage", headers=proposer).json()
    assert listed["active_provider"] == "cloudflare.r2"
    assert listed["configured_secret_names"] == ["access_key_id", "account_id", "secret_access_key"]
    row = _ingest(client, proposer).json()
    done = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1").json()
    assert done["status"] == "succeeded", done
    sync = done["result"]["storage_sync"]
    assert sync["ok"] and sync["provider"] == "cloudflare.r2" and sync["objects_written"] >= 4
    keys = fake.keys()
    assert "garage/v1/logs/local.files/rows.jsonl" in keys
    assert "garage/v1/custody/local.files/ingests.jsonl" in keys
    assert any(k.startswith("garage/v1/custody/local.files/raw/") for k in keys)
    data = tmp_path / "data"
    log_bytes = (data / "logs/local.files/rows.jsonl").read_bytes()
    assert fake.objects["garage/v1/logs/local.files/rows.jsonl"][0] == log_bytes

    cut = _post(
        client, "/data/cuts", {"connector_id": "local.files", "kind": "log_export"}, proposer, "c1"
    ).json()
    executed = _decide(client, f"/data/cuts/{cut['id']}/execute", cut, owner, "x1").json()
    assert executed["status"] == "succeeded", executed
    assert executed["result"]["storage_publish"]["ok"]
    assert f"garage/v1/cuts/{cut['id']}/_index.json" in fake.keys()
    exported = client.get(f"/data/cuts/{cut['id']}/export", headers=proposer).json()

    # Lose the whole local working copy: every read comes back through R2, hash-checked.
    shutil.rmtree(data)
    verified = client.get("/data/logs/local.files/verify", headers=proposer)
    assert verified.json()["ok"] is True and verified.json()["entries"] >= 1
    assert (data / "logs/local.files/rows.jsonl").read_bytes() == log_bytes
    journal = client.get("/data/journal/local.files", headers=proposer)
    assert journal.status_code == 200, journal.text
    assert len(journal.json()["ingests"]) == 1 and journal.json()["raw_payloads"] == 1
    again = client.get(f"/data/cuts/{cut['id']}/export", headers=proposer).json()
    assert again["files"] == exported["files"]

    # A second ingest only appends: the remote log is a prefix of the new local one.
    (tmp_path / "files" / "day2.csv").write_text(
        "entity,field,event_time,value\ns1,close,2026-01-03T21:00:00Z,11\n"
    )
    row2 = _ingest(
        client,
        proposer,
        "p2",
        request={"paths": ["day2.csv"]},
        window={"start": "2026-01-03", "end": "2026-01-03"},
    ).json()
    done2 = _decide(client, f"/data/ingests/{row2['id']}/run", row2, owner, "r2").json()
    assert done2["status"] == "succeeded", done2
    remote = fake.objects["garage/v1/logs/local.files/rows.jsonl"][0]
    assert remote.startswith(log_bytes) and len(remote) > len(log_bytes)

    everything = json.dumps([listed, done, executed, exported, done2])
    _no_secret(everything)
    assert "cloudflarestorage" not in everything


def test_a_diverged_remote_log_fails_the_ingest_closed(fake, tmp_path):
    env, client, owner, proposer = _r2_world(tmp_path, fake)
    fake.objects["garage/v1/logs/local.files/rows.jsonl"] = (
        b'{"forged":true}\n',
        {
            "etag": '"x"',
            "x-amz-meta-tessera-sha256": hashlib.sha256(b'{"forged":true}\n').hexdigest(),
        },
    )
    row = _ingest(client, proposer).json()
    # Read-through does not trigger (no local log yet means the forged log is pulled and the
    # chain check refuses it) or the push refuses the divergence: either way, failed.
    done = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1").json()
    assert done["status"] == "failed", done
    _no_secret(json.dumps(done))


def test_sync_refuses_a_remote_that_is_ahead_or_diverged(tmp_path, labels):
    labels["a.b"] = "unlabelled"
    server = FakeR2()
    storage = R2DatedDataStorage(tmp_path, _client(server), "p")
    log = tmp_path / "logs/a.b/rows.jsonl"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"line1\n")
    assert storage.sync_connector("a.b")["objects_written"] == 1
    assert storage.sync_connector("a.b")["objects_written"] == 0  # idempotent
    log.write_bytes(b"line1\nline2\n")
    assert storage.sync_connector("a.b")["objects_written"] == 1
    log.write_bytes(b"LINE1\nline2\n")
    with pytest.raises(R2StorageError, match="diverged"):
        storage.sync_connector("a.b")
    log.write_bytes(b"line1\n")
    with pytest.raises(R2StorageError, match="ahead"):
        storage.sync_connector("a.b")


def test_a_corrupt_remote_object_is_never_written_into_the_cache(tmp_path, labels):
    labels["open.feed"] = "unlabelled"
    server = FakeR2()
    client = _client(server)
    storage = R2DatedDataStorage(tmp_path / "a", client, "")
    cut_id = "dreq_" + "1" * 32
    directory = storage.cut_directory(cut_id)
    directory.mkdir(parents=True)
    sources = [{"connector_id": "open.feed", "licence_label": "unlabelled"}]
    (directory / "dated-rows.json").write_text(json.dumps({"sources": sources}))
    (directory / "dated-rows.jsonl").write_bytes(b"")
    storage.publish_cut(cut_id)
    server.corrupt(f"v1/cuts/{cut_id}/dated-rows.json", b'{"evil":1}')
    fresh = R2DatedDataStorage(tmp_path / "b", client, "")
    with pytest.raises(R2StorageError, match="sha256 mismatch"):
        fresh.cut_directory(cut_id)
    assert not (tmp_path / "b" / "cuts" / cut_id).exists()
    assert not [p for p in (tmp_path / "b" / "cuts").iterdir()]  # staging cleaned up


def test_a_storage_outage_fails_the_ingest_with_a_redacted_error(fake, tmp_path):
    env, client, owner, proposer = _r2_world(tmp_path, fake)
    row = _ingest(client, proposer).json()
    fake.raise_transport = True
    done = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1").json()
    assert done["status"] == "failed"
    assert "storage_unavailable" in json.dumps(done["result"])
    _no_secret(json.dumps(done))
    assert "cloudflarestorage" not in json.dumps(done)
    listed = client.get("/data/connectors", headers=proposer)
    assert listed.status_code == 409 and listed.json()["code"] == "storage_unavailable"
    _no_secret(listed.text)


def test_mcp_lists_storage_read_only(fake, tmp_path):
    import asyncio

    from tessera_control.api import create_app
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.data_tools import DATA_TOOL_SCOPES
    from tessera_mcp.server import create_server

    env, client, owner, proposer = _r2_world(tmp_path, fake)
    _agent(env, ["data:read"], "mcp")
    reference = tmp_path / "agent.token"
    reference.write_text("synthetic-mcp-token-" + "x" * 30)
    reference.chmod(0o600)
    control = ControlClient(
        Config("http://127.0.0.1:8765", reference, env.project["id"], "planner.local"),
        httpx.ASGITransport(app=create_app(env.state)),
    )
    assert DATA_TOOL_SCOPES["tessera_data_storage"] == "data:read"
    server = create_server(control, data_actions=frozenset({"data:read"}))
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert tools["tessera_data_storage"].annotations.readOnlyHint is True
    result = asyncio.run(server.call_tool("tessera_data_storage", {}))
    body = result[1] if isinstance(result, tuple) else result
    assert body["active_provider"] == "cloudflare.r2"
    _no_secret(json.dumps(body))


# -- jurisdictions, licence refusal (F-A), coded errors, loopback seam -------------------------


def test_the_us_jurisdiction_uses_its_endpoint():
    server = FakeR2(host=f"{ACCOUNT}.us.r2.cloudflarestorage.com")
    client = R2Client(
        R2Credentials(ACCOUNT, KEY_ID, SECRET),
        BUCKET,
        jurisdiction="us",
        transport=server.transport(),
    )
    assert client.put("k", b"1") is not None
    assert str(server.requests[-1].url).startswith(
        f"https://{ACCOUNT}.us.r2.cloudflarestorage.com/"
    )
    assert r2.R2Settings(bucket="tessera-dated", jurisdiction="us").jurisdiction == "us"
    with pytest.raises(StorageUnavailable, match="jurisdiction"):
        R2Client(R2Credentials(ACCOUNT, KEY_ID, SECRET), BUCKET, jurisdiction="apac")


_NO_SOURCES_KEY = object()
_NO_MANIFEST = object()


def _cut(storage: R2DatedDataStorage, sources) -> str:
    cut_id = "dreq_" + "2" * 32
    # The local path only: the read-through ``cut_directory`` would probe the remote first.
    directory = LocalDatedDataStorage.cut_directory(storage, cut_id)
    directory.mkdir(parents=True)
    if sources is _NO_SOURCES_KEY:
        (directory / "dated-rows.json").write_text(json.dumps({"cut_id": cut_id}))
    elif sources is not _NO_MANIFEST:
        (directory / "dated-rows.json").write_text(json.dumps({"sources": sources}))
    (directory / "dated-rows.jsonl").write_bytes(b"")
    return cut_id


def test_a_licensed_connector_is_refused_before_any_request(tmp_path, labels):
    labels["vendor.feed"] = "vendor-terms"
    labels["open.feed"] = "unlabelled"
    server = FakeR2()
    storage = R2DatedDataStorage(tmp_path / "a", _client(server), "p")
    log = tmp_path / "a/logs/vendor.feed/rows.jsonl"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"licensed rows\n")
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        storage.sync_connector("vendor.feed")
    # cut: a licensed declared label, or an unlicensed label on a licensed connector; and a
    # cut that records nothing about its sources (no manifest, no ``sources`` key, an empty
    # list) cannot be classified, so it is refused too (fail closed)
    for index, sources in enumerate(
        (
            [{"connector_id": "open.feed", "licence_label": "vendor-terms"}],
            [{"connector_id": "vendor.feed", "licence_label": "unlabelled"}],
            [],
            _NO_SOURCES_KEY,
            _NO_MANIFEST,
        )
    ):
        # one working copy per case (no request is sent, so nothing else tells them apart)
        fresh = R2DatedDataStorage(tmp_path / f"c{index}", _client(server), "p")
        cut_id = _cut(fresh, sources)
        with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
            fresh.publish_cut(cut_id)
    # read-through: a licensed connector's log and custody are never pulled
    remote = R2DatedDataStorage(tmp_path / "b", _client(server), "p")
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        remote.log("vendor.feed")
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        remote.custody("vendor.feed")
    # the remote HEAD of has_log and the remote GET of verify_connector are refused as well
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        remote.has_log("vendor.feed")
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        remote.verify_connector("vendor.feed")
    assert server.requests == [] and server.objects == {}
    # a remote cut naming a licensed source is never written into the local cache
    clean = R2DatedDataStorage(tmp_path / "d", _client(server), "p")
    cut_id = _cut(clean, [{"connector_id": "open.feed", "licence_label": "unlabelled"}])
    clean.publish_cut(cut_id)
    key = f"p/v1/cuts/{cut_id}/dated-rows.json"
    forged = json.dumps({"sources": [{"connector_id": "x.y", "licence_label": "vendor-terms"}]})
    server.objects[key] = (
        forged.encode(),
        {
            **server.objects[key][1],
            "x-amz-meta-tessera-sha256": hashlib.sha256(forged.encode()).hexdigest(),
        },
    )
    index_key = f"p/v1/cuts/{cut_id}/_index.json"
    index = json.loads(server.objects[index_key][0])
    for item in index["files"]:
        if item["name"] == "dated-rows.json":
            item["sha256"] = hashlib.sha256(forged.encode()).hexdigest()
    body = json.dumps(index, sort_keys=True).encode()
    server.objects[index_key] = (
        body,
        {
            **server.objects[index_key][1],
            "x-amz-meta-tessera-sha256": hashlib.sha256(body).hexdigest(),
        },
    )
    pulled = R2DatedDataStorage(tmp_path / "e", _client(server), "p")
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        pulled.cut_directory(cut_id)
    assert not (tmp_path / "e" / "cuts" / cut_id).exists()


def test_an_unclassifiable_connector_is_refused(tmp_path, labels):
    server = FakeR2()
    storage = R2DatedDataStorage(tmp_path, _client(server), "p")
    log = tmp_path / "logs/ghost.feed/rows.jsonl"
    log.parent.mkdir(parents=True)
    log.write_bytes(b"rows\n")
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        storage.sync_connector("ghost.feed")
    cut_id = _cut(storage, [{"connector_id": "ghost.feed", "licence_label": "unlabelled"}])
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        storage.publish_cut(cut_id)
    (storage.cut_directory(cut_id) / "dated-rows.json").write_text("{not json")
    with pytest.raises(R2StorageError, match="placed only through platform.artifacts"):
        storage.publish_cut(cut_id)
    assert server.requests == []


def test_errors_carry_the_s3_code_and_never_the_message():
    canary = "provider-message-canary"

    def handler(request: httpx.Request) -> httpx.Response:
        body = (
            f"<Error><Code>SignatureDoesNotMatch</Code><Message>{canary} {ACCOUNT} {KEY_ID}"
            f"</Message><Resource>/{BUCKET}/k</Resource><RequestId>{canary}</RequestId></Error>"
        )
        return httpx.Response(403, content=body.encode())

    client = R2Client(
        R2Credentials(ACCOUNT, KEY_ID, SECRET), BUCKET, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(R2StorageError) as caught:
        client.put("k", b"x")
    assert caught.value.why == "HTTP 403 (SignatureDoesNotMatch)"
    assert caught.value.s3_code == "SignatureDoesNotMatch"
    text = str(caught.value) + repr(caught.value)
    _no_secret(text)
    assert canary not in text and BUCKET not in text


@pytest.mark.parametrize(
    ("override", "accepted"),
    [
        ("http://127.0.0.1:9000", True),
        ("http://localhost:65535", True),
        ("https://127.0.0.1:9000", False),
        ("http://127.0.0.2:9000", False),
        ("http://10.0.0.5:9000", False),
        ("http://example.test:80", False),
        ("http://127.0.0.1", False),
        ("http://127.0.0.1:9000/path", False),
    ],
)
def test_endpoint_override_accepts_loopback_only(override, accepted):
    credentials = R2Credentials(ACCOUNT, KEY_ID, SECRET)
    if accepted:
        client = R2Client(credentials, BUCKET, endpoint_override=override)
        assert client.scheme == "http" and override.endswith(client.host)
        assert "127.0.0.1" not in repr(client) and "localhost" not in repr(client)
        return
    with pytest.raises(StorageUnavailable, match="endpoint_override") as refused:
        R2Client(credentials, BUCKET, endpoint_override=override)
    assert override not in str(refused.value)
    # the seam is a class attribute a test subclass sets; never set on the shipped class
    assert r2.CloudflareR2StorageProvider.endpoint_override is None
    assert not hasattr(r2, "ENDPOINT_OVERRIDE")
