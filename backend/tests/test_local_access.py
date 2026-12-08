import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RECORDINGS_DIR", str(tmp_path / "recordings"))
    from backend.app.main import app

    with TestClient(app, base_url="http://127.0.0.1:8000") as local_client:
        yield local_client


def test_local_http_and_browser_access(client):
    assert client.get("/api/health").status_code == 200
    for host in ("127.0.0.1", "localhost"):
        response = client.get("/api/health", headers={"Origin": f"http://{host}:3000"})
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == f"http://{host}:3000"
    response = client.options("/api/monitor/start", headers={
        "Origin": "http://localhost:3001",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:3001"


def test_http_rejects_foreign_origin_and_host(client):
    assert client.post("/api/monitor/stop", headers={"Origin": "https://example.test"}).status_code == 403
    assert client.get("/api/health", headers={"Origin": "http://localhost.example.test:3001"}).status_code == 403
    assert client.get("/api/health", headers={"Host": "example.test"}).status_code == 400
    assert client.get("/api/recordings", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


@pytest.mark.parametrize("path", ["/ws/monitor", "/ws/audio"])
def test_websocket_rejects_foreign_origin(client, path):
    with pytest.raises(WebSocketDisconnect) as rejected:
        with client.websocket_connect(f"ws://127.0.0.1:8000{path}", headers={"Origin": "https://example.test"}):
            pytest.fail("Foreign origin was accepted")
    assert rejected.value.code == 1008


def test_websocket_accepts_local_frontend(client):
    with client.websocket_connect("ws://127.0.0.1:8000/ws/monitor", headers={"Origin": "http://localhost:3001"}) as socket:
        assert "recording" in socket.receive_json()
