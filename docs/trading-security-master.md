# Trading security master

> **EXPERIMENTAL.** Not fit for research use yet (vendor ticker mixing, a single pattern for
> merger terms, company-level identity). It stays behind the Trading module gate.

The `tessera-trading-securitymaster` package (Trading platform only) keeps a dated, cited
security master: listings, ticker intervals, CIK links, mergers, spinoffs, bankruptcies,
delistings with a reason class, deregistrations, and a final return per delisting. It is
inactive unless the Trading research module is enabled.

The [mobile app](mobile-app.md) can read these records. It decides nothing.

## Configure

In the private `research-data.json`, give the two builders their settings:

```json
{
  "connectors": {
    "trading.secmaster.vendor": {"settings": {"local_root": "/path/to/historicaldata"}},
    "trading.secmaster.edgar": {"settings": {"user_agent": "Your Name you@example.com"}}
  }
}
```

`local_root` holds `symbols.csv` and `day_by_symbol/` with its manifest. No locked plan is
needed: a module enabled with `{"mode": "data_only"}` can build and read the master
([data-only onboarding](trading-standalone-instance.md#onboard-data-before-any-plan-verified)).
EDGAR needs a real
contact User-Agent; requests are spaced at about 8 per second.

## Build and inspect (owner)

```
tessera trading secmaster build --vendor --edgar-cik 320193 --edgar-cik 789019 --documents
tessera trading secmaster status
tessera trading secmaster universe --on 2015-06-30 [--as-of 2016-01-01T00:00:00Z]
tessera trading secmaster events <security_id> | --ticker ABC --on 2005-03-01
tessera trading secmaster final-return <security_id> [--as-of T] [--policy-ref REF]
tessera trading secmaster audit
tessera trading secmaster review list
tessera trading secmaster review resolve <item_id> --set reason=acquired --set cash_per_share=21.5 --rationale "8-K 2.01"
tessera trading secmaster review approve <proposal_id> --digest <digest>
tessera trading secmaster policy list
tessera trading secmaster policy approve --default | --file policy.json | --proposal <id> --digest <digest>
```

Core mounts the command under `tessera trading` while the package is installed (the
`tessera.trading.cli` entry-point group); it refuses with `trading_module_disabled` until the
module is enabled. It reads and writes the storage provider configured in
`research-data.json`, the same one the API uses, and refuses if that provider cannot be opened.

## Partial vendor samples and confidence

A build needs `symbols.csv` unless it says otherwise. For a sample that has price files only,
use `build --vendor --symbols-optional` (`{"vendor": {"symbols": "optional"}}` in the API); add
`--no-manifest` (`"require_manifest": false`) if the price folder has no `manifest.json`. A
`symbols.csv` that is present is always read, and refused if it is broken.

| `symbols.csv` | Vendor facts | Marked |
|---|---|---|
| listed in the library's root `manifest.json`, size and SHA-256 match | `high` | |
| listed, but does not match | build refused | |
| listed in no manifest | `medium` | `vendor_unverified` on the rows |
| absent, `symbols: optional` | `low`, provisional | `symbols_missing` flag and review item |

A security's `vendor_confidence` is its weakest vendor fact. Rows written by earlier versions,
which said `high` without a check, read as `medium`. A *provisional* lifecycle takes its symbol
and delisting date from the file name and its span from the bars; no name, exchange, CIK or
FIGI is guessed, and its delisting always needs review.

A provisional security id can change when `symbols.csv` arrives: ids are anchored on the first
symbol and date, which is the vendor's history when there is one and the first priced day when
there is not. Do not pin provisional ids. Ids built from `symbols.csv` do not change.

## Vendor restatements

Each vendor build stores a lifecycle's whole `symbols.csv` row as one `vendor.snapshot` row
(vendor connector version 4), blank cells included. The latest one known at `as_of` wins, so a
corrected symbol date replaces the old one and a blanked CIK or name is withdrawn. An earlier
`as_of` still reads the earlier row. Logs written before version 4 have no snapshots and read as
before; run `build --vendor` to add them.

A start corrected to a later day does not move the security id. A start corrected to an earlier
day, or another first symbol on the same day, does. First and last trade dates are not part of
the snapshot.

## Sealed windows

When a locked plan seals the days of `trading.secmaster.vendor`, `trading.secmaster.edgar`,
`trading.historicaldata.archive` or `trading.historicaldata.http`
([ADR 0345](decisions/0345-sealed-window-by-date.md)), these reads obey it for every caller, the
owner and the CLI included. `S` is the first sealed day of the earliest such window.

- `universe` and `resolve` with `on` at or after `S`, also after the window, are refused with
  `sealed_window_refused`: who is listed later shows what happened inside.
- Every other read uses only facts dated before `S` and carries
  `clamped_by_sealed_window: {"facts_dated_before": S}` whatever it found. A security that ended
  on or after `S` reads like one still listed; one first listed on or after `S` is unknown.
- The defect report and `identity-exclusions` are refused, and `identity-check` stores its
  report but returns only digests and counts. Export them before locking the plan.
- If the windows cannot be read, every dated read is refused with `plan_seal_unreadable`.

Builds and owner decisions still write the full record, and security ids do not move. The name of
a vendor file can carry its delisting date, so lifecycle names and file cites are masked for every
file that had not ended before `S`, still listed or not, also on a piece of it that ended earlier.

Under a seal the files are resolved a second time from facts dated before `S` only, and that is what
the reads show. The first pass, over the full record, only fixes the ids. In the second:

- A file that had not ended before `S` counts as listed, so it is linked to EDGAR like a survivor.
  Only what EDGAR's tickers said before `S` links it, under the symbol it had then; a CIK linked
  on or after `S` is not used, nor is what rests on it (flags, chains, matches of renamed rows).
- Splits and flags use gaps that closed before `S`, filings filed before `S`, and what other files
  held before `S`. A Form 25 or a new holder of the symbol after `S` changes nothing.
- A split that rests on later evidence is not made: the file is shown whole, under the id of its
  first piece, flagged `identity_gap` if it has an earlier long gap. The ids of its later pieces are
  absent under the seal.
- A chain or a whole file that only later evidence made is shown as separate securities. The first
  keeps the id, and each later part has the id of its own first symbol and day.
- Such a later part's id exists only under the seal. It is not in the unsealed master or in the
  materialized `trading.secmaster.master` log, so anything pinned to it under a seal does not join
  outside it. If its first symbol and day are also another security's, it gets the collision id and
  the `anchor_collision` flag.

EDGAR's filing span is stored as totals, not as dated reports. When it was read on or after `S`:

- The date of the last periodic report is ignored, even when it is before `S`, because it also says
  that none followed. A terminal filing before `S` therefore counts although the issuer reported
  again before `S`, which can flag (`edgar_span_conflict`) or split a file the full record does not.
- The counts of periodic and fund forms cannot be cut at `S`. A `vendor_type_conflict` can rest on
  an issuer's first such form after `S`, when the issuer had filed something else before.

Limits: when two files start with the same symbol on the same day, which of them has the
collision id, and that id itself (a hash over the vendor file's name), can depend on facts after
`S`, because ids do not move;
a symbol renamed on or after `S` whose old row matches no file is still shown (`renamed_unlinked`);
a file delisted before `S` shows no last trade if its rows run on to `S` or later;
attributes without a date (name, type, exchange, FIGI, a vendor CIK) are the vendor's last known
ones, and an identity refusal on a final return can rest on evidence dated after `S` (the code is
shown, not the evidence). `status` leaves out the last ingest's payload references under a seal.
Proposals people and agents wrote (`/proposals`), and the core `/data/ingests` records, are shown
as written.

## API and agent tools

Routes live under `/trading/data/secmaster` (`status`, `universe`, `resolve`,
`securities/{id}`, `securities/{id}/final-return`, `audit`, `review`, `policies`,
`proposals`). Agents with `data:read` read; with `data:propose` they propose builds,
resolutions and policies. Running builds, approving policies and resolving review items is
owner-only, with one exception: an agent with `data:decide_delegated` may run a proposed build that
a delegation's signed [trading data rule](involvement-levels.md#trading-data-builds) covers.
MCP tools are named `tessera_trading_secmaster_*`; the static tool manifest is
`packages/tessera-trading-securitymaster/src/tessera_trading_securitymaster/manifest.json`.

### Decisions and retries

A decision about a proposal names its digest (`expected_digest`), and is refused if the proposal has
another digest (`proposal_digest_stale`) or is no longer pending (`proposal_not_pending`).

- **Decisions replay by idempotency key.** A retry with the same `Idempotency-Key` and the same request
  returns the stored response; a different request under that key is refused (`idempotency_conflict`).
  Decisions read and append the proposal log under a lock shared by every process.
- **One build runs at a time.** A second build while one is running is refused (`build_in_progress`).
  A build that stops without recording its outcome is `outcome_unknown`, and that build is
  never run again. To try once more, propose a new build.
- **An interrupted decision is reconciled.** An approval or resolution journals its intent before it
  writes; the next decision settles an intent left open by a crash from the review custody, or refuses
  with `outcome_unknown` when it cannot tell.
- **A restore hold is checked.** While control state is held after a restore, each of these decisions is refused
  with `restore_hold`.

See [trading data decisions](trading-data-decisions.md) for the full rules.

## No-lookahead

Every answer takes an `as_of` time and uses only facts known by then: vendor snapshots at
download time, EDGAR filings from the next New York midnight after filing, owner decisions
at decision time.

## How an ending is classified

- **Acquired means the company was the target.** Buyers file 8-K 2.01 and S-4 for their own
  purchases, so a deal document counts only with evidence of whose deal it is. An 8-K 2.01 filed
  within 15 days of the last listed day is the target's when it also reports a change in control
  (Item 5.01), or names another acquirer and per-share terms. Weaker evidence gives `acquired`
  with a review item (`target_side_unconfirmed`, `deal_completion_not_filed`). Otherwise the
  other rules decide the reason, with the note `deal_without_target_evidence` (always reviewed)
  or `filer_was_the_acquirer`.
- **Form 25 and later reports.** When no deal or bankruptcy explains the ending and the filer
  kept filing periodic reports after its Form 25, the ending goes to review with the note
  `possible_exchange_move`, unless a later Form 15 shows that it went dark. The resolver never
  states an exchange move itself; the owner can.
- **Reused tickers.** EDGAR's ticker lists are today's. A listing that is no longer active gets
  a CIK by ticker only when that filer's known filings overlap the days it was listed. With no
  filing on record there is no link, and the reason is `unknown`. A company that was already
  filing under another symbol at the time still passes this check.

## Final returns

The default policy (`textbook-default`) assumes -30% for performance-related, voluntary and
unknown delistings and uses deal terms for mergers (0% when terms are unknown). Pass a
policy ref (`policy_id@digest`) to pin a result; an approved alternative such as
`conservative-total-loss` (-100%) can be selected per query. Design: the package's
`DESIGN.md`.

- **Implausible deal returns are withheld.** A return from deal terms above +25% or below -25%
  more likely comes from the wrong document, share basis or company. `final_return` is then
  null with status `needs_review` and basis `deal_return_implausible`; the answer shows the
  number as `implausible_deal_return` and names the `review_item_id`. It is released only when
  the owner's resolution of that item states every term used, with the same values. The bound is
  a constant in the package, not a policy field, so policy digests do not change.
- **Acquirer close.** A stock or mixed deal uses the acquirer's close on the end date or, without
  one, the latest close at most five calendar days earlier, never a later one. The answer gives
  `acquirer_close_date` and `acquirer_close_days_back`, and the note
  `acquirer_close_from_earlier_day` when it fell back. `inputs_known_at` includes the time that
  close became known.

## Security types for a universe

The master keeps the vendor's `type` of each lifecycle (common stock, ETF and so on) and never filters
on it. A panel's universe can: see
[universe: security types and weights](trading-module-v1.md#universe-security-types-and-weights).
`SecurityMaster.security_types()` gives the map it needs, from price entity to vendor type:

```python
types = master.security_types()  # {"historicaldata.net:lc:...": "CS", ...}
```

The type is left empty, which the filter reads as unknown, in three cases: the vendor gives none, the
identity check below flagged it (`vendor_type_conflict`), or securities that share one price file have
different types. Under the default rule those names are left out of the universe and counted.

The type is the vendor's last known one and has no date. It comes from licensed files, so keep the map
on the instance, and the master itself is still experimental.

## Vendor identity check

A vendor price file is not proof of one security: a recycled ticker can hold two
companies, and a file can carry rows after its delisting. Each build applies a
pre-declared, digest-pinned identity rule (`identity.py`). The rule splits a file at a gap
when CIK or EDGAR evidence shows a different security on each side, and flags a file for
review otherwise. `secmaster defects` prints the report and never stores it.

```
tessera trading secmaster identity-check [--as-of T] [--rule-ref REF] [--out report.json]
tessera trading secmaster identity-resolve <piece> --decision same_security|exclude --report-digest <sha256> [--rationale TEXT]
tessera trading secmaster identity-exclusions
```

- `identity-check` (owner) stores the report in review custody as
  `identity-report.json`, with its `report_digest` and the rule's `rule_ref` and
  `rule_digest`. The report holds dates, row counts, reason codes and ids, and no prices.
  It is still derived from licensed files, so it stays on the instance and is never
  committed.
- While vendor data is present, `final-return` withholds every number
  (`needs_review`, basis and note `identity_check_missing`) until a report exists. It
  does the same when the stored report used another rule or does not know a piece that
  is now flagged. A piece the rule flagged for review that is neither split nor resolved
  gives `identity_unresolved`; an excluded piece gives `identity_excluded`. The same
  applies to a stock merger's acquirer. The price lookup never pairs closes from two
  pieces of one split file. A price jump at a gap the rule split on does not hold the
  pieces for review.
- `identity-resolve` (owner) records a decision on one piece and names the report digest
  it was made against. A digest other than the stored report's is refused
  (`identity_report_stale`). After a new `identity-check`, older decisions are ignored and
  listed as stale.
- `identity-exclusions` (and `tessera_trading_securitymaster.exclusions(report,
  resolutions)`) lists the vendor pieces and day ranges to `drop`, and the `segments` of
  split files that must stay separate series, under the report and rule digests. Code
  that reads vendor bars directly, outside the security master, should apply it. The
  platform does not force it to.
