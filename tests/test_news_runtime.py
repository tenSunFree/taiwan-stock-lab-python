import datetime as dt
import logging
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.news_models import ensure_news_tables
from app.db.news_repository import CollectionRunRepository, NewsRepository
from app.news.models import TAIPEI_TZ, ContentLevel, RawArticle
from app.news.runs import CollectionRun
from app.news.runtime import _create_news_engine, load_news_snapshot_non_fatal
from app.news.service import NewsStatus

REPORT_DAY = dt.date(2026, 11, 18)  # Wednesday; data day is Tuesday 11/17
TITLE = "公告本公司115年第三季財務報告"  # 財報: MEDIUM


def weekdays(day):
    return day.weekday() < 5


def t(day, hour, minute=0):
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=TAIPEI_TZ)


def evening():
    return t(18, 18, 0)


def article(stock="2330", market="TWSE"):
    return RawArticle(
        article_id=f"{market}-{stock}",
        market=market,
        stock_id=stock,
        title=TITLE,
        description="d",
        content=None,
        source="MOPS",
        published_at=t(17, 10),
        fetched_at=t(18, 9, 17),
        source_url="https://example.test",
        original_url=None,
        is_official=True,
        content_level=ContentLevel.TITLE_DESCRIPTION,
    )


def record_runs(session, start):
    repo = CollectionRunRepository(session)
    for market in ("TWSE", "TPEX"):
        repo.record(
            CollectionRun(
                run_id=f"r-{market}",
                market=market,
                started_at=start,
                finished_at=start + dt.timedelta(seconds=40),
                success=True,
                error=None,
            )
        )


@pytest.fixture
def url(tmp_path):
    return f"sqlite:///{tmp_path / 'news.db'}"


@pytest.fixture
def seeded(url):
    """A database with one report-worthy notice and healthy collection runs."""
    engine = create_engine(url)
    ensure_news_tables(engine)
    with Session(engine) as session:
        NewsRepository(session).save_new([article()])
        record_runs(session, t(18, 15, 17))
        session.commit()
    engine.dispose()
    return url


def load(url, stocks=("2330",), **kw):
    kw.setdefault("now", evening)
    return load_news_snapshot_non_fatal(
        stocks, REPORT_DAY, database_url=url, is_trading_day=weekdays, **kw
    )


def explode(_url):
    raise AssertionError("no engine should be created")


def test_no_stocks_means_no_lookup_at_all():
    factory = Mock(side_effect=explode)
    assert load("sqlite://", stocks=(), engine_factory=factory) is None
    factory.assert_not_called()


def test_without_a_database_url_the_step_is_skipped(caplog):
    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        factory = Mock(side_effect=explode)
        assert load("  ", engine_factory=factory) is None
    factory.assert_not_called()
    assert "news_snapshot_skipped" in caplog.text


def test_a_notice_is_found_and_logged(seeded, caplog):
    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        snapshot = load(seeded, stocks=("2330", "9999"))
    assert snapshot is not None
    assert snapshot.results["2330"].status is NewsStatus.HAS_EVENT
    assert snapshot.results["9999"].status is NewsStatus.NO_SUITABLE_EVENT
    assert "has_event=1 no_suitable_event=1 data_unavailable=0" in caplog.text
    assert "news_pick stock_id=2330 type=財報 tier=MEDIUM" in caplog.text
    assert "9999" not in caplog.text.split("news_pick")[1]


def test_unavailable_data_is_reported_with_its_reason(url, caplog):
    engine = create_engine(url)
    ensure_news_tables(engine)  # tables exist, but no collection ever ran
    engine.dispose()
    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        snapshot = load(url)
    assert snapshot is not None
    assert snapshot.results["2330"].status is NewsStatus.DATA_UNAVAILABLE
    assert "data_unavailable=1" in caplog.text
    assert "no successful TWSE collection" in caplog.text


