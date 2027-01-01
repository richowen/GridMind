"""Tests for the read-only /agent endpoints and the read-only API key."""
from datetime import datetime, timedelta

import pytest
from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  (registers every table)
from app.config import settings
from app.core import scheduler as sched
from app.core.history_summary import bucket_bounds
from app.core.optimizer import BatteryOptimizer, OptimizationInput
from app.database import Base, get_db
from app.main import app as main_app
from app.models import (
    ElectricityPrice, ImmersionDevice, ManualOverride, OptimizationResult, SystemAction, SystemState,
)
from app.services.axle import axle_client
from app.services.home_assistant import ha_client
from app.utils import utcnow
from tests.conftest import make_varying_prices

LIVE = {
    "get_battery_soc": 50.0, "get_battery_mode": "Self Use", "get_solar_power": 0.0,
    "get_solar_forecast_today": 3.0, "get_solar_forecast_1hr": 0.5,
    "get_charge_rate_amps": 100.0, "get_battery_voltage": 50.0,
}


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


@pytest.fixture
def ha(monkeypatch):
    """Home Assistant answers from this dict; set a value to None or an Exception to break it."""
    values = dict(LIVE)

    def fake(name):
        async def read(*_):
            value = values.get(name)
            if isinstance(value, Exception):
                raise value
            return value
        return read

    for name in (*LIVE, "get_switch_state", "get_temperature"):
        monkeypatch.setattr(ha_client, name, fake(name))

    async def read_entity(entity_id):
        return values.get(entity_id)
    monkeypatch.setattr(ha_client, "get_state_float", read_entity)

    async def no_event():
        return None
    monkeypatch.setattr(axle_client, "get_active_event", no_event)
    return values


@pytest.fixture
def client(db, ha, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "")
    monkeypatch.setattr(sched, "last_optimization", None)
    monkeypatch.setattr(sched.scheduler, "state", STATE_RUNNING)
    monkeypatch.setitem(main_app.dependency_overrides, get_db, lambda: db)
    return TestClient(main_app)


def add_healthy_data(db):
    now = utcnow()
    db.add_all([
        SystemState(timestamp=now - timedelta(minutes=3), battery_soc=48, battery_mode="Force Charge", solar_power_kw=1.5),
        OptimizationResult(timestamp=now - timedelta(minutes=3), recommended_mode="Self Use",
                           optimization_status="optimal", decision_reason="because"),
        ElectricityPrice(valid_from=now - timedelta(minutes=10), valid_to=now + timedelta(minutes=20),
                         price_pence=12.5, classification="cheap"),
        ElectricityPrice(valid_from=now + timedelta(minutes=20), valid_to=now + timedelta(minutes=50), price_pence=30),
    ])
    db.commit()


def codes(body):
    return {w["code"] for w in body["warnings"]}


# ── /agent/state ──────────────────────────────────────────────────────────────

def test_state_healthy(client, db):
    add_healthy_data(db)
    body = client.get("/api/v1/agent/state").json()
    assert body["warnings"] == []
    assert body["battery"]["soc_percent"]["value"] == 50
    assert body["battery"]["soc_percent"]["source"] == "live"
    assert body["battery"]["stored_kwh"] == 10  # 50% of the 20 kWh in conftest
    assert body["battery"]["bms_max_charge_kw"]["value"] == 5
    assert body["solar"]["power_kw"]["value"] == 0  # a real zero, not "unknown"
    assert body["solar"]["power_kw"]["source"] == "live"
    assert body["solar"]["forecast_source"] == "solcast"  # the backup: these tests have no Open-Meteo
    assert body["solar"]["forecast_correction"] == 1.0  # no history to learn from yet
    assert body["solar"]["planned_remaining_today_kwh"] == 3.0
    assert body["prices"]["current"]["import_pence_per_kwh"] == 12.5
    assert [s["import_pence_per_kwh"] for s in body["prices"]["upcoming"]] == [30]
    assert body["decision"]["reason"] == "because"
    for stamp in (body["generated_at"], body["decision"]["decided_at"], body["prices"]["current"]["valid_from"]):
        assert stamp.endswith("Z")


