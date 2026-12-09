"""SQLite storage layer and schema initialization for Jarvis Core."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 2

CORE_TABLES: tuple[str, ...] = (
    "goals",
    "tasks",
    "memories",
    "events",
    "nudges",
    "runs",
    "approvals",
    "audit",
)

EMBEDDED_SCHEMA_SQL = """
-- Jarvis Core SQLite Schema (WAL mode recommended)
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS goals (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    priority INTEGER NOT NULL DEFAULT 3,
    due TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    goal_id TEXT,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempt INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (goal_id) REFERENCES goals(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('fact', 'episodic', 'lesson', 'preference')),
    text TEXT NOT NULL,
    text_hash TEXT,
    embedding BLOB,
    source TEXT NOT NULL DEFAULT 'core',
    importance REAL NOT NULL DEFAULT 0.5,
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nudges (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'spoken', 'dismissed')),
    dedupe_hash TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    goal_id TEXT,
    started TEXT NOT NULL,
    ended TEXT,
    turns INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT 'running',
    log_path TEXT,
    FOREIGN KEY (goal_id) REFERENCES goals(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    result TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_goal_id ON tasks(goal_id);
CREATE INDEX IF NOT EXISTS idx_memories_kind ON memories(kind);
CREATE INDEX IF NOT EXISTS idx_memories_text_hash ON memories(text_hash);
CREATE INDEX IF NOT EXISTS idx_events_seen_at ON events(seen_at);
CREATE INDEX IF NOT EXISTS idx_nudges_status ON nudges(status);
CREATE INDEX IF NOT EXISTS idx_nudges_dedupe_hash ON nudges(dedupe_hash);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
""".strip()


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(str(row["name"]) == column for row in rows)


def _add_column_if_missing(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    column_def: str,
) -> None:
    if not _column_exists(conn, table, column):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_def}")


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    """Idempotently add dedupe hashes and goal updated_at columns to v1 databases."""
    _add_column_if_missing(conn, "goals", "updated_at", "TEXT")
    _add_column_if_missing(conn, "memories", "text_hash", "TEXT")
    _add_column_if_missing(conn, "nudges", "dedupe_hash", "TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_text_hash ON memories(text_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_nudges_dedupe_hash ON nudges(dedupe_hash)")


MIGRATIONS: tuple[tuple[int, Callable[[sqlite3.Connection], None]], ...] = (
    (2, _migrate_to_v2),
)


class CoreDatabase:
    """Thread-safe SQLite wrapper using short-lived WAL connections."""

    def __init__(self, db_path: Path, *, schema_path: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.schema_path = Path(schema_path) if schema_path is not None else None

    def initialize(self) -> None:
        """Create database directory, enable WAL, apply schema, and run migrations."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        sql = (
            self.schema_path.read_text(encoding="utf-8")
            if self.schema_path is not None and self.schema_path.is_file()
            else EMBEDDED_SCHEMA_SQL
        )
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current_version == 0:
                existing_memories = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
                ).fetchone()
                if existing_memories is not None:
                    for _target_version, fn in MIGRATIONS:
                        fn(conn)
                conn.executescript(sql)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            else:
                for target_version, fn in MIGRATIONS:
                    if current_version < target_version:
                        fn(conn)
                        conn.execute(f"PRAGMA user_version = {target_version}")
                        current_version = target_version

    def user_version(self) -> int:
        """Return the current SQLite PRAGMA user_version."""
        with self.connect() as conn:
            row = conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row is not None else 0

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a configured SQLite connection, commit on clean exit, and close."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def table_names(self) -> list[str]:
        """Return user table names present in the database."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            ).fetchall()
        return [str(row["name"]) for row in rows]

    def table_counts(self) -> dict[str, int]:
        """Return row counts for every known core table."""
        counts: dict[str, int] = {}
        existing = set(self.table_names())
        with self.connect() as conn:
            for table in CORE_TABLES:
                if table in existing:
                    row = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
                    counts[table] = int(row["c"]) if row is not None else 0
        return counts

    def ping(self) -> bool:
        """Return True if the SQLite database responds to a trivial query."""
        with self.connect() as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
        return row is not None and int(row["ok"]) == 1

    def status_metrics(self) -> dict[str, object]:
        """Return aggregated run, nudge, and last_error metrics for /status."""
        with self.connect() as conn:
            runs_started = int(
                conn.execute("SELECT COUNT(*) AS c FROM runs").fetchone()["c"]
            )
            runs_finished = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM runs WHERE outcome = 'completed'"
                ).fetchone()["c"]
            )
            runs_failed = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM runs WHERE outcome NOT IN ('running', 'completed', 'awaiting_approval')"
                ).fetchone()["c"]
            )
            nudge_rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM nudges GROUP BY status"
            ).fetchall()
            nudge_counts = {"pending": 0, "spoken": 0, "dismissed": 0}
            for nr in nudge_rows:
                nudge_counts[str(nr["status"])] = int(nr["c"])
            nudge_counts["total"] = sum(nudge_counts.values())

            err_row = conn.execute(
                "SELECT ts, actor, action, result FROM audit "
                "WHERE result LIKE '%error%' OR result IN ('rate_limited', 'circuit_open', 'llm_unavailable') "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        last_error = (
            {
                "ts": str(err_row["ts"]),
                "actor": str(err_row["actor"]),
                "action": str(err_row["action"]),
                "result": str(err_row["result"]),
            }
            if err_row is not None
            else None
        )
        return {
            "runs_started": runs_started,
            "runs_finished": runs_finished,
            "runs_failed": runs_failed,
            "nudges": nudge_counts,
            "last_error": last_error,
        }
