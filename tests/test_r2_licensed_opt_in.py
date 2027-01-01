"""The opt-in for licensed data in a private R2 bucket (ADR 0357), against the loopback
stand-in. Off, nothing changes; on, only data with a known licence moves, and it says so."""

# ruff: noqa: F811
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

R2_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-storage-cloudflare-r2" / "src"
if str(R2_SRC) not in sys.path:
    sys.path.insert(0, str(R2_SRC))

from pydantic import ValidationError  # noqa: E402
from s3_standin import STANDIN_ACCOUNT, s3_standin  # noqa: E402, F401
from tessera_storage_cloudflare_r2 import (  # noqa: E402
    CloudflareR2StorageProvider,
    R2Client,
    R2Credentials,
    R2DatedDataStorage,
    R2Settings,
    R2StorageError,
)
from tessera_storage_cloudflare_r2 import storage as r2_storage  # noqa: E402

from tessera_control import platform_artifacts_storage, storage_providers  # noqa: E402
from tessera_control.connector_kit import RawPayload  # noqa: E402
from tessera_control.dated_data_store import LocalDatedDataStorage  # noqa: E402
from tessera_control.dated_rows import DatedRowLog, NewObservation  # noqa: E402
from tessera_control.storage_providers import StorageUnavailable  # noqa: E402

AT = "2026-01-02T22:00:00Z"
OPEN, VENDOR, GHOST = "open.feed", "vendor.feed", "ghost.feed"
LABEL = "vendor-terms"
CUT = "dreq_" + "4" * 32
SKIPPED = {"skipped": "licensed_local_only"}
OPT_IN = {"allow_licensed_data": True, "bucket_access": "private"}


@pytest.fixture(autouse=True)
def labels(monkeypatch):
    declared = {OPEN: "cc0", VENDOR: LABEL}  # GHOST cannot be classified

    def declared_licence_label(cid):
        if cid not in declared:
            raise StorageUnavailable("licensed_connector_unknown")
        return declared[cid]

    monkeypatch.setattr(
        platform_artifacts_storage, "declared_licence_label", declared_licence_label
    )
    monkeypatch.setattr(r2_storage, "_PRIVATE", {})
    return declared


@pytest.fixture
def client(s3_standin):
    return R2Client(
        R2Credentials(STANDIN_ACCOUNT, s3_standin.access_key_id, s3_standin.secret),
        s3_standin.bucket,
        timeout=10.0,
        endpoint_override=f"http://{s3_standin.endpoint}",
        sleep=lambda seconds: None,
    )


def fill(store, cid) -> bytes:
    payload = RawPayload("https://example.com/a", b"raw " + cid.encode(), AT, "text/plain")
    LocalDatedDataStorage(store.root).custody(cid).keep(payload, cid)
    log = store.root / "logs" / cid / "rows.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    row = NewObservation("e1", "close", "2026-01-02T21:00:00Z", AT, cid, "a" * 64, 1.0)
    DatedRowLog(log).append([row], recorded_at=AT)
    return log.read_bytes()


def write_cut(store, sources) -> None:
    directory = store.root / "cuts" / CUT
    directory.mkdir(parents=True)
    document = {} if sources is None else {"sources": sources}
    (directory / "dated-rows.json").write_text(json.dumps(document))
    (directory / "dated-rows.jsonl").write_bytes(b"{}\n")


def source(cid, label):
    return {"connector_id": cid, "licence_label": label}


# -- settings ------------------------------------------------------------------------------------


def test_the_opt_in_is_off_by_default_and_needs_the_private_declaration(tmp_path, client):
    settings = R2Settings(bucket="a-bucket")
    assert settings.allow_licensed_data is False and settings.bucket_access is None
    assert R2Settings(bucket="a-bucket", **OPT_IN).allow_licensed_data is True
    with pytest.raises(ValidationError, match="bucket_access"):
        R2Settings(bucket="a-bucket", allow_licensed_data=True)
    with pytest.raises(StorageUnavailable, match="settings are invalid"):
        storage_providers.provider_settings(
            CloudflareR2StorageProvider, {"bucket": "a-bucket", "allow_licensed_data": True}
        )
    # The library API cannot skip the declaration either.
    for access in (None, "public"):
        with pytest.raises(StorageUnavailable, match="bucket_access"):
            R2DatedDataStorage(tmp_path, client, allow_licensed_data=True, bucket_access=access)


@pytest.mark.parametrize(
    "extra",
    [
        {"bucket_access": "public"},
        {"public_url": "https://data.example.com"},
        {"custom_domain": "data.example.com"},
        {"r2_dev": True},
        {"bucket": "pub-0123.r2.dev"},
        {"allow_licensed_data": 1},
        {"allow_licensed_data": "true"},
    ],
)
def test_a_public_address_and_a_loose_flag_are_refused(extra):
    with pytest.raises(ValidationError):
        R2Settings(**{"bucket": "a-bucket", **OPT_IN, **extra})


