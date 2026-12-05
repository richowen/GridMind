"""Time-of-day house load profile built from the inverter's daily load-energy counter."""
from datetime import datetime, timedelta

import pytest

from app.core.load_profile import LoadSample, build_load_profile, slot_averages
from tests.conftest import make_varying_prices


def _samples(start, hours, kw, mode="Self Use", counter0=0.0):
    """5-minute counter samples for a constant load (counter steps 0.1 kWh like the real one)."""
    out, counter, t = [], counter0, start
    for _ in range(int(hours * 12) + 1):
        out.append(LoadSample(t, round(counter, 1), mode))
        counter += kw / 12
        t += timedelta(minutes=5)
    return out


def test_constant_load_gives_that_slot_average():
    # Two winter days (UTC == UK local), 07:00-08:00 at 1.2 kW
    s = _samples(datetime(2026, 12, 1, 7, 0), 1, 1.2) + _samples(datetime(2026, 12, 2, 7, 0), 1, 1.2)
    avgs = slot_averages(s)
    assert avgs[14] == pytest.approx(1.2, abs=0.1)   # 07:00 slot
    assert avgs[15] == pytest.approx(1.2, abs=0.1)   # 07:30 slot


def test_midnight_counter_reset_is_skipped():
    before = _samples(datetime(2026, 12, 1, 23, 0), 1, 1.0, counter0=30.0)
    after = _samples(datetime(2026, 12, 2, 0, 5), 1, 1.0)
    avgs = slot_averages(before + after)
    assert all(v >= 0 for v in avgs.values())
    assert avgs[0] == pytest.approx(1.0, abs=0.15)


def test_force_charge_intervals_are_excluded():
    """The inverter's load figures read ~0 (or negative) during Force Charge."""
    s = (_samples(datetime(2026, 12, 1, 3, 0), 1, 0.8)
         + _samples(datetime(2026, 12, 2, 3, 0), 1, 0.0, mode="Force Charge")
         + _samples(datetime(2026, 12, 3, 3, 0), 1, 0.8))
    assert slot_averages(s)[6] == pytest.approx(0.8, abs=0.1)


def test_slot_with_too_little_data_falls_back():
    s = _samples(datetime(2026, 12, 1, 7, 0), 0.5, 3.0)   # one 30-min window only
    prices = make_varying_prices([20.0] * 48)             # starts 2026-04-23 00:00 UTC
    profile = build_load_profile(s, prices, fallback_kw=2.0)
    assert profile[14] == 2.0


def test_profile_follows_uk_local_time():
    """In summer (BST) the 07:00 UTC price period is 08:00 on the house clock."""
    s = []
    for day in range(1, 4):
        s += _samples(datetime(2026, 7, day, 7, 0), 1, 4.0)   # 08:00-09:00 BST
    prices = make_varying_prices([20.0] * 48)                 # 2026-04-23, BST
    profile = build_load_profile(s, prices, fallback_kw=2.0)
    assert profile[14] == pytest.approx(4.0, abs=0.15)        # 07:00 UTC period
    assert profile[12] == 2.0                                 # 06:00 UTC: no data


@pytest.fixture
def db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database import Base
    from app.models.optimization import SystemState
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[SystemState.__table__])
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_profile_from_recorded_system_states(db):
    from app.core.load_profile import load_profile_from_db
    from app.models.optimization import SystemState
    now = datetime(2026, 12, 5, 12, 0)
    for day in range(1, 4):                                   # 3 recent days, 07:00-08:00 at 1.2 kW
        for s in _samples(now - timedelta(days=day) - timedelta(hours=5), 1, 1.2):
            db.add(SystemState(timestamp=s.timestamp, load_energy_today_kwh=s.counter_kwh,
                               battery_mode=s.mode))
    for s in _samples(now - timedelta(days=40) - timedelta(hours=5), 1, 9.0):   # too old
        db.add(SystemState(timestamp=s.timestamp, load_energy_today_kwh=s.counter_kwh))
    db.add(SystemState(timestamp=now - timedelta(hours=1), battery_soc=50.0))   # no counter
    db.commit()

    prices = make_varying_prices([20.0] * 48)   # 2026-04-23 is BST
    profile = load_profile_from_db(db, now, prices, fallback_kw=2.0)
    assert profile[12] == pytest.approx(1.2, abs=0.1)   # 06:00 UTC == 07:00 BST
    assert profile[0] == 2.0
