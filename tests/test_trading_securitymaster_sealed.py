"""Sealed windows bind the security-master reads (ADR 0345 follow-up), for every principal.

A locked Trading plan names the vendor connector in ``sealed_holdout.connectors``; the reads
open connector logs directly, so the plugin enforces the seal itself. Synthetic data only.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from secmaster_fixture import FILERS
from tessera_trading_securitymaster import DEFAULT_POLICY
from tessera_trading_securitymaster import service as service_module
from tessera_trading_securitymaster._scope import security_id
from tessera_trading_securitymaster.api import PREFIX
from tessera_trading_securitymaster.identity_feed import IdentityGuard
from tessera_trading_securitymaster.master import (
    Cited,
    Filer,
    Filing,
    Lifecycle,
    SecurityMaster,
)
from tessera_trading_securitymaster.returns import final_return
from test_trading_securitymaster_api import (  # noqa: F401 (trading is a fixture)
    _agent,
    _post,
    _world,
    trading,
)
from trading_package import insert_locked_trading_plan, install_trading
from trading_package import trading as trading_module

from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.sealed_windows import read_ceiling
from tessera_control.store import Conflict, _connect

SEALED_FROM = "2015-01-01"
WINDOW = {"start": SEALED_FROM, "end": "2015-12-31"}
VENDOR = "trading.secmaster.vendor"
CASHT = "sm_dfb35eca77ce73fb"  # delisted 2015-06-30, inside the window
STKT = "sm_d02a98ef5623bf53"  # delisted 2016-03-31, after it
ACQR = "sm_0598301c6b05eceb"  # still listed
UNKN = "sm_b9741990e7d66357"  # delisted 2011-09-30, before it
SPNC = "sm_2faffdb0ef54bb82"  # first listed 2018-07-02, after it
FINAL = {"policy_ref": DEFAULT_POLICY.ref, "accept_assumed": "true"}


@pytest.fixture
def world(tmp_path, monkeypatch, trading):  # noqa: F811
    install_trading(monkeypatch)
    env, client, owner = _world(tmp_path, monkeypatch)
    body = {"vendor": {}, "edgar": {"ciks": sorted(FILERS), "documents": True}}
    row = _post(client, "/builds", body, owner, "b1").json()
    ran = _post(client, f"/builds/{row['id']}/run", {"expected_digest": row["digest"]}, owner, "r1")
    assert ran.json()["status"] == "succeeded", ran.text
    service_module.SecmasterService(
        LocalDatedDataStorage(tmp_path / "data"), settings=lambda cid: {}
    ).identity_check(by="owner")
    reader = _agent(env, ["data:read"], "reader")
    return env, client, {"owner": owner, "reader": reader}


def _seal(env, connectors=(VENDOR,), window=None):
    example = trading_module().example_experiment()["sealed_holdout"]
    holdout = {**example, **(window or WINDOW), "connectors": list(connectors)}
    return insert_locked_trading_plan(env.state / "tessera.sqlite3", sealed_holdout=holdout)


def _get(client, path, headers, **params):
    return client.get(PREFIX + path, headers=headers, params=params)


def _dated_reads(client, headers, on):
    yield _get(client, "/universe", headers, on=on)
    yield _get(client, "/resolve", headers, ticker="ACQR", on=on)


@pytest.mark.parametrize("who", ["owner", "reader"])
@pytest.mark.parametrize("on", [SEALED_FROM, "2015-06-30", "2015-12-31", "2016-01-04"])
def test_a_read_dated_in_or_after_the_window_is_refused_for_every_principal(world, who, on):
    env, client, headers = world
    assert [r.status_code for r in _dated_reads(client, headers[who], on)] == [200, 200]
    _seal(env)
    for response in _dated_reads(client, headers[who], on):
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "sealed_window_refused"
        assert "rexp_" not in response.text  # never the plan


@pytest.mark.parametrize("who", ["owner", "reader"])
def test_a_read_dated_before_the_window_is_served_clamped(world, who):
    env, client, headers = world
    before = _get(client, "/universe", headers[who], on="2014-12-31").json()
    assert "clamped_by_sealed_window" not in before
    _seal(env)
    after = _get(client, "/universe", headers[who], on="2014-12-31")
    assert after.status_code == 200, after.text
    body = after.json()
    assert body["clamped_by_sealed_window"] == {"facts_dated_before": SEALED_FROM}
    ids = {s["security_id"] for s in before["securities"]}
    assert {s["security_id"] for s in body["securities"]} == ids  # membership and ids hold
    assert body["cursor"] != before["cursor"]


@pytest.mark.parametrize("who", ["owner", "reader"])
def test_no_read_tells_a_name_that_died_in_the_window_from_a_survivor(world, who):
    env, client, headers = world
    assert _get(client, f"/securities/{CASHT}", headers[who]).json()["status"] == "ended"
    _seal(env)
    for sid in (CASHT, STKT, ACQR):
        shown = _get(client, f"/securities/{sid}", headers[who])
        assert shown.status_code == 200, shown.text
        body = shown.json()
        assert body["status"] == "listed" and body["listing"]["end"] is None
        assert body["end_reason"] is None
        assert all(e["date"] < SEALED_FROM for e in body["events"]), body["events"]
        final = _get(client, f"/securities/{sid}/final-return", headers[who], **FINAL)
        assert final.status_code == 200, final.text
        assert final.json()["status"] == "listed" and final.json()["final_return"] is None
        assert final.json()["clamped_by_sealed_window"]
        # The vendor's delisting date is in its file and lifecycle names.
        for text in (shown.text, final.text):
            assert "delisted" not in text.lower(), text
            assert "2015-06-30" not in text and "2016-03-31" not in text
    unknown = _get(client, f"/securities/{SPNC}", headers[who])
    assert unknown.status_code == 404 and unknown.json()["code"] == "security_unknown"


def test_an_ending_before_the_window_is_still_served(world):
    env, client, headers = world
    path = f"/securities/{UNKN}/final-return"
    before = _get(client, path, headers["reader"], **FINAL).json()
    _seal(env)
    after = _get(client, path, headers["reader"], **FINAL).json()
    assert after.pop("clamped_by_sealed_window")
    after.pop("cursor"), before.pop("cursor")
    assert after == before and before["end_date"] == "2011-09-30"


def test_status_audit_and_review_are_clamped_too(world):
    env, client, headers = world
    _seal(env)
    for path in ("/status", "/audit", "/review"):
        response = _get(client, path, headers["reader"])
        assert response.status_code == 200, response.text
        assert response.json()["clamped_by_sealed_window"], path
        assert "2015-06-30" not in response.text and "2016-03-31" not in response.text, path
        assert "sec.gov" not in response.text, path


@pytest.mark.parametrize(
    "connector",
    [VENDOR, "trading.secmaster.edgar", "trading.historicaldata.archive"],
)
def test_a_window_on_any_source_of_the_master_seals_it(world, connector):
    env, client, headers = world
    _seal(env, [connector])
    refused = _get(client, "/universe", headers["owner"], on="2015-06-30")
    assert refused.status_code == 409 and refused.json()["code"] == "sealed_window_refused"


def test_a_window_on_an_unrelated_connector_changes_nothing(world):
    env, client, headers = world
    _seal(env, ["fred.series"])
    shown = _get(client, "/universe", headers["reader"], on="2015-06-30")
    assert shown.status_code == 200 and "clamped_by_sealed_window" not in shown.json()


def test_the_earliest_of_two_windows_wins(world):
    env, client, headers = world
    _seal(env)
    _seal(env, window={"start": "2012-01-01", "end": "2012-12-31"})
    refused = _get(client, "/universe", headers["owner"], on="2013-06-03")
    assert refused.status_code == 409
    served = _get(client, "/universe", headers["owner"], on="2011-12-30").json()
    assert served["clamped_by_sealed_window"] == {"facts_dated_before": "2012-01-01"}


def test_unreadable_seals_refuse_every_dated_read(world, monkeypatch):
    env, client, headers = world
    _seal(env)

    def broken(extension):
        raise RuntimeError("broken hook")

    monkeypatch.setattr(trading_module(), "plan_sealed_windows", broken)
    for path in ("/universe?on=2005-01-03", f"/securities/{ACQR}", "/audit"):
        response = client.get(PREFIX + path, headers=headers["owner"])
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "plan_seal_unreadable"


def test_read_ceiling_fails_closed_without_a_database(tmp_path):
    missing = tmp_path / "none.sqlite3"
    with pytest.raises(Conflict, match="plan_seal_unreadable"):
        read_ceiling(missing, [VENDOR])
    assert not missing.exists()


def test_the_cli_obeys_the_seal_and_whole_file_reports_are_refused(world, monkeypatch, capsys):
    env, _client, _headers = world
    from tessera_trading_securitymaster import cli

    from tessera_control import research_modules

    monkeypatch.setattr(research_modules, "configure_modules", lambda **_: None)

    def run(*args):
        code = cli.main(["secmaster", "--state-dir", str(env.state), *args])
        return code, capsys.readouterr()

    assert run("defects")[0] == 0
    _seal(env)
    for args in (("universe", "--on", "2015-06-30"), ("defects",), ("identity-exclusions",)):
        code, output = run(*args)
        assert code == 2 and output.err.startswith("sealed_window_refused"), (args, output)
        assert output.out == ""
    out = env.state / "report.json"
    with pytest.raises(SystemExit, match="sealed_window_refused"):
        run("identity-check", "--out", str(out))
    assert not out.exists()
    code, output = run("identity-check")
    assert code == 0 and "2015-06-30" not in output.out


def test_a_build_after_the_lock_still_writes_the_full_record(world):
    env, client, headers = world
    _seal(env)
    body = {"vendor": {}}
    row = _post(client, "/builds", body, headers["owner"], "b2").json()
    run = f"/builds/{row['id']}/run"
    ran = _post(client, run, {"expected_digest": row["digest"]}, headers["owner"], "r2")
    assert ran.json()["status"] == "succeeded", ran.text
    connection = _connect(Path(env.state) / "tessera.sqlite3")
    connection.close()
    storage = LocalDatedDataStorage(env.state.parent / "data")
    unsealed = service_module.SecmasterService(storage, settings=lambda cid: {})
    assert unsealed.security(CASHT)["status"] == "ended"


def test_the_cli_opens_the_configured_storage_provider(world, monkeypatch, capsys):
    """Never a silent fallback to local files: an unusable provider refuses."""
    env, _client, _headers = world
    from tessera_trading_securitymaster import cli

    from tessera_control import research_modules
    from tessera_control.research_data_commands import ResearchDataStore

    monkeypatch.setattr(research_modules, "configure_modules", lambda **_: None)
    opened = []
    real = ResearchDataStore.storage

    def storage(self):
        opened.append(self.state_dir if hasattr(self, "state_dir") else True)
        return real(self)

    monkeypatch.setattr(ResearchDataStore, "storage", storage)
    assert cli.main(["secmaster", "--state-dir", str(env.state), "status"]) == 0
    assert opened and json.loads(capsys.readouterr().out)["coverage"]["securities"] == 11
    path = env.state / "research-data.json"
    config = json.loads(path.read_text())
    config["storage"] = {"provider": "not.installed", "settings": {}}
    path.write_text(json.dumps(config))
    with pytest.raises(SystemExit, match="storage"):
        cli.main(["secmaster", "--state-dir", str(env.state), "status"])


# -- the clamp hides evidence, not only dates: a sealed name reads like its plain twin ----------

VENDOR_AT = "2026-11-20T23:00:00Z"
LINKED_AT = "2026-11-25T12:00:00Z"  # EDGAR's current tickers, read long after the window
CIK = "0002000001"


def _lifecycle(symbol, start, end=None, **facts):
    """A vendor lifecycle with dense prices from ``start`` to ``end`` (None: still listed)."""
    last = end or "2026-11-20"
    entity = f"historicaldata.net:{symbol}" + (f"@delisted:{end}" if end else "")
    file = f"historicaldata.net:day_by_symbol/{symbol}_day.csv"
    base = {
        "symbol": symbol,
        "status": "delisted" if end else "active",
        "name": f"{symbol} Works Inc",
        "type": "CS",
        "exchange": "NYSE",
        "history": [(symbol, start)],
        "delisted_at": end,
        "first_trade": Cited(10.0, VENDOR_AT, f"{file}#L2"),
        "first_day": start,
        "last_trade": Cited(20.0, VENDOR_AT, f"{file}#L900"),
        "last_day": last,
        "known_at": VENDOR_AT,
        "cite": f"historicaldata.net:symbols.csv#{symbol}",
        "scan": {},
        "price_entity": f"historicaldata.net:lc:{symbol}",
    }
    return Lifecycle(entity, **(base | facts))


def _vendor_cik():
    return {"cik": Cited(CIK, VENDOR_AT, "historicaldata.net:symbols.csv#1"), "vendor_cik": True}


def _filer(first_filed, tickers=()):
    span = {
        "first_filed": first_filed,
        "last_filed": "2026-08-03",
        "last_periodic": "2026-08-03",
        "pages_expected": 0,
        "periodic_forms": 40,
        "fund_forms": 0,
    }
    main = f"CIK{CIK}.json"
    return Filer(CIK, name="WORKS INC", tickers=tickers, known_at=LINKED_AT, spans={main: span})


def _master(lifecycles, filer, *, linked=(), linked_at=LINKED_AT, sealed_from=SEALED_FROM):
    tickers = {symbol: Cited(CIK, linked_at, "sec:company_tickers.json") for symbol in linked}
    by_entity = {lc.entity: lc for lc in lifecycles}
    return SecurityMaster(by_entity, {CIK: filer}, tickers, {}, as_of=None, sealed_from=sealed_from)


def _answers(master, symbols, days=("2010-06-30", "2010-07-01", "2014-12-31")):
    """Everything the reads (securities, universe, resolve, review, audit) answer from."""
    return {
        "securities": [
            s.summary() | {"events": [e.to_json() for e in s.events]}
            for s in master.securities.values()
        ],
        "universe": {on: [s.security_id for s in master.universe(on)] for on in days},
        "resolve": {
            (symbol, on): [s.security_id for s in master.resolve(symbol, on)]
            for symbol in symbols
            for on in days
        },
        "review": master.review_queue(),
        "audit": master.audit(),
    }


def _holed(name, *, hole):
    """A file whose issuer's first EDGAR filing (2015-10-01) comes after its early rows."""
    before = {"date": "2014-06-30", "close": 10.0, "line": 400}
    after = {"date": "2016-02-01", "close": 11.0, "line": 401}
    gap = {"before": before, "after": after, "calendar_days": 581, "weekdays": 413}
    gap |= {"cite": "historicaldata.net:x#L401", "known_at": VENDOR_AT, "sha": ""}
    facts = {"name": name, "figi": "BBG000000001", "gaps": [gap] if hole else []}
    return _lifecycle("SPLT", "2005-01-03", **facts, **_vendor_cik())


