"""Synthetic fixtures for the trading security master: a tiny vendor library and EDGAR.

Every company, CIK, price and filing here is invented. The vendor files follow the
HistoricalData.net layout (exact daily header, ``symbols.csv`` columns, collection
``manifest.json`` with size and SHA-256); EDGAR is served by ``httpx.MockTransport`` in the
SEC's submissions / company_tickers / Archives URL shapes.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
for package in (
    "tessera-trading-securitymaster",
    "tessera-trading-historicaldata",
    "tessera-connector-edgar",
    "tessera-trading",
):
    src = str(ROOT / "packages" / package / "src")
    if src not in sys.path:
        sys.path.insert(0, src)

from tessera_trading_historicaldata.hdnet import DAY_COLUMNS, SYMBOLS_COLUMNS  # noqa: E402
from tessera_trading_historicaldata.sessions import is_session  # noqa: E402

VENDOR_AT = "2026-11-20T23:00:00Z"
EDGAR_AT = "2026-11-25T12:00:00Z"
USER_AGENT = "Synthetic Research test@example.com"

# symbol, history, name, exchange, status, delisted_at, cik, file name, edges
LIFECYCLES = [
    (
        "CASHT",
        "CASHT:2005-01-03",
        "Cash Target Inc",
        "NYSE",
        "delisted",
        "2015-06-30",
        "1000001",
        "CASHT_day_delisted_2015-06-30.csv",
        [("2005-01-03", "30"), ("2015-06-30", "50")],
    ),
    (
        "STKT",
        "STKT:2006-02-01",
        "Stock Target Corp",
        "NYSE",
        "delisted",
        "2016-03-31",
        "1000002",
        "STKT_day_delisted_2016-03-31.csv",
        [("2006-02-01", "10"), ("2016-03-31", "20")],
    ),
    (
        "ACQR",
        "ACQR:2004-01-02",
        "Acquirer Holdings Inc",
        "NYSE",
        "active",
        "",
        "1000003",
        "ACQR_day.csv",
        [("2004-01-02", "30"), ("2016-03-31", "44"), ("2026-11-20", "60")],
    ),
    (
        "NEWN",
        "OLDN:2004-01-02|NEWN:2012-06-01",
        "Renamed Co",
        "NASDAQ",
        "active",
        "",
        "",
        "NEWN_day.csv",
        [("2004-01-02", "5"), ("2026-11-20", "12")],
    ),
    (
        "BKRP",
        "BKRP:2004-05-03",
        "Bankrupt Industries",
        "NASDAQ",
        "delisted",
        "2009-02-15",
        "1000005",
        "BKRP_day_delisted_2009-02-15.csv",
        [("2004-05-03", "8"), ("2009-02-13", "0.5")],
    ),
    (
        "PARNT",
        "PARNT:2004-01-02",
        "Parent Group",
        "NYSE",
        "active",
        "",
        "1000006",
        "PARNT_day.csv",
        [("2004-01-02", "40"), ("2026-11-20", "41")],
    ),
    (
        "SPNC",
        "SPNC:2018-07-02",
        "SpinCo Inc",
        "NYSE",
        "active",
        "",
        "1000007",
        "SPNC_day.csv",
        [("2018-07-02", "15"), ("2026-11-20", "18")],
    ),
    (
        "UNKN",
        "UNKN:2007-03-01",
        "Mystery Ltd",
        "NYSE",
        "delisted",
        "2011-09-30",
        "",
        "UNKN_day_delisted_2011-09-30.csv",
        [("2007-03-01", "3"), ("2011-09-29", "2")],
    ),
    (
        "ABC",
        "ABC:2004-03-01",
        "Alpha Bravo Corp",
        "NYSE",
        "delisted",
        "2008-05-01",
        "1000008",
        "ABC_day_delisted_2008-05-01.csv",
        [("2004-03-01", "7"), ("2008-04-30", "6")],
    ),
    (
        "ABC",
        "ABC:2014-02-03",
        "ABC Biotech Inc",
        "NASDAQ",
        "active",
        "",
        "1000009",
        "ABC_day.csv",
        [("2014-02-03", "20"), ("2026-11-20", "25")],
    ),
    (
        "RCNT",
        "RCNT:2020-01-02",
        "Recent Deal Inc",
        "NYSE",
        "delisted",
        "2026-11-18",
        "1000010",
        "RCNT_day_delisted_2026-11-18.csv",
        [("2020-01-02", "8"), ("2026-11-18", "10")],
    ),
]


def _csv(header, rows) -> bytes:
    lines = [",".join(header)] + [",".join(row) for row in rows]
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def _bar(day: str, close: str) -> list[str]:
    row = dict.fromkeys(DAY_COLUMNS, "")
    row |= {
        "date": day,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": "1000",
        "vwap": close,
        "transactions": "10",
    }
    return [row[c] for c in DAY_COLUMNS]


def dense_rows(edges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The edge rows plus one row every 14 days between them (the first close), so a file
    has no gap long enough for the vendor identity check to flag. A step that falls on a
    closed day moves back to the session before it: the archive connector refuses a priced
    row on a day the exchanges were closed."""
    (first, close), (last, last_close) = edges[0], edges[-1]
    day, end, out = date.fromisoformat(first), date.fromisoformat(last), []
    while day < end:
        session = day
        while not is_session(session):
            session -= timedelta(days=1)
        out.append((session.isoformat(), close))
        day += timedelta(days=14)
    return out + [(last, last_close)]


