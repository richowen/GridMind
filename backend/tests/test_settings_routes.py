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
    assert r.json() == {"battery_capacity_kwh": "10.0", "ha_url": "http://ha.local:8123"}


def test_get_single_setting_still_works(client):
    r = client.get("/api/v1/settings/ha_url")
    assert r.status_code == 200
    assert r.json()["value"] == "http://ha.local:8123"


def test_get_unknown_setting_404(client):
    assert client.get("/api/v1/settings/nope").status_code == 404


def test_export_then_import_round_trip(client):
    exported = client.get("/api/v1/settings/export").json()
    exported["battery_capacity_kwh"] = "12.5"
    assert client.post("/api/v1/settings/import", json=exported).json() == {"imported": 2}
    assert client.get("/api/v1/settings/battery_capacity_kwh").json()["value"] == "12.5"
