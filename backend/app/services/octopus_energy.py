"""Octopus Energy (Kraken) API client. Fetches electricity unit rates for the
active tariff and normalises them to half-hourly periods.

Supported tariffs (switch with the `octopus_tariff_type` setting):
    - agile: half-hourly dynamic prices (product code from `octopus_agile_product`)
    - go:    fixed off-peak/peak bands (product code from `octopus_go_product`).
             The API returns multi-hour blocks (e.g. 00:30-05:30); these are
             expanded into 30-minute slots because the optimizer, rules engine
             and DB all assume half-hour periods.

The tariff code is derived as E-1R-{product}-{region} from `octopus_region`.
The API base URL comes from `octopus_api_base` (default: Kraken endpoint).

Price classification uses percentage-based thresholds relative to the fetched
batch's min/max price range, so cheap/expensive labels adapt to price variation
within the window rather than relying on fixed absolute p/kWh values.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import httpx

from app.core.settings_cache import get_settings

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://api.oegb-kraken.energy/v1"

# Tariff presets: tariff type -> (settings key holding the product code, default product, label)
TARIFF_PRESETS = {
    "agile": ("octopus_agile_product", "AGILE-24-10-01", "Octopus Agile"),
    "go": ("octopus_go_product", "GO-VAR-22-10-14", "Octopus Go"),
}
DEFAULT_TARIFF_TYPE = "go"
SLOT = timedelta(minutes=30)
MAX_PAGES = 10  # safety bound when following pagination


def resolve_tariff(settings: dict) -> dict:
    """Resolve the active tariff from settings.

    Returns {type, label, product, tariff, api_base}. Unknown tariff types fall
    back to DEFAULT_TARIFF_TYPE (logged) so a typo never stops price fetching.
    """
    tariff_type = (settings.get("octopus_tariff_type") or DEFAULT_TARIFF_TYPE).strip().lower()
    if tariff_type not in TARIFF_PRESETS:
        logger.warning(
            f"Unknown octopus_tariff_type '{tariff_type}', falling back to '{DEFAULT_TARIFF_TYPE}'"
        )
        tariff_type = DEFAULT_TARIFF_TYPE
    product_key, default_product, label = TARIFF_PRESETS[tariff_type]
    product = (settings.get(product_key) or default_product).strip()
    region = (settings.get("octopus_region") or "E").strip().upper()
    api_base = (settings.get("octopus_api_base") or DEFAULT_API_BASE).strip().rstrip("/")
    return {
        "type": tariff_type,
        "label": label,
        "product": product,
        "tariff": f"E-1R-{product}-{region}",
        "api_base": api_base,
    }


def expand_to_half_hours(results: List[dict], window_from: datetime, window_to: datetime) -> List[dict]:
    """Convert raw API unit-rate items into contiguous 30-minute slots.

    Agile items are already 30 minutes and pass through unchanged. Go items span
    hours (and the latest may have valid_to=null, meaning "until further notice");
    they are split into 30-minute slots and clipped to [window_from, window_to).

    Args:
        results: raw API items with valid_from, valid_to (may be None), value_inc_vat.
        window_from / window_to: naive UTC bounds of the wanted window.

    Returns:
        Sorted list of {valid_from, valid_to, price_pence, classification=None},
        one per half hour, de-duplicated on valid_from.
    """
    slots = {}
    for item in results:
        start = _parse_dt(item["valid_from"])
        end = _parse_dt(item["valid_to"]) if item.get("valid_to") else window_to
        start = max(start, window_from)
        end = min(end, window_to)
        # Align the first slot to a :00/:30 boundary (API boundaries already are;
        # this only matters when clipping to an unaligned window_from).
        if start.minute % 30 or start.second or start.microsecond:
            start = start.replace(minute=(start.minute // 30) * 30, second=0, microsecond=0)
        t = start
        while t < end:
            slots[t] = {
                "valid_from": t,
                "valid_to": t + SLOT,
                # UK domestic energy carries no VAT now, so inc/exc are identical;
                # inc_vat is kept as the value actually billed.
                "price_pence": item["value_inc_vat"],
                "classification": None,
            }
            t += SLOT
    return [slots[k] for k in sorted(slots)]


def _parse_dt(iso_str: str) -> datetime:
    """Parse an ISO 8601 datetime string (with or without Z suffix) into a naive UTC datetime.
    MariaDB DateTime columns do not accept timezone-aware datetimes or the Z suffix."""
    # Replace trailing Z with +00:00 so fromisoformat handles it on Python < 3.11
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    # Strip tzinfo — MariaDB DateTime is naive; we store everything as UTC
    return dt.replace(tzinfo=None)


def classify_prices(prices: List[dict], settings: dict) -> List[dict]:
    """Classify a batch of prices using percentage-based min/max thresholds.

    Each price is positioned within the batch's min-max range:
        position = (price - batch_min) / (batch_max - batch_min)  [0.0 – 1.0]

    The classification window is determined by the caller — pass a single day's
    prices for day-relative labels, or a multi-period window for a broader view.

    Classification:
        - price < neg_threshold (absolute p/kWh)  → 'negative'
        - position < cheap_pct / 100              → 'cheap'
        - position > expensive_pct / 100          → 'expensive'
        - otherwise                               → 'normal'

    When all prices are identical (batch_max == batch_min) every price is 'normal'.

    Args:
        prices: list of dicts with at least a 'price_pence' key.
        settings: dict from settings_cache (must contain the threshold keys).

    Returns:
        The same list with a 'classification' key added/updated on each dict.
    """
    if not prices:
        return prices

    neg_threshold = float(settings.get("price_negative_threshold", "0"))
    cheap_pct = float(settings.get("price_cheap_percent_threshold", "33")) / 100.0
    expensive_pct = float(settings.get("price_expensive_percent_threshold", "67")) / 100.0

    price_values = [p["price_pence"] for p in prices]
    day_min = min(price_values)
    day_max = max(price_values)
    price_range = day_max - day_min

    for p in prices:
        price = p["price_pence"]
        if price < neg_threshold:
            p["classification"] = "negative"
        elif price_range == 0:
            # All prices identical — classify everything as normal
            p["classification"] = "normal"
        else:
            position = (price - day_min) / price_range
            if position < cheap_pct:
                p["classification"] = "cheap"
            elif position > expensive_pct:
                p["classification"] = "expensive"
            else:
                p["classification"] = "normal"

    return prices


def get_current_price_classification(
    price_rows: list,
    now: datetime,
    settings: dict,
) -> Optional[str]:
    """Return the classification string for the current price period, or None.

    Shared helper used by optimization_loop and WebSocketManager.handle to avoid
    duplicating the classify → find-current-period logic in both places.

    Args:
        price_rows: SQLAlchemy ElectricityPrice ORM rows (must have valid_from,
                    valid_to, price_pence attributes).
        now:        Current naive UTC datetime for period matching.
        settings:   Settings dict from settings_cache (for threshold keys).
    """
    if not price_rows:
        return None
    batch = [{"price_pence": p.price_pence} for p in price_rows]
    classify_prices(batch, settings)
    current_idx = next(
        (i for i, p in enumerate(price_rows) if p.valid_from <= now <= p.valid_to),
        None,
    )
    return batch[current_idx].get("classification") if current_idx is not None else None


class OctopusEnergyClient:
    """Fetches unit rates for the active Octopus tariff (Agile or Go)."""

    def _get_tariff_url(self, tariff: Optional[dict] = None) -> str:
        t = tariff or resolve_tariff(get_settings())
        return (
            f"{t['api_base']}/products/{t['product']}"
            f"/electricity-tariffs/{t['tariff']}/standard-unit-rates/"
        )

    async def fetch_prices(self, hours_ahead: int = 48) -> List[dict]:
        """Fetch upcoming prices as half-hour slots.
        Returns list of {valid_from, valid_to, price_pence, classification}."""
        now = datetime.now(timezone.utc)
        period_from = now.replace(minute=0, second=0, microsecond=0)
        period_to = period_from + timedelta(hours=hours_ahead)

        params = {
            "period_from": period_from.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "period_to": period_to.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "page_size": 200,
        }

        try:
            settings = get_settings()
            tariff = resolve_tariff(settings)
            results: List[dict] = []
            async with httpx.AsyncClient(timeout=30) as client:
                url: Optional[str] = self._get_tariff_url(tariff)
                req_params: Optional[dict] = params
                for _ in range(MAX_PAGES):
                    resp = await client.get(url, params=req_params)
                    resp.raise_for_status()
                    data = resp.json()
                    results.extend(data.get("results", []))
                    url = data.get("next")
                    req_params = None  # 'next' URL already carries the query string
                    if not url:
                        break

            prices = expand_to_half_hours(
                results,
                period_from.replace(tzinfo=None),
                period_to.replace(tzinfo=None),
            )

            # Classify all prices relative to the full batch's min/max range
            classify_prices(prices, settings)

            logger.info(
                f"Fetched {len(prices)} half-hour price periods "
                f"({tariff['label']}, {tariff['tariff']}, {len(results)} API rates)"
            )
            return prices

        except Exception as e:
            logger.error(f"Octopus price fetch failed: {e}")
            return []

    async def test_connection(self) -> dict:
        """Test Octopus API connectivity for the active tariff."""
        try:
            tariff = resolve_tariff(get_settings())
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(self._get_tariff_url(tariff), params={"page_size": 1})
                resp.raise_for_status()
                latest = (resp.json().get("results") or [{}])[0].get("value_inc_vat")
                rate = f", latest rate {latest}p/kWh" if latest is not None else ""
                return {
                    "success": True,
                    "message": f"Connected: {tariff['label']} ({tariff['tariff']}){rate}",
                }
        except Exception as e:
            return {"success": False, "message": str(e)}


octopus_client = OctopusEnergyClient()
