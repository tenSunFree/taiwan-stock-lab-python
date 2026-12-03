"""The news snapshot step of the ranking job: log-only, and never fatal."""

import datetime as dt
import logging
from unittest.mock import Mock

import pytest

from app.jobs.daily_ranking import InMemoryRawPayloadRepository, run
from app.news.models import TAIPEI_TZ
from app.domain.scoring import ScoredStock
from app.news.models import ContentLevel, RawArticle
from app.news.service import NewsResult, NewsSnapshot, NewsStatus, select_news
from tests.test_daily_ranking import (
    FINMIND_STOCK_INFO_LIMIT_UP,
    FINMIND_STOCK_INFO_TPEX_STOCK,
    TPEX_JSON_NON_LIMIT_UP,
    TWSE_CSV_LIMIT_UP,
    _merged_stock_info,
    make_all_clients,
)

REPORT_DAY = dt.date(2026, 8, 7)


def event_snapshot():
    published = dt.datetime(2026, 8, 6, 10, tzinfo=TAIPEI_TZ)
    article = RawArticle(
        article_id="test-notice",
        market="TWSE",
        stock_id="1101",
        title="公告本公司115年第三季財務報告",
        description=None,
        content=None,
        source="MOPS",
        published_at=published,
        fetched_at=published,
        source_url="https://example.test",
        original_url=None,
        is_official=True,
        content_level=ContentLevel.TITLE_ONLY,
    )
    snapshot = select_news(
        [article],
        ["1101"],
        report_date=REPORT_DAY,
        is_trading_day=lambda d: d.weekday() < 5,
    )
    assert snapshot.results["1101"].status is NewsStatus.HAS_EVENT
    return snapshot


@pytest.fixture
def ranked(monkeypatch):
    """Make the fixture's one limit-up stock count as ranked (the real
    completeness gate would leave the list empty for this thin fixture)."""
    monkeypatch.setenv("TARGET_TRADING_DATE", REPORT_DAY.isoformat())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LINE_DELIVERY_MODE", raising=False)
    monkeypatch.delenv("REPORT_DRY_RUN", raising=False)
    scored = ScoredStock(
        stock_id="1101",
        total_score=82.5,
        data_completeness=0.90,
        factor_scores={
            "liquidity": 90.0,
            "volume_price": 80.0,
            "momentum": 75.0,
            "institutional": 70.0,
            "fundamental": 85.0,
            "risk_quality": None,
        },
        risk_flags=(),
    )
    # Exercise the actual completeness gate and Top N selection.
    monkeypatch.setattr("app.jobs.daily_ranking.score_candidates", lambda _: [scored])


def run_job(**kwargs):
    repository = InMemoryRawPayloadRepository()
    twse, tpex, finmind, statements = make_all_clients(
        repository=repository,
        twse_csv=TWSE_CSV_LIMIT_UP,
        tpex_rows=TPEX_JSON_NON_LIMIT_UP,
        stock_info_data=_merged_stock_info(
            FINMIND_STOCK_INFO_LIMIT_UP, FINMIND_STOCK_INFO_TPEX_STOCK
        ),
    )
    return run(
        repository=repository,
        twse_client=twse,
        tpex_client=tpex,
        finmind_client=finmind,
        financial_statement_client=statements,
        **kwargs,
    )


def test_the_loader_gets_the_ranked_stocks_and_the_report_date(ranked):
    calls = []

    def loader(stock_ids, report_date):
        calls.append((list(stock_ids), report_date))
        return event_snapshot()

    assert run_job(news_snapshot_loader=loader) == 0
    assert calls == [(["1101"], REPORT_DAY)]


def test_a_loader_that_returns_nothing_does_not_matter(ranked):
    assert run_job(news_snapshot_loader=lambda *_: None) == 0


