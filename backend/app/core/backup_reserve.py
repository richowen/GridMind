"""How much battery to hold back for a power cut, and why.

Two levels: a normal reserve, and a higher one while a storm warning or power cut is
close. current_target() gives the level for now. The optimizer plans around it, and
action_executor.apply_reserve() sets it as the inverter's on-grid minimum so the
battery can't drain past it in Self Use.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from app.core.settings_cache import get_setting, get_setting_bool, get_setting_float
from app.services.risk_feeds import RiskWindow, fetch_met_office, fetch_power_cuts

logger = logging.getLogger(__name__)

INVERTER_MIN_PERCENT = 10   # The Fox setting accepts 10-100


@dataclass(frozen=True)
class ReserveTarget:
    percent: int
    reason: str
    risk: Optional[RiskWindow] = None      # Set while the higher level applies
    reserve_by: Optional[datetime] = None  # When the reserve must be in place (naive UTC)


@dataclass
class FeedStatus:
    windows: List[RiskWindow]
    checked_at: Optional[datetime] = None  # Last successful check
    error: Optional[str] = None            # Why the latest check failed


class RiskMonitor:
    """Keeps the latest warnings from each feed in memory.

    If a check fails, the warnings already known stay until they expire, and the
    error is kept so the UI and API can show that the feed isn't working.
    """

    def __init__(self):
        self.feeds: Dict[str, FeedStatus] = {}

    async def refresh(self, now: datetime) -> None:
        if not get_setting_bool("risk_warnings_enabled", False):
            self.feeds = {}
            return
        checks = {}
        region = get_setting("risk_met_office_region", "").strip()
        if region:
            checks["met_office"] = lambda: fetch_met_office(
                now, region, get_setting("risk_met_office_area", ""),
                get_setting("risk_met_office_min_level", "yellow"),
                get_setting("risk_met_office_hazards", "").split(","),
            )
        postcode = get_setting("risk_power_cut_postcode", "").strip()
        if postcode:
            checks["power_cut"] = lambda: fetch_power_cuts(now, postcode)

        self.feeds = {name: self.feeds.get(name, FeedStatus([])) for name in checks}
        for name, check in checks.items():
            try:
                self.feeds[name] = FeedStatus(await check(), checked_at=now)
            except Exception as e:
                logger.warning(f"Risk feed {name} failed: {e!r}")
                self.feeds[name].error = str(e) or type(e).__name__

    def windows(self, now: datetime) -> List[RiskWindow]:
        """Every known warning that hasn't ended, soonest first."""
        return sorted((w for f in self.feeds.values() for w in f.windows if w.end > now), key=lambda w: w.start)


risk_monitor = RiskMonitor()


def current_target(now: datetime) -> Optional[ReserveTarget]:
    """The reserve to hold now, or None when the feature is off."""
    if not get_setting_bool("backup_reserve_enabled", False):
        return None

    lowest = max(INVERTER_MIN_PERCENT, get_setting_float("battery_min_soc", 10))
    highest = max(lowest, get_setting_float("battery_max_soc", 100))

    def clamp(percent: float) -> int:
        return round(min(max(percent, lowest), highest))

    normal = clamp(get_setting_float("backup_reserve_percent", 30))
    raised = max(normal, clamp(get_setting_float("backup_reserve_risk_percent", 50)))
    lead = timedelta(hours=get_setting_float("risk_lead_hours", 12))
    risk = next((w for w in risk_monitor.windows(now) if w.start - lead <= now), None)
    if risk is None:
        return ReserveTarget(normal, "Normal backup reserve")
    return ReserveTarget(raised, risk.title, risk, max(risk.start, now))


def backup_payload(now: datetime) -> Optional[dict]:
    """Backup status for the dashboard's WebSocket messages. None when nothing is switched on."""
    from app.core.grid_monitor import grid_monitor

    target = current_target(now)
    windows = risk_monitor.windows(now)
    errors = {name: f.error for name, f in risk_monitor.feeds.items() if f.error}
    if target is None and not windows and not errors and grid_monitor.outage_since is None:
        return None
    return {
        "reserve_percent": target.percent if target else None,
        "is_raised": bool(target and target.risk),
        "outage_since": grid_monitor.outage_since.isoformat() + "Z" if grid_monitor.outage_since else None,
        "feed_errors": errors,
        "risks": [
            {"source": w.source, "title": w.title, "url": w.url,
             "start": w.start.isoformat() + "Z", "end": w.end.isoformat() + "Z"}
            for w in windows
        ],
    }
