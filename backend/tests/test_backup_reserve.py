"""Backup reserve: how much to hold, planning around it, and setting it on the inverter."""
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.core.settings_cache as sc
import app.models  # noqa: F401  (registers every table)
from app.core import backup_reserve as br
from app.core.action_executor import action_executor
from app.core.optimizer import BatteryOptimizer, OptimizationInput
from app.database import Base
from app.models import SystemAction
from app.services.home_assistant import ha_client
from app.services.risk_feeds import RiskWindow
from tests.conftest import make_varying_prices

NOW = datetime(2027, 1, 1, 12, 0)


def storm(start_in_hours, length=6):
    start = NOW + timedelta(hours=start_in_hours)
    return RiskWindow("met_office", "Amber warning of wind", start, start + timedelta(hours=length), "https://example.test")


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(br.risk_monitor, "feeds", {})
    sc._cache.update({"backup_reserve_enabled": "true", "backup_reserve_percent": "30",
                      "backup_reserve_risk_percent": "50", "risk_lead_hours": "12"})
    return sc._cache


def know_about(*windows):
    br.risk_monitor.feeds = {"met_office": br.FeedStatus(list(windows), NOW)}


# ── Level ─────────────────────────────────────────────────────────────────────

def test_off_by_default():
    assert br.current_target(NOW) is None
    assert br.backup_payload(NOW) is None


def test_normal_level_without_warnings(settings):
    target = br.current_target(NOW)
    assert (target.percent, target.risk, target.reserve_by) == (30, None, None)


@pytest.mark.parametrize("start_in, percent", [(13, 30), (12, 50), (1, 50), (-1, 50), (-7, 30)])
def test_raised_from_lead_time_until_the_warning_ends(settings, start_in, percent):
    know_about(storm(start_in))
    assert br.current_target(NOW).percent == percent


def test_reserve_is_due_when_the_warning_starts_or_now_if_it_has(settings):
    know_about(storm(5))
    assert br.current_target(NOW).reserve_by == NOW + timedelta(hours=5)
    know_about(storm(-1))
    assert br.current_target(NOW).reserve_by == NOW


@pytest.mark.parametrize("normal, risk, expected", [("5", "5", 10), ("200", "50", 100), ("60", "50", 60)])
def test_level_stays_in_range_and_a_warning_never_lowers_it(settings, normal, risk, expected):
    settings.update({"backup_reserve_percent": normal, "backup_reserve_risk_percent": risk})
    know_about(storm(1))
    assert br.current_target(NOW).percent == expected


# ── Risk monitor ──────────────────────────────────────────────────────────────

async def test_failed_check_keeps_known_warnings_and_reports_the_error(settings, monkeypatch):
    settings.update({"risk_warnings_enabled": "true", "risk_met_office_region": "West Midlands"})
    monkeypatch.setattr(br, "fetch_met_office", AsyncMock(return_value=[storm(1)]))
    await br.risk_monitor.refresh(NOW)
    monkeypatch.setattr(br, "fetch_met_office", AsyncMock(side_effect=ValueError("broken")))
    await br.risk_monitor.refresh(NOW + timedelta(minutes=15))
    feed = br.risk_monitor.feeds["met_office"]
    assert feed.windows == [storm(1)] and feed.error == "broken" and feed.checked_at == NOW
    assert br.current_target(NOW).percent == 50


async def test_only_configured_feeds_are_checked(settings, monkeypatch):
    settings["risk_warnings_enabled"] = "true"
    met, cuts = AsyncMock(return_value=[]), AsyncMock(return_value=[])
    monkeypatch.setattr(br, "fetch_met_office", met)
    monkeypatch.setattr(br, "fetch_power_cuts", cuts)
    await br.risk_monitor.refresh(NOW)
    met.assert_not_called()
    cuts.assert_not_called()


# ── Planning ──────────────────────────────────────────────────────────────────

