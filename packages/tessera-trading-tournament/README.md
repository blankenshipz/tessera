# tessera-trading-tournament

The forward paper-season record and the paper action boundary of the **Trading** platform of
Tessera. It is a separate distribution; a `tessera-control` install never includes it.

It places no live order, ships no broker connector, moves no money and opens no network
connection. A season is descriptive: every output carries
`evidence_class: "live_paper_descriptive"`, and nothing here promotes a model.

| Module | What it does |
|---|---|
| `season_ledger` | One append-only, hash-chained SQLite file per season |
| `gate_card` | What the season asks, pinned by digest before day one |
| `freeze` | Contestants by their settings, and fingerprints of an adaptive one's daily updates |
| `commitments` | Forecast files committed before the daily cutoff |
| `daily_scores` | Each entry's rank correlation with the day's outcomes |
| `eligibility` | 95% of the universe covered on 90% of the season's days that were not voided |
| `void_days` | Voids a day for everyone, on data checks alone and before it is scored |
| `median_reference` | The median of the frozen contestants, as a reference line |
| `monitors` | The planned test, a stop monitor and the rollback detector |
| `paper`, `orders` | Paper execution at the next open, and the order log |
| `capital_boundary` | What must hold before a model version may act, on paper |

## Choices to know about

- **Paper is the only mode.** A `live` request is refused (`live_mode_not_available`). A paper
  action also needs the operator's kill switch file to be absent, an amount within the operator's
  cap, and core records showing that the model version passed its research gates.
- **Paper execution is arithmetic.** It simulates long, unlevered plans with the plan's own cost
  model. It has no command; use it from Python.
- **The ledger's clock decides.** No event time is taken from the caller. A file that arrives at or
  after the cutoff is recorded as `missed_cutoff` and is no entry for that day.
- **A changed setting is a new contestant** at day zero. Late starts and missed days count against
  eligibility.
- **Forecast files.** A season pins one format when it is registered: `rows` (a name and a
  forecast), or `tessera-trading-forecast-v1` with one target and horizon, scored on its
  `rank_score`. A forecast file marked synthetic is refused.
- **Monitors.** The stop monitor can stop a contestant, never promote one. Rollback calibration
  refuses (`calibration_insufficient`) when it has too few seasons for the false-alarm rate asked.
- **A cut-off ledger.** The chain shows edited, removed or reordered rows, but not that the newest
  ones are missing. Record the head elsewhere and pass it back with `--expected-head`.

## Commands

```sh
tessera trading tournament season register s1 --card card.json --universe names.json --schedule days.json
tessera trading tournament season contestant s1 --label A --settings a.json
tessera trading tournament season start s1 --card card.json
tessera trading tournament commit s1 --contestant <id> --date 2026-01-05 --file forecast.jsonl --universe names.json
tessera trading tournament score s1 --date 2026-01-05 --outcomes outcomes.jsonl
tessera trading tournament status s1 --expected-head head.json
```

`season update` fingerprints an adaptive contestant's daily update and `season void` voids a day.
`days.json` is a list of `{"trading_date", "cutoff"}`. The ledger is kept at
`<data_root>/tournament/<season_id>/ledger.sqlite`, outside the control database.

Every command refuses with `trading_module_disabled` (exit 2) unless the Trading module is enabled
on the instance at `--state-dir` (given after `tournament`; default `$TESSERA_STATE_DIR` or `.`).
