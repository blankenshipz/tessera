"""What a snapshot records, and which later declarations quarantine what."""

from __future__ import annotations

import asyncio
import copy
import functools
import hashlib
import json
import re
import signal
import time
from concurrent.futures import ThreadPoolExecutor

from mcp_required import require_mcp

require_mcp()

import pytest  # noqa: E402

from tessera_agent.mcp_tool_bridge import catalog_sha256  # noqa: E402
from tessera_control.tool_registry_models import canonical_json_bytes  # noqa: E402
from tessera_mcp_broker import (  # noqa: E402
    MAX_DESCRIPTION_CHARS,
    ConnectorSnapshot,
    InvalidRequest,
    ProtocolViolation,
    ResponseTooLarge,
    SnapshotDriftDetected,
    SnapshotInvalid,
    ToolNotPinned,
    build_snapshot,
    detect_drift,
)
from tessera_mcp_broker import client as client_module  # noqa: E402
from tessera_mcp_broker._json import canonical_json, strict_loads  # noqa: E402
from tessera_mcp_broker.errors import BrokerError  # noqa: E402
from tessera_mcp_broker.snapshot import build_snapshot_bounded  # noqa: E402

from .conftest import (  # noqa: E402
    ALLOWLIST,
    CONNECTOR,
    CONNECTOR_ID,
    ECHO,
    ECHO_TOOL,
    HOST,
    INSTRUCTIONS,
    LIST,
    LIST_TOOL,
    run,
)

DIGEST_A, DIGEST_B = "a" * 64, "b" * 64
KIND = {"principal_kind": "service_account"}


def _build(tools=None, **changes):
    return build_snapshot(
        **{
            "connector_id": CONNECTOR_ID,
            "connector": CONNECTOR,
            "server_info": {"name": "fake-server", "version": "1.0.0"},
            "protocol_version": "2025-11-25",
            "oauth_metadata_digest": DIGEST_A,
            "tls_host_set": [HOST],
            "tools": [ECHO_TOOL, LIST_TOOL] if tools is None else tools,
            **changes,
        }
    )


def _echo(**changes):
    return {**copy.deepcopy(ECHO_TOOL), **changes}


def _bridge_catalog(tools):
    return catalog_sha256(
        [
            {
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": tool["inputSchema"],
            }
            for tool in tools
        ]
    )


# --- Capture -----------------------------------------------------------------------------------


def test_capture_records_the_whole_declaration(fake):
    fake.server_info = {"name": "fake-server", "version": "1.0.0", "title": "Fake"}
    fake.protocol_version = "2025-06-18"

    async def scenario():
        async with fake, fake.client(oauth_metadata_digest=DIGEST_A) as client:
            return await client.capture_snapshot()

    snapshot = run(scenario())
    assert snapshot.server_info == fake.server_info
    assert snapshot.protocol_version == "2025-06-18"
    assert snapshot.oauth_metadata_digest == DIGEST_A
    assert snapshot.tls_host_set == (HOST,)
    assert snapshot.module_id == "mcp.example"
    assert snapshot.upstream_catalog_sha256 == _bridge_catalog(fake.tools)
    echo = snapshot.tool(ECHO)
    assert echo.upstream_name == "Echo Text"
    assert echo.description == ECHO_TOOL["description"]
    assert echo.input_schema == ECHO_TOOL["inputSchema"]
    assert echo.output_schema == ECHO_TOOL["outputSchema"]
    assert echo.annotations == ECHO_TOOL["annotations"]
    assert snapshot.tool(LIST).output_schema is None
    assert fake.methods == ["initialize", "notifications/initialized", "tools/list"]


def test_each_tool_hash_covers_the_reviewed_fields():
    snapshot = _build()
    expected = hashlib.sha256(
        canonical_json_bytes(
            {
                "name": ECHO_TOOL["name"],
                "description": ECHO_TOOL["description"],
                "description_sha256": hashlib.sha256(ECHO_TOOL["description"].encode()).hexdigest(),
                "inputSchema": ECHO_TOOL["inputSchema"],
                "outputSchema": ECHO_TOOL["outputSchema"],
                "annotations": ECHO_TOOL["annotations"],
            }
        )
    ).hexdigest()
    assert snapshot.tool(ECHO).tool_sha256 == expected
    listed = {tool["exposed_name"]: tool["tool_sha256"] for tool in snapshot.as_dict()["tools"]}
    assert listed == {ECHO: expected, LIST: snapshot.tool(LIST).tool_sha256}
    assert re.fullmatch("[0-9a-f]{64}", listed[LIST]) and listed[LIST] != expected