@pytest.mark.parametrize(
    ("name", "flags"),
    [("Split Works Inc", []), ("Split Basket ETF", ["vendor_type_conflict"])],
)
def test_a_piece_split_off_by_evidence_after_the_seal_keeps_its_attributes(name, flags):
    filer = _filer("2015-10-01")
    sid = security_id("SPLT:2005-01-03")
    unsealed = _master([_holed(name, hole=True)], filer, sealed_from=None)
    assert len(unsealed.securities) == 2 and unsealed.get(sid).name == ""
    split = _master([_holed(name, hole=True)], filer)
    shown = split.get(sid).summary()
    assert shown["name"] == name and shown["exchange"] == "NYSE"
    assert shown["cik"] == CIK and shown["figi"] == "BBG000000001"
    assert split.get(sid).last.type == "CS"
    assert shown["status"] == "listed" and shown["flags"] == flags
    whole = _master([_holed(name, hole=False)], filer)
    assert _answers(split, ["SPLT"]) == _answers(whole, ["SPLT"])


def test_a_piece_split_off_by_evidence_before_the_seal_stays_blank():
    filer = _filer("2015-10-01")
    sealed = _master([_holed("Split Works Inc", hole=True)], filer, sealed_from="2017-01-01")
    early = sealed.get(security_id("SPLT:2005-01-03")).summary()
    assert early["name"] == "" and early["exchange"] == "" and early["cik"] is None
    assert early["status"] == "ended" and "identity_split" in early["flags"]


