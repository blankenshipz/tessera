# tessera-trading-panel

Point-in-time panels, universes, labels and model inputs for the **Trading** platform of Tessera.
It is a separate distribution; a `tessera-control` install never includes it. Standard library
only, and it ships no vendor data. Nothing here reads a row that was not yet known at the decision
time.

| Module | What it does |
|---|---|
| `pit` | As-of views: the latest release of each value known at the decision time, and input ages |
| `panel` | The `Panel` format, its session calendar and per-session views |
| `universe` | Each session's largest names by trailing dollar volume, and their weights |
| `security_types` | Vendor type labels normalised, and the filter that keeps a universe to common stock |
| `labels` | One-session returns net of market beta, their freeze rule and later corrections |
| `labels_multi` | The same label over several sessions (default five), and its non-overlapping streams |
| `returns_view` | Total returns under a replay policy, computed by `tessera-trading-historicaldata` |
| `corrections` | The vendor manifest's corrections to split and dividend cells, applied by the audit's own code |
| `tokens` | Ratios and ranks that no later split, dividend or restatement can change |
| `features` | `build_batch` and `build_single_date`: one contract, two ways of selecting rows |
| `invariance` | Checks that events after a session change nothing built up to it |
| `synth` | Seeded synthetic panels, with everything planted in them written down |

## Choices to know about

- **Returns need a peer package.** Returns, tokens and labels refuse (`returns_package_absent`)
  without `tessera-trading-historicaldata`, so the split and dividend rules exist only once.
- **Manifest corrections apply as the audit applies them.** Put the manifest's `correction.*` rows
  and the `lifecycle.symbol` rows in the panel. Each counts from its own `known_at`. One that
  cannot be applied safely is refused (`correction_ambiguous`, `correction_unmapped`,
  `correction_malformed`), as the audit's `ca_unverifiable`.
- **Delisted names stay.** A name is eligible on every session it printed a price, its last
  included. A halted name is out only while it is halted.
- **Common stock only, when types are known.** With `security_types` on the panel, a universe keeps
  common stock and counts what it left out by type; a name of unknown type is left out too. Without
  them nothing is filtered. The types are the vendor's last known ones, not point-in-time.
- **Dollar-volume weights, not market cap.** `weighting_policy` is `dollar_volume` or `equal`, and is
  recorded on every universe.
- **Label window.** A decision at session *t* is labelled from the open of *t+1* to the open of
  *t+2*, less beta times the return of *t*'s own universe. There is no sector term.
- **Longer label windows.** `build_multi_labels(panel, session, horizon=5)` labels a decision at
  *t* from the open of *t+1* to the open of *t+6*, less beta times the return of *t*'s universe
  over the same window. Horizon 1 is exactly the one-session label.
  - *Events.* The holding compounds from open to open across the ex-dates *t+2* to *t+6*, so a
    dividend is reinvested at the open of its ex-date. A split inside a halt compounds, and a
    dividend on the session the name resumes is paid on the new share count. A dividend inside a
    halt is refused.
  - *Maturity.* The label is available at the decision time of its exit session, *t+6*, and under
    `strict_settled` 90 days after that. Before then it is refused.
  - *Ended names.* A name whose last session is in *t+1* to *t+5* runs to its last close and is
    compounded with its final return. Without one it is excluded and listed, as is a name halted
    at the exit.
  - *Streams.* Five-session labels of neighbouring sessions overlap. `split_streams` separates them
    into five streams, by session index modulo five, whose windows do not overlap. A repeated
    label is refused (`label_repeated`).
  - *Not frozen yet.* `freeze_label`, `freeze_labels` and `label_correction` refuse a label over
    more than one session with `label_horizon_unsupported`.
- **Settling.** A label is settled 90 days after *t*. Before that it is provisional, and is frozen
  only when the corporate-action audit is clean on everything it was computed from: its own window,
  its benchmark members and the returns its beta was fitted to. Audit the rows known at the
  label's `snapshot_at`: a later audit is refused (`audit_after_snapshot`), because a correction
  it read may be missing from the label.
- **`adj_close` arrives with the download.** The audit needs it, and it is known only once a file
  is downloaded. If a panel's decision time is the bar close, before the download, the audit at
  the snapshot has nothing to check, so provisional labels are refused until they settle.
- **Settled labels can still be stale.** `freeze_label` asks for no audit once a label is settled,
  but the label still holds the rows known at its `snapshot_at`. Before using settled labels, do one
  of these:
  - Run `label_correction` at a later `as_of` (the recommended default), which reports the label
    on the corrected rows. Use this when `adj_close` was not known at the snapshot: unchecked days
    are not excluded.
  - Or drop each label unless every name and day it read passes `is_clean` in the audit of the rows
    known at the label's `snapshot_at` (note: `row_exclusion` alone does not exclude
    `ca_unadjusted_drop` or `ca_basis_mixed` days, and checking `is_clean` also drops genuine
    large moves). Do not use an audit run after a late vendor correction, because it is clean and
    does not flag the stale row.
- **Later corrections are reported beside a frozen label**, never written into it.
- **Ended names need a final return.** The caller supplies it under the plan's delisting policy.
  Without one the name is excluded and listed.
- **No price levels.** An adjusted price is rescaled by every later corporate action, so it is
  refused as a token (`token_not_invariant`).
- **Synthetic stays synthetic.** Every made-up panel and summary says so. It is not evidence
  about a market.

## Commands

```sh
tessera trading panel synth --seed 7 --out panel.json
tessera trading panel universe --panel panel.json --security-types types.json --session 2026-01-05
tessera trading panel check-invariance --panel panel.json
tessera trading panel check-invariance --panel panel.json --against later.json --session 2026-01-05
```

`synth` takes `--sessions`, `--names` and `--arm favourable|uninformative`, and never overwrites a
file. `universe` prints one session's members, weights and exclusion counts. `check-invariance` adds future events to the panel, or compares it with a later delivery
given by `--against`; `--seed` checks a synthetic panel without a file. Exit 0 is success, 1 a
failed check, 2 a refusal.

All refuse with `trading_module_disabled` unless the Trading module is enabled on the instance at
`--state-dir` (before the action; default `$TESSERA_STATE_DIR` or `.`). They read and write only
the files you name.
