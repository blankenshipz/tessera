"""The published receipt contract, read from receipts the real control plane built.

Every receipt here is produced by the runner and ``build_receipt`` (fake worker, no network) and
read back through ``get_campaign_receipt``, so a change to the receipt's fields or nesting fails
these tests. Only the version 1 receipt is reduced by hand, to the fields that builder wrote.
"""

from __future__ import annotations

import ast
import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from campaign_runner_harness import World, dump, stage_spec
from test_campaign_providers import _v2_chain
from test_campaign_receipt_chaining import _consumer, _submit

from tessera_control import campaign_provider_worker as worker
from tessera_control import campaign_receipt_reader as reader
from tessera_control.campaign_receipt_reader import (
    ReceiptContractError,
    load_receipt,
    load_receipt_chain,
)
from tessera_control.campaign_receipts import RECEIPT_VERSION
from tessera_control.receipt_agent_view import agent_receipt_response
from tessera_control.store import canonical_digest

METRICS = [{"name": "score", "path": "data.json", "json_pointer": "/score"}]
KILLED = 137

# The core fields the contract documents, always present on a version 2 receipt.
TOP_FIELDS = {
    *("version", "campaign_id", "project_id", "spec_digest", "approval", "status", "stop_reason"),
    *("budget", "stages", "lineage", "verdict", "evidence_class"),
}
STAGE_FIELDS = {
    *("stage_key", "provider_id", "runtime", "status", "task_id", "experiment_id", "input"),
    *("output_data_class", "attempts", "stop_results"),
}
ATTEMPT_FIELDS = {
    *("attempt", "status", "failure_class", "provider_id", "runtime", "worker_principal_id"),
    *("trust_policy_digest", "admission_basis", "input_data_class", "grant_id"),
    *("admitted_attempt_id", "operation_id", "run_receipt_digest", "exit_code", "evidence_kind"),
    *("evidence_digest", "manifest_id", "manifest_digest", "hold_cents", "settled_cents"),
    *("settlement_basis", "settlement_final", "measurements", "io"),
}
IO_FIELDS = {
    *("direction", "name", "kind", "media_type", "sha256", "size_bytes", "data_class"),
    *("snapshot_id", "manifest_id", "path", "lineage_node_id"),
}
# What the version 1 builder wrote per stage and attempt.
V1_STAGE_FIELDS = STAGE_FIELDS - {"provider_id", "runtime"}
V1_ATTEMPT_FIELDS = {
    *("attempt", "status", "failure_class", "grant_id", "admitted_attempt_id", "operation_id"),
    *("run_receipt_digest", "exit_code", "manifest_id", "manifest_digest", "hold_cents"),
    *("settled_cents", "measurements"),
}


def _response(world, campaign_id) -> dict:
    return world.env.store.get_campaign_receipt(world.env.owner, campaign_id)


def _run(world, campaign, status) -> dict:
    world.tick_all(campaign["id"])
    assert world.status(campaign["id"]) == status, dump(world, campaign["id"])
    return _response(world, campaign["id"])


def _local_worker(world) -> None:
    world.env.trust()
    worker.register_from_config({"local_docker": {"worker_principal_id": world.env.worker["id"]}})


def _build_single(tmp_path) -> list[dict]:
    world = World(tmp_path)
    spec = world.env.spec()
    stop = [{"metric": "score", "op": "gt", "value": 5}]
    spec["stages"] = [stage_spec(world.env, "s1", metrics=METRICS, stop_when=stop)]
    return [_run(world, world.campaign(spec), "succeeded")]


def _build_stopped(tmp_path) -> list[dict]:
    world = World(tmp_path)
    spec = world.env.spec()
    stop = [{"metric": "score", "op": "gt", "value": 2.5}]
    spec["stages"] = [stage_spec(world.env, "s1", metrics=METRICS, stop_when=stop)]
    return [_run(world, world.campaign(spec), "stopped")]


