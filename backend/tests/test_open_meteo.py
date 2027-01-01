"""The Open-Meteo solar forecast, and falling back to Solcast without it."""
import logging
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core import solar_forecast
from app.core.settings_cache import get_settings
from app.core.solar_forecast import PlanForecast, get_plan_forecast
from app.services import open_meteo as om
from app.services.home_assistant import ha_client

NOW = datetime(2027, 1, 1, 13, 45)
NOON = datetime(2027, 1, 1, 12)
KW_PER_SUNLIGHT = 10.6 * om.SYSTEM_EFFICIENCY / 1000


def reply(start=datetime(2026, 12, 31), hours=48, sunlight=100.0, day_ahead=200.0):
    return {"time": [(start + timedelta(hours=i)).isoformat(timespec="minutes") for i in range(hours)],
            om.SUNLIGHT: [sunlight] * hours, om.DAY_AHEAD: [day_ahead] * hours}


def test_sunlight_becomes_power_in_the_hour_before_its_time():
    hourly = reply(hours=2)
    hourly[om.SUNLIGHT] = [None, 250.0]
    assert om.parse(hourly, 10.6).periods == {
        datetime(2026, 12, 31, 0, 0): pytest.approx(250 * KW_PER_SUNLIGHT),
        datetime(2026, 12, 31, 0, 30): pytest.approx(250 * KW_PER_SUNLIGHT),
    }


def test_day_ahead_totals_only_cover_whole_days():
    """The first value belongs to the day before, and 1 January lacks its last hour."""
    assert om.parse(reply(), 10.6).day_ahead == {date(2026, 12, 31): pytest.approx(24 * 200 * KW_PER_SUNLIGHT)}
    hourly = reply()
    hourly[om.DAY_AHEAD][12] = None
    assert om.parse(hourly, 10.6).day_ahead == {}


@pytest.fixture
def web(monkeypatch):
    """Open-Meteo answers with web.reply, or an error if that is a status code."""
    state = MagicMock(reply={"hourly": reply()}, requests=[])

    def handle(request):
        state.requests.append(request)
        if isinstance(state.reply, int):
            return httpx.Response(state.reply)
        return httpx.Response(200, json=state.reply)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(om.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(ha_client, "get_location", AsyncMock(return_value=(51.47789, -0.00149)))
    return state


@pytest.mark.asyncio
async def test_sends_only_a_rough_location_and_the_panel_angles(web, caplog):
    caplog.set_level(logging.INFO)
    assert await om.OpenMeteoClient().get_forecast(NOW)
    params = dict(web.requests[0].url.params)
    assert params.pop("hourly") == "global_tilted_irradiance,global_tilted_irradiance_previous_day1"
    assert params == {"latitude": "51.5", "longitude": "-0.0", "tilt": "10.0", "azimuth": "30.0",
                      "models": "ecmwf_ifs025", "past_days": "8", "forecast_days": "3", "timezone": "GMT"}
    assert "51." not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("direction, azimuth", [("180", "0.0"), ("90", "-90.0"), ("270", "90.0"), ("360", "-180.0")])
async def test_panel_direction_is_converted_from_a_compass_bearing(web, direction, azimuth):
    get_settings()["solar_panel_direction"] = direction
    await om.OpenMeteoClient().get_forecast(NOW)
    assert web.requests[0].url.params["azimuth"] == azimuth


@pytest.mark.asyncio
async def test_asks_once_an_hour_and_keeps_the_last_answer_for_a_while(web, caplog):
    client = om.OpenMeteoClient()
    first = await client.get_forecast(NOW)
    assert await client.get_forecast(NOW + timedelta(minutes=55)) is first
    assert len(web.requests) == 1

    web.reply = 500
    assert await client.get_forecast(NOW + om.REFRESH) is first
    assert await client.get_forecast(NOW + om.REFRESH + timedelta(minutes=5)) is first
    assert len(web.requests) == 2  # a failed request isn't repeated at once
    assert "HTTPStatusError" in caplog.text and "51." not in caplog.text
    assert await client.get_forecast(NOW + om.MAX_AGE + timedelta(minutes=5)) is None

    web.reply = {"hourly": reply()}
    assert await client.get_forecast(NOW + om.MAX_AGE + timedelta(hours=1))


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [{"error": True}, {"hourly": {"time": ["2027-01-01T00:00"]}}])
async def test_a_reply_it_cannot_read_gives_nothing(web, broken):
    web.reply = broken
    assert await om.OpenMeteoClient().get_forecast(NOW) is None


