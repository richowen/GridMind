"""optimization_loop must not act on the inverter when the SOC reading is missing."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


async def _run_loop(soc, mode="Self Use"):
    """Run one optimization cycle with HA mocked; return (SessionLocal mock, apply_battery mock)."""
    from app.core import scheduler
    from app.core.action_executor import action_executor
    from app.services.home_assistant import ha_client

    readings = {
        "get_battery_soc": soc, "get_solar_power": 0.0, "get_solar_forecast_today": None,
        "get_solar_forecast_1hr": None, "get_battery_mode": mode,
        "get_charge_rate_amps": 40.0, "get_battery_voltage": 390.0,
    }
    with ExitStack() as stack:
        for name, value in readings.items():
            stack.enter_context(patch.object(ha_client, name, AsyncMock(return_value=value)))
        session_local = stack.enter_context(patch("app.database.SessionLocal", MagicMock()))
        apply_battery = stack.enter_context(patch.object(action_executor, "apply_battery", AsyncMock()))
        await scheduler.optimization_loop()
    return session_local, apply_battery


@pytest.mark.asyncio
async def test_optimization_loop_skips_cycle_when_soc_unavailable():
    session_local, apply_battery = await _run_loop(soc=None)
    session_local.assert_not_called()
    apply_battery.assert_not_called()


@pytest.mark.asyncio
async def test_optimization_loop_runs_when_soc_available():
    """Control: with a real SOC reading the cycle proceeds to the DB."""
    session_local, _ = await _run_loop(soc=0.0)
    session_local.assert_called_once()


@pytest.mark.asyncio
async def test_optimization_loop_keeps_the_result_it_applied(monkeypatch):
    """GET /agent/plan must show the same result that was sent to the inverter."""
    from app.core import scheduler
    monkeypatch.setattr(scheduler, "last_optimization", None)
    _, apply_battery = await _run_loop(soc=50.0)
    assert scheduler.last_optimization[1] is apply_battery.call_args.args[0]


@pytest.mark.asyncio
async def test_optimization_loop_passes_current_inverter_mode():
    """The hold rule needs to know what mode the inverter is in right now."""
    from app.core.optimizer import OptimizationOutput
    captured = {}

    async def fake_run(inp):
        captured["inp"] = inp
        return OptimizationOutput("Self Use", 25, "test", "optimal", 0.0, 0.0)

    with patch("app.core.optimizer.run_optimization", fake_run):
        await _run_loop(soc=50.0, mode="Force Charge")
    assert captured["inp"].current_mode == "Force Charge"


@pytest.mark.asyncio
async def test_optimization_loop_uses_load_profile_and_records_counter():
    from app.core.optimizer import OptimizationOutput
    from app.services.home_assistant import ha_client
    captured = {}

    async def fake_run(inp):
        captured["inp"] = inp
        return OptimizationOutput("Self Use", 25, "test", "optimal", 0.0, 0.0)

    with patch("app.core.optimizer.run_optimization", fake_run), \
         patch("app.core.load_profile.load_profile_from_db", MagicMock(return_value=[1.5] * 4)), \
         patch.object(ha_client, "get_load_energy_today", AsyncMock(return_value=12.3)):
        session_local, _ = await _run_loop(soc=50.0)
    assert captured["inp"].load_profile == [1.5] * 4
    added = [c.args[0] for c in session_local.return_value.add.call_args_list]
    states = [a for a in added if type(a).__name__ == "SystemState"]
    assert states and states[0].load_energy_today_kwh == 12.3


def test_first_plan_comes_soon_after_a_restart_with_fresh_prices_and_warnings():
    from app.core.scheduler import _build_scheduler

    first = {job.id: job.next_run_time for job in _build_scheduler().get_jobs() if hasattr(job, "next_run_time")}
    assert first["price_refresh"] == first["risk_refresh"]
    assert first["optimization_loop"] - first["price_refresh"] == timedelta(seconds=30)


@pytest.mark.parametrize("interval, runs", [
    (5, ["20:25:05", "20:30:05", "20:35:05"]),
    (30, ["20:30:05", "21:00:05", "21:30:05"]),
    (60, ["20:30:05", "21:00:05", "21:30:05"]),   # Prices change every half hour
])
def test_planning_follows_the_clock_after_the_first_plan(monkeypatch, interval, runs):
    from app.core import scheduler

    monkeypatch.setattr(scheduler, "get_setting_int", lambda key, default=0: interval)
    trigger = scheduler._build_scheduler().get_job("optimization_loop").trigger
    fired = datetime(2027, 1, 1, 20, 23, 27, tzinfo=timezone.utc)   # The first plan, 30 s after starting
    seen = []
    for _ in runs:
        fired = trigger.get_next_fire_time(fired, fired)
        seen.append(fired.strftime("%H:%M:%S"))
    assert seen == runs