def test_a_load_before_the_cutoff_is_unavailable_not_an_error(seeded):
    snapshot = load(seeded, now=lambda: t(18, 16, 0))
    assert snapshot.results["2330"].status is NewsStatus.DATA_UNAVAILABLE
    assert "too early" in snapshot.unavailable_reason


def test_missing_tables_give_none_and_a_logged_error(url, caplog):
    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        assert load(url) is None  # nothing was created in this database
    assert "news_snapshot_failed" in caplog.text


def test_a_failing_engine_gives_none(caplog):
    def broken(_url):
        raise RuntimeError("cannot connect")

    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        assert load("postgresql://x", engine_factory=broken) is None
    assert "news_snapshot_failed" in caplog.text


def test_a_failing_clock_gives_none(seeded):
    def broken():
        raise RuntimeError("clock")

    assert load(seeded, now=broken) is None


def test_the_engine_is_always_disposed(seeded):
    created = []

    def factory(u):
        engine = create_engine(u)
        engine.dispose = Mock(wraps=engine.dispose)
        created.append(engine)
        return engine

    load(seeded, engine_factory=factory)
    load(
        seeded,
        now=lambda: (_ for _ in ()).throw(RuntimeError("x")),
        engine_factory=factory,
    )
    assert len(created) == 2
    for engine in created:
        engine.dispose.assert_called_once_with()


def test_the_lookup_only_reads(seeded):
    engine = create_engine(seeded)

    def counts():
        with Session(engine) as s:
            return (
                len(
                    NewsRepository(s).load_window(
                        {"2330"}, start=t(1, 0).date(), end=t(30, 0).date()
                    )
                ),
                len(CollectionRunRepository(s).successful_finished_by(t(30, 0))),
            )

    before = counts()
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        snapshot = load(seeded, engine_factory=lambda _: engine)
        assert snapshot is not None
        assert statements
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
        assert counts() == before
    finally:
        event.remove(engine, "before_cursor_execute", capture)
        engine.dispose()


def test_postgres_engine_has_bounded_connection_and_statement_waits(monkeypatch):
    factory = Mock()
    monkeypatch.setattr("app.news.runtime.create_engine", factory)
    _create_news_engine("postgresql+psycopg://user:password@localhost/db")
    kwargs = factory.call_args.kwargs
    assert kwargs["connect_args"] == {
        "connect_timeout": 5,
        "options": "-c statement_timeout=5000",
    }
    assert kwargs["poolclass"].__name__ == "NullPool"


def test_duplicate_stock_ids_are_loaded_once(seeded):
    snapshot = load(seeded, stocks=("2330", "2330"))
    assert list(snapshot.results) == ["2330"]


def test_input_iteration_failure_is_nonfatal(caplog):
    def broken():
        raise RuntimeError("private-data")
        yield "2330"

    assert load("sqlite://", stocks=broken()) is None
    assert "error_type=RuntimeError" in caplog.text
    assert "private-data" not in caplog.text


def test_dispose_failure_does_not_replace_success(seeded, caplog):
    engine = create_engine(seeded)
    original_dispose = engine.dispose
    engine.dispose = Mock(side_effect=RuntimeError("dispose failed"))
    try:
        snapshot = load(seeded, engine_factory=lambda _: engine)
        assert snapshot is not None
        engine.dispose.assert_called_once_with()
        assert "news_snapshot_dispose_failed" in caplog.text
    finally:
        original_dispose()


def test_incomplete_snapshot_is_rejected(seeded, monkeypatch, caplog):
    from app.news.service import NewsSnapshot

    monkeypatch.setattr(
        "app.news.runtime.load_news_snapshot",
        lambda *a, **kw: NewsSnapshot({}, REPORT_DAY, evening(), None),
    )
    assert load(seeded) is None
    assert "error_type=ValueError" in caplog.text


def test_failure_log_names_the_location_but_not_the_message(caplog):
    def broken(_url):
        raise RuntimeError("password=secret")

    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        assert load("postgresql://x", engine_factory=broken) is None
    assert "error_type=RuntimeError at=test_news_runtime.py:" in caplog.text
    assert "secret" not in caplog.text
