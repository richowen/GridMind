"""How much battery to hold back for a power cut, and why.

Two parts:
- A minimum the plan never goes below, from current_target(). It is higher while a storm
  warning or power cut is close.
- An aim above it, from aim_profile(): enough for the next few hours of usual use less
  forecast solar, so it moves through the day. The optimizer may dip below the aim when
  prices make that worth it.

Each cycle inverter_level() turns the plan into the inverter's on-grid minimum, which
action_executor.apply_reserve() sets so the battery can't drain past it in Self Use.
"""

import logging
import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import accumulate
from typing import Dict, List, Optional

from app.core.settings_cache import get_setting, get_setting_bool, get_setting_float
from app.services.risk_feeds import RiskWindow, fetch_met_office, fetch_power_cuts

logger = logging.getLogger(__name__)

INVERTER_MIN_PERCENT = 10   # The Fox setting accepts 10-100
LEVEL_STEP_PERCENT = 5      # Move the inverter's minimum in steps, so it changes a few times a day
SLOTS_PER_DAY = 48
IDLE_KW = 0.1               # Planned power below this counts as leaving the battery alone
IDLE_DRIFT_PERCENT = 5      # How far an idle battery may drift below its minimum before the minimum follows
# Feeds are checked every 15 minutes. Say one isn't working once it has failed for this long.
FEED_ERROR_AFTER = timedelta(hours=1)
# Aim for this much more than usual use, because half of all evenings are busier than usual.
BUSY_MARGIN = 1.3


@dataclass(frozen=True)
class ReserveTarget:
    percent: int
    reason: str
    risk: Optional[RiskWindow] = None      # Set while the higher level applies
    reserve_by: Optional[datetime] = None  # When the reserve must be in place (naive UTC)
    saving: bool = False                   # The plan neither charges nor uses the battery now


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

    def errors(self, now: datetime) -> Dict[str, str]:
        """Feeds to report as not working: no successful check yet, or none for FEED_ERROR_AFTER."""
        return {
            name: f.error for name, f in self.feeds.items()
            if f.error and (f.checked_at is None or now - f.checked_at >= FEED_ERROR_AFTER)
        }


risk_monitor = RiskMonitor()


def current_target(now: datetime) -> Optional[ReserveTarget]:
    """The reserve to hold now, or None when the feature is off."""
    if not get_setting_bool("backup_reserve_enabled", False):
        return None

    lowest = max(INVERTER_MIN_PERCENT, get_setting_float("battery_min_soc", 10))
    highest = max(lowest, get_setting_float("battery_max_soc", 100))

    def clamp(percent: float) -> int:
        return round(min(max(percent, lowest), highest))

    normal = clamp(get_setting_float("backup_reserve_percent", 15))
    raised = max(normal, clamp(get_setting_float("backup_reserve_risk_percent", 50)))
    lead = timedelta(hours=get_setting_float("risk_lead_hours", 12))
    risk = next((w for w in risk_monitor.windows(now) if w.start - lead <= now), None)
    if risk is None:
        return ReserveTarget(normal, "Normal backup reserve")
    return ReserveTarget(raised, risk.title, risk, max(risk.start, now))


def battery_use(load_profile: List[float], solar_profile: List[float], margin: float = 1.0) -> List[float]:
    """What a power cut would take from the battery (kW) in each half hour: usual load, times
    margin, less solar. Negative where solar would be charging it. Pass a cautious solar
    forecast: one that turns out too high leaves the house short."""
    return [load * margin - solar for load, solar in zip(load_profile, solar_profile)]


def _use_at(use: List[float], slot: int) -> float:
    """Battery use in a slot, taking later days to be like the last one in the profile."""
    while slot >= len(use):
        slot -= SLOTS_PER_DAY
    return use[slot] if slot >= 0 else sum(use) / len(use)


def _kwh_per_percent() -> float:
    """Energy the house gets from 1% of the battery."""
    return get_setting_float("battery_capacity_kwh", 10.6) / 100 * get_setting_float("battery_efficiency", 0.95)


def aim_profile(use: List[float], off_grid_min: float) -> Optional[List[float]]:
    """Battery % to aim for at the end of each half hour: enough for the hours that follow.

    use comes from battery_use(), one value per half hour from now. Solar that arrives
    later in the window can't help before then, so this covers the lowest point on the way.
    """
    slots = round(get_setting_float("backup_reserve_hours", 3) * 2)
    if slots <= 0 or not use:
        return None
    highest = get_setting_float("battery_max_soc", 100)
    per_percent = _kwh_per_percent()
    aim = []
    for t in range(len(use)):
        needed = max(accumulate((_use_at(use, t + k) * 0.5 for k in range(1, slots + 1)), initial=0.0))
        aim.append(min(highest, off_grid_min + needed / per_percent))
    return aim


