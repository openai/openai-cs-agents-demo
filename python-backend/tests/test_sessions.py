"""Adversarial HTTP checks. Use the real ChatKit protocol without calling a model."""

import asyncio
import json
import time

import pytest
from agents.tracing.provider import DefaultTraceProvider
from chatkit.store import NotFoundError
from fastapi.testclient import TestClient

import main
from chat_requests import MAX_BODY_BYTES, MAX_MESSAGE_CHARS
from server import AirlineServer
from sqlite_store import Database, SQLiteStore

URL = "http://127.0.0.1:8103"
BOOTSTRAP = "/chatkit/bootstrap"
MESSAGE = {
    "content": [{"type": "input_text", "text": "Synthetic test"}],
    "attachments": [],
    "inference_options": {},
}


@pytest.fixture(autouse=True)
def isolated_sessions(monkeypatch):
    monkeypatch.setattr(main, "database", Database())


def rows(sql, *params):
    return asyncio.run(main.database.query(sql, *params))


def session_for(client):
    owner = main.owner_id(client.cookies[main.SESSION_COOKIE])
    return main.Session(time.monotonic() + 60, AirlineServer(SQLiteStore(main.database, owner)))


async def synthetic_session():
    owner = main.owner_id("synthetic")
    await main.database.query("INSERT INTO sessions VALUES (?, ?)", owner, time.time() + 60)
    return main.Session(time.monotonic() + 60, AirlineServer(SQLiteStore(main.database, owner)))


def busy(session):
    try:
        with session.writer():
            return False
    except main.HTTPException as exc:
        assert exc.status_code == 429
        return True


@pytest.fixture
def client():
    with TestClient(main.app, base_url=URL) as browser:
        yield browser


def chat(browser, operation, **params):
    return browser.post("/chatkit", json={"type": operation, "params": params})


def test_only_session_owner_can_access_thread(client):
    owner = client.get(BOOTSTRAP)
    thread_id = owner.json()["thread_id"]
    params = {"thread_id": thread_id}
    assert owner.headers["cache-control"] == "no-store"
    cookie = owner.headers["set-cookie"].lower()
    assert all(
        flag in cookie for flag in ("httponly", "samesite=strict", "path=/chatkit", "max-age=")
    )
    with TestClient(main.app, base_url=URL) as other:
        assert other.get("/chatkit/state", params=params).status_code == 401
        assert chat(other, "threads.list").status_code == 401
        other_id = other.get(BOOTSTRAP).json()["thread_id"]
        for path in ("/chatkit/state", "/chatkit/state/stream"):
            assert other.get(path, params=params).status_code == 404
        for op, extra in (
            ("threads.get_by_id", {}),
            ("threads.update", {"title": "tampered"}),
            ("threads.delete", {}),
            ("items.list", {}),
            ("threads.add_user_message", {"input": MESSAGE}),
        ):
            assert chat(other, op, **params, **extra).status_code == 404
        assert [thread["id"] for thread in chat(other, "threads.list").json()["data"]] == [other_id]

    assert client.get("/chatkit/state", params=params).json() == owner.json()
    assert chat(client, "items.list", **params).json()["data"] == []
    assert chat(client, "threads.update", **params, title="owner").json()["title"] == "owner"
    assert chat(client, "threads.delete", **params).status_code == 200
    assert client.get("/chatkit/state", params=params).status_code == 404
    assert chat(client, "threads.list").json()["data"] == []


