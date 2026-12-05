"""The dev simulator must mirror the optimizer's calibration behaviour."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import dev


def _simulate(**overrides):
    app = FastAPI()
    app.include_router(dev.router, prefix="/api/v1")
    prices = [{"valid_from": f"2026-12-06T{h:02d}:{m:02d}:00Z", "price_pence": 19.0 if i == 0 else 20.0}
              for i, (h, m) in enumerate((h, m) for h in range(24) for m in (0, 30))]
    body = {"battery_soc": 50, "solar_power_kw": 0, "prices": prices, **overrides}
    return TestClient(app).post("/api/v1/dev/simulate", json=body).json()


def test_simulator_forces_calibration_charge():
    assert _simulate()["recommended_mode"] != "Force Charge"
    r = _simulate(calibration_due=True)
    assert r["recommended_mode"] == "Force Charge"
    assert "calibration" in r["decision_reason"].lower()


def _simulate_cheap_now(**overrides):
    app = FastAPI()
    app.include_router(dev.router, prefix="/api/v1")
    prices = [{"valid_from": f"2026-12-06T{h:02d}:{m:02d}:00Z", "price_pence": 1.0 if i == 0 else 30.0}
              for i, (h, m) in enumerate((h, m) for h in range(24) for m in (0, 30))]
    body = {"battery_soc": 10, "solar_power_kw": 0, "live_charge_rate_kw": 1.0, "prices": prices, **overrides}
    return TestClient(app).post("/api/v1/dev/simulate", json=body).json()


def test_simulator_mirrors_force_charge_hold_rule():
    """1 kW planned charge: below the 1.5 kW start bar, above the 0.5 kW stay bar."""
    assert _simulate_cheap_now()["recommended_mode"] == "Self Use"
    assert _simulate_cheap_now(current_mode="Force Charge")["recommended_mode"] == "Force Charge"