# -- what moves ----------------------------------------------------------------------------------


@pytest.mark.parametrize("options", [{}, {"bucket_access": "private"}])
def test_without_the_opt_in_licensed_data_stays_local(tmp_path, client, s3_standin, options):
    store = R2DatedDataStorage(tmp_path, client, "p", **options)
    fill(store, VENDOR)
    write_cut(store, [source(VENDOR, LABEL)])
    assert store.sync_connector(VENDOR) == SKIPPED
    assert store.verify_connector(VENDOR) == {"provider": "cloudflare.r2", **SKIPPED}
    assert store.publish_cut(CUT) == SKIPPED
    store.log(VENDOR), store.custody(VENDOR)
    with pytest.raises(R2StorageError, match="stays local"):
        store.publish_library(VENDOR, tmp_path, {"a.csv": ("a" * 64, 1)})
    with pytest.raises(R2StorageError, match="stays local"):
        store.staging_plan(issued_for="a test worker", connector_id=VENDOR)
    assert s3_standin.requests == []


def test_opted_in_licensed_data_is_synced_verified_and_pulled(tmp_path, client, s3_standin):
    store = R2DatedDataStorage(tmp_path / "a", client, "p", **OPT_IN)
    log = fill(store, VENDOR)
    write_cut(store, [source(VENDOR, LABEL), source(OPEN, "cc0")])
    assert store.sync_connector(VENDOR)["objects_written"] == 3  # blob, index, log
    assert store.publish_cut(CUT)["objects_written"] == 3
    assert store.verify_connector(VENDOR)["remote_is_prefix_of_local"] is True
    # Every object records the basis and the labels; no key names a licence.
    assert len(s3_standin.objects) > 6
    for key, stored in s3_standin.objects.items():
        assert stored.meta["x-amz-meta-tessera-licensed-storage"] == "operator-opt-in", key
        assert stored.meta["x-amz-meta-tessera-licence-labels"] == LABEL
        assert LABEL not in key
    fresh = R2DatedDataStorage(tmp_path / "b", client, "p", **OPT_IN)
    assert fresh.has_log(VENDOR) is True
    assert len(fresh.log(VENDOR)) == 1
    assert (tmp_path / "b/logs" / VENDOR / "rows.jsonl").read_bytes() == log
    assert len(fresh.custody(VENDOR).index()) == 1
    assert (fresh.cut_directory(CUT) / "dated-rows.jsonl").read_bytes() == b"{}\n"
    # A storage without the opt-in on the same bucket does not pull them.
    closed = R2DatedDataStorage(tmp_path / "c", client, "p")
    assert closed.has_log(VENDOR) is False
    with pytest.raises(R2StorageError, match="placed only through"):
        closed.cut_directory(CUT)


def test_unlicensed_data_is_stored_as_before_under_the_opt_in(tmp_path, client, s3_standin):
    store = R2DatedDataStorage(tmp_path, client, "p", **OPT_IN)
    fill(store, OPEN)
    store.sync_connector(OPEN)
    metadata = [name for stored in s3_standin.objects.values() for name in stored.meta]
    assert set(metadata) == {"x-amz-meta-tessera-sha256"}
    assert {seen.auth_mode for seen in s3_standin.requests} == {"header"}  # no bucket probe


def test_unclassifiable_data_stays_local_under_the_opt_in(tmp_path, client, s3_standin):
    store = R2DatedDataStorage(tmp_path / "a", client, "p", **OPT_IN)
    fill(store, GHOST)
    assert store.sync_connector(GHOST) == SKIPPED
    cases = [
        ([source(GHOST, LABEL)], True),  # a label, but a connector nobody can classify
        ([source(VENDOR, LABEL), source(GHOST, "cc0")], True),
        ([source(VENDOR, "Not A Label")], True),
        ([], False),  # nothing says where the rows came from
        (None, False),
    ]
    for number, (sources, skipped) in enumerate(cases):
        case = R2DatedDataStorage(tmp_path / f"c{number}", client, "p", **OPT_IN)
        write_cut(case, sources)
        if skipped:
            assert case.publish_cut(CUT) == SKIPPED
        else:
            with pytest.raises(R2StorageError, match="placed only through"):
                case.publish_cut(CUT)
    assert s3_standin.requests == []


