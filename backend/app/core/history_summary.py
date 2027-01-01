"""Summarise stored system states into time buckets for GET /agent/history."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

from app.core.load_profile import MAX_GAP
from app.utils import LOCAL_TZ


def bucket_bounds(ts: datetime, resolution: str) -> Tuple[datetime, datetime]:
    """(start, end) in naive UTC of the bucket holding ts. Days are UK local days."""
    if resolution == "day":
        midnight = ts.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).replace(
            hour=0, minute=0, second=0, microsecond=0, fold=0
        )
        # Adding a day to an aware local time keeps the wall clock, so clock-change
        # days correctly come out 23 or 25 hours long.
        return tuple(
            d.astimezone(timezone.utc).replace(tzinfo=None)
            for d in (midnight, midnight + timedelta(days=1))
        )
    if resolution == "hour":
        start = ts.replace(minute=0, second=0, microsecond=0)
        return start, start + timedelta(hours=1)
    start = ts.replace(minute=ts.minute // 30 * 30, second=0, microsecond=0)
    return start, start + timedelta(minutes=30)


def summarise(rows, resolution: str) -> List[dict]:
    """Bucket rows (timestamp, battery_soc, battery_mode, solar_power_kw,
    current_price_pence, load_energy_today_kwh), ordered oldest first.

    Energy and mode time come from the gap between neighbouring readings, counted in
    the bucket of the earlier one. Gaps over MAX_GAP are skipped, not guessed.
    """
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        groups[bucket_bounds(row.timestamp, resolution)].append(i)

    buckets = []
    for (start, end), indexes in sorted(groups.items()):
        solar_kwh = load_kwh = None
        minutes = 0.0
        modes = defaultdict(float)
        for i in indexes:
            if i + 1 >= len(rows):
                continue
            a, b = rows[i], rows[i + 1]
            gap = b.timestamp - a.timestamp
            if gap <= timedelta(0) or gap > MAX_GAP:
                continue
            gap_minutes = gap.total_seconds() / 60
            minutes += gap_minutes
            modes[a.battery_mode or "unknown"] += gap_minutes
            if a.solar_power_kw is not None:
                solar_kwh = (solar_kwh or 0.0) + a.solar_power_kw * gap_minutes / 60
            if a.load_energy_today_kwh is not None and b.load_energy_today_kwh is not None:
                delta = b.load_energy_today_kwh - a.load_energy_today_kwh
                if delta >= 0:  # negative = the counter's midnight reset
                    load_kwh = (load_kwh or 0.0) + delta

        socs = [rows[i].battery_soc for i in indexes if rows[i].battery_soc is not None]
        prices = [rows[i].current_price_pence for i in indexes if rows[i].current_price_pence is not None]
        buckets.append({
            "start": start,
            "end": end,
            "samples": len(indexes),
            "soc_percent_mean": round(sum(socs) / len(socs), 1) if socs else None,
            "soc_percent_min": min(socs) if socs else None,
            "soc_percent_max": max(socs) if socs else None,
            "solar_kwh": round(solar_kwh, 3) if solar_kwh is not None else None,
            "load_kwh": round(load_kwh, 3) if load_kwh is not None else None,
            "import_price_pence_mean": round(sum(prices) / len(prices), 2) if prices else None,
            "minutes_measured": round(minutes, 1),
            "minutes_by_mode": {m: round(v, 1) for m, v in modes.items()},
        })
    return buckets
