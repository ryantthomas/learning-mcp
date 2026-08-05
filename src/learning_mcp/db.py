"""The learning record: normalized, graph-shaped, SQLite or Postgres.

The schema is deliberately graph-shaped. Prerequisites and concepts are their
own tables rather than JSON blobs on the element row, so projecting this into
Neo4j later is an export, not a rewrite:

    (Topic)-[:HAS_ELEMENT]->(Element)
    (Element)-[:PREREQ_OF]->(Element)
    (Element)-[:INSTANCE_OF]->(Concept)
    (Element)<-[:DRILLED]-(Drill)

`concepts` is global while `elements` are topic-scoped, and that split is the
point: "partitioning" learned under Kafka and met again under Kinesis are two
elements sharing one concept. Nothing reads that seam yet, but it is what makes
cross-topic credit possible later without a migration.

**Two backends, one interface.** SQLite is the default and needs no
configuration — that matters more than it sounds, because a tutor nobody can run
without provisioning a database is a tutor nobody runs. Set `LEARN_DB_URL` to a
`postgresql://` URL and the same schema and queries run against Postgres
instead, which is what a stateless deployment needs since its local disk is
discarded between requests.

The dialect differences are narrow and handled in one place (`_Dialect` below):
placeholder style, auto-increment syntax, case-insensitive comparison, upsert
syntax, and where the schema version is recorded. Every query elsewhere in this
file is written once, in SQLite style, and translated on the way out.

Nothing here imports mcp. This module is the storage layer for a pedagogy
library that happens to be served over MCP, not the other way round.
"""

from __future__ import annotations

import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from .config import db_path

PHASES = ("research", "decompose", "drill", "done")

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    research_md TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    topic_id   TEXT NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    phase      TEXT NOT NULL DEFAULT 'research',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Global, cross-topic. The same concept can back elements in several topics.
CREATE TABLE IF NOT EXISTS concepts (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);

CREATE TABLE IF NOT EXISTS elements (
    id          TEXT PRIMARY KEY,
    topic_id    TEXT NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    concept_id  INTEGER REFERENCES concepts(id),
    name        TEXT NOT NULL,
    explanation TEXT NOT NULL,
    position    INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (topic_id, name)
);

-- from PREREQ_OF to: `from` must be mastered before `to` may be drilled.
CREATE TABLE IF NOT EXISTS element_edges (
    from_element_id TEXT NOT NULL REFERENCES elements(id) ON DELETE CASCADE,
    to_element_id   TEXT NOT NULL REFERENCES elements(id) ON DELETE CASCADE,
    PRIMARY KEY (from_element_id, to_element_id)
);