@pytest.mark.parametrize(
    ("kind", "name", "unsealed", "sealed"),
    [
        # An EDGAR operating company the vendor types as a fund: the link's evidence only.
        ("ETF", "Links Works", ["edgar_span_conflict", "vendor_type_conflict"], []),
        # The vendor's own name says fund: an undated vendor attribute, which stays.
        (
            "CS",
            "Links Basket ETF",
            ["edgar_span_conflict", "vendor_type_conflict"],
            ["vendor_type_conflict"],
        ),
    ],
)
def test_flags_resting_on_a_later_edgar_link_go_with_it(kind, name, unsealed, sealed):
    def world(**options):
        lifecycle = _lifecycle("LNKD", "2005-01-03", type=kind, name=name)
        return _master([lifecycle], _filer("2010-03-01"), **options)

    sid = security_id("LNKD:2005-01-03")
    assert world(linked=["LNKD"], sealed_from=None).get(sid).flags == unsealed
    linked = world(linked=["LNKD"])
    assert linked.get(sid).flags == sealed and linked.get(sid).cik is None
    assert _answers(linked, ["LNKD"]) == _answers(world(), ["LNKD"])
    # A link already known before the window is a fact like any other.
    early = world(linked=["LNKD"], linked_at="2012-01-03T00:00:00Z")
    assert early.get(sid).flags == unsealed and early.get(sid).cik.value == CIK


