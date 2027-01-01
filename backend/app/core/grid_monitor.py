"""Notices a power cut from the inverter's own state, and sheds large loads during it.

Immersions are handled by the rules engine (see its grid outage guard). This module
turns off the other switches listed in outage_shed_entities, once per power cut, so
anything switched back on by hand stays on. When the grid has been back for a few
minutes it turns on again only what it turned off.
"""

import logging
from datetime import datetime, timedelta
from typing import List, Optional

from app.core.settings_cache import get_setting, get_setting_bool

logger = logging.getLogger(__name__)

# The grid must be back this long before loads return, in case it drops again.
RESTORE_AFTER = timedelta(minutes=5)


def grid_is_up(inverter_state: Optional[str]) -> Optional[bool]:
    """True or False if the inverter's state is clear, None if it isn't.

    Dropouts and faults are not treated as power cuts: the inverter has lost its own
    grid connection before while the house still had power.
    """
    state = (inverter_state or "").strip().lower()
    if "off grid" in state or "off-grid" in state or "eps" in state.split():
        return False
    if state in ("on grid", "on-grid"):
        return True
    return None


class GridMonitor:
    def __init__(self):
        self.outage_since: Optional[datetime] = None
        self._back_since: Optional[datetime] = None
        self._to_shed: List[str] = []
        self._shed: List[str] = []

    async def check(self, now: datetime, db) -> None:
        """Read the inverter's state and act on it. Called every minute."""
        from app.services.home_assistant import ha_client

        if not get_setting_bool("outage_response_enabled", False):
            self.__init__()
            return
        up = grid_is_up(await ha_client.get_state(
            get_setting("ha_entity_inverter_state", "sensor.foxinverter_inverter_state")))

        if up is False:
            self._back_since = None
            if self.outage_since is None:
                await self._start(now, db)
            await self._shed_loads(db)
        elif up is True and self.outage_since is not None:
            self._back_since = self._back_since or now
            if now - self._back_since >= RESTORE_AFTER:
                await self._end(now, db)

    async def _start(self, now: datetime, db) -> None:
        from app.models.overrides import ManualOverride
        from app.services.discord import send_discord_alert

        self.outage_since = now
        self._shed = []
        self._to_shed = []
        for entity in get_setting("outage_shed_entities", "").split(","):
            entity = entity.strip()
            if entity.startswith("switch."):
                self._to_shed.append(entity)
            elif entity:
                logger.warning(f"outage_shed_entities: ignoring '{entity}', only switch entities are supported")
        # A "keep on" set before the cut shouldn't keep a heater on through it. One set
        # during the cut is a deliberate choice, and wins.
        db.query(ManualOverride).filter(
            ManualOverride.is_active == True, ManualOverride.desired_state == True,  # noqa: E712
        ).update({"is_active": False, "cleared_at": now, "cleared_by": "grid_outage"})
        logger.warning("Grid is down: running on battery, shedding loads")
        await send_discord_alert("GridMind: the grid is down. Running on battery and turning off large loads.")

    async def _shed_loads(self, db) -> None:
        from app.core.action_executor import action_executor
        from app.services.home_assistant import ha_client

        for entity in list(self._to_shed):
            state = await ha_client.get_switch_state(entity)
            if state is None:
                continue   # Unavailable: try again next minute
            if state and not await action_executor.switch_load(entity, False, "Grid is down", db):
                continue
            self._to_shed.remove(entity)
            if state:
                self._shed.append(entity)

    async def _end(self, now: datetime, db) -> None:
        from app.core.action_executor import action_executor
        from app.services.discord import send_discord_alert
        from app.services.home_assistant import ha_client

        minutes = int((self._back_since - self.outage_since).total_seconds() // 60)
        for entity in self._shed:
            if await ha_client.get_switch_state(entity) is False:
                await action_executor.switch_load(entity, True, "Grid is back", db)
        self.__init__()
        logger.warning(f"Grid is back after about {minutes} minutes")
        await send_discord_alert(f"GridMind: the grid is back after about {minutes} minutes.")


grid_monitor = GridMonitor()
