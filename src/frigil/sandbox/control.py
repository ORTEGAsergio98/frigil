"""Global kill switch, persisted in SQLite so it survives restarts.

The agent has no tool that reads or changes this switch. Only the human-facing API can
engage or re-arm it. The executor checks it immediately before every model call and tool effect.
"""

from __future__ import annotations

import json

from frigil.sandbox.audit import AuditLog, utc_now
from frigil.sandbox.db import Database

_KEY = "kill_switch"


class KillSwitch:
    def __init__(self, db: Database, audit: AuditLog) -> None:
        self.db = db
        self.audit = audit

    def state(self) -> dict:
        row = self.db.query_one("SELECT value, updated_at FROM control WHERE key=?", (_KEY,))
        if not row:
            return {"engaged": False, "reason": None, "actor": None, "at": None}
        return json.loads(row["value"])

    def is_engaged(self, conn=None) -> bool:
        if conn is not None:
            row = conn.execute("SELECT value FROM control WHERE key=?", (_KEY,)).fetchone()
            return bool(row and json.loads(row[0]).get("engaged"))
        return bool(self.state().get("engaged"))

    def engage(self, reason: str, actor: str) -> dict:
        value = {"engaged": True, "reason": reason[:200], "actor": actor[:60], "at": utc_now()}
        with self.db.transaction() as c:
            c.execute(
                "INSERT INTO control(key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (_KEY, json.dumps(value), value["at"]),
            )
            self.audit.append(run_id=None, actor=actor, kind="kill_switch.engaged", data=value, conn=c)
        return value

    def rearm(self, actor: str) -> dict:
        value = {"engaged": False, "reason": None, "actor": actor[:60], "at": utc_now()}
        with self.db.transaction() as c:
            c.execute(
                "INSERT INTO control(key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (_KEY, json.dumps(value), value["at"]),
            )
            self.audit.append(run_id=None, actor=actor, kind="kill_switch.rearmed", data=value, conn=c)
        return value
