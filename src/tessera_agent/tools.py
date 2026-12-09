"""The agent tool registry, under the import path agent-loop code uses (ADR 0201).

The registry lives in the control plane (``tessera_control.tool_registry``); this module only
re-exports it so a loop runtime depends on one name.
"""

from tessera_control.agent_tool_cursor import decode_cursor, encode_cursor, read_at_cursor
from tessera_control.agent_tool_preview import (
    CallContext,
    Evaluation,
    NoteSink,
    PreviewAdapter,
    SubmitCampaignAdapter,
    WriteNoteAdapter,
    commit,
    preview,
)
from tessera_control.tool_registry import (
    Refusal,
    RunToolset,
    ToolCall,
    ToolForbidden,
    ToolRefused,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    build_platform_manifest,
    catalog_digest,
    load_module_manifest,
    platform_registry,
)
from tessera_control.tool_registry_models import (
    GENERIC_REFUSAL_CODES,
    ManifestDocument,
    ManifestEntry,
    Permission,
)

__all__ = [
    "GENERIC_REFUSAL_CODES",
    "CallContext",
    "Evaluation",
    "ManifestDocument",
    "ManifestEntry",
    "NoteSink",
    "Permission",
    "PreviewAdapter",
    "Refusal",
    "RunToolset",
    "SubmitCampaignAdapter",
    "ToolCall",
    "ToolForbidden",
    "ToolRefused",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "WriteNoteAdapter",
    "build_platform_manifest",
    "catalog_digest",
    "commit",
    "decode_cursor",
    "encode_cursor",
    "load_module_manifest",
    "platform_registry",
    "preview",
    "read_at_cursor",
]
