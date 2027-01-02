"""Tests for BatteryOptimizer LP core logic."""
import pytest
import app.core.settings_cache as sc
from tests.conftest import make_prices, make_varying_prices
from app.core.optimizer import BatteryOptimizer, OptimizationInput


def _run(soc=50.0, solar=3.0, prices=None, **kw):
    if prices is None:
        prices = make_prices(48, 15.0)
    inp = OptimizationInput(battery_soc=soc, solar_power_kw=solar, prices=prices, **kw)
    return BatteryOptimizer().optimize(inp)


def test_no_prices_returns_self_use():
    r = _run(prices=[])
    assert r.recommended_mode == "Self Use"
    assert r.optimization_status == "no_prices"


def test_flat_moderate_price_self_use():
    """Flat 15p price — no benefit to force-charge. At equal import/export price the
    LP is numerically indifferent; neither Force Charge nor Force Discharge is justified."""
    r = _run(soc=50.0, solar=3.0, prices=make_prices(48, 15.0))
    assert r.optimization_status == "optimal"
    # No Force Charge — at flat 15p there is no cheap window to fill the battery
    assert r.recommended_mode != "Force Charge"


def test_very_cheap_price_force_charge():
    """First slot at 2p (cheap), rest at 30p — optimizer should Force Charge."""
    prices = make_varying_prices([2.0] + [30.0]*47)
    r = _run(soc=20.0, solar=0.0, prices=prices)
    assert r.optimization_status == "optimal"
    assert r.recommended_mode == "Force Charge"
    assert r.decision_reason != ""


def test_expensive_price_low_soc_self_use():
    """High price but low SOC — should not force discharge below min_soc."""
    prices = make_prices(48, 40.0)
    r = _run(soc=12.0, solar=0.0, prices=prices)
    assert r.optimization_status == "optimal"
    # At 12% SOC near min(10%) there is little room to discharge to grid
    assert r.recommended_mode in ("Self Use", "Force Discharge")


def test_force_discharge_high_price_high_soc():
    """90% SOC with very high first-slot price and low export price = may discharge."""
    prices = make_varying_prices([50.0]*48)
    r = _run(soc=90.0, solar=0.0, prices=prices)
    assert r.optimization_status == "optimal"
    assert r.recommended_mode in ("Force Discharge", "Self Use")


def test_discharge_current_calculated():
    """Discharge current in amps must be positive and within range for 10kW / 48V."""
    r = _run(soc=80.0, solar=0.0, prices=make_prices(48, 30.0))
    # 10kW / 48V * 1000 = ~208 A (battery_max_discharge_kw=10.0, battery_voltage_v=48V)
    assert r.recommended_discharge_current > 0
    assert r.recommended_discharge_current <= 250


def test_solar_exceeds_load_no_force_charge():
    """When solar > load the LP stays feasible and is optimal.
    10.6kW solar over 48 periods overflows battery+export (no curtailment var),
    so use 5kW solar which is below load+export_limit ceiling (2+5=7kW)."""
    prices = make_prices(48, 20.0)
    r = _run(soc=50.0, solar=5.0, prices=prices)
    assert r.optimization_status == "optimal"


def test_live_bms_cap_limits_charge():
    """live_charge_rate_kw=2.0 should cap effective charge to 2.0 kW."""
    # Very cheap price to trigger Force Charge, but BMS only allows 2 kW
    prices = make_varying_prices([1.0] + [30.0]*47)
    r = _run(soc=10.0, solar=0.0, prices=prices, live_charge_rate_kw=2.0)
    assert r.optimization_status == "optimal"
    # Force Charge entry threshold is 1.5 kW; a 2.0 kW cap still permits it
    assert r.recommended_mode == "Force Charge"
    assert "2.00 kW" in r.decision_reason


def test_per_period_solar_profile_used():
    """solar_forecast_profile=[0]*48 should produce same result as solar_power_kw=0."""
    prices = make_prices(48, 15.0)
    r1 = _run(soc=50.0, solar=0.0, prices=prices)
    r2 = _run(soc=50.0, solar=5.0, prices=prices,
              solar_forecast_profile=[0.0]*48)
    assert r1.recommended_mode == r2.recommended_mode


def test_live_battery_voltage_affects_amps():
    """Higher voltage should produce lower amp value for same kW."""
    prices = make_prices(48, 30.0)
    r_low = _run(soc=80.0, solar=0.0, prices=prices, live_battery_voltage_v=48.0)
    r_high = _run(soc=80.0, solar=0.0, prices=prices, live_battery_voltage_v=96.0)
    assert r_high.recommended_discharge_current < r_low.recommended_discharge_current


# ── Battery measurement audit (2026-12) ─────────────────────────────────────