@pytest.fixture
def sources(monkeypatch, no_open_meteo):
    """Both forecasts available, with a correction that shows whose history it came from."""
    no_open_meteo.return_value = om.SolarForecast({NOON: 2.0}, {date(2026, 12, 31): 8.0})
    monkeypatch.setattr(ha_client, "get_solar_forecast_periods", AsyncMock(return_value={NOON: 4.0}))
    monkeypatch.setattr(solar_forecast, "solar_correction_from_db",
                        lambda db, now, forecasts=None: 0.5 if forecasts else 0.25)
    return no_open_meteo


@pytest.mark.asyncio
async def test_plans_with_open_meteo_and_its_own_correction(sources):
    assert await get_plan_forecast(None, NOW) == PlanForecast("open_meteo", {NOON: 2.0}, 0.5)


@pytest.mark.asyncio
async def test_solcast_is_the_backup(sources):
    sources.return_value = None
    assert await get_plan_forecast(None, NOW) == PlanForecast("solcast", {NOON: 4.0}, 0.25)


@pytest.mark.asyncio
async def test_choosing_solcast_sends_nothing_to_open_meteo(sources):
    get_settings()["solar_forecast_source"] = "solcast"
    assert (await get_plan_forecast(None, NOW)).source == "solcast"
    sources.assert_not_called()


def test_remaining_today_stops_at_uk_midnight_and_counts_part_of_this_half_hour():
    """In summer the UK day ends at 23:00 UTC."""
    now = datetime(2026, 6, 21, 12, 15)
    periods = {datetime(2026, 6, 21, 11, 30): 9.0, datetime(2026, 6, 21, 12): 4.0, datetime(2026, 6, 21, 22, 30): 2.0,
               datetime(2026, 6, 21, 23): 9.0}
    assert PlanForecast("open_meteo", periods, 0.5).remaining_today_kwh(now, 99.0) == pytest.approx(0.5 * (1.0 + 1.0))


def test_remaining_today_without_half_hours_uses_solcasts_own_total():
    assert PlanForecast("solcast", {}, 0.5).remaining_today_kwh(NOW, 3.0) == 1.5
    assert PlanForecast("solcast", {}, 0.5).remaining_today_kwh(NOW, None) is None


@pytest.mark.asyncio
async def test_the_plan_and_dashboard_use_it():
    from app.core import scheduler
    from app.websocket.manager import manager
    from tests.test_scheduler_soc import _run_loop
    midnight = datetime.combine(datetime.now(), datetime.min.time())
    periods = {midnight + timedelta(minutes=30 * i): 2.0 for i in range(-48, 96)}
    get_forecast = AsyncMock(return_value=PlanForecast("open_meteo", periods, 0.5))

    with patch("app.core.solar_forecast.get_plan_forecast", get_forecast), \
         patch.object(scheduler, "_build_solar_forecast_profile", MagicMock(return_value=[])) as build, \
         patch.object(manager, "broadcast", AsyncMock()) as broadcast:
        await _run_loop(soc=50.0)
    assert build.call_args.kwargs["forecast_periods"] == periods
    assert build.call_args.kwargs["correction"] == 0.5
    data = broadcast.call_args.args[0]["data"]
    assert data["solar_forecast_source"] == "open_meteo"
    assert data["solar_forecast_today_kwh"] > 0