def test_a_chain_made_by_a_later_edgar_link_reads_as_separate_securities():
    old, new = security_id("OLDC:2005-01-03"), security_id("NEWC:2010-07-01")

    def world(linked, sealed_from=SEALED_FROM, facts=None):
        facts = facts or {}
        lifecycles = [
            _lifecycle("OLDC", "2005-01-03", "2010-06-30", **facts),
            _lifecycle("NEWC", "2010-07-01", exchange="NASDAQ", **facts),
            _lifecycle("ZZZZ", "2005-01-03", "2012-06-29"),  # unrelated, never linked
        ]
        filer = _filer("2004-01-05", tickers=("OLDC",) if linked else ())
        return _master(
            lifecycles, filer, linked=["NEWC"] if linked else [], sealed_from=sealed_from
        )

    chained = world(True, sealed_from=None)
    assert [lc.symbol for lc in chained.get(old).lifecycles] == ["OLDC", "NEWC"]
    assert new not in chained.securities
    sealed = world(True)
    assert sealed.get(old).end == "2010-06-30" and sealed.get(new).end is None
    symbols = ["OLDC", "NEWC", "ZZZZ"]
    assert _answers(sealed, symbols) == _answers(world(False), symbols)
    # A chain on the vendor's own CIK, which the seal shows, holds.
    vendor = world(False, facts=_vendor_cik())
    assert len(vendor.get(old).lifecycles) == 2 and new not in vendor.securities


