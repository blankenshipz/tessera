# tessera-trading-snapshot

As-of snapshots and the checks on them for the Tessera Trading module (Trading platform only).
Standard library only, deterministic and descriptive: no output is a pass, a fail or a gate
verdict, and nothing here places an order, moves money or changes a limit.

| Module | What it produces |
|---|---|
| `freeze` | The latest vintage of each input known at the cut, its ages, and one sha256 digest. |
| `delays` | The live snapshots rebuilt under the delays recorded live, and any difference. |
| `nudge` | How far a forecast moves when inputs move within their past revisions. Synthetic. |
| `attribution` | A forecast change split into new data, revisions and weight updates, in that order. |
| `gap` | Realized over predicted return, and whether the gap grows with ensemble disagreement. |
| `margins` | A proposed planning margin from planned and actual positions. Never applied. |

Each module's docstring gives its input fields and exact definitions.

```
tessera trading snapshot freeze|rebuild|nudge|attribution|gap|margins --input FILE
```

The command refuses with `trading_module_disabled` (exit 2) unless the trading module is enabled
on the instance named by `--state-dir`.

Things to know:

- Floors, tolerances, quantiles, minimum counts and the like are required. None has a default. The
  `scale` of the nudge test (`absolute` or `relative`) is required too.
- Times either all have an offset or all lack one. `known_at` needs a time of day.
- A snapshot can be replayed only if it was frozen with `delays`. A delay that was not recorded is
  refused, never taken as zero.
- `freeze` refuses a release number that falls as `known_at` rises. It ignores a `known_to` after
  the cut, but refuses one it cannot place in time, which might be a withdrawal before the cut.
- `attribution` refuses two snapshots with different cut leads or delays, because an input missing
  for that reason would look withdrawn. An entity new in the current snapshot may add its delay.
- `gap` leaves the relation to disagreement unknown with fewer than `min_periods` periods (3 or
  more). `total_ratio` covers only the periods whose own ratio is defined.
- `margins` refuses a period whose `planned` and `plan.target_weights` differ.
- `nudge` and `attribution` take any Python callable. From the command line they run only the
  linear forecast described in the input file.

## Forecast callables

- For `nudge_test` the forecast is `forecast(inputs)`. For `attribute_change` it is
  `forecast(inputs, weights)`, with the weights passed through untouched.
- `inputs` is the snapshot's list of inputs, each a dict with its value and ages, ordered by entity
  and then event time. It is not the manifest: there is no `as_of`, `delays` or digest in it.
- The forecast returns a number, a list or tuple of numbers, or a dict of numbers by name. They must
  be Python `int` or `float`. An array or a `float32` is refused as `forecast_invalid`, so convert
  first, for example with `.tolist()`.
- Every forecast is run twice on the same inputs and must repeat exactly.

## What the nudge test tries

It moves everything to its low and high ends, then each family alone, then each input alone. From
those results it builds corners: everything at once, each at the end that raised the forecast most,
then each at the end that lowered it most. So a forecast of GDP minus CPI is also tried with GDP up
and CPI down. `max_movement` and `barely_moves` cover all of these and any random draws.

The corners reach the largest movement within the ranges for a linear forecast, and for any sum of
one-input terms that each only rise or only fall. When inputs interact it can be missed, so
`barely_moves` is evidence and not proof. The result is always labelled synthetic.

There are at most `2 + 2 * families + 2 * inputs + 4 * components + draws` nudges, each running the
forecast twice unless it equals an earlier one. `single_inputs=False` leaves out the single inputs
and their corners when that is too slow, and the result records it. Inputs of one family that
cancel are then not separated.

## Evidence classes

Live, replay and revised data are never pooled.

- `gap` and `margins`: once one period declares an `evidence_class`, all must declare the same one.
  From the command line the record always has a class, so every period must declare it.
- Vintage `rows` on the command line declare a class all or not at all, and it must be the record's.
  This includes rows after the cut.
- `nudge` takes `snapshot_evidence_class`, and `attribution` takes `previous_evidence_class` and
  `current_evidence_class` (both or neither). They must agree with each other and with the record.

The limit: a snapshot has no evidence class inside, because a live snapshot and its faithful replay
must have the same digest. If these optional fields are left out, or the rows declare nothing, a
mismatch cannot be seen and the class on the record is the caller's word. The Python functions
`freeze`, `rebuild`, `replay` and `revision_ranges` do not read classes at all.