def _build_chained(tmp_path) -> list[dict]:
    """Two segments: the second campaign's input is named on the first one's receipt."""
    world = World(tmp_path)
    spec = world.env.spec()
    spec["stages"] = [stage_spec(world.env, "s1", metrics=METRICS)]
    first = _run(world, world.campaign(spec), "succeeded")
    output = next(
        i for i in first["receipt"]["stages"][0]["attempts"][0]["io"] if i["direction"] == "output"
    )
    _local_worker(world)
    created = _submit(
        world,
        _consumer(world, output, predecessor="weights"),
        {"weights": first["campaign_id"]},
    )
    world.env.approve(created)
    world.scenarios = [(0, {"data.json": '{"score": 4}'})]
    return [first, _run(world, created, "succeeded")]


def _build_rerun(tmp_path) -> list[dict]:
    """``a`` succeeds and ``b`` fails; the re-run runs only ``b``, killed once, then retried."""
    world = World(tmp_path)
    _local_worker(world)
    spec = _v2_chain(world.env, "local-docker")
    for stage in spec["stages"]:
        stage["metrics"] = METRICS
        stage["retry"] = {"max_attempts": 1, "infra_retries": 1}
    world.scenarios = [(0, {"data.json": '{"score": 3}'}), (9, {"data.json": '{"score": 4}'})]
    first = _run(world, world.campaign(spec), "failed")
    body: dict = {}
    _, new = world.env.store.rerun_campaign(
        world.env.owner, first["campaign_id"], "rerun-1", canonical_digest(body), body
    )
    world.env.approve(new)
    world.scenarios = [(KILLED, {"data.json": "{}"}), (0, {"data.json": '{"score": 5}'})]
    return [first, _run(world, new, "succeeded")]


_BUILDERS = {
    "single": _build_single,
    "stopped": _build_stopped,
    "chained": _build_chained,
    "rerun": _build_rerun,
}
_BUILT: dict[str, str] = {}


@pytest.fixture
def golden(tmp_path):
    """``golden(shape)``: the receipt responses of one shape, built once and copied per test."""

    def get(shape: str) -> list[dict]:
        if shape not in _BUILT:
            try:
                _BUILT[shape] = json.dumps(_BUILDERS[shape](tmp_path))
            finally:
                worker.register_from_config(None)
        return json.loads(_BUILT[shape])

    return get


# -- the contract against the real builder ---------------------------------------------------


def test_the_contract_supports_the_version_the_builder_writes():
    assert RECEIPT_VERSION == max(reader.SUPPORTED_RECEIPT_VERSIONS)
    assert reader.RECEIPT_CONTRACT_VERSION == "1.0"


@pytest.mark.parametrize("shape", sorted(_BUILDERS))
def test_real_receipts_carry_every_documented_field_and_load(golden, shape):
    for response in golden(shape):
        raw = response["receipt"]
        assert raw["version"] == RECEIPT_VERSION
        assert TOP_FIELDS <= set(raw)
        for stage in raw["stages"]:
            assert STAGE_FIELDS <= set(stage)
            for attempt in stage["attempts"]:
                assert ATTEMPT_FIELDS <= set(attempt)
                assert attempt["io"] and all(set(item) == IO_FIELDS for item in attempt["io"])
        receipt = load_receipt(response)
        assert receipt.digest_verified and receipt.receipt_digest == response["receipt_digest"]
        assert receipt.raw == raw


# -- shape 1: a single stage -----------------------------------------------------------------


