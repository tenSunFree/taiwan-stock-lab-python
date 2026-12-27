"""Independent session labels. Only 2026 and 2027 are covered.
Ad hoc overrides are additive. Confirm exceptions before publishing.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.ingestion.trading_calendar import TradingCalendar

TW = ZoneInfo("Asia/Taipei")
NY = ZoneInfo("America/New_York")
ONE = timedelta(days=1)


def dates(txt):
    return {date.fromisoformat(x) for x in txt.split()}


US_HOLIDAYS = dates("""
2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25 2026-06-19 2026-07-03 2026-09-07 2026-11-26 2026-12-25
2027-01-01 2027-01-18 2027-02-15 2027-03-26 2027-05-31 2027-06-18 2027-07-05 2027-09-06 2027-11-25 2027-12-24
""")
EARLY = dates("2026-11-27 2026-12-24 2027-11-26")


def check_year(d):
    if d.year not in (2026, 2027):
        raise ValueError("calendar not covered")


def tw_open(d, extra=()):
    check_year(d)
    return d not in extra and TradingCalendar().is_trading_day(d)


def us_close(d, extra=()):
    check_year(d)
    if d.weekday() >= 5 or d in US_HOLIDAYS or d in extra:
        return None
    return datetime.combine(d, time(13 if d in EARLY else 16), NY).astimezone(TW)


def previous(d, predicate, extra=()):
    for _ in range(45):
        d -= ONE
        if predicate(d, extra):
            return d
    raise ValueError("no prior trading session")


def tx_month(start, extra=()):
    """Shadow default. Day the evening opens, not the attributed trade date."""
    third = start.replace(day=15)
    third += timedelta(days=(2 - third.weekday()) % 7)
    while not tw_open(third, extra):
        third += ONE
    if start >= third:
        start = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start.strftime("%Y%m")


def tx_end(start):
    return datetime.combine(start + ONE, time(5), TW)


def carry_day(d, extra=()):
    p = d - ONE
    while p.weekday() >= 5:
        p -= ONE
    return p if not us_close(p, extra) else None
