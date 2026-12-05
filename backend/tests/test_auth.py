"""Tests for the optional shared-password (API_KEY) protection."""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import settings
from app.main import app

KEY = "correct-horse-battery-staple"
client = TestClient(app)  # no `with`: don't start the scheduler


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "api_key", KEY)


@pytest.fixture
def auth_off(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")


@pytest.fixture(autouse=True)
def no_db_for_ws(monkeypatch):
    async def _none(db):
        return None
    monkeypatch.setattr("app.websocket.manager._fetch_initial_state", _none)


# ── HTTP ────────────────────────────────────────────────────────────────────────

def test_auth_off_by_default_keeps_api_open(auth_off):
    r = client.get("/api/v1/auth/check")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "auth_enabled": False}


def test_missing_key_is_rejected(auth_on):
    r = client.get("/api/v1/auth/check")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_wrong_key_is_rejected(auth_on):
    assert client.get("/api/v1/auth/check", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/v1/auth/check", headers={"X-API-Key": "nope"}).status_code == 401


def test_correct_key_accepted_as_bearer_or_header(auth_on):
    assert client.get("/api/v1/auth/check", headers={"Authorization": f"Bearer {KEY}"}).status_code == 200
    assert client.get("/api/v1/auth/check", headers={"X-API-Key": KEY}).status_code == 200


def test_health_stays_open_for_docker_healthchecks(auth_on):
    assert client.get("/health").status_code == 200


def test_cors_preflight_is_not_blocked(auth_on):
    r = client.options(
        "/api/v1/settings",
        headers={"Origin": "http://192.168.1.76:3009", "Access-Control-Request-Method": "PUT"},
    )
    assert r.status_code == 200


def test_every_api_route_requires_the_key(auth_on):
    """Guard against a future router being mounted without protection."""
    checked = 0
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/v1"):
            continue
        url = path.replace("{key}", "x").replace("{id}", "1")
        url = __import__("re").sub(r"\{[^}]+\}", "1", url)
        for method in route.methods - {"HEAD", "OPTIONS"}:
            r = client.request(method, url)
            assert r.status_code == 401, f"{method} {path} is not protected (got {r.status_code})"
            checked += 1
    assert checked > 30


# ── WebSocket ───────────────────────────────────────────────────────────────────

def test_ws_open_when_auth_off(auth_off):
    with client.websocket_connect("/ws") as ws:
        ws.send_text("hello")  # connection stays usable


def test_ws_correct_key_is_accepted(auth_on):
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "auth", "key": KEY})
        # Still connected: a wrong key would have closed it. Prove it by closing cleanly.
        ws.close()


def test_ws_wrong_key_is_closed_with_4401(auth_on):
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "auth", "key": "nope"})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


def test_ws_non_auth_first_message_is_closed(auth_on):
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "ping"})
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


def test_ws_unauthenticated_client_gets_no_broadcasts(auth_on):
    from app.websocket.manager import manager
    with client.websocket_connect("/ws") as ws:
        assert ws not in manager.active_connections
        assert len(manager.active_connections) == 0
        ws.send_json({"type": "auth", "key": "nope"})
