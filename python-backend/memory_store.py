"""Keep the in-memory store available to callers that need an isolated demo."""

from sqlite_store import SQLiteStore


class MemoryStore(SQLiteStore):
    def __init__(self) -> None:
        super().__init__()