def test_single_stage_receipt(golden):
    [response] = golden("single")
    raw = response["receipt"]
    receipt = load_receipt(response)
    assert receipt.version == 2 and receipt.status == "succeeded" and receipt.succeeded
    assert receipt.campaign_id == response["campaign_id"]
    assert receipt.project_id == raw["project_id"] and receipt.spec_digest == raw["spec_digest"]
    assert receipt.stop_reason is None and receipt.failures == ()
    assert receipt.budget.cap_cents == raw["budget"]["cap"]
    assert receipt.budget.held_cents == 0 and receipt.budget.currency == "USD"
    assert receipt.budget.settled_cents == raw["budget"]["settled"]
    assert receipt.operational_verdict == "continue"
    assert receipt.scientific_verdict == "not_assessed"
    assert not (receipt.is_chained or receipt.is_rerun or receipt.is_redacted)
    assert receipt.predecessor_ids == ()

    assert receipt.stage_keys() == ("s1",)
    stage = receipt.stage("s1")
    assert receipt.stages() == (stage,)
    assert stage.succeeded and stage.campaign_id == receipt.campaign_id
    assert stage.late_bound_inputs == () and stage.placement_refused is None
    assert stage.metrics == {"score": 3}
    [rule] = stage.stop_results
    assert (rule.metric, rule.observed, rule.result, rule.fired) == ("score", 3, False, False)

    [attempt] = stage.attempts
    assert stage.final_attempt is attempt and stage.latest_attempt is attempt
    assert (attempt.attempt, attempt.exit_code, attempt.failure_class) == (1, 0, None)
    assert attempt.failure_reason is None and attempt.resumed_from_attempt is None
    assert attempt.evidence_kind == "run_receipt"
    assert attempt.evidence_digest == attempt.run_receipt_digest
    assert attempt.inputs["code"].snapshot_id == raw["stages"][0]["input"]["snapshot_id"]
    [recorded] = [i for i in raw["stages"][0]["attempts"][0]["io"] if i["direction"] == "output"]
    assert stage.outputs == attempt.outputs
    output = stage.outputs[recorded["name"]]
    assert (output.sha256, output.path) == (recorded["sha256"], "data.json")
    assert output.size_bytes == recorded["size_bytes"]
    assert output.manifest_id == attempt.manifest_id


def test_a_fired_stop_rule_is_on_the_stage_and_the_stop_reason(golden):
    receipt = load_receipt(golden("stopped")[0])
    assert receipt.status == "stopped" and receipt.operational_verdict == "stop"
    assert receipt.stop_reason == "stop_rule:s1.score"
    assert [r.fired for r in receipt.stage("s1").stop_results] == [True]
    assert receipt.failures == ()  # the stage itself succeeded


# -- shape 2: chained segments ---------------------------------------------------------------


def test_chained_segments(golden):
    first, second = golden("chained")
    chain = load_receipt_chain([first, second])
    head, tail = chain
    assert len(chain) == 2 and chain.missing_campaign_ids == ()
    assert not head.is_chained and tail.is_chained and not tail.is_rerun
    [link] = tail.chained_inputs
    assert (link.stage_key, link.input, link.source_stage) == ("reuse", "prior", "s1")
    assert link.campaign_id == head.campaign_id and link.predecessor == "weights"
    assert link.source_receipt_sha256 == head.receipt_digest
    assert tail.predecessor_ids == (head.campaign_id,)
    source = chain.source_output(link)
    assert source == head.stage("s1").outputs[link.output]
    assert source.sha256 == link.sha256
    assert tail.stage("reuse").final_attempt.inputs["prior"].sha256 == link.sha256
    assert chain.stage("s1").campaign_id == head.campaign_id
    assert chain.receipt(tail.campaign_id) is tail
    assert chain.settled_cents == head.budget.settled_cents + tail.budget.settled_cents


def test_a_chain_is_refused_when_its_links_do_not_hold(golden):
    first, second = golden("chained")
    with pytest.raises(ReceiptContractError, match="oldest first"):
        load_receipt_chain([second, first])
    with pytest.raises(ReceiptContractError, match="more than once"):
        load_receipt_chain([first, first])
    with pytest.raises(ReceiptContractError, match="list of receipts"):
        load_receipt_chain(first)
    alone = load_receipt_chain([second])
    assert alone.missing_campaign_ids == (first["campaign_id"],)
    with pytest.raises(ReceiptContractError, match="no receipt for campaign"):
        alone.source_output(alone.receipts[0].chained_inputs[0])
    with pytest.raises(ReceiptContractError, match="has a stage 'nope'"):
        alone.stage("nope")
    second["receipt"]["chained_inputs"][0]["sha256"] = "0" * 64
    with pytest.raises(ReceiptContractError, match="records no succeeded output"):
        load_receipt_chain([first, second["receipt"]])