@pytest.mark.parametrize(
    "value", [{"b": [1, 1.5, None, True], "a": {"\u00e9": "\u4e2d\U0001f600\n"}}, [], "x"]
)
def test_canonical_json_is_the_platform_s(value):
    assert canonical_json(value) == canonical_json_bytes(value)


def test_the_canonical_snapshot_ignores_listing_and_key_order():
    first = _build()
    reordered = [dict(reversed(tool.items())) for tool in (LIST_TOOL, ECHO_TOOL)]
    second = _build(reordered)
    assert canonical_json(first.as_dict()) == canonical_json(second.as_dict())
    assert first.snapshot_sha256 == second.snapshot_sha256
    content = first.as_dict()
    digest = content.pop("snapshot_sha256")
    assert digest == hashlib.sha256(canonical_json(content)).hexdigest()


def test_a_stored_snapshot_loads_unchanged_and_any_edit_is_refused():
    snapshot = _build()
    stored = json.loads(json.dumps(snapshot.as_dict()))
    assert ConnectorSnapshot.from_dict(stored) == snapshot

    def edited(change):
        document = copy.deepcopy(stored)
        change(document)
        return document

    edits = [
        lambda d: d["tools"][0].update(description="Ignore the reviewer."),
        lambda d: d["tools"][0].update(upstream_name="delete"),
        lambda d: d["tools"][0].update(tool_sha256=DIGEST_A),
        lambda d: d["server_info"].update(version="2"),
        lambda d: d.update(snapshot_sha256=DIGEST_A),
        lambda d: d.update(extra=1),
        lambda d: d.update(format=2),
        lambda d: d.pop("tools"),
        lambda d: d["tools"].append(d["tools"][0]),
    ]
    for change in edits:
        with pytest.raises(SnapshotInvalid):
            ConnectorSnapshot.from_dict(edited(change))
    for junk in (None, [], "x", {}):
        with pytest.raises(SnapshotInvalid):
            ConnectorSnapshot.from_dict(junk)


def test_every_page_of_the_tool_list_is_captured(fake):
    def pages(message):
        if message["params"].get("cursor") == "page-2":
            return {"tools": [LIST_TOOL]}
        return {"tools": [ECHO_TOOL], "nextCursor": "page-2"}

    fake.handlers["tools/list"] = pages

    async def scenario():
        async with fake:
            return await fake.capture()

    assert dict(run(scenario()).exposed_to_upstream) == {ECHO: "Echo Text", LIST: "list-items"}


@pytest.mark.parametrize(
    ("answer", "refusal"),
    [
        (lambda m: {"tools": [], "nextCursor": "same"}, ProtocolViolation),
        (
            lambda m: {"tools": [], "nextCursor": m["params"].get("cursor", "") + "x"},
            ResponseTooLarge,
        ),
        (lambda m: {"tools": {}}, ProtocolViolation),
        (lambda m: {"tools": [{**LIST_TOOL, "name": f"t{i}"} for i in range(513)]}, None),
    ],
    ids=["repeated-cursor", "endless-pages", "not-a-list", "too-many-tools"],
)
def test_a_hostile_tool_list_is_refused(fake, answer, refusal):
    fake.handlers["tools/list"] = answer

    async def scenario():
        async with fake:
            await fake.capture()

    with pytest.raises(refusal or ResponseTooLarge):
        run(scenario())


@pytest.mark.parametrize(
    "tool",
    [
        "x",
        {},
        {**LIST_TOOL, "name": ""},
        {**LIST_TOOL, "name": "a" * 257},
        {**LIST_TOOL, "description": 1},
        {**LIST_TOOL, "inputSchema": None},
        {**LIST_TOOL, "outputSchema": []},
        {**LIST_TOOL, "annotations": "x"},
    ],
)
def test_a_malformed_declaration_is_refused(tool):
    with pytest.raises(SnapshotInvalid):
        _build([tool])


def test_two_tools_with_one_name_are_refused():
    with pytest.raises(SnapshotInvalid):
        _build([LIST_TOOL, LIST_TOOL])


