"""Tests for the solar forecast profile and the daylight times behind it."""
import pytest
from datetime import date, datetime, timedelta

from app.core.daylight import sunrise_sunset
from app.core.scheduler import _build_solar_forecast_profile
from app.core.optimizer import PricePeriod

SPRING = datetime(2026, 4, 23)
NEW_YEAR = datetime(2027, 1, 1)


def _prices_utc(start_hour=6.0, n=48, day=SPRING):
    base = day + timedelta(hours=start_hour)
    return [
        PricePeriod(
            valid_from=base + timedelta(minutes=30*i),
            valid_to=base + timedelta(minutes=30*(i+1)),
            price_pence=15.0,
        )
        for i in range(n)
    ]


# Published London sunrise/sunset (UTC), the earliest and latest days of the year included.
@pytest.mark.parametrize("day, sunrise, sunset", [
    (date(2027, 1, 1), "08:06", "16:02"),
    (date(2026, 3, 20), "06:04", "18:13"),
    (date(2026, 6, 21), "03:43", "20:21"),
    (date(2026, 9, 23), "05:48", "17:57"),
    (date(2026, 12, 21), "08:04", "15:53"),
])
def test_daylight_matches_published_times(day, sunrise, sunset):
    for actual, expected in zip(sunrise_sunset(day), (sunrise, sunset)):
        expected = datetime.combine(day, datetime.strptime(expected, "%H:%M").time())
        assert abs(actual - expected) < timedelta(minutes=20)


@pytest.mark.parametrize("forecast", [3.76, 0.0, None])
def test_no_solar_after_dark_in_winter(forecast):
    """The live plan at 12:30 on 1 Jan 2027 counted on solar until 20:00."""
    prices = _prices_utc(start_hour=12, n=22, day=NEW_YEAR)
    profile = _build_solar_forecast_profile(prices, solar_now_kw=1.03, solar_forecast_remaining_kwh=forecast)
    by_start = {p.valid_from.strftime("%H:%M"): kw for p, kw in zip(prices, profile)}
    assert by_start["12:30"] > 0 and by_start["15:00"] > 0
    assert all(kw == 0 for start, kw in by_start.items() if start >= "16:30")


def test_summer_evening_still_has_solar():
    """A June sunset is after 20:00 UTC (21:00 BST), later than the old fixed cut-off."""
    prices = _prices_utc(start_hour=19.5, n=4, day=datetime(2026, 6, 21))
    profile = _build_solar_forecast_profile(prices, solar_now_kw=1.0, solar_forecast_remaining_kwh=0.5)
    assert profile[0] > profile[1] > 0
    assert profile[3] == 0


def test_solar_falls_through_the_afternoon():
    prices = _prices_utc(start_hour=12.5, n=8, day=NEW_YEAR)
    profile = _build_solar_forecast_profile(prices, solar_now_kw=1.0, solar_forecast_remaining_kwh=3.0)
    assert profile == sorted(profile, reverse=True)


@pytest.mark.parametrize("day, start_hour", [(SPRING, 0), (SPRING, 15), (NEW_YEAR, 0), (NEW_YEAR, 12)])
def test_total_equals_the_forecast(day, start_hour):
    prices = _prices_utc(start_hour=start_hour, n=48, day=day)
    profile = _build_solar_forecast_profile(prices, solar_now_kw=3.0, solar_forecast_remaining_kwh=30.0)
    assert sum(v * 0.5 for v in profile) == pytest.approx(30.0)


def test_without_a_forecast_daylight_uses_solar_now():
    prices = _prices_utc(start_hour=6, n=24)
    assert _build_solar_forecast_profile(prices, solar_now_kw=5.0, solar_forecast_remaining_kwh=None) == [5.0] * 24


def test_all_dark_is_all_zero():
    prices = _prices_utc(start_hour=21, n=8)
    assert _build_solar_forecast_profile(prices, solar_now_kw=0.2, solar_forecast_remaining_kwh=0.1) == [0.0] * 8


# ── Solcast's half-hourly forecast ────────────────────────────────────────────

def test_solcast_half_hours_are_used_as_they_are():
    prices = _prices_utc(start_hour=14, n=4, day=NEW_YEAR)
    solcast = {NEW_YEAR + timedelta(hours=14): 0.9, NEW_YEAR + timedelta(hours=14.5): 0.4,
               NEW_YEAR + timedelta(hours=15): 0.1, NEW_YEAR + timedelta(hours=15.5): 0.0}
    profile = _build_solar_forecast_profile(
        prices, solar_now_kw=5.0, solar_forecast_remaining_kwh=99.0, forecast_periods=solcast)
    assert profile == [0.9, 0.4, 0.1, 0.0]


def test_tomorrow_uses_its_own_forecast_or_repeats_today():
    noon = NEW_YEAR + timedelta(hours=12)
    prices = _prices_utc(start_hour=12, n=49, day=NEW_YEAR)
    solcast = {noon: 1.0}
    profile = _build_solar_forecast_profile(prices, 0.0, 1.0, forecast_periods=solcast)
    assert (profile[0], profile[48]) == (1.0, 1.0)
    solcast[noon + timedelta(days=1)] = 2.5
    profile = _build_solar_forecast_profile(prices, 0.0, 1.0, forecast_periods=solcast)
    assert (profile[0], profile[48]) == (1.0, 2.5)


def _fake_entities(monkeypatch, entities):
    from app.services.home_assistant import ha_client

    async def get_entity(entity_id):
        return entities.get(entity_id)
    monkeypatch.setattr(ha_client, "get_entity", get_entity)
    return ha_client


async def test_reads_solcast_half_hours_as_utc(monkeypatch):
    client = _fake_entities(monkeypatch, {
        "sensor.solcast_pv_forecast_forecast_today": {"state": "20", "attributes": {"detailedForecast": [
            {"period_start": "2026-06-21T12:00:00+01:00", "pv_estimate": 4.2, "pv_estimate10": 1.0},
        ]}},
        "sensor.solcast_pv_forecast_forecast_tomorrow": {"state": "unavailable", "attributes": {}},
    })
    assert await client.get_solar_forecast_periods() == {datetime(2026, 6, 21, 11): 4.2}
    assert await client.get_solar_forecast_periods("pv_estimate10") == {datetime(2026, 6, 21, 11): 1.0}


async def test_solcast_unavailable_gives_nothing(monkeypatch):
    client = _fake_entities(monkeypatch, {})
    assert await client.get_solar_forecast_periods() == {}


@pytest.mark.parametrize("entity, expected", [
    ({"state": "1453", "attributes": {"unit_of_measurement": "W"}}, 1.453),
    ({"state": "1.453", "attributes": {"unit_of_measurement": "kW"}}, 1.453),
    ({"state": "unavailable", "attributes": {"unit_of_measurement": "W"}}, None),
    (None, None),
])
async def test_next_hour_forecast_is_in_kw(monkeypatch, entity, expected):
    import app.core.settings_cache as sc
    monkeypatch.setitem(sc._cache, "ha_entity_solar_forecast_1hr", "sensor.next_hour")
    client = _fake_entities(monkeypatch, {"sensor.next_hour": entity})
    assert await client.get_solar_forecast_1hr() == expected
