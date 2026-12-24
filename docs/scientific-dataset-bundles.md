# Scientific dataset bundles and group-disjoint splits

A **dataset bundle** describes one dataset made of many files (HDF5, Parquet, CIF, video shards,
zipped Zarr) with one small manifest. A **group split lock** freezes which groups of related records
belong to which split, and refuses a split that puts one group on both sides.

This is a Python library contract. There is no API route, CLI command, MCP tool or database table
for it yet, and no campaign gate calls it.

| Module | Contents |
| --- | --- |
| `dataset_bundle_models.py` | Closed models, limits and the bundle codes |
| `dataset_bundles.py` | Manifest digest, member verification, validator binding |
| `group_splits.py` | Group locks, overlap report, generic check |

## Relation to snapshots and large artifacts

- [Dataset snapshots](dataset-snapshots.md) stay the format for one strict CSV of up to 4 MiB and
  10,000 rows, which core parses itself. Their format and digests are unchanged.
- [Large artifacts](large-artifacts.md) hold bytes of any kind. A bundle is not a second blob store:
  it names files by path, sha256 and size, and the caller supplies a reader for their bytes. No
  reader over the large-artifact store is included.

## The manifest

`DatasetBundleManifest` is a closed model: unknown fields are refused.

| Part | Contents |
| --- | --- |
| Identity | `version`, a namespaced `schema_id` such as `materials.structures`, `schema_version` |
| `members` | `path`, `sha256`, `size`, `media_type`, `role` (`data`, `index`, `metadata`, `report`) |
| `record_index` | The path of the one NDJSON member with the `index` role |
| Units and frames | `units`, `frames` (an acyclic tree) and `clock_source` |
| `provenance` | Source, licence labels, data class, producing attempt, conversion tool digest |
| `counts` | Records, total bytes and records per split |

`bundle_digest` is the sha256 of the canonical manifest: sorted-key compact JSON without a final
newline. Members, units and frames are sorted first, so their declared order does not matter.

Provenance is a declaration. Core does not check the source or licence, and the data class grants no
release. A bundle that names a producing attempt cannot be declared `public`.

Member paths are relative portable ASCII paths. Absolute paths, `..`, backslashes, empty segments,
NUL and paths that differ only in letter case are refused. Zero-byte members are refused too.

Text fields such as units, warnings and selectors must be trimmed and NFC-normalized. Control
characters and characters that draw nothing are refused: every Unicode
`Default_Ignorable_Code_Point` (zero-width characters, variation selectors, Hangul fillers) and blank
symbols such as U+2800. An emoji with a variation selector is therefore refused. So are the Tifinagh
consonant joiner, the Brahmi number joiner, the hieroglyph mirror control and the object placeholder
U+FFFC.

Some marks draw nothing themselves but change their neighbours, and ordinary words need them. A
consonant stacker, such as Khmer U+17D2 or Burmese U+1039, is accepted only after a character and
before a letter of its own script. A Duployan or SignWriting modifier is accepted only after a symbol
it can modify. Anywhere else these marks are refused.

A model instance is never trusted, whether it is passed directly or nested in a mapping: every
bundle function that accepts one validates all its fields again. The group functions read only
`record_id`, `split` and `group_keys` from a record, and check those.

### Zarr

An unpacked Zarr store can hold a million small chunk files, so it is refused. Use one of:

- one zipped member, such as `field.zarr.zip`, with media type `application/zip`;
- a sharded store: `field.zarr/zarr.json` plus 1 to 1,024 members with media type
  `application/vnd.zarr.shard`.

The `zarr.json` at the root of the store is required, and one in a subdirectory does not replace it.
Every `zarr.json` must declare `application/json` or a media type that ends in `+json`.

The shard media type is a declaration. The validator must establish that the bytes really are shards.

### The record index

Each NDJSON line is one record:

```json
{"record_id": "s-1", "members": [{"path": "a.h5"}], "split": "train", "group_keys": {"site": "s1"}}
```

A record must stay on one physical line. A member can also have a `selector`, such as
`{"path": "a.h5", "selector": "/structures/1"}`.

`split` is `train`, `validation`, `test`, `holdout` or `sealed`. `group_keys`, `quality`, `outcome`,
`available_at` and `selector` are optional; core never interprets a selector.