def test_a_renamed_row_matched_by_a_later_edgar_link_reads_as_unmatched():
    def world(linked):
        renamed = _lifecycle("OLDN", "2005-01-03", "2010-06-30", status="renamed")
        renamed.entity = f"historicaldata.net:OLDN@renamed:{CIK}"
        history = [("OLDN", "2005-01-03"), ("NEWN", "2010-07-01")]
        return [renamed, _lifecycle("NEWN", "2005-01-03", history=history)], linked

    def master(linked, **options):
        lifecycles, symbols = world(linked)
        return _master(lifecycles, _filer("2004-01-05"), linked=symbols, **options)

    assert len(master(["NEWN"], sealed_from=None).securities) == 1
    symbols = ["OLDN", "NEWN"]
    assert _answers(master(["NEWN"]), symbols) == _answers(master([]), symbols)


def _gapped(symbol, end, *, provisional=False, **facts):
    """A file with a long gap before the seal, from 2009-01-30 to 2010-06-01."""
    before = {"date": "2009-01-30", "close": 10.0, "line": 400}
    after = {"date": "2010-06-01", "close": 11.0, "line": 401}
    gap = {"before": before, "after": after, "calendar_days": 487, "weekdays": 346}
    lifecycle = _lifecycle(symbol, "2005-01-03", end, gaps=[], **facts)
    suffix = f"_delisted_{end}" if end else ""
    file = f"historicaldata.net:day_by_symbol/{symbol}_day{suffix}.csv"
    gap |= {"cite": f"{file}#L401", "known_at": VENDOR_AT, "sha": ""}
    lifecycle.gaps = [gap]
    lifecycle.first_trade = Cited(10.0, VENDOR_AT, f"{file}#L2")
    lifecycle.last_trade = Cited(20.0, VENDOR_AT, f"{file}#L900")
    if provisional:  # no symbols.csv: the file is all there is to cite
        lifecycle.provisional, lifecycle.cite, lifecycle.history = VENDOR_AT, file, []
    return lifecycle


def _finals(master, guard=None):
    return {
        sid: final_return(master, sid, policy=DEFAULT_POLICY, guard=guard)
        for sid in master.securities
    }


@pytest.mark.parametrize("provisional", [False, True])
@pytest.mark.parametrize("end", [SEALED_FROM, "2015-06-30", "2016-03-31"])
def test_an_ended_piece_does_not_show_when_its_file_was_delisted(end, provisional):
    """The first filing (2010-10-01) splits both files at a gap that closed before the seal."""

    def world(end, **options):
        lifecycle = _gapped("PCES", end, provisional=provisional, **_vendor_cik())
        return _master([lifecycle], _filer("2010-10-01"), **options)

    dead, alive = world(end), world(None)
    early = dead.get(security_id("PCES:2005-01-03"))
    assert len(dead.securities) == 2
    assert early.end == "2009-01-30" and "identity_split" in early.flags
    assert _answers(dead, ["PCES"]) == _answers(alive, ["PCES"])
    assert _finals(dead) == _finals(alive)
    shown = json.dumps([list(_answers(dead, []).items()), _finals(dead)], default=str)
    assert "delisted:" not in shown and "_day_delisted" not in shown and end not in shown
    unsealed = world(end, sealed_from=None)
    assert set(unsealed.securities) == set(dead.securities)
    cites = unsealed.get(early.security_id).terminal.cites
    assert any(f"_delisted_{end}.csv" in cite for cite in cites)


def test_a_piece_of_a_file_delisted_before_the_seal_keeps_its_cites():
    lifecycle = _gapped("PCES", "2012-06-29", **_vendor_cik())
    sealed = _master([lifecycle], _filer("2010-10-01"))
    early = sealed.get(security_id("PCES:2005-01-03"))
    assert early.last.public_entity == early.last.entity
    assert any("_delisted_2012-06-29.csv" in cite for cite in early.terminal.cites)


@pytest.mark.parametrize("end", [None, "2012-06-29"])
def test_a_split_made_by_a_later_edgar_link_reads_as_one_file(end):
    first, second = security_id("GAPD:2005-01-03"), security_id("GAPD:2010-06-01")

    def world(linked, **options):
        filer = _filer("2010-10-01", tickers=("GAPD",) if linked else ())
        return _master([_gapped("GAPD", end)], filer, **options)

    unsealed = world(True, sealed_from=None)
    assert set(unsealed.securities) == {first, second}
    assert unsealed.get(first).name == "" and unsealed.get(second).cik.value == CIK
    linked, plain = world(True), world(False)
    assert set(linked.securities) == {first}  # the file's id stays, the later piece is absent
    whole = linked.get(first).summary()
    assert whole["flags"] == ["identity_gap"] and whole["name"] == "GAPD Works Inc"
    assert whole["cik"] is None and whole["listing"]["end"] == end
    assert _answers(linked, ["GAPD"]) == _answers(plain, ["GAPD"])
    # The stored report describes the full record; the refusal is the plain file's.
    guards = [
        IdentityGuard(world(link, sealed_from=None).defect_report(), [], master)
        for link, master in ((True, linked), (False, plain))
    ]
    assert guards[0].refusal(linked.get(first)) == guards[1].refusal(plain.get(first))
    assert guards[0].refusal(linked.get(first))[0] == "identity_unresolved"
    assert _finals(linked, guards[0]) == _finals(plain, guards[1])
    # A link already known before the window splits the file under the seal too.
    early = _master(
        [_gapped("GAPD", None)],
        _filer("2010-10-01"),
        linked=["GAPD"],
        linked_at="2012-01-03T00:00:00Z",
    )
    assert set(early.securities) == {first, second}