# -- shape 3: a re-run, with a retried stage -------------------------------------------------


def test_rerun_with_a_retried_stage(golden):
    first, second = golden("rerun")
    chain = load_receipt_chain([first, second])
    old, new = chain
    assert not old.is_rerun and new.is_rerun and not new.is_chained
    assert new.rerun.rerun_of == old.campaign_id and new.rerun.mode == "failed_stages"
    assert new.rerun.source_spec_digest == old.spec_digest
    assert new.rerun.retried_stages == ("b",) == new.stage_keys()
    [reused] = new.rerun.reused_outputs
    assert (reused.campaign_id, reused.source_stage) == (old.campaign_id, "a")
    assert (reused.input, reused.path) == (None, None)
    assert chain.source_output(reused) == old.stage("a").outputs["result"]

    # The re-run's own stage was killed once and retried: the succeeded attempt stands for it.
    stage = new.stage("b")
    killed, final = stage.attempts
    assert (killed.attempt, killed.status, killed.exit_code) == (1, "failed_transient", KILLED)
    assert killed.failure_class == "infra_container_killed"
    assert "retry 1 of 1" in killed.failure_reason
    assert killed.metrics == {}
    assert stage.final_attempt is final and final.attempt == 2 and final.succeeded
    assert stage.metrics == {"score": 5} and stage.outputs == final.outputs
    assert set(stage.outputs) == {"result"}

    # Across the re-run: the newest receipt that has the stage.
    assert [s.status for s in chain.stage_history("b")] == ["failed", "succeeded"]
    assert chain.stage("b") is stage
    assert chain.stage("a").campaign_id == old.campaign_id


def test_a_failed_stage_reports_its_failure_and_no_result(golden):
    receipt = load_receipt(golden("rerun")[0])
    assert receipt.status == "failed" and receipt.operational_verdict == "stop"
    [failure] = receipt.failures
    assert (failure.stage_key, failure.status, failure.attempt) == ("b", "failed", 1)
    assert (failure.failure_class, failure.exit_code) == ("undeclared_exit_code", 9)
    stage = receipt.stage("b")
    assert stage.final_attempt.status == "failed_permanent"
    assert stage.metrics == {} and stage.outputs == {}
    assert receipt.stage("a").metrics == {"score": 3}


# -- rules on edited receipts ----------------------------------------------------------------


def _bare(golden, shape="single", index=-1) -> dict:
    return golden(shape)[index]["receipt"]


def test_a_later_failed_attempt_does_not_replace_a_succeeded_one(golden):
    raw = _bare(golden)
    failed = {**copy.deepcopy(raw["stages"][0]["attempts"][0]), "attempt": 2}
    failed.update(status="failed_permanent", failure_class="undeclared_exit_code")
    raw["stages"][0]["attempts"].insert(0, failed)  # order in the list does not matter
    stage = load_receipt(raw).stage("s1")
    assert [a.attempt for a in stage.attempts] == [1, 2]
    assert stage.final_attempt.attempt == 1 and stage.latest_attempt.attempt == 2
    # Without the success, what the failed attempt recorded stays on the attempt only.
    raw["stages"][0]["attempts"] = [failed]
    stage = load_receipt(raw).stage("s1")
    assert stage.final_attempt.metrics == {"score": 3}
    assert stage.metrics == {} and stage.outputs == {}


