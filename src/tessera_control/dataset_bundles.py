"""Two-step verification of dataset bundles; no API, storage or authority.

Step 1 (``verify_bundle_members``) checks every member's size and sha256 and the shape of the
NDJSON record index. Member contents are never parsed here: a truncated or hostile HDF5, Parquet,
CIF or video file is only bytes. Step 2 (``bind_validation``) accepts the report of a pinned
validator that opened those formats elsewhere, only if it names this exact bundle and validator.
``require_validated_bundle`` repeats both for a holdout or gate, trusting no earlier result.

A report digest detects edits, not forgery: whoever can write a report can also digest it. The
caller must take the report from the validator stage's custody, and should pass the digest
recorded there as ``expected_report_digest``.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, Literal

from .dataset_bundle_models import (
    BINDING_VERSION,
    MAX_BUNDLE_MANIFEST_BYTES,
    MAX_INDEX_LINE_BYTES,
    MAX_INDEX_RECORDS,
    MAX_REPORT_BYTES,
    REPORT_VERSION,
    SPLIT_LABELS,
    BundleIndexEntry,
    BundleMember,
    BundleRefused,
    BundleVerification,
    DatasetBundleManifest,
    DatasetRefused,
    SplitCounts,
    ValidationBinding,
    ValidationReport,
    ValidatorPin,
    canonical_json,
    model_bytes,
    path_problem,
    strict_json,
    validated,
)

READ_BYTES = 1024 * 1024
MemberReader = Callable[[str], bytes | Iterable[bytes]]
MemberSource = MemberReader | Mapping[str, bytes]
ManifestInput = DatasetBundleManifest | Mapping[str, Any]


# --- Manifest --------------------------------------------------------------------------------


def build_manifest(value: ManifestInput) -> DatasetBundleManifest:
    """Validate a declaration (or re-validate a manifest object) and bound its encoding."""
    manifest = validated(DatasetBundleManifest, value, "manifest_malformed")
    if len(model_bytes(manifest)) > MAX_BUNDLE_MANIFEST_BYTES:
        raise BundleRefused("manifest_too_large", "the canonical manifest exceeds its byte limit")
    return manifest


def bundle_manifest_bytes(manifest: ManifestInput) -> bytes:
    return model_bytes(build_manifest(manifest))


def bundle_digest(manifest: ManifestInput) -> str:
    """sha256 of the canonical manifest bytes: the identity of the bundle."""
    return hashlib.sha256(bundle_manifest_bytes(manifest)).hexdigest()


def parse_manifest(
    raw: bytes, *, expected_bundle_digest: str | None = None
) -> DatasetBundleManifest:
    """Read stored manifest bytes, which must be exactly the canonical encoding."""
    if not isinstance(raw, bytes):
        raise BundleRefused("manifest_malformed", "manifest bytes are required")
    if len(raw) > MAX_BUNDLE_MANIFEST_BYTES:
        raise BundleRefused("manifest_too_large", "the manifest exceeds its byte limit")
    if expected_bundle_digest is not None:
        _expect_bundle(hashlib.sha256(raw).hexdigest(), expected_bundle_digest)
    try:
        value = strict_json(raw)
    except ValueError:
        raise BundleRefused("manifest_malformed", "the manifest is not strict JSON") from None
    manifest = build_manifest(value)
    if model_bytes(manifest) != raw:
        raise BundleRefused("manifest_not_canonical", "the manifest bytes are not canonical")
    return manifest


def _expect_bundle(actual: str, expected: str) -> None:
    if actual != expected:
        raise BundleRefused("bundle_digest_mismatch", "the manifest is not the expected bundle")


# --- Member bytes ----------------------------------------------------------------------------


def directory_reader(root: Path) -> MemberReader:
    """Read members below ``root``, opening every path component without following symlinks."""
    root = Path(root)
    if not root.is_absolute() or ".." in root.parts:
        raise BundleRefused("member_unreadable", "the bundle directory must be an absolute path")

    def read(path: str) -> Iterator[bytes]:
        if not isinstance(path, str) or path_problem(path):
            raise BundleRefused("member_path_unsafe", "the member path is unsafe")
        directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        *parents, name = path.split("/")
        fd = os.open("/", directory)
        try:
            for part in (*root.parts[1:], *parents):
                next_fd = os.open(part, directory, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            next_fd = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise BundleRefused("member_unreadable", f"{path} is not a regular file")
            while chunk := os.read(fd, READ_BYTES):
                yield chunk
        finally:
            os.close(fd)

    return read


def _chunks(source: MemberSource, path: str) -> Iterator[bytes]:
    content = source[path] if isinstance(source, Mapping) else source(path)
    if isinstance(content, bytes | bytearray | memoryview):
        yield bytes(content)
        return
    for chunk in content:
        if not isinstance(chunk, bytes):
            raise TypeError("a reader yields bytes")
        yield chunk


def _verify_member(source: MemberSource, member: BundleMember, *, keep: bool = False) -> bytes:
    """Check size and sha256, reading at most one chunk past the declared size.

    Returns the verified bytes when ``keep`` (the bounded index only), so what is parsed is
    what was hashed."""
    digest = hashlib.sha256()
    size = 0
    kept: list[bytes] = []
    try:
        with closing(_chunks(source, member.path)) as chunks:
            for chunk in chunks:
                size += len(chunk)
                if size > member.size:
                    break
                digest.update(chunk)
                if keep:
                    kept.append(chunk)
    except DatasetRefused:
        raise
    except (KeyError, FileNotFoundError):
        raise BundleRefused("member_missing", f"{member.path} is missing") from None
    except Exception as error:  # noqa: BLE001 - any reader failure means the bytes are unverified
        raise BundleRefused(
            "member_unreadable", f"{member.path} cannot be read ({type(error).__name__})"
        ) from None
    if size != member.size:
        relation = "longer" if size > member.size else "shorter"
        raise BundleRefused(
            "member_size_mismatch", f"{member.path} is {relation} than {member.size} bytes"
        )
    if digest.hexdigest() != member.sha256:
        raise BundleRefused("member_digest_mismatch", f"{member.path} has other bytes")
    return b"".join(kept)


# --- Record index ----------------------------------------------------------------------------


def _lines(raw: bytes) -> Iterator[bytes]:
    start = 0
    while start < len(raw):
        end = raw.find(b"\n", start)
        end = len(raw) if end < 0 else end
        yield raw[start:end]
        start = end + 1


def _parse_entry(line: bytes, number: int) -> BundleIndexEntry:
    if not line or len(line) > MAX_INDEX_LINE_BYTES:
        raise BundleRefused("index_malformed", f"line {number} is empty or too long")
    try:
        value = strict_json(line)
    except ValueError:
        raise BundleRefused("index_malformed", f"line {number} is not strict JSON") from None
    if isinstance(value, dict) and "split" in value and value["split"] not in SPLIT_LABELS:
        raise BundleRefused("index_split_unknown", f"line {number} has an unknown split label")
    try:
        return validated(BundleIndexEntry, value, "index_malformed")
    except BundleRefused as error:
        raise BundleRefused(error.code, f"line {number}: {error.detail}") from None


def _entries(manifest: DatasetBundleManifest, raw: bytes) -> Iterator[BundleIndexEntry]:
    """Yield checked entries; the declared counts are checked once the last one is consumed."""
    locatable = {m.path for m in manifest.members if m.path != manifest.record_index.path}
    seen: set[str] = set()
    splits = dict.fromkeys(SPLIT_LABELS, 0)
    for number, line in enumerate(_lines(raw), 1):
        if number > MAX_INDEX_RECORDS:
            raise BundleRefused("index_too_large", "the index has too many records")
        entry = _parse_entry(line, number)
        if entry.record_id in seen:
            raise BundleRefused("index_record_duplicate", f"line {number} repeats a record_id")
        if any(locator.path not in locatable for locator in entry.members):
            raise BundleRefused(
                "index_member_unknown", f"line {number} names no member other than the index"
            )
        seen.add(entry.record_id)
        splits[entry.split] += 1
        yield entry
    if len(seen) != manifest.counts.records or splits != manifest.counts.splits.model_dump():
        raise BundleRefused("count_mismatch", "index records or splits differ from the declared")


def _index_member(manifest: DatasetBundleManifest) -> BundleMember:
    return next(m for m in manifest.members if m.path == manifest.record_index.path)


def read_index_entries(
    manifest: ManifestInput, reader: MemberSource
) -> tuple[BundleIndexEntry, ...]:
    """The verified record index, for example as input to ``group_splits``."""
    checked = build_manifest(manifest)
    return tuple(_entries(checked, _verify_member(reader, _index_member(checked), keep=True)))


def verify_bundle_members(
    manifest: ManifestInput,
    reader: MemberSource,
    *,
    expected_bundle_digest: str | None = None,
) -> BundleVerification:
    """Step 1: every member's size and sha256, then the index shape, ids, locators and counts.

    ``reader`` maps a member path to its bytes: a mapping, a callable returning bytes or chunks,
    or ``directory_reader(root)``. The result is still ``unvalidated``."""
    checked = build_manifest(manifest)
    digest = bundle_digest(checked)
    if expected_bundle_digest is not None:
        _expect_bundle(digest, expected_bundle_digest)
    raw = b""
    for member in checked.members:
        if member.role == "index":
            raw = _verify_member(reader, member, keep=True)
        else:
            _verify_member(reader, member)
    referenced = {locator.path for entry in _entries(checked, raw) for locator in entry.members}
    return BundleVerification(
        bundle_digest=digest,
        members_verified=len(checked.members),
        total_bytes=checked.counts.total_bytes,
        records=checked.counts.records,
        splits=SplitCounts(**checked.counts.splits.model_dump()),
        unreferenced_data_members=sum(
            m.role == "data" and m.path not in referenced for m in checked.members
        ),
    )


# --- Validator binding -----------------------------------------------------------------------


def validation_report_digest(report: ValidationReport) -> str:
    """sha256 of the canonical report without its own ``report_digest`` field."""
    checked = validated(ValidationReport, report, "report_malformed")
    body = checked.model_dump(mode="json", exclude={"report_digest"})
    return hashlib.sha256(canonical_json(body)).hexdigest()


def build_validation_report(
    *,
    bundle_digest: str,
    validator: ValidatorPin,
    status: Literal["ok", "failed"],
    members: int,
    records: int,
    warnings: Iterable[str] = (),
) -> ValidationReport:
    """What a validator writes: the closed summary sealed with its own digest."""
    body = {
        "version": REPORT_VERSION,
        "bundle_digest": bundle_digest,
        "validator": validator,
        "status": status,
        "counts": {"members": members, "records": records},
        "warnings": list(warnings),
    }
    draft = validated(ValidationReport, {**body, "report_digest": "0" * 64}, "report_malformed")
    return validated(
        ValidationReport,
        {**body, "report_digest": validation_report_digest(draft)},
        "report_malformed",
    )


def parse_validation_report(
    value: bytes | ValidationReport | Mapping[str, Any],
) -> ValidationReport:
    """Read an untrusted report and check that its digest still covers its contents."""
    if isinstance(value, bytes):
        if len(value) > MAX_REPORT_BYTES:
            raise BundleRefused("report_too_large", "the validation report exceeds its byte limit")
        try:
            value = strict_json(value)
        except ValueError:
            raise BundleRefused("report_malformed", "the report is not strict JSON") from None
    report = validated(ValidationReport, value, "report_malformed")
    if len(model_bytes(report)) > MAX_REPORT_BYTES:
        raise BundleRefused("report_too_large", "the validation report exceeds its byte limit")
    if validation_report_digest(report) != report.report_digest:
        raise BundleRefused("report_digest_mismatch", "the report changed after it was digested")
    return report


def bind_validation(
    manifest: ManifestInput,
    report: bytes | ValidationReport | Mapping[str, Any],
    *,
    pinned_validator: ValidatorPin,
    expected_report_digest: str | None = None,
) -> ValidationBinding:
    """Step 2: accept an ``ok`` report for this exact bundle from the pinned validator."""
    checked = build_manifest(manifest)
    pin = validated(ValidatorPin, pinned_validator, "validator_digest_mismatch")
    seen = parse_validation_report(report)
    if expected_report_digest is not None and seen.report_digest != expected_report_digest:
        raise BundleRefused("report_digest_mismatch", "the report is not the expected one")
    digest = bundle_digest(checked)
    if seen.bundle_digest != digest:
        raise BundleRefused("report_bundle_mismatch", "the report validated another bundle")
    if seen.validator != pin:
        raise BundleRefused("validator_digest_mismatch", "the report is from another validator")
    if seen.status != "ok":
        raise BundleRefused("validation_failed", "the validator did not accept the bundle")
    if (seen.counts.members, seen.counts.records) != (len(checked.members), checked.counts.records):
        raise BundleRefused("report_count_mismatch", "the validator saw other member/record counts")
    return ValidationBinding(
        version=BINDING_VERSION,
        bundle_digest=digest,
        validator=pin,
        report_digest=seen.report_digest,
        status="validated",
    )


def _require_binding(
    checked: DatasetBundleManifest,
    binding: ValidationBinding | Mapping[str, Any] | None,
    report: bytes | ValidationReport | Mapping[str, Any] | None,
    pinned_validator: ValidatorPin,
    expected_report_digest: str | None,
) -> ValidationBinding:
    """Recompute the binding from the report, and require the held one to equal it."""
    if binding is None or report is None:
        raise BundleRefused("bundle_unvalidated", "the bundle has no bound validation report")
    held = validated(ValidationBinding, binding, "binding_malformed")
    if held.bundle_digest != bundle_digest(checked):
        raise BundleRefused("binding_bundle_mismatch", "the binding is for another bundle")
    if held.validator != validated(ValidatorPin, pinned_validator, "validator_digest_mismatch"):
        raise BundleRefused("validator_digest_mismatch", "the binding is from another validator")
    recomputed = bind_validation(
        checked,
        report,
        pinned_validator=pinned_validator,
        expected_report_digest=expected_report_digest,
    )
    if recomputed != held:
        raise BundleRefused("binding_report_mismatch", "the binding pins another report")
    return held


def require_validated_bundle(
    manifest: ManifestInput,
    binding: ValidationBinding | Mapping[str, Any] | None,
    report: bytes | ValidationReport | Mapping[str, Any] | None,
    reader: MemberSource,
    *,
    pinned_validator: ValidatorPin,
    expected_report_digest: str | None = None,
) -> BundleVerification:
    """Admit a bundle to a holdout or gate, or refuse it.

    A binding is only a record, so it is recomputed from the report rather than believed, and
    every member is hashed again. Without ``expected_report_digest``, the digest recorded in the
    validator stage's custody, a report and binding forged together are not detected. Returns the
    fresh step 1 result."""
    checked = build_manifest(manifest)
    held = _require_binding(checked, binding, report, pinned_validator, expected_report_digest)
    return verify_bundle_members(checked, reader, expected_bundle_digest=held.bundle_digest)


def bundle_status(
    manifest: ManifestInput,
    binding: ValidationBinding | Mapping[str, Any] | None,
    report: bytes | ValidationReport | Mapping[str, Any] | None,
    *,
    pinned_validator: ValidatorPin,
    expected_report_digest: str | None = None,
) -> Literal["unvalidated", "validated"]:
    """The status to display: ``validated`` only if the report recomputes to this binding.

    It reads no member bytes, so it is not an admission check: use ``require_validated_bundle``."""
    checked = build_manifest(manifest)
    try:
        _require_binding(checked, binding, report, pinned_validator, expected_report_digest)
    except BundleRefused:
        return "unvalidated"
    return "validated"
