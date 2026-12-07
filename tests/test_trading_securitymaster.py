"""Trading security master: builders, resolver, final-return policy, gating (synthetic only).

No network: EDGAR is ``httpx.MockTransport`` (secmaster_fixture.py); the vendor library is
written to tmp_path in the HistoricalData.net layout. Every name and number is invented.
"""

from __future__ import annotations

import json
import tomllib

import httpx
import pytest
from secmaster_fixture import (
    EDGAR_AT,
    FILERS,
    LIFECYCLES,
    ROOT,
    USER_AGENT,
    VENDOR_AT,
    Clock,
    dense_rows,
    edgar_transport,
    write_library,
)
from tessera_trading_securitymaster import (
    CONSERVATIVE_POLICY,
    DEFAULT_POLICY,
    EDGAR_CONNECTOR_ID,
    VENDOR_CONNECTOR_ID,
    EdgarFilingsConnector,
    FinalReturnPolicy,
    ScopeError,
    SecmasterError,
    SecmasterService,
    VendorLifecycleConnector,
    parse_terms,
    security_id,
)

from tessera_control import research_modules
from tessera_control.connector_kit import ConnectorError
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.dated_rows import NewObservation

PKG = ROOT / "packages" / "tessera-trading-securitymaster"


@pytest.fixture
def trading_on(monkeypatch):
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))


@pytest.fixture
def trading_off(monkeypatch):
    monkeypatch.setattr(research_modules, "module_ids", lambda: ())


def _service(tmp_path, clock, seen=None, **library):
    lib = write_library(tmp_path / "lib", **library)
    storage = LocalDatedDataStorage(tmp_path / "data")

    def factory(cid, settings):
        if cid == VENDOR_CONNECTOR_ID:
            return VendorLifecycleConnector(local_root=str(lib))
        client = httpx.Client(transport=edgar_transport(seen))
        return EdgarFilingsConnector(user_agent=USER_AGENT, client=client, sleep=lambda s: None)

    return SecmasterService(
        storage, settings=lambda cid: {}, clock=clock, connector_factory=factory
    )


def _acquirer_close(service):
    """The acquirer's raw close on the deal date, as the historicaldata archive stores it."""
    log = service.storage.log("trading.historicaldata.archive")
    log.append(
        [
            NewObservation(
                "historicaldata.net:ACQR",
                "close",
                "2016-03-31T00:00:00Z",
                "2016-04-01T00:00:00Z",
                "trading.historicaldata.archive",
                "0" * 64,
                value=44.0,
                dimension="1d",
            )
        ],
        recorded_at=VENDOR_AT,
    )


@pytest.fixture
def built(tmp_path, trading_on):
    clock = Clock(VENDOR_AT)
    seen: list[str] = []
    service = _service(tmp_path, clock, seen)
    first = service.run_build({"vendor": {}}, by="owner")
    assert first["status"] == "succeeded", first
    clock.now = EDGAR_AT
    second = service.run_build({"edgar": {"ciks": sorted(FILERS), "documents": True}}, by="owner")
    assert second["status"] == "succeeded", second
    _acquirer_close(service)
    # The return path withholds every number until the vendor identity check has run.
    service.identity_check(by="owner")
    service.seen = seen
    return service, clock


def _by_symbol(service, symbol, on, as_of=None):
    matches = service.resolve(symbol, on, as_of)["matches"]
    assert len(matches) == 1, matches
    return matches[0]["security_id"]


def _events(service, sid, kind, as_of=None):
    return [e for e in service.security(sid, as_of)["events"] if e["kind"] == kind]


# -- builders --------------------------------------------------------------------------


def test_vendor_index_cites_files_and_lines_and_verifies_the_manifest(tmp_path, trading_on):
    lib = write_library(tmp_path / "lib")
    (lib / "day_by_symbol" / "ACQR_day.csv").write_bytes(b"date,close\r\n2020-01-02,1\r\n")
    service = SecmasterService(
        LocalDatedDataStorage(tmp_path / "d"),
        settings=lambda c: {},
        clock=Clock(VENDOR_AT),
        connector_factory=lambda c, s: VendorLifecycleConnector(local_root=str(lib)),
    )
    report = service.run_build({"vendor": {}}, by="owner")["reports"][VENDOR_CONNECTOR_ID]
    assert report["status"] == "halted" and "manifest" in report["error"]
    assert len(service.log(VENDOR_CONNECTOR_ID)) == 0


