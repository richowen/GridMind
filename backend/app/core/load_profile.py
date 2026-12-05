"""Time-of-day house load profile, learned from recorded history.

The optimizer needs to know how much the house will use in each half hour of
the plan. Live load readings are too jumpy for that (a kettle, an oven), so
instead we average what the house actually used in each half-hour slot of the
day over the last few weeks.

Source: the inverter's "load energy today" counter (kWh, resets at midnight),
recorded every optimization cycle in system_states.load_energy_today_kwh.
The counter is used rather than the live load power because the power sensor
reads negative during Force Charge, while the counter never goes backwards.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from app.utils import LOCAL_TZ

# Intervals longer than this between two readings are skipped (missed cycles,
# restarts) — the energy in them can't be placed in a slot reliably.
MAX_GAP = timedelta(minutes=15)
# A slot needs readings from at least this many different days before its
# average is trusted; otherwise the plan falls back to assumed_load_kw.
MIN_DAYS = 3
# How far back the profile looks.
HISTORY_DAYS = 21
# The inverter's load counter under-reads while it is force charging.
EXCLUDED_MODES = {"Force Charge"}


@dataclass
class LoadSample:
    timestamp: datetime          # naive UTC
    counter_kwh: float           # load energy today (resets at midnight)
    mode: Optional[str] = None   # inverter mode at that time


def _local_slot(utc_naive: datetime) -> int:
    """Half-hour slot of the UK local day (0 = 00:00-00:30 ... 47 = 23:30-24:00)."""
    local = utc_naive.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ)
    return local.hour * 2 + local.minute // 30


def _local_date(utc_naive: datetime):
    return utc_naive.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).date()


def slot_averages(samples: List[LoadSample], min_days: int = 1) -> Dict[int, float]:
    """Average load (kW) per local half-hour slot, for slots seen on ≥ min_days days."""
    energy: Dict[int, float] = defaultdict(float)
    hours: Dict[int, float] = defaultdict(float)
    days: Dict[int, set] = defaultdict(set)

    ordered = sorted(samples, key=lambda s: s.timestamp)
    for a, b in zip(ordered, ordered[1:]):
        gap = b.timestamp - a.timestamp
        if gap <= timedelta(0) or gap > MAX_GAP:
            continue
        delta = b.counter_kwh - a.counter_kwh
        if delta < 0:                       # midnight reset
            continue
        if a.mode in EXCLUDED_MODES or b.mode in EXCLUDED_MODES:
            continue
        slot = _local_slot(a.timestamp)
        energy[slot] += delta
        hours[slot] += gap.total_seconds() / 3600
        days[slot].add(_local_date(a.timestamp))

    return {
        slot: energy[slot] / hours[slot]
        for slot in hours
        if hours[slot] > 0 and len(days[slot]) >= min_days
    }


def build_load_profile(samples: List[LoadSample], prices, fallback_kw: float) -> List[float]:
    """Expected load (kW) for each price period; fallback_kw where history is thin."""
    averages = slot_averages(samples, min_days=MIN_DAYS)
    return [averages.get(_local_slot(p.valid_from), fallback_kw) for p in prices]


def load_profile_from_db(db, now: datetime, prices, fallback_kw: float) -> List[float]:
    """Build the profile from the last HISTORY_DAYS of recorded system states."""
    from app.models.optimization import SystemState

    rows = (
        db.query(SystemState.timestamp, SystemState.load_energy_today_kwh, SystemState.battery_mode)
        .filter(
            SystemState.timestamp >= now - timedelta(days=HISTORY_DAYS),
            SystemState.load_energy_today_kwh.isnot(None),
        )
        .all()
    )
    samples = [LoadSample(ts, kwh, mode) for ts, kwh, mode in rows]
    return build_load_profile(samples, prices, fallback_kw)
