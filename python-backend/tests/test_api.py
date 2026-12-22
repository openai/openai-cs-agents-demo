from fastapi.testclient import TestClient

from main import app


def test_health():
    with TestClient(app, base_url="http://127.0.0.1:8103") as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "healthy"}


def test_bootstrap_creates_a_thread_shared_with_chatkit():
    with TestClient(app, base_url="http://127.0.0.1:8103") as client:
        response = client.get("/chatkit/bootstrap")
        assert response.status_code == 200
        snapshot = response.json()
        assert snapshot["current_agent"] == "Triage Agent"
        assert snapshot["events"] == []

        params = {"thread_id": snapshot["thread_id"]}
        state = client.get("/chatkit/state", params=params)
        assert state.status_code == 200
        assert state.json() == snapshot

        thread = client.post("/chatkit", json={"type": "threads.get_by_id", "params": params})
        assert thread.status_code == 200
        assert thread.json()["id"] == snapshot["thread_id"]
