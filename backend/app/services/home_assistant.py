"""Home Assistant REST API client. Reads sensor states and controls entities.
Depends on settings_cache for ha_url and ha_token.

Uses a persistent httpx.AsyncClient with connection pooling — recreated only when
settings change — to avoid opening a new TCP connection on every HA call."""

import logging
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple

import httpx

from app.core.settings_cache import get_settings

logger = logging.getLogger(__name__)


class HomeAssistantClient:
    """Thin async client for the HA REST API."""

    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None
        # Track the settings key used to create the current client so we can
        # detect when ha_url or ha_token changes and recreate the client.
        self._client_settings_key: Optional[str] = None

    def _get_client(self) -> httpx.AsyncClient:
        """Return a shared httpx.AsyncClient, recreating if settings changed."""
        import asyncio
        settings = get_settings()
        settings_key = f"{settings.get('ha_url')}:{settings.get('ha_token')}"
        if self._client is None or self._client.is_closed or self._client_settings_key != settings_key:
            if self._client and not self._client.is_closed:
                # Schedule close on the running event loop to avoid leaking the
                # connection pool when settings change (ha_url / ha_token).
                # Use get_running_loop() (Python 3.10+) instead of the deprecated
                # get_event_loop() — raises RuntimeError when no loop is running.
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self._client.aclose())
                except RuntimeError:
                    pass  # No running loop (e.g. during tests) — let GC handle it
            self._client = httpx.AsyncClient(timeout=10)
            self._client_settings_key = settings_key
        return self._client

    def _headers(self) -> dict:
        settings = get_settings()
        return {"Authorization": f"Bearer {settings['ha_token']}"}

    def _base_url(self) -> str:
        settings = get_settings()
        return settings["ha_url"].rstrip("/")

    async def get_entity(self, entity_id: str) -> Optional[dict]:
        """Return an entity's full state object (state, attributes, ...), or None on error."""
        try:
            client = self._get_client()
            resp = await client.get(
                f"{self._base_url()}/api/states/{entity_id}",
                headers=self._headers(),
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.warning(f"HA get_entity({entity_id}) failed: {e}")
            return None

    async def get_location(self) -> Tuple[float, float]:
        """Home Assistant's (latitude, longitude). Raises if it can't be read."""
        resp = await self._get_client().get(f"{self._base_url()}/api/config", headers=self._headers())
        resp.raise_for_status()
        config = resp.json()
        return config["latitude"], config["longitude"]

    async def get_state(self, entity_id: str) -> Optional[str]:
        """Return the state string for an entity, or None on error."""
        entity = await self.get_entity(entity_id)
        return entity.get("state") if entity else None

    async def get_state_float(self, entity_id: str) -> Optional[float]:
        """Return entity state as float, or None on error."""
        state = await self.get_state(entity_id)
        try:
            return float(state) if state not in (None, "unavailable", "unknown") else None
        except (ValueError, TypeError):
            return None

    async def get_battery_soc(self) -> Optional[float]:
        settings = get_settings()
        return await self.get_state_float(settings["ha_entity_battery_soc"])

    async def get_battery_mode(self) -> Optional[str]:
        settings = get_settings()
        return await self.get_state(settings["ha_entity_battery_mode"])

    async def get_solar_power(self) -> Optional[float]:
        settings = get_settings()
        return await self.get_state_float(settings["ha_entity_solar_power"])

    async def get_solar_forecast_today(self) -> Optional[float]:
        settings = get_settings()
        return await self.get_state_float(settings["ha_entity_solar_forecast_today"])

    async def get_solar_forecast_1hr(self) -> Optional[float]:
        """Return the Solcast 1-hour-ahead solar forecast in kW, or None if unavailable."""
        settings = get_settings()
        entity_id = settings.get("ha_entity_solar_forecast_1hr")
        if not entity_id:
            return None
        entity = await self.get_entity(entity_id)
        try:
            value = float(entity["state"])
        except (KeyError, TypeError, ValueError):
            return None  # no entity, or "unavailable"/"unknown"
        # Solcast reports this one in watts
        unit = (entity.get("attributes") or {}).get("unit_of_measurement")
        return value / 1000 if unit == "W" else value

    async def get_solar_forecast_periods(self, estimate: str = "pv_estimate") -> Dict[datetime, float]:
        """Return Solcast's half-hourly forecast for today and tomorrow.

        estimate picks the figure: pv_estimate is the expected one, pv_estimate10 a low one
        that solar should beat nine times in ten.

        Maps the start of each half hour (naive UTC) to average solar power in kW. Reads
        the detailedForecast attribute of Solcast's daily sensors. A day that can't be
        read is left out, so the result is empty if neither can.
        """
        settings = get_settings()
        periods: Dict[datetime, float] = {}
        for key, default in (
            ("ha_entity_solcast_today", "sensor.solcast_pv_forecast_forecast_today"),
            ("ha_entity_solcast_tomorrow", "sensor.solcast_pv_forecast_forecast_tomorrow"),
        ):
            entity_id = settings.get(key) or default
            entity = await self.get_entity(entity_id)
            try:
                periods.update({
                    datetime.fromisoformat(p["period_start"]).astimezone(timezone.utc).replace(tzinfo=None):
                        float(p[estimate])
                    for p in entity["attributes"]["detailedForecast"]
                })
            except (KeyError, TypeError, ValueError) as e:
                logger.warning(f"No half-hourly solar forecast in {entity_id}: {e!r}")
        return periods

    async def get_charge_rate_amps(self) -> Optional[float]:
        """Return the live BMS charge rate in amps from sensor.foxinverter_bms_charge_rate,
        or None if unavailable. Caller must convert to kW using live battery voltage."""
        settings = get_settings()
        entity_id = settings.get("ha_entity_charge_rate", "sensor.foxinverter_bms_charge_rate")
        return await self.get_state_float(entity_id)

    async def get_battery_voltage(self) -> Optional[float]:
        """Return the live battery voltage in V from the inverter, or None if unavailable."""
        settings = get_settings()
        entity_id = settings.get("ha_entity_battery_voltage", "sensor.foxinverter_invbatvolt")
        return await self.get_state_float(entity_id)

    async def get_load_energy_today(self) -> Optional[float]:
        """Return the inverter's house load energy so far today in kWh (resets at midnight)."""
        settings = get_settings()
        entity_id = settings.get("ha_entity_load_energy_today", "sensor.foxinverter_load_energy_today")
        return await self.get_state_float(entity_id)

    async def get_temperature(self, entity_id: str) -> Optional[float]:
        return await self.get_state_float(entity_id)

    async def get_switch_state(self, entity_id: str) -> Optional[bool]:
        state = await self.get_state(entity_id)
        if state == "on":
            return True
        if state == "off":
            return False
        return None

    async def set_battery_mode(self, mode: str) -> bool:
        """Set the Fox inverter work mode (Force Charge / Force Discharge / Self Use)."""
        settings = get_settings()
        entity_id = settings["ha_entity_battery_mode"]
        try:
            client = self._get_client()
            resp = await client.post(
                f"{self._base_url()}/api/services/select/select_option",
                headers=self._headers(),
                json={"entity_id": entity_id, "option": mode},
            )
            resp.raise_for_status()
            return True
        except Exception as e:
            logger.error(f"HA set_battery_mode({mode}) failed: {e}")
            return False

    async def set_discharge_current(self, amps: int) -> bool:
        """Set the Fox inverter max discharge current."""
        settings = get_settings()
        entity_id = settings["ha_entity_discharge_current"]
        try:
            client = self._get_client()
            resp = await client.post(
                f"{self._base_url()}/api/services/number/set_value",
                headers=self._headers(),
                json={"entity_id": entity_id, "value": str(amps)},
            )
            resp.raise_for_status()
            return True
        except Exception as e:
            logger.error(f"HA set_discharge_current({amps}) failed: {e}")
            return False

    async def set_number(self, entity_id: str, value: float) -> bool:
        """Set a number entity, such as the inverter's on-grid minimum battery level."""
        try:
            client = self._get_client()
            resp = await client.post(
                f"{self._base_url()}/api/services/number/set_value",
                headers=self._headers(),
                json={"entity_id": entity_id, "value": str(value)},
            )
            resp.raise_for_status()
            return True
        except Exception as e:
            logger.error(f"HA set_number({entity_id}, {value}) failed: {e}")
            return False

    async def set_hvac_mode(self, entity_id: str, mode: str) -> bool:
        """Set a climate entity's mode: 'off', or one such as 'heat' or 'cool'."""
        try:
            client = self._get_client()
            resp = await client.post(
                f"{self._base_url()}/api/services/climate/set_hvac_mode",
                headers=self._headers(),
                json={"entity_id": entity_id, "hvac_mode": mode},
            )
            resp.raise_for_status()
            return True
        except Exception as e:
            logger.error(f"HA set_hvac_mode({entity_id}, {mode}) failed: {e}")
            return False

    async def set_switch(self, entity_id: str, state: bool) -> bool:
        """Turn a switch on or off."""
        service = "turn_on" if state else "turn_off"
        try:
            client = self._get_client()
            resp = await client.post(
                f"{self._base_url()}/api/services/switch/{service}",
                headers=self._headers(),
                json={"entity_id": entity_id},
            )
            resp.raise_for_status()
            return True
        except Exception as e:
            logger.error(f"HA set_switch({entity_id}, {state}) failed: {e}")
            return False

    async def test_connection(self) -> dict:
        """Test HA connection. Returns {success, message}."""
        try:
            client = self._get_client()
            resp = await client.get(
                f"{self._base_url()}/api/",
                headers=self._headers(),
            )
            resp.raise_for_status()
            return {"success": True, "message": "Connected to Home Assistant"}
        except Exception as e:
            return {"success": False, "message": str(e)}


ha_client = HomeAssistantClient()
