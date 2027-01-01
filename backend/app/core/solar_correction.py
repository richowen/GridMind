"""How far to trust a solar forecast, learned from the last week.

A forecast can be out in the same direction for months: too high all autumn and winter when
the panels are shaded by a low sun, or too low after a settings change. So GridMind compares
each recent day's forecast with the solar that followed, and scales the forecast to match.

What was generated comes from system_states, recorded every optimization cycle, by adding up
solar_power_kw. Open-Meteo supplies its own past forecasts. Solcast's come from
system_states too: solar_forecast_today_kwh is the energy still to come today, so its last
value before sunrise is the whole day's forecast.
"""
from datetime import date, datetime, time, timedelta
from typing import Dict, List, NamedTuple, Optional

from app.core.daylight import sunrise_sunset
from app.core.load_profile import MAX_GAP

# How many days back to compare. In a test on March 2025 to December 2026, 7 days did as
# well as 14 and recovered faster when Solcast's error changed direction.
HISTORY_DAYS = 7
# With fewer usable days than this, the forecast is left alone.
MIN_DAYS = 3
# A day counts only if readings cover this much of its daylight.
MIN_COVERAGE = 0.9
# Solcast's forecast must have been read this soon before sunrise. Later than 00:30 UTC all year,
# so "still to come today" has already moved on to the new day.
FORECAST_WINDOW = timedelta(hours=3)
# The correction never goes outside these. Raising the forecast is the risky direction, since
# expecting too much sun leaves the battery short, so the upper limit is the tighter one.
MIN_FACTOR = 0.1
MAX_FACTOR = 1.5


class SolarDay(NamedTuple):
    forecast_kwh: float
    actual_kwh: float


def solcast_forecast(rows, sunrise: datetime) -> Optional[float]:
    """Solcast's forecast for a day (kWh), from that day's rows, oldest first."""
    forecast = None
    for row in rows:
        if sunrise - FORECAST_WINDOW <= row.timestamp <= sunrise and row.solar_forecast_today_kwh is not None:
            forecast = row.solar_forecast_today_kwh
    return forecast


def solar_made(rows, sunrise: datetime, sunset: datetime) -> Optional[float]:
    """Solar generated in a day (kWh), or None if its rows, oldest first, don't cover it."""
    actual = 0.0
    covered = timedelta(0)
    for a, b in zip(rows, rows[1:]):
        gap = b.timestamp - a.timestamp
        if a.solar_power_kw is None or gap > MAX_GAP or not sunrise <= a.timestamp < sunset:
            continue
        actual += a.solar_power_kw * gap.total_seconds() / 3600
        covered += gap
    return actual if covered >= MIN_COVERAGE * (sunset - sunrise) else None


def correction_factor(days: List[SolarDay]) -> float:
    """What to multiply the forecast by: total solar made over total solar forecast."""
    forecast = sum(d.forecast_kwh for d in days)
    if len(days) < MIN_DAYS or forecast <= 0:
        return 1.0
    return min(MAX_FACTOR, max(MIN_FACTOR, sum(d.actual_kwh for d in days) / forecast))


def solar_correction_from_db(db, now: datetime, forecasts: Optional[Dict[date, float]] = None) -> float:
    """The correction learned from the HISTORY_DAYS days before today.

    forecasts maps recent UTC days to the kWh forecast for them. Without it, Solcast's
    stored forecasts are used.
    """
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
    days = []
    for day, day_rows in by_date.items():
        sunrise, sunset = sunrise_sunset(day)
        forecast = solcast_forecast(day_rows, sunrise) if forecasts is None else forecasts.get(day)
        actual = solar_made(day_rows, sunrise, sunset)
        if forecast is not None and actual is not None:
            days.append(SolarDay(forecast, actual))
    return correction_factor(days)
