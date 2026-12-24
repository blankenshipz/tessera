# tessera-trading-stress

Replay stress, fault injection and fragility checks for the policy engine of the Tessera Trading
module (Trading platform only). Standard library only, seeded and deterministic. Every output is
labelled `synthetic` or `resampled`; none is a gate verdict, and nothing here places an order.

| Module | What it does |
|---|---|
| `tape` | Dated cross-sections of returns or prices. Nothing dated 2023 or later is accepted. |
| `blocks` | Joint resampling of a return tape in multi-week blocks. |
| `scenarios` | March 2020, the 2022 rate shock, tripled costs and surprise days, pinned by digest. |
| `faults` | Stale data, missing prices and runaway trading. |
| `runner` | Runs a policy, guard and kill switch, and fails any that stay silent on a fault. |
| `fragility` | Moves each setting by 20% down and up and marks what breaks. |
| `record` | The canonical record and its sha256. |
| `reference` | A stand-in engine for the command line. It is not the Trading policy engine. |

The engine is reached through three callables, described in `runner`:

```python
engine = Engine(policy, guard, kill_switch)  # or a function returning a fresh Engine
result = run_fault(StaleData(seed=7), tape, engine)
result.outcome, result.reasons  # ("failed", ("guard_did_not_fire", ...)) if the guard stays silent
```

A fault passes only when the guard and the kill switch do something they did not do on the same
sessions of a clean run, so use a tape that is calm enough for the clean run to be quiet. By
default any new guard reason counts. To demand the right one, or a prompt one, set
`expect_reasons` and `max_sessions_to_fire`, on `run_fault` or on a fault in a bundle.

```
tessera trading stress run --input FILE [--library-digest SHA256] [--state-dir DIR]
```

The command runs the stand-in engine and prints the canonical record: exit 0 when nothing failed, 1
when a run in it failed, 2 when refused. It refuses with `trading_module_disabled` unless the
trading module is enabled on the instance at `--state-dir` (default `$TESSERA_STATE_DIR` or `.`);
`python -m tessera_trading_stress.cli` checks the same.

A bundle with a scenario library needs `--library-digest`: the digest noted when the library was
pinned, kept outside the bundle. A digest inside the bundle does not replace it. Add `scored_days`
(rows of date, score and optionally fold) to the bundle to have the surprise rule run again on
them. Without them, the surprise days are only as good as the digest you kept, and the record says
which of the two checks was made in `surprise_check`.
