"""Operator limits on cut exports, inline snapshots and stage inputs (``input_limits``).

The defaults keep every earlier bound, message and schema. The end-to-end test runs in a separate
process with the environment set, because the limits are read once, when a process starts.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_chunked_snapshots import _release, _state
from test_code_input_outside_input_limit import _source, _static_spec
from test_execution import _grant_payload, _task, _worker

from tessera_control import (
    campaign_models,
    cut_export_limit,
    input_delivery,
    input_limits,
    research_data_commands,
    snapshot_chunks,
    snapshot_composition,
    snapshots,
    workspace_cli,
)
from tessera_control.campaign_models import GateEvidenceSpec, StageV2, parse_spec, spec_digest
from tessera_control.execution import ExecutionStore
from tessera_control.input_delivery import InputDeliveryStore
from tessera_control.input_limits import InputLimitError, InputLimits
from tessera_control.input_limits import input_limits as read_limits
from tessera_control.snapshot_composition import ComposeSnapshot
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import (
    Conflict,
    NotFound,
    StoreError,
    canonical_digest,
    initialize_state,
)
from tessera_control.workspace import capture_workspace, inventory_digest
from tessera_worker.chunked_inputs import materialize_chunked_snapshot, verify_chunked_authority

MiB = 1024 * 1024
INLINE, EXPORT, STAGE = (
    "TESSERA_MAX_INLINE_SNAPSHOT_BYTES",
    "TESSERA_MAX_CUT_EXPORT_BYTES",
    "TESSERA_MAX_STAGE_DATA_INPUTS",
)

# -- the settings -----------------------------------------------------------------------------


def test_defaults_are_the_earlier_bounds():
    assert read_limits({}) == InputLimits(16 * MiB, 16 * MiB, 8)
    assert read_limits({INLINE: "", EXPORT: "", STAGE: ""}) == InputLimits()
    assert research_data_commands.MAX_EXPORT_BYTES == 16 * MiB
    assert snapshots.MAX_SNAPSHOT_BYTES == 16 * MiB
    assert campaign_models.MAX_STAGE_DATA_INPUTS == 8
    assert snapshot_composition.MAX_COMPOSE_SOURCES == 9


def test_valid_overrides_up_to_the_ceilings():
    env = {INLINE: str(256 * MiB), EXPORT: str(64 * MiB), STAGE: "64"}
    assert read_limits(env) == InputLimits(64 * MiB, 256 * MiB, 64)
    assert read_limits({INLINE: str(32 * MiB)}).max_cut_export_bytes == 16 * MiB


@pytest.mark.parametrize("name", [INLINE, EXPORT, STAGE])
@pytest.mark.parametrize("raw", ["16MiB", "1.5", "lots", " "])
def test_malformed_values_name_the_variable(name, raw):
    with pytest.raises(InputLimitError, match=f"{name} must be a whole number"):
        read_limits({name: raw})


@pytest.mark.parametrize(
    ("name", "raw", "low", "high"),
    [
        (INLINE, 16 * MiB - 1, 16 * MiB, 256 * MiB),
        (INLINE, 256 * MiB + 1, 16 * MiB, 256 * MiB),
        (EXPORT, 0, 16 * MiB, 256 * MiB),
        (EXPORT, 256 * MiB + 1, 16 * MiB, 256 * MiB),
        (STAGE, 7, 8, 64),
        (STAGE, 65, 8, 64),
        (STAGE, -1, 8, 64),
    ],
)
def test_out_of_range_values_name_the_variable_and_range(name, raw, low, high):
    with pytest.raises(InputLimitError, match=f"{name} must lie between {low} and {high}"):
        read_limits({name: str(raw)})


def test_an_export_that_could_not_be_adopted_is_refused():
    with pytest.raises(InputLimitError, match=f"{EXPORT} .* must not exceed {INLINE}"):
        read_limits({EXPORT: str(32 * MiB)})


def _python(code, tmp_path, **env):
    script = tmp_path / "limits_script.py"
    script.write_text(code)
    roots = [str(Path(__file__).parent), *(p for p in sys.path if p)]
    return subprocess.run(
        [sys.executable, str(script), str(tmp_path)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(roots), **env},
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )


@pytest.mark.parametrize(("name", "raw"), [(INLINE, "huge"), (STAGE, "65")])
def test_a_bad_value_stops_the_control_service(tmp_path, name, raw):
    state = tmp_path / "state"
    initialize_state(state)
    code = (
        "from pathlib import Path\n"
        "from tessera_control.api import create_app\n"
        f"create_app(Path({str(state)!r}))\n"
    )
    assert _python(code, tmp_path).returncode == 0
    ran = _python(code, tmp_path, **{name: raw})
    assert ran.returncode != 0 and f"InputLimitError: {name} must" in ran.stderr


# -- stage inputs and composition sources -----------------------------------------------------


@pytest.fixture
def twelve_inputs(monkeypatch):
    monkeypatch.setattr(campaign_models, "MAX_STAGE_DATA_INPUTS", 12)
    monkeypatch.setattr(snapshot_composition, "MAX_COMPOSE_SOURCES", 13)


def _errors(call):
    with pytest.raises(ValidationError) as refused:
        call()
    return refused.value.errors()


def _compose(count):
    sources = [_source(index) for index in range(count)]
    return {"sources": sources, "expected_snapshot_digest": "d" * 64}


def _gate(count):
    return {
        "split_lock_id": "split_1",
        "seed": 1,
        "metrics": [{"name": "m", "value_kind": "x"}],
        "test_inputs": [f"in{index}" for index in range(count)],
    }


def test_the_default_refusals_are_pydantics_own():
    [stage] = _errors(lambda: parse_spec(_static_spec(10, code_input="in0")))
    [compose] = _errors(lambda: ComposeSnapshot.model_validate(_compose(10)))
    for error in (stage, compose):
        assert error["type"] == "too_long"
        assert error["msg"] == "List should have at most 9 items after validation, not 10"
    gate = [e for e in _errors(lambda: GateEvidenceSpec(**_gate(9))) if "test_inputs" in e["loc"]]
    assert gate[0]["msg"] == "List should have at most 8 items after validation, not 9"
    with pytest.raises(ValueError, match=r"outside that limit\) \[type="):
        parse_spec(_static_spec(9)).stages[0]


def test_published_schemas_show_the_limit_in_force():
    assert StageV2.model_json_schema()["properties"]["inputs"]["maxItems"] == 9
    assert ComposeSnapshot.model_json_schema()["properties"]["sources"]["maxItems"] == 9
    tests = GateEvidenceSpec.model_json_schema()["properties"]["test_inputs"]["anyOf"][0]
    assert tests["maxItems"] == 8


def test_more_data_inputs_parse_only_when_configured(twelve_inputs):
    assert len(parse_spec(_static_spec(12)).stages[0].inputs) == 12
    assert len(parse_spec(_static_spec(13, code_input="in0")).stages[0].inputs) == 13
    with pytest.raises(ValueError, match=f"more than 12 data inputs.*{STAGE} sets it"):
        parse_spec(_static_spec(13))
    with pytest.raises(ValueError, match=rf"at most 13 stage inputs.*\({STAGE}\), not 14"):
        parse_spec(_static_spec(14, code_input="in0"))


def test_a_raised_limit_keeps_the_digest_of_a_spec_valid_before(twelve_inputs):
    assert spec_digest(parse_spec(_static_spec(8))) == (
        "b16209b896b214ce4fb1d6c6717d492745224cc30f122d1a6a85932ace204d4f"
    )


def test_the_composition_command_names_a_configured_limit(tmp_path, twelve_inputs):
    state, owner, project = _state(tmp_path)
    store = snapshot_composition.SnapshotCompositionStore(state)
    with pytest.raises(StoreError, match=rf"request\. at most 13 .* \({STAGE}\), not 14"):
        store.compose(owner, project["id"], "k", "d", _compose(14))
    with pytest.raises(StoreError, match=r"request\.$"):
        store.compose(owner, project["id"], "k", "d", _compose(0))


def test_composition_sources_follow_the_stage_limit(twelve_inputs):
    assert len(ComposeSnapshot.model_validate(_compose(13)).sources) == 13
    [error] = _errors(lambda: ComposeSnapshot.model_validate(_compose(14)))
    assert f"at most 13 composition sources ({STAGE}), not 14" in error["msg"]


# -- inline snapshots: adoption, verification, delivery ---------------------------------------


@pytest.fixture
def small_limits(monkeypatch):
    """A raised limit in miniature: 40 bytes inline, whole delivery up to 16, chunks of 8."""
    monkeypatch.setattr(snapshots, "MAX_SNAPSHOT_BYTES", 40)
    monkeypatch.setattr(workspace_cli, "MAX_SNAPSHOT_BYTES", 40)
    monkeypatch.setattr(input_delivery, "WHOLE_DELIVERY_BYTES", 16)
    monkeypatch.setattr(snapshot_chunks, "CHUNK_BYTES", 8)


def _adopt(tmp_path, state, owner, project, files, key="adopt"):
    root = tmp_path / f"source-{key}"
    root.mkdir()
    for name, content in files.items():
        (root / name).write_bytes(content)
    capture = capture_workspace(root)
    digest = inventory_digest(capture.inventory)
    return SnapshotStore(state).adopt_snapshot(owner, project["id"], key, digest, capture)[1]


def test_adoption_over_a_configured_limit_names_it(tmp_path, small_limits):
    state, owner, project = _state(tmp_path)
    with pytest.raises(StoreError, match=rf"byte bound \(limit 40 bytes, {INLINE}\)\."):
        _adopt(tmp_path, state, owner, project, {"a": b"x" * 41})
    assert input_limits.inline_limit_note(16 * MiB) == ""


def test_workspace_refusals_name_a_configured_limit(tmp_path):
    (tmp_path / "a").write_bytes(b"x" * 9)
    with pytest.raises(ValueError, match="^file exceeds byte limit: a$"):
        capture_workspace(tmp_path, max_file_bytes=8)
    with pytest.raises(ValueError, match="^file exceeds byte limit: a NOTE$"):
        capture_workspace(tmp_path, max_file_bytes=8, limit_note=" NOTE")
    with pytest.raises(ValueError, match="^workspace total byte limit exceeded NOTE$"):
        capture_workspace(tmp_path, max_total_bytes=8, limit_note=" NOTE")


def test_a_snapshot_over_a_lowered_limit_is_named_not_called_corrupt(
    tmp_path, small_limits, monkeypatch
):
    state, owner, project = _state(tmp_path)
    adopted = _adopt(tmp_path, state, owner, project, {"a": b"x" * 40})
    store = SnapshotStore(state)
    assert store.verify_snapshot(owner, adopted["id"])["integrity"] == "verified"
    monkeypatch.setattr(snapshots, "MAX_SNAPSHOT_BYTES", 39)
    with pytest.raises(Conflict, match=f"in force \\(39 bytes\\); raise {INLINE}"):
        store.verify_snapshot(owner, adopted["id"])


def _lease(tmp_path, files):
    state, owner, project = _state(tmp_path)
    worker = _worker(state, owner, project["id"], "worker-token")
    snapshot = _adopt(tmp_path, state, owner, project, files)
    _release(state, owner, project["id"], worker["id"], snapshot["id"], snapshot["digest"])
    task = _task(state, owner, project["id"], snapshot["digest"], "First")
    execution = ExecutionStore(state)
    limits = {
        "expected_revision": 0,
        "currency": "USD",
        "monetary_limit_cents": 100,
        "max_concurrency": 1,
    }
    execution.configure_project_execution(
        owner, project["id"], "limits", canonical_digest(limits), limits
    )
    payload = _grant_payload(task, worker, {"id": snapshot["id"]})
    _, grant = execution.issue_execution_grant(
        owner, project["id"], "grant", canonical_digest(payload), payload
    )
    _, lease = execution.acquire_execution_lease(worker, grant["id"], "lease", "lease")
    return state, worker, snapshot, lease


def _deliver(state, worker, lease):
    epoch = lease["epoch"]
    digest = canonical_digest({"expected_epoch": epoch})
    return InputDeliveryStore(state).deliver_inputs(worker, lease["id"], "in", digest, epoch)[1]


def test_a_large_inline_snapshot_reaches_the_worker_in_chunks(tmp_path, small_limits, monkeypatch):
    from tessera_worker import chunked_inputs

    monkeypatch.setattr(chunked_inputs, "CHUNK_BYTES", 8)
    files = {"a.bin": bytes(range(20)), "empty": b"", "z": b"12345"}
    state, worker, snapshot, lease = _lease(tmp_path, files)
    bundle, epoch = _deliver(state, worker, lease), lease["epoch"]
    assert bundle["snapshot"]["delivery"] == "chunked" and "files" not in bundle["snapshot"]
    store = InputDeliveryStore(state)
    verify_chunked_authority(bundle, snapshot["digest"], lease["id"], epoch, worker["id"])
    parent = tmp_path / "staged"
    parent.mkdir(mode=0o700)
    staged = materialize_chunked_snapshot(
        bundle["snapshot"],
        lambda seq: store.read_input_chunk(worker, lease["id"], seq, epoch),
        parent,
        expected_snapshot_digest=snapshot["digest"],
    )
    assert {p.name: p.read_bytes() for p in staged.directory.iterdir()} == files
    for seq in (4, 99):
        with pytest.raises(NotFound):
            store.read_input_chunk(worker, lease["id"], seq, epoch)
    with pytest.raises(Conflict):
        store.read_input_chunk(worker, lease["id"], 0, epoch + 1)


def test_changed_inline_bytes_are_never_delivered_as_the_indexed_ones(tmp_path, small_limits):
    state, worker, snapshot, lease = _lease(tmp_path, {"a.bin": bytes(range(20))})
    bundle = _deliver(state, worker, lease)
    store = InputDeliveryStore(state)

    def tamper(content):
        with snapshot_chunks._connect(state / "tessera.sqlite3") as db:
            db.execute("UPDATE snapshot_files SET content=?", (content,))

    tamper(b"\xaa" * 20)  # same size: the chunk no longer matches the index the worker holds
    chunk = store.read_input_chunk(worker, lease["id"], 0, lease["epoch"])
    assert chunk["sha256"] != bundle["snapshot"]["chunks"][0]["sha256"]
    with pytest.raises(Conflict):  # and a new delivery is refused outright
        _deliver(state, worker, lease)
    tamper(b"\xaa" * 19)
    with pytest.raises(Conflict):
        store.read_input_chunk(worker, lease["id"], 0, lease["epoch"])


def test_a_small_inline_snapshot_is_still_delivered_whole(tmp_path, small_limits):
    state, worker, _snapshot, lease = _lease(tmp_path, {"a.bin": b"x" * 16})
    bundle = _deliver(state, worker, lease)
    assert "delivery" not in bundle["snapshot"]
    assert base64.b64decode(bundle["snapshot"]["files"][0]["content_base64"]) == b"x" * 16
    with pytest.raises(NotFound, match="not delivered in chunks"):
        InputDeliveryStore(state).read_input_chunk(worker, lease["id"], 0, lease["epoch"])


# -- cut export -------------------------------------------------------------------------------


@pytest.fixture
def cut_world(tmp_path, monkeypatch):
    import test_event_bounded_cut as cuts
    import test_research_data_api as api_tests

    monkeypatch.setattr(research_data_commands, "MAX_EXPORT_BYTES", 16 * MiB)  # restored after
    monkeypatch.setattr(research_data_commands, "discover_connectors", lambda: ())

    def build(limit):
        limits = InputLimits(limit, limit, 8) if limit else InputLimits()
        monkeypatch.setattr(cut_export_limit, "operator_input_limits", lambda: limits)
        env, client, owner = api_tests._world(tmp_path)
        row = api_tests._ingest(client, owner, "p1").json()
        path = f"/data/ingests/{row['id']}/run"
        assert api_tests._decide(client, path, row, owner, "r").json()["status"] == "succeeded"
        body = {"connector_id": "local.files", "as_of": "2099-01-01T00:00:00Z"}
        cut, _ = cuts._execute(client, owner, api_tests, body, "1")
        return client, owner, f"/data/cuts/{cut['id']}/export"

    return build


def test_a_configured_export_limit_is_installed_and_named(cut_world, monkeypatch):
    client, owner, path = cut_world(32 * MiB)
    assert research_data_commands.MAX_EXPORT_BYTES == 32 * MiB
    assert client.get(path, headers=owner).status_code == 200
    monkeypatch.setattr(research_data_commands, "MAX_EXPORT_BYTES", 10)
    for url in (path, path.replace("/export", "/availability")):
        refused = client.get(url, headers=owner)
        assert refused.status_code == 409
        assert "cut_too_large" in refused.text
        assert f"exceed {32 * MiB} bytes ({EXPORT})" in refused.text


def test_the_default_export_refusal_is_unchanged(cut_world, monkeypatch):
    client, owner, path = cut_world(None)
    assert research_data_commands.MAX_EXPORT_BYTES == 16 * MiB
    monkeypatch.setattr(research_data_commands, "MAX_EXPORT_BYTES", 10)
    assert "dated-rows snapshots must be inline (16 MiB)" in client.get(path, headers=owner).text


def test_a_missing_export_bound_stops_startup(monkeypatch):
    monkeypatch.delattr(research_data_commands, "MAX_EXPORT_BYTES")
    with pytest.raises(RuntimeError, match="MAX_EXPORT_BYTES is gone"):
        cut_export_limit.install_cut_export_limit(32 * MiB)


def test_the_owner_cli_reads_a_whole_export_and_bounds_other_replies():
    from tessera_control.research_owner_cli import _response_bounds

    assert _response_bounds("GET", "/data/cuts/dreq_1/export") == (300, 33 * MiB)
    assert _response_bounds("GET", "/data/cuts/dreq_1/availability") == (30, 8 * MiB)


# -- end to end, in a process started with the settings ---------------------------------------

END_TO_END = """
import json, os, sys
from pathlib import Path
import test_event_bounded_cut as cuts
import test_research_data_api as api_tests
from tessera_control import research_data_commands, workspace_cli
from tessera_control.availability import snapshot_available_at
from tessera_control.campaign_models import parse_spec
from tessera_control.dated_rows import DatedRowLog
from tessera_control.input_delivery import WHOLE_DELIVERY_BYTES
from tessera_control.snapshot_composition import SnapshotCompositionStore, composed_inventory
from tessera_control.store import _connect, canonical_digest
from tessera_control.workspace import inventory_digest
from test_code_input_outside_input_limit import _static_spec
import argparse

