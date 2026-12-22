from __future__ import annotations as _annotations

import asyncio
import json
import os
import secrets
import sqlite3
import time
from collections.abc import AsyncGenerator, AsyncIterable
from contextlib import nullcontext
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Annotated, Any
from urllib.parse import urlsplit

from anyio import CancelScope, fail_after
from chatkit.server import NonStreamingResult, StreamingResult
from chatkit.store import NotFoundError
from chatkit.types import (
    ThreadsCreateReq,
    ThreadsDeleteReq,
    ThreadsUpdateReq,
    is_streaming_req,
)
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from filelock import Timeout
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect
from starlette.types import Message, Send

from airline.agents import (
    baggage_agent,
    booking_cancellation_agent,
    faq_agent,
    flight_information_agent,
    refunds_compensation_agent,
    seat_special_services_agent,
    triage_agent,
)
from airline.context import (
    AirlineAgentChatContext,
    AirlineAgentContext,
    create_initial_context,
    public_context,
)
from chat_requests import read_operation
from server import AirlineServer
from sqlite_store import Database, SQLiteStore, ThreadInUse

# The Agents SDK reads this on the first trace, including nested guardrail runs.
os.environ.setdefault("OPENAI_AGENTS_DISABLE_TRACING", "1")

SESSION_COOKIE = "airline_demo"
SESSION_SECONDS = 3600
MAX_SESSIONS = 32
MAX_THREADS = 8
MAX_ITEMS = 80
MAX_LISTENERS = 4
MAX_RUNS_PER_MINUTE = 30
UI_PORT = int(os.environ.get("DEMO_UI_PORT", "3000"))
UI_HOSTS = {f"{host}:{UI_PORT}" for host in ("localhost", "127.0.0.1", "[::1]")}
UPLOAD_SECONDS = 10
RUN_SECONDS = 180
NO_STORE = {"Cache-Control": "no-store"}


database = Database(os.getenv("CHATKIT_DB_PATH", ":memory:"))
UI_ORIGINS = {host: f"http://{host}" for host in UI_HOSTS}
if origin := os.getenv("DEMO_UI_ORIGIN"):
    public = urlsplit(origin)
    if (
        public.scheme != "https"
        or not public.hostname
        or public.username is not None
        or origin != f"https://{public.netloc}"
    ):
        raise ValueError("DEMO_UI_ORIGIN must be an HTTPS origin without a path")
    UI_ORIGINS[public.netloc] = origin


@dataclass
class Session:
    """Request-local view of a browser session shared by the workers."""

    expires: float
    server: AirlineServer
    context: dict[str, Any] = field(default_factory=dict)

    async def finish_turn(self) -> None:
        # A failed ASGI send can suspend an SDK generator at a yield.
        with CancelScope(shield=True):
            try:
                if stream := self.context.pop("agent_stream", None):
                    await stream.aclose()
            finally:
                await self.server.rollback_pending(self.context)

    def writer(self, status: int = 429):
        store = self.server.store
        try:
            return store.database.session_lock(store.owner).acquire()
        except Timeout as exc:
            raise HTTPException(status, "Session in use") from exc

    async def reserve(self, *, create: bool, run: bool) -> None:
        store = self.server.store
        owner = store.owner

        def claim(db: sqlite3.Connection):
            if run:
                now = time.time()
                db.execute("DELETE FROM runs WHERE started <= ?", (now - 60,))
                if db.execute("SELECT count(*) FROM runs").fetchone()[0] >= MAX_RUNS_PER_MINUTE:
                    raise HTTPException(429, "Too many chat requests")
                db.execute("INSERT INTO runs VALUES (?)", (now,))
            if create:
                threads = db.execute(
                    "SELECT id FROM threads WHERE owner = ? ORDER BY rowid", (owner,)
                ).fetchall()
                if len(threads) >= MAX_THREADS:
                    active = store.database.active_listeners(db, owner)
                    for (thread_id,) in threads:
                        if thread_id not in active:
                            db.execute(
                                "DELETE FROM threads WHERE owner = ? AND id = ?", (owner, thread_id)
                            )
                            return
                    raise HTTPException(429, "Too many active threads")

        await self.server.store.database.transaction(claim)