def test_live_bms_cap_only_limits_current_period():
    """The BMS charge limit is a 'right now' reading (it tapers to ~2 kW near
    full). It must not cap charging in later periods: with an expensive period 0
    (no charging wanted now), a capped and an uncapped run plan the same day."""
    prices = make_varying_prices([30.0]*2 + [2.0]*8 + [30.0]*38)
    uncapped = _run(soc=20.0, solar=0.0, prices=prices)
    capped = _run(soc=20.0, solar=0.0, prices=prices, live_charge_rate_kw=1.0)
    assert capped.objective_value == pytest.approx(uncapped.objective_value, abs=0.01)


def test_no_grid_passthrough_export(mock_settings):
    """Export must come from solar or battery, never straight from an import.
    Battery pinned at 10% (min == max) so it can do nothing, no solar, import
    (8p) cheaper than export (15p): the only physical plan is importing the
    2 kW load every period."""
    import app.core.settings_cache as sc
    sc._cache["battery_max_soc"] = "10"
    r = _run(soc=10.0, solar=0.0, prices=make_prices(48, 8.0))
    assert r.optimization_status == "optimal"
    assert r.objective_value == pytest.approx(2.0 * 8.0 * 0.5 * 48, abs=0.01)
    assert r.recommended_mode == "Self Use"


def test_soc_below_min_does_not_force_peak_charge(mock_settings):
    """The BMS lets SOC dip to 8-9% under a 10% min_soc. That must not force a
    grid charge at a peak price just to climb back over the floor."""
    import app.core.settings_cache as sc
    sc._cache["battery_capacity_kwh"] = "20.5"
    prices = make_varying_prices([78.0]*6 + [20.0]*42)
    r = _run(soc=7.0, solar=0.0, prices=prices, live_battery_voltage_v=390.0)
    assert r.optimization_status == "optimal"
    assert r.recommended_mode == "Self Use"


def test_soc_floor_is_min_soc_when_starting_above_it():
    from app.core.optimizer import soc_floor_kwh
    assert soc_floor_kwh(0, initial_soc_kwh=5.0, min_soc_kwh=2.0) == 2.0
    assert soc_floor_kwh(30, initial_soc_kwh=5.0, min_soc_kwh=2.0) == 2.0


def test_soc_floor_ramps_back_up_from_below_min():
    """Starting under min_soc: no climb required in period 0, a steady rise after,
    and back to the full min_soc floor once the ramp completes."""
    from app.core.optimizer import soc_floor_kwh, SOC_FLOOR_RAMP_PERIODS
    floors = [soc_floor_kwh(t, initial_soc_kwh=1.6, min_soc_kwh=2.0) for t in range(40)]
    assert floors[0] == pytest.approx(1.6)
    assert all(b >= a for a, b in zip(floors, floors[1:]))
    assert floors[SOC_FLOOR_RAMP_PERIODS] == pytest.approx(2.0)
    assert floors[-1] == pytest.approx(2.0)


# Go-style night: 9.4p for 5 h then 33.3p; export 12p. Selling at 12p and
# refilling at 9.4p clears ~1.6p/kWh after losses — less than battery wear.
# Period 0 exports at 12.3p so it is uniquely the best slot to sell in (otherwise
# the LP is indifferent about *when* in the night it cycles).
_GO_NIGHT = [9.4]*10 + [33.33]*38


def _go_night_prices():
    prices = make_varying_prices(_GO_NIGHT)
    prices[0].export_price_pence = 12.3
    return prices


def test_overnight_cycling_happens_without_wear_cost(mock_settings):
    """Control: with wear cost 0 the marginal 12p/9.4p cycle is taken."""
    import app.core.settings_cache as sc
    sc._cache.update(battery_capacity_kwh="20.5", export_price_pence="12", battery_wear_cost_pence="0")
    r = _run(soc=60.0, solar=0.0, prices=_go_night_prices())
    assert r.recommended_mode == "Force Discharge"


def test_wear_cost_stops_marginal_overnight_cycling(mock_settings):
    import app.core.settings_cache as sc
    sc._cache.update(battery_capacity_kwh="20.5", export_price_pence="12", battery_wear_cost_pence="2")
    r = _run(soc=60.0, solar=0.0, prices=_go_night_prices())
    assert r.recommended_mode != "Force Discharge"


def test_wear_cost_still_exports_into_vpp_event(mock_settings):
    """A 100p VPP export easily beats 2p wear — Force Discharge must survive."""
    import app.core.settings_cache as sc
    from tests.conftest import make_varying_prices as mvp
    sc._cache.update(battery_capacity_kwh="20.5", battery_wear_cost_pence="2")
    prices = mvp([33.33]*48)
    prices[0].export_price_pence = 100.0
    r = _run(soc=80.0, solar=0.0, prices=prices)
    assert r.recommended_mode == "Force Discharge"


# ── Fortnightly SOC calibration (full charge) ──────────────────────────────

def test_calibration_due_forces_full_charge_in_cheapest_slot(mock_settings):
    """Flat-ish 20p day: normally no reason to charge. When calibration is due
    the battery must reach max_soc, and the cheapest slot (period 0) is used."""
    prices = make_varying_prices([19.0] + [20.0]*47)
    normal = _run(soc=50.0, solar=0.0, prices=prices)
    due = _run(soc=50.0, solar=0.0, prices=prices, calibration_due=True)
    assert normal.recommended_mode != "Force Charge"
    assert due.recommended_mode == "Force Charge"
    assert "calibration" in due.decision_reason.lower()


