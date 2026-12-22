"""One SQLite connection per worker. Every ChatKit store belongs to one browser."""

import sqlite3
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, TypeVar
from uuid import uuid4
from weakref import finalize

from chatkit.store import NotFoundError, Store
from chatkit.types import Attachment, Page, ThreadItem, ThreadMetadata
from filelock import FileLock, Timeout
from pydantic import TypeAdapter
from starlette.concurrency import run_in_threadpool

Context = dict[str, Any]
T = TypeVar("T")
_ITEM = TypeAdapter(ThreadItem)
_ATTACHMENT = TypeAdapter(Attachment)


class ThreadInUse(Exception):
    pass


class Database:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self._lock = Lock()
        self._temp = TemporaryDirectory() if path == ":memory:" else None
        self._lock_dir = Path(self._temp.name if self._temp else f"{path}.locks")
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        finalize(self, self._db.close)
        self._db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS sessions (owner TEXT PRIMARY KEY, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS runs (started REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS threads (
                owner TEXT REFERENCES sessions(owner) ON DELETE CASCADE,
                id TEXT, created REAL, metadata TEXT NOT NULL, state BLOB,
                PRIMARY KEY (owner, id)
            );
            CREATE TABLE IF NOT EXISTS listeners (
                id TEXT PRIMARY KEY, owner TEXT, thread_id TEXT,
                FOREIGN KEY (owner, thread_id) REFERENCES threads(owner, id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS items (
                owner TEXT, thread_id TEXT, id TEXT, created REAL, data TEXT NOT NULL,
                PRIMARY KEY (owner, thread_id, id),
                FOREIGN KEY (owner, thread_id) REFERENCES threads(owner, id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS attachments (
                owner TEXT REFERENCES sessions(owner) ON DELETE CASCADE,
                id TEXT, data TEXT NOT NULL, PRIMARY KEY (owner, id)
            );
        """)

    def session_lock(self, owner: str) -> FileLock:
        # One writer per browser, released by the OS if a worker exits mid-stream.
        return FileLock(self._lock_dir / owner, timeout=0)

    def active_listeners(self, db: sqlite3.Connection, owner: str) -> list[str]:
        # Called inside a write transaction. Each subscription holds its own OS
        # lock for the lifetime of the response. A worker exit releases the lock
        # even if its finally block never ran.
        active = []
        rows = db.execute("SELECT id, thread_id FROM listeners WHERE owner = ?", (owner,))
        for key, thread_id in rows.fetchall():
            try:
                with self.session_lock(key):
                    db.execute("DELETE FROM listeners WHERE id = ?", (key,))
            except Timeout:
                active.append(thread_id)
        return active

    def _run(self, fn: Callable[[sqlite3.Connection], T], write: bool) -> T:
        with self._lock, self._db:
            if write:
                self._db.execute("BEGIN IMMEDIATE")
            return fn(self._db)

    async def transaction(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        # Only short database operations hold the write lock. Never wait for
        # another worker's transaction on the event loop.
        return await run_in_threadpool(self._run, fn, True)

    async def query(self, sql: str, *params: Any) -> list[tuple]:
        return await run_in_threadpool(
            self._run, lambda db: db.execute(sql, params).fetchall(), False
        )


class SQLiteStore(Store[Context]):
    def __init__(self, database: Database | None = None, owner: str = "local") -> None:
        self.database = database or Database()
        self.owner = owner
        if database is None:
            # Standalone AirlineServer instances get an isolated in-memory session.
            self.database._db.execute("INSERT INTO sessions VALUES (?, ?)", (owner, float("inf")))

    async def _query(self, sql: str, *params: Any) -> list[tuple]:
        return await self.database.query(sql, self.owner, *params)

    def generate_thread_id(self, context: Context) -> str:
        return f"thr_{uuid4().hex}"

    async def load_state(self, thread_id: str) -> bytes | None:
        rows = await self._query("SELECT state FROM threads WHERE owner = ? AND id = ?", thread_id)
        if not rows:
            raise NotFoundError("Thread not found")
        return rows[0][0]

    async def save_state(self, thread_id: str, state: bytes) -> None:
        await self.database.query(
            "UPDATE threads SET state = ? WHERE owner = ? AND id = ?", state, self.owner, thread_id
        )

    async def restore_turn(self, thread_id: str, state: bytes, output_ids: set[str]) -> None:
        # ChatKit saves completed items before delivering them to the client.
        # Roll them back together with the booking and runner history.
        def restore(db: sqlite3.Connection):
            db.executemany(
                "DELETE FROM items WHERE owner = ? AND thread_id = ? AND id = ?",
                [(self.owner, thread_id, item_id) for item_id in output_ids],
            )
            db.execute(
                "UPDATE threads SET state = ? WHERE owner = ? AND id = ?",
                (state, self.owner, thread_id),
            )

        await self.database.transaction(restore)

    async def load_thread(self, thread_id: str, context: Context) -> ThreadMetadata:
        rows = await self._query(
            "SELECT metadata FROM threads WHERE owner = ? AND id = ?", thread_id
        )
        if not rows:
            raise NotFoundError("Thread not found")
        return ThreadMetadata.model_validate_json(rows[0][0])

    async def save_thread(self, thread: ThreadMetadata, context: Context) -> None:
        await self._query(
            "INSERT INTO threads(owner, id, created, metadata) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(owner, id) DO UPDATE SET metadata = excluded.metadata",
            thread.id,
            thread.created_at.timestamp(),
            thread.model_dump_json(exclude={"items"}),
        )

    async def has_listeners(self, thread_id: str) -> bool:
        return await self.database.transaction(
            lambda db: thread_id in self.database.active_listeners(db, self.owner)
        )

    async def item_count(self, thread_id: str) -> int:
        rows = await self._query(
            "SELECT count(*) FROM items WHERE owner = ? AND thread_id = ?", thread_id
        )
        return rows[0][0]

    async def delete_thread(self, thread_id: str, context: Context) -> None:
        def delete(db: sqlite3.Connection):
            if thread_id in self.database.active_listeners(db, self.owner):
                raise ThreadInUse
            if not db.execute(
                "DELETE FROM threads WHERE owner = ? AND id = ?", (self.owner, thread_id)
            ).rowcount:
                raise NotFoundError("Thread not found")

        await self.database.transaction(delete)

    async def load_threads(
        self, limit: int, after: str | None, order: str, context: Context
    ) -> Page[ThreadMetadata]:
        rows = await self._query(
            "SELECT id, metadata FROM threads WHERE owner = ? ORDER BY created, rowid"
        )
        return _page(rows, limit, after, order, ThreadMetadata.model_validate_json)

    async def load_thread_items(
        self, thread_id: str, after: str | None, limit: int, order: str, context: Context
    ) -> Page[ThreadItem]:
        await self.load_thread(thread_id, context)
        rows = await self._query(
            "SELECT id, data FROM items WHERE owner = ? AND thread_id = ? ORDER BY created, rowid",
            thread_id,
        )
        return _page(rows, limit, after, order, _ITEM.validate_json)

    async def add_thread_item(self, thread_id: str, item: ThreadItem, context: Context) -> None:
        if "runner_checkpoint" in context:
            context.setdefault("runner_output_ids", set()).add(item.id)
        await self.save_item(thread_id, item, context)

    async def save_item(self, thread_id: str, item: ThreadItem, context: Context) -> None:
        await self._query(
            "INSERT INTO items(owner, thread_id, id, created, data) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(owner, thread_id, id) DO UPDATE SET data = excluded.data",
            thread_id,
            item.id,
            item.created_at.timestamp(),
            item.model_dump_json(),
        )

    async def load_item(self, thread_id: str, item_id: str, context: Context) -> ThreadItem:
        rows = await self._query(
            "SELECT data FROM items WHERE owner = ? AND thread_id = ? AND id = ?",
            thread_id,
            item_id,
        )
        if not rows:
            raise NotFoundError("Item not found")
        return _ITEM.validate_json(rows[0][0])

    async def delete_thread_item(self, thread_id: str, item_id: str, context: Context) -> None:
        await self._query(
            "DELETE FROM items WHERE owner = ? AND thread_id = ? AND id = ?", thread_id, item_id
        )

    async def save_attachment(self, attachment: Attachment, context: Context) -> None:
        await self._query(
            "INSERT OR REPLACE INTO attachments(owner, id, data) VALUES (?, ?, ?)",
            attachment.id,
            attachment.model_dump_json(),
        )

    async def load_attachment(self, attachment_id: str, context: Context) -> Attachment:
        rows = await self._query(
            "SELECT data FROM attachments WHERE owner = ? AND id = ?", attachment_id
        )
        if not rows:
            raise NotFoundError("Attachment not found")
        return _ATTACHMENT.validate_json(rows[0][0])

    async def delete_attachment(self, attachment_id: str, context: Context) -> None:
        await self._query("DELETE FROM attachments WHERE owner = ? AND id = ?", attachment_id)


def _page(rows, limit, after, order, decode):
    # The session caps bound these lists. Only decode the requested page.
    if order == "desc":
        rows.reverse()
    if after is not None:
        start = next((i + 1 for i, (key, _) in enumerate(rows) if key == after), None)
        if start is None:
            raise NotFoundError("Cursor not found")
        rows = rows[start:]
    more = len(rows) > limit
    data = [decode(value) for _, value in rows[:limit]]
    return Page(data=data, has_more=more, after=data[-1].id if more and data else None)
