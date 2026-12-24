"""SQLite database layer for users, access approvals, hosted bots, env vars, and settings."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class Database:
    """Thread-safe SQLite wrapper using WAL mode and foreign keys."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    status TEXT NOT NULL DEFAULT 'new',
                    max_slots INTEGER NOT NULL DEFAULT 2,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    approved_by INTEGER,
                    approved_at TEXT,
                    ban_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS access_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    reason TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    admin_messages TEXT NOT NULL DEFAULT '[]',
                    reviewed_by INTEGER,
                    review_note TEXT,
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT,
                    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_access_requests_status
                    ON access_requests (status, created_at);

                CREATE TABLE IF NOT EXISTS bots (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    runtime TEXT NOT NULL,
                    entrypoint TEXT NOT NULL,
                    work_dir TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'stopped',
                    pid INTEGER,
                    pid_create_time REAL,
                    auto_restart INTEGER NOT NULL DEFAULT 1,
                    restart_count INTEGER NOT NULL DEFAULT 0,
                    last_exit_code INTEGER,
                    last_started_at TEXT,
                    last_stopped_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users (user_id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_bots_user_id ON bots (user_id);
                CREATE INDEX IF NOT EXISTS idx_bots_status ON bots (status);

                CREATE TABLE IF NOT EXISTS bot_env (
                    bot_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (bot_id, key),
                    FOREIGN KEY (bot_id) REFERENCES bots (id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_id INTEGER,
                    action TEXT NOT NULL,
                    target TEXT,
                    details TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_panels (
                    user_id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    view_name TEXT NOT NULL DEFAULT '',
                    view_ref TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )

    def seed_defaults(
        self,
        admin_ids: frozenset[int],
        *,
        default_slots: int,
        force_join_channel: str,
        force_join_invite_url: str,
        max_upload_mb: int,
        max_bot_ram_mb: int,
    ) -> None:
        defaults = {
            "force_join_channel": force_join_channel,
            "force_join_invite_url": force_join_invite_url,
            "default_slots": str(default_slots),
            "auto_approve": "0",
            "maintenance_mode": "0",
            "max_upload_mb": str(max_upload_mb),
            "max_bot_ram_mb": str(max_bot_ram_mb),
        }
        now = utc_now()
        with self._lock, self._conn:
            for key, value in defaults.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, value),
                )
            for admin_id in admin_ids:
                existing = self._conn.execute(
                    "SELECT user_id FROM users WHERE user_id = ?", (admin_id,)
                ).fetchone()
                if existing:
                    self._conn.execute(
                        """
                        UPDATE users
                        SET is_admin = 1, status = 'approved', max_slots = MAX(max_slots, 999), updated_at = ?
                        WHERE user_id = ?
                        """,
                        (now, admin_id),
                    )
                else:
                    self._conn.execute(
                        """
                        INSERT INTO users (
                            user_id, username, first_name, last_name, status,
                            max_slots, is_admin, approved_by, approved_at,
                            created_at, updated_at, last_seen_at
                        ) VALUES (?, '', 'Admin', '', 'approved', 999, 1, ?, ?, ?, ?, ?)
                        """,
                        (admin_id, admin_id, now, now, now, now),
                    )

    # ── Settings ────────────────────────────────────────────────────────────────

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def get_bool_setting(self, key: str, default: bool = False) -> bool:
        val = self.get_setting(key, "1" if default else "0").strip().lower()
        return val in {"1", "true", "yes", "on"}

    def get_int_setting(self, key: str, default: int) -> int:
        raw = self.get_setting(key, str(default)).strip()
        try:
            return int(raw)
        except ValueError:
            return default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    # ── Audit Logs ──────────────────────────────────────────────────────────────

    def log_audit(self, actor_id: int | None, action: str, target: str = "", details: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO audit_logs (actor_id, action, target, details, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (actor_id, action, target, details[:1000], utc_now()),
            )

    # ── Users ───────────────────────────────────────────────────────────────────

    def upsert_user(
        self,
        user_id: int,
        *,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        now = utc_now()
        default_slots = self.get_int_setting("default_slots", 2)
        auto_approve = self.get_bool_setting("auto_approve", False)

        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                status = "approved" if (is_admin or auto_approve) else "new"
                slots = 999 if is_admin else default_slots
                approved_by = user_id if is_admin else (0 if auto_approve else None)
                approved_at = now if (is_admin or auto_approve) else None
                self._conn.execute(
                    """
                    INSERT INTO users (
                        user_id, username, first_name, last_name, status,
                        max_slots, is_admin, approved_by, approved_at,
                        created_at, updated_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        username or "",
                        first_name or "",
                        last_name or "",
                        status,
                        slots,
                        1 if is_admin else 0,
                        approved_by,
                        approved_at,
                        now,
                        now,
                        now,
                    ),
                )
            else:
                new_is_admin = 1 if (is_admin or bool(row["is_admin"])) else 0
                new_status = row["status"]
                new_slots = row["max_slots"]
                if is_admin and row["status"] != "approved":
                    new_status = "approved"
                    new_slots = max(int(row["max_slots"]), 999)
                self._conn.execute(
                    """
                    UPDATE users
                    SET username = ?, first_name = ?, last_name = ?,
                        is_admin = ?, status = ?, max_slots = ?,
                        last_seen_at = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (
                        username if username is not None else (row["username"] or ""),
                        first_name if first_name is not None else (row["first_name"] or ""),
                        last_name if last_name is not None else (row["last_name"] or ""),
                        new_is_admin,
                        new_status,
                        new_slots,
                        now,
                        now,
                        user_id,
                    ),
                )
            updated = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return dict(updated)

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def set_user_status(
        self,
        user_id: int,
        status: str,
        *,
        reviewed_by: int | None = None,
        max_slots: int | None = None,
        ban_reason: str | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if not row:
                return None
            new_slots = max_slots if max_slots is not None else int(row["max_slots"])
            approved_by = reviewed_by if status == "approved" else row["approved_by"]
            approved_at = now if status == "approved" else row["approved_at"]
            new_ban_reason = ban_reason if status == "banned" else ("" if status == "approved" else row["ban_reason"])
            self._conn.execute(
                """
                UPDATE users
                SET status = ?, max_slots = ?, approved_by = ?, approved_at = ?,
                    ban_reason = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (status, new_slots, approved_by, approved_at, new_ban_reason, now, user_id),
            )
            updated = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return dict(updated) if updated else None

    def set_user_slots(self, user_id: int, max_slots: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE users SET max_slots = ?, updated_at = ? WHERE user_id = ?",
                (max(0, max_slots), utc_now(), user_id),
            )
            return cur.rowcount > 0

    def list_users(
        self,
        *,
        status: str | None = None,
        search: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM users WHERE 1=1"
        params: list[Any] = []
        if status and status != "all":
            query += " AND status = ?"
            params.append(status)
        if search:
            q = f"%{search.strip()}%"
            query += " AND (CAST(user_id AS TEXT) LIKE ? OR LOWER(username) LIKE LOWER(?) OR LOWER(first_name) LIKE LOWER(?))"
            params.extend([q, q, q])
        query += " ORDER BY is_admin DESC, updated_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def count_users(self, *, status: str | None = None, search: str | None = None) -> int:
        query = "SELECT COUNT(*) AS cnt FROM users WHERE 1=1"
        params: list[Any] = []
        if status and status != "all":
            query += " AND status = ?"
            params.append(status)
        if search:
            q = f"%{search.strip()}%"
            query += " AND (CAST(user_id AS TEXT) LIKE ? OR LOWER(username) LIKE LOWER(?) OR LOWER(first_name) LIKE LOWER(?))"
            params.extend([q, q, q])
        with self._lock:
            return int(self._conn.execute(query, params).fetchone()["cnt"])

    def get_broadcast_recipients(self, scope: str = "approved") -> list[int]:
        if scope == "all":
            query = "SELECT user_id FROM users WHERE status != 'banned'"
        elif scope == "approved":
            query = "SELECT user_id FROM users WHERE status = 'approved'"
        else:
            query = "SELECT user_id FROM users WHERE status = 'approved'"
        with self._lock:
            return [int(r["user_id"]) for r in self._conn.execute(query).fetchall()]

    # ── Access Requests ─────────────────────────────────────────────────────────

    def create_access_request(self, user_id: int, reason: str = "") -> dict[str, Any]:
        now = utc_now()
        clean_reason = reason.strip()[:500]
        with self._lock, self._conn:
            # Close any older pending requests for this user before creating a fresh one.
            self._conn.execute(
                "UPDATE access_requests SET status = 'superseded', reviewed_at = ? WHERE user_id = ? AND status = 'pending'",
                (now, user_id),
            )
            cur = self._conn.execute(
                """
                INSERT INTO access_requests (user_id, reason, status, admin_messages, created_at)
                VALUES (?, ?, 'pending', '[]', ?)
                """,
                (user_id, clean_reason, now),
            )
            req_id = int(cur.lastrowid)
            self._conn.execute(
                "UPDATE users SET status = 'pending', updated_at = ? WHERE user_id = ?",
                (now, user_id),
            )
            row = self._conn.execute(
                """
                SELECT ar.*, u.username, u.first_name, u.last_name
                FROM access_requests ar
                JOIN users u ON u.user_id = ar.user_id
                WHERE ar.id = ?
                """,
                (req_id,),
            ).fetchone()
            return self._decode_request(row)

    @staticmethod
    def _decode_request(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        try:
            data["admin_messages"] = json.loads(data.get("admin_messages") or "[]")
        except json.JSONDecodeError:
            data["admin_messages"] = []
        return data

    def save_request_admin_messages(self, request_id: int, messages: list[dict[str, int]]) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE access_requests SET admin_messages = ? WHERE id = ?",
                (json.dumps(messages), request_id),
            )

    def get_access_request(self, request_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT ar.*, u.username, u.first_name, u.last_name, u.status AS user_status, u.max_slots
                FROM access_requests ar
                JOIN users u ON u.user_id = ar.user_id
                WHERE ar.id = ?
                """,
                (request_id,),
            ).fetchone()
            return self._decode_request(row)

    def get_latest_request_for_user(self, user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT ar.*, u.username, u.first_name, u.last_name
                FROM access_requests ar
                JOIN users u ON u.user_id = ar.user_id
                WHERE ar.user_id = ?
                ORDER BY ar.id DESC LIMIT 1
                """,
                (user_id,),
            ).fetchone()
            return self._decode_request(row)

    def list_pending_requests(self, limit: int = 10, offset: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT ar.*, u.username, u.first_name, u.last_name
                FROM access_requests ar
                JOIN users u ON u.user_id = ar.user_id
                WHERE ar.status = 'pending'
                ORDER BY ar.created_at ASC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [self._decode_request(r) for r in rows if r is not None]

    def count_pending_requests(self) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM access_requests WHERE status = 'pending'"
                ).fetchone()["cnt"]
            )

    def resolve_access_request(
        self,
        request_id: int,
        decision: str,
        *,
        reviewed_by: int,
        slots: int | None = None,
        review_note: str = "",
    ) -> dict[str, Any] | None:
        """Atomically resolve a pending request so concurrent admins cannot double-process it."""
        now = utc_now()
        if decision not in {"approved", "rejected", "banned"}:
            raise ValueError(f"Unsupported request decision: {decision}")

        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM access_requests WHERE id = ?", (request_id,)
            ).fetchone()
            if not row or row["status"] != "pending":
                return None

            self._conn.execute(
                """
                UPDATE access_requests
                SET status = ?, reviewed_by = ?, review_note = ?, reviewed_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (decision, reviewed_by, review_note[:500], now, request_id),
            )
            user_id = int(row["user_id"])
            if decision == "approved":
                final_slots = slots if slots is not None else self.get_int_setting("default_slots", 2)
                self._conn.execute(
                    """
                    UPDATE users
                    SET status = 'approved', max_slots = ?, approved_by = ?, approved_at = ?,
                        ban_reason = '', updated_at = ?
                    WHERE user_id = ?
                    """,
                    (max(1, final_slots), reviewed_by, now, now, user_id),
                )
            elif decision == "rejected":
                self._conn.execute(
                    "UPDATE users SET status = 'rejected', updated_at = ? WHERE user_id = ?",
                    (now, user_id),
                )
            else:
                self._conn.execute(
                    "UPDATE users SET status = 'banned', ban_reason = ?, updated_at = ? WHERE user_id = ?",
                    (review_note[:500] or "Banned by admin", now, user_id),
                )

            updated = self._conn.execute(
                """
                SELECT ar.*, u.username, u.first_name, u.last_name, u.status AS user_status, u.max_slots
                FROM access_requests ar
                JOIN users u ON u.user_id = ar.user_id
                WHERE ar.id = ?
                """,
                (request_id,),
            ).fetchone()
            return self._decode_request(updated)

    # ── Bots ────────────────────────────────────────────────────────────────────

    def generate_bot_id(self) -> str:
        for _ in range(10):
            candidate = uuid.uuid4().hex[:8]
            if self.get_bot(candidate) is None:
                return candidate
        return uuid.uuid4().hex[:12]

    def create_bot(
        self,
        *,
        bot_id: str,
        user_id: int,
        name: str,
        runtime: str,
        entrypoint: str,
        work_dir: str,
        status: str = "stopped",
        auto_restart: bool = True,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO bots (
                    id, user_id, name, runtime, entrypoint, work_dir, status,
                    auto_restart, restart_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    bot_id,
                    user_id,
                    name.strip()[:64] or f"bot-{bot_id}",
                    runtime,
                    entrypoint,
                    work_dir,
                    status,
                    1 if auto_restart else 0,
                    now,
                    now,
                ),
            )
            row = self._conn.execute("SELECT * FROM bots WHERE id = ?", (bot_id,)).fetchone()
            return dict(row)

    def get_bot(self, bot_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT b.*, u.username AS owner_username, u.first_name AS owner_name
                FROM bots b
                LEFT JOIN users u ON u.user_id = b.user_id
                WHERE b.id = ?
                """,
                (bot_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_user_bots(self, user_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bots WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_user_bots(self, user_id: int) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM bots WHERE user_id = ?", (user_id,)
                ).fetchone()["cnt"]
            )

    def list_all_bots(self, *, status: str | None = None, limit: int = 10, offset: int = 0) -> list[dict[str, Any]]:
        query = """
            SELECT b.*, u.username AS owner_username, u.first_name AS owner_name
            FROM bots b
            LEFT JOIN users u ON u.user_id = b.user_id
            WHERE 1=1
        """
        params: list[Any] = []
        if status and status != "all":
            query += " AND b.status = ?"
            params.append(status)
        query += " ORDER BY CASE b.status WHEN 'running' THEN 0 WHEN 'installing' THEN 1 ELSE 2 END, b.updated_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def list_bots_by_statuses(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM bots WHERE status IN ({placeholders})",
                statuses,
            ).fetchall()
            return [dict(r) for r in rows]

    def count_bots(self, *, status: str | None = None) -> int:
        if status and status != "all":
            query = "SELECT COUNT(*) AS cnt FROM bots WHERE status = ?"
            params: tuple[Any, ...] = (status,)
        else:
            query = "SELECT COUNT(*) AS cnt FROM bots"
            params = ()
        with self._lock:
            return int(self._conn.execute(query, params).fetchone()["cnt"])

    def update_bot(self, bot_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "name",
            "runtime",
            "entrypoint",
            "status",
            "pid",
            "pid_create_time",
            "auto_restart",
            "restart_count",
            "last_exit_code",
            "last_started_at",
            "last_stopped_at",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_bot(bot_id)
        updates["updated_at"] = utc_now()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [bot_id]
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE bots SET {set_clause} WHERE id = ?", values)
        return self.get_bot(bot_id)

    def delete_bot(self, bot_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM bots WHERE id = ?", (bot_id,))
            return cur.rowcount > 0

    # ── Environment Variables ───────────────────────────────────────────────────

    def get_bot_env(self, bot_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM bot_env WHERE bot_id = ? ORDER BY key ASC",
                (bot_id,),
            ).fetchall()
            return {str(r["key"]): str(r["value"]) for r in rows}

    def set_bot_env_var(self, bot_id: str, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO bot_env (bot_id, key, value) VALUES (?, ?, ?)
                ON CONFLICT(bot_id, key) DO UPDATE SET value = excluded.value
                """,
                (bot_id, key, value),
            )

    def set_bot_env_bulk(self, bot_id: str, pairs: dict[str, str]) -> None:
        with self._lock, self._conn:
            for key, value in pairs.items():
                self._conn.execute(
                    """
                    INSERT INTO bot_env (bot_id, key, value) VALUES (?, ?, ?)
                    ON CONFLICT(bot_id, key) DO UPDATE SET value = excluded.value
                    """,
                    (bot_id, key, value),
                )

    def delete_bot_env_var(self, bot_id: str, key: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM bot_env WHERE bot_id = ? AND key = ?",
                (bot_id, key),
            )
            return cur.rowcount > 0

    def clear_bot_env(self, bot_id: str) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM bot_env WHERE bot_id = ?", (bot_id,))
            return cur.rowcount

    # ── Summary Stats ───────────────────────────────────────────────────────────

    def get_stats(self) -> dict[str, int]:
        return {
            "users_total": self.count_users(),
            "users_approved": self.count_users(status="approved"),
            "users_pending": self.count_users(status="pending"),
            "users_rejected": self.count_users(status="rejected"),
            "users_banned": self.count_users(status="banned"),
            "pending_requests": self.count_pending_requests(),
            "bots_total": self.count_bots(),
            "bots_running": self.count_bots(status="running"),
            "bots_stopped": self.count_bots(status="stopped"),
            "bots_crashed": self.count_bots(status="crashed"),
            "bots_error": self.count_bots(status="error"),
            "bots_installing": self.count_bots(status="installing"),
        }

    # ── Active UI Panel Tracking ────────────────────────────────────────────────

    def set_user_panel(
        self,
        user_id: int,
        chat_id: int,
        message_id: int,
        *,
        view_name: str = "",
        view_ref: str = "",
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO user_panels (user_id, chat_id, message_id, view_name, view_ref, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    chat_id = excluded.chat_id,
                    message_id = excluded.message_id,
                    view_name = excluded.view_name,
                    view_ref = excluded.view_ref,
                    updated_at = excluded.updated_at
                """,
                (user_id, chat_id, message_id, view_name, view_ref, utc_now()),
            )

    def get_user_panel(self, user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_panels WHERE user_id = ?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    def clear_user_panel(self, user_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM user_panels WHERE user_id = ?", (user_id,))
