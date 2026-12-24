"""Strict checks on what goes to a server, and containment of what comes back.

Arguments are checked against the pinned input schema only. A schema may refer to itself but
never to another document, so validating an argument cannot cause a network request.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from jsonschema import Draft7Validator, Draft201909Validator, Draft202012Validator
from referencing import Registry

from ._json import canonical_json, strict_loads
from .envelope import MIN_SCANNABLE_TOKEN, SecretToken
from .errors import (
    ArgumentValidationFailed,
    InvalidRequest,
    ProtocolViolation,
    TokenEchoDetected,
)

MAX_ARGUMENT_BYTES = 256 * 1024
CHECK_TIMEOUT = 10.0  # seconds, with the start of the child process
REAP_TIMEOUT = 2.0  # seconds, for a killed child process to be reaped
MAX_SCHEMA_BYTES = 64 * 1024
MAX_RESULT_TEXT_BYTES = 64 * 1024
MAX_ESCAPE_LEVELS = 3  # JSON inside JSON strings, as the token scan decodes it
MAX_REPORTED_NAMES = 20
MAX_REPORTED_NAME_LENGTH = 64
PRINCIPAL_KINDS = frozenset({"service_account", "user_delegated"})

_DIALECTS: dict[str, Any] = {
    "http://json-schema.org/draft-07/schema": Draft7Validator,
    "https://json-schema.org/draft/2019-09/schema": Draft201909Validator,
    "https://json-schema.org/draft/2020-12/schema": Draft202012Validator,
}
_JSON_ESCAPE = re.compile(r'\\(?:u([0-9a-fA-F]{4})|(["\\/]))')
_UNSUPPORTED_REFERENCES = ("$dynamicRef", "$recursiveRef")


# --- Schemas -----------------------------------------------------------------------------------


def _dialect(schema: Mapping[str, Any]) -> Any:
    """The validator class, or None. MCP's default dialect is 2020-12."""
    declared = schema.get("$schema")
    if declared is None:
        return Draft202012Validator
    return _DIALECTS.get(declared.removesuffix("#")) if isinstance(declared, str) else None


def _resolve_pointer(root: Any, reference: str) -> Any:
    """Follow ``#`` or ``#/a/b``. Raises ``LookupError`` or ``ValueError`` if it leads nowhere."""
    target = root
    for raw in unquote(reference).split("/")[1:]:
        part = raw.replace("~1", "/").replace("~0", "~")
        target = target[int(part)] if isinstance(target, list) else target[part]
    if not isinstance(target, dict | bool):
        raise ValueError("a reference must lead to a schema")
    return target


def _check_references(root: dict[str, Any]) -> None:
    stack: list[tuple[Any, bool]] = [(root, True)]
    while stack:
        node, is_root = stack.pop()
        if isinstance(node, list):
            stack.extend((item, False) for item in node)
        if not isinstance(node, dict):
            continue
        # A string here is the keyword; a property that has one of these names holds a schema.
        if any(isinstance(node.get(name), str) for name in _UNSUPPORTED_REFERENCES):
            raise ValueError("dynamic references are not supported")
        if isinstance(node.get("$id"), str) and not is_root:
            raise ValueError("embedded schema resources are not supported")
        reference = node.get("$ref")
        if isinstance(reference, str):
            if reference != "#" and not reference.startswith("#/"):
                raise ValueError("a reference may only point into the same schema")
            _resolve_pointer(root, reference)
        if isinstance(node.get("pattern"), str):
            re.compile(node["pattern"])
        if isinstance(node.get("patternProperties"), dict):
            for pattern in node["patternProperties"]:
                re.compile(pattern)
        stack.extend((item, False) for item in node.values())


def is_supported_input_schema(schema: Any) -> bool:
    """Whether arguments can be checked against this schema completely and locally."""
    try:
        if not isinstance(schema, dict) or schema.get("type") != "object":
            return False
        if len(canonical_json(schema)) > MAX_SCHEMA_BYTES:
            return False
        dialect = _dialect(schema)
        if dialect is None:
            return False
        dialect.check_schema(schema)
        _check_references(schema)
    except Exception:  # A hostile schema can fail in many ways; each means "not supported".
        return False
    return True


# --- Arguments ---------------------------------------------------------------------------------


def _shown(name: Any) -> str:
    return str(name)[:MAX_REPORTED_NAME_LENGTH]


def _shown_all(names: Iterable[Any]) -> list[str]:
    return sorted(_shown(name) for name in names)[:MAX_REPORTED_NAMES]


