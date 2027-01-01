"""Context search over what a project's agents may already read.

Three layers, each derived from the one before it:

1. The source tables of the control database, which are the record.
2. ``context_documents``: a searchable copy of the allowlisted fields. ``ContextIndex.run_pass``
   writes it, ``context_index_cursors`` says how far each source was copied.
3. A full-text index in its own file, ``context-index.sqlite3``. It can be deleted at any time and
   is filled again from ``context_documents``. The control database holds no virtual table.

``SOURCES`` is the allowlist. A source that is not listed there is never copied, and each entry
names every column it takes: a new table or column is not searchable until someone adds it. Results
of an experiment (measured, held-out or sealed), file contents, prices, vendor rows and tool output
are in no entry.

A search only reads the control database. The index proposes candidates; what is returned comes from
the source rows themselves, read again under the caller's own access. A stale index can therefore
miss a match it has not seen, but cannot show deleted text, another project's or a source the
caller may not read. Rows written since the last pass are found from the source tables directly
(``like_tail``), and without a usable full-text index the copy is searched the same way
(``like_fallback``). Matching and ranking are done on the source rows, so every mode gives the same
hits in the same order.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args

from .campaign_read_scope import own_clause
from .store import StoreError, _connected, _parse_utc, utc_now

INDEX_NAME = "context-index.sqlite3"
MEMORY = ":memory:"
INDEX_FORMAT = "1"
PASS_SECONDS = 60.0
# Documents copied in one write transaction, so a pass never holds the write lock for long.
PASS_BATCH = 200
MAX_CANDIDATES = 5000
MAX_QUERY_CHARS = 500
MAX_TERMS = 32
EXCERPT_CHARS = 400
MODE_FTS5, MODE_TAIL, MODE_LIKE = "fts5", "fts5+like_tail", "like_fallback"
MODE_BROWSE = "browse"  # no query text: the newest documents, nothing to match
_CORRUPT = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})
_LOG = logging.getLogger(__name__)

SourceKind = Literal["memory", "run_summary", "experiment", "note", "artifact", "trading_evidence"]


# -- the allowlist --------------------------------------------------------------------------------
@dataclass(frozen=True)
class Source:
    """One searchable source. ``sql`` returns the columns in ``_COLUMNS`` for one project.

    ``scope`` is the enrolled action an agent needs to read the source elsewhere in the API.
    ``access`` says which rows it may read: ``project`` all of them, ``campaign`` those of its own
    campaigns, ``principal`` those it wrote. ``access_ref`` holds the campaign or principal. A
    person of the organization reads every row.

    ``run_id`` is the agent run that wrote the text. A reader takes on that run's labels of external
    content, so a source of text that a labelled run may write must name it. It is NULL where no
    single run is recorded: a labelled run is refused the writes behind those sources."""

    tables: tuple[str, ...]
    sql: str
    scope: str | None = None
    access: Literal["project", "campaign", "principal"] = "project"


_COLUMNS = (
    "source_id", "revision", "kind", "title", "body", "tags_json", "subject_refs_json", "status",
    "author_agent", "pinned", "access_ref", "created_at", "updated_at", "run_id",
)  # fmt: skip

SOURCES: Mapping[str, Source] = {
    # An active record past its expiry reads as archived, as it does in agent_memory_records.
    "memory": Source(
        tables=("agent_memory_records",),
        sql="""SELECT memory_id AS source_id, revision, kind, title, body, tags_json,
        subject_refs_json, CASE WHEN status='active' AND pinned=0 AND expires_at<=:now
            THEN 'archived' ELSE status END AS status,
        author_agent, pinned, NULL AS access_ref, created_at, updated_at, run_id
        FROM agent_memory_records
        WHERE org_id=:org AND project_id=:project AND deleted_at IS NULL""",
    ),
    # A stop reason can be set without a new revision, so it is part of the revision here.
    "run_summary": Source(
        tables=("campaigns",),
        scope="campaign:read",
        access="campaign",
        sql="""SELECT c.id AS source_id, c.revision*2+(c.stop_reason IS NOT NULL) AS revision,
        'campaign' AS kind, COALESCE(json_extract(c.spec_json,'$.name'), c.id) AS title,
        'Outcome: ' || c.status || COALESCE(char(10) || 'Stop reason: ' || c.stop_reason, '')
            || COALESCE(char(10) || 'Stages: ' || (SELECT group_concat(
                json_extract(j.value,'$.key'), ', ') FROM json_each(c.spec_json,'$.stages') j), '')
            AS body,
        '[]' AS tags_json, json_array('campaign:' || c.id) AS subject_refs_json, c.status,
        NULL AS author_agent, 0 AS pinned, c.id AS access_ref, c.created_at, c.updated_at,
        NULL AS run_id
        FROM campaigns c WHERE c.org_id=:org AND c.project_id=:project""",
    ),
    # The declared design only. No measurement, score or conclusion is taken, whatever its
    # disclosure: the control database does not mark a single value as disclosed. The metric is
    # its declared name.
    "experiment": Source(
        tables=(
            "research_experiments",
            "research_experiment_designs",
            "research_experiment_variants",
            "research_conclusions",
        ),
        scope="results:read",
        sql="""SELECT e.id AS source_id, e.current_design_revision AS revision,
        'experiment' AS kind, substr(e.goal,1,200) AS title,
        'Goal: ' || e.goal || char(10) || 'Success criterion: ' || e.success_criterion
            || COALESCE(char(10) || 'Metric: ' || (SELECT d.metric
                FROM research_experiment_designs d WHERE d.experiment_id=e.id
                AND d.revision=e.current_design_revision), '')
            || COALESCE(char(10) || 'Variants: ' || (SELECT group_concat(v.name, ', ')
                FROM research_experiment_variants v WHERE v.experiment_id=e.id
                AND v.design_revision=e.current_design_revision), '') AS body,
        '[]' AS tags_json, json_array('experiment:' || e.id) AS subject_refs_json,
        CASE WHEN EXISTS (SELECT 1 FROM research_conclusions k WHERE k.experiment_id=e.id
            AND k.status='reviewed') THEN 'concluded' ELSE 'open' END AS status,
        NULL AS author_agent, 0 AS pinned, NULL AS access_ref, e.created_at, e.updated_at,
        NULL AS run_id
        FROM research_experiments e JOIN projects p ON p.id=e.project_id
        WHERE p.org_id=:org AND e.project_id=:project""",
    ),
    # Notes a host mirrored. The API shows them to the owner only; a host may also find its own.
    "note": Source(
        tables=("events",),
        access="principal",
        sql="""SELECT CAST(n.cursor AS TEXT) AS source_id, 1 AS revision,
        json_extract(n.payload_json,'$.scope') AS kind,
        json_extract(n.payload_json,'$.scope') || ' note by '
            || json_extract(n.payload_json,'$.agent') AS title,
        json_extract(n.payload_json,'$.text') AS body, '[]' AS tags_json,
        COALESCE(json_extract(n.payload_json,'$.cites'),'[]') AS subject_refs_json,
        'recorded' AS status, json_extract(n.payload_json,'$.agent') AS author_agent, 0 AS pinned,
        n.actor_principal_id AS access_ref, n.created_at, n.created_at AS updated_at,
        json_extract(n.payload_json,'$.run_id') AS run_id
        FROM events n WHERE n.event_type='agent.note_written'
        AND n.org_id=:org AND n.project_id=:project""",
    ),
    # Metadata of a campaign's recorded outputs. The stored path is left out with the bytes.
    "artifact": Source(
        tables=("campaign_stage_io", "campaigns"),
        scope="artifact:read",
        access="campaign",
        sql="""SELECT o.id AS source_id, 1 AS revision, o.kind, o.name AS title,
        'Kind: ' || o.kind || COALESCE(char(10) || 'Media type: ' || o.media_type, '')
            || char(10) || 'SHA-256: ' || o.sha256 || char(10) || 'Stage: ' || o.stage_key AS body,
        '[]' AS tags_json, json_array('campaign:' || o.campaign_id) AS subject_refs_json,
        'recorded' AS status, NULL AS author_agent, 0 AS pinned, o.campaign_id AS access_ref,
        o.created_at, o.created_at AS updated_at, NULL AS run_id
        FROM campaign_stage_io o
        WHERE o.direction='output' AND o.org_id=:org AND o.project_id=:project""",
    ),
    # Which data command was decided, on what subject, with what outcome. The written reasons are
    # left out: they may quote vendor rows.
    "trading_evidence": Source(
        tables=("delegated_data_decisions",),
        access="principal",
        sql="""SELECT t.decision_id AS source_id, 1 AS revision,
        COALESCE(t.kind, 'data_decision') AS kind, t.command AS title,
        'Subject: ' || t.proposal_id || char(10) || 'Status: ' || t.outcome || ', '
            || t.apply_state || char(10) || 'Digest: ' || t.proposal_digest AS body,
        '[]' AS tags_json, json_array(t.proposal_id) AS subject_refs_json,
        t.outcome || ':' || t.apply_state AS status, NULL AS author_agent, 0 AS pinned,
        t.principal_id AS access_ref, t.created_at,
        COALESCE(t.applied_at, t.created_at) AS updated_at, NULL AS run_id
        FROM delegated_data_decisions t WHERE t.org_id=:org AND t.project_id=:project""",
    ),
}
assert tuple(SOURCES) == get_args(SourceKind)


# -- text -----------------------------------------------------------------------------------------
_WORD = re.compile(r"[^\W_]+")


def words(text: str | None) -> list[str]:
    """The words of a text without case or accents. The index, the ``LIKE`` search and the final
    match all use these, so they agree on what a word is."""
    folded = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", text or "").casefold())
    return _WORD.findall("".join(c for c in folded if not unicodedata.combining(c)))


def _fields(row: Mapping[str, Any]) -> tuple[str, str, str]:
    """A document's title, labels (tags and subjects) and body, as words."""
    labels = [*json.loads(row["tags_json"]), *json.loads(row["subject_refs_json"])]
    parts = (row["title"], " ".join(map(str, labels)), row["body"])
    return tuple(" ".join(words(part)) for part in parts)


