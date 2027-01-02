"""Agent router: read-only endpoints for AI agents and scripts.

Everything here is GET and changes nothing. Unknown values are null and every reading
says where it came from, so a caller never mistakes a default or stale value for a live one.
To add a section to /agent/state, add a field to AgentState and fill it in get_state().
"""

import asyncio
import logging
import math
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Literal, Optional

from apscheduler.schedulers.base import STATE_PAUSED, STATE_RUNNING
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core import backup_reserve
from app.core.backup_reserve import current_target, risk_monitor
from app.core.grid_monitor import grid_is_up, grid_monitor
from app.core.history_summary import summarise
from app.core.optimizer import RESERVE_TOLERANCE_PERCENT
from app.core.settings_cache import get_setting, get_setting_float, get_setting_int
from app.core.solar_forecast import get_plan_forecast
from app.database import get_db
from app.models.actions import SystemAction
from app.models.immersion import ImmersionDevice
from app.models.optimization import OptimizationResult, SystemState
from app.models.overrides import ManualOverride
from app.models.prices import ElectricityPrice
from app.schemas.agent import (
    AgentHistory, AgentPlan, AgentState, BatteryState, DecisionState, EnergyToday,
    BackupRisk, BackupState, ImmersionOverride, ImmersionState, RiskFeed, PlanPeriodOut, PowerState, PriceSlot, PriceState, Reading, SolarState, VppEvent, AgentWarning,
)
from app.utils import LOCAL_TZ, utcnow

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/agent", tags=["agent"])

LIVE_READ_TIMEOUT_SECONDS = 5
MAX_HISTORY_BUCKETS = 1000
# Fox inverter sensors that only this API reads. Power is in kW, energy in kWh since midnight.
# A system_settings row called "ha_entity_<name>" overrides the entity, if one exists.
POWER_ENTITIES = {
    "grid_import_kw": ("grid_import_power", "sensor.foxinverter_grid_consumption"),
    "grid_export_kw": ("grid_export_power", "sensor.foxinverter_feed_in"),
    "battery_charge_kw": ("battery_charge_power", "sensor.foxinverter_battery_charge"),
    "battery_discharge_kw": ("battery_discharge_power", "sensor.foxinverter_battery_discharge"),
    "house_kw": ("load_power", "sensor.foxinverter_load_power"),
}
ENERGY_TODAY_ENTITIES = {
    "grid_import_kwh": ("grid_import_energy_today", "sensor.foxinverter_grid_consumption_energy_today"),
    "grid_export_kwh": ("grid_export_energy_today", "sensor.foxinverter_feed_in_energy_today"),
    "battery_charge_kwh": ("battery_charge_energy_today", "sensor.foxinverter_battery_charge_today"),
    "battery_discharge_kwh": ("battery_discharge_energy_today", "sensor.foxinverter_battery_discharge_today"),
    "solar_kwh": ("solar_energy_today", "sensor.foxinverter_solar_energy_today"),
    "house_kwh": ("load_energy_today", "sensor.foxinverter_load_energy_today"),
}
_BUCKET_HOURS = {"half_hour": 0.5, "hour": 1, "day": 24}


@router.get("")
def describe():
    """What an agent can read here and how to interpret it. Start with this."""
    return {
        "name": "GridMind",
        "purpose": "Controls a home battery and immersion heaters using solar and electricity prices.",
        "read_only": True,
        "endpoints": {
            "/api/v1/agent/state": "Everything about now: battery, solar, grid and house power, prices, latest decision, immersions, power cut backup, warnings.",
            "/api/v1/agent/plan": "The optimizer's latest plan for each half hour ahead.",
            "/api/v1/agent/history": "Summaries of the past. Parameters: hours (1-2160), resolution (half_hour, hour, day).",
            "/api/v1/history/actions": "Every command sent to Home Assistant. Parameters: hours, action_type, limit.",
            "/api/v1/history/recommendations": "Each battery decision and its reason. Parameters: hours, limit.",
            "/api/v1/dev/why": "Why each immersion is on or off, rule by rule.",
            "/api/v1/settings": "Current settings. Passwords and tokens are masked.",
            "/openapi.json": "Full schema, on the backend address only.",
        },
        "conventions": [
            "Datetimes are UTC and end in Z. Daily history uses UK local days.",
            "null means not known. It never means zero.",
            "Units are in field names. Prices are pence per kWh.",
            "Check warnings in /agent/state before relying on the data.",
        ],
        "limits": [
            "power and energy_today are live only. house_kw is unavailable during Force Charge, when the sensor is wrong.",
            "History has no grid or battery power, because GridMind does not store it.",
            "planning_min_soc_percent limits GridMind's plan only. The inverter's own minimums are in backup.",
            "load_kwh reads low while the inverter is in Force Charge.",
        ],
    }


