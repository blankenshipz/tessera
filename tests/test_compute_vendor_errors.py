"""The closed error taxonomy and scrubbing."""

from __future__ import annotations

import pickle

import pytest

from tessera_control import compute_vendor_errors as errors


@pytest.mark.parametrize(
    ("status", "kind", "code", "retryable"),
    [
        (400, "invalid_request", "request_rejected", False),
        (401, "auth", "credential_rejected", False),
        (402, "quota_capacity", "insufficient_balance", False),
        (403, "auth", "forbidden", False),
        (404, "not_found", "not_found", False),
        (409, "invalid_request", "conflict", False),
        (413, "invalid_request", "request_rejected", False),
        (422, "invalid_request", "request_rejected", False),
        (429, "rate_limit", "rate_limited", True),
        (500, "vendor_internal", "server_error", True),
        (503, "vendor_internal", "server_error", True),
        (302, "vendor_internal", "unexpected_status", False),
        (418, "vendor_internal", "unexpected_status", False),
    ],
)
@pytest.mark.parametrize("mutating", [True, False])
def test_http_mapping(status, kind, code, retryable, mutating):
    error = errors.classify_http("runpod", "create_pod", status, mutating=mutating)
    assert (error.kind, error.code, error.retryable) == (kind, code, retryable)
    assert error.effect_unknown is (mutating and status >= 500)
    assert error.http_status == status
    assert str(error) == f"compute_vendor_{kind}: runpod create_pod {code}"


@pytest.mark.parametrize(
    ("phase", "cls", "code", "retryable", "unknown"),
    [
        ("not_sent", "dns", "dns_not_sent", True, False),
        ("not_sent", "tls", "tls_verify_failed", False, False),
        ("sent", "timeout", "timeout_sent", True, True),
        ("sent", "body_too_large", "body_too_large_sent", True, True),
    ],
)
def test_transport_mapping(phase, cls, code, retryable, unknown):
    cause = errors.VendorTransportError(phase, cls)
    error = errors.classify_transport("vast", "create_instance", cause, mutating=True)
    assert (error.kind, error.code) == ("transient_transport", code)
    assert (error.retryable, error.effect_unknown) == (retryable, unknown)
    read = errors.classify_transport("vast", "list_instances", cause, mutating=False)
    assert not read.effect_unknown


@pytest.mark.parametrize(
    ("value", "expected"),
    [("7", 7), ("3600", 3600), ("3601", None), ("-1", None), ("1.5", None), (None, None)]
    + [("Wed, 21 Oct 2026 07:28:00 GMT", None), (7, None), ("99999", None)],
)
def test_retry_after(value, expected):
    assert errors.retry_after_seconds(value) == expected


@pytest.mark.parametrize(
    "value",
    [None, 5, "", "Has Space", "UPPER", "x" * 49, "a" * 24, "deadbeefdeadbeefdeadbeefdeadbeef", {}],
)
def test_closed_code_refuses(value):
    assert errors.closed_code(value, "fallback") == "fallback"


def test_closed_code_keeps_a_reason():
    long_reason = "high_performance_gpu_concurrency_exceeded"
    assert errors.closed_code(long_reason, "fallback") == long_reason


def test_only_closed_kinds_and_codes():
    for kind, code in (("auth", "Not Closed"), ("other", "fine")):
        with pytest.raises(ValueError):
            errors.ComputeVendorError(kind, code, vendor_id="x", operation="y")
    with pytest.raises(ValueError):
        errors.VendorTransportError("sent", "gremlins")


def test_json_and_pickle_keep_exactly_the_closed_fields():
    error = errors.CapExceeded("rate_unknown", vendor_id="vast", external_id="501")
    assert error.retryable is False
    assert set(error.to_json()) == {
        "kind",
        "code",
        "vendor_id",
        "operation",
        "retryable",
        "effect_unknown",
        "http_status",
        "retry_after_seconds",
    }
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is errors.CapExceeded
    assert copy.to_json() == error.to_json() and copy.external_id == "501"


def test_redact_replaces_the_longest_secret_first():
    assert errors.redact("abcdef abc", ["abc", "abcdef", ""]) == "[redacted] [redacted]"


def test_scrub():
    name = "tsr-" + "0a" * 16
    assert errors.scrub(name) == name
    assert "s3cret" not in errors.scrub("Authorization: Bearer s3cret")
    assert "dXNlcjpw" not in errors.scrub("basic dXNlcjpw")
    assert errors.scrub("key=" + "k" * 30) == "[redacted]"
    assert errors.scrub("NVIDIA GeForce RTX 4090") == "NVIDIA GeForce RTX 4090"