tmp = Path(sys.argv[1]) / "w"
tmp.mkdir()
research_data_commands.discover_connectors = lambda: ()
env, client, owner = api_tests._world(tmp)
# Few rows with long text values: over 16 MiB without a slow parse.
# (local.files reads at most 16 MiB per file, so the rows arrive in two.)
names = ["one.csv", "two.csv"]
for part, name in enumerate(names):
    lines = ["entity,field,event_time,value"]
    lines += [f"s{part}_{i},note,2026-01-02T21:00:00Z,{'x' * 4000}" for i in range(2150)]
    (tmp / "files" / name).write_text("\\n".join(lines) + "\\n")
row = api_tests._ingest(client, owner, "p1", request={"paths": names}).json()
ran = api_tests._decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1").json()
assert ran["status"] == "succeeded", ran
body = {"connector_id": "local.files", "as_of": "2099-01-01T00:00:00Z"}
cut, done = cuts._execute(client, owner, api_tests, body, "1")
assert done["status"] == "succeeded", done
exported = client.get(f"/data/cuts/{cut['id']}/export", headers=owner)
assert exported.status_code == 200, exported.text[:500]
total = sum(item["size"] for item in exported.json()["files"])
assert WHOLE_DELIVERY_BYTES < total <= 32 * 1024 * 1024, total

