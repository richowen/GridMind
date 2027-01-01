"""Pydantic schemas for system settings API."""

from datetime import datetime
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, model_validator
from app.schemas.base import UTCModel


# Settings holding credentials. The API never returns their real value: a non-empty
# secret is replaced by SECRET_MASK, and writing SECRET_MASK back means "unchanged".
SECRET_KEYS = frozenset({
    "ha_token",
    "influx_token",
    "axle_vpp_token",
    "discord_webhook_url",
})
SECRET_MASK = "********"


def mask_secret(key: str, value: str) -> str:
    """Return value, or SECRET_MASK if key is a secret that has a value set."""
    return SECRET_MASK if key in SECRET_KEYS and value else value


def is_unchanged_secret(key: str, value: str) -> bool:
    """True if a client sent back the mask for a secret, i.e. did not edit it."""
    return key in SECRET_KEYS and value == SECRET_MASK


class SettingOut(UTCModel):
    key: str
    value: str
    value_type: str
    category: str
    description: Optional[str] = None
    updated_at: Optional[datetime] = None
    is_secret: bool = False

    @model_validator(mode="after")
    def _hide_secret(self):
        """Every response built from a DB row goes through here, so secrets can't leak."""
        self.is_secret = self.key in SECRET_KEYS
        self.value = mask_secret(self.key, self.value)
        return self


class SettingUpdate(BaseModel):
    value: str


class SettingsBulkUpdate(BaseModel):
    settings: Dict[str, str]  # {key: value}


class SettingsGrouped(BaseModel):
    """Settings grouped by category for the Settings page."""
    battery: List[SettingOut] = []
    solar: List[SettingOut] = []
    ha: List[SettingOut] = []
    ha_entities: List[SettingOut] = []
    octopus: List[SettingOut] = []
    prices: List[SettingOut] = []
    optimization: List[SettingOut] = []
    influxdb: List[SettingOut] = []
    system: List[SettingOut] = []
    alerts: List[SettingOut] = []
    backup: List[SettingOut] = []


class ConnectionTestResult(BaseModel):
    success: bool
    message: str
    details: Optional[Dict[str, Any]] = None
