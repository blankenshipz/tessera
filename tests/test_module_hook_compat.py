"""Optional ADR 0192 hooks leave existing specs, receipts, and manifests identical.

Goldens were computed from tag v0.80.0 (07baf8b) and re-verified against
v0.83.0 (08a583a) in an isolated tree; the digests are unchanged. An unpinned
spec, a declaration without available_at, and a core-only evaluation protocol
must verify byte-for-byte against those digests.
"""

from __future__ import annotations

import hashlib
import json

from test_campaign_models import _spec, _stage
from test_campaign_models_v2 import V1_DIGEST, _spec2, _stage2
from test_dataset_snapshots import DATA, DECLARATION

from tessera_control.campaign_models import parse_spec, spec_digest
from tessera_control.dataset_snapshot_models import DatasetDeclaration
from tessera_control.dataset_snapshots import manifest_bytes, verify_dataset_bytes
from tessera_control.evaluation_models import EvaluationProtocol
from tessera_control.research_modules import receipt_module_fields
from tessera_control.store import canonical_digest

# Pinned against v0.80.0 (07baf8b) and re-verified on v0.83.0 (08a583a).
# Existing approvals and snapshot manifests depend on these not changing
# when the new hooks are omitted.
V2_DIGEST_V080 = "748627e5b4f33bd64138682cf567c3f05e3b43aab6f792a540342c7f83157257"
DECLARATION_JSON_SHA256_V080 = "df2c4a1f60954ffe4c9367ee0a35ca2d496c36fd9d661a210b54c6d4d369736c"
MANIFEST_SHA256_V080 = "5f3bc8b0fce24405a93a1779627142b2d8a6a279f199fde4fd6aa2fd90bf77f4"
CORE_PROTOCOL_DIGEST_V080 = "acec66058acbbd2c0d91dc7f7cbcf2e288abfb1c00a4514b80e4a967175167d6"
# Declaration order of the MetricCategory literal on v0.80.0; not a sort.
CORE_CATEGORY_ORDER_V080 = (
    "teacher_imitation",
    "experimental_ground_truth",
    "scaffold_ood",
    "counterfactual_direction",
    "calibration",
    "capability_retention",
    "few_shot_curve",
    "ingredient_holdout",
    "family_holdout",
    "domain_holdout",
    "leakage_check",
)


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def test_unpinned_v1_and_v2_spec_digests_match_v080():
    v1 = parse_spec(_spec(_stage("a")))
    v2 = parse_spec(_spec2(_stage2("a")))
    dumped = v2.model_dump(mode="json")
    assert "module_id" not in dumped
    assert "module_digest" not in dumped
    assert spec_digest(v1) == V1_DIGEST
    assert spec_digest(v2) == V2_DIGEST_V080
    assert hashlib.sha256(_canonical(dumped)).hexdigest() == V2_DIGEST_V080


def test_unpinned_receipt_fields_stay_empty_so_existing_receipts_keep_shape():
    v2 = parse_spec(_spec2(_stage2("a")))
    text = json.dumps(v2.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    assert receipt_module_fields(text) == {}
    assert receipt_module_fields(_canonical(v2.model_dump(mode="json")).decode()) == {}


def test_declaration_and_manifest_without_available_at_match_v080_bytes():
    declared = DatasetDeclaration.model_validate(DECLARATION)
    dumped = declared.model_dump(mode="json")
    assert "available_at" not in dumped
    assert hashlib.sha256(_canonical(dumped)).hexdigest() == DECLARATION_JSON_SHA256_V080
    manifest = verify_dataset_bytes(
        DATA,
        DECLARATION,
        expected_sha256=hashlib.sha256(DATA).hexdigest(),
        expected_size=len(DATA),
    )
    encoded = manifest_bytes(manifest)
    assert b"available_at" not in encoded
    assert hashlib.sha256(encoded).hexdigest() == MANIFEST_SHA256_V080


def test_core_evaluation_protocol_digest_matches_v080():
    payload = {
        "version": 1,
        "identity": {
            "data_digest": "a" * 64,
            "code_digest": "b" * 64,
            "environment_digest": "c" * 64,
        },
        "gates": [
            {
                "id": category,
                "category": category,
                "variant_id": "fixture-variant",
                "metric": "synthetic_score",
                "unit": "fraction",
                "split_digest": "d" * 64,
                "training_examples": 8 if category == "few_shot_curve" else None,
                "procedure": "Synthetic fixture; no scientific measurement",
                "comparison": "ge",
                "threshold": 0.5,
                "minimum_samples": 2,
            }
            for category in CORE_CATEGORY_ORDER_V080
        ],
    }
    proto = EvaluationProtocol.model_validate(payload)
    assert canonical_digest(payload) == CORE_PROTOCOL_DIGEST_V080
    assert canonical_digest(proto.model_dump(mode="json")) == CORE_PROTOCOL_DIGEST_V080
