"""SQLite persistence: admins, default description, generation history."""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from contextlib import contextmanager
from pathlib import Path


@dataclass
class TemplateRecord:
    id: int
    owner_id: int
    name: str
    kind: str            # "pptx" or "image"
    filename: str        # file inside uploads_dir
    name_ph: str
    desc_ph: str


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.init()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init(self) -> None:
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS admins (
                    user_id INTEGER PRIMARY KEY,
                    added_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS templates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    name_ph TEXT NOT NULL,
                    desc_ph TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    user_id INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    event TEXT,
                    total INTEGER NOT NULL,
                    succeeded INTEGER NOT NULL,
                    failed INTEGER NOT NULL
                );
                """
            )

    # ---- administrators -------------------------------------------------
    def sync_admins(self, ids: list[int]) -> None:
        """Make the admins table mirror ADMIN_USER_IDS from the environment."""
        with self._conn() as c:
            existing = {r["user_id"] for r in c.execute("SELECT user_id FROM admins")}
            for uid in set(ids) - existing:
                c.execute("INSERT INTO admins(user_id, added_at) VALUES (?, ?)", (uid, time.time()))
            for uid in existing - set(ids):
                c.execute("DELETE FROM admins WHERE user_id = ?", (uid,))

    def is_admin(self, user_id: int | None) -> bool:
        if user_id is None:
            return False
        with self._conn() as c:
            return c.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,)).fetchone() is not None

    def list_admins(self) -> list[int]:
        with self._conn() as c:
            return [r["user_id"] for r in c.execute("SELECT user_id FROM admins ORDER BY user_id")]

    # ---- default description -------------------------------------------
    def get_description(self) -> str | None:
        with self._conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key = 'default_description'").fetchone()
        return row["value"] if row else None

    def set_description(self, text: str) -> None:
        if text is None or not text.strip():
            raise ValueError("Description cannot be empty")
        with self._conn() as c:
            c.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES ('default_description', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (text, time.time()),
            )

    def description_updated_at(self) -> float | None:
        with self._conn() as c:
            row = c.execute("SELECT updated_at FROM settings WHERE key = 'default_description'").fetchone()
        return row["updated_at"] if row else None

    # ---- history -------------------------------------------------------
    def add_history(self, user_id: int, mode: str, event: str | None, total: int, succeeded: int, failed: int) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO history(created_at, user_id, mode, event, total, succeeded, failed) VALUES (?,?,?,?,?,?,?)",
                (time.time(), user_id, mode, event, total, succeeded, failed),
            )

    def recent_history(self, limit: int = 5) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---- templates (per administrator) ------------------------------------
    @staticmethod
    def _tpl(row) -> TemplateRecord:
        return TemplateRecord(row["id"], row["owner_id"], row["name"], row["kind"], row["filename"],
                              row["name_ph"], row["desc_ph"])

    def add_template(self, owner_id: int, name: str, kind: str, filename: str, name_ph: str, desc_ph: str) -> TemplateRecord:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO templates(owner_id, name, kind, filename, name_ph, desc_ph, created_at) VALUES (?,?,?,?,?,?,?)",
                (owner_id, name, kind, filename, name_ph, desc_ph, time.time()),
            )
            tid = cur.lastrowid
        return TemplateRecord(tid, owner_id, name, kind, filename, name_ph, desc_ph)

    def list_templates(self, owner_id: int) -> list[TemplateRecord]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM templates WHERE owner_id = ? ORDER BY id", (owner_id,)).fetchall()
        return [self._tpl(r) for r in rows]

    def get_template(self, template_id: int, owner_id: int) -> TemplateRecord | None:
        """Owner-scoped lookup: other administrators' templates are invisible."""
        with self._conn() as c:
            row = c.execute("SELECT * FROM templates WHERE id = ? AND owner_id = ?", (template_id, owner_id)).fetchone()
        return self._tpl(row) if row else None

    def delete_template(self, template_id: int, owner_id: int) -> TemplateRecord | None:
        rec = self.get_template(template_id, owner_id)
        if rec:
            with self._conn() as c:
                c.execute("DELETE FROM templates WHERE id = ? AND owner_id = ?", (template_id, owner_id))
                c.execute("DELETE FROM settings WHERE key = ? AND value = ?", (f"active_template:{owner_id}", str(template_id)))
        return rec

    def set_active_template(self, owner_id: int, template_id: int | None) -> None:
        key = f"active_template:{owner_id}"
        with self._conn() as c:
            if not template_id:
                c.execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                c.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, str(template_id), time.time()),
                )

    def get_active_template(self, owner_id: int) -> TemplateRecord | None:
        """None means the built-in default template."""
        with self._conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key = ?", (f"active_template:{owner_id}",)).fetchone()
        if not row:
            return None
        return self.get_template(int(row["value"]), owner_id)
