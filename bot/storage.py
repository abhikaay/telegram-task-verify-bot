from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Protocol

from bot.config import Config
from bot.models import (
    ClickRecord,
    LockedLink,
    TaskItem,
    ensure_utc,
    generate_click_token,
    utcnow,
)


class StorageBackend(Protocol):
    backend_name: str

    async def init(self) -> None: ...
    async def close(self) -> None: ...

    async def list_tasks(self, enabled_only: bool = False) -> list[TaskItem]: ...
    async def get_task(self, task_id: str) -> TaskItem | None: ...
    async def add_task(self, task: TaskItem) -> TaskItem: ...
    async def toggle_task(self, task_id: str) -> TaskItem | None: ...
    async def delete_task(self, task_id: str) -> bool: ...

    async def create_link(self, link: LockedLink) -> LockedLink: ...
    async def get_link(self, slug: str) -> LockedLink | None: ...
    async def list_links(self, limit: int = 20) -> list[LockedLink]: ...
    async def update_link_label(self, slug: str, label: str) -> bool: ...
    async def delete_link(self, slug: str) -> bool: ...
    async def increment_unlock_count(self, slug: str) -> None: ...

    async def get_or_create_click(
        self, user_id: int, slug: str, task_id: str, target_url: str
    ) -> ClickRecord: ...
    async def record_click_hit(self, token: str) -> ClickRecord | None: ...
    async def get_click_for_user_task(
        self, user_id: int, slug: str, task_id: str
    ) -> ClickRecord | None: ...

    async def get_setting(self, key: str, default: str = "") -> str: ...
    async def set_setting(self, key: str, value: str) -> None: ...
    async def delete_setting(self, key: str) -> bool: ...

    async def upsert_user(
        self, user_id: int, username: str | None, first_name: str
    ) -> None: ...
    async def list_active_user_ids(self) -> list[int]: ...
    async def mark_user_blocked(self, user_id: int, blocked: bool = True) -> None: ...

    async def get_stats(self) -> dict[str, int]: ...


def _dt_to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return ensure_utc(dt).isoformat()


def _iso_to_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    return ensure_utc(dt)