def write_library(root: Path, *, drop: tuple[str, ...] = ()) -> Path:
    folder = root / "day_by_symbol"
    folder.mkdir(parents=True, exist_ok=True)
    symbols = []
    files = []
    for symbol, history, name, exchange, status, delisted, cik, file, edges in LIFECYCLES:
        if file in drop:
            continue
        symbols.append([symbol, history, name, "CS", exchange, status, delisted, cik, ""])
        content = _csv(DAY_COLUMNS, [_bar(d, c) for d, c in dense_rows(edges)])
        (folder / file).write_bytes(content)
        files.append(
            {"name": file, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        )
    (root / "symbols.csv").write_bytes(_csv(SYMBOLS_COLUMNS, symbols))
    manifest = {"product": "synthetic", "files": files, "files_count": len(files)}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    return root


# cik -> (name, tickers, exchanges, [(accession, filed, form, items, document, text)])
# Each filer's first filing (an early 10-K) predates its vendor listing, as on EDGAR, so the
# identity check's EDGAR span cross-check has a plausible span to compare against.
CASH_TEXT = (
    "<html><body><p>On June 30, 2015, Cash Target Inc completed its merger. At the effective "
    "time, each share of common stock, par value $0.01 per share, was converted into the right "
    "to receive $54.00 in cash, without interest. The Company became a wholly owned subsidiary "
    "of BigBuyer Corp. (Parent).</p></body></html>"
)
PROXY_TEXT = (
    "<p>Under the Agreement and Plan of Merger, each share will be converted into the right to "
    "receive $54.00 in cash, without interest.</p>"
)
STOCK_TEXT = (
    "<p>Stock Target Corp completed its merger. Each share was converted into the right to "
    "receive 0.5000 shares of Acquirer Holdings common stock. The company is now a wholly "
    "owned subsidiary of Acquirer Holdings Inc., a Delaware corporation.</p>"
)
SPIN_TEXT = (
    "<p>Parent Group completed the spin-off of SpinCo through a distribution of one share of "
    "SpinCo common stock for every three shares of Parent Group common stock held.</p>"
)
RECENT_TEXT = (
    "<p>Recent Deal Inc completed its merger: each share was converted into the right to "
    "receive $12.00 in cash.</p>"
)
FILERS = {
    1000001: (
        "CASH TARGET INC",
        [],
        [],
        [
            ("0001000001-04-000001", "2004-03-15", "10-K", "", "", None),
            ("0001000001-15-000004", "2015-04-01", "DEFM14A", "", "defm14a.htm", PROXY_TEXT),
            (
                "0001000001-15-000010",
                "2015-06-30",
                "8-K",
                "2.01,3.01,5.01",
                "cash8k.htm",
                CASH_TEXT,
            ),
            ("0001000099-15-000020", "2015-06-30", "25-NSE", "", "", None),
            ("0001000001-15-000011", "2015-07-10", "15-12B", "", "", None),
        ],
    ),
    1000002: (
        "STOCK TARGET CORP",
        [],
        [],
        [
            ("0001000002-04-000001", "2004-03-15", "10-K", "", "", None),
            ("0001000002-16-000010", "2016-03-31", "8-K", "2.01,3.01", "stock8k.htm", STOCK_TEXT),
            ("0001000099-16-000021", "2016-03-31", "25-NSE", "", "", None),
        ],
    ),
    1000003: ("ACQUIRER HOLDINGS INC", ["ACQR"], ["NYSE"], []),
    1000004: ("RENAMED CO", ["NEWN"], ["Nasdaq"], []),
    1000005: (
        "BANKRUPT INDUSTRIES",
        [],
        [],
        [
            ("0001000005-04-000001", "2004-03-15", "10-K", "", "", None),
            ("0001000005-09-000003", "2009-01-20", "8-K", "1.03", "", None),
            ("0001000099-09-000030", "2009-02-05", "25-NSE", "", "", None),
        ],
    ),
    1000006: (
        "PARENT GROUP",
        ["PARNT"],
        ["NYSE"],
        [
            ("0001000006-04-000001", "2004-03-15", "10-K", "", "", None),
            ("0001000006-18-000040", "2018-07-02", "8-K", "2.01,9.01", "spin8k.htm", SPIN_TEXT),
        ],
    ),
    1000007: (
        "SPINCO INC",
        ["SPNC"],
        ["NYSE"],
        [
            ("0001000007-18-000001", "2018-05-01", "10-12B", "", "", None),
        ],
    ),
    1000008: (
        "ALPHA BRAVO CORP",
        [],
        [],
        [
            ("0001000008-04-000001", "2004-02-13", "10-K", "", "", None),
            ("0001000008-08-000005", "2008-04-20", "25", "", "", None),
        ],
    ),
    1000009: ("ABC BIOTECH INC", ["ABC"], ["Nasdaq"], []),
    1000010: (
        "RECENT DEAL INC",
        [],
        [],
        [
            ("0001000010-19-000001", "2019-03-15", "10-K", "", "", None),
            ("0001000010-26-000009", "2026-11-21", "8-K", "2.01", "recent8k.htm", RECENT_TEXT),
        ],
    ),
}
COMPANY_TICKERS = {
    str(i): {"cik_str": cik, "ticker": ticker, "title": title}
    for i, (ticker, cik, title) in enumerate(
        [
            ("ACQR", 1000003, "Acquirer Holdings Inc"),
            ("NEWN", 1000004, "Renamed Co"),
            ("PARNT", 1000006, "Parent Group"),
            ("SPNC", 1000007, "SpinCo Inc"),
            ("ABC", 1000009, "ABC Biotech Inc"),
        ]
    )
}


def submissions(cik: int, filers: dict | None = None) -> dict:
    name, tickers, exchanges, filings = (filers or FILERS)[cik]
    recent = {
        k: []
        for k in (
            "accessionNumber",
            "filingDate",
            "acceptanceDateTime",
            "form",
            "items",
            "primaryDocument",
        )
    }
    for accession, filed, form, items, document, _ in filings:
        recent["accessionNumber"].append(accession)
        recent["filingDate"].append(filed)
        recent["acceptanceDateTime"].append(f"{filed}T16:30:00.000Z")
        recent["form"].append(form)
        recent["items"].append(items)
        recent["primaryDocument"].append(document)
    return {
        "cik": str(cik),
        "name": name,
        "tickers": tickers,
        "exchanges": exchanges,
        "entityType": "operating",
        "formerNames": [],
        "filings": {"recent": recent, "files": []},
    }


def edgar_transport(
    seen: list[str] | None = None,
    filers: dict | None = None,
    company_tickers: dict | None = None,
) -> httpx.MockTransport:
    filers = FILERS if filers is None else filers
    company_tickers = COMPANY_TICKERS if company_tickers is None else company_tickers
    documents = {}
    for cik, (_, _, _, filings) in filers.items():
        for accession, _, _, _, document, text in filings:
            if text is not None:
                path = f"/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{document}"
                documents[path] = text

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        assert request.headers["User-Agent"] == USER_AGENT
        path = request.url.path
        if path == "/files/company_tickers.json":
            return httpx.Response(200, json=company_tickers)
        if path.startswith("/submissions/CIK"):
            cik = int(path.removeprefix("/submissions/CIK").removesuffix(".json"))
            if cik not in filers:
                return httpx.Response(404)
            return httpx.Response(200, json=submissions(cik, filers))
        if path in documents:
            return httpx.Response(200, text=documents[path])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class Clock:
    def __init__(self, now: str):
        self.now = now

    def __call__(self) -> str:
        return self.now
