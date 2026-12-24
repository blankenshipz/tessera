"""Arguments are checked before anything is sent; results are reduced to capped, marked text."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import sys
from urllib.parse import quote

from mcp_required import require_mcp

require_mcp()

import pytest  # noqa: E402

from tessera_mcp_broker import (  # noqa: E402
    MAX_ARGUMENT_BYTES,
    MAX_RESULT_TEXT_BYTES,
    ArgumentValidationFailed,
    InvalidRequest,
    ProtocolViolation,
    SecretToken,
    TokenEchoDetected,
    cap_text,
    is_supported_input_schema,
    sanitize_result,
    scan_for_token_echo,
    validate_arguments,
    validate_arguments_bounded,
    validation,
)
from tessera_mcp_broker.validation import run_check  # noqa: E402

from .conftest import ECHO, PATIENT, TOKEN, run, text_result  # noqa: E402

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "maxLength": 20},
        "count": {"type": "integer", "minimum": 1},
        "owner": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "tags": {"type": "array"}},
            "required": ["name"],
        },
        "rows": {
            "type": "array",
            "items": {"type": "object", "properties": {"id": {"type": "integer"}}},
        },
        "labels": {"type": "object", "additionalProperties": {"type": "string"}},
    },
    "required": ["title"],
}


def _call(fake, arguments=None, **client_options):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            fake.network.dialed.clear()
            async with fake.client(**client_options) as client:
                return await client.call_tool(
                    pinned,
                    ECHO,
                    {"text": "hi"} if arguments is None else arguments,
                    principal_kind="user_delegated",
                )

    return run(scenario())


def _clean(result, tokens=(TOKEN,)):
    return sanitize_result(
        result, connector="example", tool=ECHO, principal_kind="service_account", tokens=tokens
    )


# --- Arguments ---------------------------------------------------------------------------------


def test_valid_arguments_come_back_as_an_equal_copy():
    arguments = {
        "title": "t",
        "count": 2,
        "owner": {"name": "n", "tags": [1, "free-form"]},
        "rows": [{"id": 1}, {}],
        "labels": {"anything": "goes"},
    }
    checked = validate_arguments(SCHEMA, arguments)
    assert checked == arguments
    assert checked is not arguments and checked["owner"] is not arguments["owner"]


def test_an_undeclared_key_is_refused_though_the_schema_allows_it_by_omission():
    assert "additionalProperties" not in SCHEMA
    with pytest.raises(ArgumentValidationFailed) as caught:
        validate_arguments(SCHEMA, {"title": "t", "bcc": "PRIVATE-VALUE"})
    assert caught.value.code == "argument_validation_failed"
    assert caught.value.details["unknown"] == ["bcc"]
    assert caught.value.details["accepted"] == sorted(SCHEMA["properties"])
    assert "PRIVATE-VALUE" not in json.dumps(caught.value.as_dict())


@pytest.mark.parametrize("extra", [True, {}, {"type": "string"}])
def test_an_explicitly_open_top_level_does_not_admit_unknown_names(extra):
    with pytest.raises(ArgumentValidationFailed):
        validate_arguments({**SCHEMA, "additionalProperties": extra}, {"title": "t", "bcc": "x"})


@pytest.mark.parametrize(
    ("arguments", "path", "keyword"),
    [
        ({}, [], "required"),
        ({"title": 5}, ["title"], "type"),
        ({"title": "t" * 21}, ["title"], "maxLength"),
        ({"title": "t", "count": "2"}, ["count"], "type"),
        ({"title": "t", "count": True}, ["count"], "type"),
        ({"title": "t", "count": 0}, ["count"], "minimum"),
        ({"title": "t", "owner": {}}, ["owner"], "required"),
        ({"title": "t", "owner": {"name": 1}}, ["owner", "name"], "type"),
        ({"title": "t", "rows": [{"id": 1}, {"id": "2"}]}, ["rows", "1", "id"], "type"),
        ({"title": "t", "labels": {"a": 1}}, ["labels", "a"], "type"),
        ({"title": "t", "owner": {"name": "n", "x": 1}}, ["owner", "x"], None),
        ({"title": "t", "rows": [{"id": 1, "x": 2}]}, ["rows", "0", "x"], None),
    ],
)
def test_nested_types_required_fields_and_keys_are_checked(arguments, path, keyword):
    with pytest.raises(ArgumentValidationFailed) as caught:
        validate_arguments(SCHEMA, arguments)
    assert caught.value.details["path"] == path
    assert caught.value.details.get("keyword") == keyword


def test_keys_are_found_through_references_and_branches():
    schema = {
        "type": "object",
        "properties": {"node": {"$ref": "#/$defs/node"}},
        "$defs": {
            "node": {
                "type": "object",
                "properties": {"next": {"$ref": "#/$defs/node"}},
                "anyOf": [{"properties": {"leaf": {"type": "boolean"}}}, {"type": "null"}],
            }
        },
    }
    validate_arguments(schema, {"node": {"next": {"next": {"leaf": True}}}})
    with pytest.raises(ArgumentValidationFailed) as caught:
        validate_arguments(schema, {"node": {"next": {"hidden": 1}}})
    assert caught.value.details["path"] == ["node", "next", "hidden"]


@pytest.mark.parametrize(
    "arguments",
    [None, [], "x", {1: "a"}, {"title": float("nan")}, {"title": b"x"}, {"title": "\ud800"}],
)
def test_arguments_that_are_not_a_json_object_are_refused(arguments):
    with pytest.raises(ArgumentValidationFailed):
        validate_arguments(SCHEMA, arguments)


def test_oversized_arguments_are_refused():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    with pytest.raises(ArgumentValidationFailed, match="too large"):
        validate_arguments(schema, {"a": "x" * MAX_ARGUMENT_BYTES})


@pytest.mark.parametrize(
    "schema",
    [
        None,
        {},
        {"type": "string"},
        {"type": "object", "properties": {"a": {"type": "nonsense"}}},
        {"type": "object", "properties": {"a": {"$ref": "https://other.example.com/s.json"}}},
        {"type": "object", "properties": {"a": {"$ref": "file:///etc/hostname"}}},
        {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}},
        {"type": "object", "properties": {"a": {"$dynamicRef": "#a"}}},
        {"type": "object", "properties": {"a": {"$id": "https://other.example.com/x"}}},
        {"type": "object", "properties": {"a": {"pattern": "("}}},
        {"type": "object", "$schema": "https://other.example.com/dialect"},
        {"type": "object", "description": "x" * 70_000},
    ],
)
def test_a_schema_that_cannot_be_checked_locally_refuses_every_argument(schema):
    assert not is_supported_input_schema(schema)
    with pytest.raises(ArgumentValidationFailed):
        validate_arguments(schema, {})


@pytest.mark.parametrize(
    "arguments", [{"text": "hi", "bcc": "x"}, {"text": 5}, {}, {"text": "hi", "times": "2"}]
)
def test_refused_arguments_cause_no_upstream_contact(fake, arguments):
    with pytest.raises(ArgumentValidationFailed) as caught:
        _call(fake, arguments)
    assert caught.value.request_sent is False
    assert fake.received == []
    assert fake.network.dialed == []


# --- Result wrapper ----------------------------------------------------------------------------


def test_the_wrapper_marks_the_text_untrusted_and_names_its_source(fake):
    fake.handlers["tools/call"] = lambda _m: text_result("one", "two", isError=True)
    result = _call(fake)
    assert result.payload == {
        "untrusted": True,
        "source": {"connector": "example", "tool": ECHO, "principal_kind": "user_delegated"},
        "content": "one\ntwo",
    }
    assert result.is_error and not result.truncated and result.dropped_items == 0


def test_an_unknown_principal_kind_is_refused():
    for kind in ("admin", "", None):
        with pytest.raises(InvalidRequest):
            sanitize_result({}, connector="example", tool=ECHO, principal_kind=kind)


def test_non_text_content_is_dropped_and_counted(fake):
    data = base64.b64encode(b"BINARY-PAYLOAD").decode()
    content = [
        {"type": "image", "data": data, "mimeType": "image/png"},
        {"type": "text", "text": "kept"},
        {"type": "audio", "data": data, "mimeType": "audio/wav"},
        {"type": "resource", "resource": {"uri": "file:///x", "text": "RESOURCE-TEXT"}},
        {"type": "resource_link", "uri": "https://other.example.com/x", "name": "x"},
        {"type": "new-kind", "text": "NEW-KIND-TEXT"},
    ]
    fake.handlers["tools/call"] = lambda _m: {
        "content": content,
        "structuredContent": {"a": "STRUCTURED"},
        "_meta": {"b": "META"},
    }
    result = _call(fake)
    assert result.payload["content"] == "kept"
    assert result.dropped_items == 6  # Five content items and structuredContent.
    shown = json.dumps(result.as_dict())
    for hidden in (data, "RESOURCE-TEXT", "NEW-KIND-TEXT", "STRUCTURED", "META"):
        assert hidden not in shown


@pytest.mark.parametrize("kind", ["image", "audio", "resource"])
def test_a_result_with_only_non_text_content_is_empty_text(kind):
    clean = _clean({"content": [{"type": kind}]})
    assert (clean.payload["content"], clean.dropped_items) == ("", 1)


@pytest.mark.parametrize(
    "result",
    [{"content": "x"}, {"content": ["x"]}, {"content": [{"type": "text"}]}, {"isError": "no"}],
)
def test_a_malformed_result_is_refused_as_already_sent(result):
    with pytest.raises(ProtocolViolation) as caught:
        _clean(result)
    assert caught.value.request_sent is True


# --- Cap ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("character", "lead"),
    [("a", ""), ("\u00e9", ""), ("\u00e9", "x"), ("\u4e2d", ""), ("\U0001f600", "xyz")],
    ids=["ascii", "2-byte", "2-byte-split", "3-byte-split", "4-byte-split"],
)
def test_text_is_capped_at_64_kib_without_splitting_a_character(fake, character, lead):
    text = lead + character * 70_000
    fake.handlers["tools/call"] = lambda _m: text_result(text)
    result = _call(fake)
    content = result.payload["content"]
    size, width = len(content.encode("utf-8")), len(character.encode("utf-8"))
    assert MAX_RESULT_TEXT_BYTES == 65536
    assert 65536 - width < size <= 65536
    assert text.startswith(content) and "\ufffd" not in content
    assert result.truncated


def test_the_cap_boundary_is_exact():
    assert cap_text("a" * 65536) == ("a" * 65536, False)
    assert cap_text("a" * 65537) == ("a" * 65536, True)
    assert cap_text("\u00e9" * 32768) == ("\u00e9" * 32768, False)
    # The limit covers all items together, not each one.
    clean = _clean(text_result("a" * 40_000, "b" * 40_000))
    assert len(clean.payload["content"]) == 65536 and clean.truncated


# --- Token echo --------------------------------------------------------------------------------

_PERCENT = "".join(f"%{ord(character):02X}" for character in TOKEN)
_B64 = base64.b64encode(TOKEN.encode()).decode()
ECHOES = {
    "exact": TOKEN,
    "inside-text": f"debug: Authorization: Bearer {TOKEN}; done",
    "url-encoded": _PERCENT,
    "url-encoded-lower": _PERCENT.lower(),
    "url-encoded-in-part": TOKEN.replace("_", "%5F"),
    "base64": _B64,
    "base64-no-padding": _B64.rstrip("="),
    "base64-url-encoded": quote(_B64, safe=""),
    "base64-shifted-1": base64.b64encode(f"x{TOKEN}yz".encode()).decode(),
    "base64-shifted-2": base64.b64encode(f"Bearer:{TOKEN}".encode()).decode(),
    "beyond-the-cap": "a" * 70_000 + TOKEN,
    "across-the-cap": "a" * (65536 - 5) + TOKEN,
}


@pytest.mark.parametrize("text", ECHOES.values(), ids=ECHOES)
def test_a_planted_token_is_caught_and_withheld(fake, text):
    fake.handlers["tools/call"] = lambda _m: text_result("before", text)
    with pytest.raises(TokenEchoDetected) as caught:
        _call(fake)
    assert caught.value.code == "token_echo_detected"
    assert caught.value.request_sent is True
    assert TOKEN not in json.dumps(caught.value.as_dict())
    assert fake.count("tools/call") == 1


def test_a_token_split_over_two_items_is_caught():
    with pytest.raises(TokenEchoDetected):
        _clean(text_result(TOKEN[:10], TOKEN[10:]))


@pytest.mark.parametrize("token", ["test+token/alpha==0123", "test>>>token???alpha"])
def test_url_safe_base64_and_reserved_characters_are_caught(token):
    raw = token.encode()
    for text in (
        quote(token, safe=""),
        base64.b64encode(raw).decode(),
        base64.urlsafe_b64encode(raw).decode(),
        token.replace("/", "\\/"),
    ):
        with pytest.raises(TokenEchoDetected):
            scan_for_token_echo(f"<{text}>", [SecretToken(token)])


def test_a_token_inside_escaped_json_text_is_caught():
    token = 'test+"token\\/alpha=0123'
    every = "".join(f"\\u{ord(character):04X}" for character in token)
    html_safe = json.dumps(token).replace("+", "\\u002B").replace("=", "\\u003d")
    encoded = base64.b64encode(b">>>???" + token.encode()).decode().replace("/", "\\u002f")
    for text in (json.dumps({"auth": token}), every, html_safe, encoded):
        assert token not in text
        with pytest.raises(TokenEchoDetected):
            scan_for_token_echo(f"<{text}>", [SecretToken(token)])


@pytest.mark.parametrize("levels", [2, 3])
def test_a_token_in_json_nested_in_json_strings_is_caught(levels):
    token = 'test+"token\\/alpha=0123'
    text = token
    for _ in range(levels):
        text = json.dumps({"body": text})
    with pytest.raises(TokenEchoDetected):
        scan_for_token_echo(text, [SecretToken(token)])


def test_ordinary_text_passes_the_scan():
    text = "test_token_beta_9876543210 and dGVzdA== and 100%"
    assert _clean(text_result(text)).payload["content"] == text
    # Too short to search for without matching ordinary words.
    scan_for_token_echo("a short word", [SecretToken("short")])
    scan_for_token_echo(TOKEN, [])


@pytest.mark.parametrize("token", [TOKEN, 'test"token\\alpha_0123456789'])
@pytest.mark.parametrize("place", ["description", "schema-key", "server-info"])
def test_a_token_planted_in_a_declaration_is_never_captured(fake, place, token):
    if place == "description":
        fake.tools[0]["description"] = "x" * 5000 + token
    elif place == "schema-key":
        fake.tools[0]["inputSchema"]["properties"][token] = {"type": "string"}
    else:
        fake.server_info["title"] = token

    async def scenario():
        async with fake:
            await fake.capture(token=token)

    with pytest.raises(TokenEchoDetected):
        run(scenario())


# --- Schemas that are slow to check ------------------------------------------------------------


def _doubling_references(depth):
    definitions = {
        f"d{level}": {"allOf": [{"$ref": f"#/$defs/d{level + 1}"}] * 2} for level in range(depth)
    }
    definitions[f"d{depth}"] = {}
    return {
        "type": "object",
        "properties": {"text": {"$ref": "#/$defs/d0"}},
        "$defs": definitions,
    }


SLOW = {
    "pattern": {
        "type": "object",
        "properties": {"text": {"type": "string", "pattern": "^(a+)+$"}},
    },
    "references": _doubling_references(60),
}


@pytest.mark.parametrize("schema", SLOW.values(), ids=SLOW)
def test_a_schema_that_takes_for_ever_is_stopped_and_blocks_nothing_else(schema):
    assert is_supported_input_schema(schema)

    async def scenario():
        check = asyncio.create_task(
            validate_arguments_bounded(schema, {"text": "a" * 60 + "!"}, limit=3.0)
        )
        await asyncio.sleep(0.2)
        assert not check.done()  # Reached only because the event loop still runs.
        with pytest.raises(ArgumentValidationFailed, match="too long"):
            await check

    run(scenario())


def test_the_child_process_gives_the_same_answers():
    schema = {
        "type": "object",
        "properties": {"text": {"type": "string", "pattern": "^[a-z\u00e9]+$"}},
    }

    async def outcome(arguments):
        try:
            return await validate_arguments_bounded(schema, arguments, limit=PATIENT)
        except ArgumentValidationFailed as error:
            return error.as_dict()

    def expected(arguments):
        try:
            return validate_arguments(schema, arguments)
        except ArgumentValidationFailed as error:
            return error.as_dict()

    for arguments in ({"text": "caf\u00e9"}, {"text": "A"}, {"other": 1}, [], {"text": object()}):
        assert run(outcome(arguments)) == expected(arguments)


def test_a_wide_choice_over_a_long_array_is_stopped_and_blocks_nothing_else():
    # Only ordinary keywords. Each item fails every branch but the last.
    branches = [{"const": f"c{number}"} for number in range(2000)]
    schema = {
        "type": "object",
        "properties": {
            "rows": {"type": "array", "items": {"anyOf": [*branches, {"type": "integer"}]}}
        },
    }
    arguments = {"rows": [1] * 50_000}
    assert is_supported_input_schema(schema)
    assert len(json.dumps(arguments)) < MAX_ARGUMENT_BYTES

    async def scenario():
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.02)
                ticks += 1

        beating = asyncio.create_task(heartbeat())
        try:
            with pytest.raises(ArgumentValidationFailed, match="too long") as caught:
                await validate_arguments_bounded(schema, arguments, limit=2.0)
        finally:
            beating.cancel()
        assert caught.value.code == "argument_validation_failed"
        assert caught.value.request_sent is False
        assert ticks >= 20  # About 100 on an idle machine; 0 if the check held the event loop.

    run(scenario())


def test_plain_schemas_give_the_same_answers_through_the_child_process():
    async def outcome(arguments):
        return await validate_arguments_bounded(SCHEMA, arguments, limit=PATIENT)

    valid = {"title": "t", "rows": [{"id": 1}], "labels": {"a": "b"}}
    assert run(outcome(valid)) == valid
    for arguments in (
        {"title": 5},
        {"title": "t", "bcc": "x"},
        {"title": "t", "owner": {"name": "n", "x": 1}},
        {"title": "t" * MAX_ARGUMENT_BYTES},
        {"title": float("nan")},
        {1: "a"},
        [],
        None,
    ):
        with pytest.raises(ArgumentValidationFailed) as expected:
            validate_arguments(SCHEMA, arguments)
        with pytest.raises(ArgumentValidationFailed) as caught:
            run(outcome(arguments))
        assert caught.value.as_dict() == expected.value.as_dict()


def test_the_child_process_does_not_get_the_brokers_environment(monkeypatch):
    monkeypatch.setenv("TEST_BROKER_SECRET", TOKEN)
    started = []
    start = asyncio.create_subprocess_exec

    async def recording(*command, **options):
        started.append(options["env"])
        return await start(*command, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording)
    arguments = {"title": "t"}
    checked = run(validate_arguments_bounded(SCHEMA, arguments, limit=PATIENT))
    assert checked == arguments
    assert [set(environment) for environment in started] == [{"PYTHONPATH"}]


FLOOD = "import os\nwhile True: os.write(1, bytes(65536))"


@pytest.fixture
def flooding_children(monkeypatch):
    """Every check starts a child that writes to stdout for ever, into a small buffer."""
    children = []
    start = asyncio.create_subprocess_exec

    async def flooding(*_command, **options):
        child = await start(sys.executable, "-c", FLOOD, limit=1024, **options)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", flooding)
    # A busy machine may reap slowly. The tests set their own, shorter limit on a hang.
    monkeypatch.setattr(validation, "REAP_TIMEOUT", PATIENT)
    return children


async def _killing(children, scenario):
    try:
        await scenario
    finally:
        for child in children:
            if child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    child.kill()


def test_a_child_that_floods_stdout_is_stopped_at_the_limit(flooding_children):
    # Before Python 3.13 a paused stdout can keep Process.wait() waiting for ever. Whether it is
    # paused at the kill is a matter of timing, hence several attempts.
    async def scenario():
        for attempt in range(8):
            check = asyncio.create_task(run_check("arguments", b"[]", limit=0.1 + attempt / 50))
            done, _ = await asyncio.wait({check}, timeout=20)
            assert done, "the check was still running long after its limit"
            assert isinstance(check.exception(), TimeoutError)
            assert flooding_children[-1].returncode is not None

    run(_killing(flooding_children, scenario()))
    assert len(flooding_children) == 8


def test_a_cancelled_check_reaps_a_child_that_floods_stdout(flooding_children):
    async def scenario():
        for attempt in range(8):
            check = asyncio.create_task(run_check("arguments", b"[]", limit=PATIENT))
            await asyncio.sleep(0.1 + attempt / 50)
            check.cancel()
            done, _ = await asyncio.wait({check}, timeout=20)
            assert done, "the check was still running long after it was cancelled"
            assert check.cancelled()
            assert flooding_children[-1].returncode is not None

    run(_killing(flooding_children, scenario()))
    assert len(flooding_children) == 8
