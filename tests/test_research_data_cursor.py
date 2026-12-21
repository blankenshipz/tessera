"""research data reads take ``as_of_cursor`` and echo ``cursor``; the same cursor
gives the same bytes, and a changed data state (tables, config or data-root files) refuses
an old cursor with ``cursor_moved``."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from test_research_data_api import (  # noqa: F401
    _agent,
    _connectors,
    _decide,
    _ingest,
    _post,
    _world,
)

from tessera_control.api import create_app
from tessera_mcp.client import ControlClient, ControlRefusal
from tessera_mcp.config import Config


def _executed(tmp_path):
    env, client, owner = _world(tmp_path)
    reader = _agent(env, ["data:read"], "reader")
    row = _ingest(client, owner, "p1").json()
    ran = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1").json()
    assert ran["status"] == "succeeded", ran
    cut = _post(
        client,
        "/data/cuts",
        {"connector_id": "local.files", "as_of": "2099-01-01T00:00:00Z"},
        owner,
        "c1",
    ).json()
    done = _decide(client, f"/data/cuts/{cut['id']}/execute", cut, owner, "x1").json()
    assert done["status"] == "succeeded", done
    return env, client, owner, reader, row, cut


def test_data_reads_echo_one_cursor_and_are_byte_stable_under_it(tmp_path):
    env, client, owner, reader, row, cut = _executed(tmp_path)
    paths = [
        "/data/connectors",
        "/data/requests",
        "/data/requests?kind=cut",
        f"/data/requests/{row['id']}",
        "/data/journal/local.files",
        "/data/logs/local.files/verify",
        f"/data/cuts/{cut['id']}/export",
        f"/data/cuts/{cut['id']}/availability",
    ]
    cursors = set()
    for path in paths:
        plain = client.get(path, headers=reader)
        assert plain.status_code == 200, (path, plain.text)
        cursor = plain.json()["cursor"]
        assert cursor.startswith("rev_")
        cursors.add(cursor)
        joiner = "&" if "?" in path else "?"
        again = [client.get(f"{path}{joiner}as_of_cursor={cursor}", headers=reader) for _ in "ab"]
        assert again[0].status_code == 200
        assert again[0].content == again[1].content == plain.content, path
    assert len(cursors) == 1
    (cursor,) = cursors
    assert client.get("/data/connectors?as_of_cursor=rev_xyz", headers=reader).status_code == 422

    # A new proposal changes the tables: the old cursor is refused, never answered.
    _ingest(client, owner, "p2")
    moved = client.get(f"/data/requests?as_of_cursor={cursor}", headers=reader)
    assert moved.status_code == 409
    assert moved.json()["code"] == "cursor_moved"
    second = client.get("/data/requests", headers=reader).json()["cursor"]
    assert second != cursor

    # A file under the data root changes the revision too (logs and cuts live there).
    (tmp_path / "data" / "stray.txt").write_text("x")
    third = client.get("/data/connectors", headers=reader).json()["cursor"]
    assert third != second


def test_mcp_data_reads_pin_and_relay_cursor_moved(tmp_path):
    env, client, owner, _reader, row, _cut = _executed(tmp_path)
    _agent(env, ["data:read", "data:propose"], "mcp")
    reference = tmp_path / "agent.token"
    reference.write_text("synthetic-mcp-token-" + "x" * 30)
    reference.chmod(0o600)
    control = ControlClient(
        Config("http://127.0.0.1:8765", reference, env.project["id"], "planner.local"),
        httpx.ASGITransport(app=create_app(env.state)),
    )
    journal = asyncio.run(control.data_journal("local.files"))
    cursor = journal["cursor"]
    pinned = asyncio.run(control.data_journal("local.files", as_of_cursor=cursor))
    assert pinned == journal
    listed = asyncio.run(control.data_requests(kind="ingest", as_of_cursor=cursor))
    assert listed["cursor"] == cursor and listed["requests"][0]["id"] == row["id"]
    _ingest(client, owner, "p2")
    with pytest.raises(ControlRefusal, match="cursor_moved"):
        asyncio.run(control.data_request(row["id"], as_of_cursor=cursor))


def test_a_lock_that_seals_a_window_moves_the_cursor(tmp_path, monkeypatch):
    """ADR 0345: the sealed-window set is part of the data revision, so a pinned read taken
    before a lock answers ``cursor_moved``; unreadable windows move it to a fixed marker."""
    from synthetic_module_fixture import install_synthetic
    from test_sealed_window_by_date import lock

    from tessera_control import research_modules

    install_synthetic(monkeypatch)
    try:
        env, client, owner, reader, row, cut = _executed(tmp_path)
        before = client.get("/data/connectors", headers=reader).json()["cursor"]
        lock(env, connectors=None)  # a plan that seals no window leaves the cursor alone
        assert client.get("/data/connectors", headers=reader).json()["cursor"] == before
        lock(env)
        for path in ("/data/connectors", f"/data/requests/{row['id']}", "/data/sealed-windows"):
            moved = client.get(f"{path}?as_of_cursor={before}", headers=reader)
            assert moved.status_code == 409 and moved.json()["code"] == "cursor_moved", path
        sealed = client.get("/data/sealed-windows", headers=reader).json()
        assert sealed["cursor"] != before and len(sealed["windows"]) == 1
        module = __import__("synthetic_research_module")
        monkeypatch.setattr(module, "plan_sealed_windows", lambda extension: None)
        broken = client.get("/data/sealed-windows", headers=reader).json()
        assert broken["state"] == "unreadable" and broken["cursor"] != sealed["cursor"]
        again = client.get(f"/data/sealed-windows?as_of_cursor={broken['cursor']}", headers=reader)
        assert again.status_code == 200 and again.json() == broken
        refused = client.get(f"/data/cuts/{cut['id']}/export", headers=reader)
        assert refused.json()["code"] == "plan_seal_unreadable"
    finally:
        research_modules._DISCOVERY.clear()
