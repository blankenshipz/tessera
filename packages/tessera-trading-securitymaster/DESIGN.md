# Security master: design

## Purpose

Backtests need to know, for any day `D` and any knowledge time `T`: which securities were
listed on `D`, who held a ticker on `D`, what happened to each security (ticker change,
merger, spinoff, bankruptcy, delisting, deregistration), and what a holder received when a
security stopped trading. This package builds that from a vendor symbol file and SEC EDGAR,
without a paid security-master vendor.

## Layers

| Layer | Module | Stores |
|---|---|---|
| Vendor builder | `vendor.py` (`VendorLifecycleConnector`) | log `trading.secmaster.vendor` |
| EDGAR builder | `edgar.py` (`EdgarFilingsConnector`), `terms.py` | log `trading.secmaster.edgar` |
| Owner decisions | `service.py` (`ReviewConnector`) | log `trading.secmaster.review` |
| Resolver | `master.py` (`SecurityMaster`) | none (pure function of the logs at `as_of`) |
| Materialized master | `service.py` (`MasterConnector`) | log `trading.secmaster.master` |
| Final return | `policy.py`, `returns.py` | none |
| Surfaces | `api.py`, `mcp_tools.py`, `cli.py`, `manifest.py` | `proposals.jsonl` in review custody |

All four logs go through the connector kit (`ingest()`), so every payload has raw custody,
a journal entry and a sha256, and every row is a dated `Observation` with `known_at`. There
is no SQLite schema change.

## Identity

* **Security id**: `sm_` + sha256(`secmaster-v1|{FIRST_SYMBOL}:{FIRST_TRADE_DAY}`)[:16].
  Stable across re-downloads; a recycled ticker (ABC 2001–2009, ABC 2015–) gets two ids.
* **Lifecycle**: a vendor file (`{SYM}_day.csv` or `{SYM}_day_delisted_{date}.csv`) is one
  lifecycle entity (`historicaldata` lifecycle id). A security is one or more lifecycles
  chained by CIK continuity (gap ≤ `LINK_GAP_DAYS` = 5) or by vendor rename history.
* **Ticker intervals**: dated `[start, end]` per symbol, from vendor `symbol_since` /
  renamed rows and from chaining.
* **CIK link**, in order: the vendor's CIK column; for active lifecycles SEC
  `company_tickers.json`; else a unique filer whose `tickers` list contains the symbol
  (medium confidence). No CIK means the reason is `unknown`.

## Facts and leakage

* Vendor facts use `known_at_basis="source"`: a lifecycle's facts are known at the vendor
  snapshot's retrieval time (`vendor.seen`), never earlier. Each download writes a new
  snapshot; the resolver reads only the latest snapshot at `as_of`, so a lifecycle the vendor
  re-files (active → delisted) is not counted twice.
* EDGAR filings are known at `filing_known_at` (the next New York midnight after the filing
  date; acceptance timestamps are not used). Company-ticker and submission metadata are known
  at retrieval.
* Owner resolutions are known at the decision time.
* `SecurityMaster.from_logs(..., as_of=T)` reads every log with `as_of(T)`, so no fact with
  `known_at > T` can influence any answer. Tests check RCNT before and after its 8-K becomes
  known, and that an owner resolution is invisible before it was made.
* A build materializes the resolution at build time into `trading.secmaster.master`; a test
  proves it equals live resolution.

## Event classification (terminal reason)

For each delisted security, in priority order:

1. no CIK → `unknown` (review)
2. 8-K 1.03 together with 2.01 → review (bankruptcy sale or merger?)
3. 8-K 1.03 → `bankruptcy_or_for_cause`
4. 8-K 2.01, DEFM14A or S-4 in the window → `acquired` (a 2.01 whose document only describes
   a spinoff is not acquisition evidence)
5. issuer Form 25 → `voluntary`
6. voluntary-delisting text in an 8-K → `voluntary`
7. 8-K 3.01 or exchange Form 25-NSE → `bankruptcy_or_for_cause`, low confidence, review
8. Form 15 only → `voluntary`, low confidence, review
9. otherwise `unknown`, review

Filings count when filed within `match_days_before` (180) / `match_days_after` (60) of the
last trade (policy parameters). Deal terms (`cash_per_share`, `exchange_ratio`, acquirer
name, election/proration) come from `terms.parse_terms` on 2.01 and deal documents; they are
high confidence only when each found kind has exactly one value, there is no election or
proration language, and the documents agree. The acquirer is matched by normalized name to
securities listed on the deal date and recorded as `acquirer_security`.

Spinoffs: the parent gets a `spinoff` event from a distribution ratio in a document; the
child from Form 10-12B/10-12G. Exchange moves (same CIK, new lifecycle within 5 days) are
`exchange_move`, not terminal.

## Final-return policy

`FinalReturnPolicy` (pydantic, frozen), version `tessera-secmaster-final-return-v1`, pinned
by sha256 of canonical JSON (`policy_id@digest`).

