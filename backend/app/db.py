from __future__ import annotations
import sqlite3
from contextlib import contextmanager
from app.config import DB_PATH


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_columns(conn: sqlite3.Connection, table: str, additions: list[tuple[str, str]]) -> None:
    """Idempotent SQLite ADD COLUMN for databases created before the fork contract."""
    have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, ddl in additions:
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def migrate_schema(conn: sqlite3.Connection) -> None:
    # 同会话失败重试分叉：站规新增 retry_policy（只允许两种听法）。
    _ensure_columns(
        conn,
        "join_rules",
        [("retry_policy", "TEXT NOT NULL DEFAULT '同会话重试'")],
    )
    # 重试回执必须挂原步号与尝试序号：同一 canonical 步号可有多条 attempt 行。
    _ensure_columns(
        conn,
        "handshake_steps",
        [
            ("attempt", "INTEGER NOT NULL DEFAULT 1"),
            ("retry_of_step", "INTEGER"),
        ],
    )


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS devices (
          id INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          serial TEXT NOT NULL UNIQUE,
          join_state TEXT NOT NULL DEFAULT '待入网',
          note TEXT
        );
        CREATE TABLE IF NOT EXISTS join_sessions (
          id INTEGER PRIMARY KEY,
          device_id INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT '开闸中',
          window_sec INTEGER NOT NULL DEFAULT 120,
          opened_at TEXT NOT NULL,
          closed_at TEXT,
          detail TEXT,
          FOREIGN KEY(device_id) REFERENCES devices(id)
        );
        CREATE TABLE IF NOT EXISTS credentials (
          id INTEGER PRIMARY KEY,
          device_id INTEGER NOT NULL,
          session_id INTEGER,
          ssid TEXT NOT NULL,
          token_ver INTEGER NOT NULL DEFAULT 1,
          status TEXT NOT NULL DEFAULT '有效',
          issued_at TEXT NOT NULL,
          revoked_at TEXT,
          FOREIGN KEY(device_id) REFERENCES devices(id),
          FOREIGN KEY(session_id) REFERENCES join_sessions(id)
        );
        CREATE TABLE IF NOT EXISTS handshake_steps (
          id INTEGER PRIMARY KEY,
          session_id INTEGER NOT NULL,
          step_no INTEGER NOT NULL,
          result TEXT NOT NULL,
          at TEXT NOT NULL,
          detail TEXT,
          attempt INTEGER NOT NULL DEFAULT 1,
          retry_of_step INTEGER,
          FOREIGN KEY(session_id) REFERENCES join_sessions(id)
        );
        CREATE TABLE IF NOT EXISTS rollback_marks (
          id INTEGER PRIMARY KEY,
          session_id INTEGER NOT NULL,
          kind TEXT NOT NULL,
          at TEXT NOT NULL,
          note TEXT,
          FOREIGN KEY(session_id) REFERENCES join_sessions(id)
        );
        CREATE TABLE IF NOT EXISTS online_lamps (
          id INTEGER PRIMARY KEY,
          device_id INTEGER NOT NULL UNIQUE,
          lamp TEXT NOT NULL DEFAULT '熄',
          updated_at TEXT NOT NULL,
          FOREIGN KEY(device_id) REFERENCES devices(id)
        );
        CREATE TABLE IF NOT EXISTS rotate_jobs (
          id INTEGER PRIMARY KEY,
          device_id INTEGER NOT NULL,
          old_cred_id INTEGER,
          new_cred_id INTEGER,
          status TEXT NOT NULL DEFAULT '在途',
          at TEXT NOT NULL,
          detail TEXT,
          FOREIGN KEY(device_id) REFERENCES devices(id)
        );
        CREATE TABLE IF NOT EXISTS verify_proj (
          id INTEGER PRIMARY KEY,
          kind TEXT NOT NULL,
          ref_id INTEGER NOT NULL,
          projection TEXT NOT NULL,
          at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS join_rules (
          id INTEGER PRIMARY KEY CHECK (id = 1),
          window_sec INTEGER NOT NULL DEFAULT 120,
          contend TEXT NOT NULL DEFAULT '互斥拒开',
          rollback_default TEXT NOT NULL DEFAULT '收回凭证',
          rotate_policy TEXT NOT NULL DEFAULT '旧证即废',
          retry_policy TEXT NOT NULL DEFAULT '同会话重试'
        );
        """
    )
    migrate_schema(conn)