## Two-step verification

1. **Core checks bytes.** `verify_bundle_members(manifest, reader)` checks the size and sha256 of
   every member, then the index: its shape, unique record ids, known members, split labels and
   declared counts. It never opens a scientific format. The result has status `unvalidated`.
2. **A pinned validator checks contents.** It opens the scientific formats in its own isolated stage
   and writes a small `ValidationReport`. `bind_validation` accepts that report only when it has
   status `ok` and names this exact bundle digest and the pinned validator image or script digest.

A reader is a mapping from path to bytes, a function that returns bytes or an iterator of chunks, or
`directory_reader(root)`, which follows no symlinks. Files the manifest does not name are ignored.

A holdout or gate calls `require_validated_bundle`. It trusts no stored result: it recomputes the
binding from the report and hashes every member again.

`bundle_status` is for display. It needs the same binding, report and pinned validator, and returns
`validated` only when the report recomputes to that binding; anything else is `unvalidated`. It
reads no member bytes, so it does not admit a bundle.

```python
from tessera_control.dataset_bundles import (
    bind_validation, directory_reader, require_validated_bundle, verify_bundle_members,
)

reader = directory_reader(bundle_directory)
verify_bundle_members(manifest, reader)
pins = {"pinned_validator": pin, "expected_report_digest": custody_report_digest}
binding = bind_validation(manifest, report_bytes, **pins)
require_validated_bundle(manifest, binding, report_bytes, reader, **pins)
```

### What the binding does not prove

`report_digest` covers every other report field, so an edit is detected. It is not a signature:
whoever can write a report can also digest it. Take the report from the validator stage's custody and
pass the digest recorded there as `expected_report_digest` to `bind_validation`,
`require_validated_bundle` and `bundle_status`. The parameter is optional: without it, a report and
binding forged together are accepted. Core runs no validator and ships none.

## Group-disjoint split locks

Two records can be different files and still leak: polymorphs of one composition, two rollouts in one
home, two views of one scene. The domain package assigns the group keys. Core proves that no group of
an enforced namespace is in two splits.

`build_group_split_lock(records, namespaces)` returns the lock and its report. The lock holds group
ids (namespace and value), not record ids, so more records in a locked group keep it valid.
`verify_group_split_lock` rebuilds the lock from records and requires the same groups in the same
splits.

**A gate must pass `expected_lock_digest`**, the `group_split_lock_digest` recorded when the split was
frozen, kept where whoever supplies the lock cannot change it. A lock is not a signature, and the
enforced namespaces are read from the lock itself. Without the digest, any valid lock that agrees with
the records is accepted: one with an enforced namespace removed, one with its similarity claim removed
or changed, or one rebuilt after records moved between splits.

`required_namespaces` is optional and refuses a lock that does not enforce at least the given
namespaces with `group_lock_namespace_missing`. It catches a removed namespace, but not a lock rebuilt
over other records, so it does not replace the digest.

```python
from tessera_control.group_splits import verify_group_split_lock

verify_group_split_lock(
    lock_bytes,
    records,
    expected_lock_digest=recorded_lock_digest,
    required_namespaces=["site", "home"],
)
```

Groups are compared exactly, including letter case (`Co` is not `CO`). To stop one group from having
two spellings, a group key must also be NFKC-normalized and may not contain repeated spaces or
invisible characters. Such a key is refused, not rewritten, so locked keys are the supplied keys:
write `TiO2`, not `TiO₂`. This applies to every supplied key, enforced or not. Different visible
characters that look alike, such as Latin and Cyrillic `a`, are different groups; the domain package
must prevent them.

A record without a required
key is refused, not skipped. A dataset whose records are all in one split passes, because nothing
crosses; read `split_records` in the report when a gate needs particular splits.

### The overlap report

The report is canonical JSON: the same records give identical bytes in any order. It lists, for each
enforced namespace, the number of crossing groups and their records, and the first 100 crossing groups
in ascending order with their record count per split. `crossings_not_listed` is the number left out.
Then come the totals, the verdict (`disjoint` or `refused`) and `assignment_digest`, which identifies
the record ids, splits and group keys it measured.

