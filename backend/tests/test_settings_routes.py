"""API route tests for the settings router (in-memory SQLite, no MariaDB needed)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.models.settings import SystemSetting
from app.routers import system


@pytest.fixture
def client():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine, tables=[SystemSetting.__table__])
    Session = sessionmaker(bind=engine)
    with Session() as s:
        s.add_all([
            SystemSetting(key="battery_capacity_kwh", value="10.0", category="battery"),
            SystemSetting(key="ha_url", value="http://ha.local:8123", category="ha"),
            SystemSetting(key="ha_token", value="real-ha-token", category="ha"),
            SystemSetting(key="influx_token", value="", category="influxdb"),
        ])
        s.commit()

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(system.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


def test_export_returns_all_settings(client):
    """GET /settings/export must not be swallowed by GET /settings/{key}."""
    r = client.get("/api/v1/settings/export")
    assert r.status_code == 200
    assert r.json() == {
        "battery_capacity_kwh": "10.0",
        "ha_url": "http://ha.local:8123",
        "ha_token": "********",
        "influx_token": "",
    }


def test_get_single_setting_still_works(client):
    r = client.get("/api/v1/settings/ha_url")
    assert r.status_code == 200
    assert r.json()["value"] == "http://ha.local:8123"


def test_get_unknown_setting_404(client):
    assert client.get("/api/v1/settings/nope").status_code == 404


def test_export_then_import_round_trip(client):
    exported = client.get("/api/v1/settings/export").json()
    exported["battery_capacity_kwh"] = "12.5"
    assert client.post("/api/v1/settings/import", json=exported).json() == {"imported": 3}
    assert client.get("/api/v1/settings/battery_capacity_kwh").json()["value"] == "12.5"
    assert _db_value(client, "ha_token") == "real-ha-token"  # masked value didn't overwrite it


# ── Secrets are never returned by the API ──────────────────────────────────────

def _db_value(client, key):
    db = next(client.app.dependency_overrides[get_db]())
    return db.query(SystemSetting).filter_by(key=key).one().value


def test_get_all_masks_secrets_and_flags_them(client):
    body = client.get("/api/v1/settings").json()
    ha = {s["key"]: s for s in body["ha"]}
    assert ha["ha_token"]["value"] == "********"
    assert ha["ha_token"]["is_secret"] is True
    assert ha["ha_url"]["value"] == "http://ha.local:8123"
    assert ha["ha_url"]["is_secret"] is False
    # An unset secret stays empty so the UI can show "not set"
    assert body["influxdb"][0]["value"] == ""
    assert "real-ha-token" not in client.get("/api/v1/settings").text


def test_get_single_secret_is_masked(client):
    r = client.get("/api/v1/settings/ha_token")
    assert r.json()["value"] == "********"
    assert "real-ha-token" not in r.text


def test_put_secret_stores_new_value_but_returns_mask(client):
    r = client.put("/api/v1/settings/ha_token", json={"value": "new-token"})
    assert r.json()["value"] == "********"
    assert "new-token" not in r.text
    assert _db_value(client, "ha_token") == "new-token"


def test_bulk_update_with_mask_leaves_secret_unchanged(client):
    r = client.put("/api/v1/settings", json={"settings": {"ha_token": "********", "ha_url": "http://x"}})
    assert r.status_code == 200
    assert _db_value(client, "ha_token") == "real-ha-token"
    assert _db_value(client, "ha_url") == "http://x"


def test_bulk_update_can_set_a_new_secret(client):
    client.put("/api/v1/settings", json={"settings": {"ha_token": "rotated"}})
    assert _db_value(client, "ha_token") == "rotated"


def test_put_single_with_mask_leaves_secret_unchanged(client):
    client.put("/api/v1/settings/ha_token", json={"value": "********"})
    assert _db_value(client, "ha_token") == "real-ha-token"
