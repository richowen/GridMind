"""How far to trust Solcast's forecast, learned from the last week.

Solcast can be out in the same direction for months: too high all autumn and winter when
the panels are shaded by a low sun, or too low after a settings change. So GridMind compares
each recent morning's forecast with the solar that followed, and scales the forecast to match.

Both figures come from system_states, recorded every optimization cycle:
solar_forecast_today_kwh is the energy still to come today, so its last value before
sunrise is the whole day's forecast, and solar_power_kw adds up to what was generated.
"""
from datetime import datetime, time, timedelta
from typing import List, NamedTuple, Optional

from app.core.daylight import sunrise_sunset
from app.core.load_profile import MAX_GAP

# How many days back to compare. In a test on March 2025 to December 2026, 7 days did as
# well as 14 and recovered faster when Solcast's error changed direction.
HISTORY_DAYS = 7
# With fewer usable days than this, the forecast is left alone.
MIN_DAYS = 3
# A day counts only if readings cover this much of its daylight.
MIN_COVERAGE = 0.9
# The forecast must have been read this soon before sunrise. Later than 00:30 UTC all year,
# so "still to come today" has already moved on to the new day.
FORECAST_WINDOW = timedelta(hours=3)
# The correction never goes outside these. Raising the forecast is the risky direction, since
# expecting too much sun leaves the battery short, so the upper limit is the tighter one.
MIN_FACTOR = 0.1
MAX_FACTOR = 1.5


class SolarDay(NamedTuple):
    forecast_kwh: float
    actual_kwh: float


def solar_day(rows, sunrise: datetime, sunset: datetime) -> Optional[SolarDay]:
    """Forecast and actual solar for one day, or None if the readings don't cover it.

    rows are (timestamp, solar_power_kw, solar_forecast_today_kwh), oldest first, naive UTC.
    """
    forecast = None
    actual = 0.0
    covered = timedelta(0)
    for row in rows:
        if sunrise - FORECAST_WINDOW <= row.timestamp <= sunrise and row.solar_forecast_today_kwh is not None:
            forecast = row.solar_forecast_today_kwh
    for a, b in zip(rows, rows[1:]):
        gap = b.timestamp - a.timestamp
        if a.solar_power_kw is None or gap > MAX_GAP or not sunrise <= a.timestamp < sunset:
            continue
        actual += a.solar_power_kw * gap.total_seconds() / 3600
        covered += gap
    if forecast is None or covered < MIN_COVERAGE * (sunset - sunrise):
        return None
    return SolarDay(forecast, actual)


def correction_factor(days: List[SolarDay]) -> float:
    """What to multiply the forecast by: total solar made over total solar forecast."""
    forecast = sum(d.forecast_kwh for d in days)
    if len(days) < MIN_DAYS or forecast <= 0:
        return 1.0
    return min(MAX_FACTOR, max(MIN_FACTOR, sum(d.actual_kwh for d in days) / forecast))


def solar_correction_from_db(db, now: datetime) -> float:
    """The correction learned from the HISTORY_DAYS days before today."""
    from app.models.optimization import SystemState

    # In the UK the sun is never up at midnight UTC, so a UTC date holds a whole solar day.
    today = datetime.combine(now.date(), time())
    rows = (
        db.query(SystemState.timestamp, SystemState.solar_power_kw, SystemState.solar_forecast_today_kwh)
        .filter(SystemState.timestamp >= today - timedelta(days=HISTORY_DAYS), SystemState.timestamp < today)
        .order_by(SystemState.timestamp)
        .all()
    )
    by_date = {}
    for row in rows:
        by_date.setdefault(row.timestamp.date(), []).append(row)
    days = [solar_day(day_rows, *sunrise_sunset(day)) for day, day_rows in by_date.items()]
    return correction_factor([d for d in days if d])
