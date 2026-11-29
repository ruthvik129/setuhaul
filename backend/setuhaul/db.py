"""SQLite system of record.

The supplied snapshot (data/seed.db) is never modified. The service works on a copy
(data/setuhaul.db by default) with additive tables only (driver chats are rows in the supplied chat_messages
table and one conversation_state row per thread; see chat/store.py). Every connection runs WAL,
foreign keys on and a 5 s busy timeout; writers open their own transactions with
BEGIN IMMEDIATE (see engine.py), so the connection is in autocommit mode.
"""

from __future__ import annotations

import json
import re
import logging
import os
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SEED_DB = Path(os.environ.get("SETUHAUL_SEED_DB", DATA_DIR / "seed.db"))


def work_db_path() -> Path:
    return Path(os.environ.get("SETUHAUL_DB", DATA_DIR / "setuhaul.db"))


def sim_db_path() -> Path:
    return Path(os.environ.get("SETUHAUL_SIM_DB", DATA_DIR / "sim.db"))


MIGRATIONS = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
  key          TEXT PRIMARY KEY,
  result_json  TEXT NOT NULL,
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS offer_log (
  offer_id     TEXT PRIMARY KEY,
  thread_id    TEXT,
  shipment_id  TEXT NOT NULL REFERENCES shipments(shipment_id),
  options_json TEXT NOT NULL,
  constraints_json TEXT NOT NULL,
  as_of        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_state (
  thread_id    TEXT PRIMARY KEY REFERENCES chat_threads(thread_id),
  driver_id    TEXT NOT NULL REFERENCES drivers(driver_id),
  stage        TEXT NOT NULL,
  shipment_id  TEXT,
  data_json    TEXT NOT NULL,
  sweep_json   TEXT NOT NULL DEFAULT '{}',
  pending_json TEXT,
  updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_conversation_state_stage ON conversation_state(stage);
CREATE INDEX IF NOT EXISTS ix_conversation_state_load ON conversation_state(driver_id, shipment_id);

CREATE TABLE IF NOT EXISTS escalations (
  escalation_id TEXT PRIMARY KEY,
  shipment_id   TEXT REFERENCES shipments(shipment_id),
  driver_id     TEXT REFERENCES drivers(driver_id),
  thread_id     TEXT,
  reason_code   TEXT NOT NULL,
  handoff_json  TEXT NOT NULL,
  status        TEXT NOT NULL CHECK (status IN ('OPEN','RESOLVED')),
  created_at    TEXT NOT NULL,
  resolved_at   TEXT
);

CREATE TABLE IF NOT EXISTS coordinator_cards (
  card_id        TEXT PRIMARY KEY,
  slip_no        TEXT NOT NULL UNIQUE,
  kind           TEXT NOT NULL CHECK (kind IN ('NO_FEASIBLE_SLOT','APPROVAL_REQUIRED',
                                               'BOOKING_INVALIDATED','AGENT_FAILURE','SAFETY','DRIVER_REQUEST',
                                               'STALLED_REQUEST','REPLAN_PROPOSAL')),
  priority_code  TEXT NOT NULL,
  facility_id    TEXT NOT NULL,
  shipment_id    TEXT REFERENCES shipments(shipment_id),
  appointment_id TEXT,
  escalation_id  TEXT,
  title          TEXT NOT NULL,
  payload_json   TEXT NOT NULL,
  status         TEXT NOT NULL CHECK (status IN ('OPEN','RESOLVED')),
  resolution     TEXT,
  created_at     TEXT NOT NULL,
  resolved_at    TEXT,
  reminded_at    TEXT
);
CREATE INDEX IF NOT EXISTS ix_cards_status ON coordinator_cards(status, facility_id);

CREATE TABLE IF NOT EXISTS staff_accounts (
  staff_id    TEXT PRIMARY KEY,
  phone       TEXT NOT NULL UNIQUE,
  name        TEXT NOT NULL,
  role        TEXT NOT NULL CHECK (role IN ('coordinator')),
  facility_id TEXT NOT NULL REFERENCES facilities(facility_id)
);

CREATE TABLE IF NOT EXISTS auth_sessions (
  token_hash  TEXT PRIMARY KEY,
  role        TEXT NOT NULL CHECK (role IN ('driver','coordinator')),
  subject_id  TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS otp_challenges (
  phone       TEXT PRIMARY KEY,
  code_hash   TEXT NOT NULL,
  attempts    INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL,
  expires_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_log (
  event_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           TEXT NOT NULL,
  kind         TEXT NOT NULL,
  facility_id  TEXT,
  sim          INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_traces (
  trace_id    INTEGER PRIMARY KEY AUTOINCREMENT,
  thread_id   TEXT NOT NULL,
  ts          TEXT NOT NULL,
  step        TEXT NOT NULL,
  detail_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_agent_traces_thread ON agent_traces(thread_id, trace_id);
"""

STAFF_SEED = [
    ("COORD-JAI-1", "9000020001", "Jaipur DC coordinator", "coordinator", "FAC-JAI-01"),
    ("COORD-GGN-1", "9000020002", "Gurugram coordinator", "coordinator", "FAC-GGN-01"),
]


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path or work_db_path()), timeout=5.0, isolation_level=None,
                           check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def connection(path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def txn(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, ROLLBACK on any failure. Joins an already open transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


CARD_KINDS = ("NO_FEASIBLE_SLOT", "APPROVAL_REQUIRED", "BOOKING_INVALIDATED", "AGENT_FAILURE",
              "SAFETY", "DRIVER_REQUEST", "STALLED_REQUEST", "REPLAN_PROPOSAL")


def _rebuild_cards_table(conn: sqlite3.Connection) -> None:
    """CREATE TABLE IF NOT EXISTS never alters a table, so a database made before a card kind existed keeps the
    old CHECK list. Rebuild it once (create new, copy, drop, rename, re-index) in one transaction whenever the
    stored CHECK lists a kind that is missing from CARD_KINDS or one that CARD_KINDS no longer has."""
    r = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='coordinator_cards'").fetchone()
    if r is None:
        return
    m = re.search(r"kind\s+TEXT[^,]*CHECK\s*\(\s*kind\s+IN\s*\(([^)]*)\)", r[0] or "")
    if m and set(re.findall(r"'([A-Z_]+)'", m.group(1))) == set(CARD_KINDS):
        return
    new_sql = MIGRATIONS[MIGRATIONS.index("CREATE TABLE IF NOT EXISTS coordinator_cards"):]
    new_sql = new_sql[:new_sql.index(");") + 2].replace("coordinator_cards", "coordinator_cards_new", 1)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(new_sql)
        conn.execute("INSERT INTO coordinator_cards_new SELECT card_id, slip_no, kind, priority_code, facility_id, "
                     "shipment_id, appointment_id, escalation_id, title, payload_json, status, resolution, "
                     "created_at, resolved_at, reminded_at FROM coordinator_cards")
        conn.execute("DROP TABLE coordinator_cards")
        conn.execute("ALTER TABLE coordinator_cards_new RENAME TO coordinator_cards")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_cards_status ON coordinator_cards(status, facility_id)")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(MIGRATIONS)
    # The earlier conversations / agent_message_meta tables are replaced by conversation_state + chat_messages.
    # Both were children of supplied tables; those stay untouched.
    conn.executescript("DROP TABLE IF EXISTS agent_message_meta; DROP TABLE IF EXISTS conversations;")
    if "chat_message_id" not in {r[1] for r in conn.execute("PRAGMA table_info(offer_log)")}:
        conn.execute("ALTER TABLE offer_log ADD COLUMN chat_message_id TEXT REFERENCES chat_messages(chat_message_id)")
    # CRITICAL_SWAP (retired 2026-11-28) cards had no escalation rows; drop them before the CHECK is rebuilt.
    conn.execute("DELETE FROM coordinator_cards WHERE kind='CRITICAL_SWAP'")
    _rebuild_cards_table(conn)
    if "csrf_hash" not in {r[1] for r in conn.execute("PRAGMA table_info(auth_sessions)")}:
        conn.execute("ALTER TABLE auth_sessions ADD COLUMN csrf_hash TEXT")
    conn.executemany(
        "INSERT OR IGNORE INTO staff_accounts(staff_id, phone, name, role, facility_id) VALUES (?,?,?,?,?)",
        STAFF_SEED,
    )


def copy_db(src: Path | str, dst: Path | str) -> None:
    """Consistent copy using SQLite's online backup (safe while src is in use)."""
    dst = Path(dst)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(dst) + suffix)
        if p.exists():
            p.unlink()
    with sqlite3.connect(str(src)) as s, sqlite3.connect(str(dst)) as d:
        s.backup(d)


def fresh_from_seed(dst: Path | str) -> None:
    if not SEED_DB.exists():
        raise FileNotFoundError(f"seed database missing: {SEED_DB}")
    shutil.copyfile(SEED_DB, dst)
    for suffix in ("-wal", "-shm"):
        p = Path(str(dst) + suffix)
        if p.exists():
            p.unlink()
    with connection(dst) as conn:
        migrate(conn)


def rows(conn: sqlite3.Connection, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def row(conn: sqlite3.Connection, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)
