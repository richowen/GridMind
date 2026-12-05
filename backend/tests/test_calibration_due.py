"""Scheduler decides when a fortnightly full-charge SOC calibration is due."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models.optimization import SystemState
from app.core.scheduler import is_calibration_due

NOW = datetime(2026, 12, 6, 2, 0)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[SystemState.__table__])
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _state(db, minutes_ago, soc):
    db.add(SystemState(timestamp=NOW - timedelta(minutes=minutes_ago), battery_soc=soc))
    db.commit()


def test_due_when_never_full(db):
    _state(db, 60, 80.0)
    assert is_calibration_due(db, NOW, interval_days=14) is True


def test_not_due_after_recent_full_charge(db):
    _state(db, 3 * 24 * 60, 99.0)
    assert is_calibration_due(db, NOW, interval_days=14) is False


def test_due_when_last_full_charge_older_than_interval(db):
    _state(db, 15 * 24 * 60, 99.0)
    assert is_calibration_due(db, NOW, interval_days=14) is True


def test_still_due_just_after_reaching_full(db):
    """Reaching 99% isn't the end: keep charging ~30 min so the BMS taper
    (charge power → 0) completes and the SOC reference re-aligns."""
    _state(db, 10, 99.0)
    assert is_calibration_due(db, NOW, interval_days=14) is True


def test_disabled_when_interval_zero(db):
    assert is_calibration_due(db, NOW, interval_days=0) is False