def test_forged_cookie_expiry_and_capacity(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_SESSIONS", 1)
    monkeypatch.setattr(main, "MAX_THREADS", 1)
    client.cookies.set(main.SESSION_COOKIE, "forged", path="/chatkit", domain="127.0.0.1")
    assert chat(client, "threads.list").status_code == 401
    first = client.get(BOOTSTRAP).json()["thread_id"]
    assert not rows("SELECT 1 FROM sessions WHERE owner = ?", main.owner_id("forged"))
    second = client.get(BOOTSTRAP).json()["thread_id"]
    assert first != second
    assert chat(client, "items.list", thread_id=first).status_code == 404
    assert not rows("SELECT 1 FROM threads WHERE id = ?", first)
    with TestClient(main.app, base_url=URL) as other:
        assert other.get(BOOTSTRAP).status_code == 429
    rows("UPDATE sessions SET expires = 0")
    assert chat(client, "threads.list").status_code == 401
    assert not rows("SELECT * FROM sessions")
    assert client.get(BOOTSTRAP).status_code == 200
    assert chat(client, "threads.get_by_id", thread_id=second).status_code == 404


def test_reject_host_origin_and_simple_cross_site_requests(client):
    for headers in (
        {"Origin": "null"},
        {"Origin": "https://attacker.example"},
        {"Origin": "http://localhost:65530"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ):
        assert client.get(BOOTSTRAP, headers=headers).status_code == 403
        assert client.post("/chatkit", headers=headers, content="{}").status_code == 403
    assert client.get(BOOTSTRAP, headers={"Host": "attacker.example"}).status_code == 400
    assert not rows("SELECT * FROM sessions")
    origin = {"Origin": f"http://localhost:{main.UI_PORT}", "Sec-Fetch-Site": "same-origin"}
    response = client.get(BOOTSTRAP, headers=origin)
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    assert DefaultTraceProvider().is_disabled()


def test_malformed_or_unsupported_input_never_reaches_runner(client):
    thread_id = client.get(BOOTSTRAP).json()["thread_id"]
    headers = {"Content-Type": "application/json"}
    assert client.post("/chatkit", content="{}").status_code == 415
    for body in (
        b"garbage",
        b"[]",
        b'{"params":{}}',
        b'{"type":"threads.list","type":"threads.list","params":{}}',
        b'{"type":"threads.list","params":{"limit":"2"}}',
        b"[" * 2000,
    ):
        assert client.post("/chatkit", headers=headers, content=body).status_code == 400
    chunks = iter([b" " * MAX_BODY_BYTES, b" "])
    assert client.post("/chatkit", headers=headers, content=chunks).status_code == 413
    for op in (
        "threads.retry_after_item",
        "threads.add_client_tool_output",
        "threads.custom_action",
        "attachments.create",
        "input.transcribe",
    ):
        assert chat(client, op, thread_id=thread_id).status_code == 400
    for limit in (0, -1, 101):
        assert chat(client, "items.list", thread_id=thread_id, limit=limit).status_code == 400
    for change in (
        {"content": []},
        {"content": [{"type": "input_text", "text": " "}]},
        {"attachments": ["atc_forged"]},
        {"inference_options": {"model": "override"}},
        {"inference_options": {"tool_choice": {"id": "cancel_flight"}}},
    ):
        assert chat(client, "threads.create", input=MESSAGE | change).status_code == 400
    long = [{"type": "input_text", "text": "x" * (MAX_MESSAGE_CHARS // 2 + 1)}] * 2
    assert chat(client, "threads.create", input=MESSAGE | {"content": long}).status_code == 413
    assert not rows("SELECT * FROM runs")


def test_chat_stream_limits_and_cleanup(client, monkeypatch):
    async def synthetic_reply(self, thread, input_user_message, context):
        assert busy(session)
        if False:
            yield

    monkeypatch.setattr(AirlineServer, "respond", synthetic_reply)
    monkeypatch.setattr(main, "MAX_RUNS_PER_MINUTE", 2)
    monkeypatch.setattr(main, "MAX_ITEMS", 1)
    thread_id = client.get(BOOTSTRAP).json()["thread_id"]
    session = session_for(client)
    params = {"thread_id": thread_id, "input": MESSAGE}
    with session.writer():
        assert chat(client, "threads.add_user_message", **params).status_code == 429
        assert chat(client, "threads.delete", thread_id=thread_id).status_code == 409
    response = chat(client, "threads.add_user_message", **params)
    assert response.status_code == 200 and "Synthetic test" in response.text
    assert "no-transform" in response.headers["cache-control"]
    assert not busy(session)
    assert chat(client, "threads.add_user_message", **params).status_code == 429
    assert "thread.created" in chat(client, "threads.create", input=MESSAGE).text
    assert chat(client, "threads.create", input=MESSAGE).status_code == 429


def test_failed_turn_ends_with_a_safe_error_and_releases_the_session(client, monkeypatch):
    from agents import Runner

    def unavailable(*args, **kwargs):
        raise RuntimeError("private failure")

    monkeypatch.setattr(Runner, "run_streamed", unavailable)
    thread_id = client.get(BOOTSTRAP).json()["thread_id"]
    response = chat(client, "threads.add_user_message", thread_id=thread_id, input=MESSAGE)
    events = [
        json.loads(line.removeprefix("data:"))
        for line in response.text.splitlines()
        if line.startswith("data:")
    ]
    assert events[-1]["type"] == "error"
    assert events[-1]["allow_retry"] is False
    assert "private failure" not in response.text
    assert not busy(session_for(client))


def test_state_stream_expires_and_releases_bounded_listener(monkeypatch):
    async def exercise():
        session = await synthetic_session()
        server = session.server
        with pytest.raises(NotFoundError):
            await server.store.load_thread_items("missing", None, 20, "asc", {})
        assert not (await server.store.load_threads(10, None, "asc", {})).data
        thread = await server.ensure_thread(None, {})
        subscription = main.subscribe(thread.id, session)
        assert await anext(subscription) is server
        with pytest.raises(main.HTTPException) as error:
            await anext(main.subscribe(thread.id, session))
        assert error.value.status_code == 429
        assert await server.store.has_listeners(thread.id)
        session.expires = time.monotonic()
        response = await main.chatkit_state_stream(thread.id, session, server)
        assert "no-transform" in response.headers["cache-control"]
        sent = []

        async def send(message):
            sent.append(message)

        await response.stream_response(send)
        assert not any(event.get("body") for event in sent)
        await subscription.aclose()
        assert not await server.store.has_listeners(thread.id)

    monkeypatch.setattr(main, "MAX_LISTENERS", 1)
    asyncio.run(exercise())


def test_next_proxy_validates_original_host_even_on_get(client):
    assert client.get("/health", headers={"sec-fetch-site": "none"}).status_code == 200
    for host in ("localhost", "127.0.0.1", "[::1]"):
        ui = f"{host}:{main.UI_PORT}"
        headers = {
            "x-forwarded-host": ui,
            "origin": f"http://{ui}",
            "sec-fetch-site": "same-origin",
        }
        assert client.get(BOOTSTRAP, headers=headers).status_code == 200
    valid = f"localhost:{main.UI_PORT}"
    for headers in (
        [("x-forwarded-host", "attacker.example")],
        [("x-forwarded-host", "127.0.0.1:1")],
        [("x-forwarded-host", valid), ("x-forwarded-host", "attacker.example")],
        [("x-forwarded-host", valid), ("origin", f"http://127.0.0.1:{main.UI_PORT}")],
        [("sec-fetch-site", "same-origin"), ("sec-fetch-site", "same-site")],
        [("origin", f"http://{valid}"), ("origin", "null")],
    ):
        assert client.get(BOOTSTRAP, headers=headers).status_code == 403
        assert client.post("/chatkit", headers=headers, content="{}").status_code == 403


def test_wrong_thread_and_item_cursors_never_restart_pagination(client, monkeypatch):
    async def no_reply(self, thread, input_user_message, context):
        if False:
            yield

    monkeypatch.setattr(AirlineServer, "respond", no_reply)
    first = client.get(BOOTSTRAP).json()["thread_id"]
    second = client.get(BOOTSTRAP).json()["thread_id"]
    chat(client, "threads.add_user_message", thread_id=first, input=MESSAGE)
    item = chat(client, "items.list", thread_id=first).json()["data"][0]["id"]
    assert chat(client, "items.list", thread_id=first, after=item).json()["data"] == []
    assert chat(client, "items.list", thread_id=second, after=item).status_code == 404
    with TestClient(main.app, base_url=URL) as other:
        foreign = other.get(BOOTSTRAP).json()["thread_id"]
        assert chat(other, "items.list", thread_id=foreign, after=item).status_code == 404
        assert chat(other, "threads.list", after=first).status_code == 404
        assert (
            chat(other, "threads.retry_after_item", thread_id=first, item_id=item).status_code
            == 400
        )
    assert chat(client, "items.list", thread_id=first).json()["data"][0]["id"] == item


def test_bad_unicode_and_quotes_do_not_charge_or_evict(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_THREADS", 1)
    thread_id = client.get(BOOTSTRAP).json()["thread_id"]
    for op, params in (
        (
            "threads.create",
            {"input": MESSAGE | {"content": [{"type": "input_text", "text": "\ud800"}]}},
        ),
        ("threads.update", {"thread_id": thread_id, "title": "\ud800"}),
        ("threads.list", {"after": "\ud800"}),
    ):
        body = json.dumps({"type": op, "params": params})
        assert (
            client.post(
                "/chatkit", content=body, headers={"content-type": "application/json"}
            ).status_code
            == 400
        )
    assert (
        chat(
            client, "threads.create", input=MESSAGE | {"quoted_text": "x" * MAX_MESSAGE_CHARS}
        ).status_code
        == 413
    )
    assert not rows("SELECT * FROM runs")
    assert chat(client, "threads.get_by_id", thread_id=thread_id).status_code == 200


def test_stalled_and_interrupted_uploads_release_the_request(monkeypatch):
    async def exercise():
        session = await synthetic_session()

        async def disconnect():
            return {"type": "http.disconnect"}

        async def stall():
            await asyncio.Event().wait()

        for receive in (disconnect, stall):
            request = main.Request(
                {"type": "http", "headers": [(b"content-type", b"application/json")]}, receive
            )
            with pytest.raises(main.HTTPException) as error:
                await asyncio.wait_for(anext(main.process_operation(request, session)), timeout=1)
            assert error.value.status_code == 408
            assert not busy(session)

    monkeypatch.setattr(main, "UPLOAD_SECONDS", 0)
    asyncio.run(exercise())


def test_thread_cap_includes_pending_chatkit_create(client, monkeypatch):
    async def exercise():
        session = session_for(client)

        async def receive():
            payload = {"type": "threads.create", "params": {"input": MESSAGE}}
            return {"type": "http.request", "body": json.dumps(payload).encode()}

        request = main.Request(
            {"type": "http", "headers": [(b"content-type", b"application/json")]}, receive
        )
        pending = main.process_operation(request, session)
        await anext(pending)  # Thread allocation is deferred until the stream starts.
        try:
            with pytest.raises(main.HTTPException) as error:
                session.writer()
            assert error.value.status_code == 429
        finally:
            await pending.aclose()
        assert not busy(session)
        with session.writer():
            await session.reserve(create=True, run=False)

    monkeypatch.setattr(main, "MAX_THREADS", 2)
    client.get(BOOTSTRAP)
    asyncio.run(exercise())


async def stream_request(session, thread_id, send, *, post=False, disconnect=None):
    # ASGI 2.4 signals disconnect with an OSError on send. Exercise the actual
    # response and dependency cleanup, including failures before the first byte.
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4" if disconnect is None else "2.3"},
        "http_version": "1.1",
        "scheme": "http",
        "method": "POST" if post else "GET",
        "path": "/chatkit" if post else "/chatkit/state/stream",
        "query_string": f"thread_id={thread_id}".encode(),
        "headers": [
            (b"host", b"127.0.0.1:8103"),
            (b"cookie", b"airline_demo=synthetic"),
            (b"content-type", b"application/json"),
        ],
    }

    received = False

    async def receive():
        nonlocal received
        if received:
            # Uvicorn implements ASGI 2.3. Starlette cancels the writer on disconnect.
            assert disconnect is not None
            await disconnect.wait()
            return {"type": "http.disconnect"}
        received = True
        payload = {
            "type": "threads.add_user_message",
            "params": {"thread_id": thread_id, "input": MESSAGE},
        }
        return {"type": "http.request", "body": json.dumps(payload).encode()}

    await asyncio.wait_for(main.app(scope, receive, send), timeout=2)


@pytest.mark.parametrize("part", ["start", "body"])
def test_interrupted_state_stream_releases_reservation(monkeypatch, part):
    async def exercise():
        session = await synthetic_session()
        thread = await session.server.ensure_thread(None, {})

        async def fail(message):
            if message["type"] == f"http.response.{part}":
                if part == "body":
                    assert message["body"].endswith(b"\n\n")
                raise BrokenPipeError

        with pytest.raises(main.ClientDisconnect):
            await stream_request(session, thread.id, fail)
        assert not await session.server.store.has_listeners(thread.id)

    asyncio.run(exercise())


def test_timed_out_turn_is_rolled_back_before_browser_refresh(monkeypatch):
    async def stalled_reply(self, thread, input_user_message, context):
        state = await self._state_for_thread(thread.id)
        context["runner_checkpoint"] = (thread.id, state.serialize())
        state.context.seat_number = "15A"
        async for update in self._publish(thread.id, state, []):
            yield update
        await asyncio.Event().wait()

    async def exercise():
        session = await synthetic_session()
        thread = await session.server.ensure_thread(None, {})
        seats = []

        async def send(message):
            # ChatKit refreshes the runner panel as soon as the response ends.
            if message["type"] == "http.response.body":
                state = await session.server.snapshot(thread.id, {})
                seats.append(state["context"]["seat_number"])

        await stream_request(session, thread.id, send, post=True)
        assert "15A" in seats
        assert seats[-1] is None

    monkeypatch.setattr(AirlineServer, "respond", stalled_reply)
    monkeypatch.setattr(main, "RUN_SECONDS", 0.2)
    asyncio.run(exercise())


@pytest.mark.parametrize(
    "stop", ["timeout", "disconnect", "broken_write", "stalled_write", "uvicorn"]
)
def test_interrupted_chat_stops_background_work_before_reuse(monkeypatch, stop):
    from agents import Runner
    from chatkit.types import ClientEffectEvent

    async def exercise():
        session = await synthetic_session()
        thread = await session.server.ensure_thread(None, {})
        started = asyncio.Event()
        release = asyncio.Event()
        stopped = asyncio.Event()
        drained = asyncio.Event()

        class SyntheticRun:
            new_items = ()
            is_complete = False

            def __init__(self, agent, inputs, context, **kwargs):
                async def work():
                    await release.wait()
                    context.state.seat_number = "1B"

                self.current_agent = agent
                self.worker = asyncio.create_task(work())
                self.context = context

            async def stream_events(self):
                started.set()
                if stop in ("broken_write", "stalled_write"):
                    await self.context.stream(ClientEffectEvent(name="write_probe", data={}))
                await stopped.wait()
                if stop == "uvicorn":
                    # A disconnect can start teardown just before the stream deadline.
                    # Hold the SDK open past that deadline to test both cancellations.
                    await asyncio.sleep(0.1)
                drained.set()
                if False:
                    yield

            def cancel(self):
                assert busy(session)
                self.worker.cancel()
                self.is_complete = True
                stopped.set()

        monkeypatch.setattr(Runner, "run_streamed", SyntheticRun)

        async def send(message):
            if b"write_probe" in message.get("body", b""):
                if stop == "stalled_write":
                    await asyncio.Event().wait()
                raise BrokenPipeError

        if stop in ("timeout", "stalled_write", "uvicorn"):
            monkeypatch.setattr(main, "RUN_SECONDS", 0.05)
        disconnect = started if stop == "uvicorn" else None
        task = asyncio.create_task(
            stream_request(session, thread.id, send, post=True, disconnect=disconnect)
        )
        await asyncio.wait_for(started.wait(), 1)
        if stop == "disconnect":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif stop in ("broken_write", "stalled_write"):
            with pytest.raises(main.ClientDisconnect):
                await task
        else:
            await task
        release.set()
        await asyncio.sleep(0)
        assert stopped.is_set()
        assert drained.is_set()
        assert not busy(session)
        assert (await session.server.snapshot(thread.id, {}))["context"]["seat_number"] is None
        assert not (asyncio.all_tasks() - {asyncio.current_task()})

    asyncio.run(exercise())


def test_guardrail_removes_already_streamed_items(monkeypatch):
    from datetime import datetime

    from agents import (
        GuardrailFunctionOutput,
        InputGuardrailResult,
        InputGuardrailTripwireTriggered,
        Runner,
    )
    from chatkit.types import AssistantMessageContent, AssistantMessageItem, ThreadItemDoneEvent

    async def exercise():
        session = await synthetic_session()
        thread = await session.server.ensure_thread(None, {})
        delivered = asyncio.Event()
        events = []

        class LateTripwire:
            new_items = ()

            def __init__(self, agent, inputs, context, **kwargs):
                self.current_agent = agent
                self.context = context
                self.input_guardrail_results = []

            async def stream_events(self):
                item = AssistantMessageItem(
                    id="partial",
                    thread_id=thread.id,
                    created_at=datetime.now(),
                    content=[AssistantMessageContent(text="Synthetic partial response")],
                )
                await self.context.stream(ThreadItemDoneEvent(item=item))
                await delivered.wait()
                failed = InputGuardrailResult(
                    guardrail=self.current_agent.input_guardrails[0],
                    output=GuardrailFunctionOutput(output_info=None, tripwire_triggered=True),
                )
                self.input_guardrail_results.append(failed)
                raise InputGuardrailTripwireTriggered(failed)
                if False:
                    yield

            def cancel(self):
                pass

        async def send(message):
            if body := message.get("body"):
                event = json.loads(body.removeprefix(b"data: "))
                events.append(event)
                if event.get("item", {}).get("id") == "partial":
                    delivered.set()

        monkeypatch.setattr(Runner, "run_streamed", LateTripwire)
        await stream_request(session, thread.id, send, post=True)
        assert any(e["type"] == "thread.item.removed" and e["item_id"] == "partial" for e in events)
        items = await session.server.store.load_thread_items(thread.id, None, 10, "asc", {})
        assert all(item.id != "partial" for item in items.data)
        refusal = items.data[-1]
        assert isinstance(refusal, AssistantMessageItem)
        assert "airline travel" in refusal.content[0].text
        snapshot = await session.server.snapshot(thread.id, {})
        assert [check["passed"] for check in snapshot["guardrails"]] == [False]
        assert not (asyncio.all_tasks() - {asyncio.current_task()})

    asyncio.run(exercise())
