"""APScheduler jobs — replaces all Node-RED automation flows.
Every job wraps its body in try/except so HA unavailability never crashes the scheduler.

Scheduler intervals are read from DB settings at startup:
  - optimization_interval_minutes (default 5)
  - price_refresh_interval_minutes (default 30)
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

from app.utils import utcnow

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.daylight import sun_strength
from app.core.settings_cache import get_setting_int

logger = logging.getLogger(__name__)

# The warning behind the last "reserve raised" alert, or None when it isn't raised.
_announced_risk = None

# Most recent optimizer run as (naive UTC time, OptimizationOutput). In memory only:
# None after a restart until the first cycle completes. Read by GET /agent/plan.
last_optimization = None


def _build_vpp_event_payload(vpp_event: Optional[tuple[datetime, datetime]], now: datetime) -> Optional[dict]:
    if vpp_event is None:
        return None
    start, end = vpp_event
    return {
        "is_active": now >= start and now <= end,
        "is_upcoming": now < start,
        "start": start.isoformat() + "Z",
        "end": end.isoformat() + "Z",
    }


def _build_solar_forecast_profile(
    prices,
    solar_now_kw: float,
    solar_forecast_remaining_kwh: Optional[float],
    forecast_periods: Optional[Dict[datetime, float]] = None,
    correction: float = 1.0,
) -> List[float]:
    """Build a per-period solar forecast profile (kW per half-hour slot).

    Uses a half-hourly forecast (forecast_periods: naive UTC start -> kW) from Open-Meteo
    or Solcast. A slot it doesn't cover, such as tomorrow when only today could be read,
    takes the figure for the same time the day before.

    Without half hours, Solcast's remaining-today forecast (kWh) is spread over the
    daylight slots, following the sun: nothing between sunset and sunrise, most around
    midday, adding up to the forecast. Without that either, solar_now_kw is assumed for
    every daylight slot.

    Every forecast is multiplied by correction: see core/solar_correction.py.
    """
    if forecast_periods:
        return [
            correction * forecast_periods.get(
                p.valid_from, forecast_periods.get(p.valid_from - timedelta(days=1), 0.0)
            )
            for p in prices
        ]

    strengths = [sun_strength(p.valid_from + (p.valid_to - p.valid_from) / 2) for p in prices]

    if solar_forecast_remaining_kwh is None or solar_forecast_remaining_kwh <= 0:
        return [solar_now_kw if s > 0 else 0.0 for s in strengths]

    total = sum(strengths)
    if total == 0:
        return [0.0] * len(strengths)
    # Each slot is 0.5 hr, so energy = sum(kW * 0.5)
    scale = correction * solar_forecast_remaining_kwh / (total * 0.5)
    return [s * scale for s in strengths]


# Keep calibrating for this long after SOC first reads full, so the charge runs
# on until the BMS taper finishes (charge power → 0; observed ~5-10 min).
CALIBRATION_HOLD_MINUTES = 30


def is_calibration_due(db, now: datetime, interval_days: int) -> bool:
    """True if no full-SOC reading in the last interval_days (ignoring the last
    CALIBRATION_HOLD_MINUTES). Fox recommends a full charge about every two
    weeks so the BMS can re-align its SOC reference. interval_days <= 0 disables."""
    if interval_days <= 0:
        return False
    from app.core.optimizer import CALIBRATION_FULL_SOC
    from app.models.optimization import SystemState

    last_full = (
        db.query(SystemState.id)
        .filter(
            SystemState.battery_soc >= CALIBRATION_FULL_SOC,
            SystemState.timestamp >= now - timedelta(days=interval_days),
            SystemState.timestamp <= now - timedelta(minutes=CALIBRATION_HOLD_MINUTES),
        )
        .first()
    )
    return last_full is None


# Time for prices and storm warnings to arrive before the first plan after a restart.
FIRST_PLAN_DELAY = timedelta(seconds=30)
# Plan this many seconds past the minute, when the new half hour's price certainly applies.
PLAN_SECOND = 5


def _build_scheduler() -> AsyncIOScheduler:
    """Build the APScheduler instance with intervals read from DB settings.

    Falls back to hardcoded defaults if settings are not yet available
    (e.g. on first boot before migrations run).
    """
    try:
        opt_interval = get_setting_int("optimization_interval_minutes", 5)
        price_interval = get_setting_int("price_refresh_interval_minutes", 30)
    except Exception as e:
        logger.warning(
            f"Could not read scheduler intervals from DB (using defaults 5/30 min): {e}"
        )
        opt_interval = 5
        price_interval = 30

    logger.info(
        f"Scheduler intervals: optimization={opt_interval}min, price_refresh={price_interval}min"
    )

    # Start with prices and warnings, then plan from them, so a restart doesn't leave the
    # inverter on its last settings for a whole interval.
    now = datetime.now(timezone.utc)
    at_once = {"next_run_time": now, "misfire_grace_time": 600}
    sched = AsyncIOScheduler()
    sched.add_job(price_refresh, "interval", minutes=price_interval, id="price_refresh", **at_once)
    sched.add_job(risk_refresh, "interval", minutes=15, id="risk_refresh", **at_once)
    # On the clock rather than counted from startup, so a cheap half hour is used from its
    # start and a charge stops when it ends. Prices change every 30 minutes, so never slower.
    sched.add_job(optimization_loop, "cron", minute=f"*/{min(max(opt_interval, 1), 30)}",
                  second=PLAN_SECOND, timezone=timezone.utc, id="optimization_loop",
                  next_run_time=now + FIRST_PLAN_DELAY, misfire_grace_time=600)
    sched.add_job(immersion_evaluation, "interval", minutes=1, id="immersion_evaluation")
    return sched


async def optimization_loop():
    """Every N min: get system state, run LP optimizer, apply to HA, store results."""
    global last_optimization
    vpp_event = None
    now = utcnow()
    try:
        from app.core.optimizer import OptimizationInput, OptimizationOutput, run_optimization
        from app.core.action_executor import action_executor
        from app.core.settings_cache import get_setting
        from app.database import SessionLocal
        from app.models.optimization import OptimizationResult, SystemState
        from app.models.prices import ElectricityPrice
        from app.services.home_assistant import ha_client
        from app.services.influxdb import influx_client
        from app.websocket.manager import manager

        # Get current system state from HA
        soc = await ha_client.get_battery_soc()
        solar = await ha_client.get_solar_power()
        solar_forecast_today = await ha_client.get_solar_forecast_today()
        solar_forecast_1hr = await ha_client.get_solar_forecast_1hr()
        battery_mode = await ha_client.get_battery_mode()
        # Note 1: live BMS charge rate for LP upper-bound cap
        # BMS charge rate is in amps — convert to kW using live battery voltage
        live_charge_rate_amps = await ha_client.get_charge_rate_amps()
        # Live battery voltage (sensor.foxinverter_invbatvolt) — used both for kW→amps
        # discharge conversion and for amps→kW BMS charge rate conversion
        live_battery_voltage = await ha_client.get_battery_voltage()
        load_energy_today = await ha_client.get_load_energy_today()
        live_charge_rate = (
            live_charge_rate_amps * live_battery_voltage / 1000
            if (live_charge_rate_amps is not None and live_battery_voltage)
            else None
        )

        # SOC drives every battery decision — never guess it. Skip the cycle and
        # leave the inverter in its current mode until a real reading returns.
        if soc is None:
            logger.warning("optimization_loop: battery SOC unavailable — skipping this cycle")
            return

        # Single DB session for the entire optimization cycle
        db = SessionLocal()
        try:
            # DB stores naive UTC datetimes — use utcnow() (naive) for comparisons
            now = utcnow()
            prices_rows = (
                db.query(ElectricityPrice)
                .filter(ElectricityPrice.valid_to >= now)
                .order_by(ElectricityPrice.valid_from)
                .limit(96)
                .all()
            )
            current_price_row = next(
                (p for p in prices_rows if p.valid_from <= now <= p.valid_to),
                None,
            )
            current_price = current_price_row.price_pence if current_price_row else None
            # DIAGNOSTIC: log the UTC time and matched price slot so we can verify
            # the optimizer is using the correct half-hour period (not off by 1hr due to BST).
            if current_price_row:
                logger.info(
                    f"[DIAG] optimization_loop: now={now.isoformat()}Z (UTC), "
                    f"matched slot valid_from={current_price_row.valid_from.isoformat()}Z "
                    f"valid_to={current_price_row.valid_to.isoformat()}Z "
                    f"price={current_price:.2f}p"
                )
            else:
                logger.warning(
                    f"[DIAG] optimization_loop: now={now.isoformat()}Z (UTC), "
                    f"NO matching price slot found. "
                    f"First available slot: "
                    f"{prices_rows[0].valid_from.isoformat() if prices_rows else 'none'}"
                )

            from app.services.axle import axle_client
            from app.core.settings_cache import get_setting_float

            vpp_event = await axle_client.get_active_event()
            default_export_price = get_setting_float("export_price_pence", 15.0)
            vpp_export_price = get_setting_float("axle_vpp_export_price_pence", 100.0)

            from app.core.optimizer import PricePeriod
            price_periods = []
            for p in prices_rows:
                is_vpp_slot = vpp_event is not None and p.valid_from < vpp_event[1] and p.valid_to > vpp_event[0]
                export_rate = vpp_export_price if is_vpp_slot else default_export_price
                price_periods.append(
                    PricePeriod(
                        valid_from=p.valid_from,
                        valid_to=p.valid_to,
                        price_pence=p.price_pence,
                        export_price_pence=export_rate,
                    )
                )

            # Build per-period solar forecast profile, from the forecast's half hours if available
            from app.core.solar_forecast import get_plan_forecast
            solar_forecast = await get_plan_forecast(db, now)
            solar_remaining_today = solar_forecast.remaining_today_kwh(now, solar_forecast_today)
            logger.info(
                f"Solar forecast for this plan: {solar_forecast.source}, multiplied by {solar_forecast.correction:.2f}")
            solar_profile = _build_solar_forecast_profile(
                prices=price_periods,
                solar_now_kw=solar or 0.0,
                solar_forecast_remaining_kwh=solar_forecast_today,
                forecast_periods=solar_forecast.periods,
                correction=solar_forecast.correction,
            )

            from app.core.load_profile import load_profile_from_db
            load_profile = load_profile_from_db(
                db, now, price_periods, get_setting_float("assumed_load_kw", 2.0)
            )

            from app.core import backup_reserve
            from app.core.grid_monitor import grid_monitor
            reserve = backup_reserve.current_target(now)
            reserve_aim = saving = None
            if reserve:
                off_grid_min = await ha_client.get_state_float(
                    get_setting("ha_entity_min_soc_off_grid", "number.foxinverter_min_soc"))
                if off_grid_min is None:
                    off_grid_min = backup_reserve.INVERTER_MIN_PERCENT
                # The low forecast, or no solar if there isn't one: see battery_use().
                low_solar = await ha_client.get_solar_forecast_periods("pv_estimate10")
                low_solar = [low_solar.get(p.valid_from, 0.0) for p in price_periods]
                reserve_aim = backup_reserve.aim_profile(
                    backup_reserve.battery_use(load_profile, low_solar, backup_reserve.BUSY_MARGIN), off_grid_min)
                backup_reserve.latest_cover = backup_reserve.Cover(
                    backup_reserve.cover_hours(
                        soc, off_grid_min, backup_reserve.battery_use(load_profile, low_solar)),
                    round(max(reserve.percent, reserve_aim[0])) if reserve_aim else None,
                )

            inp = OptimizationInput(
                battery_soc=soc,
                solar_power_kw=solar or 0.0,
                prices=price_periods,
                solar_forecast_profile=solar_profile,
                live_charge_rate_kw=live_charge_rate,
                live_battery_voltage_v=live_battery_voltage,
                vpp_event=vpp_event,
                current_mode=battery_mode,
                load_profile=load_profile,
                calibration_due=is_calibration_due(
                    db, now, get_setting_int("battery_calibration_interval_days", 14)
                ),
                reserve_percent=reserve.percent if reserve else None,
                reserve_by=reserve.reserve_by if reserve else None,
                reserve_aim=reserve_aim,
            )

            result = await run_optimization(inp)

            if grid_monitor.outage_since is not None:
                # Running on battery: there is nothing to charge from or sell to, so
                # send the inverter nothing and keep the whole battery for the house.
                result = OptimizationOutput(
                    recommended_mode=battery_mode or "Self Use",
                    recommended_discharge_current=0,
                    decision_reason="Grid is down: leaving the inverter alone",
                    optimization_status="grid_down",
                    objective_value=None,
                    optimization_time_ms=0,
                )
            else:
                # Apply to HA — pass db so action logs share this session
                if reserve:
                    reserve = backup_reserve.inverter_level(reserve, reserve_aim, result.plan)
                minimum = await action_executor.apply_reserve(reserve, db, soc)
                saving = backup_reserve.saving_status(reserve, minimum, result.plan)
                await action_executor.apply_battery(result, db=db)
            last_optimization = (utcnow(), result)
            backup_reserve.latest_saving = saving

            # Compute next scheduled run time for next_action_time field
            opt_interval_min = get_setting_int("optimization_interval_minutes", 5)
            next_action_time = utcnow() + timedelta(minutes=opt_interval_min)

            # Store result in DB (same session)
            opt_record = OptimizationResult(
                timestamp=utcnow(),
                current_soc=soc,
                current_solar_kw=solar,
                current_price_pence=current_price,
                recommended_mode=result.recommended_mode,
                recommended_discharge_current=result.recommended_discharge_current,
                optimization_status=result.optimization_status,
                optimization_time_ms=result.optimization_time_ms,
                objective_value=result.objective_value,
                decision_reason=result.decision_reason,
                next_action_time=next_action_time,
            )
            db.add(opt_record)

            state_record = SystemState(
                timestamp=utcnow(),
                battery_soc=soc,
                battery_mode=battery_mode,
                solar_power_kw=solar,
                solar_forecast_today_kwh=solar_forecast_today,  # Solcast's own: solar_correction.py learns from it
                solar_forecast_next_hour_kw=solar_forecast_1hr,
                current_price_pence=current_price,
                load_energy_today_kwh=load_energy_today,
            )
            db.add(state_record)
            db.commit()

            # Compute price classification while the session is still open —
            # prices_rows are ORM objects that require an active session for
            # attribute access (lazy loading). Must run before db.close().
            from app.services.octopus_energy import get_current_price_classification
            from app.core.settings_cache import get_settings as _get_all_settings
            price_classification = get_current_price_classification(
                price_rows=prices_rows,
                now=now,
                settings=_get_all_settings(),
            )

        finally:
            db.close()

        # Push to WebSocket clients
        await manager.broadcast({
            "type": "optimization_result",
            "data": {
                "battery_soc": soc,
                "battery_mode": battery_mode,
                "solar_power_kw": solar,
                "solar_forecast_today_kwh": solar_remaining_today,
                "solar_forecast_source": solar_forecast.source,
                "solar_forecast_next_hour_kw": solar_forecast_1hr,
                "current_price_pence": current_price,
                "price_classification": price_classification,
                "recommended_mode": result.recommended_mode,
                "decision_reason": result.decision_reason,
                "live_charge_rate_kw": live_charge_rate,
                "vpp_event": _build_vpp_event_payload(vpp_event, now),
                "backup": backup_reserve.backup_payload(now),
                "last_updated": utcnow().isoformat() + "Z",
            },
        })

        # Write to InfluxDB
        influx_client.write_system_state({
            "battery_soc": soc,
            "battery_mode": battery_mode,
            "solar_power_kw": solar,
            "current_price_pence": current_price,
            "live_charge_rate_kw": live_charge_rate,
            "solar_forecast_today_kwh": solar_forecast_today,
            "solar_forecast_next_hour_kw": solar_forecast_1hr,
        })

    except Exception as e:
        logger.error(f"optimization_loop failed: {e}", exc_info=True)


async def price_refresh():
    """Every N min: fetch latest prices for the active Octopus tariff and store in DB."""
    try:
        from app.database import SessionLocal
        from app.models.prices import ElectricityPrice
        from app.services.octopus_energy import octopus_client
        from app.services.influxdb import influx_client
        from app.websocket.manager import manager

        prices = await octopus_client.fetch_prices()
        if not prices:
            logger.warning("price_refresh: no prices returned from Octopus")
            return

        db = SessionLocal()
        try:
            for p in prices:
                # Upsert: delete existing period then insert
                db.query(ElectricityPrice).filter(
                    ElectricityPrice.valid_from == p["valid_from"]
                ).delete()
                record = ElectricityPrice(
                    valid_from=p["valid_from"],
                    valid_to=p["valid_to"],
                    price_pence=p["price_pence"],
                    classification=p["classification"],
                )
                db.add(record)
            db.commit()
        finally:
            db.close()

        influx_client.write_prices(prices)
        # Serialise datetime objects to UTC ISO strings with 'Z' suffix before broadcasting
        # so the frontend can parse them correctly as UTC (not local time).
        prices_serialised = [
            {
                **p,
                "valid_from": p["valid_from"].isoformat() + "Z",
                "valid_to": p["valid_to"].isoformat() + "Z",
            }
            for p in prices
        ]
        await manager.broadcast({"type": "prices_updated", "data": prices_serialised})
        logger.info(f"price_refresh: stored {len(prices)} price periods")

    except Exception as e:
        logger.error(f"price_refresh failed: {e}", exc_info=True)


async def risk_refresh():
    """Every 15min: check storm warnings and power cuts, and say when the reserve changes level."""
    global _announced_risk
    try:
        from app.core.backup_reserve import current_target, risk_monitor
        from app.services.discord import send_discord_alert

        now = utcnow()
        await risk_monitor.refresh(now)
        target = current_target(now)
        risk = target.risk if target else None
        if (risk is None) != (_announced_risk is None):
            if risk:
                await send_discord_alert(
                    f"GridMind: raising the battery reserve to {target.percent}%. {risk.title}. {risk.url}")
            elif target:
                await send_discord_alert(f"GridMind: battery reserve back to {target.percent}%.")
            _announced_risk = risk
    except Exception as e:
        logger.error(f"risk_refresh failed: {e}", exc_info=True)


async def immersion_evaluation():
    """Every 1min: evaluate immersion rules for each enabled device and apply decisions.

    External change detection: if the current HA switch state differs from the last
    state GridMind commanded (last_commanded_state), and no manual override is active,
    GridMind infers the switch was changed externally (e.g. via the HA dashboard) and
    auto-creates a ManualOverride so it does not immediately revert the change.
    """
    try:
        from app.core.rules_engine import rules_engine, SystemState as RulesState
        from app.core.action_executor import action_executor
        from app.core.heater_stall_monitor import evaluate_stall
        from app.core.settings_cache import get_setting_int
        from app.database import SessionLocal
        from app.models.immersion import ImmersionDevice
        from app.models.overrides import ManualOverride
        from app.models.prices import ElectricityPrice
        from app.services.discord import send_discord_alert
        from app.services.home_assistant import ha_client
        from app.services.influxdb import influx_client
        from app.websocket.manager import manager

        db = SessionLocal()
        try:
            devices = db.query(ImmersionDevice).filter(ImmersionDevice.is_enabled == True).all()
            # DB stores naive UTC datetimes — use utcnow() (naive) for comparisons
            now = utcnow()

            # Spot a power cut first, so immersions are turned off in this same pass
            from app.core.grid_monitor import grid_monitor
            try:
                await grid_monitor.check(now, db)
            except Exception as e:
                logger.error(f"grid check failed: {e}", exc_info=True)

            # Get current price
            current_price_row = (
                db.query(ElectricityPrice)
                .filter(ElectricityPrice.valid_from <= now, ElectricityPrice.valid_to >= now)
                .first()
            )
            current_price = current_price_row.price_pence if current_price_row else None

            soc = await ha_client.get_battery_soc()
            solar = await ha_client.get_solar_power()

            # Fetch active VPP event
            from app.services.axle import axle_client
            vpp_event = await axle_client.get_active_event()
            vpp_event_active = vpp_event is not None and vpp_event[0] <= now <= vpp_event[1]

            state = RulesState(
                battery_soc=soc,
                solar_power_kw=solar,
                current_price_pence=current_price,
            )

            for device in devices:
                temp = None
                if device.temp_sensor_entity_id:
                    temp = await ha_client.get_temperature(device.temp_sensor_entity_id)

                # Read current HA switch state once — reused for detection and InfluxDB snapshot
                current_switch_state = await ha_client.get_switch_state(device.switch_entity_id)

                # Get active override — compare expires_at (naive UTC) against pre-computed now
                active_override = (
                    db.query(ManualOverride)
                    .filter(
                        ManualOverride.immersion_id == device.id,
                        ManualOverride.is_active == True,
                        ManualOverride.expires_at > now,
                    )
                    .first()
                )

                # ── External change detection ─────────────────────────────────────────
                # Two cases to handle:
                #
                # Case A — No active override: if the switch state differs from what
                #   GridMind last commanded, the user changed it externally. Auto-create
                #   an override so GridMind doesn't immediately revert the change.
                #   Skip when last_commanded_state is NULL (first boot / never commanded).
                #
                # Case B — Active override exists but switch state contradicts it: the
                #   user manually changed the switch *during* an active override (e.g.
                #   turned it OFF while a "keep ON" override was running). Clear the
                #   override so GridMind doesn't fight the user by turning it back on.
                #   Update last_commanded_state to match so the next cycle is clean.
                # ─────────────────────────────────────────────────────────────────────

                if (
                    active_override is not None
                    and current_switch_state is not None
                    and current_switch_state != active_override.desired_state
                ):
                    # Case B: user changed switch against an active override — clear it.
                    state_label = "ON" if current_switch_state else "OFF"
                    logger.info(
                        f"Switch state for {device.name} contradicts active override "
                        f"(override wants {'ON' if active_override.desired_state else 'OFF'}, "
                        f"switch is {state_label}). Clearing override — user wins."
                    )
                    db.query(ManualOverride).filter(
                        ManualOverride.immersion_id == device.id,
                        ManualOverride.is_active == True,
                    ).update({"is_active": False, "cleared_at": now, "cleared_by": "ha_external_contradiction"})
                    device.last_commanded_state = current_switch_state
                    try:
                        db.flush()
                    except Exception as flush_err:
                        logger.warning(
                            f"Could not flush override clear for {device.name}: {flush_err}. "
                            "Skipping this device for this cycle."
                        )
                        db.rollback()
                        continue
                    # Override is now cleared — let normal rule evaluation run this cycle.
                    active_override = None

                elif (
                    active_override is None
                    and device.last_commanded_state is not None
                    and current_switch_state is not None
                    and current_switch_state != device.last_commanded_state
                ):
                    # Case A: no override, switch changed externally — auto-create override.
                    auto_duration = get_setting_int("manual_override_auto_duration_minutes", 120)
                    state_label = "ON" if current_switch_state else "OFF"
                    logger.info(
                        f"External HA change detected for {device.name}: "
                        f"switch is {state_label} but GridMind last commanded "
                        f"{'ON' if device.last_commanded_state else 'OFF'}. "
                        f"Auto-creating {auto_duration}min override."
                    )

                    # Clear any stale (expired) overrides for this device first
                    db.query(ManualOverride).filter(
                        ManualOverride.immersion_id == device.id,
                        ManualOverride.is_active == True,
                    ).update({"is_active": False, "cleared_at": now, "cleared_by": "auto_detection"})

                    active_override = ManualOverride(
                        immersion_id=device.id,
                        immersion_name=device.name,
                        is_active=True,
                        desired_state=current_switch_state,
                        source="ha_external",
                        expires_at=now + timedelta(minutes=auto_duration),
                    )
                    db.add(active_override)

                    # Update last_commanded_state immediately so the next evaluation
                    # cycle does not re-detect the same change as another external event.
                    device.last_commanded_state = current_switch_state
                    try:
                        db.flush()
                    except Exception as flush_err:
                        logger.warning(
                            f"Could not flush auto-override for {device.name}: {flush_err}. "
                            "Skipping this device for this cycle."
                        )
                        db.rollback()
                        continue

                    # Notify connected frontend clients in real-time
                    await manager.broadcast({
                        "type": "manual_override_detected",
                        "data": {
                            "immersion_id": device.id,
                            "immersion_name": device.name,
                            "desired_state": current_switch_state,
                            "source": "ha_external",
                            "duration_minutes": auto_duration,
                            "expires_at": active_override.expires_at.isoformat() + "Z",
                            "message": (
                                f"{device.display_name} was turned {state_label} manually in "
                                f"Home Assistant — auto-override created for {auto_duration} minutes."
                            ),
                        },
                    })
                # ─────────────────────────────────────────────────────────────────────

                decision = rules_engine.evaluate(
                    device=device,
                    state=state,
                    current_temp=temp,
                    active_override=active_override,
                    temp_targets=device.temp_targets,
                    smart_rules=device.smart_rules,
                    vpp_event_active=vpp_event_active,
                    grid_down=grid_monitor.outage_since is not None,
                )

                await action_executor.apply_immersion(device, decision, db=db)

                # Alert if a temperature-target-driven heat call isn't raising the
                # real water temp (e.g. a tripped thermal safety switch) — the
                # switch state can look fine while the element silently does nothing.
                stall_message = evaluate_stall(
                    device_id=device.id,
                    device_label=device.display_name,
                    is_temp_target_heating=(decision.source == "temperature_target" and decision.action is True),
                    current_temp=temp,
                    now=now,
                )
                if stall_message:
                    logger.warning(stall_message)
                    await send_discord_alert(stall_message)

                # Write per-device immersion state snapshot to InfluxDB.
                # Use the decision outcome as the post-action state rather than
                # current_switch_state (which was fetched before apply_immersion ran
                # and may now be stale if GridMind just changed the switch).
                post_action_state = (
                    decision.action
                    if decision.action is not None
                    else current_switch_state
                )
                influx_client.write_immersion_state(
                    device_name=device.name,
                    is_on=bool(post_action_state),
                    temp_c=temp,
                )

            # Commit any action log entries and override records added during this cycle
            db.commit()

        finally:
            db.close()

    except Exception as e:
        logger.error(f"immersion_evaluation failed: {e}", exc_info=True)


# Build scheduler with DB-configured intervals.
# _build_scheduler() is called at module import time; settings_cache will load
# from DB on first access (or fall back to defaults if DB is not yet ready).
scheduler = _build_scheduler()
