"""Notices a power cut from the inverter's own state, and sheds large loads during it.

Immersions are handled by the rules engine (see its grid outage guard). This module
keeps off the other switches and thermostats listed in outage_shed_entities. It checks
them every minute, because schedules outside GridMind (Node-RED, Home Assistant) can turn
them back on mid-cut. To use one during a cut, take it off the list.

Nothing is turned back on afterwards. A schedule may have passed its "off" time during
the cut, and would then leave the device running until its next run, days later.
"""

import logging
from datetime import datetime, timedelta
from typing import List, Optional

from app.core.settings_cache import get_setting, get_setting_bool

logger = logging.getLogger(__name__)

# The grid must be back this long before the power cut counts as over, in case it drops again.
OVER_AFTER = timedelta(minutes=5)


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
        self._turned_off: List[str] = []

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
            if now - self._back_since >= OVER_AFTER:
                await self._end()

    async def _start(self, now: datetime, db) -> None:
        from app.models.overrides import ManualOverride
        from app.services.discord import send_discord_alert

        self.outage_since = now
        self._turned_off = []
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

        for entity in self._listed():
            state = await ha_client.get_state(entity)
            if state in (None, "unavailable", "unknown", "off"):
                continue
            if await action_executor.turn_off_load(entity, state, db) and entity not in self._turned_off:
                self._turned_off.append(entity)

    @staticmethod
    def _listed() -> List[str]:
        entities = [e.strip() for e in get_setting("outage_shed_entities", "").split(",") if e.strip()]
        supported = [e for e in entities if e.startswith(("switch.", "climate."))]
        if len(supported) < len(entities):
            logger.warning("outage_shed_entities: only switch and climate entities are supported, ignoring "
                           + ", ".join(e for e in entities if e not in supported))
        return supported

    async def _end(self) -> None:
        from app.services.discord import send_discord_alert

        minutes = int((self._back_since - self.outage_since).total_seconds() // 60)
        message = f"the grid is back after about {minutes} minutes."
        if self._turned_off:
            message += f" Turned off and not turned back on: {', '.join(self._turned_off)}."
        self.__init__()
        logger.warning(f"Grid monitor: {message}")
        await send_discord_alert(f"GridMind: {message}")


grid_monitor = GridMonitor()