def check_origin(request: Request) -> None:
    # Next rewrites Host to the backend address, preserving the browser-facing host here.
    forwarded = request.headers.getlist("x-forwarded-host")
    origins = request.headers.getlist("origin")
    sites = request.headers.getlist("sec-fetch-site")
    if len(request.headers.getlist("host")) != 1 or sites not in ([], ["same-origin"]):
        raise HTTPException(403, "Invalid origin")
    if forwarded and (len(forwarded) != 1 or forwarded[0] not in UI_ORIGINS):
        raise HTTPException(403, "Invalid proxy host")
    allowed = {UI_ORIGINS[host] for host in forwarded or UI_ORIGINS}
    if origins and (len(origins) != 1 or origins[0] not in allowed):
        raise HTTPException(403, "Invalid origin")


app = FastAPI()
hosts = ["localhost", "127.0.0.1", "[::1]"]
if backend := os.getenv("DEMO_BACKEND_HOST"):
    if "*" in backend or not backend.strip():
        raise ValueError("DEMO_BACKEND_HOST must name one backend host")
    hosts.append(backend)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)


@app.exception_handler(ThreadInUse)
async def in_use(request: Request, exc: ThreadInUse) -> Response:
    return JSONResponse({"detail": "Thread in use"}, status_code=409, headers=NO_STORE)


@app.exception_handler(NotFoundError)
async def not_found(request: Request, exc: NotFoundError) -> Response:
    return JSONResponse({"detail": "Not found"}, status_code=404, headers=NO_STORE)


def owner_id(token: str) -> str:
    return sha256(token.encode()).hexdigest()


async def lookup_session(request: Request, response: Response | None = None) -> Session | None:
    check_origin(request)
    token = request.cookies.get(SESSION_COOKIE, "")

    def lookup(db: sqlite3.Connection):
        now = time.time()
        db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
        row = db.execute(
            "SELECT expires FROM sessions WHERE owner = ?", (owner_id(token),)
        ).fetchone()
        if row:
            return token, row[0]
        if response is None:
            return None
        if db.execute("SELECT count(*) FROM sessions").fetchone()[0] >= MAX_SESSIONS:
            raise HTTPException(429, "Too many sessions")
        fresh = secrets.token_urlsafe(32)
        expires = now + SESSION_SECONDS
        db.execute("INSERT INTO sessions VALUES (?, ?)", (owner_id(fresh), expires))
        return fresh, expires

    result = await database.transaction(lookup)
    if result is None:
        return None
    current, expires = result
    if response is not None and current != token:
        forwarded = request.headers.get("x-forwarded-host", "")
        response.set_cookie(
            SESSION_COOKIE,
            current,
            max_age=SESSION_SECONDS,
            path="/chatkit",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https"
            or UI_ORIGINS.get(forwarded, "").startswith("https://"),
        )
    # Persist wall-clock expiry across restarts, use a monotonic deadline for streams.
    return Session(
        time.monotonic() + (expires - time.time()),
        AirlineServer(SQLiteStore(database, owner_id(current))),
    )


async def get_session(request: Request) -> Session:
    session = await lookup_session(request)
    if session is None:
        raise HTTPException(401, "Reload to start a session")
    return session


SessionDep = Annotated[Session, Depends(get_session)]


@app.get("/chatkit/bootstrap")
async def chatkit_bootstrap(request: Request, response: Response) -> dict[str, Any]:
    session = await lookup_session(request, response)
    assert session is not None
    response.headers.update(NO_STORE)
    with session.writer():
        await session.reserve(create=True, run=False)
        return await session.server.snapshot(None, {})


async def process_operation(
    request: Request, session: SessionDep
) -> AsyncGenerator[StreamingResult | NonStreamingResult, None]:
    try:
        async with asyncio.timeout(min(UPLOAD_SECONDS, session.expires - time.monotonic())):
            operation, payload = await read_operation(request)
    except (TimeoutError, ClientDisconnect):
        raise HTTPException(408, "Incomplete request") from None
    if session.expires <= time.monotonic():
        raise HTTPException(401, "Session expired")
    server = session.server
    thread_id = getattr(operation.params, "thread_id", None)
    streaming = is_streaming_req(operation)
    editing = isinstance(operation, (ThreadsDeleteReq, ThreadsUpdateReq))
    # Keep the browser's writer slot until the entire stream and SDK cleanup finish.
    with session.writer(409 if editing else 429) if streaming or editing else nullcontext():
        if thread_id is not None:
            await server.store.load_thread(thread_id, {})
            if isinstance(operation, ThreadsUpdateReq) and await server.store.has_listeners(
                thread_id
            ):
                raise HTTPException(409, "Thread in use")
            if streaming and await server.store.item_count(thread_id) >= MAX_ITEMS:
                raise HTTPException(429, "Reload to start a new thread")
        if streaming:
            await session.reserve(create=isinstance(operation, ThreadsCreateReq), run=True)
        try:
            yield await server.process(payload, session.context)
        finally:
            if streaming:
                await session.finish_turn()


