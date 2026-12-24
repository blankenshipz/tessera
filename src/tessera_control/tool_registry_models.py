"""The agent tool manifest shape (ADR 0201): one entry type for platform routes, MCP tools and
module operations.

Version 1 is the shape the first module builder emits (name, route, permission, schemas,
mutation and idempotency facts, refusal codes, side effects). Version 2 adds ``preview_commit``,
``as_of_cursor``, ``cost_class``, ``data_class_out``, ``subtask_inheritable`` and ``available``,
each with a default, so a version 1 document validates unchanged. ``effect_class`` was added to
version 2 later: its default, ``none``, is left out of the canonical form, so the digest of an
entry that does not use it is the one it always had. ``tool_manifest_schema.json``
is the same contract as JSON Schema for module authors; this module is what the platform runs.

Permission tiers:

* ``read`` changes nothing.
* ``propose`` records a proposal or a computed result; it never decides.
* ``decide_delegated`` decides only inside an owner-granted delegation.
* ``owner`` is never loop-callable and never reachable under an agent scope.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

Permission = Literal["read", "propose", "decide_delegated", "owner"]
CursorSupport = Literal["none", "accepts", "accepts_and_echoes"]
CostClass = Literal["free", "metered_compute", "metered_model", "metered_provider"]
DataClassOut = Literal["public", "private_derived", "private", "sealed", "mixed"]
# What a call can set in motion outside the control plane's own records.
EffectClass = Literal["none", "compute", "external_service", "physical"]

MANIFEST_VERSIONS = (1, 2)
CURRENT_MANIFEST_VERSION = 2
PERMISSIONS: tuple[Permission, ...] = ("read", "propose", "decide_delegated", "owner")
PERMISSION_TEXT = {
    "read": "changes nothing",
    "propose": "records a proposal or computed result; never decides",
    "decide_delegated": "agent decision inside an owner-granted delegation",
    "owner": "owner only; not loop-callable",
}
REFUSAL_SHAPE = {"detail": "string", "code": "string"}

# Platform-reserved refusal codes. A module may list them but must not give them another meaning.
GENERIC_REFUSAL_CODES = frozenset(
    {
        "forbidden",
        "invalid",
        "invalid_request",
        "not_found",
        "conflict",
        "owner_only",
        "tool_not_allowed",
        "tool_unavailable",
        "catalog_digest_mismatch",
        "budget_exceeded",
        "outside_delegation",
        "self_approval",
        "self_approval_undeterminable",
        "preview_required",
        "preview_mismatch",
        "preview_stale",
        "preview_expired",
        "preview_used",
        "cursor_unsupported",
        "cursor_unavailable",
        "run_stopped",
        "killed",
        "data_class_refused",
    }
)

NAME = re.compile(r"^[a-z][a-z0-9_.]{2,127}$")
CODE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")

# Fields that change what a tool does or who may call it. ``side_effects`` is prose for people
# and stays out, so rewording it never invalidates a pinned run. ``effect_class`` is behaviour too,
# but ``ManifestEntry.behaviour`` adds it only when it is not the default.
BEHAVIOUR_FIELDS = (
    "name",
    "module",
    "method",
    "path",
    "aliases",
    "permission",
    "loop_callable",
    "mcp_tool",
    "mcp_scope",
    "mcp_input_schema",
    "input_schema",
    "output_schema",
    "mutates",
    "idempotent",
    "idempotency_key_required",
    "refusal_codes",
    "preview_commit",
    "as_of_cursor",
    "cost_class",
    "data_class_out",
    "subtask_inheritable",
    "available",
)


def canonical_json_bytes(value: Any, *, ascii_only: bool = False) -> bytes:
    """Canonical JSON: sorted keys, no whitespace, UTF-8, no NaN.

    ``ascii_only=False`` is byte-identical to the canonical form the reasoning runtime's tool
    catalog pin has always used (``mcp_tool_bridge.catalog_sha256``), so existing pins hold.
    """
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=ascii_only,
        allow_nan=False,
    ).encode("utf-8")


def sha256_hex(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class ManifestEntry(BaseModel):
    """One tool. Unknown keys and unknown permission values are refused."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    module: str = "platform"
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "LOCAL"]
    path: Annotated[str, Field(min_length=1)]
    aliases: tuple[str, ...] = ()
    permission: Permission
    loop_callable: bool = False
    mcp_tool: str | None = None
    mcp_scope: str | None = None
    mcp_input_schema: dict[str, Any] | None = None
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    mutates: bool
    idempotent: bool
    idempotency_key_required: bool
    refusal_codes: tuple[str, ...]
    side_effects: str | None = None
    preview_commit: bool = False
    as_of_cursor: CursorSupport = "none"
    cost_class: CostClass = "free"
    data_class_out: DataClassOut = "private_derived"
    subtask_inheritable: bool = True
    available: bool = True
    effect_class: EffectClass = "none"

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not NAME.fullmatch(value):
            raise ValueError("tool name must match " + NAME.pattern)
        return value

    @field_validator("refusal_codes")
    @classmethod
    def _codes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not CODE.fullmatch(code) for code in value):
            raise ValueError("refusal codes must match " + CODE.pattern)
        return tuple(sorted(set(value)))

    @field_validator("as_of_cursor", mode="before")
    @classmethod
    def _cursor(cls, value: Any) -> Any:
        if value is True:
            return "accepts_and_echoes"
        if value is False:
            return "none"
        return value

    @model_validator(mode="before")
    @classmethod
    def _inheritable_default(cls, data: Any) -> Any:
        # A delegated decision is never inherited by a subtask; everything else is by default.
        if isinstance(data, dict) and data.get("subtask_inheritable") is None:
            data = {**data, "subtask_inheritable": data.get("permission") != "decide_delegated"}
        return data

    @model_validator(mode="after")
    def _rules(self) -> ManifestEntry:
        if self.permission == "owner" and self.loop_callable:
            raise ValueError("an owner entry is never loop_callable")
        if self.permission == "owner" and self.mcp_scope is not None:
            raise ValueError("an owner entry is never reachable under an agent scope")
        if self.effect_class == "physical" and self.loop_callable:
            raise ValueError("a physical entry is never loop_callable")
        if self.permission == "read" and self.mutates:
            raise ValueError("a read entry cannot mutate")
        if self.loop_callable and self.mutates and not self.idempotency_key_required:
            raise ValueError("a loop-callable mutating entry requires an idempotency key")
        if self.preview_commit and not self.mutates:
            raise ValueError("preview_commit applies only to mutating entries")
        if self.permission == "decide_delegated" and self.subtask_inheritable:
            raise ValueError("a decide_delegated entry is never subtask_inheritable")
        if (
            self.loop_callable
            and self.permission != "decide_delegated"
            and any("approve" in text.lower() for text in (self.name, self.path, *self.aliases))
        ):
            raise ValueError("only a decide_delegated entry named for approval is loop_callable")
        return self

    @model_serializer(mode="wrap")
    def _keep_effect_undeclared(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # A dump that wrote the default would read back as a declared effect.
        data = handler(self)
        if "effect_class" not in self.model_fields_set:
            data.pop("effect_class", None)
        return data

    def behaviour(self) -> dict[str, Any]:
        data = self.model_dump(mode="json")
        found = {key: data[key] for key in BEHAVIOUR_FIELDS}
        if self.effect_class != "none":
            found["effect_class"] = self.effect_class
        return found

    def spec_sha256(self) -> str:
        return sha256_hex(canonical_json_bytes(self.behaviour()))


class ManifestDocument(BaseModel):
    """A whole manifest: version 1 (as the first module builder emits it) or version 2."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    manifest_version: Literal[1, 2]
    module: str = "platform"
    module_version: str | None = None
    refusal_shape: dict[str, str] = Field(default_factory=lambda: dict(REFUSAL_SHAPE))
    permissions: dict[Permission, str] = Field(default_factory=lambda: dict(PERMISSION_TEXT))
    sources: dict[str, str] | None = None
    meta: dict[str, Any] | None = None
    tools: list[ManifestEntry]
    defs: dict[str, Any] = Field(default_factory=dict, alias="$defs")

    @field_validator("refusal_shape")
    @classmethod
    def _shape(cls, value: dict[str, str]) -> dict[str, str]:
        if value != REFUSAL_SHAPE:
            raise ValueError("refusal_shape must be {detail, code}")
        return value

    @model_validator(mode="before")
    @classmethod
    def _stamp_module(cls, data: Any) -> Any:
        # Entries inherit the document's module unless they name their own.
        if isinstance(data, dict) and isinstance(data.get("tools"), list):
            module = data.get("module", "platform")
            data = {
                **data,
                "tools": [
                    {"module": module, **tool} if isinstance(tool, dict) else tool
                    for tool in data["tools"]
                ],
            }
        return data

    @model_validator(mode="after")
    def _unique(self) -> ManifestDocument:
        names = [entry.name for entry in self.tools]
        if len(set(names)) != len(names):
            raise ValueError("tool names must be unique within a manifest")
        return self
