"""Public feeds that say when a power cut is more likely: Met Office warnings and
National Grid Electricity Distribution's power cut list.

Both are downloaded whole and matched here, so the user's area and postcode never
leave GridMind. The parsers are pure functions; fetching raises on failure so the
caller can tell "no warnings" from "could not check".
"""

import csv
import io
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional

import httpx

from app.utils import LOCAL_TZ

MET_OFFICE_URL = "https://www.metoffice.gov.uk/public/data/PWSCache/WarningsRSS/Region/UK"
# The portal's query API for the same data was found days out of date, so use the file.
POWER_CUTS_URL = (
    "https://connecteddata.nationalgrid.co.uk/dataset/d6672e1e-c684-4cea-bb78-c7e5248b62a2"
    "/resource/a1365982-4e05-463c-8304-8323a2ba0ccd/download/live_detailed_power_cuts.csv"
)
POWER_CUTS_PAGE = "https://powercuts.nationalgrid.co.uk/"

LEVELS = {"yellow": 1, "amber": 2, "red": 3}
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_TITLE = re.compile(r"^(yellow|amber|red) warning of (.+?) affecting (.+)$", re.I)
_VALID = re.compile(
    r"valid from (\d{2})(\d{2}) \w{3} (\d{1,2}) (\w{3}) to (\d{2})(\d{2}) \w{3} (\d{1,2}) (\w{3})", re.I)

# A planned cut lasts hours. Some entries run for months, which must not hold the reserve up.
MAX_PLANNED_HOURS = 24
# How long a nearby fault counts as a risk when no repair time is given.
NEARBY_FAULT_HOURS = 3
# The list is rewritten every few minutes; older than this means it has stopped updating.
POWER_CUTS_STALE_HOURS = 6
# National Grid's site often takes 20-30 seconds to start answering, and sometimes never does.
DOWNLOAD_TIMEOUT = httpx.Timeout(90, connect=10)


@dataclass(frozen=True)
class RiskWindow:
    source: str        # 'met_office' or 'power_cut'
    title: str
    start: datetime    # naive UTC
    end: datetime      # naive UTC
    url: str


def _local_to_utc(local: datetime) -> datetime:
    return local.replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc).replace(tzinfo=None)


def _warning_time(hour: str, minute: str, day: str, month: str, now: datetime) -> datetime:
    """Met Office times are UK local with no year: take the year that lands nearest to now."""
    candidates = []
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            midnight = datetime(year, _MONTHS[month.lower()], int(day))
        except ValueError:     # 29 February in a non-leap year
            continue
        candidates.append(_local_to_utc(midnight + timedelta(hours=int(hour), minutes=int(minute))))
    return min(candidates, key=lambda c: abs(c - now))


def parse_met_office(
    xml: bytes | str, now: datetime, region: str, area: str = "",
    min_level: str = "yellow", hazards: Iterable[str] = (),
) -> List[RiskWindow]:
    """Warnings for one Met Office region, optionally narrowed to counties or councils (comma separated)."""
    root = ET.fromstring(xml)
    if root.find("channel") is None:
        raise ValueError("Met Office feed has no channel")
    wanted = [h.strip().lower().rstrip("s") for h in hazards if h.strip()]
    homes = {a.strip().lower() for a in area.split(",") if a.strip()}
    found = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        description = item.findtext("description") or ""
        match, valid = _TITLE.match(title), _VALID.search(description)
        if not match:
            continue
        level, hazard, item_region = (g.strip().lower() for g in match.groups())
        if item_region != region.strip().lower():
            continue
        if LEVELS[level] < LEVELS.get(min_level.strip().lower(), 1):
            continue
        if wanted and not any(w in hazard for w in wanted):
            continue
        areas = description.split(": ", 1)[-1].split(" valid from", 1)[0]
        if homes and homes.isdisjoint(a.strip().lower() for a in areas.split(",")):
            continue
        if not valid:
            raise ValueError(f"Could not read the dates of a Met Office warning: {title}")
        g = valid.groups()
        start, end = _warning_time(*g[:4], now), _warning_time(*g[4:], now)
        if end > now:
            found.append(RiskWindow("met_office", title, start, end, (item.findtext("link") or "").strip()))
    return found


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    try:
        return _local_to_utc(datetime.fromisoformat((value or "").strip()))
    except ValueError:
        return None


def _squash(postcode: str) -> str:
    return re.sub(r"\s+", "", postcode).upper()


def parse_power_cuts(text: str, now: datetime, postcode: str) -> List[RiskWindow]:
    """Planned cuts listing this postcode, and current faults in the same postcode sector."""
    rows = [
        {(k or "").strip().lower().replace(" ", "_"): v for k, v in row.items()}
        for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    ]
    if not rows:
        return []
    missing = {"planned", "postcode", "planned_outage_start_date", "upload_date"} - rows[0].keys()
    if missing:
        raise ValueError(f"Power cut list has changed: no {', '.join(sorted(missing))}")
    updated = max((t for t in (_parse_time(r["upload_date"]) for r in rows) if t), default=None)
    if updated is None or now - updated > timedelta(hours=POWER_CUTS_STALE_HOURS):
        raise ValueError(f"Power cut list is out of date (last updated {updated} UTC)")

    home = _squash(postcode)
    sector = home[:-2]     # 'AB1 2CD' -> 'AB12', the area sharing everything but the last two letters
    found = []
    for row in rows:
        codes = [_squash(c) for c in (row["postcode"] or "").split(",")]
        if (row["planned"] or "").strip().lower() == "true":
            start = _parse_time(row["planned_outage_start_date"])
            if home not in codes or start is None:
                continue
            end = _parse_time(row.get("planned_outage_end_date")) or start + timedelta(hours=MAX_PLANNED_HOURS)
            end = min(end, start + timedelta(hours=MAX_PLANNED_HOURS))
            title = "Planned power cut for your postcode"
        else:
            if (row.get("date_of_restoration") or "").strip() or not any(c[:-2] == sector for c in codes):
                continue
            start = _parse_time(row.get("date_of_reported_fault")) or now
            end = max(_parse_time(row.get("etr")) or now, now + timedelta(hours=NEARBY_FAULT_HOURS))
            title = "Power cut reported near you"
        if end > now:
            found.append(RiskWindow("power_cut", title, start, end, POWER_CUTS_PAGE))
    return found


async def _download(url: str) -> httpx.Response:
    """Fetch a feed, trying once more if the connection fails or the site is slow to answer."""
    async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
        for last_try in (False, True):
            try:
                response = await client.get(url, headers={"User-Agent": "GridMind"})
                response.raise_for_status()
                return response
            except httpx.TransportError:
                if last_try:
                    raise


async def fetch_met_office(now: datetime, region: str, area: str, min_level: str, hazards: Iterable[str]) -> List[RiskWindow]:
    return parse_met_office((await _download(MET_OFFICE_URL)).content, now, region, area, min_level, hazards)


async def fetch_power_cuts(now: datetime, postcode: str) -> List[RiskWindow]:
    return parse_power_cuts((await _download(POWER_CUTS_URL)).text, now, postcode)