CREATE TABLE IF NOT EXISTS mastery (
    element_id      TEXT PRIMARY KEY REFERENCES elements(id) ON DELETE CASCADE,
    ease            REAL NOT NULL DEFAULT 2.5,
    interval_days   REAL NOT NULL DEFAULT 0,
    due_at          TEXT,
    correct         INTEGER NOT NULL DEFAULT 0,
    lapses          INTEGER NOT NULL DEFAULT 0,
    last_correct_at TEXT,
    -- Set once a success lands 24h+ after a previous one. A historical fact,
    -- so it survives later lapses: you did once retain this overnight.
    spaced_success  INTEGER NOT NULL DEFAULT 0,
    mastered_at     TEXT,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drills (
    id         TEXT PRIMARY KEY,
    element_id TEXT NOT NULL REFERENCES elements(id) ON DELETE CASCADE,
    session_id TEXT REFERENCES sessions(id) ON DELETE SET NULL,
    kind       TEXT NOT NULL,
    question   TEXT,
    answer     TEXT,
    verdict    TEXT,
    notes      TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_elements_topic  ON elements(topic_id);
CREATE INDEX IF NOT EXISTS idx_mastery_due     ON mastery(due_at);
CREATE INDEX IF NOT EXISTS idx_drills_element  ON drills(element_id);
CREATE INDEX IF NOT EXISTS idx_sessions_topic  ON sessions(topic_id);
"""

SCHEMA_VERSION = 1


# --- dialect -----------------------------------------------------------------
#
# Queries in this file are written once, in SQLite style. Everything that
# differs between the two backends is listed here and applied on the way to the
# driver, so adding a query later needs no dialect awareness.


def database_url() -> str | None:
    """Postgres URL if configured, else None meaning "use the local SQLite file"."""
    return os.environ.get("LEARN_DB_URL") or None


def is_postgres() -> bool:
    url = database_url()
    return bool(url and url.startswith(("postgres://", "postgresql://")))


#: Substitutions applied to SCHEMA and to every query when targeting Postgres.
_POSTGRES_REWRITES = (
    # SQLite invents a rowid; Postgres needs an explicit identity column.
    ("INTEGER PRIMARY KEY AUTOINCREMENT", "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"),
    # Postgres has no per-column collation for this; citext would need an
    # extension, so case-insensitivity is enforced by a functional index and by
    # LOWER() at the comparison sites instead.
    (" COLLATE NOCASE", ""),
)

#: Appended for Postgres only — the case-insensitive uniqueness that
#: `COLLATE NOCASE` gave us for free on SQLite.
_POSTGRES_EXTRA_SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_topics_name_ci   ON topics   (LOWER(name));
CREATE UNIQUE INDEX IF NOT EXISTS idx_concepts_name_ci ON concepts (LOWER(name));
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
"""


def _translate(sql: str) -> str:
    """Rewrite a SQLite-dialect statement for the active backend."""
    if not is_postgres():
        return sql
    if "INSERT OR IGNORE" in sql:
        # Both uses are single-row inserts, so the clause goes on the end.
        sql = sql.replace("INSERT OR IGNORE", "INSERT") + " ON CONFLICT DO NOTHING"
    for old, new in _POSTGRES_REWRITES:
        sql = sql.replace(old, new)
    return sql.replace("?", "%s")


def nocase_eq(column: str) -> str:
    """A case-insensitive equality fragment for the active backend."""
    return f"LOWER({column}) = LOWER(?)" if is_postgres() else f"{column} = ? COLLATE NOCASE"


class _Connection:
    """Uniform wrapper so call sites never see which driver they're talking to.

    Both drivers already expose `execute()` and behave as committing context
    managers, so this only has to translate the SQL and normalize row access:
    `sqlite3.Row` and psycopg's dict rows both support `row["column"]`.
    """

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def execute(self, sql: str, params: Iterable[Any] = ()) -> Any:
        return self._raw.execute(_translate(sql), tuple(params))

    def __enter__(self) -> _Connection:
        self._raw.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._raw.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


def _migrate(conn: _Connection) -> None:
    """Apply forward migrations. Version 1 is the initial schema."""
    if is_postgres():
        row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        version = row["version"] if row else 0
    else:
        version = conn.execute("PRAGMA user_version").fetchone()[0]

    if version >= SCHEMA_VERSION:
        return

    # No migrations past the initial schema yet. Future versions append here
    # as `if version < N:` blocks so an existing database upgrades in place.
    if is_postgres():
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
    else:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def connect() -> _Connection:
    if is_postgres():
        conn = _Connection(_connect_postgres())
    else:
        raw = sqlite3.connect(db_path())
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        raw.executescript(SCHEMA)
        conn = _Connection(raw)
    _migrate(conn)
    return conn


def _connect_postgres() -> Any:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "LEARN_DB_URL points at Postgres but psycopg is not installed. "
            "Install the extra: pip install 'learning-mcp[postgres]'"
        ) from exc

    raw = psycopg.connect(database_url(), row_factory=dict_row, autocommit=False)
    with raw.cursor() as cur:
        for statement in _translate(SCHEMA + _POSTGRES_EXTRA_SCHEMA).split(";"):
            if statement.strip():
                cur.execute(statement)
    raw.commit()
    return raw


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "item"


def _new_id(text: str) -> str:
    return f"{slugify(text)[:40]}-{uuid.uuid4().hex[:8]}"


# --- topics and sessions ----------------------------------------------------


def start_session(topic_name: str) -> dict:
    """Begin (or rejoin) a topic. Returns the session and whether it is new.

    Re-learning a topic you already started resumes the existing one rather
    than forking a second history — mastery is per element, so a second
    session over the same elements would silently split the record.
    """
    with connect() as conn:
        now = _now()
        row = conn.execute(
            f"SELECT id FROM topics WHERE {nocase_eq('name')}", (topic_name,)
        ).fetchone()

        if row is None:
            topic_id = _new_id(topic_name)
            conn.execute(
                "INSERT INTO topics (id, name, created_at, updated_at) VALUES (?,?,?,?)",
                (topic_id, topic_name, now, now),
            )
            resumed = False
        else:
            topic_id = row["id"]
            resumed = True

        existing = conn.execute(
            "SELECT * FROM sessions WHERE topic_id = ? ORDER BY created_at DESC LIMIT 1",
            (topic_id,),
        ).fetchone()
        if existing is not None:
            return {**dict(existing), "topic_name": topic_name, "resumed": True}

        session_id = _new_id(f"{topic_name}-session")
        conn.execute(
            "INSERT INTO sessions (id, topic_id, phase, created_at, updated_at)"
            " VALUES (?,?,?,?,?)",
            (session_id, topic_id, "research", now, now),
        )
        return {
            "id": session_id,
            "topic_id": topic_id,
            "topic_name": topic_name,
            "phase": "research",
            "created_at": now,
            "updated_at": now,
            "resumed": resumed,
        }


def get_session(session_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT s.*, t.name AS topic_name FROM sessions s"
            " JOIN topics t ON t.id = s.topic_id WHERE s.id = ?",
            (session_id,),
        ).fetchone()
        return dict(row) if row else None


def set_phase(session_id: str, phase: str) -> None:
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {PHASES}, got {phase!r}")
    with connect() as conn:
        conn.execute(
            "UPDATE sessions SET phase = ?, updated_at = ? WHERE id = ?",
            (phase, _now(), session_id),
        )


def save_research(topic_id: str, research_md: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE topics SET research_md = ?, updated_at = ? WHERE id = ?",
            (research_md, _now(), topic_id),
        )


def get_topic(topic_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
        return dict(row) if row else None


# --- elements and the prerequisite graph ------------------------------------


def save_elements(topic_id: str, elements: list[dict]) -> list[dict]:
    """Persist the decomposition: elements, their concepts, and prereq edges.

    Each element is {name, explanation, prereqs: [name, ...]}. Prereqs name
    other elements in the same batch. A cycle is rejected outright — it would
    lock every element in the loop behind itself and the topic could never
    progress past an empty frontier.
    """
    if not elements:
        raise ValueError("decomposition needs at least one element")

    by_name = {e["name"]: e for e in elements}
    if len(by_name) != len(elements):
        raise ValueError("element names must be unique within a topic")

    for element in elements:
        for prereq in element.get("prereqs") or []:
            if prereq not in by_name:
                raise ValueError(
                    f"{element['name']!r} lists prereq {prereq!r}, which is not "
                    "one of the elements in this decomposition"
                )

    cycle = _find_cycle(by_name)
    if cycle:
        raise ValueError(f"prerequisite cycle: {' -> '.join(cycle)}")

    now = _now()
    ordered = _topological_order(by_name)
    ids: dict[str, str] = {}

    with connect() as conn:
        for position, name in enumerate(ordered):
            element = by_name[name]
            concept_id = _upsert_concept(conn, element.get("concept") or name)
            element_id = _new_id(name)
            ids[name] = element_id
            conn.execute(
                "INSERT INTO elements"
                " (id, topic_id, concept_id, name, explanation, position, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    element_id,
                    topic_id,
                    concept_id,
                    name,
                    element["explanation"],
                    position,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO mastery (element_id, updated_at) VALUES (?,?)",
                (element_id, now),
            )

        for name, element in by_name.items():
            for prereq in element.get("prereqs") or []:
                conn.execute(
                    "INSERT OR IGNORE INTO element_edges"
                    " (from_element_id, to_element_id) VALUES (?,?)",
                    (ids[prereq], ids[name]),
                )

    return get_elements(topic_id)


def _upsert_concept(conn: _Connection, name: str) -> int:
    conn.execute("INSERT OR IGNORE INTO concepts (name) VALUES (?)", (name,))
    row = conn.execute(
        f"SELECT id FROM concepts WHERE {nocase_eq('name')}", (name,)
    ).fetchone()
    return row["id"]


def _find_cycle(by_name: dict[str, dict]) -> list[str] | None:
    """Depth-first cycle detection over the prereq graph."""
    WHITE, GREY, BLACK = 0, 1, 2
    color = {name: WHITE for name in by_name}

    def visit(name: str, path: list[str]) -> list[str] | None:
        color[name] = GREY
        for prereq in by_name[name].get("prereqs") or []:
            if color[prereq] == GREY:
                return [*path, name, prereq]
            if color[prereq] == WHITE:
                found = visit(prereq, [*path, name])
                if found:
                    return found
        color[name] = BLACK
        return None

    for name in by_name:
        if color[name] == WHITE:
            found = visit(name, [])
            if found:
                return found
    return None


def _topological_order(by_name: dict[str, dict]) -> list[str]:
    """Prereqs before dependents, so `position` reads as a sensible curriculum."""
    ordered: list[str] = []
    seen: set[str] = set()

    def visit(name: str) -> None:
        if name in seen:
            return
        seen.add(name)
        for prereq in by_name[name].get("prereqs") or []:
            visit(prereq)
        ordered.append(name)

    for name in by_name:
        visit(name)
    return ordered


def get_elements(topic_id: str) -> list[dict]:
    """All elements for a topic, with mastery state and prereq names attached."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT e.*, c.name AS concept,"
            "       m.ease, m.interval_days, m.due_at, m.correct, m.lapses,"
            "       m.last_correct_at, m.spaced_success, m.mastered_at"
            " FROM elements e"
            " LEFT JOIN concepts c ON c.id = e.concept_id"
            " LEFT JOIN mastery  m ON m.element_id = e.id"
            " WHERE e.topic_id = ? ORDER BY e.position",
            (topic_id,),
        ).fetchall()

        elements = [dict(row) for row in rows]
        for element in elements:
            prereqs = conn.execute(
                "SELECT e.name FROM element_edges g"
                " JOIN elements e ON e.id = g.from_element_id"
                " WHERE g.to_element_id = ?",
                (element["id"],),
            ).fetchall()
            element["prereqs"] = [p["name"] for p in prereqs]
            element["mastered"] = element["mastered_at"] is not None
        return elements


def get_element(element_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT e.*, m.ease, m.interval_days, m.due_at, m.correct, m.lapses,"
            "       m.last_correct_at, m.spaced_success, m.mastered_at"
            " FROM elements e LEFT JOIN mastery m ON m.element_id = e.id"
            " WHERE e.id = ?",
            (element_id,),
        ).fetchone()
        if row is None:
            return None
        element = dict(row)
        element["mastered"] = element["mastered_at"] is not None
        return element


# --- mastery and drills -----------------------------------------------------


def update_mastery(element_id: str, state: dict) -> None:
    """Write back an SM-2 state computed by mastery.py."""
    with connect() as conn:
        conn.execute(
            "UPDATE mastery SET ease = ?, interval_days = ?, due_at = ?,"
            " correct = ?, lapses = ?, last_correct_at = ?, spaced_success = ?,"
            " mastered_at = ?, updated_at = ? WHERE element_id = ?",
            (
                state["ease"],
                state["interval_days"],
                state["due_at"],
                state["correct"],
                state["lapses"],
                state["last_correct_at"],
                int(state["spaced_success"]),
                state["mastered_at"],
                _now(),
                element_id,
            ),
        )


def open_drill(
    element_id: str,
    kind: str,
    question: str,
    session_id: str | None = None,
) -> str:
    """Record that a question was asked, before any answer exists.

    An open drill (verdict IS NULL) is what `grade_drill` requires in order to
    accept a verdict. Without it the model could grade an element it never
    actually asked about.
    """
    drill_id = _new_id(f"drill-{kind}")
    with connect() as conn:
        conn.execute(
            "INSERT INTO drills"
            " (id, element_id, session_id, kind, question, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (drill_id, element_id, session_id, kind, question, _now()),
        )
    return drill_id


def open_drill_for(element_id: str) -> dict | None:
    """The most recent asked-but-ungraded drill for an element, if any."""
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM drills WHERE element_id = ? AND verdict IS NULL"
            " ORDER BY created_at DESC LIMIT 1",
            (element_id,),
        ).fetchone()
        return dict(row) if row else None


def close_drill(
    drill_id: str,
    verdict: str,
    answer: str | None = None,
    notes: str | None = None,
) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE drills SET verdict = ?, answer = ?, notes = ? WHERE id = ?",
            (verdict, answer, notes, drill_id),
        )


def drill_history(element_id: str, limit: int = 20) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM drills WHERE element_id = ?"
            " ORDER BY created_at DESC LIMIT ?",
            (element_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]


# --- cross-session entry points ---------------------------------------------


def topics_with_due_elements(now: str | None = None) -> list[dict]:
    """Topics that have elements due for review, most overdue first.

    This is what makes the tool worth reopening: it answers "what is about to
    decay?" rather than "what did I do last?".
    """
    now = now or _now()
    with connect() as conn:
        rows = conn.execute(
            "SELECT t.id AS topic_id, t.name AS topic_name,"
            "       COUNT(*) AS due_count, MIN(m.due_at) AS earliest_due,"
            "       (SELECT id FROM sessions WHERE topic_id = t.id"
            "        ORDER BY created_at DESC LIMIT 1) AS session_id"
            " FROM mastery m"
            " JOIN elements e ON e.id = m.element_id"
            " JOIN topics   t ON t.id = e.topic_id"
            " WHERE m.due_at IS NOT NULL AND m.due_at <= ?"
            " GROUP BY t.id ORDER BY earliest_due",
            (now,),
        ).fetchall()
        return [dict(row) for row in rows]


def topic_progress(topic_id: str) -> dict:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total,"
            "       SUM(CASE WHEN m.mastered_at IS NOT NULL THEN 1 ELSE 0 END) AS mastered,"
            "       SUM(CASE WHEN m.correct > 0 AND m.mastered_at IS NULL THEN 1 ELSE 0 END)"
            "           AS in_progress"
            " FROM elements e LEFT JOIN mastery m ON m.element_id = e.id"
            " WHERE e.topic_id = ?",
            (topic_id,),
        ).fetchone()
        total = row["total"] or 0
        mastered = row["mastered"] or 0
        return {
            "total": total,
            "mastered": mastered,
            "in_progress": row["in_progress"] or 0,
            "untouched": total - mastered - (row["in_progress"] or 0),
            "complete": total > 0 and mastered == total,
        }


def stats() -> dict:
    with connect() as conn:
        def count(table: str) -> int:
            return conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]

        return {
            "topics": count("topics"),
            "elements": count("elements"),
            "concepts": count("concepts"),
            "drills": count("drills"),
        }
