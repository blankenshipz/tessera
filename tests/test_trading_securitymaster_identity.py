"""Security master vendor identity check and defect report (adversarial review B1).

Small synthetic vendor libraries, one per defect shape the review found in real vendor
files: a recycled ticker holding two companies across a multi-year hole, an ETF-typed file
holding a common stock, ETF rows heading a common stock's file, rows after a delisting
date, a CS-typed fund, and a clean file. Every company, CIK, date and price is invented;
EDGAR is ``httpx.MockTransport``; nothing touches the network.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import date, timedelta

import httpx
import pytest
from secmaster_fixture import USER_AGENT, Clock, edgar_transport
from tessera_trading_historicaldata.hdnet import DAY_COLUMNS, SYMBOLS_COLUMNS
from tessera_trading_securitymaster import (
    DEFAULT_POLICY,
    EDGAR_CONNECTOR_ID,
    IDENTITY_RULE,
    VENDOR_CONNECTOR_ID,
    EdgarFilingsConnector,
    HistoricalDataPrices,
    IdentityRule,
    SecmasterError,
    SecmasterService,
    VendorLifecycleConnector,
    exclusions,
)
from tessera_trading_securitymaster._scope import digest
from tessera_trading_securitymaster.identity import GAP_SCAN_WEEKDAYS, weekdays_between
from tessera_trading_securitymaster.service import EXPERIMENTAL_NOTE

from tessera_control import research_modules
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.dated_rows import NewObservation

VENDOR_AT = "2043-03-16T23:00:00Z"
EDGAR_AT = "2043-03-20T12:00:00Z"


def _weekdays(start: str, end: str) -> list[str]:
    day, last, out = date.fromisoformat(start), date.fromisoformat(end), []
    while day <= last:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _rows(*runs: tuple[str, str, str]) -> list[tuple[str, str]]:
    """Dense weekday rows: one constant synthetic close per ``(start, end, close)`` run."""
    return [(d, close) for start, end, close in runs for d in _weekdays(start, end)]


# symbol -> (history, name, type, exchange, status, delisted_at, cik, file, rows)
LIBRARY = {
    # A recycled ticker, two companies and a long hole in one active file. The
    # vendor's CIK belongs to the later company, whose first EDGAR filing is
    # years after the early rows.
    "TSTA": (
        "TSTA:2033-03-02",
        "Alpha Works Inc",
        "CS",
        "NYSE",
        "active",
        "",
        "2000001",
        "TSTA_day.csv",
        _rows(("2033-03-02", "2033-07-29", "90"), ("2041-02-04", "2041-05-31", "10")),
    ),
    # A common stock's history in a file the vendor types and names as an ETF.
    "TSTB": (
        "TSTB:2039-09-06",
        "Synthetic Basket ETF",
        "ETF",
        "NASDAQ",
        "active",
        "",
        "",
        "TSTB_day.csv",
        _rows(("2039-09-06", "2040-02-29", "100")),
    ),
    # An ETF's rows (it traded as TSTC first) head the common stock's file.
    "TSTC": (
        "TSTC:2041-09-03",
        "Gamma Platforms Inc",
        "CS",
        "NASDAQ",
        "active",
        "",
        "2000003",
        "TSTC_day.csv",
        _rows(("2041-09-03", "2042-04-17", "20"), ("2042-08-12", "2043-01-30", "200")),
    ),
    # ... and the ETF's own lifecycle, whose vendor history says it held TSTC first.
    "TSTD": (
        "TSTC:2041-09-03|TSTD:2042-04-23",
        "Synthetic Sector ETF",
        "ETF",
        "NYSE",
        "active",
        "",
        "",
        "TSTD_day.csv",
        _rows(("2042-04-23", "2043-01-30", "15")),
    ),
    # A delisted file whose rows run well past its delisting date.
    "TSTE": (
        "TSTE:2034-03-06",
        "Epsilon Trust Corp",
        "CS",
        "NYSE",
        "delisted",
        "2034-07-28",
        "2000004",
        "TSTE_day_delisted_2034-07-28.csv",
        _rows(("2034-03-06", "2035-11-30", "30")),
    ),
    # A gap file carrying the old company's CIK: it deregistered before the
    # later rows, so the rows after the hole are another security.
    "TSTF": (
        "TSTF:2031-10-06",
        "Zeta Holdings Corp",
        "CS",
        "NYSE",
        "active",
        "",
        "2000006",
        "TSTF_day.csv",
        _rows(("2031-10-06", "2032-05-06", "50"), ("2040-02-06", "2040-05-03", "5")),
    ),
    # A fund typed CS.
    "TSTG": (
        "TSTG:2038-05-03",
        "Synthetic Fund ETF",
        "CS",
        "NYSE",
        "delisted",
        "2038-08-30",
        "",
        "TSTG_day_delisted_2038-08-30.csv",
        _rows(("2038-05-03", "2038-08-27", "25")),
    ),
    # A clean file: dense rows, consistent EDGAR span, consistent type.
    "TSTH": (
        "TSTH:2036-02-04",
        "Theta Industries Inc",
        "CS",
        "NYSE",
        "active",
        "",
        "2000005",
        "TSTH_day.csv",
        _rows(("2036-02-04", "2037-01-29", "40")),
    ),
}

# cik -> (name, tickers, exchanges, [(accession, filed, form, items, document, text)])
FILERS = {
    2000001: (
        "ALPHA WORKS INC",
        ["TSTA"],
        ["NYSE"],
        [
            ("0002000001-40-000001", "2040-10-02", "S-1", "", "", None),
            ("0002000001-40-000002", "2041-04-12", "10-Q", "", "", None),
        ],
    ),
    2000002: (
        "BETA HOLDINGS INC",
        ["TSTB"],
        ["Nasdaq"],
        [
            ("0002000002-39-000001", "2039-02-15", "10-K", "", "", None),
            ("0002000002-39-000001", "2040-01-17", "10-Q", "", "", None),
        ],
    ),
    2000003: (
        "GAMMA PLATFORMS INC",
        ["TSTC"],
        ["Nasdaq"],
        [
            ("0002000003-35-000001", "2035-06-12", "S-1", "", "", None),
            ("0002000003-42-000001", "2042-04-23", "10-K", "", "", None),
        ],
    ),
    2000004: (
        "EPSILON TRUST CORP",
        [],
        [],
        [
            ("0002000004-32-000001", "2032-01-13", "10-K", "", "", None),
            ("0002000099-34-000001", "2034-07-18", "25-NSE", "", "", None),
        ],
    ),
    2000005: (
        "THETA INDUSTRIES INC",
        ["TSTH"],
        ["NYSE"],
        [("0002000005-35-000001", "2035-12-04", "10-K", "", "", None)],
    ),
    2000006: (
        "ZETA HOLDINGS CORP",
        [],
        [],
        [
            ("0002000006-31-000001", "2031-04-02", "10-K", "", "", None),
            ("0002000099-32-000001", "2032-05-10", "25-NSE", "", "", None),
            ("0002000006-32-000002", "2032-05-20", "15-12B", "", "", None),
        ],
    ),
}
COMPANY_TICKERS = {
    str(i): {"cik_str": cik, "ticker": ticker, "title": title}
    for i, (ticker, cik, title) in enumerate(
        [
            ("TSTA", 2000001, "Alpha Works Inc"),
            ("TSTB", 2000002, "Beta Holdings Inc"),
            ("TSTC", 2000003, "Gamma Platforms Inc"),
            ("TSTH", 2000005, "Theta Industries Inc"),
        ]
    )
}


def _csv(header, rows) -> bytes:
    lines = [",".join(header)] + [",".join(row) for row in rows]
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def _bar(day: str, close: str) -> list[str]:
    row = dict.fromkeys(DAY_COLUMNS, "")
    row |= {"date": day, "open": close, "high": close, "low": close, "close": close}
    row |= {"volume": "1000", "vwap": close, "transactions": "10"}
    return [row[c] for c in DAY_COLUMNS]


def write_identity_library(root, *, drop: tuple[str, ...] = ()):
    folder = root / "day_by_symbol"
    folder.mkdir(parents=True, exist_ok=True)
    symbols, files = [], []
    for symbol, entry in LIBRARY.items():
        if symbol in drop:
            continue
        history, name, kind, exchange, status, delisted, cik, file, rows = entry
        symbols.append([symbol, history, name, kind, exchange, status, delisted, cik, ""])
        content = _csv(DAY_COLUMNS, [_bar(d, c) for d, c in rows])
        (folder / file).write_bytes(content)
        files.append(
            {"name": file, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        )
    (root / "symbols.csv").write_bytes(_csv(SYMBOLS_COLUMNS, symbols))
    manifest = {"product": "synthetic", "files": files, "files_count": len(files)}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return root


@pytest.fixture
def trading_on(monkeypatch):
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))


def _factory(lib):
    def factory(cid, settings):
        if cid == VENDOR_CONNECTOR_ID:
            return VendorLifecycleConnector(local_root=str(lib))
        client = httpx.Client(transport=edgar_transport(None, FILERS, COMPANY_TICKERS))
        return EdgarFilingsConnector(user_agent=USER_AGENT, client=client, sleep=lambda s: None)

    return factory


def _build(tmp_path, *, drop=(), vendor_at=VENDOR_AT, edgar_at=EDGAR_AT) -> SecmasterService:
    lib = write_identity_library(tmp_path / "lib", drop=drop)
    clock = Clock(vendor_at)
    service = SecmasterService(
        LocalDatedDataStorage(tmp_path / "data"),
        settings=lambda cid: {},
        clock=clock,
        connector_factory=_factory(lib),
    )
    assert service.run_build({"vendor": {}}, by="owner")["status"] == "succeeded"
    clock.now = edgar_at
    built = service.run_build({"edgar": {"ciks": sorted(FILERS)}}, by="owner")
    assert built["status"] == "succeeded", built
    return service


@pytest.fixture
def built(tmp_path, trading_on):
    return _build(tmp_path)


def _file(report, symbol):
    found = [f for f in report["files"] if f["symbol"] == symbol]
    assert len(found) == 1, [f["symbol"] for f in report["files"]]
    return found[0]


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def _one(service, ticker, on):
    matches = service.resolve(ticker, on)["matches"]
    assert len(matches) == 1, matches
    return matches[0]


# -- the scan ----------------------------------------------------------------------------


def test_the_edges_index_records_long_gaps_and_rows_after_delisting(built):
    rows = {(r.entity, r.field): r for r in built.log(VENDOR_CONNECTOR_ID).rows()}
    gap = rows[("historicaldata.net:TSTA", "vendor.gap")]
    value = json.loads(gap.value)
    assert value["before"]["date"] == "2033-07-29" and value["after"]["date"] == "2041-02-04"
    assert value["weekdays"] == weekdays_between("2033-07-29", "2041-02-04") > GAP_SCAN_WEEKDAYS
    attrs = dict(gap.attributes)
    assert attrs["cite"].startswith("historicaldata.net:day_by_symbol/TSTA_day.csv#L")
    assert attrs["confidence"] == "high" and gap.known_at <= gap.recorded_at
    scan = json.loads(rows[("historicaldata.net:TSTA", "vendor.scan")].value)
    assert scan["gaps"] == 1 and scan["largest_gap"]["calendar_days"] > 2500
    late = json.loads(rows[("historicaldata.net:TSTE@delisted:2034-07-28", "vendor.scan")].value)
    assert late["after_delisting"]["first"]["date"] == "2034-07-31"
    assert late["after_delisting"]["last"]["date"] == "2035-11-30"
    clean = json.loads(rows[("historicaldata.net:TSTH", "vendor.scan")].value)
    assert clean["gaps"] == 0 and clean["after_delisting"] is None
    assert ("historicaldata.net:TSTH", "vendor.gap") not in rows


def test_weekday_proxy_counts_skipped_weekdays():
    assert weekdays_between("2024-01-05", "2024-01-08") == 0  # Friday to Monday
    assert weekdays_between("2024-01-01", "2024-01-03") == 1
    assert weekdays_between("2024-01-01", "2024-01-01") == 0


# -- the cases ---------------------------------------------------------------------------


def test_recycled_ticker_is_split_and_the_first_company_ends_on_its_own(built, tmp_path):
    early = _one(built, "TSTA", "2033-04-04")
    late = _one(built, "TSTA", "2041-03-01")
    assert early["security_id"] != late["security_id"]
    assert early["cik"] is None and early["name"] == ""  # the vendor's identity is the later one
    assert late["cik"] == "0002000001" and late["name"] == "Alpha Works Inc"
    assert early["listing"] == {"start": "2033-03-02", "end": "2033-07-29"}
    assert late["listing"] == {"start": "2041-02-04", "end": None}
    assert "identity_split" in early["flags"] and "identity_split" in late["flags"]
    assert built.resolve("TSTA", "2040-02-06")["matches"] == []  # nobody held it in the hole
    # The first company gets a terminal lifecycle priced at its own last row.
    events = built.security(early["security_id"])["events"]
    [delisting] = [e for e in events if e["kind"] == "delisting"]
    assert delisting["date"] == "2033-07-29" and delisting["needs_review"]
    assert delisting["details"]["last_trade_date"] == "2033-07-29"
    assert delisting["details"]["last_close"] == 90.0
    built.identity_check(by="owner")
    result = built.final_return(
        early["security_id"], policy_ref=DEFAULT_POLICY.ref, accept_assumed=True
    )
    assert result["final_return"] == DEFAULT_POLICY.unknown_return, result["notes"]
    # No price crosses the boundary: each piece reads only its own days of the shared file.
    archive = built.storage.log("trading.historicaldata.archive")
    archive.append(
        [
            NewObservation(
                "historicaldata.net:TSTA",
                "close",
                f"{day}T00:00:00Z",
                VENDOR_AT,
                "trading.historicaldata.archive",
                "0" * 64,
                value=close,
                dimension="1d",
            )
            for day, close in (("2033-04-04", 90.0), ("2041-03-01", 10.0))
        ],
        recorded_at=VENDOR_AT,
    )
    master = built.master()
    prices = HistoricalDataPrices(archive)
    first, second = master.get(early["security_id"]), master.get(late["security_id"])
    assert prices(first, "2033-04-04", None) == 90.0
    assert prices(first, "2041-03-01", None) is None
    assert prices(second, "2041-03-01", None) == 10.0
    assert prices(second, "2033-04-04", None) is None
    # Even a security that chained both pieces reads no pair across the split boundary.
    chained = dataclasses.replace(first, lifecycles=[*first.lifecycles, *second.lifecycles])
    assert prices(chained, "2033-04-04", None) == 90.0
    assert prices(chained, "2041-03-01", None) == 10.0
    assert prices.pair(chained, "2033-04-04", "2041-03-01", None) is None
    assert prices.pair(chained, "2041-03-01", "2041-03-01", None) == (10.0, 10.0)
    item = _file(built.vendor_defects(), "TSTA")
    assert item["action"] == "split" and "identity_split" in item["reasons"]
    split = next(f for f in item["findings"] if f["code"] == "identity_split")
    assert split["excluded_side"] == "before"
    assert split["gap"]["before"]["date"] == "2033-07-29"
    assert split["gap"]["after"]["date"] == "2041-02-04"
    assert [e["kind"] for e in split["gap"]["evidence"]] == ["edgar_first_filing_after_gap"]
    assert sorted(split["security_ids"]) == sorted([early["security_id"], late["security_id"]])
    assert "price_jump_across_gap" in item["reasons"]


def test_old_company_cik_keeps_the_rows_before_its_terminal_filing(built):
    early = _one(built, "TSTF", "2032-01-13")
    late = _one(built, "TSTF", "2040-03-12")
    assert early["cik"] == "0002000006" and late["cik"] is None
    assert early["listing"]["end"] == "2032-05-06" and early["status"] == "ended"
    item = _file(built.vendor_defects(), "TSTF")
    split = next(f for f in item["findings"] if f["code"] == "identity_split")
    assert split["excluded_side"] == "after"
    assert split["gap"]["evidence"][0]["kind"] == "edgar_terminal_before_gap"
    assert split["gap"]["evidence"][0]["terminal_form"] == "15-12B"


def test_etf_typed_common_stock_is_flagged_not_dropped(built):
    match = _one(built, "TSTB", "2039-11-08")
    assert "vendor_type_conflict" in match["flags"] and match["excluded"] is False
    members = {s["security_id"] for s in built.universe("2039-11-08")["securities"]}
    assert match["security_id"] in members
    item = _file(built.vendor_defects(), "TSTB")
    assert item["reasons"] == ["vendor_type_conflict"] and item["action"] == "needs_review"
    [finding] = item["findings"]
    assert finding["detail"] == "vendor_type_fund_but_edgar_operating_issuer"
    assert finding["edgar_name"] == "BETA HOLDINGS INC"
    rotn = _file(built.vendor_defects(), "TSTG")
    assert rotn["findings"][0]["detail"] == "vendor_type_cs_but_fund_evidence"


def test_etf_rows_heading_a_common_stock_are_split_by_evidence(built):
    head = _one(built, "TSTC", "2041-10-08")
    stock = _one(built, "TSTC", "2042-09-17")
    assert head["security_id"] != stock["security_id"]
    assert head["cik"] is None and stock["cik"] == "0002000003"
    assert stock["listing"]["start"] == "2042-08-12"
    item = _file(built.vendor_defects(), "TSTC")
    split = next(f for f in item["findings"] if f["code"] == "identity_split")
    [evidence] = split["gap"]["evidence"]
    assert evidence["kind"] == "other_lifecycle_claims_side"
    assert evidence["lifecycle"] == "historicaldata.net:TSTD" and "name" in evidence["differs_by"]
    assert item["action"] == "split"


def test_etf_rows_heading_a_common_stock_without_evidence_are_flagged(tmp_path, trading_on):
    service = _build(tmp_path, drop=("TSTD",))
    match = _one(service, "TSTC", "2041-10-08")
    assert _one(service, "TSTC", "2042-09-17")["security_id"] == match["security_id"]
    assert {"identity_gap", "price_jump_across_gap"} <= set(match["flags"])
    item = _file(service.vendor_defects(), "TSTC")
    gap = next(f for f in item["findings"] if f["code"] == "identity_gap")
    assert gap["detail"] == "no_identity_evidence" and gap["action"] == "needs_review"
    assert gap["gap"]["log_return"] == pytest.approx(2.302585, abs=1e-6)
    assert item["action"] == "needs_review"
    queue = service.review_queue()["items"]
    assert any(
        i["security_id"] == match["security_id"] and i["kind"] == "identity_gap" for i in queue
    )
    # A rule that excludes unresolved gaps removes the security from universe and resolve.
    actions = dict(IDENTITY_RULE.actions, identity_gap="excluded")
    strict = IdentityRule(version=2, actions=actions)
    master = service.master(identity_rule=strict)
    assert master.resolve("TSTC", "2042-09-17") == []
    assert match["security_id"] not in {s.security_id for s in master.universe("2042-09-17")}
    report = master.defect_report()
    assert _file(report, "TSTC")["action"] == "excluded"
    assert report["rule_digest"] == strict.digest != IDENTITY_RULE.digest


def test_rows_after_delisting_are_flagged(built):
    match = _one(built, "TSTE", "2034-05-02")
    assert {"rows_after_delisting", "edgar_span_conflict"} <= set(match["flags"])
    item = _file(built.vendor_defects(), "TSTE")
    after = next(f for f in item["findings"] if f["code"] == "rows_after_delisting")
    assert after["vendor_delisted_at"] == "2034-07-28"
    assert after["last_trade_date"] == "2035-11-30" and after["rows_after"] > 300
    conflict = next(f for f in item["findings"] if f["code"] == "edgar_span_conflict")
    assert conflict["detail"] == "priced_span_continues_after_terminal_filing"
    assert conflict["terminal_form"] == "25-NSE"
    assert item["action"] == "needs_review"


def test_a_clean_file_is_not_flagged(built):
    match = _one(built, "TSTH", "2036-07-08")
    assert match["flags"] == [] and match["cik"] == "0002000005"
    report = built.vendor_defects()
    assert "TSTH" not in {f["symbol"] for f in report["files"]}
    # A ticker change inside one security (TSTC -> TSTD in its history) is not a defect.
    assert "TSTD" not in {f["symbol"] for f in report["files"]}
    assert report["files_scanned"] == len(LIBRARY)
    assert report["files_flagged"] == len(LIBRARY) - 2  # TSTH and TSTD are clean


# -- the report and the rule --------------------------------------------------------------


def test_report_and_rule_digest_are_deterministic(built, tmp_path, trading_on):
    report = built.vendor_defects()
    assert report["experimental"] is True and report["experimental_note"] == EXPERIMENTAL_NOTE
    assert report["rule_ref"] == IDENTITY_RULE.ref
    assert report["rule_digest"] == IDENTITY_RULE.digest == digest(report["rule"])
    assert report["rule"]["gap_trading_days"] == GAP_SCAN_WEEKDAYS
    assert built.vendor_defects() == report
    assert (
        built.vendor_defects(rule_ref=IDENTITY_RULE.ref)["report_digest"]
        == (report["report_digest"])
    )
    # A second instance, built at other times, yields the same report.
    again = _build(
        tmp_path / "again", vendor_at="2043-03-17T09:00:00Z", edgar_at="2043-03-23T09:00:00Z"
    )
    assert again.vendor_defects()["report_digest"] == report["report_digest"]
    body = {k: v for k, v in report.items() if k not in ("report_digest", "experimental")}
    body.pop("experimental_note")
    assert digest(body) == report["report_digest"]
    assert report["by_action"] == {"split": 3, "excluded": 0, "needs_review": 3}
    # Dates, row counts and ids only: no price or vendor row content.
    priced = _keys(report) & {"close", "open", "high", "low", "vwap", "price", "last_close"}
    assert not priced, (priced, json.dumps(report)[:4000])
    with pytest.raises(SecmasterError, match="identity_rule_unknown"):
        built.vendor_defects(rule_ref="secmaster-vendor-identity-v1@" + "0" * 64)


def test_the_rule_validates_its_thresholds_and_actions():
    with pytest.raises(ValueError):
        IdentityRule(gap_trading_days=GAP_SCAN_WEEKDAYS - 1)  # below what the index records
    with pytest.raises(ValueError):
        IdentityRule(actions=dict(IDENTITY_RULE.actions, vendor_type_conflict="excluded"))
    with pytest.raises(ValueError):
        IdentityRule(actions=dict(IDENTITY_RULE.actions, identity_split="needs_review"))
    with pytest.raises(ValueError):
        IdentityRule(unknown_threshold=1)
    assert IdentityRule().digest == IDENTITY_RULE.digest  # content, not object identity
    assert IdentityRule(max_abs_log_jump=1.0).digest != IDENTITY_RULE.digest


def test_cli_prints_the_defect_report(tmp_path, monkeypatch, trading_on, capsys):
    from campaign_fixture import Env
    from tessera_trading_securitymaster import cli
    from tessera_trading_securitymaster import service as service_module

    from tessera_control.research_data_config import write_private

    env = Env(tmp_path)
    lib = write_identity_library(tmp_path / "lib")
    config = {
        "data_root": str(tmp_path / "data"),
        "connectors": {
            VENDOR_CONNECTOR_ID: {"settings": {"local_root": str(lib)}},
            EDGAR_CONNECTOR_ID: {"settings": {"user_agent": USER_AGENT}},
        },
    }
    write_private(env.state / "research-data.json", json.dumps(config))
    monkeypatch.setattr(service_module, "_default_factory", _factory(lib))
    monkeypatch.setattr(research_modules, "configure_modules", lambda **_: None)
    state = str(env.state)
    ciks = [arg for cik in sorted(FILERS) for arg in ("--edgar-cik", str(cik))]
    assert cli.main(["secmaster", "--state-dir", state, "build", "--vendor", *ciks]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"
    assert cli.main(["secmaster", "--state-dir", state, "defects"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["experimental"] is True and report["rule_ref"] == IDENTITY_RULE.ref
    assert {f["symbol"] for f in report["files"]} == {
        "TSTA",
        "TSTB",
        "TSTC",
        "TSTE",
        "TSTF",
        "TSTG",
    }
    bad = ["secmaster", "--state-dir", state, "defects", "--rule-ref", "nope@0"]
    assert cli.main(bad) == 2


# -- the stored report, resolutions and the return-path guard (change 2, part b) ---------


def _final(service, sid):
    return service.final_return(sid, policy_ref=DEFAULT_POLICY.ref, accept_assumed=True)


def test_vendor_data_without_an_identity_report_withholds_every_number(built):
    sid = _one(built, "TSTA", "2033-04-04")["security_id"]
    result = _final(built, sid)
    assert result["final_return"] is None and result["status"] == "needs_review"
    assert result["basis"] == "identity_check_missing"
    assert "identity_check_missing" in result["notes"]
    with pytest.raises(SecmasterError, match="identity_check_missing"):
        built.identity_exclusions()
    with pytest.raises(SecmasterError, match="identity_check_missing"):
        built.identity_resolve(by="owner", piece="x", decision="exclude", report_digest="0" * 64)


def test_a_flagged_unresolved_name_is_withheld_until_the_owner_resolves_it(built):
    checked = built.identity_check(by="owner")
    report = checked["report"]
    assert checked["report_digest"] == report["report_digest"]
    assert checked["rule_digest"] == IDENTITY_RULE.digest
    assert "close" not in json.dumps(report)
    rotn = _file(report, "TSTG")
    assert rotn["action"] == "needs_review"
    [piece] = rotn["pieces"]
    withheld = _final(built, piece["security_id"])
    assert withheld["final_return"] is None and withheld["basis"] == "identity_unresolved"
    assert "identity_unresolved" in withheld["notes"]
    # A split piece is cleared; an unflagged name is unchanged.
    early = _one(built, "TSTA", "2033-04-04")["security_id"]
    assert _final(built, early)["final_return"] == DEFAULT_POLICY.unknown_return

    # A resolution pinned to another report digest is refused.
    with pytest.raises(SecmasterError, match="identity_report_stale"):
        built.identity_resolve(
            by="owner", piece=piece["entity"], decision="same_security", report_digest="0" * 64
        )
    resolved = built.identity_resolve(
        by="owner",
        piece=piece["entity"],
        decision="same_security",
        report_digest=report["report_digest"],
        rationale="synthetic",
    )
    assert resolved["report_digest"] == report["report_digest"]
    released = _final(built, piece["security_id"])
    assert released["final_return"] is not None and "identity_unresolved" not in released["notes"]

    # A new report (here: a different as_of) makes that resolution stale again.
    built.identity_check(as_of="2099-01-01T00:00:00Z", by="owner")
    again = _final(built, piece["security_id"])
    assert again["final_return"] is None and again["basis"] == "identity_unresolved"
    assert built.identity_exclusions()["stale_resolutions"] == [
        {"piece": piece["entity"], "report_digest": report["report_digest"]}
    ]


def test_exclusions_list_what_the_private_pipeline_must_drop_or_keep_apart(built):
    report = built.identity_check(by="owner")["report"]
    rotn = _file(report, "TSTG")["pieces"][0]["entity"]
    built.identity_resolve(
        by="owner", piece=rotn, decision="exclude", report_digest=report["report_digest"]
    )
    out = exclusions(report, _resolutions(built))
    served = built.identity_exclusions()
    assert served["experimental"] is True
    assert out == {k: v for k, v in served.items() if not k.startswith("experimental")}
    assert out["report_digest"] == report["report_digest"]
    assert out["rule_digest"] == IDENTITY_RULE.digest
    dropped = {row["piece"]: row["code"] for row in out["drop"]}
    assert dropped[rotn] == "identity_excluded"
    late = _file(report, "TSTE")["pieces"][0]["entity"]
    assert dropped[late] == "identity_unresolved"
    segments = {row["piece"] for row in out["segments"]}
    assert {p["entity"] for p in _file(report, "TSTA")["pieces"]} <= segments
    assert not segments & set(dropped)
    sid = _file(report, "TSTG")["pieces"][0]["security_id"]
    assert _final(built, sid)["basis"] == "identity_excluded"


def _resolutions(service):
    from tessera_trading_securitymaster.identity_feed import read_resolutions

    return read_resolutions(service._identity_root())
