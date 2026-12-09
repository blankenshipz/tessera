"""The shared canonical JSON helper keeps the reasoning-profile pins byte-identical.

The golden values were computed with the previous hand-written ``json.dumps`` calls.
"""

from __future__ import annotations

import pytest
from mcp_required import require_mcp

require_mcp()

from tessera_agent.mcp_tool_bridge import catalog_sha256  # noqa: E402
from tessera_mcp.harness_binding import _json, sha256  # noqa: E402

CATALOG = [
    {
        "name": "b",
        "description": "café → go",
        "input_schema": {
            "type": "object",
            "properties": {"x": {"type": "string", "description": "→ é"}},
        },
        "ignored": "extra keys are not part of the pin",
    },
    {"name": "a", "description": "plain", "input_schema": {"type": "object"}},
]
CATALOG_SHA256 = "820b270deb21aad2236453bee96864d2016cc9db891115558f3c6499cb06c0e9"

VALUE = {"z": "café →", "a": [1, 2.5, None, True], "n": {"k": "é"}}
VALUE_BYTES = b'{"a":[1,2.5,null,true],"n":{"k":"\\u00e9"},"z":"caf\\u00e9 \\u2192"}'
VALUE_SHA256 = "3ee3af27fd10ef6c1a470331c4d1d362265a000806a2b32e4520ec96066a73ae"


def test_catalog_digest_unchanged():
    assert catalog_sha256(CATALOG) == CATALOG_SHA256
    assert catalog_sha256(list(reversed(CATALOG))) == CATALOG_SHA256


def test_harness_json_unchanged():
    assert _json(VALUE) == VALUE_BYTES
    assert sha256(_json(VALUE)) == VALUE_SHA256


def test_nan_is_refused():
    with pytest.raises(ValueError):
        _json({"a": float("nan")})
    nan_catalog = [{"name": "a", "description": "d", "input_schema": {"x": float("nan")}}]
    # The bridge used to emit a non-JSON NaN token; a tool schema decoded from JSON never has one.
    with pytest.raises(ValueError):
        catalog_sha256(nan_catalog)