def _sql_words(title, tags_json, subject_refs_json, body) -> str:
    row = {"title": title, "body": body, "tags_json": tags_json,
           "subject_refs_json": subject_refs_json}  # fmt: skip
    return " ".join(_fields(row))


def _terms(query: str) -> list[str]:
    return list(dict.fromkeys(words(query)))[:MAX_TERMS]


def _by_prefix(term: str) -> bool:
    """``seed`` finds ``seeds``; a word of one or two letters must match whole."""
    return len(term) > 2


def match_expression(terms: Iterable[str]) -> str:
    """An FTS5 query that needs every term. A term holds letters and digits only and is quoted, so
    an operator, column filter or parenthesis in the request is a plain word or nothing."""
    return " AND ".join(f'"{term}"' + ("*" if _by_prefix(term) else "") for term in terms)


def _relevance(row: Mapping[str, Any], terms: list[str]) -> int | None:
    """How well a row matches, or None unless every term does. Each term counts once, for the best
    place it was found, so length and repetition do not raise a document."""
    fields = [text.split() for text in _fields(row)]
    score = 0
    for term in terms:
        best = 0
        for found, weight in zip(fields, (6, 4, 2), strict=True):
            if term in found:
                best = max(best, weight)
            elif _by_prefix(term) and any(word.startswith(term) for word in found):
                best = max(best, weight - 1)
        if not best:
            return None
        score += best
    return score