root = tmp / "cut"
root.mkdir()
for item in exported.json()["files"]:
    (root / item["relative_path"]).write_text(item["content"], encoding="utf-8", newline="")


def cli(*args):
    import contextlib, io
    parser = argparse.ArgumentParser()
    workspace_cli.add_workspace_commands(parser.add_subparsers())
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert workspace_cli.run_workspace(parser.parse_args(["workspace", *map(str, args)])) == 0
    return json.loads(out.getvalue())


review = cli("inventory", "--root", root)
state = ["--state-dir", env.state]
adopted = cli("adopt", "--root", root, *state, "--project-id", env.project["id"],
              "--expected-digest", review["digest"], "--idempotency-key", "k")
verified = cli("verify", *state, "--snapshot-id", adopted["id"])
assert verified["integrity"] == "verified" and verified["total_bytes"] == total
assert "chunked" not in verified
with _connect(env.state / "tessera.sqlite3") as db:
    assert snapshot_available_at(db, adopted["id"]) == "2099-01-01T00:00:00Z"

spec = parse_spec(_static_spec(12))
assert len(spec.stages[0].inputs) == 12
entries = adopted["manifest"]["entries"]
small = env.snapshot_id
sources = [{"name": "cut", "kind": "snapshot", "snapshot_id": adopted["id"],
            "expected_digest": adopted["digest"]}]
