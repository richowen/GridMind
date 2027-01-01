"""The solar forecast GridMind plans with: Open-Meteo's, or Solcast's if that isn't available."""
import logging
from datetime import datetime, timedelta
from typing import Dict, NamedTuple, Optional

from app.core.settings_cache import get_setting
from app.core.solar_correction import solar_correction_from_db
from app.utils import local_date

logger = logging.getLogger(__name__)

HALF_HOUR = timedelta(minutes=30)


class PlanForecast(NamedTuple):
    source: str                      # "open_meteo" or "solcast"
    periods: Dict[datetime, float]   # start of each half hour (naive UTC) -> average kW, uncorrected
    correction: float                # multiply by this: see core/solar_correction.py

    def remaining_today_kwh(self, now: datetime, solcast_remaining_kwh: Optional[float]) -> Optional[float]:
        """Solar still expected today after the correction. solcast_remaining_kwh is used
        when there are no half hours to add up."""
        if not self.periods:
            return None if solcast_remaining_kwh is None else self.correction * solcast_remaining_kwh
        return self.correction * sum(
            kw * (start + HALF_HOUR - max(start, now)) / timedelta(hours=1)
            for start, kw in self.periods.items()
            if start + HALF_HOUR > now and local_date(start) == local_date(now)
        )


async def get_plan_forecast(db, now: datetime) -> PlanForecast:
    from app.services.home_assistant import ha_client
    from app.services.open_meteo import open_meteo

    if get_setting("solar_forecast_source", "open_meteo") == "open_meteo":
        forecast = await open_meteo.get_forecast(now)
        if forecast:
            return PlanForecast(
                "open_meteo", forecast.periods, solar_correction_from_db(db, now, forecast.day_ahead))
        logger.warning("No recent Open-Meteo forecast, so using Solcast's")
    return PlanForecast(
        "solcast", await ha_client.get_solar_forecast_periods(), solar_correction_from_db(db, now))
