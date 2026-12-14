# Trading security master

> **EXPERIMENTAL.** Not fit for research use yet (vendor ticker mixing, a single pattern for
> merger terms, company-level identity). It stays behind the Trading module gate.

The `tessera-trading-securitymaster` package (Trading platform only) keeps a dated, cited
security master: listings, ticker intervals, CIK links, mergers, spinoffs, bankruptcies,
delistings with a reason class, deregistrations, and a final return per delisting. It is
inactive unless the Trading research module is enabled.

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

`local_root` holds `symbols.csv` and `day_by_symbol/` with its manifest. EDGAR needs a real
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

Until the core mounts the `tessera.trading.cli` group, run it as
`python -m tessera_trading_securitymaster.cli secmaster --state-dir <state> ...`.

## API and agent tools

Routes live under `/trading/data/secmaster` (`status`, `universe`, `resolve`,
`securities/{id}`, `securities/{id}/final-return`, `audit`, `review`, `policies`,
`proposals`). Agents with `data:read` read; with `data:propose` they propose builds,
resolutions and policies. Running builds, approving policies and resolving review items is
owner-only. MCP tools are named `tessera_trading_secmaster_*`; the static tool manifest is
`packages/tessera-trading-securitymaster/src/tessera_trading_securitymaster/manifest.json`.

## No-lookahead

Every answer takes an `as_of` time and uses only facts known by then: vendor snapshots at
download time, EDGAR filings from the next New York midnight after filing, owner decisions
at decision time.

## Final returns

The default policy (`textbook-default`) assumes -30% for performance-related, voluntary and
unknown delistings and uses deal terms for mergers (0% when terms are unknown). Pass a
policy ref (`policy_id@digest`) to pin a result; an approved alternative such as
`conservative-total-loss` (-100%) can be selected per query. Design: the package's
`DESIGN.md`.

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
