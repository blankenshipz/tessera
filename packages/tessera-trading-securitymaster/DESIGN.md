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
  Stable across re-downloads; a recycled ticker (ABC 2001–2009, ABC 2015–) gets two ids. The
  id rests on the earliest-dated symbol row the log shows. When the vendor corrects a lifecycle's
  start to a later day, or withdraws its history, the id therefore stays, while tickers, events
  and the listing start use the corrected one. Limit: a start corrected to an earlier day, or
  another first symbol on the same day, moves the id, as it did before snapshots existed.
* **Lifecycle**: a vendor file (`{SYM}_day.csv` or `{SYM}_day_delisted_{date}.csv`) is one
  lifecycle entity (`historicaldata` lifecycle id). A security is one or more lifecycles
  chained by CIK continuity (gap ≤ `LINK_GAP_DAYS` = 5) or by vendor rename history.
* **Ticker intervals**: dated `[start, end]` per symbol, from vendor `symbol_since` /
  renamed rows and from chaining.
* **CIK link**, in order: the vendor's CIK column; for active lifecycles SEC
  `company_tickers.json`; else a unique filer whose `tickers` list contains the symbol
  (medium confidence). EDGAR's ticker lists are today's, so for a lifecycle that is not active
  the last step also requires the filer's known filings to span part of its listed days:
  otherwise a dead name would take the CIK of the company that later got its ticker. The check
  fails closed: without a filing on record, or when only recent pages were read and they start
  after the listing ended, there is no link. No CIK means the reason is `unknown`. Limit: a company
  already filing under another symbol while the dead name traded still passes this check.

## Facts and leakage

* Vendor facts use `known_at_basis="source"`: a lifecycle's facts are known at the vendor
  snapshot's retrieval time (`vendor.seen`), never earlier. Each download writes a new
  snapshot; the resolver reads only the latest snapshot at `as_of`, so a lifecycle the vendor
  re-files (active → delisted) is not counted twice.
* `vendor.snapshot` (connector version 4) is a lifecycle's whole `symbols.csv` row, blank cells
  included, under one key that names no date of the row. The resolver takes the descriptive
  facts and the symbol history from the latest one, so a corrected change date replaces the old
  one and a blanked CIK or name is withdrawn; an earlier `as_of` still reads the earlier row. The
  per-column rows are still written (the id anchor rests on them), and a log without snapshots
  reads as before. A snapshot over 4096 characters is refused. First and last trades are not part of
  the snapshot: a file whose first or last row day moves still leaves both rows in the log.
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
4. evidence that the filer itself was acquired → `acquired` (see below)
5. issuer Form 25 → `voluntary`
6. voluntary-delisting text in an 8-K → `voluntary`
7. 8-K 3.01 or exchange Form 25-NSE → `bankruptcy_or_for_cause`, low confidence, review
8. Form 15 only → `voluntary`, low confidence, review
9. otherwise `unknown`, review

**Whose deal it is.** A buyer files 8-K 2.01, 1.01 and S-4 for its own purchases, so each deal
document gets a side before it counts:

| Side | Evidence |
|---|---|
| buyer | an S-4; a document whose acquirer is the filer (current, former or vendor name); an 8-K whose text says the Company completed its acquisition of another (`filer_is_acquirer`) |
| target | a 2.01 filed within `TARGET_CLOSE_DAYS` (15) of the last listed day that also reports 5.01, or names another acquirer and per-share terms; a merger document that names another acquirer and per-share terms |
| likely | a 2.01 that close to the end with per-share terms or a 3.01, and nothing that says who files it |
| unknown | anything else (a 2.01 whose document only describes a spinoff is no deal at all) |

* A target-side 2.01, or an 8-K 5.01 at the end of the listing with a merger document on file →
  `acquired`. Confidence is `high` for the 2.01 when a Form 25, 25-NSE or 15, or a 3.01 in
  an 8-K without a 2.01, corroborates it; a 3.01 in the closing 8-K itself does not.
* A 3.01 is only a delisting notice: a failing buyer files it as well.
* Only a likely 2.01 → `acquired`, review (`target_side_unconfirmed`). Only an agreed deal →
  `acquired`, review (`deal_completion_not_filed`): it may have broken.
* Otherwise the next rules decide. Documents of an unknown side add a review
  (`deal_without_target_evidence`). When all of them are the buyer's, they are cited with the note
  `filer_was_the_acquirer`, and reviewed if one is an S-4 or a 2.01 within `TARGET_CLOSE_DAYS` of
  the end: the buyer reading can be wrong (new holding company, reverse merger, merger of equals).
* Terms are never read from a buyer-side document, and are not confident when only documents of
  an unknown side (merger proxies excepted) carry them (`merger_terms_not_from_the_target`).

The parser's `filer_is_acquirer` note is stored when a document is ingested; documents ingested
before it existed do not carry it, and ingesting them again does not add it: the note is an
attribute, and a row whose value is unchanged is kept as it was. For those documents the buyer
check rests on the form and the acquirer's name. A buyer's closing at the end of its listing that
no check catches is a likely target, in review. Limit: it still reads as a target when its 8-K
also reports a 5.01, or its text seems to name another company as the acquirer.

