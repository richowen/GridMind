"""Power cut response: detection, load shedding, and leaving the inverter alone."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.core.settings_cache as sc
import app.models  # noqa: F401
from app.core.grid_monitor import GridMonitor, grid_is_up, grid_monitor
from app.core.rules_engine import SystemState, rules_engine
from app.database import Base
from app.models import ImmersionDevice, ManualOverride, SystemAction
from app.services.home_assistant import ha_client

NOW = datetime(2027, 1, 1, 12, 0)


@pytest.mark.parametrize("state, up", [
    ("On Grid", True), ("Off Grid / EPS", False), ("Off Grid", False), ("EPS", False),
    ("unavailable", None), (None, None), ("Checking", None), ("Grid Lost Fault", None),
])
def test_only_clear_states_count(state, up):
    assert grid_is_up(state) is up


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


@pytest.fixture
def house(monkeypatch):
    sc._cache.update({"outage_response_enabled": "true",
                      "outage_shed_entities": "switch.ac, switch.towel, switch.missing, climate.rail, light.lamp"})
    h = {"sensor.foxinverter_inverter_state": "On Grid", "switch.ac": "on", "switch.towel": "off",
         "climate.rail": "heat", "light.lamp": "on"}

    async def get_state(entity):
        return h.get(entity, "unavailable")

    async def set_switch(entity, on):
        h[entity] = "on" if on else "off"
        return True

    async def set_mode(entity, mode):
        h[entity] = mode
        return True
    monkeypatch.setattr(ha_client, "get_state", get_state)
    monkeypatch.setattr(ha_client, "set_hvac_mode", set_mode)
    monkeypatch.setattr(ha_client, "set_switch", set_switch)
    with patch("app.services.discord.send_discord_alert", AsyncMock()) as alert:
        h["alert"] = alert
        yield h


async def run(monitor, db, house, minute, inverter):
    house["sensor.foxinverter_inverter_state"] = inverter
    await monitor.check(NOW + timedelta(minutes=minute), db)


async def test_sheds_until_the_grid_has_been_back_five_minutes(db, house):
    m = GridMonitor()
    await run(m, db, house, 0, "On Grid")
    assert m.outage_since is None and house["switch.ac"] == "on"
    await run(m, db, house, 1, "Off Grid / EPS")
    assert m.outage_since == NOW + timedelta(minutes=1)
    assert house["switch.ac"] == house["climate.rail"] == "off"
    assert house["light.lamp"] == "on"             # Only switches and thermostats are touched
    await run(m, db, house, 2, "unavailable")     # A dropout doesn't end the power cut
    assert m.outage_since
    await run(m, db, house, 30, "On Grid")
    await run(m, db, house, 32, "Off Grid / EPS")  # Grid drops again: start the wait over
    await run(m, db, house, 33, "On Grid")
    await run(m, db, house, 37, "On Grid")
    assert m.outage_since and house["switch.ac"] == "off"
    await run(m, db, house, 38, "On Grid")
    assert m.outage_since is None
    assert house["switch.ac"] == house["climate.rail"] == "off"   # Nothing is turned back on
    assert [(a.entity_id, a.old_value, a.new_value) for a in db.query(SystemAction)] == [
        ("switch.ac", "on", "off"), ("climate.rail", "heat", "off")]
    assert "not turned back on: switch.ac, climate.rail." in house["alert"].await_args.args[0]
    assert house["alert"].await_count == 2


async def test_load_turned_on_by_a_schedule_is_turned_off_again(db, house):
    m = GridMonitor()
    await run(m, db, house, 0, "Off Grid / EPS")
    house["switch.ac"] = house["switch.towel"] = "on"
    await run(m, db, house, 1, "Off Grid / EPS")
    assert house["switch.ac"] == house["switch.towel"] == "off"


async def test_load_taken_off_the_list_is_left_alone(db, house):
    m = GridMonitor()
    await run(m, db, house, 0, "Off Grid / EPS")
    sc._cache["outage_shed_entities"] = "climate.rail"
    house["switch.ac"] = "on"
    await run(m, db, house, 1, "Off Grid / EPS")
    assert house["switch.ac"] == "on"


async def test_failed_switch_off_is_tried_again(db, house, monkeypatch):
    from app.services.home_assistant import ha_client
    working = ha_client.set_switch
    monkeypatch.setattr(ha_client, "set_switch", AsyncMock(return_value=False))
    m = GridMonitor()
    await run(m, db, house, 0, "Off Grid / EPS")
    assert house["switch.ac"] == "on"
    monkeypatch.setattr(ha_client, "set_switch", working)
    await run(m, db, house, 1, "Off Grid / EPS")
    assert house["switch.ac"] == "off"


async def test_unavailable_load_is_shed_when_it_returns(db, house):
    m = GridMonitor()
    await run(m, db, house, 0, "Off Grid / EPS")
    house["switch.missing"] = "on"
    await run(m, db, house, 1, "Off Grid / EPS")
    assert house["switch.missing"] == "off"


async def test_does_nothing_when_switched_off(db, house):
    sc._cache["outage_response_enabled"] = "false"
    m = GridMonitor()
    await run(m, db, house, 0, "Off Grid / EPS")
    assert m.outage_since is None and house["switch.ac"] == "on"


async def test_keep_on_override_from_before_the_cut_is_cleared(db, house):
    db.add(ImmersionDevice(id=1, name="a", display_name="A", switch_entity_id="switch.a"))
    for wanted in (True, False):
        db.add(ManualOverride(immersion_id=1, immersion_name="a", desired_state=wanted,
                              created_at=NOW, expires_at=NOW + timedelta(hours=2)))
    db.commit()
    await run(GridMonitor(), db, house, 0, "Off Grid / EPS")
    db.expire_all()
    assert {o.desired_state: o.is_active for o in db.query(ManualOverride)} == {True: False, False: True}


def test_immersion_off_while_grid_is_down_unless_overridden():
    state = SystemState(battery_soc=90, solar_power_kw=0, current_price_pence=-5)
    override = ManualOverride(desired_state=True, expires_at=datetime(2100, 1, 1))
    assert rules_engine.evaluate(None, state, 20, grid_down=True).source == "grid_outage"
    assert rules_engine.evaluate(None, state, 20, active_override=override, grid_down=True).action is True


@pytest.mark.parametrize("down", [True, False])
async def test_inverter_gets_no_commands_while_the_grid_is_down(monkeypatch, down):
    from app.core import scheduler
    from app.core.action_executor import action_executor
    from tests.test_scheduler_soc import _run_loop
    monkeypatch.setattr(grid_monitor, "outage_since", NOW if down else None)
    monkeypatch.setattr(scheduler, "last_optimization", None)
    with patch.object(action_executor, "apply_reserve", AsyncMock()) as apply_reserve:
        _, apply_battery = await _run_loop(soc=50.0)
    assert apply_battery.called is apply_reserve.called is (not down)
    assert (scheduler.last_optimization[1].optimization_status == "grid_down") is down
