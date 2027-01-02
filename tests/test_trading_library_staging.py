"""A downloaded HistoricalData.net library in object storage, and a slice of it cut on a worker
(ADR 0357). Synthetic prices, the loopback S3 stand-in, no vendor and no network."""

# ruff: noqa: F811
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for package in ("tessera-trading-historicaldata", "tessera-storage-cloudflare-r2"):
    if str(ROOT / "packages" / package / "src") not in sys.path:
        sys.path.insert(0, str(ROOT / "packages" / package / "src"))

from s3_standin import s3_standin  # noqa: E402, F401
from tessera_storage_cloudflare_r2 import R2DatedDataStorage, R2StorageError, staging  # noqa: E402
from tessera_storage_cloudflare_r2.staging import staged  # noqa: E402
from tessera_trading_historicaldata import library  # noqa: E402
from tessera_trading_historicaldata.library import (  # noqa: E402
    CONNECTOR_ID,
    cut_slice,
    library_files,
    plan_slice,
    publish_library,
    slice_paths,
)
from test_r2_licensed_opt_in import OPT_IN, client, labels  # noqa: E402, F401
from test_trading_historicaldata import LINK, _library, _manifest  # noqa: E402

from tessera_control.connector_kit import ConnectorError  # noqa: E402

LABEL = "historicaldata-net-license"
AS_OF = "2027-01-01T00:00:00Z"
BIG = 10**9
FOR = {"issued_for": "a test worker"}


@pytest.fixture
def store(tmp_path, client, labels):
    labels[CONNECTOR_ID] = LABEL
    return R2DatedDataStorage(tmp_path / "host", client, "p", **OPT_IN)


@pytest.fixture
def root(tmp_path):
    top = _library(tmp_path)
    (top / "update.py").write_text(f"LINK = '{LINK}'\n")  # what a purchase ships with
    (top / "README.md").write_text(LINK)
    return top


@pytest.fixture
def scratch(tmp_path):
    (tmp_path / "scratch").mkdir()
    return tmp_path / "scratch"


def test_only_delivery_files_are_published(store, root, s3_standin):
    report = publish_library(store, root, never_publish=[LINK])
    paths = store.fileset(report["fileset_id"]).paths
    assert "symbols.csv" in paths and "day_by_symbol/KO_day.csv" in paths
    assert "day_by_date/last-21-days_manifest.json" in paths
    assert "update.py" not in paths and "README.md" not in paths
    assert len(paths) == report["files"] == 9
    for key, stored in s3_standin.objects.items():
        assert LINK.encode() not in stored.body and "KO" not in key and LABEL not in key


def test_a_manifest_with_the_download_link_is_refused(store, root, s3_standin):
    path = root / "day_by_symbol/manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "origin": LINK}))
    with pytest.raises(ConnectorError, match="must not be published") as caught:
        publish_library(store, root, never_publish=[LINK])
    assert LINK not in str(caught.value) and s3_standin.objects == {}


def test_a_library_that_differs_from_its_manifests_is_refused(store, root):
    (root / "day_by_symbol/KO_day.csv").write_bytes(b"tampered")
    with pytest.raises(R2StorageError, match="not the one described"):
        publish_library(store, root)
    (root / "day_by_symbol/KO_day.csv").unlink()
    with pytest.raises(ConnectorError, match="1 files listed by a manifest"):
        publish_library(store, root)
    assert publish_library(store, root, allow_missing=True)["missing_files"] == 1
    (root / "day_by_symbol/manifest.json").unlink()
    (root / "day_by_symbol/manifest.json").symlink_to("/etc/hostname")
    with pytest.raises(ConnectorError, match="a symlink"):
        library_files(root)


def test_manifests_that_disagree_are_refused(root):
    other = _manifest({"day_by_symbol/KO_day.csv": b"another"}, "root")
    (root / "manifest.json").write_bytes(other)
    with pytest.raises(ConnectorError, match="different contents"):
        library_files(root)


