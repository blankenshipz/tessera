# Testing a stage entrypoint before a paid run

`tessera_control.stage_entrypoint_harness` runs a campaign stage's command on a tiny fixture and
checks the exit code and the declared outputs. An experiment repository calls it from its own
tests, so a broken command, a missing output or an oversize file is found in seconds on a laptop
instead of after provisioning. It uses only the standard library and does not import pytest.

## The contract it mirrors

- Inputs are read-only: one input at `/inputs`, several at `/inputs/<name>`.
- Outputs are written under `/outputs`, which is also the working directory. A declared output
  `path` is relative to it. Salad accepts only flat names (no sub-directories), at most 16 files
  and 16 MiB in all; local Docker has no such file limit.
- The stage has no network. The argv and `env` are the ones the stage declares.
- There is no separate output manifest file. Each declared output must exist, be a regular file
  and stay within its `max_bytes`. An output that carries JSON (a `.json` path, a JSON media type
  or kind `metrics`) must also parse.
- On Salad, `/inputs`, `/inputs-public` and `/outputs` in the argv (whole, or after `--name=`) are
  rewritten to the workload's directories. The stand-in mode does the same rewrite for `/inputs`
  and `/outputs`. A path hard-coded inside a script or config file is not rewritten in either.

## Two modes

- Local stand-in (no `image`): runs the command as a subprocess with the same argv and env, with
  `/inputs` and `/outputs` mapped to temporary directories. Needs no docker. It does not prove the
  image has the right dependencies.
- Docker (`image` given): `docker run --rm --network none` with a read-only root, dropped
  capabilities, read-only input mounts and a writable `/outputs`, as the current user. Use it in a
  separate, opt-in job. `docker_run_argv` builds the command without running docker.

## Example

```python
from pathlib import Path

from tessera_control.stage_entrypoint_harness import (
    assert_stage_ok,
    run_stage_entrypoint,
    ExpectedOutput,
)


def test_stage_runs_on_fixture(tmp_path):
    result = run_stage_entrypoint(
        ["python", "-m", "mypkg.stage", "--in=/inputs", "--out=/outputs"],
        inputs={"data": Path("tests/fixtures/tiny")},
        outputs=[ExpectedOutput(path="metrics.json", max_bytes=100_000, kind="metrics")],
        work_dir=tmp_path,
        preflight=True,
        timeout_seconds=180,
    )
    assert_stage_ok(result)
```

To test exactly the stage the campaign spec declares, build the run from the stage entry
(a plain dict from the spec JSON):

```python
import json
from tessera_control.stage_entrypoint_harness import run_and_check, spec_from_stage

stage = next(s for s in json.load(open("campaign.json"))["stages"] if s["key"] == "train")
run_and_check(spec_from_stage(stage), inputs={"data": fixture_dir}, work_dir=tmp_path)
```

`spec_from_stage` keeps the stage's `argv`, `env` and `outputs`; pass `image=stage["image"]` to
run it in its image. `check_stage_run` returns the problems as plain sentences if you prefer to
assert on them yourself. Extra files in `/outputs` are reported unless `allow_extra_files=True`.

## Preflight runs

A preflight run is the stage's own argv plus extra arguments: `--preflight` by default, or the
spec's `preflight.append_argv`. It is bounded by `preflight.seconds` (default 120) as the stage's
maximum duration. It is signalled by argv and not by an environment variable, because
Salad-adapted stages refuse `env`.

An entrypoint should accept `--preflight` and do a tiny bounded run: read its real inputs, do a
few steps on a small slice, write every declared output, and exit zero. Test it with
`preflight=True` (or `extra_argv=["--preflight"]`), and run again without it to test the normal
path on a tiny fixture. The harness can still pass `env` through for stages that use it.

## Limits

The harness never contacts a provider and proves nothing about a provider's placement, GPUs,
egress rules or timing. A passing test means the command and output shape are right, not that a
campaign will succeed.
