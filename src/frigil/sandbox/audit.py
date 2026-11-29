"""Append-only, hash-chained audit trail.

Each entry stores the SHA-256 of (previous hash + canonical entry). `verify_chain` recomputes
the chain so any edit, deletion or reordering of rows is detectable.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from frigil.sandbox.db import Database
from frigil.security import canonical_json, redact_obj

GENESIS = "0" * 64


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _entry_hash(prev_hash: str, entry: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + canonical_json(entry)).encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, db: Database) -> None:
        self.db = db

    def append(
        self,
        *,
        run_id: str | None,
        actor: str,
        kind: str,
        data: dict[str, Any],
        step: str | None = None,
        sim_time: str | None = None,
        conn=None,
    ) -> dict[str, Any]:
        """Append one entry. Pass `conn` to write inside an existing transaction."""
        data = redact_obj(data)
        at = utc_now()

        def _write(c) -> dict[str, Any]:
            last = c.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash = last[0] if last else GENESIS
            entry = {
                "run_id": run_id,
                "at": at,
                "sim_time": sim_time,
                "actor": actor,
                "kind": kind,
                "step": step,
                "data": data,
            }
            digest = _entry_hash(prev_hash, entry)
            cur = c.execute(
                "INSERT INTO audit (run_id, at, sim_time, actor, kind, step, data_json, prev_hash, hash)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, at, sim_time, actor, kind, step, canonical_json(data), prev_hash, digest),
            )
            return {"seq": cur.lastrowid, **entry, "hash": digest}

        if conn is not None:
            return _write(conn)
        with self.db.transaction() as c:
            return _write(c)

    def entries(self, run_id: str, since_seq: int = 0) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM audit WHERE run_id=? AND seq>? ORDER BY seq", (run_id, since_seq)
        )
        for r in rows:
            r["data"] = json.loads(r.pop("data_json"))
        return rows

    def verify_chain(self) -> dict[str, Any]:
        rows = self.db.query("SELECT * FROM audit ORDER BY seq")
        prev = GENESIS
        for r in rows:
            entry = {
                "run_id": r["run_id"],
                "at": r["at"],
                "sim_time": r["sim_time"],
                "actor": r["actor"],
                "kind": r["kind"],
                "step": r["step"],
                "data": json.loads(r["data_json"]),
            }
            if r["prev_hash"] != prev or _entry_hash(prev, entry) != r["hash"]:
                return {"ok": False, "broken_at_seq": r["seq"], "entries": len(rows)}
            prev = r["hash"]
        return {"ok": True, "entries": len(rows), "head": prev}
