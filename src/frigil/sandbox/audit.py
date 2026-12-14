"""Append-only, hash-chained audit trail.

Each entry stores the SHA-256 of (previous hash + canonical entry). `verify_chain` recomputes
the chain so any edit, deletion or reordering of rows is detectable.

A chain checked only against itself cannot see two attacks: deleting the newest rows, or rewriting rows and
recomputing every hash after them. So after each committed entry the head (sequence number and hash) is also
appended to an anchor file outside the database, and `verify_chain` checks every anchored head is still in the
chain with the same hash. If FRIGIL_AUDIT_ANCHOR_KEY is set, each anchor carries an HMAC-SHA256 under that key,
so the anchor file cannot be rewritten to match without the key either. Entries written after the newest
anchor are covered once the next anchor is written.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from pathlib import Path
from datetime import datetime, timezone
from typing import Any

from frigil.sandbox.db import Database
from frigil.security import canonical_json, redact_obj

GENESIS = "0" * 64


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _entry_hash(prev_hash: str, entry: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + canonical_json(entry)).encode("utf-8")).hexdigest()


def default_anchor_path(db: Database) -> Path:
    return db.path.with_name(db.path.stem + ".audit-anchors.jsonl")


class AuditLog:
    def __init__(self, db: Database, anchor_path: Path | None = None, anchor_key: str | None = None) -> None:
        self.db = db
        self.anchor_path = anchor_path or default_anchor_path(db)
        key = anchor_key if anchor_key is not None else os.environ.get("FRIGIL_AUDIT_ANCHOR_KEY", "")
        self._key = key.encode("utf-8") if key else None
        self._anchor_lock = threading.Lock()

    def _mac(self, seq: int, digest: str) -> str | None:
        if not self._key:
            return None
        return hmac.new(self._key, f"{seq}:{digest}".encode("utf-8"), hashlib.sha256).hexdigest()

    def anchor(self) -> dict[str, Any] | None:
        """Record the committed head of the chain outside the database."""
        row = self.db.query_one("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1")
        if not row:
            return None
        rec = {"seq": row["seq"], "hash": row["hash"], "at": utc_now()}
        mac = self._mac(row["seq"], row["hash"])
        if mac:
            rec["hmac"] = mac
        with self._anchor_lock:
            self.anchor_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.anchor_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        return rec

    def _anchors(self) -> tuple[list[dict[str, Any]], list[str]]:
        if not self.anchor_path.exists():
            return [], []
        out, problems = [], []
        for i, line in enumerate(self.anchor_path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                rec["seq"], rec["hash"] = int(rec["seq"]), str(rec["hash"])
            except (ValueError, KeyError, TypeError):
                problems.append(f"anchor line {i} is not a valid anchor")
                continue
            if self._key and not hmac.compare_digest(rec.get("hmac") or "", self._mac(rec["seq"], rec["hash"]) or ""):
                problems.append(f"anchor line {i} fails its HMAC check")
                continue
            out.append(rec)
        return out, problems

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
            return _write(conn)  # the caller's transaction commits later; the next anchor will cover this entry
        with self.db.transaction() as c:
            written = _write(c)
        self.anchor()
        return written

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
        anchors, problems = self._anchors()
        by_seq = {r["seq"]: r["hash"] for r in rows}
        for a in anchors:
            if a["seq"] not in by_seq:
                problems.append(f"anchored entry {a['seq']} is missing from the chain (rows deleted?)")
            elif by_seq[a["seq"]] != a["hash"]:
                problems.append(f"entry {a['seq']} no longer matches its anchored hash (chain rewritten?)")
        result = {"ok": not problems, "entries": len(rows), "head": prev,
                  "anchors_checked": len(anchors), "anchor_file": self.anchor_path.name,
                  "anchor_hmac": bool(self._key)}
        if problems:
            result["anchor_problems"] = problems[:10]
        return result
