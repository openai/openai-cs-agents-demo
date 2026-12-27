"""Replay the real ChatKit HTTP transport and SDK tools without calling a model."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import AsyncMock, patch

import pytest
from agents import RunConfig, Runner, handoff
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tracing.provider import DefaultTraceProvider
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

import main
from airline.agents import (
    AGENTS,
    baggage_agent,
    booking_cancellation_agent,
    flight_information_agent,
    refunds_compensation_agent,
    seat_special_services_agent,
)
from main import app, chatkit_state_stream
from server import AirlineServer
from sqlite_store import Database, SQLiteStore


@pytest.fixture
def workers(tmp_path, monkeypatch):
    database = tmp_path / "demo.sqlite3"
    first, second = Database(database), Database(database)
    monkeypatch.setattr(main, "database", first)
    with TestClient(app, base_url="http://127.0.0.1:8103") as client:
        yield client, first, second


def message(thread_id, text):
    return {
        "type": "threads.add_user_message",
        "params": {
            "thread_id": thread_id,
            "input": {
                "content": [{"type": "input_text", "text": text}],
                "attachments": [],
                "inference_options": {},
            },
        },
    }


def send(client, thread_id, text, model):
    return stream(client, message(thread_id, text), model)


def test_workers_share_limits_but_never_another_browsers_thread(workers, monkeypatch):
    client, _, second = workers
    monkeypatch.setattr(main, "MAX_RUNS_PER_MINUTE", 1)
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]
    send(client, thread_id, "Hello", ScriptedModel([[assistant_message("Welcome.")]]))
    main.database = second
    with TestClient(app, base_url="http://127.0.0.1:8103") as other:
        assert other.get("/chatkit/state", params={"thread_id": thread_id}).status_code == 401
        own = other.get("/chatkit/bootstrap").json()["thread_id"]
        assert other.get("/chatkit/state", params={"thread_id": thread_id}).status_code == 404
        assert other.post("/chatkit", json=message(thread_id, "Hi")).status_code == 404
        assert other.post("/chatkit", json=message(own, "Hi")).status_code == 429
    assert client.get("/chatkit/state", params={"thread_id": thread_id}).status_code == 200


def test_abandoned_listener_does_not_block_another_worker(workers, monkeypatch):
    client, first, second = workers
    monkeypatch.setattr(main, "MAX_LISTENERS", 1)
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]
    owner = main.owner_id(client.cookies[main.SESSION_COOKIE])
    main.database = second
    delete = {"type": "threads.delete", "params": {"thread_id": thread_id}}

    async def exercise():
        session = main.Session(100, AirlineServer(SQLiteStore(second, owner)))
        key = f"{owner}-0"
        with first.session_lock(key):
            await first.query("INSERT INTO listeners VALUES (?, ?, ?)", key, owner, thread_id)
            with pytest.raises(main.HTTPException) as error:
                await anext(main.subscribe(thread_id, session))
            assert error.value.status_code == 429
            assert client.post("/chatkit", json=delete).status_code == 409

        # A killed worker releases its lock without deleting the reservation.
        for _ in range(5):
            subscription = main.subscribe(thread_id, session)
            await anext(subscription)
            assert await session.server.store.has_listeners(thread_id)
            await subscription.aclose()
        assert not await first.query("SELECT * FROM listeners")
        assert {path.name for path in first._lock_dir.iterdir()} <= {owner, key}

    asyncio.run(exercise())
    assert client.post("/chatkit", json=delete).status_code == 200


def test_https_proxy_sets_a_secure_cookie_only_for_the_configured_origin(workers, monkeypatch):
    client, _, _ = workers
    monkeypatch.setitem(main.UI_ORIGINS, "demo.example.org", "https://demo.example.org")
    headers = {"x-forwarded-host": "demo.example.org", "origin": "https://demo.example.org"}
    response = client.get("/chatkit/bootstrap", headers=headers)
    assert response.status_code == 200
    assert "secure" in response.headers["set-cookie"].lower()
    headers["origin"] = "http://demo.example.org"
    assert client.get("/chatkit/bootstrap", headers=headers).status_code == 403


def stream(client, payload, model, *, expect_error=False):
    run_streamed = Runner.run_streamed

    def offline_run(agent, inputs, **kwargs):
        return run_streamed(
            agent.clone(input_guardrails=[]),
            inputs,
            **kwargs,
            run_config=RunConfig(model=model, tracing_disabled=True),
        )

    with (
        patch("agents.tracing.setup.GLOBAL_TRACE_PROVIDER", DefaultTraceProvider()),
        patch.object(Runner, "run_streamed", offline_run),
    ):
        response = client.post("/chatkit", json=payload)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert "no-transform" in response.headers["cache-control"]
    events = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    assert any(event["type"] == "error" for event in events) == expect_error
    model.assert_complete()
    return events


def test_progress_and_handoff_arrive_before_text_and_survive_worker_change(workers):
    client, first, second = workers
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]
    params = {"thread_id": thread_id}
    main.database = second
    flight = flight_information_agent
    events = send(
        client,
        thread_id,
        "Flight status?",
        ScriptedModel(
            [
                [function_call(handoff(flight).tool_name, {}, call_id="transfer")],
                [
                    function_call(
                        "flight_status_tool", {"flight_number": "FLT-123"}, call_id="flight"
                    )
                ],
                [assistant_message("On time.")],
            ]
        ),
    )
    first_reply = next(
        i for i, e in enumerate(events) if e.get("item", {}).get("type") == "assistant_message"
    )
    early = events[:first_reply]
    assert [e["text"] for e in early if e["type"] == "progress_update"] == [
        "Checking status for FLT-123...",
        "Found status for flight FLT-123",
    ]
    effects = [e for e in events if e["type"] == "client_effect"]
    assert effects[0]["name"] == "runner_bind_thread"
    assert all(e["data"]["thread_id"] == thread_id for e in effects)
    assert any(e.get("data", {}).get("current_agent") == flight.name for e in early)
    delta = [
        item for e in effects if e["name"] == "runner_event_delta" for item in e["data"]["events"]
    ]
    assert [item["type"] for item in delta].count("handoff") == 1

    main.database = first
    state = client.get("/chatkit/state", params=params).json()
    assert state["thread_id"] == thread_id
    assert state["current_agent"] == flight.name
    assert state["events"] == delta
    assert state["context"]["flight_number"] == "FLT-123"
    thread = client.post("/chatkit", json={"type": "threads.get_by_id", "params": params}).json()
    assert [item["type"] for item in thread["items"]["data"]] == [
        "user_message",
        "assistant_message",
    ]
    assert thread["metadata"] == {}

    follow_up = ScriptedModel([[assistant_message("Gate A10.", item_id="gate")]])
    send(client, thread_id, "What gate?", follow_up)
    assert flight.name in (follow_up.calls[0].system_instructions or "")
    assert "On time." in json.dumps(follow_up.calls[0].input)


def test_missed_connection_includes_baggage_help_and_a_final_reply(workers):
    client, _, _ = workers
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]
    steps = [
        ("get_trip_details", {"message": "Paris to Austin"}),
        (handoff(flight_information_agent).tool_name, {}),
        ("flight_status_tool", {"flight_number": "PA441"}),
        ("get_matching_flights", {"origin": "JFK", "destination": "AUS"}),
        (handoff(booking_cancellation_agent).tool_name, {}),
        ("book_new_flight", {"flight_number": "NY950"}),
        (handoff(refunds_compensation_agent).tool_name, {}),
        ("faq_lookup_tool", {"question": "Delay compensation"}),
        ("issue_compensation", {"reason": "Missed connection"}),
        (handoff(baggage_agent).tool_name, {}),
        ("baggage_tool", {"query": "missing bag"}),
    ]
    model = ScriptedModel(
        [[function_call(name, args, call_id=str(i))] for i, (name, args) in enumerate(steps)]
        + [[assistant_message("Visit the baggage desk.")]]
    )
    events = send(client, thread_id, "Missed connection and lost bag", model)
    assert any(e.get("item", {}).get("type") == "assistant_message" for e in events)
    assert "baggage desk" in json.dumps(model.calls[-1].input)
    state = client.get("/chatkit/state", params={"thread_id": thread_id}).json()
    assert state["context"]["flight_number"] == "NY950"
    assert state["context"]["vouchers"]


@pytest.mark.parametrize(
    "rejected",
    [
        {"flight_number": "NY999"},
        {"flight": "NY999"},
        {"flight_number": "NY982", "confirmation_number": "LL0EZ6"},
        '{"flight_number":"NY999","flight_number":null}',
        {"flight_number": 982},
        '{"flight_number":',
        "",
    ],
)
def test_rebooking_waits_for_customer_after_rejection(workers, rejected):
    client, _, second = workers
    original = client.get("/chatkit/bootstrap").json()
    thread_id = original["thread_id"]
    params = {"thread_id": thread_id}
    model = ScriptedModel(
        [
            [function_call(handoff(booking_cancellation_agent).tool_name, {}, call_id="transfer")],
            [function_call("book_new_flight", rejected, call_id="request")],
            [function_call("book_new_flight", {"flight_number": None}, call_id="automatic")],
            [function_call("book_new_flight", {"flight_number": "NY950"}, call_id="alternate")],
            [assistant_message("Which flight would you like instead?")],
        ]
    )
    events = send(client, thread_id, "Only rebook me on NY999.", model)
    assert not any(event["type"] == "progress_update" for event in events)
    state = client.get("/chatkit/state", params=params).json()
    assert state["context"] == original["context"]
    results = [e["content"] for e in state["events"] if e["type"] == "tool_output"]
    assert len(results) == 3
    assert all("No change" in result for result in results)

    main.database = second
    follow_up = ScriptedModel(
        [
            [function_call("book_new_flight", {"flight_number": "NY982"}, call_id="choice")],
            [assistant_message("Booked NY982.", item_id="done")],
        ]
    )
    send(client, thread_id, "Please book NY982 instead.", follow_up)
    updated = client.get("/chatkit/state", params=params).json()
    assert updated["context"]["flight_number"] == "NY982"


def test_turn_limit_explains_why_the_run_stopped(workers):
    client, _, _ = workers
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]
    model = ScriptedModel(
        [[function_call(handoff(baggage_agent).tool_name, {}, call_id="transfer")]]
        + [[function_call("baggage_tool", {"query": "fee"}, call_id=str(i))] for i in range(15)]
    )
    events = stream(client, message(thread_id, "Bag fee?"), model, expect_error=True)
    assert "too many steps" in json.dumps(events)


def test_failed_turn_rolls_back_before_retry_on_another_worker(workers):
    client, _, second = workers
    original = client.get("/chatkit/bootstrap").json()
    thread_id = original["thread_id"]
    params = {"thread_id": thread_id}
    failed = ScriptedModel(
        [
            [function_call(handoff(seat_special_services_agent).tool_name, {}, call_id="transfer")],
            [
                function_call(
                    "update_seat",
                    {"confirmation_number": "LL0EZ6", "new_seat": "15A", "flight_number": None},
                    call_id="seat",
                )
            ],
            RuntimeError("interrupted"),
        ]
    )
    stream(client, message(thread_id, "Move to 15A"), failed, expect_error=True)
    main.database = second
    assert client.get("/chatkit/state", params=params).json() == original
    history = client.post("/chatkit", json={"type": "items.list", "params": params}).json()
    assert [item["type"] for item in history["data"]] == ["user_message"]
    model = ScriptedModel([[assistant_message("Which flight?")]])
    send(client, thread_id, "Move to 15A", model)
    assert json.dumps(model.calls[0].input).count("Move to 15A") == 1


@pytest.mark.parametrize("cutoff", [b"runner_event_delta", b"thread.item.done", b"final_effect"])
def test_broken_pipe_during_delivery_restores_the_original_thread(workers, cutoff):
    client, _, second = workers
    original = client.get("/chatkit/bootstrap").json()
    thread_id = original["thread_id"]
    model = ScriptedModel(
        [
            [function_call(handoff(baggage_agent).tool_name, {}, call_id="transfer")],
            [assistant_message("One carry-on.")],
        ]
    )
    deliver = StreamingResponse.stream_response

    async def disconnect(response, send_chunk):
        answered = False

        async def broken_pipe(chunk):
            nonlocal answered
            body = chunk.get("body", b"")
            if b"thread.item.done" in body and b"assistant_message" in body:
                answered = True
            if cutoff == b"final_effect" and answered and b"runner_state_update" in body:
                raise BrokenPipeError
            if cutoff in body and b"user_message" not in body:
                raise BrokenPipeError
            await send_chunk(chunk)

        await deliver(response, broken_pipe)

    with (
        patch.object(StreamingResponse, "stream_response", disconnect),
        pytest.raises(BrokenPipeError),
    ):
        send(client, thread_id, "Bag allowance?", model)
    main.database = second
    assert client.get("/chatkit/state", params={"thread_id": thread_id}).json() == original
    items = client.post("/chatkit", json={"type": "items.list", "params": {"thread_id": thread_id}})
    assert [item["type"] for item in items.json()["data"]] == ["user_message"]
    model = ScriptedModel([[assistant_message("One carry-on.")]])
    send(client, thread_id, "Bag allowance?", model)
    assert model.calls[0].input == [{"role": "user", "content": "Bag allowance?"}]


def test_worker_exit_after_assistant_output_preserves_last_complete_turn(workers):
    client, first, second = workers
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]
    params = {"thread_id": thread_id}
    welcome = ScriptedModel([[assistant_message("Welcome.", item_id="first")]])
    send(client, thread_id, "Hello", welcome)
    original = client.get("/chatkit/state", params=params).json()

    # Simulate losing the worker after delivery, before either commit or cleanup.
    interrupted = ScriptedModel(
        [
            [function_call(handoff(baggage_agent).tool_name, {}, call_id="transfer")],
            [assistant_message("Uncommitted reply.", item_id="interrupted")],
        ]
    )
    with (
        patch.object(SQLiteStore, "save_state", side_effect=OSError("worker stopped")),
        patch.object(SQLiteStore, "discard_preview", return_value=None),
    ):
        stream(client, message(thread_id, "Lost bag"), interrupted, expect_error=True)
    assert asyncio.run(first.query("SELECT count(*) FROM previews")) == [(1,)]

    main.database = second
    owner = main.owner_id(client.cookies[main.SESSION_COOKIE])
    # An unrelated edit by the same browser also holds its writer lock.
    with second.session_lock(owner):
        assert client.get("/chatkit/state", params=params).json() == original
    assert client.get("/chatkit/state", params=params).json() == original
    history = client.post("/chatkit", json={"type": "items.list", "params": params}).json()
    assert [i["id"] for i in history["data"] if i["type"] == "assistant_message"] == ["first"]
    retry = ScriptedModel([[assistant_message("Next reply.", item_id="next")]])
    send(client, thread_id, "Next", retry)
    assert "Welcome." in json.dumps(retry.calls[0].input)
    assert "Lost bag" not in json.dumps(retry.calls[0].input)
    assert retry.calls[0].system_instructions == welcome.calls[0].system_instructions
    assert not asyncio.run(first.query("SELECT * FROM previews"))


def test_baggage_routing_and_lookup(workers):
    client, _, _ = workers
    snapshot = client.get("/chatkit/bootstrap").json()
    agents = snapshot["agents"]
    names = {agent["name"] for agent in agents}
    assert names == {agent.name for agent in AGENTS}
    assert len(agents) == len(names)
    for agent in agents:
        assert set(agent["handoffs"]) <= names
        if agent["name"] == baggage_agent.name:
            assert "baggage_tool" in agent["tools"]
        else:
            assert baggage_agent.name in agent["handoffs"]
    script = ScriptedModel(
        [
            [function_call(handoff(baggage_agent).tool_name, {}, call_id="transfer")],
            [function_call("baggage_tool", {"query": "lost bag"}, call_id="baggage")],
            [assistant_message("File a claim at the airport.")],
        ]
    )
    send(client, snapshot["thread_id"], "My bag is missing.", script)
    assert "baggage desk" in json.dumps(script.calls[-1].input)
    state = client.get("/chatkit/state", params={"thread_id": snapshot["thread_id"]}).json()
    assert state["current_agent"] == baggage_agent.name


def test_tool_events_are_live_and_second_worker_rejects_an_overlapping_send(workers):
    client, _, second = workers
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]
    ready, release = Event(), Event()
    owner = main.owner_id(client.cookies[main.SESSION_COOKIE])
    observer = AirlineServer(SQLiteStore(second, owner))

    async def wait_for_panel(call):
        async with asyncio.timeout(5):
            while True:
                state = await observer.snapshot(thread_id, {})
                if any(event["type"] == "tool_output" for event in state["events"]):
                    break
                await asyncio.sleep(0.01)
        ready.set()
        assert await asyncio.to_thread(release.wait, 10)
        return [assistant_message("One carry-on.")]

    model = ScriptedModel(
        [
            [function_call(handoff(baggage_agent).tool_name, {}, call_id="transfer")],
            [function_call("baggage_tool", {"query": "allowance"}, call_id="bag")],
            ModelStep(responder=wait_for_panel),
        ]
    )
    with ThreadPoolExecutor() as pool:
        turn = pool.submit(send, client, thread_id, "How many bags?", model)
        try:
            assert ready.wait(8)
            main.database = second
            assert client.post("/chatkit", json=message(thread_id, "Second")).status_code == 429
            params = {"thread_id": thread_id}
            delete = {"type": "threads.delete", "params": params}
            assert client.post("/chatkit", json=delete).status_code == 409
            history = client.post("/chatkit", json={"type": "items.list", "params": params})
            assert len(history.json()["data"]) == 1
        finally:
            release.set()
        events = turn.result()
    assert all(e.get("name") != "runner_flush" for e in events)
    outputs = [
        item
        for e in events
        if e.get("name") == "runner_event_delta"
        for item in e["data"]["events"]
        if item["type"] == "tool_output"
    ]
    assert len(outputs) == 1
    assert "under 50 pounds" in outputs[0]["content"]


def test_worker_can_resume_a_previous_booking_without_exposing_it_in_context(workers):
    client, _, second = workers
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]

    def move(confirmation, seat, call_id):
        return function_call(
            "update_seat",
            {"confirmation_number": confirmation, "new_seat": seat, "flight_number": None},
            call_id=call_id,
        )

    model = ScriptedModel(
        [
            [function_call(handoff(seat_special_services_agent).tool_name, {}, call_id="transfer")],
            [move("LL0EZ6", "15A", "first")],
            [move("IR-D204", "12C", "second")],
            [assistant_message("Done.")],
        ]
    )
    send(client, thread_id, "Update both bookings.", model)
    main.database = second
    context = client.get("/chatkit/state", params={"thread_id": thread_id}).json()["context"]
    assert context["confirmation_number"] == "IR-D204"
    assert "LL0EZ6" not in json.dumps(context)

    repeat = ScriptedModel(
        [
            [move("LL0EZ6", "15A", "repeat")],
            [assistant_message("Already assigned.", item_id="repeat_msg")],
        ]
    )
    send(client, thread_id, "Move LL0EZ6 to 15A.", repeat)
    assert "already assigned" in json.dumps(repeat.calls[-1].input)


def test_standalone_stream_resets_after_a_failed_turn_is_replaced():
    first, retry, more = ({"id": name} for name in ("failed", "retry", "next"))
    snapshots = [{"events": items} for items in ([first], [retry], [retry, more], [])]

    async def read():
        server = AsyncMock(spec=AirlineServer)
        server.snapshot.side_effect = snapshots
        with patch("main.asyncio.sleep", new_callable=AsyncMock):
            response = await chatkit_state_stream("thread", main.Session(100, server), server)
            assert "no-transform" in response.headers["cache-control"]
            stream = response.body_iterator
            return [json.loads((await anext(stream))[6:]) for _ in snapshots]

    first_view, replacement, addition, rollback = asyncio.run(read())
    assert first_view == snapshots[0]
    assert replacement == {**snapshots[1], "events_delta": [retry]}
    assert addition["events_delta"] == [more]
    assert rollback == {**snapshots[3], "events_delta": []}


def test_missing_and_deleted_threads_do_not_create_replacements(workers):
    client, _, second = workers
    thread_id = client.get("/chatkit/bootstrap").json()["thread_id"]
    params = {"thread_id": thread_id}
    threads = client.post("/chatkit", json={"type": "threads.list", "params": {}}).json()["data"]
    assert [thread["id"] for thread in threads] == [thread_id]
    assert (
        client.post("/chatkit", json={"type": "threads.delete", "params": params}).status_code
        == 200
    )
    main.database = second
    assert client.get("/chatkit/state", params=params).status_code == 404
    assert client.post("/chatkit", json=message(thread_id, "Hello")).status_code == 404
    assert (
        client.post("/chatkit", json={"type": "threads.get_by_id", "params": params}).status_code
        == 404
    )
