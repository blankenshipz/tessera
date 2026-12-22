"""Vendor archive status (``tessera_trading_historicaldata.status``): hashes and counts only.

Every archive here is synthetic placeholder data written to ``tmp_path``. The route is mounted
on a real control app the way core's ``trading_plugins`` hook does.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from tessera_trading_historicaldata.status import ArchiveStatusError, archive_status
from tessera_trading_historicaldata.status_surfaces import (
    ARCHIVE_CONNECTOR_ID,
    PREFIX,
    STATUS_PATH,
    STATUS_TOOL_SCOPES,
    add_parser,
    build_router,
    main,
    register_status_tools,
)

from tessera_control import research_modules
from tessera_control.api import create_app
from tessera_control.research_data_config import write_private
from tessera_control.store import _connect, initialize_state, utc_now
from tessera_control.trading_plugins import configure_for_state

DAY_HEADER = "date,open,high,low,close,volume\n"
AAA_DAY = DAY_HEADER + "2020-01-02,10.5,11.25,10.0,11.0,1000\n2020-01-03,11,12,10.75,11.5,900\n"
BBB_DAY = DAY_HEADER + "2021-06-01,20.125,21,20,20.5,700\n"
XS_DAY = "date,symbol,open,high,low,close,volume\n" + (
    "2021-06-01,AAA,12,13,11,12.5,10\n2021-06-01,BBB,20.125,21,20,20.5,700\n"
)
ROW_CONTENT = ("10.5", "11.25", "20.125", "1000")


def _manifest(files: dict[str, bytes], **override) -> bytes:
    entries = [
        {"name": name, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
        for name, body in files.items()
    ]
    return json.dumps(
        {"product": "placeholder", "files": entries + override.get("more", [])}
    ).encode()


def _archive(tmp_path: Path, *, more: list | None = None) -> Path:
    root = tmp_path / "archive"
    by_symbol = {"AAA_day.csv": AAA_DAY.encode(), "BBB_day.csv": BBB_DAY.encode()}
    (root / "day_by_symbol").mkdir(parents=True)
    for name, body in by_symbol.items():
        (root / "day_by_symbol" / name).write_bytes(body)
    (root / "day_by_symbol" / "manifest.json").write_bytes(_manifest(by_symbol, more=more or []))
    (root / "day_by_date").mkdir()
    (root / "day_by_date" / "2021-06-01_day.csv").write_bytes(XS_DAY.encode())
    (root / "day_by_date" / "last-21-days_manifest.json").write_bytes(
        _manifest({"2021-06-01_day.csv": XS_DAY.encode()})
    )
    return root


def _files(status) -> dict[str, dict]:
    return {item["path"]: item for item in status["files"]}


def test_reports_a_file_whose_sha256_differs_from_the_manifest(tmp_path):
    root = _archive(tmp_path)
    clean = archive_status(root)
    assert clean["state"] == "ok" and clean["files"] == []
    assert clean["counts"]["ok"] == 3
    tampered = BBB_DAY.replace("20.5", "20.6").encode()
    (root / "day_by_symbol" / "BBB_day.csv").write_bytes(tampered)
    expected = hashlib.sha256(BBB_DAY.encode()).hexdigest()
    status = archive_status(root)
    assert status["state"] == "mismatch"
    assert status["counts"] == {
        "ok": 2,
        "missing": 0,
        "digest_mismatch": 1,
        "outside_root": 0,
        "extra": 0,
        "invalid_name": 0,
        "invalid_entry": 0,
        "unreadable": 0,
        "special_file": 0,
    }
    item = _files(status)["day_by_symbol/BBB_day.csv"]
    assert item["status"] == "digest_mismatch"
    assert item["expected_sha256"] == expected
    assert item["actual_sha256"] == hashlib.sha256(tampered).hexdigest()
    assert status["coverage"]["day_by_symbol"]["unverified_files"] == 1


def test_missing_and_extra_files_are_listed(tmp_path):
    root = _archive(tmp_path)
    (root / "day_by_symbol" / "AAA_day.csv").unlink()
    (root / "day_by_symbol" / "CCC_day.csv").write_bytes(DAY_HEADER.encode())
    files = _files(archive_status(root))
    assert files["day_by_symbol/AAA_day.csv"]["status"] == "missing"
    assert files["day_by_symbol/AAA_day.csv"]["actual_sha256"] is None
    assert files["day_by_symbol/CCC_day.csv"]["status"] == "extra"


def test_coverage_counts_on_a_synthetic_archive(tmp_path):
    status = archive_status(_archive(tmp_path))
    assert status["coverage"] == {
        "day_by_date": {
            "files": 1,
            "unverified_files": 0,
            "rows": 2,
            "symbols": 2,
            "first_date": "2021-06-01",
            "last_date": "2021-06-01",
        },
        "day_by_symbol": {
            "files": 2,
            "unverified_files": 0,
            "rows": 3,
            "symbols": 2,
            "first_date": "2020-01-02",
            "last_date": "2021-06-01",
        },
    }
    assert sorted(m["path"] for m in status["manifests"]) == [
        "day_by_date/last-21-days_manifest.json",
        "day_by_symbol/manifest.json",
    ]
    text = json.dumps(status)
    assert not any(cell in text for cell in ROW_CONTENT)  # hashes and counts only


def test_a_manifest_entry_outside_the_root_is_reported_not_read(tmp_path):
    secret = tmp_path / "outside.csv"
    secret.write_text(DAY_HEADER + "2020-01-02,1,1,1,1,1\n")
    digest = hashlib.sha256(secret.read_bytes()).hexdigest()
    entry = {"bytes": secret.stat().st_size, "sha256": digest}
    root = _archive(
        tmp_path,
        more=[
            {"name": "../../outside.csv", **entry},
            {"name": str(secret), **entry},
            {"name": "linked.csv", **entry},
        ],
    )
    (root / "day_by_symbol" / "linked.csv").symlink_to(secret)
    status = archive_status(root)
    files = _files(status)
    assert files["day_by_symbol/linked.csv"]["status"] == "outside_root"
    for index in (2, 3):  # "../../outside.csv" and the absolute name: rejected, not echoed
        assert files[f"day_by_symbol/manifest.json#entry-{index}"]["status"] == "invalid_name"
    assert all(item["actual_sha256"] is None for item in files.values())  # never read
    assert status["counts"]["outside_root"] == 1 and status["counts"]["invalid_name"] == 2
    assert "outside.csv" not in json.dumps(status) and str(tmp_path) not in json.dumps(status)
    assert status["state"] == "mismatch"


def test_a_missing_archive_or_manifest_fails_closed(tmp_path):
    with pytest.raises(ArchiveStatusError) as missing:
        archive_status(tmp_path / "nowhere")
    assert missing.value.code == "archive_missing"
    bare = tmp_path / "bare"
    (bare / "day_by_symbol").mkdir(parents=True)
    (bare / "day_by_symbol" / "AAA_day.csv").write_text(AAA_DAY)
    with pytest.raises(ArchiveStatusError) as no_manifest:
        archive_status(bare)
    assert no_manifest.value.code == "manifest_missing"
    root = _archive(tmp_path)
    (root / "day_by_date" / "last-21-days_manifest.json").write_text("not json")
    status = archive_status(root)
    bad = [m for m in status["manifests"] if m["state"] == "invalid"]
    assert [m["problem"] for m in bad] == ["manifest is not JSON"]
    assert status["state"] == "mismatch"
    assert _files(status)["day_by_date/2021-06-01_day.csv"]["status"] == "extra"


def _cli(tmp_path, root) -> list[str]:
    return ["historicaldata-status", str(root), "--state-dir", str(tmp_path / "state")]


def test_the_cli_reads_a_local_path_and_exits_by_state(tmp_path, capsys, trading):
    root = _archive(tmp_path)
    assert main(_cli(tmp_path, root)) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ok"
    (root / "day_by_symbol" / "AAA_day.csv").write_text("changed")
    assert main(_cli(tmp_path, root)) == 1
    assert main(_cli(tmp_path, tmp_path / "nowhere")) == 2
    assert "archive_missing" in capsys.readouterr().err
    assert callable(add_parser)


def test_the_cli_refuses_when_the_trading_module_is_off(tmp_path, capsys, trading):
    root = _archive(tmp_path)
    trading["on"] = False
    assert main(_cli(tmp_path, root)) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("trading_module_disabled:")


def _skipped_audit_rows(database) -> int:
    connection = _connect(database)
    try:
        return connection.execute(
            "SELECT COUNT(*) FROM operator_audit_events WHERE event_type=?",
            ("research_module.activation_skipped",),
        ).fetchone()[0]
    finally:
        connection.close()


def _dump(database) -> list[str]:
    connection = _connect(database)
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def test_the_cli_writes_no_audit_row_when_a_module_cannot_activate(tmp_path, capsys, trading):
    database, _header = initialize_state(tmp_path / "state")
    connection = _connect(database)
    try:  # enabled, but no such module is installed: it cannot activate
        connection.execute(
            """INSERT INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json,
             config_digest, revision, updated_at, updated_by)
            VALUES (?, 1, ?, ?, ?, ?, 1, ?, ?)""",
            ("tessera.absent", "0.0.0", "a" * 64, "{}", "b" * 64, utc_now(), "test"),
        )
        connection.commit()
    finally:
        connection.close()
    before = _dump(database)
    root = _archive(tmp_path)
    assert main(_cli(tmp_path, root)) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ok"
    assert _skipped_audit_rows(database) == 0 and _dump(database) == before
    # The same state does record the skip on the default (control service) path.
    configure_for_state(tmp_path / "state")
    assert _skipped_audit_rows(database) == 1


# -- malformed archive content fails closed, per file, with fixed codes ---------------------


def _one(tmp_path, extra: dict) -> dict:
    """An archive whose day_by_symbol manifest also lists ``extra``; the status of that entry."""
    return archive_status(_archive(tmp_path, more=[extra]))


def _entry(status, index=2) -> dict:
    return _files(status)[f"day_by_symbol/manifest.json#entry-{index}"]


@pytest.mark.parametrize(
    "name",
    [
        "a" * 256,  # ENAMETOOLONG if joined and stat-ed
        "x" * 200 + "/" + "y" * 200,
        "\ud800.csv",  # lone surrogate: cannot be encoded
        "SECRET NAME, 123.45, anything at all",
        "/abs.csv",
        "a//b.csv",
        "./a.csv",
        "",
        "day_by_symbol/AAA_day.csv\n",  # ``$`` alone would admit the trailing newline
    ],
)
def test_a_manifest_name_outside_the_pattern_is_invalid_and_not_echoed(tmp_path, name):
    entry = {"name": name, "bytes": 1, "sha256": "0" * 64}
    status = _one(tmp_path, entry)
    item = _entry(status)
    assert item["status"] == "invalid_name" and item["actual_sha256"] is None
    assert status["counts"]["invalid_name"] == 1 and status["state"] == "mismatch"
    text = json.dumps(status)  # also proves it encodes (no lone surrogate survives)
    assert (name and name not in text) or not name
    assert str(tmp_path) not in text


def test_a_name_at_the_length_limit_is_checked_normally(tmp_path):
    item = _files(_one(tmp_path, {"name": "a" * 255, "bytes": 1, "sha256": "0" * 64}))
    assert item["day_by_symbol/" + "a" * 255]["status"] == "missing"


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"bytes": 1},
        {"sha256": "0" * 64},
        {"bytes": "1", "sha256": "0" * 64},
        {"bytes": True, "sha256": "0" * 64},
        {"bytes": 1, "sha256": "XYZ"},
    ],
)
def test_an_entry_without_bytes_or_a_wellformed_sha256_is_invalid_entry(tmp_path, fields):
    status = _one(tmp_path, {"name": "CCC_day.csv", **fields})
    item = _files(status)["day_by_symbol/CCC_day.csv"]
    assert item["status"] == "invalid_entry" and item["actual_sha256"] is None
    assert status["counts"]["invalid_entry"] == 1 and status["counts"]["digest_mismatch"] == 0


def test_a_digest_with_a_trailing_newline_is_an_invalid_entry(tmp_path):
    status = _one(tmp_path, {"name": "CCC_day.csv", "bytes": 1, "sha256": "0" * 64 + "\n"})
    item = _files(status)["day_by_symbol/CCC_day.csv"]
    assert item["status"] == "invalid_entry" and item["actual_sha256"] is None
    assert status["counts"]["invalid_entry"] == 1


def test_a_deeply_nested_or_undecodable_manifest_is_invalid_not_an_error(tmp_path):
    root = _archive(tmp_path)
    manifest = root / "day_by_date" / "last-21-days_manifest.json"
    manifest.write_bytes(b"[" * 200_000 + b"]" * 200_000)
    status = archive_status(root)
    bad = [m for m in status["manifests"] if m["state"] == "invalid"]
    assert [m["problem"] for m in bad] == ["manifest is not JSON"]
    manifest.write_bytes(b'{"files": [{"name": "' + b"\xff" + b'"}]}')
    status = archive_status(root)
    assert [m["problem"] for m in status["manifests"] if m["state"] == "invalid"] == [
        "manifest is not JSON"
    ]


def test_a_csv_cell_over_the_field_limit_is_unreadable(tmp_path):
    root = _archive(tmp_path)
    body = (DAY_HEADER + "2020-01-02," + "9" * 200_000 + ",1,1,1,1\n").encode()
    (root / "day_by_symbol" / "CCC_day.csv").write_bytes(body)
    status = archive_status(root)
    assert _files(status)["day_by_symbol/CCC_day.csv"]["status"] == "unreadable"
    assert status["counts"]["unreadable"] == 1 and status["counts"]["extra"] == 0
    assert status["coverage"]["day_by_symbol"]["unverified_files"] == 1
    assert status["coverage"]["day_by_symbol"]["rows"] == 3  # its rows are not counted


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_file_or_manifest_is_reported_not_raised(tmp_path):
    root = _archive(tmp_path)
    data = root / "day_by_symbol" / "AAA_day.csv"
    manifest = root / "day_by_date" / "last-21-days_manifest.json"
    data.chmod(0)
    manifest.chmod(0)
    try:
        status = archive_status(root)
    finally:
        data.chmod(0o600)
        manifest.chmod(0o600)
    assert _files(status)["day_by_symbol/AAA_day.csv"]["status"] == "unreadable"
    bad = [m for m in status["manifests"] if m["state"] == "invalid"]
    assert [(m["problem"], m["sha256"]) for m in bad] == [("manifest is unreadable", None)]
    assert str(tmp_path) not in json.dumps(status)


def test_a_fifo_or_an_unencodable_file_name_on_disk_is_reported(tmp_path):
    root = _archive(tmp_path)
    os.mkfifo(root / "day_by_symbol" / "pipe.csv")
    (root / os.fsdecode(b"bad\xffname.csv")).write_bytes(b"x")
    status = archive_status(root)
    files = _files(status)
    assert files["day_by_symbol/pipe.csv"]["status"] == "special_file"
    assert files["#unnamed-0"]["status"] == "invalid_name"
    assert status["state"] == "mismatch"
    json.dumps(status).encode("utf-8")  # strict: no surrogate escapes leak out


def test_a_date_that_is_not_a_calendar_date_is_ignored(tmp_path):
    root = _archive(tmp_path)
    body = (DAY_HEADER + "9999-99-99,1,1,1,1,1\n2022-01-0212,1,1,1,1,1\n").encode()
    (root / "day_by_symbol" / "CCC_day.csv").write_bytes(body)
    coverage = archive_status(root)["coverage"]["day_by_symbol"]
    assert coverage["last_date"] == "2021-06-01" and coverage["rows"] == 5


def test_a_date_with_a_trailing_newline_is_not_counted(tmp_path):
    root = _archive(tmp_path)
    body = (DAY_HEADER + '"2030-01-02\n",1,1,1,1,1\n2030-01-03 ,1,1,1,1,1\n').encode()
    (root / "day_by_symbol" / "CCC_day.csv").write_bytes(body)
    coverage = archive_status(root)["coverage"]["day_by_symbol"]
    assert coverage["rows"] == 5 and coverage["last_date"] == "2030-01-03"
    (root / "day_by_symbol" / "CCC_day.csv").write_bytes(
        (DAY_HEADER + '"2030-01-02\n",1,1,1,1,1\n').encode()
    )
    coverage = archive_status(root)["coverage"]["day_by_symbol"]
    assert coverage["rows"] == 4 and coverage["last_date"] == "2021-06-01"


def test_the_listed_problems_are_capped_and_flagged(tmp_path):
    more = [{"name": f"Z{i}_day.csv", "bytes": 1, "sha256": "0" * 64} for i in range(5)]
    status = archive_status(_archive(tmp_path, more=more), max_listed=3)
    assert len(status["files"]) == 3 and status["files_truncated"] is True
    assert status["counts"]["missing"] == 5


# -- route and tool ------------------------------------------------------------------------


@pytest.fixture
def trading(monkeypatch):
    state = {"on": True}
    monkeypatch.setattr(
        research_modules, "module_ids", lambda: ("tessera.trading",) if state["on"] else ()
    )
    return state


def _world(tmp_path, connectors):
    env = Env(tmp_path)
    config = {"data_root": str(tmp_path / "data"), "connectors": connectors}
    write_private(env.state / "research-data.json", json.dumps(config))
    app = create_app(env.state)
    app.include_router(build_router())
    return env, TestClient(app, raise_server_exceptions=False)


def _agent(env, scopes, name):
    env.agent(scopes, name=name)
    return {
        "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }


def test_the_route_reads_only_the_configured_root_and_needs_data_read(tmp_path, trading):
    root = _archive(tmp_path)
    other = _archive(tmp_path / "elsewhere")
    (other / "day_by_symbol" / "AAA_day.csv").write_text("changed")
    env, client = _world(tmp_path, {ARCHIVE_CONNECTOR_ID: {"settings": {"local_root": str(root)}}})
    reader = _agent(env, ["data:read"], "reader")
    url = PREFIX + STATUS_PATH
    answer = client.get(url, headers=reader, params={"archive_path": str(other)})
    assert answer.status_code == 200, answer.text
    assert answer.json()["state"] == "ok" and answer.json()["counts"]["ok"] == 3
    assert str(root) not in answer.text and str(tmp_path) not in answer.text
    assert client.get(url, headers=_agent(env, ["experiments:read"], "nobody")).status_code == 403
    trading["on"] = False
    off = client.get(url, headers=reader)
    assert off.status_code == 409 and off.json()["code"] == "trading_module_disabled"
    assert client.get(url).status_code in {401, 403}  # credentials first: no enable-state leak


def test_the_route_answers_malformed_content_without_a_server_error(tmp_path, trading):
    root = _archive(tmp_path, more=[{"name": "\ud800.csv", "bytes": 1, "sha256": "0" * 64}])
    os.mkfifo(root / "day_by_symbol" / "pipe.csv")
    (root / os.fsdecode(b"bad\xffname.csv")).write_bytes(b"x")
    env, client = _world(tmp_path, {ARCHIVE_CONNECTOR_ID: {"settings": {"local_root": str(root)}}})
    answer = client.get(PREFIX + STATUS_PATH, headers=_agent(env, ["data:read"], "reader"))
    assert answer.status_code == 200, answer.text
    counts = answer.json()["counts"]
    assert counts["invalid_name"] == 2 and counts["special_file"] == 1
    assert str(tmp_path) not in answer.text


def test_the_route_refuses_without_a_configured_archive(tmp_path, trading):
    env, client = _world(tmp_path, {})
    reader = _agent(env, ["data:read"], "reader")
    answer = client.get(PREFIX + STATUS_PATH, headers=reader)
    assert answer.status_code == 409 and answer.json()["code"] == "archive_not_configured"
    missing = {"settings": {"local_root": str(tmp_path / "nowhere")}}
    config = {"data_root": str(tmp_path / "data"), "connectors": {ARCHIVE_CONNECTOR_ID: missing}}
    (env.state / "research-data.json").unlink()
    write_private(env.state / "research-data.json", json.dumps(config))
    gone = client.get(PREFIX + STATUS_PATH, headers=reader)
    assert gone.status_code == 409 and gone.json()["code"] == "archive_missing"
    assert str(tmp_path) not in gone.text


class _Server:
    def __init__(self):
        self.tools = {}

    def tool(self, annotations=None):
        def register(fn):
            self.tools[fn.__name__] = (fn, annotations)
            return fn

        return register


class _Client:
    def __init__(self):
        self.calls = []

    async def research_get(self, path, as_of_cursor=None, query=None):
        self.calls.append((path, as_of_cursor, query))
        return {"ok": True}


def test_the_tool_is_read_only_scoped_and_absent_off_scope(trading):
    server, client = _Server(), _Client()
    assert register_status_tools(server, client, frozenset({"data:read"})) == list(
        STATUS_TOOL_SCOPES
    )
    fn, annotations = server.tools["tessera_trading_historicaldata_archive_status"]
    assert annotations.readOnlyHint and not annotations.destructiveHint
    asyncio.run(fn())
    assert client.calls == [(PREFIX + STATUS_PATH, None, {})]
    assert register_status_tools(_Server(), client, frozenset({"data:propose"})) == []
    trading["on"] = False
    assert register_status_tools(_Server(), client) == []


# -- symbols.csv presence ----------------------------------------------------------------


def test_a_sample_without_symbols_csv_is_flagged_though_its_files_verify(tmp_path):
    status = archive_status(_archive(tmp_path))
    assert status["state"] == "ok"
    assert status["symbols_csv"] == {"present": False, "status": "missing"}


@pytest.mark.parametrize("listed", ["ok", "digest_mismatch", "extra"])
def test_a_present_symbols_csv_reports_whether_a_manifest_vouches_for_it(tmp_path, listed):
    root = _archive(tmp_path)
    (root / "symbols.csv").write_bytes(b"symbol\nAAA\n")
    if listed != "extra":
        body = b"symbol\nAAA\n" if listed == "ok" else b"symbol\nBBB\n"
        (root / "manifest.json").write_bytes(_manifest({"symbols.csv": body}))
    assert archive_status(root)["symbols_csv"] == {"present": True, "status": listed}


def test_a_symbols_csv_a_manifest_lists_but_the_disk_lacks_is_not_present(tmp_path):
    root = _archive(tmp_path)
    (root / "manifest.json").write_bytes(_manifest({"symbols.csv": b"symbol\nAAA\n"}))
    status = archive_status(root)
    assert status["state"] == "mismatch"
    assert status["symbols_csv"] == {"present": False, "status": "missing"}
