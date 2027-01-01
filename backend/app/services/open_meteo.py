"""Solar forecast from Open-Meteo's free weather forecasts (https://open-meteo.com).

Open-Meteo gives the sunlight falling on a tilted panel for each hour. Panel size and losses
turn that into power. One request also returns what it forecast a day ahead for each recent
day, which core/solar_correction.py compares with the solar that followed.

The location comes from Home Assistant and is rounded to about 10 km before it is sent.
"""
import logging
from datetime import date, datetime, timedelta
from typing import Dict, NamedTuple, Optional

import httpx

from app.core.settings_cache import get_setting_float
from app.core.solar_correction import HISTORY_DAYS

logger = logging.getLogger(__name__)
# httpx logs each address it calls, and this one has the location in it.
logging.getLogger("httpx").addFilter(lambda record: "open-meteo.com" not in record.getMessage())

# This address serves past forecasts as well as the current one.
URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
SUNLIGHT = "global_tilted_irradiance"  # W per square metre, the average over the hour before
DAY_AHEAD = f"{SUNLIGHT}_previous_day1"
# Closest of four weather models to this house's solar over 642 days to December 2026.
MODEL = "ecmwf_ifs025"
# Wiring, heat and dirt, then the inverter. The learned correction makes up for the rest.
SYSTEM_EFFICIENCY = 0.82 * 0.96
# New weather runs arrive every 6 hours, so asking hourly is plenty.
REFRESH = timedelta(hours=1)
RETRY = timedelta(minutes=10)
# After this long without an answer, stop using the last one.
MAX_AGE = timedelta(hours=12)


class SolarForecast(NamedTuple):
    periods: Dict[datetime, float]   # start of each half hour (naive UTC) -> average kW
    day_ahead: Dict[date, float]     # recent UTC day -> kWh forecast the day before


def parse(hourly: dict, panel_kw: float) -> SolarForecast:
    periods: Dict[datetime, float] = {}
    day_ahead: Dict[date, float] = {}
    hours: Dict[date, int] = {}
    factor = panel_kw * SYSTEM_EFFICIENCY / 1000
    for i, stamp in enumerate(hourly["time"]):
        start = datetime.fromisoformat(stamp) - timedelta(hours=1)
        now, before = hourly[SUNLIGHT][i], hourly[DAY_AHEAD][i]
        if now is not None:
            periods[start] = periods[start + timedelta(minutes=30)] = now * factor
        if before is not None:
            day_ahead[start.date()] = day_ahead.get(start.date(), 0.0) + before * factor
            hours[start.date()] = hours.get(start.date(), 0) + 1
    return SolarForecast(periods, {d: kwh for d, kwh in day_ahead.items() if hours[d] == 24})


class OpenMeteoClient:
    def __init__(self):
        self._forecast: Optional[SolarForecast] = None
        self._fetched_at: Optional[datetime] = None
        self._tried_at: Optional[datetime] = None

    async def _fetch(self) -> SolarForecast:
        from app.services.home_assistant import ha_client

        latitude, longitude = await ha_client.get_location()
        params = {
            "latitude": round(latitude, 1),
            "longitude": round(longitude, 1),
            "tilt": get_setting_float("solar_panel_tilt", 10.0),
            # Open-Meteo counts from south: east is negative, west positive.
            "azimuth": (get_setting_float("solar_panel_direction", 210.0) % 360) - 180,
            "models": MODEL,
            "hourly": f"{SUNLIGHT},{DAY_AHEAD}",
            "past_days": HISTORY_DAYS + 1,
            "forecast_days": 3,
            "timezone": "GMT",
        }
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(URL, params=params)
        response.raise_for_status()
        return parse(response.json()["hourly"], get_setting_float("solar_panel_kwp", 10.6))

    async def get_forecast(self, now: datetime) -> Optional[SolarForecast]:
        """The latest forecast, or None if there hasn't been one for MAX_AGE."""
        fresh = self._fetched_at and now - self._fetched_at < REFRESH
        waiting = self._tried_at and now - self._tried_at < RETRY
        if not fresh and not waiting:
            self._tried_at = now
            try:
                self._forecast, self._fetched_at = await self._fetch(), now
            except Exception as e:
                # Not the message, which can have the location in it too.
                logger.warning(f"Open-Meteo solar forecast failed: {type(e).__name__}")
        if self._fetched_at is None or now - self._fetched_at > MAX_AGE:
            return None
        return self._forecast


open_meteo = OpenMeteoClient()
