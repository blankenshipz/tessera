# tessera-trading-policy

A multi-period policy engine for the **Trading** platform of Tessera. It turns direct-horizon
forecasts, a trailing risk estimate, uncertainty and trading cost into one long-only plan per
period. It is a separate distribution; a `tessera-control` install never includes it.

It plans on paper only. There is no live mode, no broker client and no network code. Fills in a run
are simulated and labelled so. It uses the standard library, `tessera-trading` and
`tessera-trading-book`. `tessera-trading-forecast` is optional, for reading a forecast file.

| Module | What it does |
|---|---|
| `spec` | Every setting, validated and covered by one digest |
| `inputs` | Forecast rows, trailing returns and past outcomes of one decision; refuses later data |
| `returns_map` | Expected return and uncertainty per planning period |
| `risk_model` | One-factor covariance from trailing returns |
| `objective`, `optimizer` | The planning problem and its deterministic solver |
| `scenarios` | Seeded scenarios with the forecast as their mean, and candidate plans valued on them |
| `bands` | No-trade bands that widen with uncertainty |
| `schedule` | TWAP or VWAP slices under a participation cap; intent only |
| `planner` | `PolicyPlanner`, which implements the book's `Planner` and returns its `ApprovedPlan` |
| `runner` | Hash-chained decision records, and the comparison with two baseline books |
| `synthetic` | A made-up tape with a planted edge |

## Use

```python
planner = PolicyPlanner(load_policy_spec("spec.json", expected_digest=PINNED))
plan = planner.plan(DecisionInputs(as_of, rows, history), planning_state, book_limits)
planner.decisions[plan.period].solver.status  # "solved"
```

```sh
tessera trading policy --state-dir <state> compare --seed 0            # needs the module enabled
python -m tessera_trading_policy.cli policy compare --seed 0           # standalone, no instance
```

The command prints JSON for the policy, rank-buffer and do-nothing books on one synthetic tape. It
shows that the engine works. It is no evidence about a market.

The objective, the settings, what falls back to holding and the limits of the method are in
[the policy engine guide](../../docs/trading-policy-engine.md).