`unenforced_namespaces` lists every namespace that the records supply but the caller did not enforce,
with its records, groups and crossing groups. It is information only: a crossing there does not
change the verdict or the totals. Read it to find a namespace that should have been enforced. When
such a namespace has more than 200,000 groups, `groups` and `crossing_groups` are `null`, which means
not measured. The lock does not contain unenforced namespaces.

For keys from a similarity algorithm, pass a `SimilarityClaim` with the algorithm, version, threshold
and the namespaces it produced. The lock and report record the claim without checking it. The report
then states the measured overlap and does not claim zero contamination.

### The generic check

`check_group_disjoint_split` returns pass or refuse, with the code, report and lock. A module cannot
require it yet: the list of required checks in `research_checks.py` is closed and does not contain
`group_disjoint_split`.

## Limits

| Limit | Value |
| --- | --- |
| Members per bundle | 2 to 4,096, each at least 1 byte |
| Canonical manifest | 2 MiB |
| Member path | 512 characters |
| Record index | 64 MiB, 1,000,000 records, 64 KiB per line |
| Shards per Zarr store | 1,024 |
| Members and group keys per record | 64 and 32 |
| Group key | 200 characters |
| Validation report | 64 KiB, 64 warnings |
| Enforced namespaces | 16 |
| Supplied namespaces that are not enforced | 32 |
| Groups per lock, over all namespaces | 200,000 |
| Canonical lock | 64 MiB |
| Overlap report | 8 MiB, 100 listed crossings per enforced namespace |

## Refusal codes

Bundle functions raise `BundleRefused` and group functions raise `GroupSplitRefused`. Both carry a
stable `code` and a short `detail`.

| Code | Meaning |
| --- | --- |
| `manifest_malformed`, `manifest_too_large`, `manifest_not_canonical` | The manifest is not valid, bounded canonical JSON |
| `bundle_digest_mismatch` | The manifest is not the expected bundle |
| `member_path_unsafe`, `member_path_duplicate` | A path is unsafe, or repeats or contains another |
| `zarr_unpacked` | A Zarr store is neither zipped nor sharded, or lacks JSON metadata at its root |
| `index_member_missing`, `index_member_invalid` | The index reference does not name the one NDJSON index member |
| `count_mismatch` | Declared counts disagree with each other or with the index |
| `member_missing`, `member_unreadable` | A member is absent, or is a symlink, special file or failed read |
| `member_size_mismatch`, `member_digest_mismatch` | A member is truncated, too long or has other bytes |
| `index_too_large`, `index_malformed`, `index_split_unknown` | The index exceeds a limit, or a line is invalid |
| `index_record_duplicate`, `index_member_unknown` | A record id repeats, or a locator names no member |
| `report_malformed`, `report_too_large`, `report_digest_mismatch` | The report is invalid, or changed after it was digested |
| `report_bundle_mismatch`, `report_count_mismatch` | The report is for another bundle, or saw other counts |
| `validator_digest_mismatch` | The validator is not the pinned one |
| `validation_failed` | The validator reported `failed` |
| `bundle_unvalidated` | No binding or report was given |
| `binding_malformed`, `binding_bundle_mismatch`, `binding_report_mismatch` | The binding is invalid, or pins another bundle or report |
| `group_overlap` | A group is in more than one split; the exception carries the report |
| `group_key_missing`, `group_key_malformed`, `group_split_unknown` | A record lacks a required key, or has an invalid key or split |
| `group_record_malformed`, `group_record_duplicate` | A record is invalid or its id repeats |
| `group_records_empty`, `group_records_too_many`, `group_limit_exceeded` | There are no records, or too many records, groups or unenforced namespaces |
| `group_namespaces_invalid`, `group_similarity_invalid` | The enforced namespaces or the similarity claim are invalid |
| `group_lock_malformed`, `group_lock_too_large` | The lock is invalid or exceeds its limit |
| `group_report_too_large` | The overlap report exceeds its byte limit |
| `group_lock_digest_mismatch`, `group_lock_mismatch` | The lock is not the expected one, or the records hold other groups |
| `group_lock_namespace_missing` | The lock does not enforce a namespace that the caller requires |