rows = [(f"cut/{e['relative_path']}", e["sha256"], e["size"], "imported_unverified")
        for e in entries]
store = SnapshotCompositionStore(env.state)
other = store.get_snapshot(env.owner, small)
for index in range(11):
    sources.append({"name": f"in{index}", "kind": "snapshot", "snapshot_id": small,
                    "expected_digest": other["digest"]})
    rows += [(f"in{index}/{e['relative_path']}", e["sha256"], e["size"], "imported_unverified")
             for e in other["manifest"]["entries"]]
payload = {"sources": sources,
           "expected_snapshot_digest": inventory_digest(composed_inventory(rows))}
status, composed = store.compose(env.owner, env.project["id"], "c", canonical_digest(payload),
                                 payload)
assert status == 201 and len(composed["composition"]["sources"]) == 12
assert store.verify_snapshot(env.owner, composed["id"])["integrity"] == "verified"
print("END-TO-END OK", total)
"""


def test_a_cut_over_16_mib_is_exported_adopted_verified_admitted_and_composed(tmp_path):
    ran = _python(
        END_TO_END, tmp_path, **{INLINE: str(32 * MiB), EXPORT: str(32 * MiB), STAGE: "12"}
    )
    assert ran.returncode == 0, ran.stderr[-3000:]
    assert "END-TO-END OK" in ran.stdout


def test_the_same_cut_is_refused_at_the_default(tmp_path):
    ran = _python(END_TO_END, tmp_path)
    assert ran.returncode != 0
    assert "cut_too_large: dated-rows snapshots must be inline (16 MiB)" in ran.stderr


def test_configured_schemas_publish_the_configured_limit(tmp_path):
    code = (
        "import json\n"
        "from tessera_control.campaign_models import StageV2\n"
        "from tessera_control.snapshot_composition import ComposeSnapshot\n"
        "print(json.dumps([StageV2.model_json_schema()['properties']['inputs']['maxItems'],"
        "ComposeSnapshot.model_json_schema()['properties']['sources']['maxItems']]))\n"
    )
    ran = _python(code, tmp_path, **{STAGE: "20"})
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout) == [21, 21]