class _DeclaredKeys:
    """Finds keys that no applicable part of the schema declares.

    JSON Schema accepts such keys unless ``additionalProperties`` says otherwise. Here a key must
    come from ``properties`` or ``patternProperties``. Below the top level an explicit
    ``additionalProperties`` (not ``false``) also counts: it is how a schema declares a map.
    """

    def __init__(self, validator: Any) -> None:
        self._validator = validator
        self._root = validator.schema
        self._ref_hides_siblings = isinstance(validator, Draft7Validator)

    def _valid(self, schema: Any, value: Any) -> bool:
        return self._validator.evolve(schema=schema).is_valid(value)

    def _applicable(
        self, schemas: Iterable[Any], value: Any, *, every_branch: bool = False
    ) -> list[dict[str, Any]]:
        """These schemas plus every one they apply to the same value."""
        found: list[dict[str, Any]] = []
        seen: set[int] = set()
        stack = list(schemas)
        while stack:
            schema = stack.pop()
            if not isinstance(schema, dict) or id(schema) in seen:
                continue
            seen.add(id(schema))
            if "$ref" in schema:
                stack.append(_resolve_pointer(self._root, schema["$ref"]))
                if self._ref_hides_siblings:
                    continue
            found.append(schema)
            stack.extend(schema.get("allOf", ()))
            for branch in (*schema.get("anyOf", ()), *schema.get("oneOf", ())):
                if every_branch or self._valid(branch, value):
                    stack.append(branch)
            if "if" in schema:
                matched = self._valid(schema["if"], value)
                if every_branch or matched:
                    stack += [schema["if"], schema.get("then")]
                if every_branch or not matched:
                    stack.append(schema.get("else"))
            if isinstance(value, dict):
                for name, dependent in schema.get("dependentSchemas", {}).items():
                    if every_branch or name in value:
                        stack.append(dependent)
        return found

    def top_level(self, value: dict[str, Any]) -> tuple[list[str], list[str]]:
        """``(unknown, accepted)`` argument names, counting every branch of the schema."""
        schemas = self._applicable([self._root], value, every_branch=True)
        accepted = {name for schema in schemas for name in schema.get("properties", {})}
        patterns = [name for schema in schemas for name in schema.get("patternProperties", {})]
        unknown = [
            name
            for name in value
            if name not in accepted and not any(re.search(item, name) for item in patterns)
        ]
        return unknown, list(accepted)

    @staticmethod
    def _key_schemas(schemas: list[dict[str, Any]], key: str, *, top: bool) -> list[Any] | None:
        """The schemas for one key's value, or None if nothing declares the key."""
        declared = False
        children: list[Any] = []
        for schema in schemas:
            matches = [
                child
                for pattern, child in schema.get("patternProperties", {}).items()
                if re.search(pattern, key)
            ]
            if key in schema.get("properties", {}):
                matches.append(schema["properties"][key])
            if not matches and not top:
                matches = [
                    schema[keyword]
                    for keyword in ("additionalProperties", "unevaluatedProperties")
                    if schema.get(keyword, False) is not False
                ]
            declared = declared or bool(matches)
            children += matches
        return children if declared else None

    @staticmethod
    def _item_schemas(schemas: list[dict[str, Any]], index: int) -> list[Any]:
        children: list[Any] = []
        for schema in schemas:
            items = schema.get("items")
            # Older drafts spell prefixItems as an array of items, and the rest additionalItems.
            legacy = isinstance(items, list)
            prefix = items if legacy else schema.get("prefixItems", [])
            rest = schema.get("additionalItems") if legacy else items
            children.append(prefix[index] if index < len(prefix) else rest)
            children.append(schema.get("contains"))
        return children

    def undeclared(self, value: Any) -> list[str | int] | None:
        """The path of the first undeclared key, or None."""
        stack: list[tuple[Any, list[Any], list[str | int]]] = [(value, [self._root], [])]
        while stack:
            node, schemas, path = stack.pop()
            if not isinstance(node, dict | list) or not node:
                continue
            applicable = self._applicable(schemas, node)
            if isinstance(node, list):
                for index, item in enumerate(node):
                    if isinstance(item, dict | list):
                        children = self._item_schemas(applicable, index)
                        stack.append((item, children, [*path, index]))
                continue
            for key, item in node.items():
                found = self._key_schemas(applicable, key, top=not path)
                if found is None:
                    return [*path, key]
                stack.append((item, found, [*path, key]))
        return None


def _require_object(arguments: Any) -> None:
    if not isinstance(arguments, dict) or not all(isinstance(key, str) for key in arguments):
        raise ArgumentValidationFailed("tool arguments must be a JSON object")