def test_a_split_made_by_another_files_later_edgar_link_reads_as_one_file():
    """Two CIKs that differ are the only evidence, and one of them is a hidden link."""

    def world(linked, **options):
        other = _lifecycle("OTHR", "2004-12-01", name="GAPD Works Inc")
        other.history = [("GAPD", "2004-12-01"), ("OTHR", "2009-03-02")]
        own = Cited("0002000009", VENDOR_AT, "historicaldata.net:symbols.csv#1")
        gapped = _gapped("GAPD", None, cik=own, vendor_cik=True)
        names = ["OTHR"] if linked else []
        return _master([gapped, other], _filer("2004-01-05"), linked=names, **options)

    assert len(world(True, sealed_from=None).securities) == 3
    symbols = ["GAPD", "OTHR"]
    linked, plain = world(True), world(False)
    assert len(linked.securities) == 2
    assert _answers(linked, symbols) == _answers(plain, symbols)
    assert set(linked.securities) == set(plain.securities)


def test_a_later_part_whose_anchor_is_taken_gets_the_collision_id():
    """Its id exists only under the seal; no id of the full record moves for it."""

    def world(sealed_from):
        taken = _lifecycle("NEWC", "2010-07-01", "2012-06-29")
        lifecycles = [
            _lifecycle("OLDC", "2005-01-03", "2010-06-30"),
            _lifecycle("NEWC", "2010-07-01"),
            taken,
        ]
        filer = _filer("2004-01-05", tickers=("OLDC",))
        master = _master(lifecycles, filer, linked=["NEWC"], sealed_from=sealed_from)
        return master, taken.entity

    (unsealed, entity), (sealed, _) = world(None), world(SEALED_FROM)
    anchor = "NEWC:2010-07-01"
    held = security_id(anchor)
    assert unsealed.get(held).last.entity == entity == sealed.get(held).last.entity
    extra = set(sealed.securities) - set(unsealed.securities)
    assert extra == {security_id(f"{anchor}|historicaldata.net:NEWC")}
    assert "anchor_collision" in sealed.get(extra.pop()).flags


# -- the shown pass reads only facts dated before the seal ---------------------------------------

EARLY = "2012-01-03T00:00:00Z"  # EDGAR read before the window, the vendor snapshot after it
IN_WINDOW = [SEALED_FROM, "2015-06-30", "2016-03-31"]


def _filing(form, filed, items=()):
    accession = f"0002000001-{filed[2:4]}-{filed[5:7]}{filed[8:]}00"
    return Filing(CIK, accession, form, filed, items, f"{filed}T23:00:00Z", f"sec:{accession}")


def _filed(*filings, first_filed="2004-01-05", last_periodic="2026-08-03", tickers=()):
    filer = _filer(first_filed, tickers=tickers)
    filer.filings = list(filings)
    filer.spans[f"CIK{CIK}.json"]["last_periodic"] = last_periodic
    return filer


def _assert_twins(left, right, symbols):
    assert _answers(left, symbols) == _answers(right, symbols)
    assert _finals(left) == _finals(right)


@pytest.mark.parametrize("end", IN_WINDOW)
@pytest.mark.parametrize("through", ["company_tickers", "submissions"])
def test_a_link_known_before_the_seal_does_not_tell_who_died_in_the_window(end, through):
    def world(end, **options):
        tickers = ("LNKD",) if through == "submissions" else ()
        filer = _filed(_filing("8-K", "2013-05-01", ("3.01",)), tickers=tickers)
        filer.known_at = EARLY
        linked = ["LNKD"] if through == "company_tickers" else []
        lifecycle = _lifecycle("LNKD", "2005-01-03", end)
        return _master([lifecycle], filer, linked=linked, linked_at=EARLY, **options)

    sid = security_id("LNKD:2005-01-03")
    dead, alive = world(end), world(None)
    _assert_twins(dead, alive, ["LNKD"])
    shown = dead.get(sid).summary()
    assert shown["cik"] == CIK and shown["status"] == "listed"
    assert shown["cik_confidence"] == ("high" if through == "company_tickers" else "medium")
    assert "delisting_notice" in [e.kind for e in dead.get(sid).events]
    # The full record links only a listed name through the current tickers, as before.
    cik = world(end, sealed_from=None).get(sid).cik
    assert (cik is None) == (through == "company_tickers")


