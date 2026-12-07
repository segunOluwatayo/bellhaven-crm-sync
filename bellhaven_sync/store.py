"""SQLite state: runs, location snapshots and the proposal queue.

Idempotency lives here. Every proposal has a deterministic fingerprint built from
(kind, account, location, target values). On a re-run:
  * fingerprint already approved / applied / rejected  -> skipped, never re-proposed
  * fingerprint still pending                          -> evidence refreshed in place
  * pending proposal no longer produced by the matcher -> marked 'superseded'
    (the CRM or the website changed underneath it, so it is no longer valid)
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats TEXT
);
CREATE TABLE IF NOT EXISTS run_locations (
    run_id INTEGER NOT NULL,
    slug TEXT NOT NULL,
    data TEXT NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY (run_id, slug)
);
CREATE TABLE IF NOT EXISTS run_accounts (
    run_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY (run_id, account_id)
);
CREATE TABLE IF NOT EXISTS proposals (
    fingerprint TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    account_id TEXT,
    location_slug TEXT,
    title TEXT NOT NULL,
    summary TEXT,
    confidence TEXT,
    changes TEXT NOT NULL,
    before TEXT NOT NULL,
    create_fields TEXT NOT NULL,
    note_append TEXT,
    evidence TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending|applied|rejected|failed|superseded
    first_run_id INTEGER,
    last_run_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    reviewer_note TEXT,
    result TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    fingerprint TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
"""

DECIDED = ("applied", "rejected")
JSON_COLS = ("changes", "before", "create_fields", "evidence", "result")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # runs
    def start_run(self) -> int:
        with self.conn() as c:
            return c.execute("INSERT INTO runs (started_at) VALUES (?)", (now(),)).lastrowid

    def finish_run(self, run_id: int, stats: dict) -> None:
        with self.conn() as c:
            c.execute("UPDATE runs SET finished_at=?, stats=? WHERE id=?", (now(), json.dumps(stats), run_id))

    def save_run_snapshot(self, run_id: int, location_status: list[dict], locations: list[dict], account_status: list[dict]) -> None:
        loc_by_slug = {l["slug"]: l for l in locations}
        with self.conn() as c:
            for row in location_status:
                c.execute("INSERT OR REPLACE INTO run_locations VALUES (?,?,?,?)",
                          (run_id, row["slug"], json.dumps(loc_by_slug.get(row["slug"], {})), json.dumps(row)))
            for row in account_status:
                c.execute("INSERT OR REPLACE INTO run_accounts VALUES (?,?,?)",
                          (run_id, row["account_id"], json.dumps(row)))

    def latest_run(self) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        if not r:
            return None
        d = dict(r)
        d["stats"] = json.loads(d["stats"] or "{}")
        return d

    def run_locations(self, run_id: int) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM run_locations WHERE run_id=? ORDER BY slug", (run_id,)).fetchall()
        return [{**json.loads(r["status"]), "location": json.loads(r["data"])} for r in rows]

    def run_accounts(self, run_id: int) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM run_accounts WHERE run_id=?", (run_id,)).fetchall()
        return [json.loads(r["status"]) for r in rows]

    # proposals
    def upsert_proposals(self, run_id: int, proposals: list[dict]) -> dict[str, int]:
        counts = {"new": 0, "refreshed": 0, "skipped_already_decided": 0, "superseded": 0}
        ts = now()
        seen: set[str] = set()
        with self.conn() as c:
            for p in proposals:
                fp = p["fingerprint"]
                seen.add(fp)
                existing = c.execute("SELECT status FROM proposals WHERE fingerprint=?", (fp,)).fetchone()
                if existing and existing["status"] in DECIDED:
                    counts["skipped_already_decided"] += 1
                    continue
                values = (p["kind"], p["account_id"], p["location_slug"], p["title"], p["summary"],
                          p["confidence"], json.dumps(p["changes"]), json.dumps(p["before"]),
                          json.dumps(p["create"]), p["note_append"], json.dumps(p["evidence"]))
                if existing:
                    # pending / failed / superseded: refresh with the latest evidence and re-open
                    c.execute(
                        """UPDATE proposals SET kind=?, account_id=?, location_slug=?, title=?, summary=?, confidence=?,
                           changes=?, before=?, create_fields=?, note_append=?, evidence=?,
                           status=CASE WHEN status='failed' THEN 'failed' ELSE 'pending' END,
                           last_run_id=?, updated_at=? WHERE fingerprint=?""",
                        (*values, run_id, ts, fp))
                    counts["refreshed"] += 1
                else:
                    c.execute(
                        """INSERT INTO proposals (kind, account_id, location_slug, title, summary, confidence, changes,
                           before, create_fields, note_append, evidence, fingerprint, status, first_run_id,
                           last_run_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,?)""",
                        (*values, fp, run_id, run_id, ts, ts))
                    counts["new"] += 1
            stale = c.execute("SELECT fingerprint FROM proposals WHERE status='pending'").fetchall()
            for r in stale:
                if r["fingerprint"] not in seen:
                    c.execute("UPDATE proposals SET status='superseded', updated_at=? WHERE fingerprint=?", (ts, r["fingerprint"]))
                    counts["superseded"] += 1
        return counts

    def _row(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        for k in JSON_COLS:
            d[k] = json.loads(d[k]) if d.get(k) else ({} if k != "result" else None)
        return d

    def list_proposals(self, status: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM proposals", []
        if status:
            q += " WHERE status=?"
            args.append(status)
        q += " ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'failed' THEN 1 ELSE 2 END, kind, title"
        with self.conn() as c:
            return [self._row(r) for r in c.execute(q, args).fetchall()]

    def get_proposal(self, fp: str) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM proposals WHERE fingerprint=?", (fp,)).fetchone()
        return self._row(r) if r else None

    def set_status(self, fp: str, status: str, *, reviewer: str = "", reviewer_note: str = "",
                   result: Any = None, error: str = "") -> None:
        ts = now()
        with self.conn() as c:
            c.execute(
                """UPDATE proposals SET status=?, decided_at=COALESCE(?, decided_at), decided_by=COALESCE(NULLIF(?, ''), decided_by),
                   reviewer_note=COALESCE(NULLIF(?, ''), reviewer_note), result=COALESCE(?, result), error=?, updated_at=?
                   WHERE fingerprint=?""",
                (status, ts if status in ("applied", "rejected", "failed") else None, reviewer, reviewer_note,
                 json.dumps(result) if result is not None else None, error, ts, fp))
            c.execute("INSERT INTO audit_log (at, fingerprint, action, detail) VALUES (?,?,?,?)",
                      (ts, fp, status, json.dumps({"reviewer": reviewer, "note": reviewer_note, "error": error, "result": result})))

    def save_partial_result(self, fp: str, result: dict) -> None:
        """Persist intermediate state (e.g. the id of an account we just created) before the next API call."""
        with self.conn() as c:
            c.execute("UPDATE proposals SET result=?, updated_at=? WHERE fingerprint=?", (json.dumps(result), now(), fp))

    def counts(self) -> dict[str, int]:
        with self.conn() as c:
            return {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) n FROM proposals GROUP BY status")}

    def audit(self, limit: int = 200) -> list[dict]:
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))]