# -- the bucket check ----------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["public", "broken"])
def test_a_bucket_that_is_not_shown_private_gets_nothing(
    tmp_path, client, s3_standin, monkeypatch, answer
):
    def refuses(self):
        if answer == "broken":
            raise R2StorageError("anonymous", "", "HTTP 500")
        return False

    monkeypatch.setattr(R2Client, "refuses_anonymous", refuses)
    store = R2DatedDataStorage(tmp_path, client, "p", **OPT_IN)
    fill(store, VENDOR)
    write_cut(store, [source(VENDOR, LABEL)])
    for call in (
        lambda: store.sync_connector(VENDOR),
        lambda: store.publish_cut(CUT),
        lambda: store.verify_connector(VENDOR),
    ):
        with pytest.raises(R2StorageError, match="without a signature|HTTP 500"):
            call()
    assert s3_standin.objects == {}


def test_the_bucket_check_sends_no_credential_and_is_remembered(tmp_path, client, s3_standin):
    now = [1000.0]
    store = R2DatedDataStorage(tmp_path, client, "p", clock=lambda: now[0], **OPT_IN)
    for _ in range(2):
        store.require_private((LABEL,))
    assert [seen.auth_mode for seen in s3_standin.requests] == ["none"]
    now[0] += r2_storage.PRIVATE_TTL
    store.require_private((LABEL,))
    assert len(s3_standin.requests) == 2


@pytest.mark.parametrize(
    ("status", "expected"), [(200, False), (400, True), (401, True), (403, True), (404, None)]
)
def test_what_an_unsigned_listing_proves(status, expected):
    import httpx

    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    client = R2Client(R2Credentials("0" * 32, "k", "s"), "a-bucket", transport=transport)
    if expected is None:
        with pytest.raises(R2StorageError, match="HTTP 404"):
            client.refuses_anonymous()
    else:
        assert client.refuses_anonymous() is expected


# -- audit and listings --------------------------------------------------------------------------


def test_the_audit_tells_opted_in_copies_from_stray_ones(tmp_path, client, labels):
    store = R2DatedDataStorage(tmp_path, client, "p", **OPT_IN)
    fill(store, VENDOR)
    fill(store, OPEN)
    store.sync_connector(VENDOR)
    store.sync_connector(OPEN)
    report = store.audit_replicas()
    assert {entry.connector_id for entry in report.licensed} == {VENDOR}
    assert report.licensed_without_opt_in == ()
    assert {entry.licence_labels for entry in report.licensed} == {(LABEL,)}
    assert all(entry.intact for entry in report.entries)
    labels[OPEN] = "other-terms"  # relabelled after it was stored
    report = store.audit_replicas()
    assert {entry.connector_id for entry in report.licensed_without_opt_in} == {OPEN}
    body = report.to_json()
    assert body["licensed_objects"] == len(report.entries)
    assert 0 < body["licensed_without_opt_in"] < body["licensed_objects"]
    # A storage without the opt-in still reports them, and can delete them.
    closed = R2DatedDataStorage(tmp_path / "other", client, "p")
    audit = closed.audit_replicas(VENDOR)
    assert audit.licensed and closed.delete(audit.licensed[0].key, audit=audit) is True


def test_the_core_replica_audit_still_reports_opted_in_copies(tmp_path, client):
    from tessera_control.storage_jobs import replica_audit

    store = R2DatedDataStorage(tmp_path, client, "p", **OPT_IN)
    fill(store, VENDOR)
    store.sync_connector(VENDOR)
    store.staging_plan(issued_for="a test worker", connector_id=VENDOR)  # leaves a session record
    report = replica_audit(store, tmp_path)
    assert {item["finding"] for item in report["findings"]} == {"licensed_replica", "unknown_key"}
    assert report["ok"] is False


def test_the_storage_listing_names_no_secret_or_bucket(tmp_path, client, monkeypatch):
    from importlib.metadata import EntryPoint

    from tessera_control.research_data_config import ResearchDataConfig

    target = "tessera_storage_cloudflare_r2:CloudflareR2StorageProvider"
    entry = EntryPoint("cloudflare.r2", target, "tessera.storage_providers")
    monkeypatch.setattr(storage_providers, "_entry_points", lambda group: [entry])
    block = {
        "provider": "cloudflare.r2",
        "settings": {"bucket": "a-private-bucket", **OPT_IN},
        "secrets": {"account_id": "credential-ref:r2-account-id"},
    }
    config = ResearchDataConfig.model_validate({"data_root": str(tmp_path), "storage": block})
    listed = json.dumps(storage_providers.describe_storage(tmp_path, config))
    assert "allow_licensed_data" in listed  # in the settings schema, not as a value
    shown = listed + repr(R2DatedDataStorage(tmp_path, client, "p", **OPT_IN))
    for private in ("a-private-bucket", "r2-account-id", client.bucket, client.host):
        assert private not in shown