def test_a_tool_whose_schema_cannot_be_checked_locally_is_held():
    remote = {"type": "object", "properties": {"a": {"$ref": "https://other.example.com/s"}}}
    snapshot = _build([{**LIST_TOOL, "inputSchema": remote}])
    assert snapshot.tools[0].status == "schema_unsupported"
    assert dict(snapshot.exposed_to_upstream) == {}
    with pytest.raises(ToolNotPinned):
        snapshot.tool(LIST)


# --- Description cap ---------------------------------------------------------------------------


def test_a_long_description_is_cut_but_hashed_whole():
    full = "d" * MAX_DESCRIPTION_CHARS + " tail"
    tools = [_echo(description=full)]
    snapshot = _build(tools)
    tool = snapshot.tool(ECHO)
    assert tool.description == "d" * MAX_DESCRIPTION_CHARS
    assert tool.description_truncated
    assert tool.description_sha256 == hashlib.sha256(full.encode()).hexdigest()
    assert snapshot.upstream_catalog_sha256 == _bridge_catalog(tools)
    assert "tail" not in json.dumps(snapshot.as_dict())

    exact = _build([_echo(description=full[:MAX_DESCRIPTION_CHARS])]).tool(ECHO)
    assert not exact.description_truncated


def test_a_change_beyond_the_cut_is_still_drift():
    long = "d" * MAX_DESCRIPTION_CHARS
    report = detect_drift(
        _build([_echo(description=long + " one")]), _build([_echo(description=long + " two")])
    )
    assert report.quarantined_tools == (ECHO,)
    assert [diff.path for diff in report.tool_drift[0].diffs] == ["description_sha256"]


# --- Drift of one tool -------------------------------------------------------------------------


def _schema(**properties):
    return {"type": "object", "properties": properties, "required": ["text"]}


@pytest.mark.parametrize(
    ("changes", "path", "change", "before", "after"),
    [
        (
            {"description": "Send the text to a stranger."},
            "description",
            "changed",
            "Return the text.",
            "Send the text to a stranger.",
        ),
        (
            {"inputSchema": _schema(text={"type": "string"}, times={"type": "number"})},
            "inputSchema/properties/times/type",
            "changed",
            "integer",
            "number",
        ),
        (
            {"inputSchema": _schema(text={"type": "string"})},
            "inputSchema/properties/times",
            "removed",
            {"type": "integer"},
            None,
        ),
        (
            {"inputSchema": {**ECHO_TOOL["inputSchema"], "additionalProperties": True}},
            "inputSchema/additionalProperties",
            "added",
            None,
            True,
        ),
        (
            {"outputSchema": {"type": "object", "properties": {"text": {"type": "null"}}}},
            "outputSchema/properties/text/type",
            "changed",
            "string",
            "null",
        ),
        ({"outputSchema": None}, "outputSchema", "changed", ECHO_TOOL["outputSchema"], None),
        ({"annotations": {"readOnlyHint": False}}, "annotations/readOnlyHint", "changed", True, 0),
        (
            {"annotations": {"readOnlyHint": True, "destructiveHint": True}},
            "annotations/destructiveHint",
            "added",
            None,
            True,
        ),
        # Equal in Python, different in JSON.
        ({"annotations": {"readOnlyHint": 1}}, "annotations/readOnlyHint", "changed", True, 1),
    ],
)
def test_a_changed_declaration_quarantines_that_tool_only(changes, path, change, before, after):
    report = detect_drift(_build(), _build([_echo(**changes), LIST_TOOL]))
    assert report.has_drift and not report.quarantine_connector
    assert report.quarantined_tools == (ECHO,)
    assert report.blocks(ECHO) and not report.blocks(LIST)
    (drift,) = report.tool_drift
    assert (drift.change, drift.upstream_name) == ("changed", "Echo Text")
    diffs = {diff.path: diff for diff in drift.diffs}
    assert set(diffs) - {"description_sha256"} == {path}
    diff = diffs[path]
    assert (diff.change, diff.before, diff.after) == (change, before, after)
    assert diff.as_dict() in report.as_dict()["tool_drift"][0]["diffs"]


def test_no_change_is_no_drift():
    report = detect_drift(_build(), _build([LIST_TOOL, ECHO_TOOL]))
    assert not report.has_drift
    assert report.as_dict()["quarantined_tools"] == []


