import datetime as dt

import pytest

from app.ingestion.trading_calendar import (
    StaleDataError,
    TradingCalendar,
    verify_source_date_matches,
)


def test_weekend_is_not_trading_day():
    cal = TradingCalendar()
    saturday = dt.date(2026, 8, 8)
    assert cal.is_trading_day(saturday) is False


def test_weekday_is_trading_day_by_default():
    cal = TradingCalendar()
    friday = dt.date(2026, 8, 7)
    assert cal.is_trading_day(friday) is True


def test_holiday_override():
    holiday = dt.date(2026, 8, 7)
    cal = TradingCalendar(holiday_dates={holiday})
    assert cal.is_trading_day(holiday) is False


def test_stale_data_raises():
    with pytest.raises(StaleDataError):
        verify_source_date_matches(
            target_date=dt.date(2026, 8, 7),
            source_reported_date=dt.date(2026, 8, 6),
            source_name="finmind",
        )


def test_matching_date_does_not_raise():
    verify_source_date_matches(
        target_date=dt.date(2026, 8, 7),
        source_reported_date=dt.date(2026, 8, 7),
        source_name="finmind",
    )


# --- Built-in TWSE closures (2026-2027) -----------------------------------


def _trading_days_in_year(cal: TradingCalendar, year: int) -> int:
    day, count = dt.date(year, 1, 1), 0
    while day.year == year:
        count += cal.is_trading_day(day)
        day += dt.timedelta(days=1)
    return count


@pytest.mark.parametrize("year,official_count", [(2026, 243), (2027, 242)])
def test_builtin_calendar_matches_the_official_trading_day_count(year, official_count):
    # The exchange announced 243 trading days for 2026 and 242 for 2027.
    assert _trading_days_in_year(TradingCalendar(), year) == official_count


@pytest.mark.parametrize(
    "closed",
    [
        dt.date(2026, 12, 25),  # 行憲紀念日
        dt.date(2026, 10, 26),  # 光復節補假
        dt.date(2026, 2, 13),  # 春節前僅結算交割
        dt.date(2027, 2, 1) + dt.timedelta(days=1),  # 2027-02-02 settlement only
        dt.date(2027, 12, 31),
    ],
)
def test_builtin_calendar_knows_the_holidays(closed):
    assert TradingCalendar().is_trading_day(closed) is False


@pytest.mark.parametrize(
    "open_day",
    [dt.date(2026, 12, 24), dt.date(2026, 12, 31), dt.date(2027, 2, 1)],
)
def test_builtin_calendar_keeps_normal_days_open(open_day):
    assert TradingCalendar().is_trading_day(open_day) is True


def test_a_supplied_holiday_set_replaces_the_builtin_one():
    cal = TradingCalendar(holiday_dates=set())
    assert cal.is_trading_day(dt.date(2026, 12, 25)) is True


def test_is_covered_reports_the_range_of_the_builtin_table():
    cal = TradingCalendar()
    assert cal.is_covered(dt.date(2026, 12, 9)) is True
    assert cal.is_covered(dt.date(2028, 1, 3)) is False
    assert TradingCalendar(holiday_dates=set()).is_covered(dt.date(2030, 1, 1))
