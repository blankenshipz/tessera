"""Security master on partial vendor samples: optional symbols.csv, provisional lifecycles and
unverified-file confidence (H-5). Synthetic library only; no network."""

from __future__ import annotations

import hashlib
import json

import pytest
from secmaster_fixture import EDGAR_AT, FILERS, VENDOR_AT, Clock, write_library
from tessera_trading_securitymaster import VENDOR_CONNECTOR_ID, VendorLifecycleConnector
from tessera_trading_securitymaster.vendor import symbols_facts
from test_trading_securitymaster import _service, trading_on  # noqa: F401

from tessera_control.connector_kit import ConnectorError

pytestmark = pytest.mark.usefixtures("trading_on")

# sha256 of "SYMBOL:first date" (unchanged since the first release of the security master).
GOLDEN_IDS = {
    ("CASHT", "2010-01-04"): "sm_dfb35eca77ce73fb",
    ("STKT", "2010-01-04"): "sm_d02a98ef5623bf53",
    ("ACQR", "2010-01-04"): "sm_0598301c6b05eceb",
    ("OLDN", "2010-01-04"): "sm_4015247ca992266c",
    ("NEWN", "2020-01-06"): "sm_4015247ca992266c",
    ("BKRP", "2005-01-03"): "sm_31923b704bed9196",
    ("PARNT", "2010-01-04"): "sm_039bebe4f67871b4",
    ("SPNC", "2020-01-06"): "sm_2faffdb0ef54bb82",
    ("UNKN", "2010-01-04"): "sm_b9741990e7d66357",
    ("ABC", "2005-01-03"): "sm_41cbfae4883f6cc1",
    ("ABC", "2020-01-06"): "sm_39680fdd5385f495",
    ("RCNT", "2021-01-04"): "sm_c473fee930bf63b2",
}


def _library(tmp_path):
    return tmp_path / "lib"


def _root_manifest(lib, *, sha=None):
    content = (lib / "symbols.csv").read_bytes()
    entry = {
        "name": "symbols.csv",
        "bytes": len(content),
        "sha256": sha or hashlib.sha256(content).hexdigest(),
    }
    (lib / "manifest.json").write_text(json.dumps({"product": "synthetic", "files": [entry]}))


def _build(service, **vendor):
    built = service.run_build({"vendor": vendor}, by="owner")
    assert built["status"] == "succeeded", built
    return built


def _one(service, ticker, on):
    matches = service.resolve(ticker, on)["matches"]
    assert len(matches) == 1, matches
    return service.security(matches[0]["security_id"])


def _vendor_rows(service, field):
    rows = service.storage.log(VENDOR_CONNECTOR_ID).as_of("2099-01-01T00:00:00Z")
    return [view.row for view in rows if view.row.field == field]


@pytest.fixture
def bars_only(tmp_path):
    clock = Clock(VENDOR_AT)
    service = _service(tmp_path, clock)
    (_library(tmp_path) / "symbols.csv").unlink()
    _build(service, symbols="optional")
    return service, clock


def test_required_is_the_default_and_still_refuses_a_missing_symbols_csv(tmp_path):
    service = _service(tmp_path, Clock(VENDOR_AT))
    (_library(tmp_path) / "symbols.csv").unlink()
    assert VendorLifecycleConnector.request_model().symbols == "required"
    assert service.run_build({"vendor": {}}, by="owner")["status"] != "succeeded"
    assert service.status()["coverage"]["securities"] == 0


def test_a_bars_only_library_builds_low_confidence_lifecycles_with_review_items(bars_only):
    service, _ = bars_only
    assert service.status()["coverage"]["securities"] == 11
    dead = _one(service, "CASHT", "2010-01-04")
    assert dead["vendor_confidence"] == "low" and "symbols_missing" in dead["flags"]
    assert dead["listing"] == {"start": "2005-01-03", "end": "2015-06-30"}
    # Nothing the file name does not say is guessed.
    assert dead["cik"] is None and dead["name"] in ("", None) and dead["figi"] is None
    assert {t["confidence"] for t in dead["tickers"]} == {"low"}
    ending = next(e for e in dead["events"] if e["kind"] == "delisting")
    assert ending["needs_review"] and ending["confidence"] == "low"
    assert "symbols_missing" in ending["notes"]
    alive = _one(service, "ACQR", "2010-01-04")
    assert alive["listing"]["end"] is None and "symbols_missing" in alive["flags"]
    flagged = {
        item["security_id"]
        for item in service.review_queue()["items"]
        if "symbols_missing" in json.dumps(item)
    }
    assert {dead["security_id"], alive["security_id"]} <= flagged
    assert len(flagged) == 11