def test_calibration_keeps_charging_through_bms_taper(mock_settings):
    """At 99% the remaining top-up is tiny (< force_charge_threshold_kw) but the
    calibration needs the charge to run until the BMS tapers to zero."""
    r = _run(soc=99.0, solar=0.0, prices=make_prices(48, 20.0), calibration_due=True)
    assert r.recommended_mode == "Force Charge"


def test_calibration_skipped_when_max_soc_below_full(mock_settings):
    """Respect a user-lowered max_soc: no calibration target is added."""
    import app.core.settings_cache as sc
    sc._cache["battery_max_soc"] = "90"
    prices = make_varying_prices([19.0] + [20.0]*47)
    r = _run(soc=50.0, solar=0.0, prices=prices, calibration_due=True)
    assert r.recommended_mode != "Force Charge"


def test_flat_cheap_window_charges_from_the_start(mock_settings):
    """Go off-peak is one flat price for 5 h. The LP is indifferent *when* in
    that window to charge, but the real BMS tapers near full, so leaving the
    charge to the last slots risks missing the window. Charge from the start."""
    import app.core.settings_cache as sc
    sc._cache.update(battery_capacity_kwh="20.5", battery_wear_cost_pence="2")
    prices = make_varying_prices([9.4]*9 + [33.33]*39)
    assert _run(soc=40.0, solar=0.0, prices=prices).recommended_mode == "Force Charge"
    assert _run(soc=40.0, solar=0.0, prices=prices, calibration_due=True).recommended_mode == "Force Charge"


# ── Hold rule (hysteresis) for Force Charge ─────────────────────────────────
# A cheap period 0 with the BMS capping charging at 1 kW gives a planned charge
# of exactly 1 kW: between the 0.5 kW "stay" and the 1.5 kW "start" thresholds.
_CHEAP_NOW = [1.0] + [30.0]*47


def test_small_top_up_does_not_start_force_charge():
    r = _run(soc=10.0, solar=0.0, prices=make_varying_prices(_CHEAP_NOW),
             live_charge_rate_kw=1.0, current_mode="Self Use")
    assert r.recommended_mode == "Self Use"


def test_force_charge_already_running_continues_on_small_top_up():
    r = _run(soc=10.0, solar=0.0, prices=make_varying_prices(_CHEAP_NOW),
             live_charge_rate_kw=1.0, current_mode="Force Charge")
    assert r.recommended_mode == "Force Charge"


def test_force_charge_stops_below_stay_threshold():
    """Already charging, but the plan wants < 0.5 kW now: drop out."""
    r = _run(soc=10.0, solar=0.0, prices=make_varying_prices(_CHEAP_NOW),
             live_charge_rate_kw=0.3, current_mode="Force Charge")
    assert r.recommended_mode == "Self Use"


def test_load_profile_replaces_constant_load(mock_settings):
    """Battery pinned (min == max SOC) so every kWh of load is imported at 10p."""
    import app.core.settings_cache as sc
    sc._cache["battery_max_soc"] = "10"
    prices = make_prices(48, 10.0)
    flat = _run(soc=10.0, solar=0.0, prices=prices)
    profiled = _run(soc=10.0, solar=0.0, prices=prices, load_profile=[1.0] * 48)
    assert flat.objective_value == pytest.approx(2.0 * 10.0 * 0.5 * 48, abs=0.01)
    assert profiled.objective_value == pytest.approx(1.0 * 10.0 * 0.5 * 48, abs=0.01)


# The evening of 2 Jan 2027, before the next day's Agile prices had arrived
EVENING_PRICES = [26.0, 28.0, 41.2, 43.4, 42.4, 42.5, 42.3, 42.3, 31.3, 30.2, 29.2, 27.1, 26.3, 25.0, 23.5, 23.9]


def test_leftover_battery_is_not_sold_when_the_prices_run_out():
    sc._cache["export_price_pence"] = "12"
    plan = _run(soc=100.0, solar=0.0, prices=make_varying_prices(EVENING_PRICES)).plan
    assert sum(p.grid_export_kw for p in plan) == 0
    assert all(p.discharge_kw == pytest.approx(2.0) for p in plan)   # Still runs the house


def test_battery_is_still_sold_when_it_can_be_bought_back_for_less():
    sc._cache["export_price_pence"] = "15"
    plan = _run(soc=100.0, solar=0.0, prices=make_varying_prices([30.0] * 8 + [5.0] * 8)).plan
    assert sum(p.grid_export_kw for p in plan) > 0


def test_nothing_is_bought_only_to_be_left_over():
    sc._cache["export_price_pence"] = "12"
    plan = _run(soc=10.0, solar=0.0, prices=make_prices(16, 10.0)).plan
    assert sum(p.charge_kw for p in plan) == 0
