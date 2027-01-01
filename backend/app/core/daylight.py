"""Sunrise and sunset in the UK, for shaping the solar forecast.

Uses one fixed point in central England. Sunrise and sunset elsewhere in mainland Britain
are usually within half an hour of it, which is when panels make almost nothing anyway.
"""

import math
from datetime import date, datetime, time, timedelta
from typing import Tuple

LATITUDE = 53.0
LONGITUDE = -1.5
# The sun's centre at sunrise and sunset, allowing for refraction and its radius.
HORIZON_DEGREES = -0.833


def sunrise_sunset(day: date) -> Tuple[datetime, datetime]:
    """(sunrise, sunset) as naive UTC, accurate to a few minutes."""
    n = day.timetuple().tm_yday
    declination = math.radians(-23.44 * math.cos(2 * math.pi * (n + 10) / 365))
    b = 2 * math.pi * (n - 81) / 364
    equation_of_time_minutes = 9.87 * math.sin(2 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)
    latitude = math.radians(LATITUDE)
    cos_hour_angle = (
        math.sin(math.radians(HORIZON_DEGREES)) - math.sin(latitude) * math.sin(declination)
    ) / (math.cos(latitude) * math.cos(declination))
    half_day = timedelta(hours=math.degrees(math.acos(cos_hour_angle)) / 15)
    noon = datetime.combine(day, time(12)) - timedelta(
        minutes=LONGITUDE * 4 + equation_of_time_minutes
    )
    return noon - half_day, noon + half_day


def sun_strength(moment: datetime) -> float:
    """0 in the dark, rising to 1 at solar noon, for a naive UTC time."""
    sunrise, sunset = sunrise_sunset(moment.date())
    if not sunrise < moment < sunset:
        return 0.0
    return math.sin(math.pi * ((moment - sunrise) / (sunset - sunrise)))
