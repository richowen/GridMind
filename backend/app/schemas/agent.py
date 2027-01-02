"""Pydantic schemas for the read-only /agent endpoints.

Units are in the field names. Datetimes are UTC ISO strings ending in 'Z'.
None always means "not known", never zero.
"""

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import Field

from app.schemas.base import UTCModel


class Reading(UTCModel):
    """One measured value and where it came from."""
    value: Optional[float | str | bool] = None
    source: Literal["live", "last_record", "unavailable"] = Field(
        description="live = read from Home Assistant for this request; "
                    "last_record = Home Assistant gave no value, so this is the last one GridMind stored"
    )
    as_of: Optional[datetime] = None


class AgentWarning(UTCModel):
    code: str
    message: str


class BatteryState(UTCModel):
    soc_percent: Reading
    inverter_mode: Reading
    bms_max_charge_kw: Reading = Field(description="Charge limit allowed by the battery right now, not actual charging power")
    capacity_kwh: float
    stored_kwh: Optional[float] = Field(None, description="soc_percent x capacity_kwh, including energy below the minimum")
    planning_min_soc_percent: float = Field(description="Lowest level GridMind plans to when no backup reserve is held. It is not sent to the inverter")
    planning_max_soc_percent: float
    max_charge_kw: float
    max_discharge_kw: float


class PowerState(UTCModel):
    """Actual power flows now. Live only: GridMind doesn't store these."""
    grid_import_kw: Reading
    grid_export_kw: Reading
    battery_charge_kw: Reading
    battery_discharge_kw: Reading
    house_kw: Reading = Field(description="Unavailable in Force Charge, when the inverter's house reading is wrong")


class EnergyToday(UTCModel):
    """The inverter's own counters since midnight. Live only."""
    grid_import_kwh: Reading
    grid_export_kwh: Reading
    battery_charge_kwh: Reading
    battery_discharge_kwh: Reading
    solar_kwh: Reading
    house_kwh: Reading = Field(description="Reads low on days with Force Charge")


class SolarState(UTCModel):
    power_kw: Reading
    planned_remaining_today_kwh: Optional[float] = Field(
        None, description="Solar still to come today that GridMind plans with, after forecast_correction")
    forecast_source: Literal["open_meteo", "solcast"] = Field(description="Whose forecast GridMind plans with now")
    forecast_correction: float = Field(
        description="GridMind multiplies that forecast by this when it plans, because of how far out it has been "
                    "in the last week")
    forecast_remaining_today_kwh: Reading = Field(description="Solcast's own figure, before any correction")
    forecast_next_hour_kw: Reading = Field(description="Solcast's own figure, before any correction")


class PriceSlot(UTCModel):
    valid_from: datetime
    valid_to: datetime
    import_pence_per_kwh: float
    classification: Optional[str] = None


class PriceState(UTCModel):
    tariff: str
    current: Optional[PriceSlot] = None
    upcoming: List[PriceSlot] = Field(description="Every known slot after the current one, in time order")
    known_until: Optional[datetime] = None
    export_pence_per_kwh: float


class DecisionState(UTCModel):
    """GridMind's latest battery decision."""
    decided_at: Optional[datetime] = None
    recommended_mode: Optional[str] = None
    reason: Optional[str] = None
    optimizer_status: Optional[str] = None


class ImmersionOverride(UTCModel):
    desired_state: bool
    source: Optional[str] = None
    expires_at: datetime


class ImmersionState(UTCModel):
    id: int
    name: str
    is_managed: bool = Field(description="False if GridMind is set to ignore this device")
    is_on: Reading
    temperature_c: Reading
    override: Optional[ImmersionOverride] = None


class VppEvent(UTCModel):
    start: datetime
    end: datetime
    is_active: bool


class BackupRisk(UTCModel):
    source: Literal["met_office", "power_cut"]
    title: str
    start: datetime
    end: datetime
    url: str


class RiskFeed(UTCModel):
    source: Literal["met_office", "power_cut"]
    checked_at: Optional[datetime] = Field(None, description="Last successful check. Null if none has worked since GridMind started")
    error: Optional[str] = Field(None, description="Why the latest check failed. Null if it worked")


class BackupState(UTCModel):
    """Readiness for a power cut."""
    grid: Literal["up", "down", "unknown"] = Field(description="From the inverter's own state")
    outage_since: Optional[datetime] = Field(None, description="Set only while GridMind is responding to a power cut")
    reserve_percent: Optional[int] = Field(None, description="Level the plan never goes below now. Null if the reserve is switched off")
    aim_percent: Optional[int] = Field(None, description="Level being aimed for now, from usual use plus a margin for a busy day. The plan may dip below it when prices make that worthwhile")
    cover_hours: Optional[float] = Field(None, description="Hours the battery could run the house from now at its usual use, up to 24. Null if the reserve is switched off")
    reserve_reason: Optional[str] = None
    is_raised: bool = Field(False, description="True while a storm warning or power cut has raised the reserve")
    saving_until: Optional[datetime] = Field(None, description="Set while the plan is saving the battery for later: the on-grid minimum is held at the battery's level until about this time")
    inverter_min_soc_on_grid_percent: Reading
    inverter_min_soc_off_grid_percent: Reading
    usable_kwh: Optional[float] = Field(None, description="Energy available in a power cut: stored energy above the off-grid minimum")
    risks: List[BackupRisk] = Field([], description="Known warnings, soonest first, including ones too far off to raise the reserve yet")
    risk_feeds: List[RiskFeed] = Field([], description="Sources being checked. Empty = no warnings are being looked for")


class AgentState(UTCModel):
    generated_at: datetime
    local_time: str = Field(description="Europe/London time, with UTC offset")
    automation: Literal["running", "paused", "stopped"]
    warnings: List[AgentWarning] = Field(description="Problems that affect how far to trust this data. Empty = none found")
    battery: BatteryState
    power: PowerState
    energy_today: EnergyToday
    solar: SolarState
    prices: PriceState
    decision: DecisionState
    immersions: List[ImmersionState]
    vpp_event: Optional[VppEvent] = None
    backup: BackupState


class PlanPeriodOut(UTCModel):
    valid_from: datetime
    valid_to: datetime
    import_price_pence: float
    export_price_pence: float
    solar_kw: float
    load_kw: float
    charge_kw: float
    discharge_kw: float
    grid_import_kw: float
    grid_export_kw: float
    soc_end_percent: float


class AgentPlan(UTCModel):
    available: bool
    message: Optional[str] = Field(None, description="Why there is no plan, or why it may be out of date")
    created_at: Optional[datetime] = None
    recommended_mode: Optional[str] = None
    reason: Optional[str] = None
    optimizer_status: Optional[str] = None
    periods: List[PlanPeriodOut] = []


class HistoryBucket(UTCModel):
    start: datetime
    end: datetime
    samples: int = Field(description="Stored readings in this bucket, normally one every 5 minutes")
    soc_percent_mean: Optional[float] = None
    soc_percent_min: Optional[float] = None
    soc_percent_max: Optional[float] = None
    solar_kwh: Optional[float] = Field(None, description="Estimated from solar power readings")
    load_kwh: Optional[float] = Field(None, description="From the inverter's counter, which reads low during Force Charge")
    import_price_pence_mean: Optional[float] = None
    minutes_measured: float = Field(description="Time covered by solar_kwh, load_kwh and minutes_by_mode")
    minutes_by_mode: dict[str, float] = {}


class AgentHistory(UTCModel):
    start: datetime
    end: datetime
    resolution: str
    buckets: List[HistoryBucket] = Field(description="Oldest first. Buckets with no readings are left out")
