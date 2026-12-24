"""What each surface answers over records made by the packages that define them."""

from __future__ import annotations

import copy
from datetime import timedelta

import cascade_samples
import lab_samples
import pytest
import surface_samples as samples
from surface_samples import NAMES, NOW, evidence
from tessera_materials_surfaces import DISABLED_CODE, SURFACES, reads
from tessera_materials_surfaces.evidence import (
    DirectoryEvidence,
    MaterialsSurfaceRefused,
    MemoryEvidence,
    Pins,
)


def view(name, source=None, now=NOW):
    return reads.read(name, source or evidence(), enabled=True, now=now)


def only(name, **kinds):
    (record,) = view(name, evidence(**kinds))["records"]
    return record


def test_the_seven_surfaces():
    assert tuple(surface.name for surface in SURFACES) == NAMES


@pytest.mark.parametrize("name", NAMES)
def test_every_surface_answers_when_enabled(name):
    answer = view(name)
    assert answer["surface"] == name and answer["records"] and not answer["truncated"]
    if name != "plugins":
        assert {record["state"] for record in answer["records"]} == {"ok"}


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("enabled", [False, None, "yes", lambda: False, lambda: None])
def test_every_surface_refuses_when_disabled_and_reads_nothing(name, enabled):
    class Untouchable:
        def __getattr__(self, attribute):
            raise AssertionError(f"read {attribute} while disabled")

    with pytest.raises(MaterialsSurfaceRefused) as caught:
        reads.read(name, Untouchable(), enabled=enabled)
    assert caught.value.code == DISABLED_CODE == "materials_module_disabled"
    assert str(caught.value).startswith("materials_module_disabled: ")


def test_the_default_gate_is_the_module_registry(monkeypatch):
    from tessera_control import research_modules

    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))
    with pytest.raises(MaterialsSurfaceRefused):
        reads.read("plugins", evidence())
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.materials",))
    assert reads.read("plugins", evidence())["records"]


@pytest.mark.parametrize("name", NAMES)
def test_a_read_changes_no_record(name):
    records = samples.records()
    before = copy.deepcopy(records)
    source = MemoryEvidence(records, samples.PINS)
    assert view(name, source) == view(name, source)
    assert records == before


# -- structures --


def test_structures_show_disorder_and_lineage():
    answer = view("structures")
    parent, child, twin, grouped = answer["records"]
    assert parent["disordered"] and parent["disordered_site_count"] == 1
    assert parent["disordered_sites"][0]["vacancy"] == {"occupancy": 0.5, "source": "computed"}
    assert parent["parent"] is None
    assert child["parent"] == {
        "structure_id": "parent",
        "enumeration_method": "synthetic-enum/1",
        "link": "verified",
        "code": None,
    }
    assert grouped["disorder_groups"] == ["A", "B"]
    assert twin["symmetry"]["claim_status"] == "unverified"
    assert twin["chemical_system"] == "O-Zn"
    groups = {row["polymorph_group"]: row["polymorphs"] for row in answer["polymorph_groups"]}
    assert groups[twin["polymorph_group"]] == [["child", "twin"]]
    assert answer["not_compared"] == []


def test_a_parent_that_is_absent_or_ordered_is_not_verified():
    assert only("structures", structures=[samples.ordered_child()])["parent"]["link"] == (
        "parent_not_published"
    )
    found = view(
        "structures", evidence(structures=[samples.structure("parent"), samples.ordered_child()])
    )["records"][1]["parent"]
    assert (found["link"], found["code"]) == ("refused", "parent_not_disordered")


def test_invalid_and_repeated_structures_show_no_content():
    bad = samples.structure("bad")
    bad["sites"][0]["species"][0]["occupancy"] = 1.5
    twice = samples.structure("twice")
    answer = view("structures", evidence(structures=[bad, twice, twice, ["text"]]))
    assert [set(record) for record in answer["records"]] == [
        {"record", "sha256", "state", "code"}
    ] * 4
    assert [record["code"] for record in answer["records"]] == [
        "occupancy_exceeds_one",
        "structure_id_repeated",
        "structure_id_repeated",
        "materials_evidence_malformed",
    ]
    assert answer["polymorph_groups"] == []


