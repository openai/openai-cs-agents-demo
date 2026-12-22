from __future__ import annotations as _annotations

import asyncio
import json
import os
import secrets
import time
from collections import deque
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Annotated, Any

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
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect

from airline.agents import (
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
NO_STORE = {"Cache-Control": "no-store"}


@dataclass
class Session:
    """Single-process demo. The entire store and runner belong to one browser."""

    expires: float
    server: AirlineServer = field(default_factory=AirlineServer)
    running: bool = False
    listeners: int = 0

    async def make_room(self) -> None:
        ids = self.server.store.thread_ids
        # ChatKit creates a new thread lazily, after it sends the stream headers.
        if len(ids) + int(self.running) < MAX_THREADS:
            return
        for thread_id in ids:
            if not self.running and not self.server.has_listeners(thread_id):
                await self.server.store.delete_thread(thread_id, {})
                self.server.forget_thread(thread_id)
                return
        raise HTTPException(429, "Too many active threads")


_sessions: dict[str, Session] = {}
_run_times: deque[float] = deque()


def check_origin(request: Request) -> None:
    # Next rewrites Host to the backend address, preserving the browser-facing host here.
    forwarded = request.headers.getlist("x-forwarded-host")
    origins = request.headers.getlist("origin")
    sites = request.headers.getlist("sec-fetch-site")
    if len(request.headers.getlist("host")) != 1 or sites not in ([], ["same-origin"]):
        raise HTTPException(403, "Invalid origin")
    if forwarded and (len(forwarded) != 1 or forwarded[0] not in UI_HOSTS):
        raise HTTPException(403, "Invalid proxy host")
    allowed = {f"http://{host}" for host in forwarded or UI_HOSTS}
    if origins and (len(origins) != 1 or origins[0] not in allowed):
        raise HTTPException(403, "Invalid origin")


app = FastAPI()
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])


@app.exception_handler(NotFoundError)
async def not_found(request: Request, exc: NotFoundError) -> Response:
    return JSONResponse({"detail": "Not found"}, status_code=404, headers=NO_STORE)


def lookup_session(request: Request) -> Session | None:
    check_origin(request)
    now = time.monotonic()
    for token, session in list(_sessions.items()):
        if session.expires <= now:
            del _sessions[token]
    return _sessions.get(request.cookies.get(SESSION_COOKIE, ""))


async def get_session(request: Request) -> Session:
    session = lookup_session(request)
    if session is None:
        raise HTTPException(401, "Reload to start a session")
    return session


SessionDep = Annotated[Session, Depends(get_session)]


@app.get("/chatkit/bootstrap")
async def chatkit_bootstrap(request: Request, response: Response) -> dict[str, Any]:
    session = lookup_session(request)
    if session is None:
        if len(_sessions) >= MAX_SESSIONS:
            raise HTTPException(429, "Too many sessions")
        token = secrets.token_urlsafe(32)
        session = Session(time.monotonic() + SESSION_SECONDS)
        _sessions[token] = session
        asyncio.get_running_loop().call_later(SESSION_SECONDS, _sessions.pop, token, None)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_SECONDS,
            path="/chatkit",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )
    response.headers.update(NO_STORE)
    await session.make_room()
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
    if thread_id is not None:
        # The SDK defers streaming reads. Check access before sending HTTP 200.
        await server.store.load_thread(thread_id, {})
        if isinstance(operation, (ThreadsDeleteReq, ThreadsUpdateReq)) and (
            session.running or server.has_listeners(thread_id)
        ):
            raise HTTPException(409, "Thread in use")
        if is_streaming_req(operation) and server.store.item_count(thread_id) >= MAX_ITEMS:
            raise HTTPException(429, "Reload to start a new thread")

    streaming = is_streaming_req(operation)
    if streaming:
        now = time.monotonic()
        while _run_times and _run_times[0] <= now - 60:
            _run_times.popleft()
        if session.running or len(_run_times) >= MAX_RUNS_PER_MINUTE:
            raise HTTPException(429, "Too many chat requests")
        if isinstance(operation, ThreadsCreateReq):
            await session.make_room()
        _run_times.append(now)
        session.running = True

    # A request-scoped yield dependency keeps the slot until the stream closes.
    try:
        result = await server.process(payload, {})
        if isinstance(operation, ThreadsDeleteReq):
            server.forget_thread(operation.params.thread_id)
        yield result
    finally:
        if streaming:
            session.running = False


@app.post("/chatkit")
async def chatkit_endpoint(
    result: Annotated[StreamingResult | NonStreamingResult, Depends(process_operation)],
    session: SessionDep,
) -> Response:
    if isinstance(result, StreamingResult):

        async def events():
            try:
                async with asyncio.timeout(min(180, session.expires - time.monotonic())):
                    async for chunk in result:
                        yield chunk
            except TimeoutError:
                return

        return StreamingResponse(events(), media_type="text/event-stream", headers=NO_STORE)
    return Response(content=result.json, media_type="application/json", headers=NO_STORE)


@app.get("/chatkit/state")
async def chatkit_state(thread_id: str, session: SessionDep, response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    return await session.server.snapshot(thread_id, {})


@app.get("/chatkit/state/stream")
async def chatkit_state_stream(thread_id: str, session: SessionDep):
    server = session.server
    initial = await server.snapshot(thread_id, {})
    if session.listeners >= MAX_LISTENERS:
        raise HTTPException(429, "Too many state streams")
    queue = server.register_listener(thread_id)
    session.listeners += 1

    async def event_generator():
        try:
            async with asyncio.timeout(session.expires - time.monotonic()):
                yield f"data: {json.dumps(initial, default=str)}\n\n"
                while True:
                    data = await queue.get()
                    yield f"data: {data}\n\n"
        except TimeoutError:
            return
        finally:
            server.unregister_listener(thread_id, queue)
            session.listeners -= 1

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=NO_STORE)


@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "healthy"}


__all__ = [
    "AirlineAgentChatContext",
    "AirlineAgentContext",
    "app",
    "booking_cancellation_agent",
    "create_initial_context",
    "faq_agent",
    "flight_information_agent",
    "public_context",
    "refunds_compensation_agent",
    "seat_special_services_agent",
    "triage_agent",
]
