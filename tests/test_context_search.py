"""Project context search: the same hits with and without the full-text index, fresh writes, and
what must never be copied or returned. Synthetic state, no network."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from owner_inbox_world import AGENT, STAMP
from test_agent_memory_records import MemoryWorld

from tessera_control import context_index
from tessera_control.context_index import (
    INDEX_NAME,
    SOURCES,
    ContextIndex,
    index_all,
    match_expression,
)
from tessera_control.store import _connected, _create_schema

SECRET = "0.918273645"  # a held-out result
PRICE = "4321.8765"  # a vendor price
SCOPED = ["loop:pause", "campaign:read", "results:read", "artifact:read"]
DIGEST = "ab" * 32


class SearchWorld(MemoryWorld):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.env.agent(SCOPED, "scoped")
        self.search_store = self.app.state.context_search
        self.database = self.search_store.database_path
        self.file = self.env.state / INDEX_NAME

    def index(self):
        index_all(self.database, self.search_store.index)

    def without_fts5(self):
        self.search_store.index = ContextIndex(self.database, allow_fts5=False)

    def raw(self, who="host", project=None, **params):
        headers = self.headers if who == "owner" else self.agent(who)
        path = f"/projects/{project or self.project}/context-search"
        return self.client.get(path, params=params, headers=headers)

    def find(self, q="", who="host", **params):
        response = self.raw(who, q=q, **params)
        assert response.status_code == 200, response.text
        return response.json()

    def found(self, q="", who="host", **params):
        return [hit["title"] for hit in self.find(q, who, **params)["hits"]]

    def insert(self, table, **values):
        self.env.execute(
            f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
            *values.values(),
        )

    def other_project(self):
        self.insert(
            "projects", id="project_other", org_id=self.env.owner["org_id"], name="Other",
            created_at=STAMP,
        )  # fmt: skip
        return "project_other"

    def experiment(self, ident="exp_1", project=None, goal="Does curriculum warmup help?"):
        owner = self.env.owner["id"]
        with _connected(self.database) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            for sql, args in (
                (
                    "INSERT INTO research_experiments VALUES (?,?,?,'Beats the baseline',1,?,?,?)",
                    (ident, project or self.project, goal, STAMP, STAMP, owner),
                ),
                (
                    "INSERT INTO research_experiment_designs (experiment_id, revision, goal, "
                    "success_criterion, protocol, metric, created_at, created_by_principal_id) "
                    "VALUES (?,1,?,'Beats the baseline','p','validation_loss',?,?)",
                    (ident, goal, STAMP, owner),
                ),
                (
                    "INSERT INTO research_conclusions (id, experiment_id, design_revision, "
                    "statement, status, revision, created_at, updated_at, "
                    "created_by_principal_id) VALUES (?,?,1,?,'reviewed',1,?,?,?)",
                    (f"c_{ident}", ident, f"Sealed score {SECRET}", STAMP, STAMP, owner),
                ),
                (
                    "INSERT INTO research_attempt_measurements (id, attempt_id, name, value_json, "
                    "created_at, created_by_principal_id) VALUES (?,?,'sealed_score',?,?,?)",
                    (f"m_{ident}", f"a_{ident}", SECRET, STAMP, owner),
                ),
            ):
                db.execute(sql, args)

    def trading(self, project=None, ident="d1", principal="host"):
        self.insert(
            "delegated_data_decisions", decision_id=ident, org_id=self.env.owner["org_id"],
            project_id=project or self.project, delegation_id="g", proposal_id=f"listing-{ident}",
            proposal_digest=DIGEST, command="secmaster approve", kind="split",
            request_digest=DIGEST, terms_digest=DIGEST, effective_level="autonomous",
            outcome="approved", reasons=f"close {PRICE} on the vendor row", apply_state="applied",
            principal_id=self.env.agent(name=principal)["id"], created_at=STAMP,
        )  # fmt: skip

    def note(self, text, who="host", agent=AGENT):
        body = {
            "status": {"state": "idle", "open_runs": []},
            "notes": [
                {"scope": "program", "version": 1, "text": text, "cites": ["paper:1"],
                 "run_id": "run-1", "updated_at": 1.0}
            ],
        }  # fmt: skip
        self.post(f"{self.base}/agents/{agent}/reports", body, headers=self.agent(who))

    def copied(self):
        """Everything the search layer keeps: the copied documents and the full-text file."""
        rows = self.env.query("SELECT * FROM context_documents")
        kept = json.dumps([tuple(row) for row in rows]).encode()
        return kept + (self.file.read_bytes() if self.file.exists() else b"")


@pytest.fixture
def world(tmp_path):
    return SearchWorld(tmp_path)


def _seed(world):
    world.make(title="Warmup schedule", body="A long warmup keeps the loss stable.",
               tags=["training"], subject_refs=["campaign:c1"], author_agent=AGENT)  # fmt: skip
    world.make("hypothesis", title="Café seeds", body="Variance falls with more seeds and warmup.")
    world.make("lesson", title="Batch size", body="Unrelated.", evidence_refs=["campaign:c1"])


# -- modes ----------------------------------------------------------------------------------------


def test_every_mode_gives_the_same_hits(world):
    _seed(world)
    before = world.find("warmup")
    assert (before["search_mode"], before["indexed_through"]) == ("fts5+like_tail", None)
    world.index()
    indexed = world.find("warmup")
    assert indexed["search_mode"] == "fts5" and indexed["indexed_through"] is not None
    assert [h["title"] for h in indexed["hits"]] == ["Warmup schedule", "Café seeds"]
    assert indexed["total"] == 2 and indexed["project_id"] == world.project
    assert indexed["query"] == "warmup" and indexed["untrusted_data"] is True
    assert all(hit["untrusted_data"] is True for hit in indexed["hits"])
    world.without_fts5()
    fallback = world.find("warmup")
    assert fallback["search_mode"] == "like_fallback"
    assert before["hits"] == indexed["hits"] == fallback["hits"]
    for query in ("cafe", "CAFÉ", "seed", "training", "warm loss"):
        assert len(world.found(query)) == 1, query
    assert world.found("arm") == []  # a word is matched from its start in every mode


@pytest.mark.parametrize("damage", ["delete", "corrupt", "empty"])
def test_the_index_file_can_be_lost_at_any_time(world, damage):
    _seed(world)
    world.index()
    expected = world.find("warmup")
    if damage == "delete":
        world.file.unlink()
    else:
        world.file.write_bytes(b"not a database" * 1000 if damage == "corrupt" else b"")
    again = world.find("warmup")
    assert again["search_mode"] == "fts5" and again["hits"] == expected["hits"]
    assert world.file.stat().st_mode & 0o777 == 0o600


def test_an_index_file_that_cannot_be_used_falls_back(world):
    _seed(world)
    world.index()
    expected = world.find("warmup")["hits"]
    world.file.unlink()
    world.file.mkdir()
    fallback = world.find("warmup")
    assert fallback["search_mode"] == "like_fallback" and fallback["hits"] == expected
    world.index()  # a pass still copies the documents


def test_the_control_database_holds_no_virtual_table_and_a_search_commits_nothing(world):
    _seed(world)
    world.index()
    watcher = sqlite3.connect(world.database)
    before = watcher.execute("PRAGMA data_version").fetchone()[0]
    world.file.unlink()
    world.make(title="Warmup again")
    after_write = watcher.execute("PRAGMA data_version").fetchone()[0]
    assert after_write != before
    assert len(world.found("warmup")) == 3
    assert world.find("warmup", rebuild="true")["rebuilt"] is False  # an agent's is ignored
    assert watcher.execute("PRAGMA data_version").fetchone()[0] == after_write
    schema = " ".join(r[0] or "" for r in watcher.execute("SELECT sql FROM sqlite_master"))
    watcher.close()
    assert "VIRTUAL TABLE" not in schema.upper()


def test_a_memory_control_database_keeps_its_index_in_memory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    _create_schema(db)
    db.execute(
        "INSERT INTO agent_memory_records (memory_id, org_id, project_id, kind, title, body, "
        "body_sha256, body_bytes, created_at, updated_at) "
        "VALUES ('m', 'o', 'p', 'fact', 'Warmup', 'x', '', 1, ?, ?)",
        (STAMP, STAMP),
    )
    index = ContextIndex(":memory:")
    assert index.path is None
    assert index.run_pass(db, "o", "p")
    found = index.search(db, {"id": "u", "org_id": "o", "role": "human"}, "p", "warmup")
    assert found["search_mode"] == "fts5" and found["total"] == 1
    assert not list(tmp_path.iterdir())
    db.execute("DROP TABLE delegated_data_decisions")  # an optional source may be missing
    assert index.run_pass(db, "o", "p")
    assert index.search(db, {"id": "u", "org_id": "o", "role": "human"}, "p", "warmup")["total"]


# -- freshness ------------------------------------------------------------------------------------


def test_a_write_since_the_last_pass_is_found_at_once(world):
    _seed(world)
    world.index()
    made = world.make(title="Fresh", body="Written after the pass about gradients.")
    fresh = world.find("gradients")
    assert fresh["search_mode"] == "fts5+like_tail" and world.found("gradients") == ["Fresh"]
    world.send("PATCH", f"/{made['memory_id']}", {"expected_revision": 1, "body": "On optimizers."})
    assert world.found("optimizers") == ["Fresh"] and world.found("gradients") == []
    world.index()
    assert world.find("optimizers")["search_mode"] == "fts5"
    assert world.found("optimizers") == ["Fresh"] and world.found("gradients") == []


def test_a_late_row_with_an_old_time_is_not_missed(world):
    _seed(world)
    world.index()
    made = world.make(title="Imported", body="Older than the pass.")
    world.env.execute(
        "UPDATE agent_memory_records SET updated_at=? WHERE memory_id=?", STAMP, made["memory_id"]
    )
    assert world.found("imported") == ["Imported"]
    world.index()
    assert world.found("imported") == ["Imported"]


def test_a_pass_works_in_batches_and_an_idle_one_writes_nothing(world, monkeypatch):
    monkeypatch.setattr(context_index, "PASS_BATCH", 2)
    for n in range(5):
        world.make(title=f"Batch {n}")
    world.index()
    assert world.find("batch")["search_mode"] == "fts5" and len(world.found("batch")) == 5
    watcher = sqlite3.connect(world.database)
    before = watcher.execute("PRAGMA data_version").fetchone()[0]
    world.index()
    assert watcher.execute("PRAGMA data_version").fetchone()[0] == before
    watcher.close()
    cursors = world.env.query("SELECT source_kind, last_source_id FROM context_index_cursors")
    assert {row[0] for row in cursors} == set(SOURCES)


def test_only_the_owner_rebuilds_and_a_held_restore_stays_unwritten(world):
    _seed(world)
    world.index()
    world.env.execute("UPDATE context_documents SET title='damaged'")
    assert world.find("warmup", who="owner", rebuild="true")["rebuilt"] is True
    titles = {row[0] for row in world.env.query("SELECT title FROM context_documents")}
    assert "damaged" not in titles and "Warmup schedule" in titles
    world.env.execute("UPDATE control_recovery SET state='held_restore'")
    world.env.execute("DELETE FROM context_documents")
    with _connected(world.database) as db:
        org = world.env.owner["org_id"]
        assert world.search_store.index.rebuild(db, org, world.project) is False
        assert world.search_store.index.run_pass(db, org, world.project) is False
    assert world.env.query("SELECT COUNT(*) FROM context_documents")[0][0] == 0


def test_the_service_runs_the_pass_in_the_background(world):
    _seed(world)
    handle = context_index.start_background(world.database, world.search_store.index)
    try:
        for _ in range(200):
            if world.find("warmup")["search_mode"] == "fts5":
                break
            handle._stop.wait(0.05)
        assert world.find("warmup")["search_mode"] == "fts5"
    finally:
        handle.stop()
    with TestClient(world.app):
        pass  # the application starts and stops it with its lifespan
    assert not handle._thread.is_alive()


# -- queries, filters, order ----------------------------------------------------------------------


@pytest.mark.parametrize("fts5", [True, False])
def test_search_syntax_in_a_query_is_only_words(world, fts5):
    world.make(title="foo", body="only one of the words")
    world.make(title="All", body="foo or not bars title secret a quoted")
    world.index()
    if not fts5:
        world.without_fts5()
    assert world.found('foo OR NOT bar* title:secret (a) "quoted"') == ["All"]
    assert world.found("foo OR missing") == [] and world.found("foo NOT words") == []
    assert world.found("body:foo") == []
    for query in ('"', "*", "^", "NEAR(", "()", "title:", "%", "_", "' OR 1=1 --", "\x00", "-foo"):
        assert world.raw(q=query).status_code == 200, query
    for query in ("%", "_", "*", '"'):
        assert world.find(query)["total"] == 0
    assert match_expression(["or", "near"]) == '"or" AND "near"*'


@pytest.mark.parametrize("fts5", [True, False])
def test_filters(world, fts5):
    _seed(world)
    world.index()
    if not fts5:
        world.without_fts5()
    for filters, expected in (
        ({"kind": "hypothesis"}, ["Café seeds"]),
        ({"tag": "training"}, ["Warmup schedule"]),
        ({"subject": "campaign:c1"}, ["Warmup schedule"]),
        ({"agent": AGENT}, ["Warmup schedule"]),
        ({"status": "refuted"}, []),
        ({"source_kind": "artifact"}, []),
        ({"until": "2026-01-01"}, []),
        ({"since": "2026-01-01", "source_kind": "memory"}, ["Warmup schedule", "Café seeds"]),
        ({"limit": 1}, ["Warmup schedule"]),
        ({"limit": 1, "offset": 1}, ["Café seeds"]),
    ):
        assert world.found("warmup", **filters) == expected, filters
    assert world.find("warmup", limit=1)["total"] == 2
    browse = world.find()
    assert (browse["search_mode"], browse["total"]) == ("browse", 3)
    assert world.raw(since="yesterday").status_code in (400, 422)
    assert world.raw(source_kind="tool_output").status_code == 422


def test_the_order_is_fixed(world):
    def change(made, **fields):
        path = f"/{made['memory_id']}/owner-edit"
        done = world.send("POST", path, {"expected_revision": 1, **fields}, "owner")
        assert done.status_code == 200, done.text

    change(world.make(title="alpha archived"), status="archived")
    change(world.make("hypothesis", title="alpha refuted"), status="refuted")
    world.make(title="alpha older")
    world.make(title="alpha newer")
    change(world.make(title="alpha pinned"), pinned=True)
    world.make(title="In the body", body="alpha")
    world.make(title="alpha subject", subject_refs=["alpha"], body="x")
    expected = [
        "alpha subject", "alpha pinned", "alpha newer", "alpha older", "alpha refuted",
        "alpha archived", "In the body",
    ]  # fmt: skip
    assert world.found("alpha") == expected
    world.index()
    assert world.found("alpha") == expected
    # The same time leaves the document id to decide.
    world.env.execute("UPDATE agent_memory_records SET updated_at=?", STAMP)
    first = world.find("alpha")["hits"]
    world.index()
    assert world.find("alpha")["hits"] == first


def test_a_refuted_hypothesis_is_found_and_labelled(world):
    made = world.make("hypothesis", title="Larger batches help", body="Refuted by the ablation.")
    world.index()
    change = {"expected_revision": 1, "status": "refuted"}
    assert world.send("PATCH", f"/{made['memory_id']}", change).status_code == 200
    for _ in range(2):  # before and after the pass that copies the new status
        (hit,) = world.find("batches")["hits"]
        assert (hit["status"], hit["source_kind"]) == ("refuted", "memory")
        assert [h["status"] for h in world.find("", status="refuted")["hits"]] == ["refuted"]
        world.index()


def test_an_expired_record_reads_as_archived(world):
    world.make("working", title="Scratch")
    world.index()
    world.env.execute("UPDATE agent_memory_records SET expires_at=?", STAMP)
    assert world.find("scratch")["hits"][0]["status"] == "archived"
    assert world.find("scratch", status="active")["total"] == 0


# -- what each caller may see ---------------------------------------------------------------------


def _artifact(world, campaign, ident="stageio_1"):
    world.insert(
        "campaign_stage_io", id=ident, org_id=world.env.owner["org_id"], project_id=world.project,
        campaign_id=campaign["id"], stage_key="s1", direction="output", name="report.json",
        kind="json", media_type="application/json", sha256=DIGEST, size_bytes=5,
        path=f"private/{SECRET}", data_class="public", created_at=STAMP,
    )  # fmt: skip


def test_every_listed_source_is_found_by_its_owner(world):
    world.make(title="Memory")
    campaign = world.campaign("curriculum campaign")
    world.env.execute(
        "UPDATE campaigns SET status='stopped', stop_reason='stop_rule:s1.score' WHERE id=?",
        campaign["id"],
    )
    _artifact(world, campaign)
    world.experiment()
    world.note("The curriculum plan.")
    world.trading()
    for _ in range(2):
        hits = {hit["source_kind"]: hit for hit in world.find("", "owner")["hits"]}
        assert set(hits) == set(SOURCES)
        assert hits["run_summary"]["status"] == "stopped"
        assert "stop_rule:s1.score" in hits["run_summary"]["excerpt"]
        assert hits["experiment"]["status"] == "concluded"
        assert "validation_loss" in hits["experiment"]["excerpt"]
        assert DIGEST in hits["artifact"]["excerpt"]
        assert hits["note"]["author_agent"] == AGENT
        assert hits["trading_evidence"]["title"] == "secmaster approve"
        assert hits["trading_evidence"]["status"] == "approved:applied"
        world.index()
    assert len(world.found("curriculum", "owner")) == 3


def test_an_agent_finds_only_what_it_may_read_elsewhere(world):
    foreign = world.campaign("curriculum campaign")
    _artifact(world, foreign)
    world.experiment()
    world.note("The curriculum plan.")
    world.trading()
    world.index()
    plain = world.find("", "host")
    assert {hit["source_kind"] for hit in plain["hits"]} == {"note", "trading_evidence"}
    assert plain["withheld"] == [
        {"source_kind": "run_summary", "required_scope": "campaign:read"},
        {"source_kind": "experiment", "required_scope": "results:read"},
        {"source_kind": "artifact", "required_scope": "artifact:read"},
    ]
    # Another host's note and decision, and a campaign it did not submit, stay hidden.
    scoped = world.find("", "scoped")
    assert scoped["withheld"] == []
    assert {hit["source_kind"] for hit in scoped["hits"]} == {"experiment"}
    world.env.execute(
        "UPDATE campaigns SET submitted_by_principal_id=? WHERE id=?",
        world.env.agent(name="scoped")["id"], foreign["id"],
    )  # fmt: skip
    own = {hit["source_kind"] for hit in world.find("", "scoped")["hits"]}
    assert own == {"experiment", "run_summary", "artifact"}


def test_access_is_that_of_the_memory_records(world):
    assert world.raw().status_code == 200  # every default, no refusal
    assert world.raw("owner").status_code == 200
    assert world.raw("reader").status_code == 403
    assert world.client.get(f"{world.base}/context-search").status_code == 401
    wrong = {**world.agent(), "X-Agent-Destination": "elsewhere"}
    assert world.client.get(f"{world.base}/context-search", headers=wrong).status_code == 403
    other = world.other_project()
    assert world.raw(project=other).status_code == 404
    assert world.raw(project=other, rebuild="true").status_code == 404
    assert world.raw("owner", project=other).status_code == 200


def test_another_project_never_appears(world):
    other = world.other_project()
    world.make(title="Ours", body="zebra")
    moved = world.make(title="Theirs", body="zebra stripes")
    world.env.execute(
        "UPDATE agent_memory_records SET project_id=? WHERE memory_id=?", other, moved["memory_id"]
    )
    world.experiment("exp_other", other, "A zebra experiment")
    world.note("zebra note")
    world.env.execute("UPDATE events SET project_id=? WHERE event_type='agent.note_written'", other)
    world.trading(other)
    for _ in range(2):
        for who in ("host", "scoped", "owner"):
            assert world.found("zebra", who) == ["Ours"]
            assert world.found("", who) == ["Ours"]
        assert set(world.found("zebra", "owner", project=other)) == {
            "Theirs", "A zebra experiment", f"program note by {AGENT}",
        }  # fmt: skip
        world.index()
    # A record that moved after it was copied is caught when its row is read again.
    world.env.execute("UPDATE agent_memory_records SET project_id=?", other)
    assert world.found("zebra") == []


# -- what must never be copied --------------------------------------------------------------------


def test_sealed_results_and_vendor_values_are_never_copied_or_returned(world):
    campaign = world.campaign()
    _artifact(world, campaign)
    world.experiment()
    world.trading()
    owner, org = world.env.owner["id"], world.env.owner["org_id"]
    with _connected(world.database) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute(
            "INSERT INTO campaign_holdout_claims (id, org_id, project_id, partition_digest, "
            "claim_scope, campaign_id, stage_key, input_name, approval_id, spec_digest, status, "
            "opened_at, metrics_json) VALUES ('h',?,?,?,'final',?,'s1','x','a','d','scored',?,?)",
            (org, world.project, DIGEST, campaign["id"], STAMP, json.dumps({"score": SECRET})),
        )
        db.execute(
            "UPDATE campaign_stages SET stop_results_json=? WHERE campaign_id=?",
            (json.dumps([{"observed": SECRET}]), campaign["id"]),
        )
        db.execute(
            "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) VALUES (?,?,'tool.output',1,?,?,?)",
            (org, world.project, owner, STAMP, json.dumps({"text": f"{SECRET} {PRICE}"})),
        )
    for _ in range(2):
        everything = json.dumps(world.find("", "owner", limit=100))
        assert everything.count('"source_kind"') == 4  # the sources really were searched
        for value in (SECRET, PRICE):
            digits = value.split(".")[1]
            assert digits not in everything
            assert digits.encode() not in world.copied()
            found = world.find(value, "owner")
            assert found["hits"] == [] and world.found(digits, "owner") == []
        world.index()
    assert world.env.query("SELECT COUNT(*) FROM context_documents")[0][0] == 4


def test_an_unlisted_source_is_neither_searched_nor_kept(world):
    world.make(title="Listed")
    world.index()
    world.env.execute(
        "INSERT INTO context_documents SELECT 'ctx_x', org_id, project_id, 'tool_output', 'x', 1, "
        "'Listed raw output', body, '[]', '[]', 'active', NULL, 'project', 'z', NULL, indexed_at, "
        "updated_at FROM context_documents"
    )
    assert world.found("listed", "owner") == ["Listed"]
    world.index()
    kinds = {row[0] for row in world.env.query("SELECT source_kind FROM context_documents")}
    assert kinds == {"memory"}


def test_deleted_text_is_gone_from_results_the_copy_and_the_file(world):
    made = world.make(title="Private", body="the word xylophone appears here")
    world.make(title="Kept", body="nothing special")
    world.index()
    assert world.found("xylophone") == ["Private"] and b"xylophone" in world.copied()
    assert world.send("DELETE", f"/{made['memory_id']}", who="owner").status_code == 200
    assert b"xylophone" not in world.copied()
    assert world.found("xylophone") == [] and world.found("private") == []
    world.index()
    assert world.found() == ["Kept"]


@pytest.mark.parametrize("fts5", [True, False])
def test_a_stale_copy_of_a_deleted_record_is_never_shown(world, fts5):
    world.make(title="Private", body="xylophone")
    world.index()
    if not fts5:
        world.without_fts5()
    # Deleted behind the search layer's back: both copies still hold the text.
    world.env.execute(
        "UPDATE agent_memory_records SET title='', body='', status='archived', deleted_at=?", STAMP
    )
    assert b"xylophone" in world.copied()
    assert "xylophone" not in json.dumps(world.find("xylophone")["hits"])
    assert world.find("xylophone")["total"] == 0 and world.find("")["total"] == 0
    world.index()
    assert world.env.query("SELECT COUNT(*) FROM context_documents")[0][0] == 0


def test_the_allowlist_names_its_sources_and_no_result_column():
    assert tuple(SOURCES) == (
        "memory", "run_summary", "experiment", "note", "artifact", "trading_evidence"
    )  # fmt: skip
    text = SimpleNamespace(sql=" ".join(source.sql for source in SOURCES.values())).sql
    for name in ("value_json", "metrics_json", "statistic_json", "statement", "reasons", "content",
                 "receipt_json", "stop_results_json", "o.path", "*,", "SELECT *"):  # fmt: skip
        assert name not in text, name