async def _live(coro):
    """Await one Home Assistant read; None if it fails, times out or has no value."""
    try:
        value = await asyncio.wait_for(coro, LIVE_READ_TIMEOUT_SECONDS)
    except Exception as e:
        logger.warning(f"agent state: live read failed: {e!r}")
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return None if value in ("unavailable", "unknown", "") else value


def _reading(live, now: datetime, stored=None, stored_at: Optional[datetime] = None) -> Reading:
    if live is not None:
        return Reading(value=live, source="live", as_of=now)
    if stored is not None:
        return Reading(value=stored, source="last_record", as_of=stored_at)
    return Reading(source="unavailable")


def _stale_after() -> timedelta:
    """Three missed optimizer cycles, and at least 15 minutes."""
    return timedelta(minutes=max(15, 3 * get_setting_int("optimization_interval_minutes", 5)))


def _automation_status() -> str:
    from app.core.scheduler import scheduler
    # scheduler.running is also True while paused, so look at the state itself.
    return {STATE_RUNNING: "running", STATE_PAUSED: "paused"}.get(scheduler.state, "stopped")


@router.get("/state", response_model=AgentState)
async def get_state(db: Session = Depends(get_db)):
    """Everything about now in one call. Reads Home Assistant live, falling back to the
    last stored value for each reading that Home Assistant can't give."""
    from app.services.axle import axle_client
    from app.services.home_assistant import ha_client

    devices = db.query(ImmersionDevice).order_by(ImmersionDevice.sort_order, ImmersionDevice.id).all()

    async def none():
        return None

    entity_reads = [
        _live(ha_client.get_state_float(get_setting(f"ha_entity_{name}", default) or default))
        for name, default in (*POWER_ENTITIES.values(), *ENERGY_TODAY_ENTITIES.values())
    ]
    device_reads = []
    for d in devices:
        device_reads.append(_live(ha_client.get_switch_state(d.switch_entity_id)))
        device_reads.append(_live(
            ha_client.get_temperature(d.temp_sensor_entity_id) if d.temp_sensor_entity_id else none()
        ))
    soc, mode, solar, forecast_today, forecast_1hr, amps, volts, vpp, min_on, min_off, inverter_state, *rest = await asyncio.gather(
        _live(ha_client.get_battery_soc()),
        _live(ha_client.get_battery_mode()),
        _live(ha_client.get_solar_power()),
        _live(ha_client.get_solar_forecast_today()),
        _live(ha_client.get_solar_forecast_1hr()),
        _live(ha_client.get_charge_rate_amps()),
        _live(ha_client.get_battery_voltage()),
        _live(axle_client.get_active_event()),
        _live(ha_client.get_state_float(get_setting("ha_entity_min_soc_on_grid", "number.foxinverter_min_soc_on_grid"))),
        _live(ha_client.get_state_float(get_setting("ha_entity_min_soc_off_grid", "number.foxinverter_min_soc"))),
        _live(ha_client.get_state(get_setting("ha_entity_inverter_state", "sensor.foxinverter_inverter_state"))),
        *entity_reads,
        *device_reads,
    )
    entity_values, device_values = rest[:len(entity_reads)], rest[len(entity_reads):]
    extra = dict(zip((*POWER_ENTITIES, *ENERGY_TODAY_ENTITIES), entity_values))

    now = utcnow()
    stored = db.query(SystemState).order_by(SystemState.timestamp.desc()).first()
    decision = db.query(OptimizationResult).order_by(OptimizationResult.timestamp.desc()).first()
    slots = [
        PriceSlot(valid_from=p.valid_from, valid_to=p.valid_to,
                  import_pence_per_kwh=p.price_pence, classification=p.classification)
        for p in db.query(ElectricityPrice)
        .filter(ElectricityPrice.valid_to > now)
        .order_by(ElectricityPrice.valid_from)
    ]
    current_slot = next((s for s in slots if s.valid_from <= now), None)
    overrides = {
        o.immersion_id: o
        for o in db.query(ManualOverride).filter(
            ManualOverride.is_active == True,  # noqa: E712
            ManualOverride.expires_at > now,
        )
    }

    def reading(live, column):
        return _reading(live, now, getattr(stored, column, None), getattr(stored, "timestamp", None))

    capacity = get_setting_float("battery_capacity_kwh", 10.6)
    soc_reading = reading(soc, "battery_soc")
    mode_reading = reading(mode, "battery_mode")
    solcast_remaining = reading(forecast_today, "solar_forecast_today_kwh")
    solar_forecast = await get_plan_forecast(db, now)
    solar_remaining = solar_forecast.remaining_today_kwh(now, solcast_remaining.value)
    automation = _automation_status()
    # The inverter's house power sensor is wrong, often negative, during Force Charge.
    house_kw = extra["house_kw"]
    if house_kw is not None and (house_kw < 0 or mode_reading.value == "Force Charge"):
        extra["house_kw"] = None

    # ── Warnings ──────────────────────────────────────────────────────────────
    warnings = []

    def warn(code, message):
        warnings.append(AgentWarning(code=code, message=message))

    if automation != "running":
        warn("automation_not_running", f"Automation is {automation}, so nothing is being controlled.")
    if soc is None or mode is None:
        warn("live_battery_unavailable", "Home Assistant gave no live battery level or mode. Check each reading's source and as_of.")
    if decision is None:
        warn("no_decision", "GridMind has not made a battery decision yet.")
    else:
        if now - decision.timestamp > _stale_after():
            minutes = int((now - decision.timestamp).total_seconds() // 60)
            warn("decision_stale", f"The latest battery decision is {minutes} minutes old.")
        if decision.optimization_status != "optimal":
            warn("optimizer_not_optimal", f"The last optimizer run ended as '{decision.optimization_status}'.")
        if mode is not None and decision.recommended_mode and mode != decision.recommended_mode:
            warn("mode_mismatch", f"The inverter is in '{mode}' but GridMind last chose '{decision.recommended_mode}'.")
    if current_slot is None:
        warn("no_current_price", "There is no electricity price for right now.")
    failed = db.query(SystemAction).filter(
        SystemAction.timestamp >= now - timedelta(hours=24), SystemAction.success == False  # noqa: E712
    ).count()
    if failed:
        warn("failed_actions", f"{failed} commands to Home Assistant failed in the last 24 hours. See /api/v1/history/actions.")

    grid_up = grid_is_up(inverter_state)
    target = current_target(now)
    if grid_up is False or grid_monitor.outage_since is not None:
        warn("grid_down", "The grid is down and the house is running on the battery.")
    if target and soc_reading.value is not None and soc_reading.value < target.percent - RESERVE_TOLERANCE_PERCENT:
        warn("reserve_not_met", f"The battery is at {soc_reading.value:.0f}%, below the {target.percent}% backup reserve.")
    for name, feed in risk_monitor.feeds.items():
        if feed.error:
            warn("risk_feed_failed", f"The {name} check is failing, so a warning could be missed: {feed.error}")

    immersions = []
    for i, d in enumerate(devices):
        override = overrides.get(d.id)
        immersions.append(ImmersionState(
            id=d.id,
            name=d.display_name,
            is_managed=bool(d.is_enabled),
            is_on=_reading(device_values[2 * i], now),
            temperature_c=_reading(device_values[2 * i + 1], now),
            override=ImmersionOverride(
                desired_state=override.desired_state, source=override.source, expires_at=override.expires_at,
            ) if override else None,
        ))

    return AgentState(
        generated_at=now,
        local_time=datetime.now(LOCAL_TZ).isoformat(timespec="seconds"),
        automation=automation,
        warnings=warnings,
        battery=BatteryState(
            soc_percent=soc_reading,
            inverter_mode=mode_reading,
            bms_max_charge_kw=_reading(
                round(amps * volts / 1000, 2) if amps is not None and volts else None, now
            ),
            capacity_kwh=capacity,
            stored_kwh=round(soc_reading.value / 100 * capacity, 2) if soc_reading.value is not None else None,
            planning_min_soc_percent=get_setting_float("battery_min_soc", 10),
            planning_max_soc_percent=get_setting_float("battery_max_soc", 100),
            max_charge_kw=get_setting_float("battery_max_charge_kw", 10.5),
            max_discharge_kw=get_setting_float("battery_max_discharge_kw", 5.0),
        ),
        power=PowerState(**{k: _reading(extra[k], now) for k in POWER_ENTITIES}),
        energy_today=EnergyToday(**{k: _reading(extra[k], now) for k in ENERGY_TODAY_ENTITIES}),
        solar=SolarState(
            power_kw=reading(solar, "solar_power_kw"),
            planned_remaining_today_kwh=None if solar_remaining is None else round(solar_remaining, 2),
            forecast_source=solar_forecast.source,
            forecast_correction=round(solar_forecast.correction, 2),
            forecast_remaining_today_kwh=solcast_remaining,
            forecast_next_hour_kw=reading(forecast_1hr, "solar_forecast_next_hour_kw"),
        ),
        prices=PriceState(
            tariff=get_setting("octopus_tariff_type", "unknown"),
            current=current_slot,
            upcoming=[s for s in slots if s.valid_from > now],
            known_until=slots[-1].valid_to if slots else None,
            export_pence_per_kwh=get_setting_float("export_price_pence", 15.0),
        ),
        decision=DecisionState(
            decided_at=decision.timestamp,
            recommended_mode=decision.recommended_mode,
            reason=decision.decision_reason,
            optimizer_status=decision.optimization_status,
        ) if decision else DecisionState(),
        immersions=immersions,
        vpp_event=VppEvent(start=vpp[0], end=vpp[1], is_active=vpp[0] <= now <= vpp[1]) if vpp else None,
        backup=BackupState(
            grid={True: "up", False: "down", None: "unknown"}[grid_up],
            outage_since=grid_monitor.outage_since,
            reserve_percent=target.percent if target else None,
            aim_percent=backup_reserve.latest_cover.aim_percent if target and backup_reserve.latest_cover else None,
            cover_hours=backup_reserve.latest_cover.hours if target and backup_reserve.latest_cover else None,
            reserve_reason=target.reason if target else None,
            is_raised=bool(target and target.risk),
            saving_until=backup_reserve.latest_saving.until if target and backup_reserve.latest_saving else None,
            inverter_min_soc_on_grid_percent=_reading(min_on, now),
            inverter_min_soc_off_grid_percent=_reading(min_off, now),
            usable_kwh=(
                round(max(0.0, soc_reading.value - min_off) / 100 * capacity, 2)
                if soc_reading.value is not None and min_off is not None else None
            ),
            risks=[BackupRisk(source=w.source, title=w.title, start=w.start, end=w.end, url=w.url)
                   for w in risk_monitor.windows(now)],
            risk_feeds=[RiskFeed(source=name, checked_at=f.checked_at, error=f.error)
                        for name, f in risk_monitor.feeds.items()],
        ),
    )


@router.get("/plan", response_model=AgentPlan)
def get_plan():
    """The plan from the optimizer's latest run, one entry per price period.

    Only the first period is acted on. GridMind plans again every few minutes, so later
    periods show its current intention and can change.
    """
    from app.core import scheduler

    if scheduler.last_optimization is None:
        return AgentPlan(available=False, message="No plan since GridMind last started. One is made every few minutes.")
    created_at, result = scheduler.last_optimization
    message = None
    if not result.plan:
        message = result.decision_reason
    elif utcnow() - created_at > _stale_after():
        message = "This plan is out of date. Check warnings in /api/v1/agent/state."
    return AgentPlan(
        available=bool(result.plan),
        message=message,
        created_at=created_at,
        recommended_mode=result.recommended_mode,
        reason=result.decision_reason,
        optimizer_status=result.optimization_status,
        periods=[PlanPeriodOut(**asdict(p)) for p in result.plan],
    )


@router.get("/history", response_model=AgentHistory)
def get_history(
    hours: int = Query(24, ge=1, le=2160, description="How far back to look (up to 90 days)"),
    resolution: Literal["half_hour", "hour", "day"] = "hour",
    db: Session = Depends(get_db),
):
    """Battery, solar, load, price and mode history, summarised so long periods stay small."""
    if hours / _BUCKET_HOURS[resolution] > MAX_HISTORY_BUCKETS:
        raise HTTPException(
            status_code=422,
            detail=f"That is over {MAX_HISTORY_BUCKETS} buckets. Use a coarser resolution or fewer hours.",
        )
    end = utcnow()
    start = end - timedelta(hours=hours)
    rows = (
        db.query(
            SystemState.timestamp, SystemState.battery_soc, SystemState.battery_mode,
            SystemState.solar_power_kw, SystemState.current_price_pence, SystemState.load_energy_today_kwh,
        )
        .filter(SystemState.timestamp >= start, SystemState.timestamp <= end)
        .order_by(SystemState.timestamp)
        .all()
    )
    return AgentHistory(start=start, end=end, resolution=resolution, buckets=summarise(rows, resolution))
