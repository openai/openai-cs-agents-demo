"""One SQLite connection per worker. Every ChatKit store belongs to one browser."""

import sqlite3
from collections.abc import AsyncGenerator, Callable, Iterable
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, TypeVar
from uuid import uuid4
from weakref import finalize

from anyio import CancelScope
from chatkit.store import NotFoundError, Store
from chatkit.types import Attachment, Page, ThreadItem, ThreadMetadata
from filelock import FileLock, Timeout
from pydantic import TypeAdapter
from starlette.concurrency import run_in_threadpool

Context = dict[str, Any]
T = TypeVar("T")
_ITEM = TypeAdapter(ThreadItem)
_ATTACHMENT = TypeAdapter(Attachment)
_SAVE_ITEM = (
    "INSERT INTO items(owner, thread_id, id, created, data) VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT(owner, thread_id, id) DO UPDATE SET data = excluded.data"
)


class ThreadInUse(Exception):
    pass


class Database:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self._lock = Lock()
        self.shared = path != ":memory:"
        self._temp = None if self.shared else TemporaryDirectory()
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
            CREATE TABLE IF NOT EXISTS previews (
                owner TEXT, thread_id TEXT, state BLOB NOT NULL,
                PRIMARY KEY (owner, thread_id),
                FOREIGN KEY (owner, thread_id) REFERENCES threads(owner, id) ON DELETE CASCADE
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

    @asynccontextmanager
    async def pending_turn(
        self, thread_id: str, context: Context
    ) -> AsyncGenerator[Iterable[tuple], None]:
        # A session has one writer. Clear abandoned previews before reusing the
        # publisher lock. In-memory previews disappear with their process.
        if self.database.shared:
            await self._query("DELETE FROM previews WHERE owner = ?")
        lock = self.database.session_lock(f"{self.owner}-preview")
        with lock if self.database.shared else nullcontext():
            context["runner_outputs"] = {}
            try:
                yield context["runner_outputs"].values()
            except BaseException:
                with CancelScope(shield=True):
                    await self.discard_preview(thread_id)
                raise
            finally:
                context.pop("runner_outputs")

    async def load_state(self, thread_id: str, *, live: bool = True) -> bytes | None:
        sql = (
            "SELECT t.state, p.state FROM threads t LEFT JOIN previews p "
            "ON p.owner = t.owner AND p.thread_id = t.id WHERE t.owner = ? AND t.id = ?"
        )
        rows = await self._query(sql, thread_id)
        if not rows:
            raise NotFoundError("Thread not found")
        committed, preview = rows[0]
        if not live or preview is None:
            return committed
        if not self.database.shared:
            return preview

        def read_live(db: sqlite3.Connection):
            # Serialize probes so readers cannot mistake each other for the
            # publisher, or pair an abandoned row with a new publisher's lock.
            row = db.execute(sql, (self.owner, thread_id)).fetchone()
            if not row:
                raise NotFoundError("Thread not found")
            saved, current = row
            if current is not None:
                try:
                    with self.database.session_lock(f"{self.owner}-preview"):
                        db.execute("DELETE FROM previews WHERE owner = ?", (self.owner,))
                except Timeout:
                    return current
            return saved

        return await self.database.transaction(read_live)

    async def preview_state(self, thread_id: str, state: bytes) -> None:
        await self._query("INSERT OR REPLACE INTO previews VALUES (?, ?, ?)", thread_id, state)

    async def discard_preview(self, thread_id: str) -> None:
        await self._query("DELETE FROM previews WHERE owner = ? AND thread_id = ?", thread_id)

    async def save_state(self, thread_id: str, state: bytes, outputs: Iterable[tuple] = ()) -> None:
        # Commit ChatKit output, bookings and model history together after delivery.
        def commit(db: sqlite3.Connection):
            db.executemany(_SAVE_ITEM, outputs)
            db.execute(
                "UPDATE threads SET state = ? WHERE owner = ? AND id = ?",
                (state, self.owner, thread_id),
            )
            db.execute(
                "DELETE FROM previews WHERE owner = ? AND thread_id = ?", (self.owner, thread_id)
            )

        await self.database.transaction(commit)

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
        await self.save_item(thread_id, item, context)

    async def save_item(self, thread_id: str, item: ThreadItem, context: Context) -> None:
        row = (self.owner, thread_id, item.id, item.created_at.timestamp(), item.model_dump_json())
        if "runner_outputs" in context:
            context["runner_outputs"][item.id] = row
            return
        await self.database.query(_SAVE_ITEM, *row)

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
        if "runner_outputs" in context:
            context["runner_outputs"].pop(item_id, None)
            return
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