| Field | Default | Meaning |
|---|---|---|
| `performance_return` | -0.30 | bankruptcy / for-cause (Shumway 1997) |
| `nasdaq_performance_return` | none | optional Nasdaq override (Shumway and Warther 1999 use about -0.55) |
| `voluntary_return` | -0.30 | voluntary delisting |
| `unknown_return` | -0.30 | unknown reason |
| `acquired_terms_unknown_return` | 0.0 | acquired, terms unknown or not confident |
| `require_high_confidence_terms` | true (cannot be false) | medium terms fall back to the assumption |
| `acquirer_price` | `close_on_effective_date` | for stock and mixed deals |
| `match_days_before/after` | 180 / 60 | filing match window |

`final_return` requires an explicit pinned `policy_ref` (no default, no "latest approved"), and
withholds an `assumed` value (no number, status `needs_review`) unless the caller sets
`accept_assumed`, which only a plan with `delisting_policy_ref.accept_assumed` justifies.

`DEFAULT_POLICY` is `textbook-default@1d304c7d…a36b`; `CONSERVATIVE_POLICY`
(`conservative-total-loss`) sets every assumption to -1.0. `final_return(security, as_of,
policy_ref)` refuses a digest mismatch (`policy_digest_mismatch`) or an unknown/unapproved
ref (`policy_unknown`). Bases: `owner_final_price`, `deal_cash`, `deal_stock`, `deal_mixed`,
`assumed_acquired_terms_unknown`, `assumed_performance`, `assumed_voluntary`,
`assumed_unknown`; a non-terminal security returns `not_terminal`. Every answer carries the
policy ref, the cites used, `inputs_known_at` (latest `known_at` of an input) and
`needs_review`.

### Plan pin on the gate path

`final_return_pinned` (and `final_return` when the Trading module has a locked plan) resolves
the plan's `delisting_policy_ref.policy_digest` among **owner-approved** policies only; the
built-ins are not a pool there. It refuses a pin no approval digests to (`policy_unpinned`),
the `textbook-default` digest even if an owner approved that content
(`policy_is_resolver_default`: those numbers need another `policy_id`, which changes the
digest), an approval whose stored bytes or parsed content no longer digest to the pin
(`policy_digest_mismatch`), and a request `accept_assumed` that differs from the plan's. The
plan itself refuses the all-zero placeholder and the default digest when it is locked.
It also refuses the digest of the EXAMPLE price-only policy (`delisting_policy_is_example`).

A gate plan need not use this service at all: `tessera_trading.delisting.
PriceOnlyDelistingPolicy` defines a policy from price data alone (no security-master output),
and `python -m tessera_trading.policy_digest FILE` prints its canonical digest for the plan.
That file does not validate as a `FinalReturnPolicy`, so it is never resolved here. Either way,
core refuses a gate score whose producing attempt did not receive the pinned file
(`score_pinned_input_missing`). This proves the file was delivered, **not** that the stage's
code applied it.

Prices come from `trading.historicaldata.archive` (`close`, dimension `1d`), read as of `T`.

## Graduation calibration

`calibration.py` is pure. The hand labels are one canonical JSON file
(`tessera-secmaster-calibration-sample-v1`), each label with a citation. `resolve_sample` asks a
master for its answers and `calibration_report` compares them:

| Criterion | Passes when (starting values) |
|---|---|
| `sample_size` | at least 300 delisted lifecycles |
| `stratification` | every year 2004-2022 and every terminal class is present, none outside |
| `terminal_reason_accuracy` | at least 95 % |
| `cash_merger_return` | within 50 bps for at least 95 % of high-confidence cash terms |
| `unknown_share_count`, `unknown_share_dollar_volume` | at most 5 % and at most 2 % |
| `ticker_reuse` | every recycled ticker audited for each holder, with no other security returned |

A criterion with nothing to measure is `not_evaluated` and does not pass. Security-level identity,
point-in-time reads and verdict sensitivity are listed as `not_measured`. A passing report changes
nothing by itself; `LICENCE_LABEL` stays `secmaster-experimental`.

## Authority

* Reads (`data:read`): status, universe, resolve, security (events), final return, audit,
  review queue, policies, proposals. All accept `as_of_cursor` (pinned reads).
* Propose (`data:propose`): build, resolution, policy; withdraw own proposal. Idempotency key
  required; reuse with a different body is `idempotency_key_reused`.
* Owner only: run a build, approve a policy, resolve a review item, approve or reject a
  proposal. The CLI's `--state-dir` acts as the local owner.
* Everything refuses with `trading_module_disabled` when Trading is off.

## Core hooks

Core mounts the `tessera.trading.routers`, `tessera.trading.mcp_tools` and `tessera.trading.cli`
entry-point groups, and lists `tessera.trading.connectors` while the module is enabled, through
`tessera_control.trading_plugins`. This package uses only public interfaces:
`ResearchDataStore.authorize` and `data_config`, `ControlClient.research_get` and
`research_post`, and `trading_plugins.configure_for_state`.