def _excerpt(body: str, terms: list[str]) -> str:
    """The part of the body around the first matching word."""
    if len(body) <= EXCERPT_CHARS:
        return body
    start = 0
    for found in _WORD.finditer(body):
        folded = "".join(words(found.group()))
        if any(folded == t or (_by_prefix(t) and folded.startswith(t)) for t in terms):
            start = max(0, min(found.start() - EXCERPT_CHARS // 4, len(body) - EXCERPT_CHARS))
            break
    end = start + EXCERPT_CHARS
    return ("…" if start else "") + body[start:end] + ("…" if end < len(body) else "")


# -- requests -------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Filters:
    source_kind: str | None = None
    kind: str | None = None
    status: str | None = None
    tag: str | None = None
    subject: str | None = None
    agent: str | None = None
    since: str | None = None
    until: str | None = None


def _moment(value: str | None, name: str, *, end: bool = False) -> datetime | None:
    """A time with an offset, or a UTC date; ``end`` takes a date to the end of its day."""
    if value is None:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            day = datetime.fromisoformat(value).replace(tzinfo=UTC)
            return day + timedelta(days=1, microseconds=-1) if end else day
        return _parse_utc(value)
    except (ValueError, OverflowError):
        raise StoreError(
            f"Invalid request: {name} is a date or an ISO 8601 time with an offset."
        ) from None


_STATUS_RANK = {"refuted": 2, "superseded": 3, "archived": 4}


def _rank(row: Mapping[str, Any], score: int, exact: bool) -> tuple:
    """Relevance, exact subject, status, newest first, then a fixed order."""
    status = 0 if row["pinned"] else _STATUS_RANK.get(row["status"], 1)
    return (-score, not exact, status, -_parse_utc(row["updated_at"]).timestamp(), row["doc_id"])


def doc_id(org_id: str, project_id: str, source_kind: str, source_id: str) -> str:
    named = "\n".join((org_id, project_id, source_kind, source_id))
    return "ctx_" + hashlib.sha256(named.encode()).hexdigest()[:32]


def _content_digest(row: Mapping[str, Any]) -> str:
    text = [row[name] for name in ("title", "body", "tags_json", "subject_refs_json")]
    return hashlib.sha256(json.dumps(text).encode()).hexdigest()


# -- the full-text file ---------------------------------------------------------------------------
class IndexUnavailable(Exception):
    """The full-text index cannot be used now; the caller searches without it."""


class ContextIndex:
    """The index of one control database.

    ``index_dir`` holds the full-text file; by default it is the control database's directory. With
    a ``:memory:`` control database the index is in memory too. ``allow_fts5=False`` never uses
    FTS5. Every method takes the caller's open connection to the control database."""

    def __init__(
        self,
        database_path: Path | str,
        *,
        index_dir: Path | str | None = None,
        allow_fts5: bool = True,
    ):
        self.allow_fts5 = allow_fts5
        self.path: Path | None = None
        self._lock = threading.RLock()
        self._shared: sqlite3.Connection | None = None
        if index_dir is not None:
            self.path = Path(index_dir) / INDEX_NAME
        elif str(database_path) != MEMORY:
            self.path = Path(database_path).parent / INDEX_NAME

    @staticmethod
    def _prepare(db: sqlite3.Connection) -> None:
        # Removed text leaves the file's pages as well as its rows.
        db.execute("PRAGMA secure_delete=ON")
        held = db.execute("SELECT 1 FROM sqlite_master WHERE name='indexed_projects'").fetchone()
        if held is not None:
            return
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS documents (id INTEGER PRIMARY KEY, "
                "doc_id TEXT NOT NULL UNIQUE, project_id TEXT NOT NULL, content TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS documents_by_project ON documents(project_id, doc_id)"
            )
            db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(title, labels, body, "
                "tokenize='unicode61')"
            )
            try:
                db.execute("INSERT INTO words(words, rank) VALUES('secure-delete', 1)")
            except sqlite3.OperationalError:
                pass  # SQLite before 3.42 drops the words at a later merge
            db.execute(
                "CREATE TABLE IF NOT EXISTS indexed_projects "
                "(project_id TEXT PRIMARY KEY, marker TEXT NOT NULL)"
            )
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    def _open(self) -> sqlite3.Connection:
        if self.path is None:
            if self._shared is None:
                db = sqlite3.connect(MEMORY, isolation_level=None, check_same_thread=False)
                self._prepare(db)
                self._shared = db
            return self._shared
        if self.path.is_symlink():
            raise IndexUnavailable("the index file is a symbolic link")
        os.close(os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        try:
            self._prepare(db)
        except BaseException:
            db.close()
            raise
        return db

    def _discard(self) -> None:
        """Drop a damaged file; it is filled again from ``context_documents``."""
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{self.path}{suffix}").unlink(missing_ok=True)

    def _use(self, work: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run ``work`` on the full-text index; a damaged file is replaced once."""
        if not self.allow_fts5:
            raise IndexUnavailable("FTS5 is switched off")
        with self._lock:
            for attempt in (1, 2):
                db = None
                try:
                    db = self._open()
                    return work(db)
                except (sqlite3.Error, OSError) as error:
                    if db is not None and db.in_transaction:
                        with suppress(sqlite3.Error):  # a damaged file may refuse this too
                            db.execute("ROLLBACK")
                    code = (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF
                    if attempt == 2 or self.path is None or code not in _CORRUPT:
                        raise IndexUnavailable(type(error).__name__) from error
                finally:
                    if db is not None and db is not self._shared:
                        db.close()
                try:
                    self._discard()
                except OSError as error:
                    raise IndexUnavailable(type(error).__name__) from error
        raise AssertionError("unreachable")

    @staticmethod
    def _drop(db: sqlite3.Connection, doc_ids: Iterable[str]) -> None:
        for name in doc_ids:
            row = db.execute("SELECT id FROM documents WHERE doc_id=?", (name,)).fetchone()
            if row is not None:
                db.execute("DELETE FROM words WHERE rowid=?", row)
                db.execute("DELETE FROM documents WHERE id=?", row)

    def _sync(self, db, control, org_id, project_id) -> None:
        """Bring the project's part of the full-text index level with ``context_documents``."""
        scope = (org_id, project_id)
        marker = f"{INDEX_FORMAT}:" + ":".join(
            str(value)
            for value in control.execute(
                "SELECT COUNT(*), TOTAL(source_revision), MAX(indexed_at) FROM context_documents "
                "WHERE org_id=? AND project_id=?",
                scope,
            ).fetchone()
        )
        seen = "SELECT marker FROM indexed_projects WHERE project_id=?"
        if (db.execute(seen, (project_id,)).fetchone() or (None,))[0] == marker:
            return
        wanted = {
            row[0]: row[1]
            for row in control.execute(
                "SELECT doc_id, content_sha256 FROM context_documents "
                "WHERE org_id=? AND project_id=?",
                scope,
            )
        }
        db.execute("BEGIN IMMEDIATE")
        held = {
            row[0]: row[1]
            for row in db.execute(
                "SELECT doc_id, content FROM documents WHERE project_id=?", (project_id,)
            )
        }
        self._drop(db, [name for name in held if wanted.get(name) != held[name]])
        for name in [name for name in wanted if held.get(name) != wanted[name]]:
            row = control.execute(
                "SELECT title, body, tags_json, subject_refs_json FROM context_documents "
                "WHERE doc_id=?",
                (name,),
            ).fetchone()
            added = db.execute(
                "INSERT INTO documents (doc_id, project_id, content) VALUES (?,?,?)",
                (name, project_id, wanted[name]),
            )
            db.execute(
                "INSERT INTO words (rowid, title, labels, body) VALUES (?,?,?,?)",
                (added.lastrowid, *_fields(row)),
            )
        db.execute("INSERT OR REPLACE INTO indexed_projects VALUES (?,?)", (project_id, marker))
        db.execute("COMMIT")

    def forget(self, name: str) -> None:
        """Remove one document from the full-text index now, if there is one."""
        if self.path is not None and not self.path.exists():
            return

        def work(db):
            db.execute("BEGIN IMMEDIATE")
            self._drop(db, [name])
            db.execute("COMMIT")

        try:
            self._use(work)
        except IndexUnavailable:
            pass  # the next search or pass that can use the file removes it

    # -- copying the sources -----------------------------------------------------------------
    @staticmethod
    def _available(connection) -> dict[str, Source]:
        """The sources whose tables exist."""
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        return {name: s for name, s in SOURCES.items() if tables.issuperset(s.tables)}

    @staticmethod
    def _unindexed(source: Source) -> str:
        """The source's rows with no current copy. Compared row by row, not by time: an import
        keeps the time its text was first written, which may be before the last pass."""
        return (
            f"FROM ({source.sql}) s LEFT JOIN context_documents d ON d.org_id=:org "
            "AND d.project_id=:project AND d.source_kind=:source AND d.source_id=s.source_id "
            "WHERE (d.doc_id IS NULL OR d.source_revision<>s.revision "
            "OR d.updated_at<>s.updated_at OR d.status<>s.status)"
        )

    @staticmethod
    def _scope(org_id, project_id, name="", **more) -> dict[str, Any]:
        return {"org": org_id, "project": project_id, "source": name, "now": utc_now(), **more}

    def _pending(self, connection, org_id, project_id) -> bool:
        """Whether a pass has anything to write (read only)."""
        available = self._available(connection)
        cursors = {
            row[0]
            for row in connection.execute(
                "SELECT source_kind FROM context_index_cursors WHERE project_id=?", (project_id,)
            )
        }
        if not cursors.issuperset(available):
            return True
        for name, source in available.items():
            scope = self._scope(org_id, project_id, name)
            if (
                connection.execute(f"SELECT 1 {self._unindexed(source)} LIMIT 1", scope).fetchone()
                or connection.execute(f"SELECT 1 {self._gone(source)} LIMIT 1", scope).fetchone()
            ):
                return True
        return self._unlisted(connection, "SELECT 1", org_id, project_id).fetchone() is not None

    @staticmethod
    def _gone(source: Source) -> str:
        return (
            "FROM context_documents WHERE org_id=:org AND project_id=:project "
            f"AND source_kind=:source AND source_id NOT IN (SELECT source_id FROM ({source.sql}))"
        )

    def _unlisted(self, connection, verb, org_id, project_id):
        """Copies of a source that is no longer listed, or whose table is gone."""
        names = json.dumps(list(self._available(connection)))
        return connection.execute(
            f"{verb} FROM context_documents WHERE org_id=? AND project_id=? "
            "AND source_kind NOT IN (SELECT value FROM json_each(?))",
            (org_id, project_id, names),
        )

    def _copy(self, connection, org_id, project_id, name, source) -> bool:
        """Copy one batch in the caller's transaction; True when the source is then complete."""
        scope = self._scope(org_id, project_id, name)
        now = scope["now"]
        connection.execute(f"DELETE {self._gone(source)}", scope)
        rows = connection.execute(
            f"SELECT s.* {self._unindexed(source)} ORDER BY s.updated_at, s.source_id "
            f"LIMIT {PASS_BATCH + 1}",
            scope,
        ).fetchall()
        for row in rows[:PASS_BATCH]:
            token = source.access if source.access == "project" else (
                f"{source.access}:{row['access_ref']}"
            )  # fmt: skip
            connection.execute(
                "INSERT OR REPLACE INTO context_documents (doc_id, org_id, project_id, "
                "source_kind, source_id, source_revision, title, body, tags_json, "
                "subject_refs_json, status, author_agent, visibility_token, content_sha256, "
                "source_created_at, indexed_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    doc_id(org_id, project_id, name, row["source_id"]), org_id, project_id, name,
                    row["source_id"], row["revision"], row["title"], row["body"],
                    row["tags_json"], row["subject_refs_json"], row["status"],
                    row["author_agent"], token, _content_digest(row), row["created_at"], now,
                    row["updated_at"],
                ),
            )  # fmt: skip
        if len(rows) > PASS_BATCH:
            return False
        newest = connection.execute(
            "SELECT source_id, updated_at, source_revision FROM context_documents WHERE org_id=? "
            "AND project_id=? AND source_kind=? ORDER BY updated_at DESC, source_id DESC LIMIT 1",
            (org_id, project_id, name),
        ).fetchone()
        connection.execute(
            "INSERT OR REPLACE INTO context_index_cursors (project_id, source_kind, "
            "last_source_id, last_updated_at, last_revision, updated_at) VALUES (?,?,?,?,?,?)",
            (project_id, name, *(newest or (None, None, None)), now),
        )
        return True

    def run_pass(self, connection, org_id: str, project_id: str) -> bool:
        """Copy what changed in one project, in short write transactions, then fill the full-text
        index. False when nothing may be written because the state is held after a restore."""
        while self._pending(connection, org_id, project_id):
            connection.execute("BEGIN IMMEDIATE")
            try:
                if not self._writable(connection):
                    connection.execute("ROLLBACK")
                    return False
                self._unlisted(connection, "DELETE", org_id, project_id)
                for name, source in self._available(connection).items():
                    if not self._copy(connection, org_id, project_id, name, source):
                        break  # give up the write lock between batches
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        try:
            self._use(lambda db: self._sync(db, connection, org_id, project_id))
        except IndexUnavailable:
            pass  # a search falls back, and tries the file again
        return True

    @staticmethod
    def _writable(connection) -> bool:
        row = connection.execute("SELECT state FROM control_recovery WHERE singleton=1").fetchone()
        return row is not None and row[0] == "active"

    def rebuild(self, connection, org_id: str, project_id: str) -> bool:
        """Copy the whole project again. A search meanwhile reads the source tables."""
        connection.execute("BEGIN IMMEDIATE")
        try:
            allowed = self._writable(connection)
            if allowed:
                connection.execute(
                    "DELETE FROM context_documents WHERE org_id=? AND project_id=?",
                    (org_id, project_id),
                )
                connection.execute(
                    "DELETE FROM context_index_cursors WHERE project_id=?", (project_id,)
                )
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        return allowed and self.run_pass(connection, org_id, project_id)

    # -- searching ---------------------------------------------------------------------------
    @staticmethod
    def _access(source: Source, actor: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
        """The condition that keeps the rows the caller may read."""
        if actor["role"] == "human" or source.access == "project":
            return "", {}
        if source.access == "principal":
            return " AND s.access_ref=:reader", {"reader": actor["id"]}
        clause, args = own_clause(actor, "s.access_ref")
        assert set(args) == {actor["id"]}  # every placeholder is the reader
        return clause.replace("?", ":reader"), {"reader": actor["id"]}

    def _current(self, connection, actor, project_id, name, source, source_ids) -> Iterator[dict]:
        """The rows themselves, read under the caller's access. Nothing else is ever returned."""
        clause, reader = self._access(source, actor)
        scope = self._scope(actor["org_id"], project_id, name, **reader)
        rows = connection.execute(
            f"SELECT s.* FROM ({source.sql}) s WHERE s.source_id IN "
            f"(SELECT value FROM json_each(:ids)){clause}",
            {**scope, "ids": json.dumps(sorted(source_ids))},
        )
        for row in rows:
            yield {
                **{column: row[column] for column in _COLUMNS},
                "source_kind": name,
                "doc_id": doc_id(actor["org_id"], project_id, name, row["source_id"]),
            }

    @staticmethod
    def _like(alias: str, terms: list[str]) -> tuple[str, dict[str, str]]:
        """Every term somewhere in the document. A term is letters and digits, so it holds no
        ``LIKE`` wildcard."""
        text = (
            f"context_words({alias}.title, {alias}.tags_json, {alias}.subject_refs_json, "
            f"{alias}.body)"
        )
        binds = {f"term{n}": f"%{term}%" for n, term in enumerate(terms)}
        return "".join(f" AND {text} LIKE :{bind}" for bind in binds), binds

    def _from_index(self, connection, org_id, project_id, terms) -> list[str]:
        def work(db):
            self._sync(db, connection, org_id, project_id)
            return [
                row[0]
                for row in db.execute(
                    "SELECT d.doc_id FROM words JOIN documents d ON d.id=words.rowid "
                    "WHERE words MATCH ? AND d.project_id=? ORDER BY bm25(words), d.doc_id "
                    f"LIMIT {MAX_CANDIDATES + 1}",
                    (match_expression(terms), project_id),
                )
            ]

        return self._use(work)

    def search(
        self,
        connection: sqlite3.Connection,
        actor: Mapping[str, Any],
        project_id: str,
        query: str = "",
        filters: Filters | None = None,
        *,
        actions: Iterable[str] = (),
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """The caller must already have checked that ``actor`` may read ``project_id``. ``actions``
        are an agent's enrolled actions; a source that needs another one is named in ``withheld``.
        """
        filters = filters or Filters()
        if len(query) > MAX_QUERY_CHARS:
            raise StoreError(f"Invalid request: q has at most {MAX_QUERY_CHARS} characters.")
        if filters.source_kind not in (None, *SOURCES):
            raise StoreError("Invalid request: unknown source_kind.")
        since = _moment(filters.since, "since")
        until = _moment(filters.until, "until", end=True)
        org_id, terms = actor["org_id"], _terms(query)
        actions = frozenset(actions)
        asked = {
            name: source
            for name, source in self._available(connection).items()
            if filters.source_kind in (None, name)
        }
        withheld = [
            {"source_kind": name, "required_scope": source.scope}
            for name, source in asked.items()
            if actor["role"] != "human" and source.scope and source.scope not in actions
        ]
        for item in withheld:
            del asked[item["source_kind"]]

        # Candidates: the index, or the copy without it, and the rows written since the last pass.
        connection.create_function("context_words", 4, _sql_words, deterministic=True)
        found: dict[str, set[str]] = {name: set() for name in asked}
        truncated = False
        blank = not query.strip()
        mode, listed = MODE_BROWSE, None
        if not blank:
            mode = MODE_FTS5 if self.allow_fts5 else MODE_LIKE
        if terms:
            try:
                listed = self._from_index(connection, org_id, project_id, terms)
            except IndexUnavailable:
                mode = MODE_LIKE
        like, binds = self._like("c", terms)
        scope = {"org": org_id, "project": project_id, "names": json.dumps(list(asked))}
        copies = (
            "SELECT c.source_kind, c.source_id FROM context_documents c WHERE c.org_id=:org "
            "AND c.project_id=:project AND c.source_kind IN (SELECT value FROM json_each(:names))"
        )
        if listed is not None:
            truncated = len(listed) > MAX_CANDIDATES
            scope["ids"] = json.dumps(listed[:MAX_CANDIDATES])
            copies += " AND c.doc_id IN (SELECT value FROM json_each(:ids))"
        else:
            copies += f"{like} ORDER BY c.updated_at DESC, c.doc_id LIMIT {MAX_CANDIDATES + 1}"
            scope.update(binds)
        if terms or blank:
            rows = connection.execute(copies, scope).fetchall()
            truncated = truncated or len(rows) > MAX_CANDIDATES
            for name, source_id in rows[:MAX_CANDIDATES]:
                found[name].add(source_id)
            like, binds = self._like("s", terms)
            for name, source in asked.items():
                scope = self._scope(org_id, project_id, name)
                waiting = self._unindexed(source)
                if connection.execute(f"SELECT 1 {waiting} LIMIT 1", scope).fetchone() is None:
                    continue
                mode = MODE_TAIL if mode == MODE_FTS5 else mode
                rows = connection.execute(
                    f"SELECT s.source_id {waiting}{like} ORDER BY s.updated_at DESC, s.source_id "
                    f"LIMIT {MAX_CANDIDATES + 1}",
                    {**scope, **binds},
                ).fetchall()
                truncated = truncated or len(rows) > MAX_CANDIDATES
                found[name].update(row[0] for row in rows[:MAX_CANDIDATES])

        # The source rows decide what matches, what is visible and what is returned.
        named = {query.strip().casefold(), *query.casefold().split()}
        ranked = []
        for name, source_ids in found.items():
            for row in self._current(connection, actor, project_id, name, asked[name], source_ids):
                tags, subjects = json.loads(row["tags_json"]), json.loads(row["subject_refs_json"])
                changed = _parse_utc(row["updated_at"])
                if (
                    filters.kind not in (None, row["kind"])
                    or filters.status not in (None, row["status"])
                    or filters.agent not in (None, row["author_agent"])
                    or (filters.tag is not None and filters.tag not in tags)
                    or (filters.subject is not None and filters.subject not in subjects)
                    or (since is not None and changed < since)
                    or (until is not None and changed > until)
                ):
                    continue
                score = _relevance(row, terms)
                if score is None:
                    continue
                exact = any(str(subject).casefold() in named for subject in subjects)
                ranked.append((_rank(row, score, exact), row, tags, subjects))
        ranked.sort(key=lambda item: item[0])
        passes = dict(
            connection.execute(
                "SELECT source_kind, updated_at FROM context_index_cursors WHERE project_id=?",
                (project_id,),
            ).fetchall()
        )
        covered = [passes.get(name) for name in asked]
        return {
            "project_id": project_id,
            "query": query,
            "search_mode": mode,
            # Every searched source was copied up to this time; None until the first pass.
            "indexed_through": min(covered) if covered and all(covered) else None,
            "total": len(ranked),
            "truncated": truncated,
            "limit": limit,
            "offset": offset,
            "withheld": withheld,
            "hits": [
                {
                    "doc_id": row["doc_id"],
                    "source_kind": row["source_kind"],
                    "source_id": row["source_id"],
                    "kind": row["kind"],
                    "status": row["status"],
                    "title": row["title"],
                    "excerpt": _excerpt(row["body"], terms),
                    "tags": tags,
                    "subject_refs": subjects,
                    "author_agent": row["author_agent"],
                    "run_id": row["run_id"],
                    "pinned": bool(row["pinned"]),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "untrusted_data": True,
                }
                for _, row, tags, subjects in ranked[offset : offset + limit]
            ],
            "untrusted_data": True,
        }


# -- the background pass --------------------------------------------------------------------------
def index_all(database_path: Path, index: ContextIndex) -> None:
    """One pass over every project."""
    with _connected(database_path) as connection:
        projects = connection.execute("SELECT org_id, id FROM projects ORDER BY id").fetchall()
        for org_id, project_id in projects:
            if not index.run_pass(connection, org_id, project_id):
                return


class PassHandle:
    def __init__(self, thread: threading.Thread | None, stop: threading.Event) -> None:
        self._thread, self._stop = thread, stop

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)


def start_background(
    database_path: Path, index: ContextIndex, interval_seconds: float = PASS_SECONDS
) -> PassHandle:
    """A daemon pass at start, then every ``interval_seconds``; a failed one is tried again."""
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            try:
                index_all(database_path, index)
            except Exception as error:  # noqa: BLE001 - keep the service up; log no content
                _LOG.warning("context index pass failed: %s", type(error).__name__)
            stop.wait(interval_seconds)

    thread = threading.Thread(target=loop, name="context-index", daemon=True)
    thread.start()
    return PassHandle(thread, stop)


__all__ = [
    "INDEX_NAME",
    "SOURCES",
    "ContextIndex",
    "Filters",
    "SourceKind",
    "doc_id",
    "index_all",
    "match_expression",
    "start_background",
]
