# tessera-trading-evaluation

Honest-evaluation views and factor controls for the Tessera Trading module (Trading platform
only). Standard library only, deterministic and descriptive: no output is a pass, a fail or a gate
verdict, and nothing here places an order or moves money.

| Module | What it produces |
|---|---|
| `views` | Value-weighted, top 500, net of 10 bps; then equal-weighted; then without the least liquid third. The order is fixed. |
| `factors` | Trailing-only market, sector, size, momentum, reversal and volatility-timed momentum returns. |
| `controls` | Alpha and betas with Newey-West errors. A control that cannot be built is `control_unavailable`. |
| `cohorts` | Top-to-bottom tenth return gap, worst drawdown, IC stability. |
| `relative_skill` | Pairwise skill on the dates and instruments both contestants scored; scores on traded names. |
| `report` | The record, its canonical bytes and sha256, with one evidence class. |

Each module's docstring gives its input fields and exact definitions.

```
tessera trading evaluation views|controls|cohorts|relative-skill|record --input FILE
```

The command refuses with `trading_module_disabled` (exit 2) unless the trading module is enabled
on the instance named by `--state-dir`.

Two things to get right in the input:

- `forward_return` must cover one rebalance period, so consecutive returns do not overlap.
- The controls match a strategy return to factor returns by the session it was *earned* in. Give
  the views a `return_date`, or date the strategy series that way yourself.
