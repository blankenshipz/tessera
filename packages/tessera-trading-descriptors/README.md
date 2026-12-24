# tessera-trading-descriptors

Point-in-time descriptors of each name for the **Trading** platform of Tessera: market cap,
sector, beta, value and margins, as they could have been known at a chosen time. It is a separate
distribution and a pure library: no command, connector, network access or vendor data, and no
numeric dependency. Its as-of rules are those of `tessera-trading-panel`, and its sector table is
in `tessera-connector-edgar`.

```sh
pip install tessera-control ./packages/tessera-connector-edgar \
    ./packages/tessera-trading-panel ./packages/tessera-trading-descriptors
```

## Usage

```python
from tessera_trading_descriptors import DescriptorInputs, coverage_report, descriptor_history

company = "sec-cik:0000000100"
inputs = DescriptorInputs(
    facts=[
        {
            "entity": company,
            "field": "dei/EntityCommonStockSharesOutstanding/shares",
            "period_end": "2041-02-10",
            "known_at": "2041-02-20T05:00:00Z",
            "value": 1000,
        },
        {
            "entity": company,
            "field": "us-gaap/StockholdersEquity/USD",
            "period_end": "2040-12-31",
            "known_at": "2041-02-20T05:00:00Z",
            "value": 5000,
        },
    ],
    identities=[
        {"security": "ACME", "cik": 100, "sic": "3571", "known_at": "2040-01-02T00:00:00Z"},
    ],
    market=[
        {
            "entity": "ACME",
            "field": "close",
            "event_time": "2041-03-07T00:00:00Z",
            "known_at": "2041-03-07T22:00:00Z",
            "value": 20.0,
        },
    ],
)
sets = descriptor_history(inputs, ["2041-03-08"], names=["ACME", "OTHER"])
sets[0]["ACME"]["market_cap"].value  # 20000.0
sets[0]["ACME"]["book_to_market"].value  # 0.25
sets[0].unmapped["OTHER"]["sector"]  # "missing_identity"
coverage_report(sets).row(2041, "market_cap").fraction  # 0.5
```

Pass your universe as `names`, so that a name nothing is known about is listed too. Without it,
the names are the securities with an identity, price or return known at `as_of`.

## Inputs

| Input | Rows |
|---|---|
| `facts` | `FactRow`, a mapping, or the rows of the EDGAR company facts connector: entity, `taxonomy/Concept/unit`, period end, optional period start, value, `known_at`, accession, form |
| `identities` | `IdentityRecord` or a mapping: security, company (`entity` or `cik`), optional SIC code and description, symbol, `known_at`, optional `effective` day |
| `market` | A `Panel`, or dated rows by security and session: `close` (**raw**, never adjusted), `total_return` (into the session) and `split_multiplier` (new shares per old, on the ex-date) |
| `classifications` | Optional `edgar.filer_sic` rows of the EDGAR submissions connector |

`security` must be the id used in the market rows; prefer a stable id to a ticker. Prices and
facts must be in one currency: the default fact fields are in US dollars. Market rows with other
fields are ignored. Returns are never derived from raw closes in rows, since a split would look
like a loss. From a `Panel`, returns and splits are computed by the panel package, which needs
`tessera-trading-historicaldata` (`returns_package_absent` without it).

## What counts as known

- For each key, the latest release with `known_at <= as_of` is used. At one instant the higher
  release number wins, then the higher accession number compared as text. Rows that still tie with
  different values are refused (`release_ambiguous`).
- A row known after `as_of` never changes the result, whatever period it is about. A restatement
  therefore changes results only from its own `known_at` on.
- An identity applies from its `effective` day (by default the day it became known). A correction
  repeats the `effective` day with a later `known_at`; a new owner or ticker has a new one.
- A fact whose period ends after the `as_of` day, and a session after it, are ignored.
- A connector row (`start=...` in its `dimension`) whose period starts after it ends, or on no real
  day, is ignored and counted in `DescriptorSet.bad_period_facts`. The same period given as
  `period_start` is refused.
- A fact whose period ends after the (UTC) day it became known has a mistyped date. It is never
  used, not even once that date has passed, and is counted in `bad_period_facts` from the time it is
  known. So is a row the EDGAR connector flagged `end_after_filed_implausible`.

## Descriptors

| Field | Rule |
|---|---|
| `market_cap` | Shares outstanding x the last raw close |
| `sector` | The SIC division of the identity's code; if the identity gives none, of the latest `edgar.filer_sic` row |
| `beta` | Slope of the name's returns on the market's |
| `book_to_market` | Stockholders' equity / market cap |
| `earnings_to_price` | One year of net income / market cap |
| `gross_margin`, `operating_margin`, `net_margin` | Gross profit, operating income or net income / revenue |