class SessionStream(StreamingResponse):
    """Bound the entire send, including waits for the client and buffered chunks."""

    def __init__(self, source: AsyncIterable[str | bytes], session: Session):
        self.session = session
        self.deadline = session.expires
        if isinstance(source, StreamingResult):
            self.deadline = min(session.expires, time.monotonic() + RUN_SECONDS)
        # Prevent the Next proxy from buffering the stream past the session deadline.
        super().__init__(
            source,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
        )

    async def stream_response(self, send: Send) -> None:
        sending = False

        async def send_if_current(message: Message) -> None:
            nonlocal sending
            if message.get("body") and time.monotonic() >= self.deadline:
                raise TimeoutError
            sending = True
            await send(message)
            sending = False
            if message["type"] == "http.response.start" and time.monotonic() >= self.deadline:
                raise TimeoutError

        try:
            # Use the same cancellation scopes as Starlette so the deadline
            # cannot interrupt the converter's shielded disconnect cleanup.
            with fail_after(self.deadline - time.monotonic()):
                await super().stream_response(send_if_current)
        except TimeoutError:
            if sending:
                raise ClientDisconnect from None
            # The browser can refresh the snapshot immediately after the closing write.
            await self.session.finish_turn()
            # A stalled transport must not retain its session on the closing write.
            async with asyncio.timeout(1):
                await send({"type": "http.response.body", "body": b""})


@app.post("/chatkit")
async def chatkit_endpoint(
    result: Annotated[StreamingResult | NonStreamingResult, Depends(process_operation)],
    session: SessionDep,
) -> Response:
    if isinstance(result, StreamingResult):
        return SessionStream(result, session)
    return Response(content=result.json, media_type="application/json", headers=NO_STORE)


@app.get("/chatkit/state")
async def chatkit_state(thread_id: str, session: SessionDep, response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    return await session.server.snapshot(thread_id, {})


async def subscribe(thread_id: str, session: SessionDep) -> AsyncGenerator[AirlineServer, None]:
    store = session.server.store
    # Reuse a bounded set of paths. Unix file locks leave their inode on disk.
    for slot in range(MAX_LISTENERS):
        key = f"{store.owner}-{slot}"
        try:
            claim = store.database.session_lock(key).acquire()
            break
        except Timeout:
            continue
    else:
        raise HTTPException(429, "Too many state streams")

    def listen(db: sqlite3.Connection):
        if not db.execute(
            "SELECT 1 FROM threads WHERE owner = ? AND id = ?", (store.owner, thread_id)
        ).fetchone():
            raise NotFoundError("Thread not found")
        # Holding this slot proves that any previous reservation is abandoned.
        db.execute(
            "INSERT OR REPLACE INTO listeners VALUES (?, ?, ?)", (key, store.owner, thread_id)
        )

    with claim:
        await store.database.transaction(listen)
        try:
            yield session.server
        finally:
            with CancelScope(shield=True):
                await store.database.query("DELETE FROM listeners WHERE id = ?", key)


@app.get("/chatkit/state/stream")
async def chatkit_state_stream(
    thread_id: str, session: SessionDep, server: Annotated[AirlineServer, Depends(subscribe)]
):
    initial = await server.snapshot(thread_id, {})

    async def event_generator():
        # A different worker can publish each turn. Derive the delta from
        # the last snapshot this listener received, including after a rollback.
        previous = initial
        yield f"data: {json.dumps(initial)}\n\n"
        while True:
            await asyncio.sleep(0.5)
            try:
                current = await server.snapshot(thread_id, {})
            except NotFoundError:
                return
            if current != previous:
                # A failed turn can be replaced between polls. Resend a full
                # snapshot in that case, just as on the initial connection.
                count = len(previous["events"])
                if current["events"][:count] != previous["events"]:
                    count = 0
                payload = {**current, "events_delta": current["events"][count:]}
                yield f"data: {json.dumps(payload)}\n\n"
                previous = current

    return SessionStream(event_generator(), session)


@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "healthy"}


__all__ = [
    "AirlineAgentChatContext",
    "AirlineAgentContext",
    "app",
    "baggage_agent",
    "booking_cancellation_agent",
    "create_initial_context",
    "faq_agent",
    "flight_information_agent",
    "public_context",
    "refunds_compensation_agent",
    "seat_special_services_agent",
    "triage_agent",
]