def test_a_rename_in_the_window_does_not_lose_a_link_known_before_it():
    def world(history):
        lifecycle = _lifecycle("OLDN", "2005-01-03", history=history)
        lifecycle.symbol = history[-1][0]
        return _master([lifecycle], _filed(), linked=["OLDN"], linked_at=EARLY)

    kept = [("OLDN", "2005-01-03")]
    renamed = world([*kept, ("NEWN", "2015-05-01")])
    _assert_twins(renamed, world(kept), ["OLDN", "NEWN"])
    assert renamed.get(security_id("OLDN:2005-01-03")).cik.value == CIK


def _log(*rows):
    """The one call the resolver makes on a dated row log."""
    names = ("entity", "field", "event_time", "value", "known_at", "dimension")
    held = [
        SimpleNamespace(**dict(zip(names, row, strict=True)), attributes=(("cite", "sec:x"),))
        for row in rows
    ]
    return SimpleNamespace(
        as_of=lambda at: [SimpleNamespace(row=row) for row in held if row.known_at <= at]
    )


def test_a_later_download_of_the_tickers_does_not_tell_who_died_in_the_window():
    """It replaces a survivor's ticker row and leaves the dead name's early one standing."""

    def world(end, sealed_from=SEALED_FROM):
        vendor = [
            ("vendor.seen", VENDOR_AT, True),
            ("vendor.symbol", "2005-01-03T00:00:00Z", "TICK"),
            ("vendor.status", "2005-01-03T00:00:00Z", "delisted" if end else "active"),
            ("vendor.symbol_since", "2005-01-03T00:00:00Z", "TICK"),
        ]
        if end:
            vendor.append(("vendor.delisted_at", f"{end}T00:00:00Z", end))
        entity = "historicaldata.net:TICK" + (f"@delisted:{end}" if end else "")
        reads = [EARLY] if end else [EARLY, LINKED_AT]
        return SecurityMaster.from_logs(
            vendor=_log(*[(entity, *row, VENDOR_AT, "") for row in vendor]),
            edgar=_log(*[("sec-ticker:TICK", "edgar.ticker_cik", t, CIK, t, "") for t in reads]),
            sealed_from=sealed_from,
        )

    dead, alive = world("2015-06-30"), world(None)
    _assert_twins(dead, alive, ["TICK"])
    (shown,) = dead.securities.values()
    assert shown.cik.value == CIK and shown.end is None
    (full,) = world(None, sealed_from=None).securities.values()
    assert full.cik.known_at == LINKED_AT


LATER_FILINGS = [
    {},  # nothing after the terminal filing
    {"last_periodic": "2014-11-05"},  # its value says no report followed in the window
    {"last_periodic": "2015-08-03"},
    {"filings": [("25", "2015-06-30")]},
    {"filings": [("25-NSE", SEALED_FROM), ("15-12B", "2016-01-15")]},
]


def _terminal_world(lifecycle, later, terminal, **options):
    filings = [_filing("25", terminal)] + [_filing(*row) for row in later.get("filings", [])]
    filer = _filed(*filings, last_periodic=later.get("last_periodic", "2008-11-05"))
    return _master([lifecycle], filer, **options)


@pytest.mark.parametrize("later", LATER_FILINGS[1:])
@pytest.mark.parametrize("end", [None, "2015-06-30"])
def test_a_split_on_a_terminal_filing_holds_whatever_is_filed_after_the_seal(end, later):
    def world(end, later, **options):
        return _terminal_world(
            _gapped("TERM", end, **_vendor_cik()), later, "2009-02-10", **options
        )

    sealed, plain = world(end, later), world(None, {})
    _assert_twins(sealed, plain, ["TERM"])
    assert len(sealed.securities) == 2
    first = sealed.get(security_id("TERM:2005-01-03"))
    assert first.end == "2009-01-30" and first.cik.value == CIK
    assert "identity_split" in first.flags
    # The full record reads the later facts, as before.
    assert len(world(end, later, sealed_from=None).securities) == 1
    assert len(world(end, {}, sealed_from=None).securities) == 2


@pytest.mark.parametrize("later", LATER_FILINGS[1:])
@pytest.mark.parametrize("end", [None, "2015-06-30"])
def test_a_span_conflict_seen_before_the_seal_stays_whatever_is_filed_after_it(end, later):
    def world(end, later):
        lifecycle = _lifecycle("SPAN", "2005-01-03", end, **_vendor_cik())
        return _terminal_world(lifecycle, later, "2012-03-01")

    sealed = world(end, later)
    _assert_twins(sealed, world(None, {}), ["SPAN"])
    assert sealed.get(security_id("SPAN:2005-01-03")).flags == ["edgar_span_conflict"]


