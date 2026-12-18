"""Weekday market closures of the Taiwan Stock Exchange, 2026 and 2027.

Source: the TWSE's published market open/closed calendars (民國 115 and 116
年開(休)市日期表).  Only WEEKDAYS are listed: Saturdays and Sundays are never
trading days and are handled by `TradingCalendar` itself.

Included on purpose:
  * national holidays and their make-up days off (補假);
  * the lunar new year closure;
  * the days right before it on which the market does not trade and only
    settles (2026-02-12/13, 2027-02-02/03) — no prices are published, so for
    "was this a trading day" they are closed.

NOT included (they cannot be known in advance): typhoon, earthquake or other
ad-hoc closures.  A caller that needs those must pass its own holiday set.

The tables cover 2026-01-01 .. 2027-12-31 only (`COVERED_THROUGH`).  Beyond
that `TradingCalendar.is_covered()` is False and the calendar silently
degrades to "weekdays only", so a job should say so in its log instead of
pretending to know.  Extend the tables when TWSE publishes the next year,
normally in the last quarter of the year before.

`tests/test_trading_calendar.py` checks the weekday count of each year
against the official number of trading days (243 for 2026, 242 for 2027).
"""

from __future__ import annotations

import datetime as dt

COVERED_FROM = dt.date(2026, 1, 1)
COVERED_THROUGH = dt.date(2027, 12, 31)

TWSE_CLOSED_WEEKDAYS: frozenset[dt.date] = frozenset(
    {
        # ---- 2026 (民國 115 年): 243 trading days ----
        dt.date(2026, 1, 1),  # 開國紀念日
        dt.date(2026, 2, 12),  # 春節前，僅辦理結算交割
        dt.date(2026, 2, 13),  # 春節前，僅辦理結算交割
        dt.date(2026, 2, 16),  # 農曆除夕及春節 (2/15 Sun .. 2/20 Fri)
        dt.date(2026, 2, 17),
        dt.date(2026, 2, 18),
        dt.date(2026, 2, 19),
        dt.date(2026, 2, 20),  # 補假
        dt.date(2026, 2, 27),  # 和平紀念日補假
        dt.date(2026, 4, 3),  # 兒童節補假
        dt.date(2026, 4, 6),  # 民族掃墓節補假
        dt.date(2026, 5, 1),  # 勞動節
        dt.date(2026, 6, 19),  # 端午節
        dt.date(2026, 9, 25),  # 中秋節
        dt.date(2026, 9, 28),  # 孔子誕辰紀念日暨教師節
        dt.date(2026, 10, 9),  # 國慶日補假
        dt.date(2026, 10, 26),  # 光復節補假
        dt.date(2026, 12, 25),  # 行憲紀念日
        # ---- 2027 (民國 116 年): 242 trading days ----
        dt.date(2027, 1, 1),  # 開國紀念日
        dt.date(2027, 2, 2),  # 春節前，僅辦理結算交割
        dt.date(2027, 2, 3),  # 春節前，僅辦理結算交割
        dt.date(2027, 2, 4),  # 農曆除夕及春節 (2/4 Thu .. 2/10 Wed)
        dt.date(2027, 2, 5),
        dt.date(2027, 2, 8),
        dt.date(2027, 2, 9),  # 補假
        dt.date(2027, 2, 10),  # 補假
        dt.date(2027, 3, 1),  # 和平紀念日補假
        dt.date(2027, 4, 5),  # 民族掃墓節
        dt.date(2027, 4, 6),  # 兒童節補假
        dt.date(2027, 4, 30),  # 勞動節補假
        dt.date(2027, 6, 9),  # 端午節
        dt.date(2027, 9, 15),  # 中秋節
        dt.date(2027, 9, 28),  # 孔子誕辰紀念日暨教師節
        dt.date(2027, 10, 11),  # 國慶日補假
        dt.date(2027, 10, 25),  # 光復節
        dt.date(2027, 12, 24),  # 行憲紀念日補假
        dt.date(2027, 12, 31),  # 開國紀念日補假 (2028-01-01 is a Saturday)
    }
)