def validate_arguments(schema: dict[str, Any], arguments: Any) -> dict[str, Any]:
    """Check arguments against a pinned input schema and return the exact JSON to send.

    Refusals name arguments, as ``StrictArgumentsMCP`` does, and never quote a value.
    """
    _require_object(arguments)
    try:
        encoded = canonical_json(arguments)
        checked = strict_loads(encoded)
    except (TypeError, ValueError, RecursionError):
        raise ArgumentValidationFailed("tool arguments must be plain JSON") from None
    if len(encoded) > MAX_ARGUMENT_BYTES:
        raise ArgumentValidationFailed("tool arguments are too large")
    if not is_supported_input_schema(schema):
        raise ArgumentValidationFailed("the pinned input schema cannot be checked locally")

    # An empty registry: without one jsonschema would fetch a remote reference.
    validator = _dialect(schema)(schema, registry=Registry())
    keys = _DeclaredKeys(validator)
    try:
        unknown, accepted = keys.top_level(checked)
        if unknown:
            raise ArgumentValidationFailed(
                "unknown arguments are not permitted; nothing was sent",
                details={"unknown": _shown_all(unknown), "accepted": _shown_all(accepted)},
            )
        error = next(validator.iter_errors(checked), None)
        if error is not None:
            raise ArgumentValidationFailed(
                "an argument does not match the pinned schema; nothing was sent",
                details={
                    "path": [_shown(part) for part in error.absolute_path][:MAX_REPORTED_NAMES],
                    "keyword": str(error.validator),
                },
            )
        path = keys.undeclared(checked)
    except ArgumentValidationFailed:
        raise
    except Exception:  # For example endless recursion through a self-reference.
        raise ArgumentValidationFailed(
            "the arguments could not be checked against the pinned schema; nothing was sent"
        ) from None
    if path is not None:
        raise ArgumentValidationFailed(
            "an object has a key that the pinned schema does not declare; nothing was sent",
            details={"path": [_shown(part) for part in path][:MAX_REPORTED_NAMES]},
        )
    return checked


def _check_environment() -> dict[str, str]:
    """All that the child process gets: where to import this package and its dependencies from."""
    paths = [str(Path(__file__).resolve().parents[1])]
    if inherited := os.environ.get("PYTHONPATH"):
        paths.append(inherited)
    return {"PYTHONPATH": os.pathsep.join(paths)}


async def _kill_and_reap(child: asyncio.subprocess.Process) -> None:
    """Kill the child and wait for its end, but never longer than ``REAP_TIMEOUT``.

    Before Python 3.13, ``wait()`` returns only once the pipes are closed too, and a stdout
    whose reader is paused on a full buffer never is. Reading it to the end resumes it.
    """
    with contextlib.suppress(ProcessLookupError):
        child.kill()
    # At the limit the event loop still reaps the child, which is already killed. An error here
    # must not replace the one that led here. TimeoutError is an OSError.
    with contextlib.suppress(OSError):
        async with asyncio.timeout(REAP_TIMEOUT):
            while await child.stdout.read(65536):
                pass
            await child.wait()


async def run_check(kind: str, request: bytes, *, limit: float) -> Any:
    """The answer of one check in a child process, which is killed and reaped at the limit.

    ``kind`` is one of the checks in ``_check``. Raises ``OSError`` if the child cannot start,
    ``TimeoutError`` at the limit, and ``ValueError`` if the child gives no usable answer.
    """
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-P",
        "-m",
        "tessera_mcp_broker._check",
        kind,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=_check_environment(),
    )
    try:
        async with asyncio.timeout(limit):
            output, _ = await child.communicate(request)
    finally:
        if child.returncode is None:
            await _kill_and_reap(child)
    if child.returncode != 0:
        raise ValueError("the check failed")
    # In a thread: a snapshot can be megabytes. The time is linear in the size.
    return await asyncio.to_thread(strict_loads, output)


async def validate_arguments_bounded(
    schema: dict[str, Any], arguments: Any, *, limit: float = CHECK_TIMEOUT
) -> dict[str, Any]:
    """``validate_arguments`` that cannot hold up the broker's other requests.

    A server wrote the schema. Even one of plain keywords can take very long to check, and
    neither a thread nor an asyncio timeout can stop that. So every check runs in a child
    process, which is killed at the limit.
    """
    # Before the encoding, which would turn a key such as 1 into "1".
    _require_object(arguments)
    try:
        request = canonical_json([schema, arguments])
    except (TypeError, ValueError, RecursionError):
        raise ArgumentValidationFailed("tool arguments must be plain JSON") from None
    try:
        answer = await run_check("arguments", request, limit=limit)
        if "arguments" in answer:
            return answer["arguments"]
        message, details = answer["message"], answer["details"]
    except TimeoutError:  # Before OSError, which is its base class.
        raise ArgumentValidationFailed(
            "checking the arguments against the pinned schema took too long; nothing was sent"
        ) from None
    except OSError:
        raise ArgumentValidationFailed(
            "the process that checks the arguments could not be started; nothing was sent"
        ) from None
    except (KeyError, TypeError, ValueError):
        raise ArgumentValidationFailed(
            "the arguments could not be checked against the pinned schema; nothing was sent"
        ) from None
    raise ArgumentValidationFailed(message, details=details)


