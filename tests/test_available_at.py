"""Optional available_at on snapshot/custody declarations (ADR 0192)."""

from __future__ import annotations

import hashlib

import pytest
from pydantic import ValidationError

from tessera_control.availability import check_features_available, parse_available_at
from tessera_control.dataset_ingestion_models import RegisterDatasetSnapshot
from tessera_control.dataset_snapshot_models import DatasetDeclaration
from tessera_control.dataset_snapshots import manifest_bytes, verify_dataset_bytes

DECLARATION = {
    "version": "tessera-dataset-snapshot-v1",
    "profile": "bounded-tabular-regression-v1",
    "columns": [
        {"name": "row_id", "type": "string", "role": "id"},
        {"name": "x", "type": "number", "role": "feature"},
        {"name": "target", "type": "number", "role": "target"},
        {"name": "split", "type": "split", "role": "split"},
    ],
    "source": {"kind": "synthetic", "reference": "test-linear-v1", "license": "CC0-1.0"},
}
DATA = b"row_id,x,target,split\na,1,2,train\nb,2,4,validation\nc,3,6,test\n"


def _snapshot_body(**extra):
    return {
        "name": "bars",
        "snapshot_digest": "a" * 64,
        "schema": {
            "profile": "example-program-v1",
            "columns": [
                {
                    "name": "close",
                    "logical_type": "number",
                    "nullable": False,
                    "missingness": "none",
                }
            ],
        },
        "record_count": 1,
        "sources": [
            {
                "source_id": "source-1",
                "expected_source_revision": 1,
                "expected_content_digest": "c" * 64,
                "license_expression": "CC0-1.0",
                "license_status": "declared",
                "provenance_kind": "source_assertion",
                "provenance_status": "declared",
            }
        ],
        "validation_summary": {
            "status": "not_run",
            "summary": "No dataset bytes were supplied or checked by Tessera.",
            "checked_rows": 0,
        },
        "split_strategy": {
            "kind": "temporal",
            "declaration": "PIT daily bars with an available_at cutoff.",
            "leakage_policy": "Do not use a snapshot before its available_at.",
            "leakage_status": "declared",
        },
        **extra,
    }


def test_absent_available_at_is_omitted_and_keeps_the_manifest_digest():
    declared = DatasetDeclaration.model_validate(DECLARATION)
    assert "available_at" not in declared.model_dump(mode="json")
    manifest = verify_dataset_bytes(
        DATA,
        DECLARATION,
        expected_sha256=hashlib.sha256(DATA).hexdigest(),
        expected_size=len(DATA),
    )
    assert "available_at" not in manifest.model_dump(mode="json")
    digest = hashlib.sha256(manifest_bytes(manifest)).hexdigest()
    # Re-validate the dump without the field: same observed digest.
    again = verify_dataset_bytes(
        DATA,
        declared.model_dump(mode="json"),
        expected_sha256=hashlib.sha256(DATA).hexdigest(),
        expected_size=len(DATA),
    )
    assert hashlib.sha256(manifest_bytes(again)).hexdigest() == digest


def test_available_at_is_part_of_the_declaration_and_must_be_a_real_instant():
    payload = {**DECLARATION, "available_at": "2020-01-02T23:00:00Z"}
    declared = DatasetDeclaration.model_validate(payload)
    assert declared.available_at == "2020-01-02T23:00:00Z"
    assert declared.model_dump(mode="json")["available_at"] == "2020-01-02T23:00:00Z"
    with pytest.raises(ValidationError):
        DatasetDeclaration.model_validate({**DECLARATION, "available_at": "2020-01-02"})
    with pytest.raises(ValidationError):
        DatasetDeclaration.model_validate({**DECLARATION, "available_at": "2020-13-01T00:00:00Z"})


def test_check_features_available_refuses_use_before_publication():
    as_of = "2020-01-02T22:00:00Z"
    check_features_available([("bars", None)], as_of=as_of)
    check_features_available(
        [{"name": "bars", "available_at": "2020-01-02T22:00:00Z"}],
        as_of=as_of,
    )
    with pytest.raises(ValueError, match="used before it was available"):
        check_features_available(
            [("bars", "2020-01-02T23:00:00Z")],
            as_of=as_of,
        )
    assert parse_available_at(None) is None


def test_register_dataset_snapshot_refuses_available_at_it_cannot_store():
    """H-8: the ingestion record has no column for availability, so it is not accepted there
    (it used to be accepted and silently dropped). Availability lives on the retained dataset
    snapshot's declaration, where admission reads it."""
    body = RegisterDatasetSnapshot.model_validate(_snapshot_body())
    assert "available_at" not in body.model_dump(mode="json")
    with pytest.raises(ValidationError):
        RegisterDatasetSnapshot.model_validate(_snapshot_body(available_at="2020-01-02T23:00:00Z"))