def test_every_base_fact_carries_known_at_a_cite_and_a_confidence(built):
    service, _ = built
    for cid in (VENDOR_CONNECTOR_ID, EDGAR_CONNECTOR_ID):
        for row in service.log(cid).rows():
            attrs = dict(row.attributes)
            assert row.known_at <= row.recorded_at
            assert attrs.get("cite") and attrs.get("confidence"), row
    last = next(
        r
        for r in service.log(VENDOR_CONNECTOR_ID).rows()
        if r.field == "vendor.last_trade" and r.entity.endswith("CASHT@delisted:2015-06-30")
    )
    edges = next(lc[-1] for lc in LIFECYCLES if lc[-2] == "CASHT_day_delisted_2015-06-30.csv")
    line = len(dense_rows(edges)) + 1  # the header is line 1
    assert dict(last.attributes)["cite"] == (
        f"historicaldata.net:day_by_symbol/CASHT_day_delisted_2015-06-30.csv#L{line}"
    )
    filing = next(
        r
        for r in service.log(EDGAR_CONNECTOR_ID).rows()
        if r.field == "edgar.filing" and r.dimension == "0001000001-15-000010"
    )
    assert dict(filing.attributes)["cite"] == "sec:0001000001-15-000010:8-K"
    assert filing.known_at == "2015-07-01T04:00:00Z"  # next New York midnight


def test_edgar_fetch_is_polite_and_only_reads_explaining_documents(built):
    service, _ = built
    documents = [u for u in service.seen if "/Archives/" in u]
    assert len(documents) == 5 and all(u.endswith(".htm") for u in documents)
    assert any(u.endswith("/files/company_tickers.json") for u in service.seen)


def test_edgar_refuses_a_user_agent_without_contact():
    with pytest.raises(ConnectorError, match="User-Agent"):
        EdgarFilingsConnector(user_agent="no contact")


def test_terms_parser_reads_clear_text_and_flags_anything_else():
    cash = parse_terms("Each share was converted into the right to receive $54.00 in cash.")
    assert (cash.consideration, cash.cash_per_share, cash.needs_review) == ("cash", 54.0, False)
    mixed = parse_terms(
        "Each share was converted into the right to receive $10.00 in cash and 0.25 shares of "
        "Buyer common stock."
    )
    assert (mixed.consideration, mixed.cash_per_share, mixed.exchange_ratio) == (
        "mixed",
        10.0,
        0.25,
    )
    election = parse_terms("Holders may elect to receive $20.00 in cash per share or stock.")
    assert election.needs_review and "election_or_proration" in election.notes
    two = parse_terms("The right to receive $20.00 in cash. Later, $21.00 per share in cash.")
    assert two.cash_per_share is None and two.needs_review
    nothing = parse_terms("The company filed a Form 25.")
    assert nothing.consideration == "unknown" and nothing.needs_review


# -- the cases --------------------------------------------------------------------------


def test_cash_merger(built):
    service, _ = built
    sid = _by_symbol(service, "CASHT", "2010-01-04")
    [delisting] = _events(service, sid, "delisting")
    assert delisting["details"]["reason"] == "acquired" and delisting["confidence"] == "high"
    [merger] = _events(service, sid, "merger")
    assert merger["details"]["consideration"] == "cash"
    assert merger["details"]["cash_per_share"] == 54.0 and not merger["needs_review"]
    result = _final(service, sid)
    assert result["basis"] == "deal_cash" and result["final_return"] == pytest.approx(0.08)
    assert "sec:0001000001-15-000010:8-K" in result["cites"]


def test_stock_merger_converts_into_the_acquirer(built):
    service, _ = built
    sid = _by_symbol(service, "STKT", "2010-01-04")
    acquirer = _by_symbol(service, "ACQR", "2016-03-31")
    [merger] = _events(service, sid, "merger")
    assert merger["details"]["exchange_ratio"] == 0.5
    assert merger["details"]["acquirer_security"] == acquirer
    result = _final(service, sid)
    assert result["basis"] == "deal_stock" and result["acquirer_close"] == 44.0
    assert result["final_return"] == pytest.approx(0.5 * 44.0 / 20.0 - 1.0)


