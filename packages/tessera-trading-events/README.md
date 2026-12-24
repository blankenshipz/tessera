# tessera-trading-events

Point-in-time filing event features for the **Trading** platform of Tessera. It reads stored
EDGAR filing rows and gives, for each issuer at each `as_of`, how many filings of each form and
each 8-K item there were in trailing windows, and how many days ago the last one was filed.

It is a library: standard library only, no network, no language model, no entry points. A
`tessera-control` install never includes it.

```
pip install ./packages/tessera-trading-events
```

```python
from tessera_trading_events import Coverage, FeatureSpec, build_event_features

result = build_event_features(
    rows,  # dated-row JSON objects, in any order
    ["2026-03-02T21:00:00Z", "2026-03-03T21:00:00Z"],
    entities=["sec-cik:0000000001"],  # the universe
    spec=FeatureSpec(windows=(30, 90), forms=("8-K", "10-Q"), items=("2.02", "5.02")),
    # The first filing date the download is complete from. State it: rows cannot show it.
    coverage={"sec-cik:0000000001": Coverage(start="2015-01-01")},
)
result.rows[0]["features"]["item.2.02.count_30d"]
result.to_bytes(), result.digest(), result.audit
```

## Input

`rows` may be dated-row JSON objects (a cut's lines), row objects, connector observations, or
`FilingRelease` records built by hand. The `edgar.submissions` connector writes the rows used here:

- `edgar.filing`: one release of one filing (entity, accession, form, filing date, `known_at`, items).
- `edgar.filing_pages`: how many older pages of an issuer's filing list were read.

**Pass both fields, or state `Coverage.start`.** A cut can be limited to some fields, and one of only
`edgar.filing` has no page counts. Nothing then shows whether older pages were read, and long windows
can hold zeros that are not real. See [Missing is not zero](#missing-is-not-zero).

Rows of any other field are ignored and counted. Input that cannot be used raises `EventsRefused`,
whose `code` names the problem, for rows and arguments alike:

| Code | Problem |
|---|---|
| `row_malformed` | a row, or an entity name in `entities` or a link, cannot be read; page counts must be non-negative integers |
| `time_malformed`, `time_naive` | a time (`as_of`, `Coverage.through`, `known_at`) is not a real UTC time, or a `datetime` has no timezone |
| `day_malformed` | a date (`Coverage.start`, `filed`) is not a real `YYYY-MM-DD` day |
| `link_malformed` | a link does not name exactly one target as text, or its `kind`, `ref` or `accession` is blank |
| `parameter_invalid` | any other unusable argument, including an `as_of` so early that the longest window would start before year 1 |

A bare `YYYY-MM-DD` for `as_of` or `Coverage.through` means 00:00 UTC at the start of that day;
pass a full time to include filings known later that day.

The other codes (`source_not_supported`, `release_gap`, `release_ambiguous`, `pages_unread`,
`pages_unknown`) are described where they apply.

**Security-master rows are refused** (`source_not_supported`). Its connector,
`trading.secmaster.edgar`, writes `edgar.filing` too, but only for some forms and 8-K items, so its
counts would be too low. The whole input is refused when it has a filing row with that `source`, any
`edgar.filing_span` row, or a filing row without a `source` that carries that connector's `confidence`
attribute (its observations name no source). There is no opt-in. Removing those rows is not a fix: a
log keeps the first writer of a repeated value, so in a shared log the same filing from
`edgar.submissions` may not be stored. Give `edgar.submissions` a log of its own. Other sources, and
rows that name none, are taken as complete unless `Coverage` says otherwise.

Pass a cut taken with `mode="vintages"`. A `latest` cut holds only the last release of each filing,
so an `as_of` before that release does not see the filing at all, and its count is too low. The audit
lists filings whose release numbers skip one in `filings_with_release_gaps`: per `as_of` from the
rows known by then, and under `input` from all rows of the issuers used. `strict_releases=True` refuses such input
(`release_gap`). It is not the default because a `vintages` cut can hold release 2 without release 1
when the log keeps source times (`keep_source`): release 2 can then be known first.

**`strict_releases` cannot prove that a cut is a `vintages` cut.** A `latest` cut leaves out a
retracted filing altogether, so no release number is skipped and nothing shows that an earlier
`as_of` should have counted it. Check the cut's manifest (`dated-rows.json`) before you pass its
rows: its `mode` must be `vintages`. This package sees only the rows and cannot check it for you.

## Output

`result.rows` has one row per `as_of` and entity: `as_of`, `entity`, `status` (`covered` or
`missing`), `reason`, `features`, `missing` and, when links are passed, `links`.

| Feature | Value |
|---|---|
| `form.<kind>.count_<N>d` | filings of that kind in the window |
| `form.<kind>.days_since` | days since the last one was filed |
| `item.<code>.count_<N>d` | 8-Ks with that item in the window |
| `item.<code>.days_since` | days since the last such 8-K was filed |

- **Kinds.** `FORM_FAMILIES` lists the families: `10-K405` counts as `10-K`, `S-3ASR` as `S-3`,
  `SCHEDULE 13D` as `SC 13D`. An amendment is its own kind (`10-K/A`), never added to the original.
  A form in no family is `OTHER`, and the audit names it. `KIND_FORMS` maps each kind except
  `OTHER` to its exact EDGAR form names.
- **Windows.** A window of N calendar days holds filings dated from the `as_of` UTC day minus N up to
  that day. It goes by filing date, so a filing whose `known_at` is restated does not look new.
- **Items.** Original 8-Ks only. `FeatureSpec(amended_items=True)` adds 8-K/As, which often
  repeat the items of the filing they amend.

Without `entities`, each `as_of` has the issuers with a filing row known by then.

## Point-in-time rule

A release counts at `as_of` only when `known_at <= as_of`. Of a filing's known releases the latest
is used, and an accession counts once. A retraction removes the filing from the moment the
retraction is known. Two different releases with the same `known_at` and release number have no
order and are refused (`release_ambiguous`). If a filing was given another filing date and both dates
stand, the one known later is used; two dates known at the same time are refused in the same way,
whatever their release numbers, because those count separately for each date.

Adding later filings or later releases does not change the rows of an earlier `as_of`.

## Missing is not zero

A feature that the known filings cannot support is `null`, and `missing` gives the reason:

| Reason | Meaning |
|---|---|
| `no_known_filings` | no filing row of this issuer is known at `as_of` |
| `all_filings_retracted` | every known filing was retracted |
| `no_prior_filing_known` | `days_since` only: nothing of this kind is known |
| `items_unresolved` | an 8-K that could change the value has missing, malformed or unknown items |
| `older_pages_not_read` | older pages were left out and no `Coverage.start` is stated. After one download: windows that reach past the rows. After several: every count and `days_since` |
| `form_not_covered` | the stated `Coverage.forms` lack at least one exact form of this kind |
| `window_before_coverage` | the window starts before the stated coverage |
| `last_filing_before_coverage` | `days_since` only: the last known filing of this kind is dated before the stated `start`, so a later one may be absent |
| `coverage_ends_before_as_of` | the stated coverage ends before `as_of` |

Otherwise a count of zero means that the issuer has known filings and none of them match. It is only
as good as the rows: some gaps leave no sign in them, as described next and under [Limits](#limits).

**State the coverage when you know it.** Rows alone cannot show that a download stopped in March or
asked only for 8-Ks. Without a `Coverage`, both look like real zeros:

```python
from tessera_trading_events import KIND_FORMS

forms = [*KIND_FORMS["8-K"], *KIND_FORMS["8-K/A"]]  # pass the same list to the connector
Coverage(start="2015-01-01", through="2026-03-31T00:00:00Z", forms=forms)
```

`forms` is the `forms` filter of the download, copied exactly. The connector compares exact EDGAR form
names, but a kind is a whole family: a download that asked for `8-K` has no `8-K12B`, and one that
asked for `SC 13D` has no `SCHEDULE 13D`. So a kind is covered only when every name in
`KIND_FORMS[kind]` was asked for. Otherwise its features are missing (`form_not_covered`), even when
some of its filings are in the rows. An original and its amendment are separate kinds: `8-K` needs
no `/A` name, and `8-K/A` needs the `/A` name of all of its forms. `OTHER` is never covered by a
filter. `Coverage.covered_kinds` lists the result. Leave `forms` out only if the download had no filter.

`edgar.submissions` accepts at most 100 form names in one request, and `KIND_FORMS` holds 112, so one
request cannot ask for every kind. For broad coverage, download without a filter; this also covers
`OTHER`.

Pass `coverage={entity: Coverage(...)}`. A name outside `entities` is refused (`parameter_invalid`).
Without `entities`, names that match no issuer are listed in the audit as `coverage_unmatched`.

An `edgar.filing_pages` row is known only from its download, so it cannot make an earlier `as_of`
missing: **for a historical `as_of`, unread pages can still look like zeros unless you state
`Coverage.start`.** The audit lists every issuer with unread pages in `issuers_with_unread_pages`.
For each `as_of` it also gives the issuers whose unread pages were learned only later and which have no
`start` (`issuers_with_pages_unread_later`), and how many of their windows that would make missing
(`windows_with_pages_unread_later`): those that reach past the rows, or all of them when an earlier
download was already known. `strict_pages=True` refuses an issuer with unread pages and no
`Coverage.start` (`pages_unread`).

**No page count is not the same as all pages read, but the default values treat it so.** The audit
lists every issuer used that has filing rows, no page count and no `Coverage.start` in
`issuers_with_pages_unknown`, and `strict_pages=True` refuses it (`pages_unknown`). Include the
`edgar.filing_pages` rows in the cut, or state `start`. Both this list and `strict_pages` look at the
whole input: a count known only after an `as_of` is enough.

A stated `start` settles the pages: windows from that date on are counted even if pages are unread,
and longer ones are `window_before_coverage`. A `days_since` whose last filing is dated before `start`
is `last_filing_before_coverage`. State `start` only if the rows really are complete from then on.

The latest page count known at `as_of` decides. If counts of several downloads became known at the same
time, one that left pages unread decides, whatever their release numbers, because those count
separately for each download day. A retraction withdraws every earlier release of the
count it names; if no other count stands, the count is unknown, as above. If the latest count read
every page, nothing is missing for this reason. If it left pages unread, the result depends on whether
an earlier page count is also known:

- **Only one download is known.** Its rows have no gap, so only windows that reach the oldest row or
  past it are missing.
- **An earlier download is known too**, even if its count was retracted. Filings between the two may
  be absent, and the rows cannot show it. Every window count and every `days_since` of the issuer is
  missing, however short the window.

**So a second download that leaves pages unread makes all features missing until you state
`Coverage.start`**, whether the first was a full backfill or not. `strict_pages` refuses such input. If
you know that each download overlaps the one before it, state the first filing date of that unbroken
stretch as `start`.

## 8-K items

`parse_items` accepts any order, spaces, repeats and stray commas. Each 8-K gets one status:

| Status | Reasons |
|---|---|
| `parsed` | every item is a known code |
| `missing` | `items_missing`: no items on the row |
| `malformed` | `item_token_malformed`, or `items_truncated` when the cell was cut |
| `unknown` | `item_code_unknown`, or `item_number_legacy` for the numbering before 23 August 2004 |

Legacy numbers are not translated. Item features over a window with such filings are missing.

## Determinism and audit

`to_bytes()` is canonical JSON (sorted keys, fixed separators, ASCII, integers only) of the rows
and the spec, and `digest()` is its sha256. Input order and exact duplicate rows do not change them.

`audit` is kept out of those bytes because it describes the whole input, including what was not yet
known. **Do not use it as a feature.** It counts input, ignored and duplicate rows and, for each
`as_of`, filings used, not yet known and retracted, superseded releases, filings by form, unmapped
forms, 8-K item statuses with each problem filing, missing reasons, and issuers covered and missing.
The release-gap, unread-page and unknown-page entries are described above.

## Links from other sources

A caller with news or other data can attach it to filings:

```python
EventLink(
    entity="sec-cik:0000000001",
    kind="news",
    ref="article-17",
    known_at="2026-03-02T21:30:00Z",
    accession="0000000001-26-000001",
)
```

Give `filed="2026-03-02"` instead of `accession` to match by issuer and filing date. Each row then
lists the links known at its `as_of` to filings in its longest window. Links never change a feature.
The package fetches nothing and copies `ref` through unread. A link has no revisions.

## Limits

- **A corrected 8-K item list normally does not reach this library.** The row's value is the form; the
  items are an attribute. By default a dated-row log adds no release when only attributes change
  ([changes outside the value](https://github.com/blankenshipz/tessera/blob/main/docs/research-data.md)),
  and `edgar.submissions` does not opt in with `material_attributes`. The items stored first therefore
  stay: an item count, zero included, can differ from what EDGAR shows now, and an 8-K first stored
  without items stays `items_unresolved`. Neither the rows nor the audit show that a correction exists.
  A fresh log holds the new items, but at the filing's original `known_at`, so they then look known
  before the correction was made. Restated items are used at their own `known_at` only if the log
  recorded them as a release.
- The rows cannot show that a download stopped early, used a form filter, or for an `as_of` before the
  download left pages unread. State `Coverage` for these.
- `known_at` is taken as given. If a log was switched to another `known_at` policy, a filing with two
  releases counts from the earlier one.
- An issuer's list holds filings made *about* it and *by* it: a Schedule 13D or a Form 4 does not say
  which here.
- Windows are calendar days in UTC, not trading sessions.
- Entities are used as given. Mapping a CIK to a security is the security master's job.
- Counts describe filings. They are not evidence of a market effect.
