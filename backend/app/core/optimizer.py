"""LP battery optimizer using PuLP/CBC.

Fixes vs V2:
  (1) Fixed SEG export price, not % of import
  (2) Configurable constant load assumption

Fixes vs V3:
  (3) Discharge efficiency applied in SOC dynamics (was missing)
  (4) Per-period solar forecast profile supported (falls back to constant if not provided)
  (5) Force Charge threshold is now a configurable setting
  (6) Battery voltage is now a configurable setting (was hardcoded 48V)
  (7) Force Discharge mode added when LP recommends net export in period 0
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Tuple

from app.core.settings_cache import get_setting_bool, get_setting_float, get_setting_int

logger = logging.getLogger(__name__)


@dataclass
class PricePeriod:
    valid_from: datetime
    valid_to: datetime
    price_pence: float
    export_price_pence: Optional[float] = None


@dataclass
class OptimizationInput:
    battery_soc: float
    solar_power_kw: float
    prices: List[PricePeriod]
    # Optional per-period solar forecast (kW per half-hour slot).
    # If provided, must be the same length as prices (or longer).
    # If None or shorter than prices, falls back to solar_power_kw for missing slots.
    solar_forecast_profile: Optional[List[float]] = field(default=None)
    # Live BMS charge rate from sensor.foxinverter_bms_charge_rate (kW).
    # When provided, caps the LP charge upper bound to min(setting_max, live_rate).
    # None means no live cap — setting_max is used as-is.
    live_charge_rate_kw: Optional[float] = field(default=None)
    # Live battery voltage from sensor.foxinverter_invbatvolt (V).
    # When provided, used for kW→amps conversion instead of the static battery_voltage_v setting.
    live_battery_voltage_v: Optional[float] = field(default=None)
    # Active/upcoming Axle VPP export event window (start_utc, end_utc), naive UTC
    # datetimes matching the price periods. None if no event is scheduled.
    vpp_event: Optional[Tuple[datetime, datetime]] = field(default=None)
    # True when the fortnightly full-charge SOC calibration is due (see
    # scheduler.is_calibration_due): the plan must reach max_soc somewhere.
    calibration_due: bool = field(default=False)
    # Inverter work mode right now (from HA). Drives the Force Charge hold rule:
    # starting needs force_charge_entry_kw, staying on needs only the threshold.
    current_mode: Optional[str] = field(default=None)
    # Expected house load (kW) per price period, learned from history (see
    # core/load_profile.py). None or shorter than prices → assumed_load_kw.
    load_profile: Optional[List[float]] = field(default=None)
    # Backup reserve (see core/backup_reserve.py): hold at least this much battery, and
    # reach it by reserve_by (naive UTC) if that is set.
    reserve_percent: Optional[float] = field(default=None)
    reserve_by: Optional[datetime] = field(default=None)
    # Battery % to aim for at the end of each period, above reserve_percent. The plan may
    # fall short of it, at a cost of RESERVE_SHORTFALL_PENCE.
    reserve_aim: Optional[List[float]] = field(default=None)


@dataclass
class PlanPeriod:
    """What the LP plans for one price period. Powers are averages over the period."""
    valid_from: datetime
    valid_to: datetime
    import_price_pence: float
    export_price_pence: float
    solar_kw: float
    load_kw: float
    charge_kw: float
    discharge_kw: float
    grid_import_kw: float
    grid_export_kw: float
    soc_end_percent: float


@dataclass
class OptimizationOutput:
    recommended_mode: str          # 'Force Charge', 'Force Discharge', or 'Self Use'
    recommended_discharge_current: int
    decision_reason: str
    optimization_status: str       # 'optimal', 'infeasible', 'error', 'no_prices'
    objective_value: Optional[float]
    optimization_time_ms: float
    # The whole plan, period by period. Empty unless optimization_status is 'optimal'.
    plan: List[PlanPeriod] = field(default_factory=list)


# Half-hour periods over which the SOC floor climbs back to min_soc when the
# battery starts below it. 16 periods = 8 h: long enough to span an evening
# peak while forcing only a sliver of the (small) deficit back during it.
SOC_FLOOR_RAMP_PERIODS = 16


def soc_floor_kwh(t: int, initial_soc_kwh: float, min_soc_kwh: float) -> float:
    """Lower bound on stored energy (kWh) at the end of period t.

    Normally this is min_soc_kwh. But the BMS lets SOC dip a little under the
    inverter's min_soc (observed 8-9% vs a 10% floor), and a hard floor above
    the starting SOC forces the LP to buy power in period 0 at any price —
    even a peak — just to climb back over it. So when starting below min_soc,
    the floor starts at the current SOC (no climb needed in period 0) and rises
    linearly to min_soc over SOC_FLOOR_RAMP_PERIODS.
    """
    if initial_soc_kwh >= min_soc_kwh:
        return min_soc_kwh
    progress = min(t / SOC_FLOOR_RAMP_PERIODS, 1.0)
    return initial_soc_kwh + (min_soc_kwh - initial_soc_kwh) * progress


# Long runs of equal prices below the export price can keep the solver busy for many
# minutes proving a plan it already has is the best. Stop and use the best plan found.
SOLVER_TIME_LIMIT_SECONDS = 20

# What being short of the reserve aim counts as costing: pence per kWh short, per hour. In
# replays of real days, 4 held as much backup as a fixed 30% for under half the cost.
RESERVE_SHORTFALL_PENCE = 4.0


def leftover_value_pence(import_prices: List[float], export_price: float) -> float:
    """What a kWh still in the battery when the known prices run out is worth, in pence.

    Without a value, the plan sells it at any price just before they do. On Agile that is
    23:00 until the next day's prices arrive, so late ones would empty the battery.
    This is the export price, or the cheapest import price if that is lower. Before losses
    on purpose, so it never pays to buy or keep energy only to have it left over.
    """
    return min(export_price, max(0.0, min(import_prices)))


# A raised reserve is treated as met within this many percent of its level.
RESERVE_TOLERANCE_PERCENT = 3.0

# Tie-break (pence per kWh per period of delay) nudging charging earlier when
# prices are equal, e.g. inside Go's flat off-peak window. The LP ignores the
# BMS taper near full, so a charge left to the last slots could miss the window.
# Small enough never to outweigh a real 0.01p price difference over 48 periods.
CHARGE_EARLY_TIEBREAK_PENCE = 1e-4

# Highest SOC % the BMS reports in practice (it shows 99 while topping out,
# never 100). Reaching it means the calibration charge is in its final taper.
CALIBRATION_FULL_SOC = 99.0

# Charging power (kW) in period 0 that counts as "keep charging" while a
# calibration is due — below the normal Force Charge threshold so the charge
# runs on through the BMS taper at the top.
CALIBRATION_CHARGE_EPSILON_KW = 0.05


def add_calibration_target(
    prob, soc_vars, soc_pct: float, capacity_kwh: float, max_soc: float,
    period0_max_charge_kw: float, max_charge_kw: float, efficiency: float,
) -> bool:
    """Add the calibration full-charge constraint; return True if added.

    Skipped when the user capped max_soc below full, or when max_soc can't be
    reached within the horizon — it must never make the LP infeasible.
    """
    if max_soc < 0.99:
        return False
    initial_kwh = soc_pct / 100.0 * capacity_kwh
    target_kwh = max_soc * capacity_kwh
    period0_reachable = initial_kwh + period0_max_charge_kw * efficiency * 0.5
    if soc_pct >= CALIBRATION_FULL_SOC and period0_reachable >= target_kwh:
        # Already topping out: finish the BMS taper now, don't defer it.
        prob += soc_vars[0] >= target_kwh
        return True
    reachable = period0_reachable + max_charge_kw * efficiency * 0.5 * (len(soc_vars) - 1)
    if reachable >= target_kwh:
        add_full_charge_target(prob, soc_vars, target_kwh)
        return True
    return False


def add_full_charge_target(prob, soc_vars, target_kwh: float) -> None:
    """Require stored energy to reach target_kwh in at least one period.

    One binary per period lets the solver pick the cheapest time to top out
    (e.g. inside the Go off-peak window) rather than a fixed deadline.
    """
    import pulp

    reached = [pulp.LpVariable(f"reached_full_{t}", cat="Binary") for t in range(len(soc_vars))]
    prob += pulp.lpSum(reached) >= 1
    for t, soc_t in enumerate(soc_vars):
        prob += soc_t >= target_kwh * reached[t]


class BatteryOptimizer:
    """LP optimizer for battery charge/discharge scheduling."""

    def optimize(self, inp: OptimizationInput) -> OptimizationOutput:
        """Run LP optimization. Blocking — call via run_in_executor from async context."""
        start = time.time()

        if not inp.prices:
            # Use the same voltage-aware formula as the happy path.
            # battery_voltage_v falls back to 48 V when the live sensor is unavailable.
            _fallback_voltage = (
                inp.live_battery_voltage_v
                if inp.live_battery_voltage_v and inp.live_battery_voltage_v > 10
                else get_setting_float("battery_voltage_v", 48.0)
            )
            _fallback_amps = int(
                get_setting_float("battery_max_discharge_kw", 5.0) * 1000 / _fallback_voltage
            )
            return OptimizationOutput(
                recommended_mode="Self Use",
                recommended_discharge_current=_fallback_amps,
                decision_reason="No price data available — defaulting to Self Use",
                optimization_status="no_prices",
                objective_value=None,
                optimization_time_ms=0,
            )

        try:
            result = self._run_lp(inp)
            result.optimization_time_ms = (time.time() - start) * 1000
            return result
        except Exception as e:
            logger.error(f"LP optimization failed: {e}")
            return OptimizationOutput(
                recommended_mode="Self Use",
                recommended_discharge_current=50,
                decision_reason=f"Optimization error: {e}",
                optimization_status="error",
                objective_value=None,
                optimization_time_ms=(time.time() - start) * 1000,
            )

    def _run_lp(self, inp: OptimizationInput) -> OptimizationOutput:
        """Core LP formulation."""
        import pulp

        # ── Settings ──────────────────────────────────────────────────────────
        battery_capacity    = get_setting_float("battery_capacity_kwh", 10.6)
        max_charge_kw       = get_setting_float("battery_max_charge_kw", 10.5)
        max_discharge_kw    = get_setting_float("battery_max_discharge_kw", 5.0)
        # FIX (3): efficiency applied symmetrically to both charge and discharge
        efficiency          = get_setting_float("battery_efficiency", 0.95)
        min_soc             = get_setting_int("battery_min_soc", 10) / 100.0
        max_soc             = get_setting_int("battery_max_soc", 100) / 100.0
        if inp.reserve_percent is not None:
            min_soc = min(max(min_soc, inp.reserve_percent / 100.0), max_soc)
        grid_import_limit   = get_setting_float("grid_import_limit_kw", 15.0)
        grid_export_limit   = get_setting_float("grid_export_limit_kw", 5.0)
        # FIX (1): Fixed SEG export price (not % of import price)
        export_price_pence  = get_setting_float("export_price_pence", 15.0)
        # FIX (2): Configurable constant load assumption
        assumed_load_kw     = get_setting_float("assumed_load_kw", 2.0)
        # Battery degradation cost per kWh discharged — stops cycling for profits
        # smaller than the wear it causes.
        wear_cost_pence     = get_setting_float("battery_wear_cost_pence", 2.0)
        # FIX (5): Configurable Force Charge decision threshold
        force_charge_threshold_kw = get_setting_float("force_charge_threshold_kw", 0.5)
        # Hold rule: a higher bar to *start* Force Charge than to *stay* in it,
        # so small top-ups near the threshold don't flip modes every 5 minutes.
        force_charge_entry_kw = max(
            get_setting_float("force_charge_entry_kw", 1.5), force_charge_threshold_kw
        )
        # Independent Force Discharge threshold and export guard (Issue 21)
        force_discharge_threshold_kw = get_setting_float("force_discharge_threshold_kw", force_charge_threshold_kw)
        force_discharge_export_min_kw = get_setting_float("force_discharge_export_min_kw", 0.05)
        # FIX (6): Use live battery voltage when available; fall back to configurable setting
        battery_voltage_v = (
            inp.live_battery_voltage_v
            if inp.live_battery_voltage_v and inp.live_battery_voltage_v > 10
            else get_setting_float("battery_voltage_v", 48.0)
        )

        # Note 1: Cap period-0 charging by the live BMS charge rate if available.
        # The BMS limit describes *now* (it tapers to ~2 kW near full and dips at
        # low SOC), so later periods keep the configured max.
        if inp.live_charge_rate_kw is not None and inp.live_charge_rate_kw > 0:
            period0_max_charge_kw = min(max_charge_kw, inp.live_charge_rate_kw)
            logger.debug(
                f"Live BMS charge rate {inp.live_charge_rate_kw:.2f} kW caps "
                f"period-0 charge {max_charge_kw:.2f} kW → {period0_max_charge_kw:.2f} kW"
            )
        else:
            period0_max_charge_kw = max_charge_kw

        num_periods = min(len(inp.prices), get_setting_int("optimization_horizon_hours", 24) * 2)
        periods = inp.prices[:num_periods]
        period_prices = [p.price_pence for p in periods]

        # ── VPP pre-charge guarantee ─────────────────────────────────────────
        # A price incentive alone doesn't guarantee the battery is full enough
        # to sustain a full-length export at grid_export_limit_kw for the whole
        # VPP event. Compute the SOC required to do so and, if there's still
        # lead time before the event starts, add it as a hard constraint on
        # the period immediately preceding the event (clipped to what's
        # actually achievable so this can never make the LP infeasible).
        vpp_precharge_target_idx: Optional[int] = None
        vpp_precharge_required_soc: Optional[float] = None
        if inp.vpp_event and get_setting_bool("axle_vpp_precharge_enabled", True):
            vpp_start, vpp_end = inp.vpp_event
            event_hours = (vpp_end - vpp_start).total_seconds() / 3600.0
            if event_hours > 0:
                # Find the last period fully before the event starts.
                target_idx = None
                for t, p in enumerate(periods):
                    if p.valid_to <= vpp_start:
                        target_idx = t
                    else:
                        break
                if target_idx is not None:
                    buffer_pct = get_setting_float("axle_vpp_precharge_buffer_percent", 5.0)
                    # Energy the battery must supply: sustaining grid_export_limit_kw
                    # export plus the assumed household load, for the event duration,
                    # accounting for discharge efficiency losses.
                    required_energy_kwh = (grid_export_limit + assumed_load_kw) / efficiency * event_hours
                    required_soc_kwh = (
                        min_soc * battery_capacity
                        + required_energy_kwh
                        + (buffer_pct / 100.0) * battery_capacity
                    )
                    # Feasibility clip: never require more than max_soc, and never
                    # more than could plausibly be charged to by target_idx (assuming
                    # max charge rate every period from now until then).
                    current_soc_kwh = inp.battery_soc / 100.0 * battery_capacity
                    max_chargeable = current_soc_kwh + sum(
                        (period0_max_charge_kw if t == 0 else max_charge_kw) * efficiency * 0.5
                        for t in range(target_idx + 1)
                    )
                    required_soc_kwh = min(required_soc_kwh, max_soc * battery_capacity, max_chargeable)
                    vpp_precharge_target_idx = target_idx
                    vpp_precharge_required_soc = required_soc_kwh

        # FIX (4): Per-period solar profile — use forecast if provided, else constant
        def _solar_for_period(t: int) -> float:
            if inp.solar_forecast_profile and t < len(inp.solar_forecast_profile):
                return inp.solar_forecast_profile[t]
            return inp.solar_power_kw

        def _load_for_period(t: int) -> float:
            if inp.load_profile and t < len(inp.load_profile):
                return inp.load_profile[t]
            return assumed_load_kw

        # ── LP problem ────────────────────────────────────────────────────────
        prob = pulp.LpProblem("battery_optimizer", pulp.LpMinimize)

        # Decision variables
        grid_import = [
            pulp.LpVariable(f"import_{t}", lowBound=0, upBound=grid_import_limit)
            for t in range(num_periods)
        ]
        grid_export = [
            pulp.LpVariable(f"export_{t}", lowBound=0, upBound=grid_export_limit)
            for t in range(num_periods)
        ]
        charge = [
            pulp.LpVariable(
                f"charge_{t}", lowBound=0,
                upBound=period0_max_charge_kw if t == 0 else max_charge_kw,
            )
            for t in range(num_periods)
        ]
        discharge = [
            pulp.LpVariable(f"discharge_{t}", lowBound=0, upBound=max_discharge_kw)
            for t in range(num_periods)
        ]
        initial_soc = inp.battery_soc / 100.0 * battery_capacity
        soc = [
            pulp.LpVariable(
                f"soc_{t}",
                lowBound=soc_floor_kwh(t, initial_soc, min_soc * battery_capacity),
                upBound=max_soc * battery_capacity,
            )
            for t in range(num_periods)
        ]

        is_importing = [pulp.LpVariable(f"is_importing_{t}", cat="Binary") for t in range(num_periods)]
        is_charging = [pulp.LpVariable(f"is_charging_{t}", cat="Binary") for t in range(num_periods)]

        # Objective: minimise net cost (FIX 1: fixed export price)
        cost = pulp.lpSum([
            grid_import[t] * period_prices[t] * 0.5   # Import cost (0.5 hr periods)
            - grid_export[t] * (periods[t].export_price_pence if periods[t].export_price_pence is not None else export_price_pence) * 0.5  # Export revenue (fixed SEG rate or VPP premium)
            + discharge[t] * wear_cost_pence * 0.5    # Battery wear
            + charge[t] * CHARGE_EARLY_TIEBREAK_PENCE * t  # Prefer charging earlier on ties
            for t in range(num_periods)
        ])
        aim_kwh = [pct / 100.0 * battery_capacity for pct in (inp.reserve_aim or [])[:num_periods]]
        short = [pulp.LpVariable(f"short_{t}", lowBound=0) for t in range(len(aim_kwh))]
        leftover_value = leftover_value_pence(period_prices, export_price_pence)
        prob += cost + pulp.lpSum(short) * RESERVE_SHORTFALL_PENCE * 0.5 - soc[-1] * leftover_value
        for t, aim in enumerate(aim_kwh):
            prob += short[t] >= aim - soc[t]

        # ── Constraints ───────────────────────────────────────────────────────
        for t in range(num_periods):
            solar_t = _solar_for_period(t)

            # Energy balance: load + charge + export = solar + discharge + import
            prob += (
                _load_for_period(t) + charge[t] + grid_export[t]
                == solar_t + discharge[t] + grid_import[t]
            )
            # Physical exclusivity: the meter can't import and export, and the
            # battery can't charge and discharge, in the same period. Without
            # these, whenever import < export × efficiency² the solver "buys and
            # sells" through the meter or the battery for phantom profit.
            prob += grid_import[t] <= grid_import_limit * is_importing[t]
            prob += grid_export[t] <= grid_export_limit * (1 - is_importing[t])
            prob += charge[t] <= max_charge_kw * is_charging[t]
            prob += discharge[t] <= max_discharge_kw * (1 - is_charging[t])

            # FIX (3): SOC dynamics — discharge efficiency applied (was missing)
            # Charge adds energy at round-trip efficiency; discharge removes raw energy.
            # Using one-way efficiency per direction: sqrt(round_trip) each way.
            # Simpler conservative model: charge * eff, discharge / eff.
            # PuLP does not support dividing an LpVariable by a scalar (no __truediv__).
            # Rewrite discharge / efficiency as discharge * (1 / efficiency).
            inv_eff = 1.0 / efficiency
            if t == 0:
                prob += (
                    soc[t]
                    == initial_soc
                    + charge[t] * efficiency * 0.5
                    - discharge[t] * inv_eff * 0.5
                )
            else:
                prob += (
                    soc[t]
                    == soc[t - 1]
                    + charge[t] * efficiency * 0.5
                    - discharge[t] * inv_eff * 0.5
                )

        # Fortnightly SOC calibration: reach max_soc once in the horizon. Skipped
        # when the user capped max_soc below full, or when the horizon is too
        # short to get there (never let it make the LP infeasible).
        calibration_active = inp.calibration_due and add_calibration_target(
            prob, soc, inp.battery_soc, battery_capacity, max_soc,
            period0_max_charge_kw, max_charge_kw, efficiency,
        )

        # Hard SOC floor constraint ahead of a VPP export event (see calculation above).
        if vpp_precharge_target_idx is not None and vpp_precharge_required_soc is not None:
            prob += soc[vpp_precharge_target_idx] >= vpp_precharge_required_soc

        # Backup reserve needed by a set time (a storm or planned power cut). The normal
        # floor only ramps, and a falling price could put the charge off until too late.
        # Ignores a small shortfall, so BMS dips don't buy power at any price.
        reserve_deadline_active = (
            inp.reserve_by is not None
            and inp.battery_soc < min_soc * 100 - RESERVE_TOLERANCE_PERCENT
        )
        if reserve_deadline_active:
            reserve_idx = max(
                (t for t, p in enumerate(periods) if p.valid_to <= inp.reserve_by), default=0
            )
            # Never ask for more than can be charged by then, after running the house.
            reachable = initial_soc
            for t in range(reserve_idx + 1):
                spare_kw = min(
                    period0_max_charge_kw if t == 0 else max_charge_kw,
                    grid_import_limit + _solar_for_period(t) - _load_for_period(t),
                )
                reachable += 0.5 * (spare_kw * efficiency if spare_kw > 0 else spare_kw / efficiency)
            prob += soc[reserve_idx] >= min(min_soc * battery_capacity, reachable * 0.999)

        # ── Solve ─────────────────────────────────────────────────────────────
        prob.solve(pulp.PULP_CBC_CMD(msg=0, timeLimit=SOLVER_TIME_LIMIT_SECONDS))

        status = pulp.LpStatus[prob.status]
        if status != "Optimal":
            return OptimizationOutput(
                recommended_mode="Self Use",
                recommended_discharge_current=50,
                decision_reason=f"LP status: {status}",
                optimization_status="infeasible",
                objective_value=None,
                optimization_time_ms=0,
            )

        # ── Determine recommendation from period 0 ────────────────────────────
        charge_0    = pulp.value(charge[0]) or 0.0
        discharge_0 = pulp.value(discharge[0]) or 0.0
        export_0    = pulp.value(grid_export[0]) or 0.0

        # FIX (5): configurable threshold; FIX (7): Force Discharge mode
        vpp_precharge_active = (
            vpp_precharge_target_idx is not None and vpp_precharge_target_idx >= 0
        )
        if calibration_active and charge_0 >= CALIBRATION_CHARGE_EPSILON_KW:
            mode = "Force Charge"
            reason = (
                f"LP optimal: charging {charge_0:.2f} kW at {period_prices[0]:.1f}p "
                f"— fortnightly full charge for SOC calibration"
            )
        elif charge_0 >= (
            force_charge_threshold_kw if inp.current_mode == "Force Charge" else force_charge_entry_kw
        ):
            mode = "Force Charge"
            if reserve_deadline_active:
                reason = (
                    f"LP optimal: charging {charge_0:.2f} kW at {period_prices[0]:.1f}p "
                    f"— raising the backup reserve to {min_soc * 100:.0f}%"
                )
            elif vpp_precharge_active:
                reason = (
                    f"LP optimal: charging {charge_0:.2f} kW at {period_prices[0]:.1f}p "
                    f"— pre-charging for upcoming VPP export event"
                )
            else:
                reason = (
                    f"LP optimal: charging {charge_0:.2f} kW at {period_prices[0]:.1f}p "
                    f"(threshold {force_charge_threshold_kw} kW)"
                )
        elif discharge_0 >= force_discharge_threshold_kw and export_0 > force_discharge_export_min_kw:
            # LP wants to actively discharge to grid — use Force Discharge
            mode = "Force Discharge"
            reason = (
                f"LP optimal: discharging {discharge_0:.2f} kW to grid "
                f"(export {export_price_pence:.1f}p, import {period_prices[0]:.1f}p)"
            )
        else:
            mode = "Self Use"
            reason = f"LP optimal: self-use at {period_prices[0]:.1f}p"

        # FIX (6): use configurable battery voltage for current calculation
        max_discharge_amps = int(max_discharge_kw * 1000 / battery_voltage_v)

        return OptimizationOutput(
            recommended_mode=mode,
            recommended_discharge_current=max_discharge_amps,
            decision_reason=reason,
            optimization_status="optimal",
            objective_value=pulp.value(cost),
            optimization_time_ms=0,
            plan=[
                PlanPeriod(
                    valid_from=p.valid_from,
                    valid_to=p.valid_to,
                    import_price_pence=p.price_pence,
                    export_price_pence=(
                        p.export_price_pence if p.export_price_pence is not None else export_price_pence
                    ),
                    solar_kw=round(_solar_for_period(t), 3),
                    load_kw=round(_load_for_period(t), 3),
                    charge_kw=round(pulp.value(charge[t]) or 0.0, 3),
                    discharge_kw=round(pulp.value(discharge[t]) or 0.0, 3),
                    grid_import_kw=round(pulp.value(grid_import[t]) or 0.0, 3),
                    grid_export_kw=round(pulp.value(grid_export[t]) or 0.0, 3),
                    soc_end_percent=round((pulp.value(soc[t]) or 0.0) / battery_capacity * 100, 1),
                )
                for t, p in enumerate(periods)
            ],
        )


async def run_optimization(inp: OptimizationInput) -> OptimizationOutput:
    """Run LP optimization in thread pool to avoid blocking the event loop."""
    optimizer = BatteryOptimizer()
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, optimizer.optimize, inp)