class SQLiteStorage:
    """Zero-config SQLite fallback storage (primarily for local testing)."""

    backend_name = "sqlite"

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            parent = os.path.dirname(self._db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            conn = sqlite3.connect(self._db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            self._conn = conn
        return self._conn

    def _init_sync(self) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    task_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    instruction TEXT NOT NULL,
                    chat_id TEXT,
                    wait_seconds INTEGER NOT NULL DEFAULT 5,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS links (
                    slug TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    destination_url TEXT NOT NULL,
                    created_by INTEGER NOT NULL,
                    unlock_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS clicks (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    slug TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    target_url TEXT NOT NULL,
                    shown_at TEXT NOT NULL,
                    clicked_at TEXT,
                    UNIQUE(user_id, slug, task_id)
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT NOT NULL DEFAULT '',
                    is_blocked INTEGER NOT NULL DEFAULT 0,
                    joined_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    async def init(self) -> None:
        await asyncio.to_thread(self._init_sync)

    async def close(self) -> None:
        def _close() -> None:
            with self._lock:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None

        await asyncio.to_thread(_close)

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskItem:
        return TaskItem(
            task_id=row["task_id"],
            task_type=row["task_type"],
            title=row["title"],
            url=row["url"],
            instruction=row["instruction"],
            chat_id=row["chat_id"],
            wait_seconds=int(row["wait_seconds"]),
            enabled=bool(row["enabled"]),
            order=int(row["sort_order"]),
            created_at=_iso_to_dt(row["created_at"]),
        )

    @staticmethod
    def _row_to_link(row: sqlite3.Row) -> LockedLink:
        return LockedLink(
            slug=row["slug"],
            label=row["label"],
            destination_url=row["destination_url"],
            created_by=int(row["created_by"]),
            unlock_count=int(row["unlock_count"]),
            created_at=_iso_to_dt(row["created_at"]),
        )

    @staticmethod
    def _row_to_click(row: sqlite3.Row) -> ClickRecord:
        return ClickRecord(
            token=row["token"],
            user_id=int(row["user_id"]),
            slug=row["slug"],
            task_id=row["task_id"],
            target_url=row["target_url"],
            shown_at=_iso_to_dt(row["shown_at"]) or utcnow(),
            clicked_at=_iso_to_dt(row["clicked_at"]),
        )

    async def list_tasks(self, enabled_only: bool = False) -> list[TaskItem]:
        def _run() -> list[TaskItem]:
            with self._lock:
                conn = self._get_conn()
                query = "SELECT * FROM tasks"
                if enabled_only:
                    query += " WHERE enabled = 1"
                query += " ORDER BY sort_order ASC, created_at ASC"
                rows = conn.execute(query).fetchall()
                return [self._row_to_task(r) for r in rows]

        return await asyncio.to_thread(_run)

    async def get_task(self, task_id: str) -> TaskItem | None:
        def _run() -> TaskItem | None:
            with self._lock:
                row = (
                    self._get_conn()
                    .execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
                    .fetchone()
                )
                return self._row_to_task(row) if row else None

        return await asyncio.to_thread(_run)

    async def add_task(self, task: TaskItem) -> TaskItem:
        def _run() -> TaskItem:
            with self._lock:
                conn = self._get_conn()
                created_at = task.created_at or utcnow()
                max_row = conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM tasks").fetchone()
                next_order = int(max_row["m"]) + 1 if task.order == 0 else task.order
                conn.execute(
                    """
                    INSERT INTO tasks (task_id, task_type, title, url, instruction, chat_id, wait_seconds, enabled, sort_order, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task.task_id,
                        task.task_type,
                        task.title,
                        task.url,
                        task.instruction,
                        task.chat_id,
                        task.wait_seconds,
                        1 if task.enabled else 0,
                        next_order,
                        _dt_to_iso(created_at),
                    ),
                )
                conn.commit()
                task.order = next_order
                task.created_at = created_at
                return task

        return await asyncio.to_thread(_run)

    async def toggle_task(self, task_id: str) -> TaskItem | None:
        def _run() -> TaskItem | None:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if not row:
                    return None
                new_enabled = 0 if row["enabled"] else 1
                conn.execute("UPDATE tasks SET enabled = ? WHERE task_id = ?", (new_enabled, task_id))
                conn.commit()
                updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                return self._row_to_task(updated) if updated else None

        return await asyncio.to_thread(_run)

    async def delete_task(self, task_id: str) -> bool:
        def _run() -> bool:
            with self._lock:
                conn = self._get_conn()
                cur = conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
                conn.execute("DELETE FROM clicks WHERE task_id = ?", (task_id,))
                conn.commit()
                return cur.rowcount > 0

        return await asyncio.to_thread(_run)

    async def create_link(self, link: LockedLink) -> LockedLink:
        def _run() -> LockedLink:
            with self._lock:
                conn = self._get_conn()
                created_at = link.created_at or utcnow()
                conn.execute(
                    """
                    INSERT INTO links (slug, label, destination_url, created_by, unlock_count, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        link.slug,
                        link.label,
                        link.destination_url,
                        link.created_by,
                        link.unlock_count,
                        _dt_to_iso(created_at),
                    ),
                )
                conn.commit()
                link.created_at = created_at
                return link

        return await asyncio.to_thread(_run)

    async def get_link(self, slug: str) -> LockedLink | None:
        def _run() -> LockedLink | None:
            with self._lock:
                row = (
                    self._get_conn()
                    .execute("SELECT * FROM links WHERE slug = ?", (slug,))
                    .fetchone()
                )
                return self._row_to_link(row) if row else None

        return await asyncio.to_thread(_run)

    async def list_links(self, limit: int = 20) -> list[LockedLink]:
        def _run() -> list[LockedLink]:
            with self._lock:
                rows = (
                    self._get_conn()
                    .execute("SELECT * FROM links ORDER BY created_at DESC LIMIT ?", (limit,))
                    .fetchall()
                )
                return [self._row_to_link(r) for r in rows]

        return await asyncio.to_thread(_run)

    async def update_link_label(self, slug: str, label: str) -> bool:
        def _run() -> bool:
            with self._lock:
                conn = self._get_conn()
                cur = conn.execute("UPDATE links SET label = ? WHERE slug = ?", (label, slug))
                conn.commit()
                return cur.rowcount > 0

        return await asyncio.to_thread(_run)

    async def delete_link(self, slug: str) -> bool:
        def _run() -> bool:
            with self._lock:
                conn = self._get_conn()
                cur = conn.execute("DELETE FROM links WHERE slug = ?", (slug,))
                conn.execute("DELETE FROM clicks WHERE slug = ?", (slug,))
                conn.commit()
                return cur.rowcount > 0

        return await asyncio.to_thread(_run)

    async def increment_unlock_count(self, slug: str) -> None:
        def _run() -> None:
            with self._lock:
                conn = self._get_conn()
                conn.execute(
                    "UPDATE links SET unlock_count = unlock_count + 1 WHERE slug = ?",
                    (slug,),
                )
                conn.commit()

        await asyncio.to_thread(_run)

    async def get_or_create_click(
        self, user_id: int, slug: str, task_id: str, target_url: str
    ) -> ClickRecord:
        def _run() -> ClickRecord:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    "SELECT * FROM clicks WHERE user_id = ? AND slug = ? AND task_id = ?",
                    (user_id, slug, task_id),
                ).fetchone()
                if row:
                    # Keep target_url synced in case task URL was updated, preserve click timestamp
                    if row["target_url"] != target_url:
                        conn.execute(
                            "UPDATE clicks SET target_url = ? WHERE token = ?",
                            (target_url, row["token"]),
                        )
                        conn.commit()
                        row = conn.execute(
                            "SELECT * FROM clicks WHERE token = ?", (row["token"],)
                        ).fetchone()
                    return self._row_to_click(row)

                token = generate_click_token()
                now = utcnow()
                conn.execute(
                    """
                    INSERT INTO clicks (token, user_id, slug, task_id, target_url, shown_at, clicked_at)
                    VALUES (?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (token, user_id, slug, task_id, target_url, _dt_to_iso(now)),
                )
                conn.commit()
                return ClickRecord(
                    token=token,
                    user_id=user_id,
                    slug=slug,
                    task_id=task_id,
                    target_url=target_url,
                    shown_at=now,
                    clicked_at=None,
                )

        return await asyncio.to_thread(_run)

    async def record_click_hit(self, token: str) -> ClickRecord | None:
        def _run() -> ClickRecord | None:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute("SELECT * FROM clicks WHERE token = ?", (token,)).fetchone()
                if not row:
                    return None
                if not row["clicked_at"]:
                    conn.execute(
                        "UPDATE clicks SET clicked_at = ? WHERE token = ?",
                        (_dt_to_iso(utcnow()), token),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM clicks WHERE token = ?", (token,)).fetchone()
                return self._row_to_click(row)

        return await asyncio.to_thread(_run)

    async def get_click_for_user_task(
        self, user_id: int, slug: str, task_id: str
    ) -> ClickRecord | None:
        def _run() -> ClickRecord | None:
            with self._lock:
                row = (
                    self._get_conn()
                    .execute(
                        "SELECT * FROM clicks WHERE user_id = ? AND slug = ? AND task_id = ?",
                        (user_id, slug, task_id),
                    )
                    .fetchone()
                )
                return self._row_to_click(row) if row else None

        return await asyncio.to_thread(_run)

    async def get_setting(self, key: str, default: str = "") -> str:
        def _run() -> str:
            with self._lock:
                row = (
                    self._get_conn()
                    .execute("SELECT value FROM settings WHERE key = ?", (key,))
                    .fetchone()
                )
                return str(row["value"]) if row else default

        return await asyncio.to_thread(_run)

    async def set_setting(self, key: str, value: str) -> None:
        def _run() -> None:
            with self._lock:
                conn = self._get_conn()
                conn.execute(
                    """
                    INSERT INTO settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )
                conn.commit()

        await asyncio.to_thread(_run)

    async def delete_setting(self, key: str) -> bool:
        def _run() -> bool:
            with self._lock:
                conn = self._get_conn()
                cur = conn.execute("DELETE FROM settings WHERE key = ?", (key,))
                conn.commit()
                return cur.rowcount > 0

        return await asyncio.to_thread(_run)

    async def upsert_user(
        self, user_id: int, username: str | None, first_name: str
    ) -> None:
        def _run() -> None:
            with self._lock:
                conn = self._get_conn()
                now_iso = _dt_to_iso(utcnow())
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, is_blocked, joined_at, last_seen_at)
                    VALUES (?, ?, ?, 0, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = excluded.username,
                        first_name = excluded.first_name,
                        is_blocked = 0,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (user_id, username, first_name, now_iso, now_iso),
                )
                conn.commit()

        await asyncio.to_thread(_run)

    async def list_active_user_ids(self) -> list[int]:
        def _run() -> list[int]:
            with self._lock:
                rows = (
                    self._get_conn()
                    .execute("SELECT user_id FROM users WHERE is_blocked = 0 ORDER BY joined_at ASC")
                    .fetchall()
                )
                return [int(r["user_id"]) for r in rows]

        return await asyncio.to_thread(_run)

    async def mark_user_blocked(self, user_id: int, blocked: bool = True) -> None:
        def _run() -> None:
            with self._lock:
                conn = self._get_conn()
                conn.execute(
                    "UPDATE users SET is_blocked = ? WHERE user_id = ?",
                    (1 if blocked else 0, user_id),
                )
                conn.commit()

        await asyncio.to_thread(_run)

    async def get_stats(self) -> dict[str, int]:
        def _run() -> dict[str, int]:
            with self._lock:
                conn = self._get_conn()
                tasks_total = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
                tasks_enabled = int(
                    conn.execute("SELECT COUNT(*) FROM tasks WHERE enabled = 1").fetchone()[0]
                )
                links_total = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
                total_unlocks = int(
                    conn.execute("SELECT COALESCE(SUM(unlock_count), 0) FROM links").fetchone()[0]
                )
                users_total = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
                users_active = int(
                    conn.execute("SELECT COUNT(*) FROM users WHERE is_blocked = 0").fetchone()[0]
                )
                return {
                    "tasks_total": tasks_total,
                    "tasks_enabled": tasks_enabled,
                    "links_total": links_total,
                    "total_unlocks": total_unlocks,
                    "users_total": users_total,
                    "users_active": users_active,
                }

        return await asyncio.to_thread(_run)


class MongoStorage:
    """Persistent MongoDB storage backend (recommended for Render Web Service)."""

    backend_name = "mongodb"

    def __init__(self, uri: str, db_name: str) -> None:
        try:
            from pymongo import ASCENDING, DESCENDING, MongoClient
        except ImportError as exc:
            raise RuntimeError(
                "pymongo is required when MONGODB_URI is set. Install with: pip install 'pymongo[srv]'"
            ) from exc

        self._asc = ASCENDING
        self._desc = DESCENDING
        self._client = MongoClient(uri, tz_aware=True, tzinfo=timezone.utc)
        self._db = self._client[db_name]
        self._tasks = self._db["tasks"]
        self._links = self._db["links"]
        self._clicks = self._db["clicks"]
        self._settings = self._db["settings"]
        self._users = self._db["users"]

    def _init_sync(self) -> None:
        self._client.admin.command("ping")
        self._tasks.create_index([("task_id", self._asc)], unique=True)
        self._tasks.create_index([("order", self._asc), ("created_at", self._asc)])
        self._links.create_index([("slug", self._asc)], unique=True)
        self._links.create_index([("created_at", self._desc)])
        self._clicks.create_index([("token", self._asc)], unique=True)
        self._clicks.create_index(
            [("user_id", self._asc), ("slug", self._asc), ("task_id", self._asc)],
            unique=True,
        )
        self._settings.create_index([("key", self._asc)], unique=True)
        self._users.create_index([("user_id", self._asc)], unique=True)
        self._users.create_index([("is_blocked", self._asc), ("joined_at", self._asc)])

    async def init(self) -> None:
        await asyncio.to_thread(self._init_sync)

    async def close(self) -> None:
        await asyncio.to_thread(self._client.close)

    @staticmethod
    def _doc_to_task(doc: dict[str, Any]) -> TaskItem:
        return TaskItem(
            task_id=doc["task_id"],
            task_type=doc["task_type"],
            title=doc["title"],
            url=doc["url"],
            instruction=doc["instruction"],
            chat_id=doc.get("chat_id"),
            wait_seconds=int(doc.get("wait_seconds", 5)),
            enabled=bool(doc.get("enabled", True)),
            order=int(doc.get("order", 0)),
            created_at=ensure_utc(doc.get("created_at")),
        )

    @staticmethod
    def _doc_to_link(doc: dict[str, Any]) -> LockedLink:
        return LockedLink(
            slug=doc["slug"],
            label=doc["label"],
            destination_url=doc["destination_url"],
            created_by=int(doc["created_by"]),
            unlock_count=int(doc.get("unlock_count", 0)),
            created_at=ensure_utc(doc.get("created_at")),
        )

    @staticmethod
    def _doc_to_click(doc: dict[str, Any]) -> ClickRecord:
        return ClickRecord(
            token=doc["token"],
            user_id=int(doc["user_id"]),
            slug=doc["slug"],
            task_id=doc["task_id"],
            target_url=doc["target_url"],
            shown_at=ensure_utc(doc.get("shown_at")) or utcnow(),
            clicked_at=ensure_utc(doc.get("clicked_at")),
        )

    async def list_tasks(self, enabled_only: bool = False) -> list[TaskItem]:
        def _run() -> list[TaskItem]:
            query: dict[str, Any] = {"enabled": True} if enabled_only else {}
            cursor = self._tasks.find(query).sort(
                [("order", self._asc), ("created_at", self._asc)]
            )
            return [self._doc_to_task(d) for d in cursor]

        return await asyncio.to_thread(_run)

    async def get_task(self, task_id: str) -> TaskItem | None:
        def _run() -> TaskItem | None:
            doc = self._tasks.find_one({"task_id": task_id})
            return self._doc_to_task(doc) if doc else None

        return await asyncio.to_thread(_run)

    async def add_task(self, task: TaskItem) -> TaskItem:
        def _run() -> TaskItem:
            created_at = task.created_at or utcnow()
            if task.order == 0:
                last = self._tasks.find_one(sort=[("order", self._desc)])
                task.order = int(last["order"]) + 1 if last else 1
            task.created_at = created_at
            self._tasks.insert_one(
                {
                    "task_id": task.task_id,
                    "task_type": task.task_type,
                    "title": task.title,
                    "url": task.url,
                    "instruction": task.instruction,
                    "chat_id": task.chat_id,
                    "wait_seconds": task.wait_seconds,
                    "enabled": task.enabled,
                    "order": task.order,
                    "created_at": created_at,
                }
            )
            return task

        return await asyncio.to_thread(_run)

    async def toggle_task(self, task_id: str) -> TaskItem | None:
        def _run() -> TaskItem | None:
            doc = self._tasks.find_one({"task_id": task_id})
            if not doc:
                return None
            new_enabled = not bool(doc.get("enabled", True))
            self._tasks.update_one({"task_id": task_id}, {"$set": {"enabled": new_enabled}})
            updated = self._tasks.find_one({"task_id": task_id})
            return self._doc_to_task(updated) if updated else None

        return await asyncio.to_thread(_run)

    async def delete_task(self, task_id: str) -> bool:
        def _run() -> bool:
            res = self._tasks.delete_one({"task_id": task_id})
            self._clicks.delete_many({"task_id": task_id})
            return res.deleted_count > 0

        return await asyncio.to_thread(_run)

    async def create_link(self, link: LockedLink) -> LockedLink:
        def _run() -> LockedLink:
            created_at = link.created_at or utcnow()
            link.created_at = created_at
            self._links.insert_one(
                {
                    "slug": link.slug,
                    "label": link.label,
                    "destination_url": link.destination_url,
                    "created_by": link.created_by,
                    "unlock_count": link.unlock_count,
                    "created_at": created_at,
                }
            )
            return link

        return await asyncio.to_thread(_run)

    async def get_link(self, slug: str) -> LockedLink | None:
        def _run() -> LockedLink | None:
            doc = self._links.find_one({"slug": slug})
            return self._doc_to_link(doc) if doc else None

        return await asyncio.to_thread(_run)

    async def list_links(self, limit: int = 20) -> list[LockedLink]:
        def _run() -> list[LockedLink]:
            cursor = self._links.find().sort([("created_at", self._desc)]).limit(limit)
            return [self._doc_to_link(d) for d in cursor]

        return await asyncio.to_thread(_run)

    async def update_link_label(self, slug: str, label: str) -> bool:
        def _run() -> bool:
            res = self._links.update_one({"slug": slug}, {"$set": {"label": label}})
            return res.matched_count > 0

        return await asyncio.to_thread(_run)

    async def delete_link(self, slug: str) -> bool:
        def _run() -> bool:
            res = self._links.delete_one({"slug": slug})
            self._clicks.delete_many({"slug": slug})
            return res.deleted_count > 0

        return await asyncio.to_thread(_run)

    async def increment_unlock_count(self, slug: str) -> None:
        def _run() -> None:
            self._links.update_one({"slug": slug}, {"$inc": {"unlock_count": 1}})

        await asyncio.to_thread(_run)

    async def get_or_create_click(
        self, user_id: int, slug: str, task_id: str, target_url: str
    ) -> ClickRecord:
        def _run() -> ClickRecord:
            doc = self._clicks.find_one(
                {"user_id": user_id, "slug": slug, "task_id": task_id}
            )
            if doc:
                if doc.get("target_url") != target_url:
                    self._clicks.update_one(
                        {"_id": doc["_id"]}, {"$set": {"target_url": target_url}}
                    )
                    doc["target_url"] = target_url
                return self._doc_to_click(doc)

            token = generate_click_token()
            now = utcnow()
            self._clicks.insert_one(
                {
                    "token": token,
                    "user_id": user_id,
                    "slug": slug,
                    "task_id": task_id,
                    "target_url": target_url,
                    "shown_at": now,
                    "clicked_at": None,
                }
            )
            return ClickRecord(
                token=token,
                user_id=user_id,
                slug=slug,
                task_id=task_id,
                target_url=target_url,
                shown_at=now,
                clicked_at=None,
            )

        return await asyncio.to_thread(_run)

    async def record_click_hit(self, token: str) -> ClickRecord | None:
        def _run() -> ClickRecord | None:
            doc = self._clicks.find_one({"token": token})
            if not doc:
                return None
            if doc.get("clicked_at") is None:
                now = utcnow()
                self._clicks.update_one(
                    {"token": token, "clicked_at": None},
                    {"$set": {"clicked_at": now}},
                )
                doc = self._clicks.find_one({"token": token})
            return self._doc_to_click(doc) if doc else None

        return await asyncio.to_thread(_run)

    async def get_click_for_user_task(
        self, user_id: int, slug: str, task_id: str
    ) -> ClickRecord | None:
        def _run() -> ClickRecord | None:
            doc = self._clicks.find_one(
                {"user_id": user_id, "slug": slug, "task_id": task_id}
            )
            return self._doc_to_click(doc) if doc else None

        return await asyncio.to_thread(_run)

    async def get_setting(self, key: str, default: str = "") -> str:
        def _run() -> str:
            doc = self._settings.find_one({"key": key})
            return str(doc["value"]) if doc and "value" in doc else default

        return await asyncio.to_thread(_run)

    async def set_setting(self, key: str, value: str) -> None:
        def _run() -> None:
            self._settings.update_one(
                {"key": key},
                {"$set": {"key": key, "value": value}},
                upsert=True,
            )

        await asyncio.to_thread(_run)

    async def delete_setting(self, key: str) -> bool:
        def _run() -> bool:
            res = self._settings.delete_one({"key": key})
            return res.deleted_count > 0

        return await asyncio.to_thread(_run)

    async def upsert_user(
        self, user_id: int, username: str | None, first_name: str
    ) -> None:
        def _run() -> None:
            now = utcnow()
            self._users.update_one(
                {"user_id": user_id},
                {
                    "$set": {
                        "username": username,
                        "first_name": first_name,
                        "is_blocked": False,
                        "last_seen_at": now,
                    },
                    "$setOnInsert": {
                        "user_id": user_id,
                        "joined_at": now,
                    },
                },
                upsert=True,
            )

        await asyncio.to_thread(_run)

    async def list_active_user_ids(self) -> list[int]:
        def _run() -> list[int]:
            cursor = self._users.find(
                {"is_blocked": {"$ne": True}}, {"user_id": 1, "_id": 0}
            ).sort([("joined_at", self._asc)])
            return [int(d["user_id"]) for d in cursor]

        return await asyncio.to_thread(_run)

    async def mark_user_blocked(self, user_id: int, blocked: bool = True) -> None:
        def _run() -> None:
            self._users.update_one(
                {"user_id": user_id},
                {"$set": {"is_blocked": blocked}},
            )

        await asyncio.to_thread(_run)

    async def get_stats(self) -> dict[str, int]:
        def _run() -> dict[str, int]:
            tasks_total = self._tasks.count_documents({})
            tasks_enabled = self._tasks.count_documents({"enabled": True})
            links_total = self._links.count_documents({})
            agg = list(
                self._links.aggregate(
                    [{"$group": {"_id": None, "total": {"$sum": "$unlock_count"}}}]
                )
            )
            total_unlocks = int(agg[0]["total"]) if agg else 0
            users_total = self._users.count_documents({})
            users_active = self._users.count_documents({"is_blocked": {"$ne": True}})
            return {
                "tasks_total": tasks_total,
                "tasks_enabled": tasks_enabled,
                "links_total": links_total,
                "total_unlocks": total_unlocks,
                "users_total": users_total,
                "users_active": users_active,
            }

        return await asyncio.to_thread(_run)


def create_storage(config: Config) -> StorageBackend:
    if config.mongodb_uri:
        return MongoStorage(config.mongodb_uri, config.mongodb_db_name)
    return SQLiteStorage(config.sqlite_path)
