"""Closed models for typed multi-file dataset bundles.

A bundle is a small canonical manifest over content-addressed files; it is not a blob store.
Core hashes and sizes the members and reads one small NDJSON index. It never opens a scientific
format: a pinned validator does that and reports back (``ValidationReport``).
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from typing import Annotated, Any, Literal, TypeVar, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from .artifact_limits import ABSOLUTE_MAX_ARTIFACT_BYTES
from .availability import AvailableAt, parse_available_at
from .data_class import DataClass
from .dataset_snapshot_models import ClosedModel, Digest

BUNDLE_VERSION = "tessera-dataset-bundle-v1"
REPORT_VERSION = "tessera-bundle-validation-report-v1"
BINDING_VERSION = "tessera-bundle-validation-binding-v1"
VERIFICATION_VERSION = "tessera-bundle-verification-v1"

MAX_MEMBERS = 4096
MAX_BUNDLE_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_PATH_CHARS = 512
MAX_INDEX_BYTES = 64 * 1024 * 1024
MAX_INDEX_RECORDS = 1_000_000
MAX_INDEX_LINE_BYTES = 64 * 1024
MAX_RECORD_MEMBERS = 64
MAX_GROUP_KEYS = 32
MAX_REPORT_BYTES = 64 * 1024
MAX_REPORT_WARNINGS = 64
MAX_ZARR_SHARDS = 1024

NDJSON_MEDIA_TYPE = "application/x-ndjson"
ZARR_SHARD_MEDIA_TYPE = "application/vnd.zarr.shard"
ZARR_ZIP_MEDIA_TYPES = frozenset({"application/zip", "application/vnd.zarr+zip"})

SplitLabel = Literal["train", "validation", "test", "holdout", "sealed"]
SPLIT_LABELS: tuple[str, ...] = get_args(SplitLabel)


class DatasetRefused(ValueError):
    """A fail-closed refusal with a stable machine-readable ``code``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail[:500]
        super().__init__(f"{code}: {self.detail}")


class BundleRefused(DatasetRefused):
    """A bundle, its index, its bytes or its validation evidence was refused."""


BUNDLE_REFUSAL_CODES = frozenset(
    {
        "manifest_malformed",
        "manifest_too_large",
        "manifest_not_canonical",
        "bundle_digest_mismatch",
        "member_path_unsafe",
        "member_path_duplicate",
        "zarr_unpacked",
        "index_member_missing",
        "index_member_invalid",
        "count_mismatch",
        "member_missing",
        "member_unreadable",
        "member_size_mismatch",
        "member_digest_mismatch",
        "index_too_large",
        "index_malformed",
        "index_split_unknown",
        "index_record_duplicate",
        "index_member_unknown",
        "report_malformed",
        "report_too_large",
        "report_digest_mismatch",
        "report_bundle_mismatch",
        "report_count_mismatch",
        "validator_digest_mismatch",
        "validation_failed",
        "bundle_unvalidated",
        "binding_malformed",
        "binding_bundle_mismatch",
        "binding_report_mismatch",
    }
)


class RevalidatedModel(ClosedModel):
    """A closed model that never trusts an instance, at the top level or nested.

    By default pydantic accepts an existing instance unchecked, although ``model_construct`` and
    ``model_copy`` build instances that were never validated."""

    model_config = ConfigDict(revalidate_instances="always")


# --- Canonical and strict JSON ---------------------------------------------------------------


# One encoder for all calls: ``json.dumps`` builds a new one each time, and locks encode per record.
_ENCODER = json.JSONEncoder(sort_keys=True, separators=(",", ":"), allow_nan=False)


def canonical_json(value: Any) -> bytes:
    """Sorted-key compact ASCII JSON without a final newline, the snapshot manifest form."""
    return _ENCODER.encode(value).encode("utf-8")


def model_bytes(model: BaseModel) -> bytes:
    return canonical_json(model.model_dump(mode="json"))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _reject_constant(_: str) -> Any:
    raise ValueError("nonfinite JSON number")


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("nonfinite JSON number")
    return value


_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_object, parse_constant=_reject_constant, parse_float=_finite
)


def strict_json(raw: bytes) -> Any:
    """Parse UTF-8 JSON; duplicate keys, non-finite numbers and deep nesting are ``ValueError``."""
    try:
        return _DECODER.decode(raw.decode("utf-8"))
    except RecursionError:
        raise ValueError("JSON is nested too deeply") from None