**Form 25 and later reports.** When rules 5 to 9 decide, a Form 25 or 25-NSE is on file and the
filer's last periodic report is later than its last ending filing in the window
(`identity.terminal_filing`), the ending goes to review with low confidence and the note
`possible_exchange_move`. A Form 15 of any kind filed on or after that last report, also after the
matching window, means the company went dark instead: it is cited and nothing is flagged. The
resolver does not state `exchange_move` itself: the filings do not say where the listing went, and
that reason would remove the final return. The owner can set it.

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
`deal_return_implausible`, `assumed_acquired_terms_unknown`, `assumed_performance`,
`assumed_voluntary`, `assumed_unknown`; a non-terminal security returns `not_terminal`. Every answer carries the
policy ref, the cites used, `inputs_known_at` (latest `known_at` of an input) and
`needs_review`.

### Plausibility bound on deal returns

`terms.MAX_PLAUSIBLE_DEAL_RETURN` = 0.25. A target trades close to its deal price by its last
day, so a deal return above +25 % or below -25 % more likely comes from the wrong document, share
basis or company. The number is then withheld: `final_return` is null, status and `needs_review`
say review, the basis is `deal_return_implausible`, and the answer carries
`implausible_deal_return` and `review_item_id`. The bound is lifted only when the owner's latest
resolution of that merger item itself states every term used, with the value used:
`cash_per_share` for cash; `exchange_ratio` and `acquirer_security` for stock; all three for a
mixed deal. A resolution that sets only some of them, or only `accepted`, leaves it in force; the
item then no longer shows in the review queue, but the answer still names it. The owner confirms
the terms, not the acquirer's close, which the answer reports. For cash terms the merger event is also in the review queue; a stock deal is
only priced when the return is asked for, so it is not. This is a module constant, **not** a
policy field, so no policy digest changes. The value is a judgement, not an estimate from data,
and needs the owner's sign-off.

### Acquirer close

A stock or mixed deal uses the acquirer's close on the end date. Without one (for example, a deal
that became effective on a weekend) it uses the latest close at most
`returns.ACQUIRER_CLOSE_FALLBACK_DAYS` (5) calendar days earlier, never a later one. The answer
records `acquirer_close_date` and `acquirer_close_days_back`, and the note
`acquirer_close_from_earlier_day` when a fallback was used. With no close in that range it is
`needs_review`. `inputs_known_at` includes the `known_at` of the close used; a price lookup
that cannot tell it adds the note `acquirer_price_known_at_unknown`. It also includes the filing
span whenever a Form 25 is weighed against the last periodic report, and the filer's EDGAR names
when one of them made a document the buyer's.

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
* Under a delegation (`data:decide_delegated`): run a proposed build that the owner's signed
  `trading_data_rule` covers. The rule names the kind (`build` is the only one it can name), the
  connectors, the most bytes and cents one build may use, and the final-return policies, by exact
  digest, that may be in force. The build's proposal must declare `max_bytes`; the build stops when
  its sources deliver more. The involvement level, the delegation's caps and the self-approval rule
  apply too. Everything else waits for the owner, policies and resolutions always do, and an
  unknown kind is refused.
* A delegated decision is recorded in the control database (`delegated_data_decisions`) before the
  build is claimed here under its `decision_id`, so it is applied at most once. An interrupted one
  is finished when its caller sends the request again or when the owner calls
  `POST /delegated-decisions/reconcile`; nothing runs that route on a schedule. A build that never
  started is checked against the delegation again and then run, or closed for good
  (`delegated_intent_closed`). One that stopped part way is reported as `unknown` and never run
  again. A proposal gets one delegated decision: once escalated, only the owner decides it.
* Decisions (run, approve, resolve, reject, withdraw) read and append `proposals.jsonl` under a
  lock shared by every process. A retry with the same idempotency key and request returns the
  stored response; another request under that key is `idempotency_conflict`.
* One build runs at a time (`build_in_progress`). It journals a claim with the log heads before
  it fetches anything. A build that stops without recording its outcome is `outcome_unknown`: the
  proposal and `status` show the claimed heads against the stored ones, and nothing runs again
  until the owner asks for a new build.
* An approval or resolution journals a `decision_intended` entry before it writes the review log,
  and its record closes that intent. The next decision settles an intent left open by a crash from
  the review custody: it records one whose row landed and drops one whose row did not
  (`decision_intent_abandoned`). It refuses with `outcome_unknown` when it cannot tell. Reads never
  settle: a proposal whose row landed or is unclear reads `outcome_unknown` until then, and
  `status` lists the decision under `unknown_outcome_decisions`, with or without a proposal.
  Settling runs `recover_log` first and passes over unreadable ingest journal lines unless one
  could hold the only record of the outcome.
* While control state is held after a restore, every decision refuses with `restore_hold`. A build
  checks again before each source, before it writes the master and before it records its result.
* Everything refuses with `trading_module_disabled` when Trading is off.

## Core hooks

Core mounts the `tessera.trading.routers`, `tessera.trading.mcp_tools` and `tessera.trading.cli`
entry-point groups, and lists `tessera.trading.connectors` while the module is enabled, through
`tessera_control.trading_plugins`. This package uses only public interfaces:
`ResearchDataStore.authorize` and `data_config`, `trading_data_delegation`, `ControlClient.research_get` and
`research_post`, `trading_plugins.configure_for_state`, and `trading_plugins.OwnerDecisionSource`,
through which its proposals reach the owner inbox.