def test_a_stage_without_attempts_has_no_final_attempt(golden):
    raw = _bare(golden)
    raw["stages"][0].update(attempts=[], status="failed", placement_refused={"code": "x"})
    receipt = load_receipt(raw)
    stage = receipt.stage("s1")
    assert stage.final_attempt is None and stage.latest_attempt is None
    assert stage.metrics == {} and stage.outputs == {}
    assert stage.placement_refused == {"code": "x"}
    [failure] = receipt.failures
    assert failure.attempt is None and failure.reason is None


def test_metrics_hold_only_recorded_finite_numbers(golden):
    raw = _bare(golden)
    raw["stages"][0]["attempts"][0]["measurements"] = [
        {"name": "ok", "value": 0.5},
        {"name": "missing", "value": None},
        {"name": "flag", "value": True},
        {"name": "nan", "value": float("nan")},
    ]
    attempt = load_receipt(raw).stage("s1").final_attempt
    assert attempt.metrics == {"ok": 0.5}
    assert [m.name for m in attempt.measurements] == ["ok", "missing", "flag", "nan"]


def test_optional_blocks_are_read_when_present_and_absent_otherwise(golden):
    raw = _bare(golden)
    refused = {"status": "input_not_pinned", "code": "c", "input": "up", "source_stage": "a"}
    raw["stages"][0]["input"]["late_bound_inputs"] = [refused]
    raw["stages"][0]["attempts"][0]["resumed_from_checkpoint"] = {
        "digest": "a" * 64,
        "bytes": 1,
        "from_attempt": 1,
    }
    raw["stages"][0]["attempts"][0]["public_fetch"] = {"refused": {"reason": "no report"}}
    del raw["verdict"], raw["stop_reason"], raw["stages"][0]["stop_results"]
    receipt = load_receipt(raw)
    stage = receipt.stage("s1")
    assert stage.late_bound_inputs == (refused,)
    assert stage.final_attempt.resumed_from_attempt == 1
    assert stage.final_attempt.failure_reason == "no report"
    assert receipt.operational_verdict is None and receipt.stop_reason is None
    assert stage.stop_results == ()


def test_a_version_1_receipt_reads_but_has_no_output_index(golden):
    raw = _bare(golden)
    raw["version"] = 1
    raw["stages"] = [{k: v for k, v in s.items() if k in V1_STAGE_FIELDS} for s in raw["stages"]]
    for stage in raw["stages"]:
        stage["attempts"] = [
            {k: v for k, v in a.items() if k in V1_ATTEMPT_FIELDS} for a in stage["attempts"]
        ]
    stage = load_receipt(raw).stage("s1")
    assert stage.metrics == {"score": 3} and stage.provider_id is None
    with pytest.raises(ReceiptContractError, match="version 1 receipt does not record"):
        _ = stage.outputs


# -- loading and refusals --------------------------------------------------------------------


def test_every_source_form_reads_the_same_receipt(golden, tmp_path):
    [response] = golden("single")
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(response, indent=2))
    wave_entry = {"campaign_id": response["campaign_id"], "status": "x", "receipt": response}
    expected = load_receipt(response)
    for source in (json.dumps(response), path, str(path), wave_entry):
        assert load_receipt(source) == expected
    bare = load_receipt(response["receipt"])
    assert not bare.digest_verified and bare.receipt_digest == expected.receipt_digest
    response["receipt"]["status"] = "changed"
    assert expected.status == "succeeded" == expected.raw["status"]  # an independent copy


def test_the_agent_view_loads_without_claiming_a_verified_digest(golden):
    [response] = golden("single")
    receipt = load_receipt(agent_receipt_response(response))
    assert receipt.is_redacted and not receipt.digest_verified
    assert receipt.receipt_digest == response["receipt_digest"]  # names the stored record
    assert receipt.stage("s1").metrics == {"score": 3}
    assert load_receipt(agent_receipt_response(response)["receipt"]).receipt_digest is None


def test_an_unknown_stage_names_the_stages_there_are(golden):
    with pytest.raises(ReceiptContractError, match=r"no stage 'train'.*\['a', 'b'\]"):
        load_receipt(golden("rerun")[0]).stage("train")