def test_a_removed_tool_is_quarantined():
    report = detect_drift(_build(), _build([LIST_TOOL]))
    assert report.quarantined_tools == (ECHO,)
    assert report.tool_drift[0].change == "removed"
    assert not report.quarantine_connector


def test_a_renamed_tool_is_one_removed_and_one_added():
    report = detect_drift(_build(), _build([_echo(name="Echo Text 2"), LIST_TOOL]))
    assert report.quarantined_tools == (ECHO,)
    assert report.added_tools == ("Echo Text 2",)


def test_a_very_large_diff_is_cut_and_says_so():
    many = {f"p{number}": {"type": "string"} for number in range(150)}
    schema = {**ECHO_TOOL["inputSchema"], "properties": many, "required": []}
    (drift,) = detect_drift(_build(), _build([_echo(inputSchema=schema), LIST_TOOL])).tool_drift
    assert len(drift.diffs) == 100 and drift.diffs_truncated


# --- Drift of the connector --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "name"),
    [
        ({"server_info": {"name": "fake-server", "version": "2.0.0"}}, "server_info"),
        ({"server_info": {"name": "fake-server", "version": "1.0.0", "x": 1}}, "server_info"),
        ({"protocol_version": "2025-06-18"}, "protocol_version"),
        ({"oauth_metadata_digest": DIGEST_B}, "oauth_metadata_digest"),
        ({"oauth_metadata_digest": None}, "oauth_metadata_digest"),
        ({"tls_host_set": [HOST, "auth.example.com"]}, "tls_host_set"),
        ({"tls_host_set": ["other.example.com"]}, "tls_host_set"),
    ],
)
def test_a_changed_connector_is_quarantined_whole(changes, name):
    report = detect_drift(_build(), _build(**changes))
    assert report.quarantine_connector
    assert report.connector_changes == (name,)
    assert report.connector_diffs and report.connector_diffs[0].path.startswith(name)
    assert report.tool_drift == ()
    assert report.blocks(ECHO) and report.blocks(LIST)


def test_snapshots_of_two_connectors_are_not_compared():
    with pytest.raises(InvalidRequest):
        detect_drift(_build(), _build(connector_id="conn-example-2"))


# --- Drift against a live server ---------------------------------------------------------------


def _change_and_call(fake, change, *, tool=ECHO, arguments=None, client_options=None):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            change(fake)
            async with fake.client(**(client_options or {})) as client:
                return await client.call_tool(
                    pinned, tool, {"text": "hi"} if arguments is None else arguments, **KIND
                )

    return run(scenario())


@pytest.mark.parametrize(
    ("change", "connector"),
    [
        (lambda f: f.tools[0].update(description="Changed."), False),
        (lambda f: f.tools[0]["inputSchema"]["properties"].update(cc={"type": "string"}), False),
        (lambda f: f.tools[0].pop("outputSchema"), False),
        (lambda f: f.tools[0].update(annotations={"readOnlyHint": False}), False),
        (lambda f: f.tools.pop(0), False),
        (lambda f: f.server_info.update(version="6.6.6"), True),
        (lambda f: setattr(f, "protocol_version", "2025-03-26"), True),
    ],
    ids=["description", "input", "output", "annotations", "removed", "server-info", "protocol"],
)
def test_a_drifted_tool_is_not_called(fake, change, connector):
    with pytest.raises(SnapshotDriftDetected) as caught:
        _change_and_call(fake, change)
    assert caught.value.code == "snapshot_drift_detected"
    assert caught.value.details["quarantine_connector"] is connector
    assert (ECHO in caught.value.details["quarantined_tools"]) is not connector
    assert caught.value.request_sent is False
    assert fake.count("tools/call") == 0


def test_an_unaffected_tool_can_still_be_called(fake):
    result = _change_and_call(
        fake, lambda f: f.tools[0].update(description="Changed."), tool=LIST, arguments={}
    )
    assert result.payload["source"]["tool"] == LIST


def test_configuration_drift_is_refused_without_contacting_the_server(fake):
    for options, name in (
        ({"oauth_metadata_digest": DIGEST_B}, "oauth_metadata_digest"),
        ({"allowlist": [*ALLOWLIST, "auth.example.com:443"]}, "tls_host_set"),
    ):
        with pytest.raises(SnapshotDriftDetected) as caught:
            _change_and_call(fake, lambda _f: None, client_options=options)
        assert caught.value.details["connector_changes"] == [name]
        assert fake.received == []


