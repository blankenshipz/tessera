# tessera-materials-surfaces

Read-only surfaces over the evidence of the Tessera Materials packages: seven reads, each as a
route, an MCP tool and a command. They decide nothing, run no calculation, write no state and
control no instrument.

```
pip install ./packages/tessera-materials ./packages/tessera-materials-structures \
    ./packages/tessera-materials-cascades ./packages/tessera-materials-lab \
    ./packages/tessera-materials-surfaces
```

## Surfaces

| Name | Shows |
|---|---|
| `structures` | Structures, disorder groups, ordered-approximation parents, polymorph and duplicate groups |
| `hull-claims` | Hull, stability and novelty claims with method, reference set, corrections and uncertainty |
| `hazard-screens` | Hazard screens, and whether each passes the gate now |
| `holdout-splits` | Whether each split is disjoint by chemical system, polymorph group and parent framework |
| `cascade-runs` | Cascade levels, risks, and promotion decisions checked against the locked rule |
| `lab-reconciliations` | Batch item states, XRD interpretations and phase-bound assays |
| `plugins` | Installed Materials packages, versions and load errors |

* **REST:** `GET /materials/surfaces/<name>`.
* **MCP:** `tessera_materials_<surface>`, with `_` for `-`, for example
  `tessera_materials_hull_claims`. The tools take no arguments and need the `data:read` scope.
* **CLI:** `materials <surface> --owner-header FILE`, under the `tessera` command. To run it alone:
  `python -m tessera_materials_surfaces.cli materials <surface> --owner-header FILE`.

Every surface refuses with `materials_module_disabled` until the owner enables the Materials
module on the instance. A route answers 409, a tool returns `{"error": {"code", "detail"}}`, and
a command prints the code and exits 2.

The package declares `tessera.module.routers`, `tessera.module.mcp_tools` and
`tessera.module.cli` entry points. A Tessera version that does not load these groups serves none
of the routes, tools or `tessera` commands.

## Where the records come from

The operator publishes a record by copying its JSON file into
`<data_root>/materials-records/<kind>/`. `<kind>` is a surface name other than `plugins`, or
`hazard-policies` for the policy that `hazard-screens` checks against. The hazard policy and
cascade spec digests come from the locked plan, so a published file cannot choose what it is
judged by.

Each record is validated again by the package that defines it, and verdicts are recomputed. A
record that fails is listed with `state` `invalid` and a `code`, without its content.

## Limits

* A read lists at most 200 records of a kind and sets `truncated` when there are more.
* A level 4 promotion is reported as `clearance_not_checked`: its hazard evidence and owner
  release are not in the record.
