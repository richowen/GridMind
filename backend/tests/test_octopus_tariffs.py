"""Tests for tariff resolution and half-hour normalisation in octopus_energy."""
from datetime import datetime, timedelta

from app.services.octopus_energy import (
    DEFAULT_API_BASE,
    classify_prices,
    expand_to_half_hours,
    resolve_tariff,
)


def test_resolve_go_default():
    t = resolve_tariff({})
    assert t["type"] == "go"
    assert t["product"] == "GO-VAR-22-10-14"
    assert t["tariff"] == "E-1R-GO-VAR-22-10-14-E"
    assert t["api_base"] == DEFAULT_API_BASE


def test_resolve_agile_switch():
    t = resolve_tariff({
        "octopus_tariff_type": "Agile ",
        "octopus_agile_product": "AGILE-24-10-01",
        "octopus_region": "e",
        "octopus_api_base": "https://api.oegb-kraken.energy/v1/",
    })
    assert t["type"] == "agile"
    assert t["tariff"] == "E-1R-AGILE-24-10-01-E"
    assert t["api_base"] == "https://api.oegb-kraken.energy/v1"


def test_resolve_unknown_type_falls_back():
    assert resolve_tariff({"octopus_tariff_type": "flux"})["type"] == "go"


def _item(frm, to, value):
    return {"valid_from": frm, "valid_to": to, "value_inc_vat": value, "value_exc_vat": value}


def test_go_blocks_expand_to_half_hours():
    # Real shape from the Kraken API for Go: 5h off-peak + 19h peak blocks
    results = [
        _item("2026-12-05T05:30:00Z", "2026-12-06T00:30:00Z", 33.3307),
        _item("2026-12-05T00:30:00Z", "2026-12-05T05:30:00Z", 9.4),
        _item("2026-12-04T05:30:00Z", "2026-12-05T00:30:00Z", 33.3307),
    ]
    wf, wt = datetime(2026, 12, 4, 22, 0), datetime(2026, 12, 6, 22, 0)
    slots = expand_to_half_hours(results, wf, wt)
    # Covered: 22:00 on the 4th → 00:30 on the 6th = 26.5h = 53 slots
    assert len(slots) == 53
    assert slots[0]["valid_from"] == wf
    assert all(s["valid_to"] - s["valid_from"] == timedelta(minutes=30) for s in slots)
    assert all(a["valid_to"] == b["valid_from"] for a, b in zip(slots, slots[1:]))
    by_start = {s["valid_from"]: s["price_pence"] for s in slots}
    assert by_start[datetime(2026, 12, 5, 0, 0)] == 33.3307
    assert by_start[datetime(2026, 12, 5, 0, 30)] == 9.4
    assert by_start[datetime(2026, 12, 5, 5, 0)] == 9.4
    assert by_start[datetime(2026, 12, 5, 5, 30)] == 33.3307
    assert sum(1 for v in by_start.values() if v == 9.4) == 10  # 5h off-peak


def test_open_ended_rate_capped_at_window():
    results = [_item("2026-12-04T05:30:00Z", None, 30.0)]
    wf, wt = datetime(2026, 12, 4, 6, 0), datetime(2026, 12, 4, 8, 0)
    assert len(expand_to_half_hours(results, wf, wt)) == 4


def test_agile_half_hours_pass_through():
    results = [
        _item("2026-12-04T22:30:00Z", "2026-12-04T23:00:00Z", 34.99),
        _item("2026-12-04T22:00:00Z", "2026-12-04T22:30:00Z", 39.5),
    ]
    slots = expand_to_half_hours(results, datetime(2026, 12, 4, 22, 0), datetime(2026, 12, 5, 0, 0))
    assert [s["price_pence"] for s in slots] == [39.5, 34.99]


def test_go_classification_cheap_vs_expensive():
    results = [
        _item("2026-12-05T00:30:00Z", "2026-12-05T05:30:00Z", 9.4),
        _item("2026-12-04T05:30:00Z", "2026-12-05T00:30:00Z", 33.3307),
    ]
    slots = expand_to_half_hours(results, datetime(2026, 12, 4, 22, 0), datetime(2026, 12, 5, 6, 0))
    classify_prices(slots, {})
    assert {s["classification"] for s in slots if s["price_pence"] == 9.4} == {"cheap"}
    assert {s["classification"] for s in slots if s["price_pence"] > 30} == {"expensive"}
