# tessera-robotics-datasets

Manifests and checks for robot episodes and human videos, built on `tessera-robotics`. It reads
no media, imports no robot SDK, and sends no command.

Install the packages together from the repository root, since they are resolved by name (`.` is
`tessera-control`):

```
pip install . ./packages/tessera-robotics ./packages/tessera-robotics-datasets
```

## Contents

* `EpisodeManifest`: embodiment, streams, action representation, events and group ids of one
  episode. `canonical_digest()` is the sha256 of its canonical JSON. Event `metadata` keys and values
  must be valid UTF-8, and a generated scene cannot name its own capture session as its source.
* `HumanVideoManifest`: camera streams only. It refuses robot actions, needs a consent record and
  a licence id, and accepts hand motion only when each track states `inferred: true`.
* `check_episode_sync(episode)`: a `SyncCheckReport` covering timestamp order, stream alignment,
  frame counts, dropped frames, jitter, event bounds and intervention pairing.
* `build_dataset_group_index(manifests)`: group keys for one split.

```python
from tessera_robotics import check_group_disjointness
from tessera_robotics_datasets import build_dataset_group_index

report = check_group_disjointness(
    build_dataset_group_index(train),
    build_dataset_group_index(evaluation),
    build_dataset_group_index(holdout),
    policy,
    lineage_keys=other_items,
)
```

`other_items` describes items in no split, such as an original capture that a generated scene came
from. A source session that nothing describes fails the check.

## Limits

* The checks read the manifest, not the recording. They do not verify a digest against a file,
  or that a consent record or licence exists.
* Timestamps from different clock domains are compared as declared, without conversion.
  `stats["clock_domains"]` lists them.
* If `timestamps_ns` is only a sample of the frames, its stride is unknown, so gaps of a whole
  number of periods are not reported as jitter.
* A stream that lists fewer than two of its timestamps gets no order or jitter check.
  `timestamps_checked` is then false, and `passed` does not cover those checks.
* `timestamps_checked` can be true for a sample of only two timestamps. `timestamps_complete` is true
  only if every stream lists a timestamp for every frame.
* Group ids are compared exactly, so an id such as `cell_id` must mean the same thing across the
  whole dataset.

## Tests

```
python -m pytest packages/tessera-robotics-datasets
```