def test_a_slice_takes_its_manifests_along(root):
    available = library_files(root).files
    assert slice_paths(available, symbols=["KO"]) == [
        "day_by_symbol/KO_day.csv",
        "day_by_symbol/manifest.json",
        "minute_by_symbol/KO_minute.csv",
        "minute_by_symbol/manifest.json",
        "symbols.csv",
    ]
    lifecycles = slice_paths(available, symbols=["TWTR"], collections=["day_by_symbol"])
    assert sum(path.endswith(".csv") for path in lifecycles) == 3  # both, and the symbols
    with pytest.raises(ConnectorError, match="no file in the library for: NOPE"):
        slice_paths(available, symbols=["KO", "NOPE"])


def test_without_the_opt_in_the_library_stays_local(tmp_path, client, labels, root, s3_standin):
    labels[CONNECTOR_ID] = LABEL
    plain = R2DatedDataStorage(tmp_path / "host", client, "p")
    with pytest.raises(R2StorageError, match="stays local"):
        publish_library(plain, root)
    assert s3_standin.requests == []


def test_a_worker_cuts_a_slice_and_the_result_is_accepted(store, root, scratch, tmp_path):
    fileset_id = publish_library(store, root)["fileset_id"]
    options = {"collections": ["day_by_symbol"], "max_outputs": 4}
    plan = plan_slice(store, fileset_id, **FOR, symbols=["KO"], **options)
    plan.write(tmp_path / "plan.json")
    record = store.client.get(store.key("staging", plan.session, "session.json"))
    assert json.loads(record)["issued_for"] == FOR["issued_for"]
    with pytest.raises(TypeError, match="issued_for"):
        plan_slice(store, fileset_id, symbols=["KO"])
    text = (tmp_path / "plan.json").read_text()
    assert LINK not in text and "dl.vendor" not in text and "credential-ref" not in text
    done = subprocess.run(
        [sys.executable, "-m", "tessera_storage_cloudflare_r2.staging", "run"]
        + ["--plan", str(tmp_path / "plan.json"), "--scratch-root", str(scratch)]
        + ["--budget-bytes", str(BIG), "--", sys.executable, "-m"]
        + ["tessera_trading_historicaldata.library", "cut", "--as-of", "2099-01-01T00:00:00Z"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert [path.name for path in scratch.iterdir()] == [staging.ROOT_LOCK]
    report = store.accept_outputs(plan.session)
    assert [f["path"] for f in report["files"]] == ["cut/dated-rows.json", "cut/dated-rows.jsonl"]
    assert report["licence_labels"] == [LABEL]
    with staged(
        store.staging_plan(**FOR, fileset_id=plan.session), scratch, budget_bytes=BIG
    ) as again:
        manifest = json.loads((again.data / "cut/dated-rows.json").read_bytes())
    assert manifest["sources"][0]["licence_label"] == LABEL and manifest["row_count"] > 0


def test_a_slice_can_be_issued_with_uploads_that_outlive_its_downloads(store, root):
    fileset_id = publish_library(store, root)["fileset_id"]
    options = {"symbols": ["KO"], "max_outputs": 1, "expires": 600}
    plan = plan_slice(store, fileset_id, **FOR, **options, output_expires=86400, now=lambda: 0.0)
    assert plan.expires_at == "1970-01-01T00:10:00Z"
    assert plan.outputs.expires_at == "1970-01-02T00:00:00Z"


def test_a_cut_of_a_slice_looks_no_further_than_its_as_of(store, root, scratch):
    fileset_id = publish_library(store, root)["fileset_id"]
    plan = plan_slice(store, fileset_id, **FOR, symbols=["KO"], collections=["day_by_symbol"])
    with staged(plan, scratch, budget_bytes=BIG) as session:
        early = cut_slice(session.data, session.out / "a", as_of="2022-09-15T00:00:00Z")
        late = cut_slice(session.data, session.out / "b", as_of=AS_OF)
        assert 0 < early["row_count"] < late["row_count"]
        assert [p.name for p in session.directory.glob(".ingest-*")] == []
        with pytest.raises(ConnectorError, match="not ingested"):
            cut_slice(session.data, session.out / "c", as_of=AS_OF, paths=["day_by_symbol/X.csv"])


def test_the_trading_package_does_not_import_the_storage_plugin():
    package = Path(library.__file__).parent
    for path in package.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            assert not any("cloudflare" in name for name in names), path.name