def test_a_loader_that_raises_does_not_fail_the_run(ranked, caplog):
    def loader(*_):
        raise RuntimeError("database is down")

    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        assert run_job(news_snapshot_loader=loader) == 0
    assert "news_snapshot_failed" in caplog.text
    assert "Provisional pipeline complete" in caplog.text


def test_nothing_ranked_means_no_lookup(monkeypatch):
    monkeypatch.setenv("TARGET_TRADING_DATE", REPORT_DAY.isoformat())
    monkeypatch.delenv("DATABASE_URL", raising=False)

    monkeypatch.setenv("LINE_DELIVERY_MODE", "off")
    monkeypatch.delenv("REPORT_DRY_RUN", raising=False)
    monkeypatch.setattr("app.jobs.daily_ranking.score_candidates", lambda _: [])
    loader = Mock(side_effect=AssertionError("unexpected lookup"))
    assert run_job(news_snapshot_loader=loader) == 0
    loader.assert_not_called()


def test_the_default_loader_skips_without_a_database(ranked, caplog):
    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        assert run_job() == 0
    assert "news_snapshot_skipped" in caplog.text


def test_the_default_loader_survives_an_unreachable_database(
    ranked, monkeypatch, caplog, tmp_path
):
    # A database where the news tables do not exist: logged, not fatal.
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'empty.db'}")
    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        assert run_job() == 0
    assert "news_snapshot_failed" in caplog.text


def printed_report(capsys, tmp_path, monkeypatch, **kwargs):
    monkeypatch.setenv("REPORT_DRY_RUN", "true")
    monkeypatch.setenv("LINE_DELIVERY_MODE", "off")
    preview_dir = tmp_path / "preview"
    monkeypatch.setenv("REPORT_PREVIEW_DIR", str(preview_dir))
    for path in preview_dir.glob("message_*.json"):
        path.unlink()
    assert run_job(**kwargs) == 0
    output = capsys.readouterr().out
    files = {
        p.name: p.read_bytes() for p in (tmp_path / "preview").glob("message_*.json")
    }
    assert files, "expected an actual Flex preview, not a fallback"
    return output, files


def test_the_report_is_identical_whatever_the_news_step_does(
    ranked, capsys, tmp_path, monkeypatch
):
    def raising(*_):
        raise RuntimeError("boom")

    without = printed_report(
        capsys, tmp_path, monkeypatch, news_snapshot_loader=lambda *_: None
    )
    with_snapshot = printed_report(
        capsys, tmp_path, monkeypatch, news_snapshot_loader=lambda *_: event_snapshot()
    )
    other_statuses = []
    for status in (NewsStatus.NO_SUITABLE_EVENT, NewsStatus.DATA_UNAVAILABLE):
        snapshot = NewsSnapshot(
            {"1101": NewsResult("1101", status, None, None)},
            REPORT_DAY,
            dt.datetime(2026, 8, 7, 17, tzinfo=TAIPEI_TZ),
            None,
        )
        other_statuses.append(
            printed_report(
                capsys, tmp_path, monkeypatch, news_snapshot_loader=lambda *_: snapshot
            )
        )
    failing = printed_report(
        capsys, tmp_path, monkeypatch, news_snapshot_loader=raising
    )
    assert "REPORT_DRY_RUN preview" in without[0]
    assert "1101" in without[0]
    assert without == with_snapshot == failing
    assert all(output == without for output in other_statuses)


def test_message_versions_are_unchanged_by_the_news_step():
    from app.jobs.daily_ranking import MESSAGE_VERSION, TEXT_MESSAGE_VERSION

    assert (MESSAGE_VERSION, TEXT_MESSAGE_VERSION) == ("flex-v4", "text-v16")


def test_optional_news_import_failure_is_nonfatal(ranked, monkeypatch, caplog):
    import sys

    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setitem(sys.modules, "app.news.runtime", None)
    assert run_job() == 0
    assert "news_snapshot_failed" in caplog.text
    assert "error_type=ModuleNotFoundError" in caplog.text
