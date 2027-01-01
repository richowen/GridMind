"""Tests for the correction learned from recent forecasts."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import app.models  # noqa: F401  (registers every table)
from app.core.daylight import sunrise_sunset
from app.core.optimizer import PricePeriod
from app.core.scheduler import _build_solar_forecast_profile
from app.core.solar_correction import (
    HISTORY_DAYS, MAX_FACTOR, MIN_DAYS, MIN_FACTOR, SolarDay, correction_factor, solar_correction_from_db,
)
from app.database import Base
from app.models.optimization import SystemState

NEW_YEAR = datetime(2027, 1, 1, 12, 30)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


def add_day(db, day, forecast_kwh, actual_kwh, missing=()):
    """A reading every 5 minutes. Solar is level from sunrise to sunset; the forecast still
    to come falls away after sunrise, as Solcast's does. missing = (from, to) hours UTC."""
    sunrise, sunset = sunrise_sunset(day)
    power = actual_kwh / ((sunset - sunrise) / timedelta(hours=1))
    for i in range(288):
        t = datetime.combine(day, datetime.min.time()) + timedelta(minutes=5 * i)
        if missing and missing[0] <= t.hour < missing[1]:
            continue
        up = sunrise <= t < sunset
        remaining = forecast_kwh * min(1, max(0, (sunset - t) / (sunset - sunrise)))
        db.add(SystemState(timestamp=t, solar_power_kw=power if up else 0.0, solar_forecast_today_kwh=remaining))


def add_days(db, n, forecast_kwh, actual_kwh, today=NEW_YEAR.date(), **kwargs):
    for i in range(1, n + 1):
        add_day(db, today - timedelta(days=i), forecast_kwh, actual_kwh, **kwargs)


@pytest.mark.parametrize("now", [NEW_YEAR, datetime(2026, 6, 21, 12), datetime(2026, 6, 21, 0, 2)])
def test_learns_how_far_out_solcast_has_been(db, now):
    """Winter, and summer, when UK midnight is 23:00 UTC and the sun is up before 04:00 UTC."""
    add_days(db, HISTORY_DAYS, forecast_kwh=5.0, actual_kwh=1.5, today=now.date())
    assert solar_correction_from_db(db, now) == pytest.approx(0.3, abs=0.01)


def test_today_and_older_days_are_ignored(db):
    add_days(db, HISTORY_DAYS, 5.0, 2.5)
    add_day(db, NEW_YEAR.date(), 5.0, 50.0)
    add_day(db, NEW_YEAR.date() - timedelta(days=HISTORY_DAYS + 1), 5.0, 50.0)
    assert solar_correction_from_db(db, NEW_YEAR) == pytest.approx(0.5, abs=0.01)


def test_yesterdays_leftover_forecast_is_not_used(db):
    """Just after midnight the sensor can still hold yesterday's 0 kWh still to come."""
    add_days(db, HISTORY_DAYS, 5.0, 2.5)
    for row in db.query(SystemState).filter(SystemState.solar_forecast_today_kwh == 5.0):
        if row.timestamp.hour < 3:
            row.solar_forecast_today_kwh = 0.0
    assert solar_correction_from_db(db, NEW_YEAR) == pytest.approx(0.5, abs=0.01)


@pytest.mark.parametrize("missing", [(3, 9), (10, 12)])  # the forecast, or part of the daylight
def test_days_with_gaps_are_left_out(db, missing):
    for i in range(1, HISTORY_DAYS + 1):
        gap = missing if i > MIN_DAYS else ()
        add_day(db, NEW_YEAR.date() - timedelta(days=i), 5.0, 2.5 if i <= MIN_DAYS else 0.1, missing=gap)
    assert solar_correction_from_db(db, NEW_YEAR) == pytest.approx(0.5, abs=0.01)


def test_learns_from_the_forecasts_it_is_given(db):
    """Open-Meteo's own past forecasts replace the stored Solcast ones. Days without one don't count."""
    add_days(db, HISTORY_DAYS, forecast_kwh=5.0, actual_kwh=1.5)
    forecasts = {NEW_YEAR.date() - timedelta(days=i): 2.0 for i in range(1, MIN_DAYS + 1)}
    assert solar_correction_from_db(db, NEW_YEAR, forecasts) == pytest.approx(0.75, abs=0.01)
    forecasts.popitem()
    assert solar_correction_from_db(db, NEW_YEAR, forecasts) == 1.0


def test_no_correction_without_enough_history(db):
    assert solar_correction_from_db(db, NEW_YEAR) == 1.0
    add_days(db, MIN_DAYS - 1, 5.0, 1.0)
    assert solar_correction_from_db(db, NEW_YEAR) == 1.0


def test_no_correction_when_nothing_was_forecast():
    assert correction_factor([SolarDay(0.0, 0.0)] * HISTORY_DAYS) == 1.0


def test_big_days_count_for_more():
    """Totals, not an average of daily ratios: one dull day that beat its forecast 5 times
    over mustn't outweigh the sunny ones."""
    days = [SolarDay(20, 10), SolarDay(20, 10), SolarDay(20, 10), SolarDay(0.2, 1.0)]
    assert correction_factor(days) == pytest.approx(0.515, abs=0.001)


@pytest.mark.parametrize("actual, expected", [(0.0, MIN_FACTOR), (100.0, MAX_FACTOR)])
def test_correction_is_limited(actual, expected):
    assert correction_factor([SolarDay(5.0, actual)] * HISTORY_DAYS) == expected


def _prices(start, n):
    return [PricePeriod(valid_from=start + timedelta(minutes=30 * i), valid_to=start + timedelta(minutes=30 * (i + 1)),
                        price_pence=15.0) for i in range(n)]


def test_plan_uses_the_correction_with_or_without_half_hours():
    prices = _prices(datetime(2027, 1, 2, 8), 16)
    noon = datetime(2027, 1, 2, 12)
    half_hours = _build_solar_forecast_profile(prices, 0.0, 9.0, {noon: 4.0}, correction=0.25)
    assert half_hours[8] == 1.0 and sum(half_hours) == 1.0
    spread = _build_solar_forecast_profile(prices, 0.0, 8.0, correction=0.25)
    assert sum(spread) * 0.5 == pytest.approx(2.0)


def test_measured_solar_is_not_corrected():
    """With no forecast at all the plan assumes what the panels make now."""
    prices = _prices(datetime(2027, 1, 2, 11), 4)
    assert _build_solar_forecast_profile(prices, 2.0, None, correction=0.25) == [2.0] * 4