def test_state_power_flows(client, db, ha):
    add_healthy_data(db)
    ha.update({
        "sensor.foxinverter_grid_consumption": 2.5, "sensor.foxinverter_feed_in": 0.0,
        "sensor.foxinverter_load_power": 1.8, "sensor.foxinverter_feed_in_energy_today": 4.2,
    })
    body = client.get("/api/v1/agent/state").json()
    assert body["power"]["grid_import_kw"]["value"] == 2.5
    assert (body["power"]["grid_export_kw"]["value"], body["power"]["grid_export_kw"]["source"]) == (0, "live")
    assert body["power"]["house_kw"]["value"] == 1.8
    assert body["power"]["battery_charge_kw"]["source"] == "unavailable"  # dropped out: unknown, not 0
    assert body["energy_today"]["grid_export_kwh"]["value"] == 4.2


@pytest.mark.parametrize("mode, load", [("Force Charge", 3.0), ("Self Use", -10.0)])
def test_state_hides_wrong_house_power(client, db, ha, mode, load):
    ha.update({"get_battery_mode": mode, "sensor.foxinverter_load_power": load})
    assert client.get("/api/v1/agent/state").json()["power"]["house_kw"]["value"] is None


def test_state_falls_back_to_last_record_and_says_so(client, db, ha):
    add_healthy_data(db)
    ha.update({name: None for name in LIVE})
    ha["get_battery_soc"] = KeyError("ha_entity_battery_soc")
    ha["get_battery_mode"] = "unavailable"
    body = client.get("/api/v1/agent/state").json()
    assert body["battery"]["soc_percent"]["value"] == 48
    assert body["battery"]["soc_percent"]["source"] == "last_record"
    assert body["battery"]["soc_percent"]["as_of"] < body["generated_at"]
    assert body["battery"]["inverter_mode"]["value"] == "Force Charge"
    assert body["battery"]["bms_max_charge_kw"] == {"value": None, "source": "unavailable", "as_of": None}
    assert codes(body) == {"live_battery_unavailable"}


def test_state_on_empty_database_has_nulls_not_defaults(client, ha):
    ha.update({name: None for name in LIVE})
    body = client.get("/api/v1/agent/state").json()
    assert body["battery"]["soc_percent"]["value"] is None
    assert body["battery"]["stored_kwh"] is None
    assert codes(body) == {"live_battery_unavailable", "no_decision", "no_current_price"}


def test_state_warnings(client, db, ha, monkeypatch):
    monkeypatch.setattr(sched.scheduler, "state", STATE_PAUSED)
    now = utcnow()
    db.add_all([
        OptimizationResult(timestamp=now - timedelta(hours=2), recommended_mode="Force Charge",
                           optimization_status="infeasible"),
        SystemAction(timestamp=now - timedelta(hours=1), action_type="battery_mode", entity_id="x",
                     new_value="y", source="optimizer", success=False),
    ])
    db.commit()
    body = client.get("/api/v1/agent/state").json()
    assert body["automation"] == "paused"
    assert codes(body) == {
        "automation_not_running", "decision_stale", "optimizer_not_optimal",
        "mode_mismatch", "no_current_price", "failed_actions",
    }


def test_state_immersions(client, db, ha):
    ha.update({"get_switch_state": False, "get_temperature": 41.5})
    now = utcnow()
    db.add_all([
        ImmersionDevice(id=1, name="a", display_name="Main", switch_entity_id="switch.a", temp_sensor_entity_id="sensor.a"),
        ImmersionDevice(id=2, name="b", display_name="Spare", switch_entity_id="switch.b", is_enabled=False),
        ManualOverride(immersion_id=1, immersion_name="a", desired_state=False, expires_at=now + timedelta(hours=1)),
        ManualOverride(immersion_id=2, immersion_name="b", desired_state=True, expires_at=now - timedelta(hours=1)),
    ])
    db.commit()
    first, second = client.get("/api/v1/agent/state").json()["immersions"]
    assert first["is_on"]["value"] is False
    assert first["is_on"]["source"] == "live"
    assert first["temperature_c"]["value"] == 41.5
    assert first["override"]["desired_state"] is False
    assert second["is_managed"] is False
    assert second["temperature_c"]["source"] == "unavailable"  # no sensor configured
    assert second["override"] is None  # expired