def test_a_price_folder_without_any_manifest_builds_when_asked(tmp_path):
    service = _service(tmp_path, Clock(VENDOR_AT))
    lib = _library(tmp_path)
    (lib / "symbols.csv").unlink()
    (lib / "day_by_symbol" / "manifest.json").unlink()
    refused = service.run_build({"vendor": {"symbols": "optional"}}, by="owner")
    assert refused["status"] != "succeeded"
    _build(service, symbols="optional", require_manifest=False)
    assert service.status()["coverage"]["securities"] == 11


def test_optional_still_reads_a_present_symbols_csv_and_refuses_a_broken_one(tmp_path):
    service = _service(tmp_path, Clock(VENDOR_AT))
    lib = _library(tmp_path)
    good = (lib / "symbols.csv").read_bytes()
    (lib / "symbols.csv").write_bytes(b"not,the,vendor,header\r\n")
    refused = service.run_build({"vendor": {"symbols": "optional"}}, by="owner")
    assert refused["status"] != "succeeded"
    (lib / "symbols.csv").write_bytes(good)
    _build(service, symbols="optional")
    assert "symbols_missing" not in _one(service, "CASHT", "2010-01-04")["flags"]


def test_symbols_csv_arriving_later_ends_the_provisional_state(bars_only, tmp_path):
    service, clock = bars_only
    write_library(_library(tmp_path))
    clock.now = EDGAR_AT
    _build(service)
    security = _one(service, "CASHT", "2010-01-04")
    assert "symbols_missing" not in security["flags"]
    assert security["vendor_confidence"] == "medium" and security["name"] == "Cash Target Inc"
    # What was known before the second download is still the provisional record.
    earlier = service.resolve("CASHT", "2010-01-04", "2026-11-22T00:00:00Z")["matches"][0]
    assert "symbols_missing" in earlier["flags"]


def test_an_unlisted_symbols_csv_is_medium_and_marked_unverified(tmp_path):
    service = _service(tmp_path, Clock(VENDOR_AT))
    _build(service)
    for row in _vendor_rows(service, "vendor.symbol"):
        attrs = dict(row.attributes)
        assert attrs["confidence"] == "medium" and attrs["vendor_unverified"] == "true"
    security = _one(service, "CASHT", "2010-01-04")
    assert security["vendor_confidence"] == "medium"
    assert {t["confidence"] for t in security["tickers"]} == {"medium"}


def test_a_symbols_csv_the_root_manifest_vouches_for_is_high(tmp_path):
    service = _service(tmp_path, Clock(VENDOR_AT))
    _root_manifest(_library(tmp_path))
    _build(service)
    attrs = dict(_vendor_rows(service, "vendor.symbol")[0].attributes)
    assert attrs["confidence"] == "high" and "vendor_unverified" not in attrs
    assert _one(service, "CASHT", "2010-01-04")["vendor_confidence"] == "high"


def test_a_symbols_csv_that_differs_from_its_manifest_entry_is_refused(tmp_path):
    service = _service(tmp_path, Clock(VENDOR_AT))
    _root_manifest(_library(tmp_path), sha="0" * 64)
    assert service.run_build({"vendor": {}}, by="owner")["status"] != "succeeded"
    assert service.status()["coverage"]["securities"] == 0


def test_rows_an_older_connector_wrote_as_high_read_as_medium(tmp_path, monkeypatch):
    from tessera_trading_securitymaster import vendor

    real = vendor._attrs
    # Connector version 2: every fact "high", nothing about verification.
    monkeypatch.setattr(vendor, "_attrs", lambda cite, **extra: real(cite))
    service = _service(tmp_path, Clock(VENDOR_AT))
    _build(service)
    assert dict(_vendor_rows(service, "vendor.symbol")[0].attributes)["confidence"] == "high"
    assert _one(service, "CASHT", "2010-01-04")["vendor_confidence"] == "medium"


@pytest.mark.parametrize("edgar", [False, True])
def test_security_ids_are_unchanged(tmp_path, edgar):
    clock = Clock(VENDOR_AT)
    service = _service(tmp_path, clock)
    _build(service)
    if edgar:
        clock.now = EDGAR_AT
        body = {"edgar": {"ciks": sorted(FILERS), "documents": True}}
        assert service.run_build(body, by="owner")["status"] == "succeeded"
    found = {key: _one(service, *key)["security_id"] for key in GOLDEN_IDS}
    assert found == GOLDEN_IDS


def test_symbols_facts_default_to_unverified(tmp_path):
    lib = write_library(tmp_path / "x")
    facts = list(symbols_facts((lib / "symbols.csv").read_bytes(), VENDOR_AT))
    assert {dict(f.attributes)["confidence"] for f in facts} == {"medium"}
    with pytest.raises(ConnectorError):
        list(symbols_facts(b"x\r\n", VENDOR_AT))