# --- Results -----------------------------------------------------------------------------------


def _token_needles(token: str) -> set[str]:
    """The token, and its base64 at each of the three alignments it can have in a longer text."""
    needles = {token}
    raw = token.encode("utf-8")
    for offset in range(3):
        encoded = base64.b64encode(b"\0" * offset + raw).decode("ascii")
        # Keep only characters made entirely of token bits; the edges depend on the neighbours.
        core = encoded[(offset * 8 + 5) // 6 : (offset + len(raw)) * 8 // 6]
        needles |= {core, core.replace("+", "-").replace("/", "_")}
    return needles


def _json_unescaped(text: str) -> str:
    """The text with JSON string escapes decoded, wherever they are. It need not be JSON."""

    def character(match: re.Match[str]) -> str:
        return chr(int(match[1], 16)) if match[1] else match[2]

    return _JSON_ESCAPE.sub(character, text)


def scan_for_token_echo(
    text: str, tokens: Iterable[SecretToken | str], *, request_sent: bool = False
) -> None:
    """Raise ``TokenEchoDetected`` if the text has a token: exact, URL-encoded, base64,
    or any of these inside JSON strings, nested up to ``MAX_ESCAPE_LEVELS`` deep.

    Tokens shorter than ``MIN_SCANNABLE_TOKEN`` are skipped: they would match ordinary text.
    """
    values = [token.reveal() if isinstance(token, SecretToken) else token for token in tokens]
    needles = {
        needle
        for value in values
        if len(value) >= MIN_SCANNABLE_TOKEN
        for needle in _token_needles(value)
    }
    if not needles:
        return
    # Decoding the text covers every way to encode it: some JSON writes "/" as "\/" or "\u002F".
    forms = {text, unquote(text)}
    for _ in range(MAX_ESCAPE_LEVELS):
        unescaped = _json_unescaped(text)
        if unescaped == text:
            break
        text = unescaped
        forms |= {text, unquote(text)}
    for form in forms:
        if any(needle in form for needle in needles):
            raise TokenEchoDetected(
                "the server's answer contained the connection's own token and was withheld",
                request_sent=request_sent,
            )


def cap_text(text: str, limit: int = MAX_RESULT_TEXT_BYTES) -> tuple[str, bool]:
    """``(text, truncated)``, at most ``limit`` UTF-8 bytes and never a split character."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, False
    return data[:limit].decode("utf-8", "ignore"), True


@dataclass(frozen=True)
class SanitizedResult:
    payload: dict[str, Any]
    is_error: bool
    truncated: bool
    dropped_items: int


def check_principal_kind(value: Any) -> str:
    if not isinstance(value, str) or value not in PRINCIPAL_KINDS:
        raise InvalidRequest("principal_kind must be service_account or user_delegated")
    return value


def sanitize_result(
    result: Mapping[str, Any],
    *,
    connector: str,
    tool: str,
    principal_kind: str,
    tokens: Iterable[SecretToken | str] = (),
) -> SanitizedResult:
    """Reduce a ``tools/call`` result to capped text, marked untrusted.

    ``dropped_items`` counts non-text content items, and ``structuredContent`` as one more.
    """
    check_principal_kind(principal_kind)
    content, is_error = result.get("content", []), result.get("isError", False)
    if not isinstance(content, list) or not isinstance(is_error, bool):
        raise ProtocolViolation("the tool result is malformed", request_sent=True)
    texts: list[str] = []
    dropped = int(result.get("structuredContent") is not None)
    for item in content:
        if not isinstance(item, dict):
            raise ProtocolViolation("the tool result is malformed", request_sent=True)
        if item.get("type") != "text":
            dropped += 1
        elif isinstance(item.get("text"), str):
            texts.append(item["text"])
        else:
            raise ProtocolViolation("the tool result is malformed", request_sent=True)
    text = "\n".join(texts)
    # Before the cut, which could leave part of a token, and across item boundaries.
    tokens = list(tokens)
    scan_for_token_echo(text, tokens, request_sent=True)
    scan_for_token_echo("".join(texts), tokens, request_sent=True)
    capped, truncated = cap_text(text)
    payload = {
        "untrusted": True,
        "source": {"connector": connector, "tool": tool, "principal_kind": principal_kind},
        "content": capped,
    }
    return SanitizedResult(payload, is_error, truncated, dropped)


__all__ = [
    "MAX_ARGUMENT_BYTES",
    "MAX_RESULT_TEXT_BYTES",
    "PRINCIPAL_KINDS",
    "SanitizedResult",
    "cap_text",
    "check_principal_kind",
    "is_supported_input_schema",
    "sanitize_result",
    "scan_for_token_echo",
    "validate_arguments",
    "validate_arguments_bounded",
]
