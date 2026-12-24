# tessera-materials-lab

Records for wet-lab synthesis and characterization: protocols, batch requests, item
reconciliation, XRD interpretations and property assays. Pure Python.

**This package never controls an instrument.** It has no driver, no network client and no
command field. A field whose name looks like an instrument, robot or actuator command is refused.
A batch request is a document for a laboratory to review, and that laboratory's own safety review
still applies.

```
pip install ./packages/tessera-materials ./packages/tessera-materials-structures \
    ./packages/tessera-materials-lab
```

## Requesting work

```python
request = require_released_batch(value, protocol=protocol, policy=hazard_policy)
```

Call this before a request leaves the instance. It refuses unless:

* every planned item carries a current, passing hazard screen that is reproduced under the policy
  the protocol pins, and that covers every element of the target phase;
* an `OwnerReleaseRecord` releases exactly this batch, by digest, and is in force;
* the batch pins this protocol, by digest, and the same laboratory.

The schema itself already refuses a missing or failed screen and a missing release.

## Reconciling results

Each planned item gets exactly one state:

| State | Identified phases |
|---|---|
| `not_attempted`, `synthesis_failed`, `inconclusive` | none |
| `wrong_phase` | one or more, none of them the target |
| `mixed_phase` | two or more |
| `target_phase` | the target only |

`reconcile_batch(request, protocol, entries)` takes all entries at once. `open_reconciliation`
and `.settle(entry)` take them one by one. A state is final. A missing, repeated or unknown item
and an invalid state are refused. States that identify a phase need an XRD interpretation or
another characterization file. `.summary()` gives the counts, the open items and the digests of
the batch and protocol.

## XRD interpretations

`XRDInterpretation` stores the pattern digest, instrument settings, fit metrics, identified
phases, interpreter version and any disagreement. Weight fractions may not sum above one. A
flagged disagreement needs notes and a reviewer.

## Property assays

`bind_assay(assay, reconciliation)` accepts an assay only for a phase that was identified:

* no identified phase: refused (`materials_lab_assay_phase_unidentified`);
* `wrong_phase`: must name the phase that was made; naming the target is refused
  (`materials_lab_assay_target_attribution_refused`);
* `mixed_phase`: must name a primary phase, set `mixed_phase_attribution` and list the whole
  mixture (`materials_lab_assay_mixture_undeclared`);
* `target_phase`: binds to the target with its characterization evidence.

Only a `target_phase` assay has `measures_pure_target` true.

## Limits

* Owner releases and laboratory receipts are records, not authentication. The instance must
  check who made them.
* Free text is not inspected for commands.
* The package does not fit patterns or judge whether an interpretation is right.