# ── /agent/plan ───────────────────────────────────────────────────────────────

def test_plan_before_first_run(client):
    body = client.get("/api/v1/agent/plan").json()
    assert body["available"] is False
    assert body["periods"] == []


def test_plan_matches_the_optimizer(client, monkeypatch):
    prices = make_varying_prices([5.0] * 4 + [40.0] * 4)
    result = BatteryOptimizer().optimize(OptimizationInput(battery_soc=20, solar_power_kw=0, prices=prices))
    monkeypatch.setattr(sched, "last_optimization", (utcnow(), result))
    body = client.get("/api/v1/agent/plan").json()
    assert body["available"] is True and body["message"] is None
    assert body["recommended_mode"] == "Force Charge"
    assert len(body["periods"]) == 8
    soc = 20.0
    for p in body["periods"]:
        supply = p["solar_kw"] + p["discharge_kw"] + p["grid_import_kw"]
        use = p["load_kw"] + p["charge_kw"] + p["grid_export_kw"]
        assert supply == pytest.approx(use, abs=0.01)
        soc += (p["charge_kw"] * 0.95 - p["discharge_kw"] / 0.95) * 0.5 / 20 * 100
        assert p["soc_end_percent"] == pytest.approx(soc, abs=0.2)


def test_old_plan_is_flagged(client, monkeypatch):
    result = BatteryOptimizer().optimize(
        OptimizationInput(battery_soc=50, solar_power_kw=0, prices=make_varying_prices([10.0] * 4)))
    monkeypatch.setattr(sched, "last_optimization", (utcnow() - timedelta(hours=1), result))
    assert "out of date" in client.get("/api/v1/agent/plan").json()["message"]


def test_plan_explains_missing_prices(client, monkeypatch):
    result = BatteryOptimizer().optimize(OptimizationInput(battery_soc=50, solar_power_kw=0, prices=[]))
    monkeypatch.setattr(sched, "last_optimization", (utcnow(), result))
    body = client.get("/api/v1/agent/plan").json()
    assert body["available"] is False
    assert "No price data" in body["message"]


# ── /agent/history ────────────────────────────────────────────────────────────

def test_history_summarises_and_skips_gaps(client, db):
    hour = utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    # Every 10 minutes for an hour, then nothing for an hour, then one more reading.
    for i in range(7):
        db.add(SystemState(
            timestamp=hour + timedelta(minutes=10 * i), battery_soc=50 + i, battery_mode="Self Use",
            solar_power_kw=3.0, current_price_pence=20, load_energy_today_kwh=5 + 0.5 * i,
        ))
    db.add(SystemState(timestamp=hour + timedelta(hours=2), battery_soc=90, load_energy_today_kwh=20))
    db.commit()
    buckets = client.get("/api/v1/agent/history?hours=5").json()["buckets"]
    assert [b["samples"] for b in buckets] == [6, 1, 1]
    first, second, _ = buckets
    assert (first["soc_percent_min"], first["soc_percent_max"]) == (50, 55)
    assert first["solar_kwh"] == 3
    assert first["load_kwh"] == 3
    assert first["minutes_by_mode"] == {"Self Use": 60}
    assert second["minutes_measured"] == 0
    assert second["load_kwh"] is None  # the hour-long gap is unknown, not zero


def test_history_ignores_the_midnight_counter_reset(client, db):
    t = utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    for i, kwh in enumerate([30.0, 30.5, 0.1, 0.3]):
        db.add(SystemState(timestamp=t + timedelta(minutes=5 * i), load_energy_today_kwh=kwh))
    db.commit()
    bucket, = client.get("/api/v1/agent/history").json()["buckets"]
    assert bucket["load_kwh"] == 0.7


def test_history_limits_response_size(client):
    assert client.get("/api/v1/agent/history?hours=2160&resolution=half_hour").status_code == 422
    assert client.get("/api/v1/agent/history?hours=2160&resolution=day").status_code == 200


