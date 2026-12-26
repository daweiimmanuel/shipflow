"""Database connections: one that can change the ERP, one for agents that cannot."""

import sqlite3
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")

_AGENT_READS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_TRANSACTION,
}


def _agent_authorizer(action, arg1, arg2, db_name, trigger):
    if action in _AGENT_READS or (action == sqlite3.SQLITE_INSERT and arg1 == "proposals"):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def connect(path: Path) -> sqlite3.Connection:
    """Full access. Only the approval code, seeding and the runner use this."""
    # FastAPI may open and use a connection on different worker threads.
    conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def connect_agent(path: Path) -> sqlite3.Connection:
    """Read everything, append proposals, nothing else. SQLite enforces it."""
    conn = connect(path)
    conn.set_authorizer(_agent_authorizer)
    return conn


def create(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    conn = connect(path)
    conn.executescript(SCHEMA.read_text())
    conn.close()