def first_problem(error: ValidationError) -> tuple[str, str]:
    """(error type, bounded description) without echoing the rejected input."""
    problems = error.errors(include_url=False, include_input=False, include_context=False)
    # A named refusal is more useful than the generic shape errors found beside it.
    problem = next((p for p in problems if p["type"] in BUNDLE_REFUSAL_CODES), problems[0])
    where = ".".join(ascii(part)[:80].strip("'") for part in problem["loc"][:6])
    return problem["type"], f"{where or 'document'}: {problem['msg'][:200]}"


ModelT = TypeVar("ModelT", bound=BaseModel)


def validated(model: type[ModelT], value: Any, malformed: str) -> ModelT:
    """Validate untrusted (or already built) ``value``; every failure is a ``BundleRefused``."""
    try:
        if isinstance(value, BaseModel):
            # Never trust an instance: ``model_construct`` and ``model_copy`` skip validation.
            # Instances nested in a mapping are checked again by ``RevalidatedModel``.
            value = value.model_dump(warnings=False)
        if not isinstance(value, Mapping):
            raise BundleRefused(malformed, "a JSON object is required")
        return model.model_validate(dict(value))
    except ValidationError as error:
        kind, detail = first_problem(error)
        code = kind if kind in BUNDLE_REFUSAL_CODES else malformed
        raise BundleRefused(code, detail) from None
    except DatasetRefused:
        raise
    except (ValueError, TypeError, AttributeError, RecursionError) as error:
        raise BundleRefused(malformed, f"unreadable value ({type(error).__name__})") from None


# --- Field types -----------------------------------------------------------------------------


def _as_tuple(value: Any) -> Any:
    return tuple(value) if isinstance(value, list) else value


JsonArray = BeforeValidator(_as_tuple)


# Characters that ``str.isprintable`` accepts or may accept but that normally draw nothing:
# Unicode Default_Ignorable_Code_Point (DerivedCoreProperties.txt), then blank symbols and fillers,
# then joiners, the hieroglyph mirror control and the object placeholder.
_INVISIBLE = re.compile(
    "["
    r"\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e"
    r"\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8"
    r"\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff"
    r"\u2800\U00013441\U00013442\U00016fe4\U0001d159"
    r"\u2d7f\U0001107f\U00013440\ufffc"
    "]"
)

# Marks that draw nothing themselves and only change neighbours of their own script. Ordinary words
# need them (Khmer and Burmese stack consonants this way), so they are refused only where they have
# nothing to act on. Stackers (Indic_Syllabic_Category=Invisible_Stacker) -> blocks of the script:
_STACKERS = {
    "\u1039": "\u1000-\u109f\ua9e0-\ua9ff\uaa60-\uaa7f",  # Myanmar
    "\u17d2": "\u1780-\u17ff",  # Khmer
    "\u1a60": "\u1a20-\u1aaf",  # Tai Tham
    "\u1bab": "\u1b80-\u1bbf",  # Sundanese
    "\uaaf6": "\uaae0-\uaaff\uabc0-\uabff",  # Meetei Mayek
    "\U00010a3f": "\U00010a00-\U00010a5f",  # Kharoshthi
    "\U00011133": "\U00011100-\U0001114f",  # Chakma
    "\U000113d0": "\U00011380-\U000113ff",  # Tulu-Tigalari
    "\U0001193e": "\U00011900-\U0001195f",  # Dives Akuru
    "\U00011a47": "\U00011a00-\U00011a4f",  # Zanabazar Square
    "\U00011a99": "\U00011a50-\U00011aaf",  # Soyombo
    "\U00011d45": "\U00011d00-\U00011d5f",  # Masaram Gondi
    "\U00011d97": "\U00011d60-\U00011daf",  # Gunjala Gondi
    "\U00011f42": "\U00011f00-\U00011f5f",  # Kawi
}
_STACKER = re.compile("[" + "".join(_STACKERS) + "]")
_STACKED = {mark: re.compile(f"[{blocks}]") for mark, blocks in _STACKERS.items()}
# The Duployan thick letter selector, then the SignWriting fill and rotation modifiers.
_STRAY_MODIFIER = re.compile(
    r"(?<![\U0001bc00-\U0001bc99])\U0001bc9d"
    r"|(?<![\U0001d800-\U0001da8b])[\U0001da9b-\U0001da9f]"
    r"|(?<![\U0001d800-\U0001da8b\U0001da9b-\U0001da9f])[\U0001daa1-\U0001daaf]"
)