def test_day_buckets_follow_uk_clocks():
    # BST: the local day starts at 23:00 UTC the evening before.
    assert bucket_bounds(datetime(2026, 6, 1, 23, 30), "day") == (datetime(2026, 6, 1, 23), datetime(2026, 6, 2, 23))
    # Clocks go back on 25 Oct 2026, so that day is 25 hours long.
    start, end = bucket_bounds(datetime(2026, 10, 25, 12), "day")
    assert end - start == timedelta(hours=25)


# ── Read-only key ─────────────────────────────────────────────────────────────

def test_readonly_key_can_read_but_never_write(client, monkeypatch):
    import re
    monkeypatch.setattr(settings, "api_key", "full")
    monkeypatch.setattr(settings, "api_key_readonly", "reader")
    headers = {"Authorization": "Bearer reader"}
    assert client.get("/api/v1/agent/state", headers=headers).status_code == 200
    checked = 0
    for route in main_app.routes:
        if not getattr(route, "path", "").startswith("/api/v1"):
            continue
        for method in route.methods - {"GET", "HEAD", "OPTIONS"}:
            r = client.request(method, re.sub(r"\{[^}]+\}", "1", route.path), headers=headers)
            assert r.status_code == 403, f"{method} {route.path} allowed a read-only key"
            checked += 1
    assert checked > 15


def test_unset_readonly_key_grants_nothing(client, monkeypatch):
    monkeypatch.setattr(settings, "api_key", "full")
    monkeypatch.setattr(settings, "api_key_readonly", "")
    assert client.get("/api/v1/agent", headers={"Authorization": "Bearer "}).status_code == 401
    assert client.get("/api/v1/agent", headers={"X-API-Key": "reader"}).status_code == 401


def test_agent_routes_are_get_only():
    methods = {m for r in main_app.routes if getattr(r, "path", "").startswith("/api/v1/agent") for m in r.methods}
    assert methods == {"GET"}


# ── Power cut backup ──────────────────────────────────────────────────────────

def test_backup_section_when_switched_off(client, db):
    add_healthy_data(db)
    backup = client.get("/api/v1/agent/state").json()["backup"]
    assert backup["grid"] == "unknown" and backup["reserve_percent"] is None
    assert backup["risks"] == [] and backup["risk_feeds"] == []


def test_backup_section_reports_reserve_risk_and_usable_energy(client, db, ha, monkeypatch):
    import app.core.settings_cache as sc
    from app.core.backup_reserve import Cover, FeedStatus, risk_monitor
    from app.services.risk_feeds import RiskWindow
    add_healthy_data(db)
    sc._cache["backup_reserve_enabled"] = "true"
    monkeypatch.setattr("app.core.backup_reserve.latest_cover", Cover(4.5, 50))
    ha.update({"get_battery_soc": 40.0, "number.foxinverter_min_soc_on_grid": 50.0, "number.foxinverter_min_soc": 10.0})

    async def state(entity_id):
        return "On Grid" if entity_id == "sensor.foxinverter_inverter_state" else None
    monkeypatch.setattr(ha_client, "get_state", state)
    now = utcnow()
    storm = RiskWindow("met_office", "Amber warning of wind", now + timedelta(hours=2), now + timedelta(hours=9), "https://x.test")
    monkeypatch.setattr(risk_monitor, "feeds", {
        "met_office": FeedStatus([storm], now), "power_cut": FeedStatus([], None, "out of date")})
    body = client.get("/api/v1/agent/state").json()
    backup = body["backup"]
    assert backup["grid"] == "up" and backup["reserve_percent"] == 50 and backup["is_raised"] is True
    assert backup["cover_hours"] == 4.5 and backup["aim_percent"] == 50
    assert backup["usable_kwh"] == 6.0   # (40% - 10%) of 20 kWh
    assert backup["inverter_min_soc_on_grid_percent"]["value"] == 50
    assert backup["risks"][0]["start"].endswith("Z")
    assert {"reserve_not_met", "risk_feed_failed"} <= codes(body)