def test_a_span_read_before_the_seal_still_answers_for_the_periodic_reports():
    """Only a last date read later says that nothing followed it."""

    def world(end, known_at):
        filer = _filed(_filing("25", "2010-03-01"), last_periodic="2011-11-04")
        filer.known_at = known_at
        return _master([_lifecycle("SPAN", "2005-01-03", end, **_vendor_cik())], filer)

    sid = security_id("SPAN:2005-01-03")
    assert world(None, EARLY).get(sid).flags == []  # the issuer reported on: no ending
    assert world(None, LINKED_AT).get(sid).flags == ["edgar_span_conflict"]
    _assert_twins(world("2015-06-30", EARLY), world(None, EARLY), ["SPAN"])


@pytest.mark.parametrize("filed", [SEALED_FROM, "2015-07-01"])
def test_a_filer_whose_first_filing_is_after_the_seal_says_nothing(filed):
    def world(filer):
        return _master([_gapped("NEWF", None, type="ETF", **_vendor_cik())], filer)

    late = world(_filed(first_filed=filed))
    silent = _filed()
    silent.spans = {}
    _assert_twins(late, world(silent), ["NEWF"])
    assert late.get(security_id("NEWF:2005-01-03")).flags == ["identity_gap"]


@pytest.mark.parametrize("end", ["2015-03-20", None])
def test_a_symbol_taken_over_after_the_seal_splits_no_file(end):
    """It is evidence only against a file that lived to see it."""

    def world(end, taken=True, **options):
        history = [("GAPD", "2005-01-03"), ("GAPN", "2015-03-02")]
        gapped = _gapped("GAPD", end, history=history)
        other = _lifecycle("GAPD", "2015-04-01", name="Other Mills Inc")
        other.entity += ":2"
        return _master([gapped, other] if taken else [gapped], _filer("2004-01-05"), **options)

    unsealed = world(end, sealed_from=None)
    assert len(unsealed.securities) == (3 if end is None else 2)
    sealed = world(end)
    assert set(sealed.securities) == {security_id("GAPD:2005-01-03")}
    assert sealed.get(security_id("GAPD:2005-01-03")).flags == ["identity_gap"]
    _assert_twins(sealed, world(None, taken=False), ["GAPD", "GAPN"])


def test_a_symbol_taken_over_before_the_seal_still_splits_the_file():
    def world(end):
        history = [("GAPD", "2005-01-03"), ("GAPN", "2012-03-01")]
        other = _lifecycle("GAPD", "2012-04-02", name="Other Mills Inc")
        other.entity += ":2"
        return _master([_gapped("GAPD", end, history=history), other], _filer("2004-01-05"))

    assert len(world(None).securities) == 3
    _assert_twins(world("2015-06-30"), world(None), ["GAPD", "GAPN"])


def test_a_conflicting_gap_after_the_seal_does_not_cancel_an_earlier_split():
    def world(conflict, **options):
        lifecycle = _gapped("CNFL", None, **_vendor_cik())
        lifecycles = [lifecycle]
        if conflict:
            before = {"date": "2015-03-02", "close": 12.0, "line": 700}
            after = {"date": "2016-06-01", "close": 12.5, "line": 701}
            gap = {**lifecycle.gaps[0], "before": before, "after": after, "weekdays": 326}
            lifecycle.gaps.append(gap)
            other = _lifecycle("CNFL", "2015-02-02", "2015-03-01", name="Other Mills Inc")
            lifecycles.append(other)
        filer = _filed(_filing("25", "2009-02-10"), last_periodic="2008-11-05")
        return _master(lifecycles, filer, **options)

    sid = security_id("CNFL:2005-01-03")
    unsealed = world(True, sealed_from=None)
    assert unsealed.get(sid).end is None and "identity_gap" in unsealed.get(sid).flags
    sealed = world(True)
    assert len(sealed.securities) == 2 and sealed.get(sid).end == "2009-01-30"
    _assert_twins(sealed, world(False), ["CNFL"])


@pytest.mark.parametrize("resumed", ["2015-01-20", "2015-09-01"])
def test_a_halt_across_the_seal_does_not_tell_if_trading_resumed(resumed):
    """The file's last row before the window is compared with a terminal filing."""

    def world(halted, resumed):
        lifecycle = _lifecycle("HALT", "2005-01-03", **_vendor_cik())
        if resumed is None:
            lifecycle.last_day = halted
        elif resumed > "2015-03":  # only a long gap is on record
            before = {"date": halted, "close": 10.0, "line": 400}
            after = {"date": resumed, "close": 11.0, "line": 401}
            gap = {"before": before, "after": after, "calendar_days": 0, "weekdays": 99}
            lifecycle.gaps = [gap | {"cite": "x#L401", "known_at": VENDOR_AT, "sha": ""}]
        return _terminal_world(lifecycle, {}, "2014-11-20")

    halted = "2014-12-15" if resumed < "2015-03" else "2014-09-15"
    _assert_twins(world(halted, resumed), world(halted, None), ["HALT"])