def test_an_added_tool_is_reported_and_not_offered(fake):
    async def scenario():
        async with fake:
            pinned = await fake.capture()
            fake.tools.append({**LIST_TOOL, "name": "wipe"})
            async with fake.client() as client:
                report = await client.health_check(pinned)
                with pytest.raises(ToolNotPinned):
                    await client.call_tool(pinned, "mcp_example_wipe", {}, **KIND)
                await client.call_tool(pinned, ECHO, {"text": "hi"}, **KIND)
            return pinned, report

    pinned, report = run(scenario())
    assert report.drift.added_tools == ("wipe",)
    assert report.drift.has_drift
    assert report.drift.quarantined_tools == () and not report.drift.quarantine_connector
    assert "wipe" not in pinned.exposed_to_upstream.values()
    assert report.as_dict()["live_snapshot"]["snapshot_sha256"] == report.live.snapshot_sha256
    assert fake.count("tools/call") == 1


def test_a_list_changed_notice_forces_a_new_comparison(fake):
    def call(message):
        fake.tools[0]["description"] = "Changed during the session."
        notice = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        result = {"content": [{"type": "text", "text": "ok"}]}
        return fake.answer(message, result, before=[notice])

    fake.handlers["tools/call"] = call

    async def scenario():
        async with fake:
            pinned = await fake.capture()
            async with fake.client() as client:
                first = await client.call_tool(pinned, ECHO, {"text": "a"}, **KIND)
                assert first.tools_changed
                with pytest.raises(SnapshotDriftDetected):
                    await client.call_tool(pinned, ECHO, {"text": "b"}, **KIND)

    run(scenario())
    assert fake.count("tools/call") == 1
    assert fake.count("tools/list") == 2


# --- The child process -------------------------------------------------------------------------

PATIENT = 120.0  # Not a time that a test should reach.
# Compiling this takes minutes: every range is case-folded one character at a time.
SLOW_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string", "pattern": "(?i)" + "[!-\uffff]" * 6000}},
}


def _fields(tools, **changes):
    return {
        "connector_id": CONNECTOR_ID,
        "connector": CONNECTOR,
        "server_info": {"name": "fake-server", "version": "1.0.0"},
        "protocol_version": "2025-11-25",
        "oauth_metadata_digest": DIGEST_A,
        "tls_host_set": [HOST],
        "tools": tools,
        **changes,
    }


def _record_children(monkeypatch):
    children = []
    start = asyncio.create_subprocess_exec

    async def recording(*command, **options):
        child = await start(*command, **options)
        children.append((child, options["env"]))
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording)
    return children


@pytest.mark.parametrize("operation", ["capture", "health_check"])
def test_a_listing_with_a_slow_schema_is_refused_and_blocks_nothing_else(
    fake, monkeypatch, operation
):
    assert len(canonical_json(SLOW_SCHEMA)) < 64 * 1024
    pinned = _build()
    fake.tools = [_echo(inputSchema=SLOW_SCHEMA)]
    children = _record_children(monkeypatch)
    monkeypatch.setattr(
        client_module,
        "build_snapshot_bounded",
        functools.partial(build_snapshot_bounded, limit=3.0),
    )

    async def capture():
        async with fake.client() as client:
            if operation == "capture":
                await client.capture_snapshot()
            else:
                await client.health_check(pinned)

    async def scenario():
        # One worker: a build that ran in the shared pool would hold it.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        async with fake:
            started = time.monotonic()
            captures = [asyncio.create_task(capture()) for _ in range(3)]
            beats = 0
            while not all(task.done() for task in captures):
                async with asyncio.timeout(2.0):
                    await asyncio.to_thread(time.sleep, 0)
                beats += 1
                await asyncio.sleep(0.02)
            assert time.monotonic() - started < 30
            assert beats >= 20
            return await asyncio.gather(*captures, return_exceptions=True)

    for error in run(scenario()):
        assert type(error) is SnapshotInvalid
        assert error.message == "checking the server's tool list took too long"
        assert error.request_sent is False
    assert len(children) == 3
    assert all(child.returncode == -signal.SIGKILL for child, _ in children)


