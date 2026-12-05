"""Content-keyed persistent SQLite plan cache (spec 1.3 #7, #12)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone


DEFAULT_MAX_CACHE_ENTRIES = 500


class PlanCache:
    """Thread-safe SQLite plan cache keyed by plan_id / (repo, sha, manifest_hash, planner_version)."""

    def __init__(self, db_path: str, *, max_entries: int = DEFAULT_MAX_CACHE_ENTRIES):
        self.db_path = db_path
        self.max_entries = max(1, int(max_entries))
        if db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, timeout=10.0, check_same_thread=False)
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout = 10000")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS plans (
                    plan_id TEXT NOT NULL,
                    repo_id TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    manifest_hash TEXT NOT NULL,
                    planner_version TEXT NOT NULL,
                    teaching_mode TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    PRIMARY KEY (plan_id, teaching_mode)
                )
                """
            )
            # Migrate older single-PK schema (plan_id TEXT PRIMARY KEY) so multiple
            # teaching_mode / language variants can be cached for the same plan_id.
            cols = self._conn.execute("PRAGMA table_info(plans)").fetchall()
            pk_cols = [c[1] for c in cols if c[5] > 0]
            if pk_cols == ["plan_id"]:
                self._conn.execute(
                    """
                    CREATE TABLE plans_v2 (
                        plan_id TEXT NOT NULL,
                        repo_id TEXT NOT NULL,
                        head_sha TEXT NOT NULL,
                        manifest_hash TEXT NOT NULL,
                        planner_version TEXT NOT NULL,
                        teaching_mode TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        plan_json TEXT NOT NULL,
                        PRIMARY KEY (plan_id, teaching_mode)
                    )
                    """
                )
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO plans_v2
                    (plan_id, repo_id, head_sha, manifest_hash, planner_version, teaching_mode, created_at, plan_json)
                    SELECT plan_id, repo_id, head_sha, manifest_hash, planner_version, teaching_mode, created_at, plan_json
                    FROM plans
                    """
                )
                self._conn.execute("DROP TABLE plans")
                self._conn.execute("ALTER TABLE plans_v2 RENAME TO plans")
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_plans_lookup
                ON plans (repo_id, head_sha, manifest_hash, planner_version, teaching_mode)
                """
            )
            self._conn.commit()

    def get_by_key(
        self,
        repo_id: str,
        head_sha: str,
        manifest_hash: str,
        planner_version: str,
        teaching_mode: str = "deterministic",
    ) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT plan_json FROM plans
                WHERE repo_id = ? AND head_sha = ? AND manifest_hash = ?
                  AND planner_version = ? AND teaching_mode = ?
                """,
                (repo_id, head_sha, manifest_hash, planner_version, teaching_mode),
            ).fetchone()
        if not row:
            return None
        return json.loads(row[0])

    def get_by_id(self, plan_id: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT plan_json FROM plans WHERE plan_id = ? ORDER BY created_at DESC LIMIT 1",
                (plan_id,),
            ).fetchone()
        if not row:
            return None
        return json.loads(row[0])

    def get_by_id_and_mode(self, plan_id: str, teaching_mode: str) -> tuple[dict, str] | None:
        """Return ``(plan, repo_id)`` for a specific ``(plan_id, teaching_mode)`` entry."""
        with self._lock:
            row = self._conn.execute(
                "SELECT plan_json, repo_id FROM plans WHERE plan_id = ? AND teaching_mode = ? LIMIT 1",
                (plan_id, teaching_mode),
            ).fetchone()
        if not row:
            return None
        return json.loads(row[0]), str(row[1])

    def put(
        self,
        plan: dict,
        repo_id: str,
        teaching_mode: str = "deterministic",
    ) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = json.dumps(plan, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO plans
                (plan_id, repo_id, head_sha, manifest_hash, planner_version, teaching_mode, created_at, plan_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan["plan_id"],
                    repo_id,
                    plan["repo"]["head_sha"],
                    plan["manifest_hash"],
                    plan["planner_version"],
                    teaching_mode,
                    now,
                    payload,
                ),
            )
            # Evict oldest entries beyond max_entries so the SQLite cache never grows unboundedly on SSD.
            self._conn.execute(
                """
                DELETE FROM plans
                WHERE rowid NOT IN (
                    SELECT rowid FROM plans ORDER BY created_at DESC, rowid DESC LIMIT ?
                )
                """,
                (self.max_entries,),
            )
            self._conn.commit()

    def delete_plan(self, plan_id: str) -> int:
        if not plan_id:
            return 0
        with self._lock:
            cur = self._conn.execute("DELETE FROM plans WHERE plan_id = ?", (plan_id,))
            self._conn.commit()
            return int(cur.rowcount or 0)

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM plans").fetchone()
        return int(row[0]) if row else 0

    def close(self) -> None:
        with self._lock:
            self._conn.close()