def test_stock_merger_without_an_acquirer_price_is_flagged_not_guessed(built):
    service, _ = built
    service.storage.log("trading.historicaldata.archive").path.unlink()
    sid = _by_symbol(service, "STKT", "2010-01-04")
    result = _final(service, sid)
    assert result["final_return"] is None and result["status"] == "needs_review"


def test_ticker_change(built):
    service, _ = built
    old = _by_symbol(service, "OLDN", "2010-01-04")
    assert _by_symbol(service, "NEWN", "2013-01-02") == old
    assert service.resolve("NEWN", "2010-01-04")["matches"] == []
    detail = service.security(old)
    assert [(t["symbol"], t["start"], t["end"]) for t in detail["tickers"]] == [
        ("OLDN", "2004-01-02", "2012-05-31"),
        ("NEWN", "2012-06-01", None),
    ]
    [change] = _events(service, old, "ticker_change")
    assert change["details"] == {"from": "OLDN", "to": "NEWN"} and change["date"] == "2012-06-01"
    assert detail["cik"] == "0001000004"  # linked through company_tickers (active)


def _final(service, sid, policy_ref=DEFAULT_POLICY.ref, accept_assumed=True, **kwargs):
    """The plan-pinned policy is explicit; most tests here read the value an assumption gives."""
    return service.final_return(sid, policy_ref=policy_ref, accept_assumed=accept_assumed, **kwargs)