def plan(prices, soc, **kw):
    out = BatteryOptimizer().optimize(OptimizationInput(
        battery_soc=soc, solar_power_kw=0.0, prices=make_varying_prices(prices), **kw))
    assert out.optimization_status == "optimal"
    return out


def test_plan_never_goes_below_the_reserve():
    prices = [10.0] * 10 + [40.0] * 38
    assert min(p.soc_end_percent for p in plan(prices, 60).plan) < 15
    assert min(p.soc_end_percent for p in plan(prices, 60, reserve_percent=30).plan) >= 29.9


def test_deadline_is_met_even_when_prices_fall_afterwards():
    """Without the deadline the plan waits for the cheap slots, which come too late."""
    prices = [40.0] * 12 + [20.0] * 36
    by = make_varying_prices(prices)[7].valid_to
    assert plan(prices, 12, reserve_percent=50).plan[7].soc_end_percent < 45
    assert plan(prices, 12, reserve_percent=50, reserve_by=by).plan[7].soc_end_percent >= 49.9


def test_deadline_already_passed_charges_now_and_says_why():
    out = plan([40.0] * 48, 12, reserve_percent=50, reserve_by=datetime(2026, 4, 23))
    assert out.recommended_mode == "Force Charge"
    assert "backup reserve to 50%" in out.decision_reason


def test_small_dip_below_the_reserve_does_not_buy_at_peak():
    out = plan([40.0] * 8 + [20.0] * 40, 48, reserve_percent=50, reserve_by=datetime(2026, 4, 23))
    assert out.recommended_mode == "Self Use"


def test_unreachable_deadline_still_gives_a_plan():
    out = plan([20.0] * 48, 10, reserve_percent=100, reserve_by=datetime(2026, 4, 23),
               live_charge_rate_kw=1.0, load_profile=[14.5] + [2.0] * 47)
    assert out.plan


def test_solver_stops_at_its_time_limit_and_still_gives_a_plan(monkeypatch):
    """Forty equal prices below the export price ran for minutes before there was a limit."""
    monkeypatch.setattr("app.core.optimizer.SOLVER_TIME_LIMIT_SECONDS", 1)
    started = time.monotonic()
    assert plan([40.0] * 8 + [10.0] * 40, 48).plan
    assert time.monotonic() - started < 10


# ── Inverter minimum ──────────────────────────────────────────────────────────

@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


@pytest.fixture
def inverter(monkeypatch):
    """A pretend inverter: writes change what the next read returns."""
    state = {"min": 10.0, "writes": []}

    async def read(_):
        return state["min"]

    async def write(_, value):
        state["writes"].append(value)
        state["min"] = float(value)
        return True
    monkeypatch.setattr(ha_client, "get_state_float", read)
    monkeypatch.setattr(ha_client, "set_number", write)
    return state


async def test_inverter_minimum_is_set_once_then_put_back(db, inverter):
    target = br.ReserveTarget(30, "Normal backup reserve")
    for t in (target, target, None, None):
        await action_executor.apply_reserve(t, db)
        db.commit()
    assert inverter["writes"] == [30, 10]
    assert [(a.old_value, a.new_value) for a in db.query(SystemAction)] == [("10", "30"), ("30", "10")]


async def test_inverter_minimum_is_left_alone_if_gridmind_never_set_it(db, inverter):
    inverter["min"] = 25.0
    await action_executor.apply_reserve(None, db)
    assert inverter["writes"] == []


async def test_failed_write_is_retried(db, inverter, monkeypatch):
    write = AsyncMock(return_value=False)
    monkeypatch.setattr(ha_client, "set_number", write)
    for _ in range(2):
        await action_executor.apply_reserve(br.ReserveTarget(30, "x"), db)
    assert write.await_count == 2


async def test_unavailable_inverter_minimum_is_not_written(db, inverter):
    inverter["min"] = None
    await action_executor.apply_reserve(br.ReserveTarget(30, "x"), db)
    assert inverter["writes"] == []
