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
    sc._cache.update({"backup_reserve_enabled": "true", "backup_reserve_percent": "30", "backup_reserve_hours": "3",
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


async def test_a_feed_is_only_reported_once_it_has_failed_for_an_hour(settings, monkeypatch):
    settings.update({"risk_warnings_enabled": "true", "risk_met_office_region": "West Midlands"})
    monkeypatch.setattr(br, "fetch_met_office", AsyncMock(return_value=[]))
    await br.risk_monitor.refresh(NOW)
    monkeypatch.setattr(br, "fetch_met_office", AsyncMock(side_effect=ValueError("broken")))
    await br.risk_monitor.refresh(NOW + timedelta(minutes=45))
    assert br.risk_monitor.errors(NOW + timedelta(minutes=45)) == {}
    await br.risk_monitor.refresh(NOW + timedelta(minutes=60))
    assert br.risk_monitor.errors(NOW + timedelta(minutes=60)) == {"met_office": "broken"}


async def test_a_feed_that_has_never_worked_is_reported_at_once(settings, monkeypatch):
    settings.update({"risk_warnings_enabled": "true", "risk_met_office_region": "West Midlands"})
    monkeypatch.setattr(br, "fetch_met_office", AsyncMock(side_effect=ValueError("broken")))
    await br.risk_monitor.refresh(NOW)
    assert br.risk_monitor.errors(NOW) == {"met_office": "broken"}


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


# ── Following usual use ───────────────────────────────────────────────────────

@pytest.fixture
def battery(settings):
    """1% of the battery runs the house on 0.1 kWh, so the sums are easy."""
    settings.update({"battery_capacity_kwh": "10", "battery_efficiency": "1", "battery_max_soc": "90"})
    return settings


def test_aim_covers_the_next_hours_of_usual_use(battery):
    busy_evening = [0.2] * 10 + [1.0] * 6 + [0.2] * 32
    aim = br.aim_profile(busy_evening, 10)
    assert aim[0] == pytest.approx(10 + 6)           # 3 h at 0.2 kW = 0.6 kWh
    assert aim[9] == pytest.approx(10 + 30)          # 3 h at 1 kW, just before it gets busy
    assert aim[47] == pytest.approx(10 + 6)          # Runs on into tomorrow
    assert br.aim_profile([9.0] * 48, 10)[0] == 90   # Never above the battery's maximum


def test_solar_lowers_the_aim_only_while_it_shines(battery):
    load, sunny = [1.0] * 48, [0.0] * 10 + [0.5] * 6 + [3.0] * 6 + [0.0] * 26
    aim = br.aim_profile(br.battery_use(load, sunny), 10)
    assert aim[0] == pytest.approx(10 + 30)          # Dark for the next 3 h: solar later is no help
    assert aim[9] == pytest.approx(10 + 15)          # Solar covers half the use
    assert aim[15] == pytest.approx(10)              # Solar covers all of it
    late = br.aim_profile(br.battery_use([1.0] * 48, [0.0] * 5 + [9.0] * 43), 10)
    assert late[0] == pytest.approx(10 + 20)         # Must still last the 2 h until solar starts


def test_sunny_tomorrow_means_buying_less_overnight(settings):
    # Selling for less than it costs to buy, so spare solar is better stored than sold
    settings["export_price_pence"] = "12"
    prices, aim = [15.0] * 20 + [30.0] * 28, [30.0] * 48
    bought = [sum(p.charge_kw for p in plan(prices, 30, reserve_percent=15, reserve_aim=aim,
                                            solar_forecast_profile=solar).plan[:20])
              for solar in ([0.0] * 48, [0.0] * 24 + [5.0] * 16 + [0.0] * 8)]
    assert bought[1] < bought[0] - 3


def test_solar_recharging_the_battery_extends_cover(battery):
    assert br.cover_hours(20, 10, [1.0] * 48) == 1.0
    assert br.cover_hours(20, 10, br.battery_use([1.0] * 48, [0.0] + [3.0] * 3 + [0.0] * 44)) == 5.5


def test_aim_can_be_switched_off(battery):
    battery["backup_reserve_hours"] = "0"
    assert br.aim_profile([1.0] * 48, 10) is None
    assert br.aim_profile([], 10) is None


@pytest.mark.parametrize("soc, hours", [(10, 0), (5, 0), (15, 0.5), (22, 1.2), (90, 8.0)])
def test_cover_hours(battery, soc, hours):
    assert br.cover_hours(soc, 10, [1.0] * 48) == hours


def test_plan_holds_the_aim_at_ordinary_prices_and_dips_for_a_peak():
    """A small saving isn't worth losing backup for. A large one is, down to the minimum."""
    def lowest(peak, **kw):
        prices = [20.0] * 8 + [peak] * 20 + [20.0] * 20
        return min(p.soc_end_percent for p in plan(prices, 50, **kw).plan[:28])
    aim = [40.0] * 48
    assert lowest(25.0, reserve_percent=15) < 20
    assert lowest(25.0, reserve_percent=15, reserve_aim=aim) >= 39.9
    assert 14.9 <= lowest(60.0, reserve_percent=15, reserve_aim=aim) < 20


def test_shortfall_is_not_counted_as_money():
    out = plan([20.0] * 48, 12, reserve_aim=[90.0] * 48, load_profile=[0.0] * 48)
    spent = sum(0.5 * (p.grid_import_kw * 20 - p.grid_export_kw * p.export_price_pence + p.discharge_kw * 2)
                for p in out.plan)
    assert out.objective_value == pytest.approx(spent, abs=1)


@pytest.mark.parametrize("aim, discharge, planned, expected", [
    (33, 2, 55, 35),       # Using the battery, but staying above the aim
    (33, 0, 29, 35),       # Short of the aim and not using it: keep holding
    (33, 2, 24, 20),       # The plan uses some at a peak: make room for that
    (33, 2, 16, 15),       # Never below the minimum
    (33, None, None, 35),  # No plan: hold the aim
])
def test_inverter_level_follows_the_plan(aim, discharge, planned, expected):
    period = type("P", (), {"soc_end_percent": planned, "discharge_kw": discharge, "charge_kw": 0})
    target = br.ReserveTarget(15, "Normal backup reserve")
    assert br.inverter_level(target, [aim], [period] if planned else []).percent == expected


@pytest.mark.parametrize("wanted, current, soc, expected", [
    (35, 10, 60, 35),
    (35, 10, 28, 25),   # Above the battery's level the inverter would charge itself at any price
    (35, 30, 29, 30),   # Drifted below the minimum while idle: leave it
    (15, 10, 10, 10),
    (50, 30, 42, 40),   # Storm: rises as GridMind charges
    (20, 35, 29, 20),   # Lowering is always safe
])
def test_minimum_is_never_raised_above_the_battery(wanted, current, soc, expected):
    assert br.level_to_write(wanted, current, soc) == expected


@pytest.mark.parametrize("charge, discharge, saving", [(0, 0, True), (3, 0, False), (0, 2, False)])
def test_saving_is_when_the_plan_leaves_the_battery_alone(charge, discharge, saving):
    period = type("P", (), {"soc_end_percent": 19, "discharge_kw": discharge, "charge_kw": charge})
    target = br.ReserveTarget(15, "Normal backup reserve")
    assert br.inverter_level(target, [37], [period]).saving is saving
    assert br.inverter_level(target, None, [period]).saving is saving


@pytest.mark.parametrize("wanted, current, soc, expected", [
    (35, 15, 18, 18),   # 1 Jan 2027, 19:11: 15% let the house use 3% the plan was saving
    (40, 35, 59, 59),   # Above the aim too: the plan has a better use for it later
    (35, 18, 17, 18),   # Drifted while idle: leave it
    (40, 55, 55, 55),
    (40, 80, 45, 45),   # Far above the battery's level it would charge at any price
    (15, 10, 8, 10),
    (15, 20, 4, 10),    # The Fox setting goes no lower
])
def test_saving_holds_the_battery_where_it_is(wanted, current, soc, expected):
    assert br.level_to_write(wanted, current, soc, saving=True) == expected


async def test_cycle_sends_the_followed_level_to_the_inverter(battery, monkeypatch):
    from tests.test_scheduler_soc import _run_loop
    battery["backup_reserve_percent"] = "15"
    monkeypatch.setattr(br, "latest_cover", None)
    monkeypatch.setattr("app.core.load_profile.load_profile_from_db", lambda *a: [1.0] * 48)
    monkeypatch.setattr(br, "battery_use", lambda load, solar, margin=1.0: [x * margin for x in load])   # No prices here, so no solar slots
    monkeypatch.setattr(ha_client, "get_state_float", AsyncMock(return_value=10.0))
    apply = AsyncMock()
    monkeypatch.setattr(action_executor, "apply_reserve", apply)
    await _run_loop(soc=70.0)
    target, _, soc = apply.call_args.args
    assert (target.percent, soc) == (50, 70.0)        # 10% + 3 h at 1 kW, and 30% more for a busy evening
    assert br.latest_cover == br.Cover(6.0, 49)
    payload = br.backup_payload(NOW)
    assert (payload["reserve_percent"], payload["aim_percent"], payload["cover_hours"]) == (15, 49, 6.0)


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
        await action_executor.apply_reserve(t, db, 80.0)
        db.commit()
    assert inverter["writes"] == [30, 10]
    assert [(a.old_value, a.new_value) for a in db.query(SystemAction)] == [("10", "30"), ("30", "10")]


async def test_dashboard_says_the_battery_is_being_saved_and_until_when(db, inverter, settings, monkeypatch):
    settings["backup_reserve_enabled"] = "true"
    inverter["min"] = 50.0
    start = datetime(2027, 1, 2, 14, 30)
    plan = [type("P", (), {"valid_from": start + timedelta(minutes=30 * i), "charge_kw": 0, "discharge_kw": kw,
                           "soc_end_percent": 87})
            for i, kw in enumerate([0, 0, 1.9])]
    target = br.inverter_level(br.ReserveTarget(50, "Storm"), [37], plan)
    minimum = await action_executor.apply_reserve(target, db, 87.0)
    assert inverter["writes"] == [87]
    monkeypatch.setattr(br, "latest_saving", br.saving_status(target, minimum, plan))
    payload = br.backup_payload(NOW)
    assert (payload["saving_percent"], payload["saving_until"]) == (87, "2027-01-02T15:30:00Z")
    using = br.inverter_level(br.ReserveTarget(50, "Storm"), [37], plan[2:])
    assert br.saving_status(using, 50, plan[2:]) is None


async def test_inverter_minimum_is_left_alone_if_gridmind_never_set_it(db, inverter):
    inverter["min"] = 25.0
    await action_executor.apply_reserve(None, db, 80.0)
    assert inverter["writes"] == []


async def test_failed_write_is_retried(db, inverter, monkeypatch):
    write = AsyncMock(return_value=False)
    monkeypatch.setattr(ha_client, "set_number", write)
    for _ in range(2):
        await action_executor.apply_reserve(br.ReserveTarget(30, "x"), db, 80.0)
    assert write.await_count == 2


async def test_low_battery_does_not_make_the_inverter_charge_itself(db, inverter):
    await action_executor.apply_reserve(br.ReserveTarget(50, "Storm"), db, 12.0)
    assert inverter["writes"] == []
    await action_executor.apply_reserve(br.ReserveTarget(50, "Storm"), db, 38.0)
    assert inverter["writes"] == [35]


async def test_unavailable_inverter_minimum_is_not_written(db, inverter):
    inverter["min"] = None
    await action_executor.apply_reserve(br.ReserveTarget(30, "x"), db, 80.0)
    assert inverter["writes"] == []