def test_a_cell_too_large_to_fingerprint_is_listed_as_not_compared():
    big = samples.structure("big")
    big["periodicity"] = [False, False, False]
    big["lattice"] |= {"a": 60.0, "b": 60.0, "c": 60.0}
    big["sites"] = [
        {
            "label": f"Zn{index}",
            "fractional_coordinates": [
                (index % 11) / 11,
                ((index // 11) % 11) / 11,
                (index // 121) / 11,
            ],
            "species": [{"symbol": "Zn", "occupancy": 1.0}],
        }
        for index in range(reads.MAX_FINGERPRINT_SITES + 100)
    ]
    answer = view("structures", evidence(structures=[samples.structure("small"), big]))
    assert [record["state"] for record in answer["records"]] == ["ok", "ok"]
    assert answer["not_compared"] == ["big"]
    grouped = [
        name for row in answer["polymorph_groups"] for group in row["polymorphs"] for name in group
    ]
    assert grouped == ["small"]


def test_a_cell_that_cannot_be_fingerprinted_is_listed_as_not_compared():
    far = samples.structure("far")
    far["periodicity"] = [False, False, False]
    far["sites"] = [
        {
            "label": f"Zn{index}",
            "fractional_coordinates": [x, 0.0, 0.0],
            "species": [{"symbol": "Zn", "occupancy": 1.0}],
        }
        for index, x in enumerate((0.0, 1e200))
    ]
    answer = view("structures", evidence(structures=[samples.structure("small"), far]))
    assert [record["state"] for record in answer["records"]] == ["ok", "ok"]
    assert answer["not_compared"] == ["far"]
    grouped = [
        name for row in answer["polymorph_groups"] for group in row["polymorphs"] for name in group
    ]
    assert grouped == ["small"]


def test_a_costly_cell_is_listed_as_not_compared(monkeypatch):
    monkeypatch.setattr(reads, "MAX_DISTANCES", 10)
    answer = view("structures", evidence(structures=[samples.structure("big")]))
    assert answer["not_compared"] == ["big"] and answer["polymorph_groups"] == []


# -- claims --


def test_claims_carry_method_references_corrections_and_uncertainty():
    hull, stability, novelty = view("hull-claims")["records"]
    for claim in (hull, stability):
        assert claim["uncertainty_ev_per_atom"] == 0.01
        assert claim["reference_set_version"] == "synthetic-1"
        assert claim["reference_phase_count"] == 1 and claim["corrections"] == []
        assert len(claim["method"]["method_id"]) == 64
    assert "label" not in hull
    assert stability["label"] == "stable" and stability["threshold_within_uncertainty"]
    assert "dated 2026-01-01" in novelty["statement"]


@pytest.mark.parametrize(
    ("record", "code"),
    [
        ({"claim_type": "stability", "claim": "stable"}, "stability_label_bare"),
        ({"claim_type": "novelty", "claim": "novel"}, "novelty_reference_missing"),
        ({"claim_type": "other", "claim": {}}, "materials_evidence_malformed"),
        ({"claim_type": "hull", "claim": {}}, "materials_evidence_malformed"),
    ],
)
def test_an_incomplete_claim_is_invalid(record, code):
    found = only("hull-claims", hull_claims=[record])
    assert (found["state"], found["code"]) == ("invalid", code)


# -- hazard screens --


def test_a_current_screen_under_the_pinned_policy_passes():
    answer = view("hazard-screens")
    (record,) = answer["records"]
    assert record["gate"] == {"status": "passing", "code": None}
    assert answer["pinned_policy"]["policy_version"] == "1"
    assert answer["checked_at"] == "2026-06-01T00:00:00Z"


def test_the_gate_is_recomputed_not_copied():
    late = view("hazard-screens", now=NOW + timedelta(days=60))["records"][0]
    assert late["recorded_screen"]["outcome"] == "passed"
    assert late["gate"] == {"status": "blocked", "code": "materials_hazard_screen_expired"}
    missing = only("hazard-screens", hazard_screens=[samples.screen() | {"screen": None}])
    assert missing["gate"]["code"] == "materials_hazard_screen_missing"
    edited = samples.screen()
    edited["subject"]["elements"] = ["He", "Ne"]
    found = only("hazard-screens", hazard_screens=[edited])
    assert found["gate"]["code"] == "materials_hazard_screen_subject_mismatch"


def test_a_screen_never_passes_without_the_pinned_policy():
    for source, code in (
        (evidence(pins=Pins()), "materials_hazard_policy_not_pinned"),
        (evidence(hazard_policies=[]), "materials_hazard_policy_not_published"),
        (evidence(hazard_policies=["bad"]), "materials_hazard_policy_not_published"),
    ):
        (record,) = view("hazard-screens", source)["records"]
        assert record["gate"] == {"status": "not_checked", "code": code}


# -- holdout splits --


def test_a_disjoint_split_reports_sizes_and_a_leaking_one_only_a_code():
    good = only("holdout-splits")
    assert good["verdict"] == "disjoint" and good["partition_sizes"]["sealed_holdout"] == 1
    leaking = samples.split()
    leaking["records"][2]["parent_framework"] = leaking["records"][0]["parent_framework"]
    bad = only("holdout-splits", holdout_splits=[leaking])
    assert (bad["verdict"], bad["code"]) == ("refused", "materials_split_leakage")
    assert "secret" not in repr((good, bad)) and "framework-" not in repr((good, bad))


# -- cascade runs --


def test_a_locked_run_shows_levels_risks_and_reproduced_decisions():
    run = only("cascade-runs")
    assert run["spec_lock"] == "locked"
    assert [stage["level"] for stage in run["stages"]] == [0, 1, 2, 3, 4]
    assert all(stage["risks"] for stage in run["stages"])
    assert [item["outcome"] for item in run["outputs"]] == ["passed"] * 4
    assert run["outputs"][2]["risk_flags"] == ["rigid_framework"]
    assert [item["verification"] for item in run["decisions"]] == [
        "reproduced",
        "reproduced",
        "reproduced",
        "clearance_not_checked",
    ]
    assert run["decisions"][3]["owner_release_digest"]


def test_an_altered_decision_does_not_show_its_verdict():
    run = samples.cascade_run()
    run["decisions"][1]["risk_flags"] = ["invented"]
    run["decisions"][2]["rule_digest"] = "9" * 64
    run["decisions"][3]["output_digest"] = "9" * 64
    decisions = only("cascade-runs", cascade_runs=[run])["decisions"]
    assert [item["code"] for item in decisions] == [
        None,
        "materials_cascade_decision_differs",
        "materials_cascade_unlocked_promotion",
        "materials_cascade_decision_differs",
    ]
    assert [item["advance"] for item in decisions] == [True, None, None, None]


def test_a_decision_without_its_outputs_is_not_reproduced():
    run = samples.cascade_run()
    del run["outputs"][0]
    decisions = only("cascade-runs", cascade_runs=[run])["decisions"]
    assert {item["code"] for item in decisions} == {"materials_cascade_level_skipped"}


@pytest.mark.parametrize(
    ("digest", "lock", "code"),
    [
        (None, "not_pinned", "materials_cascade_spec_not_pinned"),
        ("9" * 64, "not_locked", "materials_cascade_unlocked_promotion"),
    ],
)
def test_a_run_outside_the_locked_plan_verifies_nothing(digest, lock, code):
    (run,) = view("cascade-runs", evidence(pins=Pins(None, digest)))["records"]
    assert run["spec_lock"] == lock
    assert {(item["advance"], item["code"]) for item in run["decisions"]} == {(None, code)}


def test_an_output_of_another_spec_is_invalid():
    run = samples.cascade_run()
    run["spec"] = lab_samples.dump(cascade_samples.cascade({"min_selectivity": 60.0}))
    outputs = only("cascade-runs", cascade_runs=[run])["outputs"]
    assert {item["code"] for item in outputs} == {"materials_cascade_stage_output_mismatch"}


# -- lab reconciliations --


def test_a_reconciled_batch_shows_states_xrd_and_bound_assays():
    record = only("lab-reconciliations")
    assert record["summary"]["complete"] and len(record["summary"]["counts"]) == 6
    (item,), (assay,) = record["items"], record["assays"]
    assert item["item_state"] == "target_phase"
    assert item["xrd"]["fit"]["gof"] == 1.6 and item["xrd"]["disagreement_flag"] is False
    assert assay["state"] == "bound" and assay["measures_pure_target"]
    # Who worked on it and where the files are stay out of the answer.
    assert "operator-1" not in repr(record) and "example-bucket" not in repr(record)


def test_a_lab_record_validates_its_batch_once_for_all_its_assays(monkeypatch):
    record = samples.lab()
    record["assays"] = [record["assays"][0] | {"assay_id": f"assay-{index}"} for index in range(5)]
    calls = []
    validate = reads.BatchReconciliation.model_validate

    def counted(*args, **kwargs):
        calls.append(1)
        return validate(*args, **kwargs)

    monkeypatch.setattr(reads.BatchReconciliation, "model_validate", counted)
    answer = only("lab-reconciliations", lab_reconciliations=[record])
    assert [assay["state"] for assay in answer["assays"]] == ["bound"] * 5
    five = len(calls)
    calls.clear()
    only("lab-reconciliations", lab_reconciliations=[record | {"assays": record["assays"][:1]}])
    assert five == len(calls)  # the batch is not validated again for each assay


def test_an_assay_on_a_wrong_phase_is_not_a_target_value():
    refused = only("lab-reconciliations", lab_reconciliations=[samples.lab("wrong_phase")])
    assert refused["assays"] == [
        {
            "assay_id": "assay-1",
            "item_id": "item-1",
            "state": "refused",
            "code": "materials_lab_assay_target_attribution_refused",
        }
    ]
    bound = only("lab-reconciliations", lab_reconciliations=[samples.lab("wrong_phase", "other")])
    assert bound["assays"][0]["measures_pure_target"] is False


def test_an_open_item_has_no_state():
    value = samples.lab()
    value["reconciliation"]["entries"] = []
    record = only("lab-reconciliations", lab_reconciliations=[value])
    assert record["items"][0]["item_state"] is None
    assert record["summary"]["missing_item_ids"] == ["item-1"]
    assert record["assays"][0]["code"] == "materials_lab_assay_item_unreconciled"


# -- plugins --


def test_plugins_lists_the_family_and_a_load_error(monkeypatch):
    found = view("plugins")["records"]
    assert [item["package"] for item in found] == list(reads.PACKAGES)
    assert all(item["loaded"] and item["module_version"] == "0.1.0" for item in found)
    monkeypatch.setitem(reads.PACKAGES, "tessera-materials-lab", "tessera_materials_absent")
    broken = view("plugins")["records"][3]
    assert (broken["loaded"], broken["error"]) == (False, "ModuleNotFoundError")


# -- published files --


def test_published_files_give_the_same_answers(tmp_path):
    samples.publish(tmp_path)
    source = DirectoryEvidence(tmp_path / "materials-records", samples.PINS)
    before = samples.digests(tmp_path)
    for name in NAMES:
        found, expected = view(name, source), view(name)
        for answer in (found, expected):  # the bytes, and so their sha256, differ by layout only
            assert answer["records"]
        assert found == expected
    assert samples.digests(tmp_path) == before


def test_unsafe_files_are_findings_and_an_unlistable_folder_is_a_refusal(tmp_path, monkeypatch):
    folder = tmp_path / "hull-claims"
    folder.mkdir()
    (tmp_path / "secret").write_text("{}")
    (folder / "a-link.json").symlink_to(tmp_path / "secret")
    (folder / "b-large.json").write_text(" " * 100)
    (folder / "c-folder.json").mkdir()
    (folder / "d-text.json").write_text("not json")
    (folder / "ignored.txt").write_text("x")
    monkeypatch.setattr("tessera_materials_surfaces.evidence.MAX_RECORD_BYTES", 50)
    source = DirectoryEvidence(tmp_path)
    assert [row["code"] for row in view("hull-claims", source)["records"]] == [
        "materials_evidence_not_a_regular_file",
        "materials_evidence_too_large",
        "materials_evidence_not_a_regular_file",
        "materials_evidence_malformed",
    ]
    assert view("structures", source)["records"] == []
    (tmp_path / "structures").write_text("a file, not a folder")
    with pytest.raises(MaterialsSurfaceRefused) as caught:
        view("structures", source)
    assert caught.value.code == "materials_evidence_unreadable"


def test_a_long_list_says_that_it_is_truncated(monkeypatch):
    monkeypatch.setattr(reads, "MAX_RECORDS", 2)
    answer = view("hull-claims")
    assert len(answer["records"]) == 2 and answer["truncated"]
