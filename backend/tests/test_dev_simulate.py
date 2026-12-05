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