def cover_hours(soc: float, off_grid_min: float, use: List[float]) -> Optional[float]:
    """How long the battery would run the house from now, up to 24 hours."""
    if not use:
        return None
    full = (100 - off_grid_min) * _kwh_per_percent()
    left = max(0.0, soc - off_grid_min) * _kwh_per_percent()
    for t in range(SLOTS_PER_DAY):
        needed = _use_at(use, t) * 0.5
        if needed > left:
            return round((t + left / needed) * 0.5, 1)
        left = min(full, left - needed)
    return 24.0


def inverter_level(target: ReserveTarget, aim: Optional[List[float]], plan: list) -> ReserveTarget:
    """What the inverter's minimum should be now: the aim, or lower while the plan is using
    the battery below it. level_to_write() then decides how much of a rise is safe, and holds
    the battery where it is while the plan is saving it for later."""
    now = plan[0] if plan else None
    if now and now.charge_kw <= IDLE_KW and now.discharge_kw <= IDLE_KW:
        target = replace(target, saving=True)
    if not aim:
        return target
    level = LEVEL_STEP_PERCENT * round(aim[0] / LEVEL_STEP_PERCENT)
    if now and now.discharge_kw > IDLE_KW:
        level = min(level, LEVEL_STEP_PERCENT * math.floor(now.soc_end_percent / LEVEL_STEP_PERCENT))
    if level <= target.percent:
        return target
    return replace(target, percent=level, reason="Holding battery for the next few hours")


def level_to_write(wanted: int, current: float, soc: float, saving: bool = False) -> int:
    """The minimum to send to the inverter, given the one it has and the battery's level.

    Raising the minimum above the battery's level makes the Fox charge from the grid at
    about 2 kW straight away, whatever the price. So a rise stops at the battery's level and
    carries on as GridMind charges it. An idle battery also drifts a few percent below its
    minimum; that is no reason to lower it, which would let the house use the battery.

    Self Use runs the house from the battery down to the minimum. So when the plan is saving
    the battery, the minimum goes to exactly the battery's level, even above the one wanted.
    """
    if saving:
        if 0 <= current - soc <= IDLE_DRIFT_PERCENT:
            return round(current)
        return max(INVERTER_MIN_PERCENT, math.floor(soc))
    if wanted <= current or wanted <= soc:
        return wanted
    return max(round(current), LEVEL_STEP_PERCENT * math.floor(soc / LEVEL_STEP_PERCENT))


@dataclass(frozen=True)
class Cover:
    hours: Optional[float]         # Usual use the battery could supply now
    aim_percent: Optional[int]     # Level being aimed for now


@dataclass(frozen=True)
class Saving:
    """The battery is being held where it is, because the plan has a better use for it later."""
    percent: int                # The inverter's minimum
    until: Optional[datetime]   # When the plan next charges or uses the battery (naive UTC)


def saving_status(target: Optional[ReserveTarget], minimum: Optional[int], plan: list) -> Optional[Saving]:
    """What to tell the user about a hold, given the minimum in force and the plan."""
    if not target or not target.saving or minimum is None:
        return None
    return Saving(minimum, next(
        (p.valid_from for p in plan if p.charge_kw > IDLE_KW or p.discharge_kw > IDLE_KW), None))


# From the latest optimization cycle, for the dashboard and the agent API.
latest_cover: Optional[Cover] = None
latest_saving: Optional[Saving] = None


def backup_payload(now: datetime) -> Optional[dict]:
    """Backup status for the dashboard's WebSocket messages. None when nothing is switched on."""
    from app.core.grid_monitor import grid_monitor

    target = current_target(now)
    windows = risk_monitor.windows(now)
    errors = risk_monitor.errors(now)
    if target is None and not windows and not errors and grid_monitor.outage_since is None:
        return None
    return {
        "reserve_percent": target.percent if target else None,
        "aim_percent": latest_cover.aim_percent if target and latest_cover else None,
        "aim_hours": get_setting_float("backup_reserve_hours", 3),
        "cover_hours": latest_cover.hours if target and latest_cover else None,
        "is_raised": bool(target and target.risk),
        "saving_percent": latest_saving.percent if latest_saving else None,
        "saving_until": latest_saving.until.isoformat() + "Z" if latest_saving and latest_saving.until else None,
        "outage_since": grid_monitor.outage_since.isoformat() + "Z" if grid_monitor.outage_since else None,
        "feed_errors": errors,
        "risks": [
            {"source": w.source, "title": w.title, "url": w.url,
             "start": w.start.isoformat() + "Z", "end": w.end.isoformat() + "Z"}
            for w in windows
        ],
    }