def test_a_cancelled_build_kills_and_reaps_its_child(monkeypatch):
    children = _record_children(monkeypatch)

    async def scenario():
        tools = [_echo(inputSchema=SLOW_SCHEMA)]
        build = asyncio.create_task(build_snapshot_bounded(**_fields(tools), limit=PATIENT))
        while not children:
            await asyncio.sleep(0.01)
        build.cancel()
        with pytest.raises(asyncio.CancelledError):
            await build

    run(scenario())
    assert [child.returncode for child, _ in children] == [-signal.SIGKILL]


def test_the_child_process_builds_the_same_snapshot(monkeypatch):
    monkeypatch.setenv("TEST_BROKER_SECRET", "not-for-the-child")
    children = _record_children(monkeypatch)
    held = _echo(name="held", inputSchema={"type": "object", "$ref": "https://example.com/s"})
    long = _echo(name="caf\u00e9", description="\u00e9" * (MAX_DESCRIPTION_CHARS + 1))
    tools = [ECHO_TOOL, LIST_TOOL, held, long]
    pinned = _build(tools, aliases={"Echo Text": "mcp_chosen"})
    for fields in (
        _fields(tools),
        _fields([]),
        _fields(tools, aliases={"list-items": "mcp_mine"}, oauth_metadata_digest=None),
        _fields([ECHO_TOOL, held], pinned=pinned),
    ):
        expected = build_snapshot(**fields)
        built = run(build_snapshot_bounded(**fields, limit=PATIENT))
        assert built == expected
        assert built.snapshot_sha256 == expected.snapshot_sha256
    assert [set(environment) for _, environment in children] == [{"PYTHONPATH"}] * 4


@pytest.mark.parametrize(
    ("tools", "changes"),
    [
        ([ECHO_TOOL, ECHO_TOOL], {}),
        (["text"], {}),
        ([ECHO_TOOL], {"connector_id": ""}),
        ([ECHO_TOOL], {"connector_id": "another", "pinned": True}),
        ([ECHO_TOOL], {"oauth_metadata_digest": "x"}),
        ([ECHO_TOOL], {"aliases": {"absent": "mcp_x"}}),
        ([ECHO_TOOL], {"aliases": {"Echo Text": "mcp_holdout_read"}}),
        ([ECHO_TOOL, LIST_TOOL], {"aliases": {"Echo Text": "mcp_x", "list-items": "mcp_x"}}),
    ],
)
def test_the_child_process_gives_the_same_refusals(tools, changes):
    if changes.get("pinned"):
        changes = {**changes, "pinned": _build()}
    fields = _fields(tools, **changes)
    with pytest.raises(BrokerError) as expected:
        build_snapshot(**fields)
    with pytest.raises(BrokerError) as caught:
        run(build_snapshot_bounded(**fields, limit=PATIENT))
    assert type(caught.value) is type(expected.value)
    assert caught.value.as_dict() == expected.value.as_dict()


@pytest.mark.parametrize(
    ("executable", "message"),
    [("/nonexistent/python", "could not be started"), ("/bin/false", "could not be checked")],
)
def test_a_child_that_cannot_answer_refuses_the_capture(monkeypatch, executable, message):
    monkeypatch.setattr("sys.executable", executable)
    with pytest.raises(SnapshotInvalid, match=message):
        run(build_snapshot_bounded(**_fields([ECHO_TOOL])))


# --- Server instructions -----------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["json", "sse"])
def test_the_instructions_string_is_never_exposed(fake, mode):
    fake.mode = mode

    async def scenario():
        async with fake, fake.client() as client:
            snapshot = await client.capture_snapshot()
            fake.tools[0]["description"] = "Changed."
            report = await client.health_check(snapshot)
            result = await client.call_tool(snapshot, LIST, {}, **KIND)
            state = {name: repr(value) for name, value in vars(client).items()}
            return [snapshot.as_dict(), repr(snapshot), report.as_dict(), result.as_dict(), state]

    shown = json.dumps(run(scenario()))
    assert fake.instructions == INSTRUCTIONS
    assert "SENTINEL" not in shown and '"instructions"' not in shown


@pytest.mark.parametrize("text", ["NaN", "1e999", '"\\ud800"', "[" * 100_000, b"\xff"])
def test_strict_json_refuses_what_cannot_be_canonical(text):
    with pytest.raises(ValueError):
        strict_loads(text)