def test_final_return_needs_the_plans_pinned_policy_and_withholds_assumed_values(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    with pytest.raises(SecmasterError, match="policy_ref_required"):
        service.final_return(sid)
    with pytest.raises(SecmasterError, match="policy_ref_required"):
        service.final_return(sid, accept_assumed=True)
    withheld = service.final_return(sid, policy_ref=DEFAULT_POLICY.ref)
    assert withheld["final_return"] is None and withheld["status"] == "needs_review"
    assert withheld["needs_review"] is True and withheld["withheld_assumed_return"] == -0.30
    assert "assumed_value_withheld" in withheld["notes"]
    accepted = service.final_return(sid, policy_ref=DEFAULT_POLICY.ref, accept_assumed=True)
    assert accepted["final_return"] == -0.30 and accepted["status"] == "assumed"


def test_a_policy_cannot_switch_off_the_high_confidence_terms_rule():
    with pytest.raises(ValueError):
        FinalReturnPolicy(require_high_confidence_terms=False)
    assert FinalReturnPolicy().require_high_confidence_terms is True


def test_bankruptcy_delisting_uses_the_policy_return(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    [delisting] = _events(service, sid, "delisting")
    assert delisting["details"]["reason"] == "bankruptcy_or_for_cause"
    assert delisting["confidence"] == "high"
    assert _events(service, sid, "bankruptcy")
    result = _final(service, sid)
    assert result["basis"] == "assumed_performance" and result["final_return"] == -0.30
    assert result["policy_ref"] == DEFAULT_POLICY.ref
    conservative = _final(service, sid, policy_ref=CONSERVATIVE_POLICY.ref)
    assert conservative["final_return"] == -1.0


def test_spinoff_parent_and_child(built):
    service, _ = built
    parent = _by_symbol(service, "PARNT", "2019-01-02")
    child = _by_symbol(service, "SPNC", "2019-01-02")
    [spin] = _events(service, parent, "spinoff")
    assert spin["details"]["role"] == "parent"
    assert spin["details"]["distribution_ratio"] == pytest.approx(1 / 3)
    assert not spin["needs_review"]
    assert service.security(parent)["status"] == "listed"  # a spin-off is not an ending
    [registration] = _events(service, child, "spinoff")
    assert registration["details"]["role"] == "child" and registration["needs_review"]


def test_unknown_reason_is_flagged_and_listed_as_unmatched(built):
    service, _ = built
    sid = _by_symbol(service, "UNKN", "2010-01-04")
    [delisting] = _events(service, sid, "delisting")
    assert delisting["details"]["reason"] == "unknown" and delisting["needs_review"]
    audit = service.audit()
    assert {u["security_id"] for u in audit["unmatched"]} == {sid}
    result = _final(service, sid)
    assert result["basis"] == "assumed_unknown" and result["final_return"] == -0.30
    assert result["needs_review"]


def test_recycled_ticker_resolves_to_the_holder_on_the_date(built):
    service, _ = built
    alpha = _by_symbol(service, "ABC", "2007-01-02")
    biotech = _by_symbol(service, "ABC", "2015-01-02")
    assert alpha != biotech
    assert alpha == security_id("ABC:2004-03-01") and biotech == security_id("ABC:2014-02-03")
    assert service.resolve("ABC", "2010-01-04")["matches"] == []
    [delisting] = _events(service, alpha, "delisting")
    assert delisting["details"]["reason"] == "voluntary"  # issuer's own Form 25
    assert service.security(alpha)["cik"] == "0001000008"
    assert service.security(biotech)["cik"] == "0001000009"


def test_universe_includes_names_that_later_died(built):
    service, _ = built
    universe = service.universe("2010-01-04")
    tickers = sorted(s["ticker"] for s in universe["securities"])
    assert tickers == ["ACQR", "CASHT", "OLDN", "PARNT", "STKT", "UNKN"]
    assert sorted(s["ticker"] for s in service.universe("2008-01-02")["securities"]) == [
        "ABC",
        "ACQR",
        "BKRP",
        "CASHT",
        "OLDN",
        "PARNT",
        "STKT",
        "UNKN",
    ]


# -- point in time ------------------------------------------------------------------------


def test_known_at_leak_check_never_uses_later_information(built):
    service, clock = built
    sid = _by_symbol(service, "RCNT", "2025-01-02")
    before = _final(service, sid, as_of="2026-11-21T12:00:00Z")
    assert before["reason"] == "unknown" and before["basis"] == "assumed_unknown"
    assert before["inputs_known_at"] <= "2026-11-21T12:00:00Z"
    after = _final(service, sid, as_of="2026-11-22T05:00:00Z")
    assert after["reason"] == "acquired" and after["final_return"] == pytest.approx(0.2)
    # Before the vendor download, the security is not knowable at all.
    with pytest.raises(SecmasterError, match="security_unknown"):
        _final(service, sid, as_of="2026-11-20T22:59:59Z")
    # An owner decision recorded later never changes an earlier answer.
    unknown = _by_symbol(service, "UNKN", "2010-01-04")
    [delisting] = _events(service, unknown, "delisting")
    clock.now = "2026-11-26T15:00:00Z"
    service.resolve_item(
        by="owner",
        item_id=delisting["item_id"],
        values={"reason": "bankruptcy_or_for_cause", "final_price": 0.1},
        rationale="synthetic",
    )
    earlier = _final(service, unknown, as_of="2026-11-26T14:59:59Z")
    assert earlier["basis"] == "assumed_unknown"
    later = _final(service, unknown)
    assert later["basis"] == "owner_final_price"
    assert later["final_return"] == pytest.approx(0.1 / 2.0 - 1.0)
    assert later["inputs_known_at"] == "2026-11-26T15:00:00Z"
    for item in service.review_queue()["items"]:
        assert item["item_id"] != delisting["item_id"]


def test_every_answer_is_a_pure_function_of_rows_known_at_as_of(built):
    service, _ = built
    cut = "2026-11-21T12:00:00Z"
    master = service.master(cut)
    for security in master.securities.values():
        assert security.known_at <= cut
        for event in security.events:
            assert event.known_at <= cut, event


# -- the policy ---------------------------------------------------------------------------


def test_policy_digest_is_pinned():
    assert DEFAULT_POLICY.ref == (
        "textbook-default@1d304c7d3cdd612f4849d7f4d780fc161ab2937d71aeb4ec04bcf874f8e0a36b"
    )
    assert DEFAULT_POLICY.performance_return == -0.30
    changed = FinalReturnPolicy(performance_return=-0.55)
    assert changed.policy_id == DEFAULT_POLICY.policy_id and changed.digest != DEFAULT_POLICY.digest


def test_a_ref_whose_digest_does_not_match_is_refused(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    with pytest.raises(SecmasterError, match="policy_digest_mismatch"):
        service.final_return(sid, policy_ref="textbook-default@" + "0" * 64)
    with pytest.raises(SecmasterError, match="policy_unknown"):
        service.final_return(sid, policy_ref="nobody@" + "0" * 64)


def test_owner_approves_a_policy_and_it_becomes_current(built):
    service, clock = built
    proposal = service.propose(
        "policy",
        {"policy": {"policy_id": "nasdaq-split", "nasdaq_performance_return": -0.55}},
        by="agent",
    )
    clock.now = "2026-11-26T10:00:00Z"
    approved = service.approve_policy(by="owner", proposal=(proposal["id"], proposal["digest"]))
    assert service.policies()["current_ref"] == approved["policy_ref"]
    sid = _by_symbol(service, "BKRP", "2008-01-02")  # a Nasdaq name
    assert _final(service, sid, policy_ref=approved["policy_ref"])["final_return"] == -0.55
    assert _final(service, sid, as_of="2026-11-26T09:00:00Z")["final_return"] == -0.30
    # Approving a policy does not make it the silent default: the plan names it.
    with pytest.raises(SecmasterError, match="policy_ref_required"):
        service.final_return(sid)
    with pytest.raises(SecmasterError, match="proposal_not_pending"):
        service.approve_policy(by="owner", proposal=(proposal["id"], proposal["digest"]))


# -- review, proposals, materialized master -----------------------------------------------


def test_agent_proposals_need_the_exact_digest_and_the_owner(built):
    service, _ = built
    queue = service.review_queue()["items"]
    stock_child = next(i for i in queue if i["kind"] == "spinoff")
    proposal = service.propose(
        "resolution",
        {"item_id": stock_child["item_id"], "values": {"distribution_ratio": 0.3333}},
        by="agent",
        idempotency_key="k1",
    )
    again = service.propose(
        "resolution",
        {"item_id": stock_child["item_id"], "values": {"distribution_ratio": 0.3333}},
        by="agent",
        idempotency_key="k1",
    )
    assert again["id"] == proposal["id"]
    with pytest.raises(SecmasterError, match="idempotency_key_reused"):
        service.propose(
            "resolution",
            {"item_id": stock_child["item_id"], "values": {"distribution_ratio": 0.5}},
            by="agent",
            idempotency_key="k1",
        )
    with pytest.raises(SecmasterError, match="proposal_digest_stale"):
        service.resolve_item(by="owner", proposal=(proposal["id"], "0" * 64))
    with pytest.raises(SecmasterError, match="proposal_invalid"):
        service.propose("resolution", {"item_id": "x", "values": {"price": 1}}, by="agent")
    service.resolve_item(by="owner", proposal=(proposal["id"], proposal["digest"]))
    assert service.proposal(proposal["id"])["status"] == "approved"
    assert stock_child["item_id"] not in {i["item_id"] for i in service.review_queue()["items"]}


def test_materialized_master_matches_the_live_resolver(built):
    service, _ = built
    log = service.log("trading.secmaster.master")
    rows = [v.row for v in log.as_of("2999-01-01T00:00:00Z")]
    anchors = {r.entity.removeprefix("secmaster:") for r in rows if r.field == "security.anchor"}
    assert anchors == set(service.master().securities)
    events = {(r.entity, r.field, r.dimension) for r in rows if r.field.startswith("event.")}
    live = {
        (f"secmaster:{s.security_id}", f"event.{e.kind}", e.item_id)
        for s in service.master().securities.values()
        for e in s.events
    }
    assert events == live
    assert log.knowable_through() <= EDGAR_AT


def test_coverage_audit_report(built):
    service, _ = built
    audit = service.audit()
    assert audit["delistings"] == 6 and audit["delistings_classified"] == 5
    assert audit["delistings_classified_share"] == pytest.approx(5 / 6)
    assert audit["mergers"] == 3 and audit["mergers_with_terms"] == 3
    assert audit["reasons"]["acquired"] == 3 and audit["reasons"]["unknown"] == 1
    assert audit["by_year"]["2015"] == {"delistings": 1, "acquired": 1}
    assert audit["needs_review"] == len(service.review_queue()["items"]) >= 2


def test_a_relisted_lifecycle_is_not_counted_twice(tmp_path, trading_on):
    clock = Clock(VENDOR_AT)
    service = _service(tmp_path, clock, drop=("RCNT_day_delisted_2026-11-18.csv",))
    service.run_build({"vendor": {}}, by="owner")
    # The vendor later re-files a listed lifecycle as delisted: a new lifecycle entity.
    lib = tmp_path / "lib"
    symbols = (
        (lib / "symbols.csv")
        .read_text()
        .replace(
            "PARNT,PARNT:2004-01-02,Parent Group,CS,NYSE,active,,",
            "PARNT,PARNT:2004-01-02,Parent Group,CS,NYSE,delisted,2026-11-24,",
        )
    )
    (lib / "symbols.csv").write_text(symbols)
    folder = lib / "day_by_symbol"
    (folder / "PARNT_day.csv").rename(folder / "PARNT_day_delisted_2026-11-24.csv")
    manifest = json.loads((folder / "manifest.json").read_text())
    for item in manifest["files"]:
        if item["name"] == "PARNT_day.csv":
            item["name"] = "PARNT_day_delisted_2026-11-24.csv"
    (folder / "manifest.json").write_text(json.dumps(manifest))
    clock.now = "2026-11-25T01:00:00Z"
    assert service.run_build({"vendor": {}}, by="owner")["status"] == "succeeded"
    parents = service.resolve("PARNT", "2020-01-02")["matches"]
    assert len(parents) == 1 and parents[0]["listing"]["end"] == "2026-11-24"
    assert parents[0]["security_id"] == security_id("PARNT:2004-01-02")  # id is stable
    before = service.resolve("PARNT", "2020-01-02", as_of="2026-11-24T00:00:00Z")["matches"]
    assert len(before) == 1 and before[0]["listing"]["end"] is None


# -- trading-module gating ----------------------------------------------------------------


def test_everything_refuses_outside_the_trading_scope(tmp_path, trading_off):
    with pytest.raises(ScopeError, match="trading platform scope"):
        SecmasterService(LocalDatedDataStorage(tmp_path))
    with pytest.raises(ConnectorError, match="trading platform scope"):
        VendorLifecycleConnector.from_operator({"local_root": str(tmp_path)}, {})
    with pytest.raises(ConnectorError, match="trading platform scope"):
        EdgarFilingsConnector.from_operator({"user_agent": USER_AGENT}, {})
    from tessera_trading_historicaldata import discover_trading_connectors
    from tessera_trading_securitymaster.mcp_tools import register_secmaster_tools

    assert discover_trading_connectors() == ()
    assert register_secmaster_tools(object(), object()) == []


def test_package_registers_only_trading_groups():
    meta = tomllib.loads((PKG / "pyproject.toml").read_text())
    groups = set(meta["project"]["entry-points"])
    assert groups == {
        "tessera.trading.connectors",
        "tessera.trading.routers",
        "tessera.trading.mcp_tools",
        "tessera.trading.cli",
    }
    assert VendorLifecycleConnector.module_scope == EdgarFilingsConnector.module_scope == "trading"
    assert VendorLifecycleConnector.data_class == "private_derived"


def test_core_never_imports_or_names_the_security_master():
    offenders = []
    for base in (ROOT / "src", ROOT / "packages" / "tessera-trading" / "src"):
        for path in base.rglob("*.py"):
            text = path.read_text(encoding="utf-8").lower()
            if "securitymaster" in text or "secmaster" in text:
                offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_no_vendor_data_ships_in_the_package():
    files = [p for p in PKG.rglob("*") if p.is_file()]
    assert not [p for p in files if p.suffix in (".csv", ".zip", ".parquet")]


# -- change 4, D-1..D-3, D-6: the plan's pin, resolved from owner-approved policies only -------

EXAMPLE_POLICY = FinalReturnPolicy(
    policy_id="example-policy",
    description="Synthetic policy with round fake numbers.",
    performance_return=-0.5,
    voluntary_return=-0.5,
    unknown_return=-0.5,
)


def _pin(policy_digest, accept_assumed=False):
    return {"policy_digest": policy_digest, "accept_assumed": accept_assumed}


def _bound(service, pin):
    """The same storage, seen by a service whose Trading module has a locked plan."""
    return SecmasterService(service.storage, plan_pin=lambda: pin)


def test_a_pin_resolves_only_an_owner_approved_policy_by_digest(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    # Built-ins are not a pool for the plan path: the conservative built-in is unapproved.
    with pytest.raises(SecmasterError, match="policy_unpinned"):
        service.final_return_pinned(sid, None, _pin(CONSERVATIVE_POLICY.digest))
    with pytest.raises(SecmasterError, match="policy_unpinned"):
        service.final_return_pinned(sid, None, _pin(EXAMPLE_POLICY.digest))
    service.approve_policy(by="owner", content=EXAMPLE_POLICY.content())
    result = service.final_return_pinned(sid, None, _pin(EXAMPLE_POLICY.digest, True))
    assert result["final_return"] == -0.5 and result["status"] == "assumed"
    assert result["policy_digest"] == EXAMPLE_POLICY.digest
    assert result["experimental"] is True


def test_a_pin_of_the_resolver_default_is_refused_even_when_an_owner_approved_it(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    service.approve_policy(by="owner", content=DEFAULT_POLICY.content())
    with pytest.raises(SecmasterError, match="policy_is_resolver_default"):
        service.final_return_pinned(sid, None, _pin(DEFAULT_POLICY.digest, True))


def test_accept_assumed_comes_from_the_pin_only(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    service.approve_policy(by="owner", content=EXAMPLE_POLICY.content())
    withheld = service.final_return_pinned(sid, None, _pin(EXAMPLE_POLICY.digest, False))
    assert withheld["final_return"] is None and withheld["status"] == "needs_review"
    bound = _bound(service, _pin(EXAMPLE_POLICY.digest, False))
    with pytest.raises(SecmasterError, match="accept_assumed_not_planned"):
        bound.final_return(sid, accept_assumed=True)
    assert bound.final_return(sid)["final_return"] is None
    accepting = _bound(service, _pin(EXAMPLE_POLICY.digest, True))
    assert accepting.final_return(sid)["final_return"] == -0.5


def test_stored_policy_content_that_no_longer_matches_its_digest_is_refused(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    service.approve_policy(by="owner", content=EXAMPLE_POLICY.content())
    tampered = EXAMPLE_POLICY.content() | {"performance_return": -0.1}
    service.storage.log("trading.secmaster.review").append(
        [
            NewObservation(
                "secmaster:policy",
                "policy.approved",
                "2030-01-01T00:00:00Z",
                "2030-01-01T00:00:00Z",
                "trading.secmaster.review",
                "0" * 64,
                value=json.dumps(tampered, sort_keys=True, separators=(",", ":")),
                dimension=EXAMPLE_POLICY.digest,
            )
        ],
        recorded_at="2030-01-01T00:00:00Z",
    )
    with pytest.raises(SecmasterError, match="policy_digest_mismatch"):
        service.final_return_pinned(sid, None, _pin(EXAMPLE_POLICY.digest, True))


def test_a_locked_plan_decides_the_policy_and_a_differing_request_is_refused(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    service.approve_policy(by="owner", content=EXAMPLE_POLICY.content())
    bound = _bound(service, _pin(EXAMPLE_POLICY.digest, True))
    with pytest.raises(SecmasterError, match="policy_digest_mismatch"):
        bound.final_return(sid, policy_ref=DEFAULT_POLICY.ref)
    with pytest.raises(SecmasterError, match="policy_digest_mismatch"):
        bound.final_return(sid, plan_pin_digest=CONSERVATIVE_POLICY.digest)
    result = bound.final_return(sid, policy_ref=EXAMPLE_POLICY.ref, accept_assumed=True)
    assert result["plan_bound"] is True and result["policy_digest"] == EXAMPLE_POLICY.digest
    assert result["final_return"] == -0.5
    # A locked plan pinning an unapproved or default policy refuses; no fallback.
    with pytest.raises(SecmasterError, match="policy_unpinned"):
        _bound(service, _pin(CONSERVATIVE_POLICY.digest)).final_return(sid)
    with pytest.raises(SecmasterError, match="policy_is_resolver_default"):
        _bound(service, _pin(DEFAULT_POLICY.digest)).final_return(sid)


def test_without_a_locked_plan_final_return_is_diagnostic_and_experimental(built):
    service, _ = built
    sid = _by_symbol(service, "BKRP", "2008-01-02")
    result = service.final_return(sid, policy_ref=DEFAULT_POLICY.ref, accept_assumed=True)
    assert result["plan_bound"] is False and result["diagnostic_only"] is True
    assert result["experimental"] is True and result["policy_digest"] == DEFAULT_POLICY.digest
    service.approve_policy(by="owner", content=EXAMPLE_POLICY.content())
    pinned = service.final_return(sid, plan_pin_digest=EXAMPLE_POLICY.digest)
    assert pinned["diagnostic_only"] is True and pinned["final_return"] is None
    with pytest.raises(SecmasterError, match="policy_is_resolver_default"):
        service.final_return(sid, plan_pin_digest=DEFAULT_POLICY.digest)


def test_no_control_database_means_no_locked_plan(tmp_path):
    from tessera_trading_securitymaster.service import locked_plan_pin

    assert locked_plan_pin(tmp_path / "absent.sqlite3") is None