**Shares** are the cover-page count (`dei/EntityCommonStockSharesOutstanding/shares`) with the
latest date. Share-class rows are added up only if no whole-company count is known at all;
otherwise the count is used, and newer class rows are only named in the evidence
(`ignored_newer_members`), since they may not be all of the classes. A sum names its `members`. It is
`shares_incomplete` with a single class, or without a class that had a row within
`max_fact_age_days` (report a retired class as 0). A class that never had a row cannot be noticed.
The SEC's company facts files leave out per-class counts, so a company that reports only by class
has `missing_shares` unless you supply rows with a `member`, such as `class=A`. The result is the
value of the whole **company** at this security's price, so two securities of one company each show
the company's cap. A depositary receipt that stands for several shares is not adjusted.

**Splits** between the date of the count and that of the price multiply the count:

- A null split is unknown, never "no split". From a `Panel`, so is a split on a day that is not a
  session. Between the two dates, either makes the market cap `split_unresolved`. In a `Panel`, only
  a correction that gives this security a split on that day resolves a null one.
- From a `Panel`, a count or price from before the first session is `split_history_short`: start the
  panel before the oldest share count you need.
- If the count or price is from before the security's own first market row or after its last one (in
  a `Panel`, its closes and splits), the value is kept and its evidence has `split_history_short`.
  This is so for a security that joins a `Panel` late and for a count dated after the last session.
- Market rows have no calendar, so there a split missing from the data cannot be noticed.
- With a `strict_settled` panel, recent splits may not be known yet; the evidence then has
  `splits_unsettled`.

**Price** is the last close known, at most 7 days old (`max_price_age_days`).

**Equity** is the fact with the latest period end. It and the shares may be at most 550 days old
(`max_fact_age_days`), and so may the end of a year of income.

**Income figures** cover one full year: either one fact of 350 to 380 days, or the sum of four
adjoining facts of 80 to 100 days from the same field. The latest end wins, then the single annual
fact, then the figure known last, so a restatement that moves the first day is used. Many companies
never report a fourth quarter on its own, and none is derived by subtraction, so their latest annual
fact is used until the next one. If a restated quarter no longer adjoins its neighbours, the latest
version that does is used, and the evidence names the quarter in `superseded_quarters`. If all four
quarters are known but no versions of them make one year, the result is `quarters_inconsistent`, not
an older year.

A margin divides two amounts for exactly the same days, built the same way. Only the current figures
for the latest shared period end count: if one was restated for other days and the other was not, the
result is `period_mismatch`, never a superseded figure or an older year. Revenue is `Revenues`,
`RevenueFromContractWithCustomerExcludingAssessedTax` or `SalesRevenueNet`: for one period the one
known last, then in that order. The evidence names the field used. Only a value that is used has to
be a number.

**Beta** uses the panel's `BetaRule`: the latest 60 sessions with a market return, within 180
sessions, and at least 20 returns of the name's own. The market is the `benchmark` security you
name or, without one, the equal-weighted return of every security in the market data on days when at
least two have one. The slope is not shrunk. From a `Panel`, a return across an unresolved split
(null, or on a day that is not a session) is left out, both of the name's own returns and of the
market's. In market rows `total_return` is used as given, whatever the split rows say. A `benchmark` with no `total_return` row (in a `Panel`,
no `close`) at any time is refused (`missing_benchmark`).

`DescriptorRule` holds every one of these settings and is part of the result. Each value also has
`evidence`: the amounts, periods, accession numbers and sessions behind it.

## Missing values

A descriptor without a value is `None` (`unmapped` for the sector) with a `reason` and a `detail`.
It is never 0 and never filled in. Negative equity and losses are values, not gaps.
`DescriptorSet.unmapped` lists every name that lacks a descriptor, with the reason for each.

| Reason | Meaning |
|---|---|
| `missing_identity`, `missing_entity` | No identity is known, or it names no company |
| `missing_sic`, `invalid_sic`, `unmapped_sic` | No SIC code, not a code, or a code in no division |
| `missing_shares`, `missing_equity`, `missing_net_income`, `missing_revenue`, `missing_gross_profit`, `missing_operating_income` | No such fact (or no full year of it) is known |
| `shares_incomplete` | Only some of the company's share classes are known |
| `facts_stale`, `fact_not_numeric`, `shares_not_positive`, `revenue_not_positive`, `period_mismatch`, `quarters_inconsistent` | The facts known cannot be used |
| `missing_price`, `price_stale`, `price_invalid`, `split_unresolved`, `split_history_short` | There is no usable price or split, or the panel starts too late to know the splits |
| `insufficient_beta_observations`, `returns_stale`, `beta_undefined` | Too few returns, old market data, or a market that did not move |

Malformed input raises `DescriptorRefused` or the panel package's `PanelRefused`, its base class.

## Coverage report

`coverage_report(sets)` gives one row per calendar year of `as_of` (UTC) and descriptor: the
number of `dates`, distinct `names`, `observations` (one name at one `as_of`), how many are
`covered`, their `fraction`, and the count of each reason. With one `as_of` a year, `observations`
equals `names`. All sets must share one rule and benchmark.

The EDGAR connector's SIC rows are known only from the download on. Expect a sector coverage of
zero before then unless your identity records carry dated codes.