def _has_stray_mark(value: str) -> bool:
    """Whether a stacker is not between characters of its script, or a modifier has no base."""
    for match in _STACKER.finditer(value):
        script = _STACKED[match.group()]
        before, after = value[: match.start()][-1:], value[match.end() :][:1]
        if not (
            script.match(before) and script.match(after) and unicodedata.category(after) == "Lo"
        ):
            return True
    return _STRAY_MODIFIER.search(value) is not None


def is_clean_text(value: Any, limit: int = 200) -> bool:
    """Trimmed NFC text without control, surrogate, joiner, blank or stray invisible characters.

    This removes invisible differences only. Different visible characters that look alike, such
    as Latin and Cyrillic ``a``, stay different values."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= limit
        and value.isprintable()
        and value == value.strip()
        and _INVISIBLE.search(value) is None
        and not _has_stray_mark(value)
        and unicodedata.is_normalized("NFC", value)
    )


def is_group_key(value: Any) -> bool:
    """Clean text that is also NFKC and has no repeated spaces.

    Other spellings are refused rather than rewritten, so stored keys stay as supplied and exact
    comparison cannot separate two compatibility or spacing variants of one group."""
    return is_clean_text(value) and "  " not in value and unicodedata.is_normalized("NFKC", value)


def _clean_text(value: str) -> str:
    if not is_clean_text(value, 500):
        raise ValueError("text must be trimmed, visible and NFC-normalized")
    return value


def _group_key(value: str) -> str:
    if not is_group_key(value):
        raise ValueError("a group key must be trimmed, visible, single-spaced and NFKC-normalized")
    return value


NAMESPACE_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"
RECORD_ID_PATTERN = r"^[!-~]{1,200}$"
CleanText = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_clean_text)]
WarningText = Annotated[str, Field(min_length=1, max_length=500), AfterValidator(_clean_text)]
GroupKey = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_group_key)]
GroupNamespace = Annotated[str, StringConstraints(pattern=NAMESPACE_PATTERN)]
RecordId = Annotated[str, StringConstraints(pattern=RECORD_ID_PATTERN)]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
SchemaId = Annotated[
    str,
    StringConstraints(max_length=128, pattern=r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)+$"),
]
MediaType = Annotated[
    str,
    StringConstraints(
        max_length=128, pattern=r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9.+_-]*$"
    ),
]
LicenceLabel = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
Count = Annotated[int, Field(ge=0, le=MAX_INDEX_RECORDS)]

_PATH_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-+=@,() ")


def path_problem(path: str) -> str | None:
    """Why ``path`` is not a safe portable relative path, or None."""
    if not 1 <= len(path) <= MAX_PATH_CHARS:
        return f"a member path has 1 to {MAX_PATH_CHARS} characters"
    if path.startswith("/"):
        return "a member path must be relative"
    for part in path.split("/"):
        if part in ("", ".", ".."):
            return "a member path may not have empty, '.' or '..' segments"
        if len(part) > 255 or part != part.strip(" ") or part.endswith("."):
            return "a member path segment is too long or ends ambiguously"
        if not _PATH_CHARS.issuperset(part):
            return "a member path uses portable ASCII characters only"
    return None


def _safe_path(value: str) -> str:
    problem = path_problem(value)
    if problem:
        raise PydanticCustomError("member_path_unsafe", problem)
    return value


MemberPath = Annotated[str, AfterValidator(_safe_path)]


# --- Manifest --------------------------------------------------------------------------------


class BundleMember(RevalidatedModel):
    path: MemberPath
    sha256: Digest
    size: Annotated[int, Field(ge=1, le=ABSOLUTE_MAX_ARTIFACT_BYTES)]
    media_type: MediaType
    role: Literal["data", "index", "metadata", "report"]


class RecordIndexRef(RevalidatedModel):
    path: MemberPath
    format: Literal["ndjson"]


class UnitDeclaration(RevalidatedModel):
    quantity: Slug
    unit: CleanText


class FrameDeclaration(RevalidatedModel):
    name: Slug
    parent: Slug | None = None
    convention: CleanText | None = None


class BundleProvenance(RevalidatedModel):
    """Declared origin. Nothing here is verified, and ``data_class`` grants no release."""

    kind: Literal["synthetic", "local", "published"]
    reference: Annotated[str, StringConstraints(pattern=r"^[!-~]{1,2048}$")]
    licence_labels: Annotated[
        tuple[LicenceLabel, ...], JsonArray, Field(min_length=1, max_length=8)
    ]
    data_class: DataClass
    producing_attempt: Annotated[str, StringConstraints(pattern=r"^[!-~]{1,200}$")] | None = None
    conversion_tool_digest: Digest | None = None

    @field_validator("licence_labels")
    @classmethod
    def sorted_labels(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("licence labels must be unique")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def run_output_is_private(self) -> BundleProvenance:
        if self.producing_attempt is not None and self.data_class == "public":
            raise ValueError("a bundle produced by an attempt is never declared public")
        return self


class SplitCounts(RevalidatedModel):
    train: Count = 0
    validation: Count = 0
    test: Count = 0
    holdout: Count = 0
    sealed: Count = 0

    def total(self) -> int:
        return sum(getattr(self, label) for label in SPLIT_LABELS)


class DeclaredCounts(RevalidatedModel):
    records: Annotated[int, Field(ge=1, le=MAX_INDEX_RECORDS)]
    total_bytes: Annotated[int, Field(ge=1)]
    splits: SplitCounts


_ZARR_MARKERS = frozenset({".zarray", ".zgroup", ".zattrs", ".zmetadata", "zarr.json"})


def _zarr_problem(members: tuple[BundleMember, ...]) -> str | None:
    """Only a zipped store (``x.zarr.zip``) or a bounded store of declared shards is one dataset.

    A sharded store has its own ``<store>/zarr.json``; nested node metadata does not replace it.
    The shard media type is a declaration; whether the bytes really are shards is for the
    pinned validator to establish. The per-store bound holds either way."""
    shards: Counter[str] = Counter()
    stores: set[str] = set()
    rooted: set[str] = set()
    for member in members:
        parts = member.path.split("/")
        *directories, name = (part.casefold() for part in parts)
        depth = next((i for i, part in enumerate(directories) if part.endswith(".zarr")), None)
        if depth is None:
            if (
                name in _ZARR_MARKERS
                or name.endswith(".zarr")
                or ("zarr" in member.media_type and member.media_type not in ZARR_ZIP_MEDIA_TYPES)
            ):
                return "Zarr outside a sharded '.zarr/' store must be one zipped member"
            if name.endswith(".zarr.zip") and member.media_type not in ZARR_ZIP_MEDIA_TYPES:
                return "a zipped Zarr member must declare a zip media type"
            continue
        store = "/".join(parts[: depth + 1])
        stores.add(store)
        if parts[-1] == "zarr.json":
            if member.media_type != "application/json" and not member.media_type.endswith("+json"):
                return "zarr.json must declare a JSON media type"
            if member.path == f"{store}/zarr.json":
                rooted.add(store)
        elif member.media_type == ZARR_SHARD_MEDIA_TYPE and name not in _ZARR_MARKERS:
            shards[store] += 1
        else:
            return "an unpacked Zarr store is refused; zip it or use declared shards"
    if not stores == rooted == set(shards):
        return "a sharded Zarr store needs zarr.json at its root and at least one shard"
    if any(count > MAX_ZARR_SHARDS for count in shards.values()):
        return f"a sharded Zarr store has at most {MAX_ZARR_SHARDS} shards"
    return None


class DatasetBundleManifest(RevalidatedModel):
    """Identity, members, index reference, units, provenance and declared counts.

    Members, units and frames are sorted on construction, so input order never changes the
    digest."""

    version: Literal["tessera-dataset-bundle-v1"]
    schema_id: SchemaId
    schema_version: Annotated[int, Field(ge=1, le=1_000_000)]
    members: Annotated[
        tuple[BundleMember, ...], JsonArray, Field(min_length=2, max_length=MAX_MEMBERS)
    ]
    record_index: RecordIndexRef
    units: Annotated[tuple[UnitDeclaration, ...], JsonArray, Field(max_length=256)] = ()
    frames: Annotated[tuple[FrameDeclaration, ...], JsonArray, Field(max_length=256)] = ()
    clock_source: CleanText | None = None
    provenance: BundleProvenance
    counts: DeclaredCounts

    @field_validator("members")
    @classmethod
    def distinct_members(cls, value: tuple[BundleMember, ...]) -> tuple[BundleMember, ...]:
        paths = {member.path.casefold() for member in value}
        if len(paths) != len(value):
            raise PydanticCustomError(
                "member_path_duplicate", "member paths must be unique without case aliases"
            )
        for path in paths:
            parts = path.split("/")
            if any("/".join(parts[:end]) in paths for end in range(1, len(parts))):
                raise PydanticCustomError(
                    "member_path_duplicate", "a member path is also the directory of another"
                )
        problem = _zarr_problem(value)
        if problem:
            raise PydanticCustomError("zarr_unpacked", problem)
        return tuple(sorted(value, key=lambda member: member.path))

    @field_validator("units")
    @classmethod
    def distinct_units(cls, value: tuple[UnitDeclaration, ...]) -> tuple[UnitDeclaration, ...]:
        if len({unit.quantity for unit in value}) != len(value):
            raise ValueError("unit quantities must be unique")
        return tuple(sorted(value, key=lambda unit: unit.quantity))

    @field_validator("frames")
    @classmethod
    def frame_forest(cls, value: tuple[FrameDeclaration, ...]) -> tuple[FrameDeclaration, ...]:
        parents = {frame.name: frame.parent for frame in value}
        if len(parents) != len(value):
            raise ValueError("frame names must be unique")
        for name in parents:
            seen: set[str] = set()
            current: str | None = name
            while current is not None:
                if current in seen or current not in parents:
                    raise ValueError("frame parents must be declared and acyclic")
                seen.add(current)
                current = parents[current]
        return tuple(sorted(value, key=lambda frame: frame.name))

    @model_validator(mode="after")
    def index_and_counts(self) -> DatasetBundleManifest:
        index = next((m for m in self.members if m.path == self.record_index.path), None)
        if index is None:
            raise PydanticCustomError(
                "index_member_missing", "the record index must name a bundle member"
            )
        if (
            index.role != "index"
            or index.media_type != NDJSON_MEDIA_TYPE
            or sum(member.role == "index" for member in self.members) != 1
        ):
            raise PydanticCustomError(
                "index_member_invalid", "exactly one NDJSON member must have the index role"
            )
        if index.size > MAX_INDEX_BYTES:
            raise PydanticCustomError("index_too_large", "the record index exceeds its byte limit")
        if self.counts.splits.total() != self.counts.records:
            raise PydanticCustomError(
                "count_mismatch", "declared split counts must sum to the declared records"
            )
        if self.counts.total_bytes != sum(member.size for member in self.members):
            raise PydanticCustomError(
                "count_mismatch", "declared total bytes must equal the sum of member sizes"
            )
        return self


# --- Record index ----------------------------------------------------------------------------


class MemberLocator(RevalidatedModel):
    """A member and an opaque selector inside it, which core never interprets."""

    path: MemberPath
    selector: CleanText | None = None


class BundleIndexEntry(RevalidatedModel):
    """One line of the NDJSON record index."""

    record_id: RecordId
    members: Annotated[
        tuple[MemberLocator, ...], JsonArray, Field(min_length=1, max_length=MAX_RECORD_MEMBERS)
    ]
    split: SplitLabel
    group_keys: Annotated[dict[GroupNamespace, GroupKey], Field(max_length=MAX_GROUP_KEYS)] = {}
    quality: Slug | None = None
    outcome: Slug | None = None
    available_at: AvailableAt | None = None

    @field_validator("available_at")
    @classmethod
    def real_available_at(cls, value: str | None) -> str | None:
        parse_available_at(value)
        return value


# --- Verification evidence -------------------------------------------------------------------


class BundleVerification(RevalidatedModel):
    """What core established from bytes. It never says the scientific contents are valid."""

    version: Literal["tessera-bundle-verification-v1"] = VERIFICATION_VERSION
    bundle_digest: Digest
    members_verified: int
    total_bytes: int
    records: int
    splits: SplitCounts
    unreferenced_data_members: int
    status: Literal["unvalidated"] = "unvalidated"


class ValidatorPin(RevalidatedModel):
    kind: Literal["image", "script"]
    digest: Digest


class ValidationCounts(RevalidatedModel):
    members: Annotated[int, Field(ge=0, le=MAX_MEMBERS)]
    records: Count


class ValidationReport(RevalidatedModel):
    """The validator's small strict JSON summary. ``report_digest`` covers every other field."""

    version: Literal["tessera-bundle-validation-report-v1"]
    bundle_digest: Digest
    validator: ValidatorPin
    status: Literal["ok", "failed"]
    counts: ValidationCounts
    warnings: Annotated[tuple[WarningText, ...], JsonArray, Field(max_length=MAX_REPORT_WARNINGS)]
    report_digest: Digest


class ValidationBinding(RevalidatedModel):
    """Pins one accepted report to one bundle and one validator."""

    version: Literal["tessera-bundle-validation-binding-v1"]
    bundle_digest: Digest
    validator: ValidatorPin
    report_digest: Digest
    status: Literal["validated"]