def test_a_changed_or_mislabelled_response_is_refused(golden):
    [response] = golden("single")
    changed = copy.deepcopy(response)
    changed["receipt"]["budget"]["settled"] += 1
    with pytest.raises(ReceiptContractError, match="does not match its receipt_digest"):
        load_receipt(changed)
    with pytest.raises(ReceiptContractError, match="response names campaign"):
        load_receipt({**response, "campaign_id": "campaign_other"})
    absent = {"campaign_id": "c", "receipt": None, "receipt_absent_reason": "campaign_not_terminal"}
    with pytest.raises(ReceiptContractError, match="campaign_not_terminal"):
        load_receipt(absent)


def _set(*path_and_value):
    *path, last, value = path_and_value

    def edit(raw):
        node = raw
        for part in path:
            node = node[part]
        node[last] = value

    return edit


def _drop(*path):
    *parents, last = path

    def edit(raw):
        node = raw
        for part in parents:
            node = node[part]
        del node[last]

    return edit


ATTEMPT = ("stages", 0, "attempts", 0)


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (_set("version", 3), "version 3 is not supported"),
        (_set("version", True), "version: expected int, found bool"),
        (_drop("version"), "'version' is missing"),
        (_drop("campaign_id"), "'campaign_id' is missing"),
        (_drop("stages"), "'stages' is missing"),
        (_set("stages", {}), "stages: expected list, found dict"),
        (_drop("budget", "settled"), "'settled' is missing"),
        (_drop("stages", 0, "stage_key"), r"stages\[0\]: required field 'stage_key'"),
        (_drop("stages", 0, "attempts"), "'attempts' is missing"),
        (_drop(*ATTEMPT, "io"), r"attempts\[0\]: required field 'io'"),
        (_set(*ATTEMPT, "attempt", "1"), "attempt: expected int, found str"),
        (_set(*ATTEMPT, "io", 0, "direction", "sideways"), "unknown value 'sideways'"),
        (lambda r: r["stages"].append(r["stages"][0]), "stage_key appears more than once"),
        (
            lambda r: r["stages"][0]["attempts"].append(r["stages"][0]["attempts"][0]),
            "attempt number appears more than once",
        ),
        (
            lambda r: r["stages"][0]["attempts"][0]["measurements"].append({"name": "score"}),
            "measurements: a name appears more than once",
        ),
        (_set("rerun", {"mode": "identical"}), "'rerun_of' is missing"),
        (_set("chained_inputs", [{}]), r"chained_inputs\[0\]: required field"),
    ],
)
def test_a_malformed_receipt_is_refused_with_the_field(golden, edit, message):
    raw = _bare(golden)
    edit(raw)
    with pytest.raises(ReceiptContractError, match=message):
        load_receipt(raw)


@pytest.mark.parametrize("source", ["{not json", "[]", "no-such-file.json", 7, {"stages": {1}}])
def test_an_unreadable_source_is_a_contract_error(source):
    with pytest.raises(ReceiptContractError):
        load_receipt(source)


# -- standalone ------------------------------------------------------------------------------


def test_the_reader_imports_only_the_standard_library():
    tree = ast.parse(Path(reader.__file__).read_text())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import would reach the control plane"
            roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Name):
            assert node.id not in {"__import__", "importlib"}
    assert roots <= set(sys.stdlib_module_names) - {"sqlite3"}


def test_a_copy_of_the_file_works_without_tessera_installed(golden, tmp_path):
    (tmp_path / "copied_reader.py").write_text(Path(reader.__file__).read_text())
    (tmp_path / "receipt.json").write_text(json.dumps(golden("single")[0]))
    script = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from copied_reader import load_receipt\n"
        "print(load_receipt(sys.argv[1] + '/receipt.json').stage('s1').metrics)\n"
        "assert not [m for m in sys.modules if m.startswith(('tessera', 'pydantic', 'fastapi'))]\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script, str(tmp_path)], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "{'score': 3}"
