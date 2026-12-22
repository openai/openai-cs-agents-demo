"""Adversarial HTTP checks. Use the real ChatKit protocol without calling a model."""

import asyncio
import time
from collections import deque

import pytest
from agents.tracing.provider import DefaultTraceProvider
from chatkit.store import NotFoundError
from fastapi.testclient import TestClient

import main
from chat_requests import MAX_BODY_BYTES, MAX_MESSAGE_CHARS
from server import AirlineServer

URL = "http://127.0.0.1:8103"
BOOTSTRAP = "/chatkit/bootstrap"
MESSAGE = {
    "content": [{"type": "input_text", "text": "Synthetic test"}],
    "attachments": [],
    "inference_options": {},
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "_sessions", {})
    monkeypatch.setattr(main, "_run_times", deque())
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
    assert "forged" not in main._sessions
    second = client.get(BOOTSTRAP).json()["thread_id"]
    assert first != second
    assert chat(client, "items.list", thread_id=first).status_code == 404
    session = next(iter(main._sessions.values()))
    assert first not in session.server._state
    with TestClient(main.app, base_url=URL) as other:
        assert other.get(BOOTSTRAP).status_code == 429
    session.expires = time.monotonic() - 1
    assert chat(client, "threads.list").status_code == 401
    assert not main._sessions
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
    assert not main._sessions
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
    assert not main._run_times


def test_chat_stream_limits_and_cleanup(client, monkeypatch):
    async def synthetic_reply(self, thread, input_user_message, context):
        assert next(iter(main._sessions.values())).running
        if False:
            yield

    monkeypatch.setattr(AirlineServer, "respond", synthetic_reply)
    monkeypatch.setattr(main, "MAX_RUNS_PER_MINUTE", 2)
    monkeypatch.setattr(main, "MAX_ITEMS", 1)
    thread_id = client.get(BOOTSTRAP).json()["thread_id"]
    session = next(iter(main._sessions.values()))
    params = {"thread_id": thread_id, "input": MESSAGE}
    session.running = True
    assert chat(client, "threads.add_user_message", **params).status_code == 429
    assert chat(client, "threads.delete", thread_id=thread_id).status_code == 409
    session.running = False
    response = chat(client, "threads.add_user_message", **params)
    assert response.status_code == 200 and "Synthetic test" in response.text
    assert not session.running
    assert chat(client, "threads.add_user_message", **params).status_code == 429
    assert "thread.created" in chat(client, "threads.create", input=MESSAGE).text
    assert chat(client, "threads.create", input=MESSAGE).status_code == 429


def test_state_stream_expires_and_releases_bounded_listener(monkeypatch):
    async def exercise():
        session = main.Session(time.monotonic() + 60)
        server = session.server
        with pytest.raises(NotFoundError):
            await server.store.load_thread_items("missing", None, 20, "asc", {})
        assert not server.store.thread_ids
        thread = await server.ensure_thread(None, {})
        response = await main.chatkit_state_stream(thread.id, session)
        with pytest.raises(main.HTTPException) as error:
            await main.chatkit_state_stream(thread.id, session)
        assert error.value.status_code == 429
        await server._broadcast_state(thread, {})
        await server._broadcast_state(thread, {})
        assert server._listeners[thread.id][0].qsize() == 1
        session.expires = time.monotonic()
        async for event in response.body_iterator:
            assert isinstance(event, str) and event.endswith("\n\n")
        assert session.listeners == 0
        assert not server.has_listeners(thread.id)

    monkeypatch.setattr(main, "MAX_LISTENERS", 1)
    asyncio.run(exercise())
