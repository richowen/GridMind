"""Met Office and National Grid feed parsing. Samples copy the feeds' real layout (1 January 2027)."""
from datetime import datetime

import httpx
import pytest

from app.services import risk_feeds
from app.services.risk_feeds import parse_met_office, parse_power_cuts

NOW = datetime(2027, 1, 1, 12, 0)


def item(title, valid, areas="Herefordshire, Shropshire, Warwickshire"):
    return (f"<item><title>{title}</title><link>https://www.metoffice.gov.uk/w?a=1&amp;b=2</link>"
            f"<description>{title}: {areas} valid from {valid}</description></item>")


def feed(*items):
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>{"".join(items)}</channel></rss>'


WIND = item("Yellow warning of wind affecting West Midlands", "1700 Fri 01 Jan to 1100 Sat 02 Jan")
ICE = item("Yellow warning of ice affecting West Midlands", "1700 Fri 01 Jan to 1100 Sat 02 Jan")
AMBER = item("Amber warning of snow, wind affecting West Midlands", "1700 Fri 01 Jan to 1100 Sat 02 Jan")
WALES = item("Red warning of wind affecting Wales", "1700 Fri 01 Jan to 1100 Sat 02 Jan", "Powys")


def titles(xml, **kw):
    kw = {"region": "West Midlands", "hazards": ["wind", "snow"], **kw}
    return [w.title.split(" affecting")[0] for w in parse_met_office(xml, NOW, **kw)]


def test_picks_region_and_hazard():
    assert titles(feed(WIND, ICE, AMBER, WALES)) == ["Yellow warning of wind", "Amber warning of snow, wind"]


def test_level_area_and_hazard_filters():
    assert titles(feed(WIND, AMBER), min_level="amber") == ["Amber warning of snow, wind"]
    assert titles(feed(WIND), area="shropshire") and not titles(feed(WIND), area="Staffordshire")
    assert titles(feed(ICE), hazards=[]) == ["Yellow warning of ice"]
    thunder = item("Yellow warning of thunderstorms affecting West Midlands", "1700 Fri 01 Jan to 1900 Fri 01 Jan")
    assert titles(feed(thunder), hazards=["thunderstorm"])


def test_several_areas_can_be_listed():
    home = "Shropshire, Worcestershire,herefordshire"
    far = item("Yellow warning of snow, ice affecting West Midlands", "1800 Sat 02 Jan to 1200 Sun 03 Jan", "Staffordshire")
    assert titles(feed(far)) == ["Yellow warning of snow, ice"]
    assert titles(feed(far), area=home) == []
    assert titles(feed(WIND), area=home) == ["Yellow warning of wind"]


def test_times_are_converted_from_uk_local_time():
    summer = item("Yellow warning of wind affecting Wales", "0300 Thu 01 Jul to 1500 Thu 01 Jul")
    w, = parse_met_office(feed(summer), datetime(2027, 6, 30, 12), "Wales")
    assert (w.start, w.end) == (datetime(2027, 7, 1, 2), datetime(2027, 7, 1, 14))
    assert w.url == "https://www.metoffice.gov.uk/w?a=1&b=2"


def test_year_is_worked_out_across_new_year():
    xml = feed(item("Yellow warning of wind affecting Wales", "1800 Thu 31 Dec to 0600 Fri 01 Jan"))
    w, = parse_met_office(xml, datetime(2026, 12, 31, 12), "Wales")
    assert (w.start, w.end) == (datetime(2026, 12, 31, 18), datetime(2027, 1, 1, 6))


def test_ended_warnings_are_dropped_and_no_warnings_is_fine():
    old = item("Yellow warning of wind affecting West Midlands", "0300 Fri 01 Jan to 1100 Fri 01 Jan")
    assert titles(feed(old)) == [] and titles(feed()) == []


def test_changed_format_is_an_error_not_silence():
    with pytest.raises(ValueError):
        titles(feed(item("Yellow warning of wind affecting West Midlands", "sometime soon")))
    with pytest.raises(ValueError):
        titles("<html></html>")


HEADER = ("upload_date,status,planned,planned_outage_start_date,planned_outage_end_date,"
          "date_of_reported_fault,date_of_restoration,etr,postcode")
FRESH = "2027-01-01T11:55:00"


def cuts(*rows, postcode="AB1 2CD"):
    return parse_power_cuts("\n".join((HEADER, *rows)), NOW, postcode)


def planned(start, end, codes):
    return f'{FRESH},In Progress,true,{start},{end},,,,"{codes}"'


def fault(codes, etr="", restored=""):
    return f'{FRESH},In Progress,false,,,2027-01-01T09:00:00,{restored},{etr},"{codes}"'


def test_planned_cut_needs_the_exact_postcode():
    row = planned("2027-01-03T09:00:00", "2027-01-03T15:00:00", "AB1 2ZZ, ab12cd")
    w, = cuts(row)
    assert (w.start, w.end) == (datetime(2027, 1, 3, 9), datetime(2027, 1, 3, 15))
    assert cuts(row, postcode="AB1 2XX") == []


def test_months_long_planned_entry_is_capped():
    assert cuts(planned("2026-07-22T12:00:00", "2027-01-22T12:00:00", "AB1 2CD")) == []


def test_fault_in_the_same_sector_counts_until_repaired():
    w, = cuts(fault("AB1 2ZZ"))
    assert w.end == datetime(2027, 1, 1, 15)
    assert cuts(fault("AB1 2ZZ", etr="2027-01-01T20:00:00"))[0].end == datetime(2027, 1, 1, 20)
    assert cuts(fault("AB1 3ZZ")) == []
    assert cuts(fault("AB1 2ZZ", restored="2027-01-01T11:00:00")) == []


def test_out_of_date_or_changed_list_is_an_error():
    with pytest.raises(ValueError, match="out of date"):
        cuts(fault("AB1 2ZZ").replace(FRESH, "2026-12-26T23:36:00"))
    with pytest.raises(ValueError, match="changed"):
        parse_power_cuts("a,b\n1,2", NOW, "AB1 2CD")


# ── Downloading ───────────────────────────────────────────────────────────────

def serve(monkeypatch, *replies):
    """Answer each request with the next reply: a response, or an error to raise."""
    replies, client = list(replies), httpx.AsyncClient

    def handle(request):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(risk_feeds.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    return replies


async def test_a_slow_answer_is_tried_once_more(monkeypatch):
    left = serve(monkeypatch, httpx.ReadTimeout("slow"), httpx.Response(200, text="ok"))
    assert (await risk_feeds._download("https://example.com/feed")).text == "ok"
    assert left == []


async def test_two_slow_answers_are_a_failure(monkeypatch):
    left = serve(monkeypatch, httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow"), httpx.Response(200))
    with pytest.raises(httpx.ReadTimeout):
        await risk_feeds._download("https://example.com/feed")
    assert len(left) == 1
