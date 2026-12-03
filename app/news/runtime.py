"""Run-time glue for the "recent focus" news snapshot (non-fatal by design).

`load_news_snapshot_non_fatal` is what the daily ranking job calls.  It owns
its own engine and session, separate from every other database use of the
ranking job, and it never raises: any failure (no DATABASE_URL, a missing
table, a connection problem, a bug) is logged and becomes `None`, which the
caller treats as "no news information this run".  The quantitative report
must never depend on it.

It only reads.  It does not create tables; `news_collect` owns them.

The log lines are the only output of this step in the first integration
stage: nothing here reaches the report text, the Flex cards, the delivery
fingerprint or the ranking.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import traceback
from collections import Counter
from typing import Callable, Iterable

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.pool import NullPool
from sqlalchemy.orm import Session

from app.news.loader import load_news_snapshot
from app.news.models import TAIPEI_TZ
from app.news.service import NewsSnapshot, NewsStatus

logger = logging.getLogger("daily_ranking")

# Bound PostgreSQL connection and individual statement waits. These are not
# an end-to-end deadline (DNS, network stalls and multiple queries can add time).
CONNECT_TIMEOUT_SECONDS = 5
STATEMENT_TIMEOUT_MS = 5000


def _create_news_engine(database_url: str) -> Engine:
    url = make_url(database_url)
    kwargs = {"poolclass": NullPool}
    if url.get_backend_name() == "postgresql":
        kwargs["connect_args"] = {
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "options": f"-c statement_timeout={STATEMENT_TIMEOUT_MS}",
        }
    return create_engine(url, **kwargs)


def _where(exc: BaseException) -> str:
    """Innermost frame as `file:line`, without the exception message.

    Messages from database drivers can carry credentials, SQL or parameters,
    so they are never logged; the location is enough to find the failing code.
    """
    try:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        return f"{os.path.basename(frame.filename)}:{frame.lineno}"
    except Exception:  # noqa: BLE001
        return "unknown"


def _now_taipei() -> dt.datetime:
    return dt.datetime.now(TAIPEI_TZ)


def log_news_snapshot(snapshot: NewsSnapshot) -> None:
    """One summary line, then one line per stock that has an event.

    Titles are not logged (they can be long and are not needed to check the
    selection); the stock, type, tier, window and published date are.
    """
    counts = Counter(r.status for r in snapshot.results.values())
    logger.info(
        "news_snapshot report_date=%s stocks=%d has_event=%d no_suitable_event=%d "
        "data_unavailable=%d latest_published=%s reason=%s",
        snapshot.report_date,
        len(snapshot.results),
        counts[NewsStatus.HAS_EVENT],
        counts[NewsStatus.NO_SUITABLE_EVENT],
        counts[NewsStatus.DATA_UNAVAILABLE],
        snapshot.latest_published_date,
        snapshot.unavailable_reason,
    )
    for stock_id in sorted(snapshot.results):
        result = snapshot.results[stock_id]
        if result.status is not NewsStatus.HAS_EVENT or result.candidate is None:
            continue
        candidate = result.candidate
        logger.info(
            "news_pick stock_id=%s type=%s tier=%s subsidiary=%s window=%s "
            "published=%s",
            stock_id,
            candidate.event_type.value,
            candidate.tier.name,
            candidate.is_subsidiary,
            result.window_trading_days,
            candidate.notice.first_published_at.astimezone(TAIPEI_TZ).date(),
        )


def load_news_snapshot_non_fatal(
    stock_ids: Iterable[str],
    report_date: dt.date,
    *,
    database_url: str,
    is_trading_day: Callable[[dt.date], bool],
    now: Callable[[], dt.datetime] = _now_taipei,
    engine_factory: Callable[[str], Engine] = _create_news_engine,
) -> NewsSnapshot | None:
    """The news snapshot for `stock_ids`, or None when it cannot be built."""
    engine = None
    wanted: list[str] = []
    try:
        wanted = sorted(set(stock_ids))
        if not wanted:
            return None
        database_url = database_url.strip()
        if not database_url:
            logger.info(
                "news_snapshot_skipped report_date=%s stocks=%d reason=DATABASE_URL not set",
                report_date,
                len(wanted),
            )
            return None
        engine = engine_factory(database_url)
        with Session(engine) as session:
            snapshot = load_news_snapshot(
                session,
                wanted,
                report_date=report_date,
                now=now(),
                is_trading_day=is_trading_day,
            )
        # Fail closed on unexpected result shape; a partial snapshot must not
        # be mistaken for a complete one in future report integration.
        if snapshot.report_date != report_date or set(snapshot.results) != set(wanted):
            raise ValueError("news snapshot does not match requested date/stocks")
        log_news_snapshot(snapshot)
        return snapshot
    except Exception as exc:  # noqa: BLE001 - news is optional
        # Database exceptions can include credentials, SQL and parameters.
        # Keep routine production logs free of raw exception strings.
        logger.error(
            "news_snapshot_failed report_date=%s stocks=%d error_type=%s at=%s",
            report_date,
            len(wanted),
            type(exc).__name__,
            _where(exc),
        )
        return None
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "news_snapshot_dispose_failed report_date=%s error_type=%s",
                    report_date,
                    type(exc).__name__,
                )
