"""SQLite persistence for the sandbox. One file, created on first use.

All agent effects (incidents, lot states, tickets, notices, transfer tasks, reports) and the
append-only audit trail live here, so every claimed effect can be verified by reading it back.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS control (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  scenario_id TEXT NOT NULL,
  profile_id TEXT,
  profile_version TEXT,
  profile_hash TEXT,
  planner TEXT NOT NULL,
  model TEXT,
  status TEXT NOT NULL,
  final_state TEXT,
  stop_reason TEXT,
  current_step TEXT,
  sim_time TEXT,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  model_calls INTEGER NOT NULL DEFAULT 0,
  tool_calls INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  cost_basis TEXT,
  seed INTEGER,
  config_json TEXT
);
CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,
  sim_time TEXT,
  payload_json TEXT NOT NULL,
  received_at TEXT NOT NULL,
  PRIMARY KEY (run_id, event_id)
);
CREATE TABLE IF NOT EXISTS readings (
  run_id TEXT NOT NULL,
  reading_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  unit_id TEXT NOT NULL,
  sensor_id TEXT,
  source_row INTEGER,
  raw_json TEXT NOT NULL,
  ts TEXT,
  value_c REAL,
  quality TEXT NOT NULL,
  issues_json TEXT NOT NULL,
  PRIMARY KEY (run_id, reading_id)
);
CREATE TABLE IF NOT EXISTS units (
  run_id TEXT NOT NULL,
  unit_id TEXT NOT NULL,
  label TEXT NOT NULL,
  role TEXT NOT NULL,
  circuit_id TEXT,
  capacity_doses INTEGER,
  PRIMARY KEY (run_id, unit_id)
);
CREATE TABLE IF NOT EXISTS lots (
  run_id TEXT NOT NULL,
  lot_id TEXT NOT NULL,
  unit_id TEXT NOT NULL,
  product TEXT NOT NULL,
  expiry TEXT,
  doses INTEGER,
  supply_type TEXT,
  state TEXT NOT NULL,
  state_reason TEXT,
  state_incident_id TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (run_id, lot_id)
);
CREATE TABLE IF NOT EXISTS lot_history (
  run_id TEXT NOT NULL,
  lot_id TEXT NOT NULL,
  from_state TEXT NOT NULL,
  to_state TEXT NOT NULL,
  reason TEXT,
  actor TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS incidents (
  incident_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  unit_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  cause TEXT NOT NULL,
  confidence TEXT NOT NULL,
  summary TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  policy_ref TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  idempotency_key TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
  ticket_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  incident_id TEXT NOT NULL,
  category TEXT NOT NULL,
  priority TEXT NOT NULL,
  queue TEXT NOT NULL,
  summary TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  idempotency_key TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS notices (
  notice_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  incident_id TEXT NOT NULL,
  channel TEXT NOT NULL,
  recipient TEXT NOT NULL,
  template TEXT NOT NULL,
  body TEXT NOT NULL,
  delivery TEXT NOT NULL,
  created_at TEXT NOT NULL,
  idempotency_key TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS transfers (
  transfer_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  incident_id TEXT NOT NULL,
  lot_ids_json TEXT NOT NULL,
  from_unit TEXT NOT NULL,
  to_unit TEXT NOT NULL,
  status TEXT NOT NULL,
  eligibility_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  idempotency_key TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS flags (
  flag_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  source TEXT NOT NULL,
  detail_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  idempotency_key TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
  report_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  incident_id TEXT,
  version INTEGER NOT NULL,
  content_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  idempotency_key TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS operations (
  op_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  tool TEXT NOT NULL,
  idempotency_key TEXT,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  result_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT,
  at TEXT NOT NULL,
  sim_time TEXT,
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  step TEXT,
  data_json TEXT NOT NULL,
  prev_hash TEXT NOT NULL,
  hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_run ON audit(run_id, seq);
CREATE INDEX IF NOT EXISTS readings_run ON readings(run_id, unit_id);
"""


class Database:
    """Thread-safe wrapper around a single SQLite connection."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self.lock = threading.RLock()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def query_one(self, sql: str, params: tuple = ()) -> dict | None:
        with self.lock:
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def transaction(self) -> "_Tx":
        return _Tx(self)

    def close(self) -> None:
        with self.lock:
            self._conn.close()


class _Tx:
    def __init__(self, db: Database) -> None:
        self.db = db

    def __enter__(self) -> sqlite3.Connection:
        self.db.lock.acquire()
        self.db._conn.execute("BEGIN IMMEDIATE")
        return self.db._conn

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is None:
                self.db._conn.execute("COMMIT")
            else:
                self.db._conn.execute("ROLLBACK")
        finally:
            self.db.lock.release()
