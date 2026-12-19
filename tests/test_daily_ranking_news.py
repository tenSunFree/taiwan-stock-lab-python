"""The news snapshot step of the ranking job: display only, and never fatal."""

import datetime as dt
import logging
import re
from unittest.mock import Mock

import pytest

from app.jobs.daily_ranking import InMemoryRawPayloadRepository, run
from app.news.models import TAIPEI_TZ
from app.domain.scoring import ScoredStock
from app.news.models import ContentLevel, RawArticle
from app.news.service import NewsResult, NewsSnapshot, NewsStatus, select_news
from app.reports.news_view import NEWS_NOTE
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
    monkeypatch.setenv("NEWS_FOCUS_DISPLAY", "on")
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


NEWS_BODY = re.compile(r"^【[^】]+】\d+/\d+ ")


def quantitative_lines(output: str) -> list[str]:
    """The report text without the 近期焦點 block, its note, blank lines and the
    size counters (which necessarily grow with the block)."""
    kept = []
    for line in output.splitlines():
        if (
            not line.strip()
            or line.startswith("📰")
            or NEWS_BODY.match(line)
            or line == NEWS_NOTE
            or line.startswith("UTF-16 length:")
        ):
            continue
        kept.append(re.sub(r"\d+ / 50000 bytes", "N / 50000 bytes", line))
    return kept


def no_event_snapshot(status):
    return NewsSnapshot(
        {"1101": NewsResult("1101", status, None, None)},
        REPORT_DAY,
        dt.datetime(2026, 8, 7, 17, tzinfo=TAIPEI_TZ),
        None,
    )


def test_news_never_changes_the_quantitative_report(
    ranked, capsys, tmp_path, monkeypatch
):
    def raising(*_):
        raise RuntimeError("boom")

    loaders = {
        "none": lambda *_: None,
        "event": lambda *_: event_snapshot(),
        "no_event": lambda *_: no_event_snapshot(NewsStatus.NO_SUITABLE_EVENT),
        "unavailable": lambda *_: no_event_snapshot(NewsStatus.DATA_UNAVAILABLE),
        "raising": raising,
    }
    outputs = {
        name: printed_report(
            capsys, tmp_path, monkeypatch, news_snapshot_loader=loader
        )[0]
        for name, loader in loaders.items()
    }
    baseline = quantitative_lines(outputs["none"])
    assert "1101" in outputs["none"] and baseline
    for name, output in outputs.items():
        assert quantitative_lines(output) == baseline, name


def test_the_news_block_shows_each_state(ranked, capsys, tmp_path, monkeypatch):
    shown = {}
    for name, loader in {
        "event": lambda *_: event_snapshot(),
        "no_event": lambda *_: no_event_snapshot(NewsStatus.NO_SUITABLE_EVENT),
        "unavailable": lambda *_: no_event_snapshot(NewsStatus.DATA_UNAVAILABLE),
        "none": lambda *_: None,
    }.items():
        shown[name] = printed_report(
            capsys, tmp_path, monkeypatch, news_snapshot_loader=loader
        )
    event_text, event_files = shown["event"]
    assert "📰 近期焦點（公開資訊觀測站，公告範圍至 8/6）" in event_text
    assert "【財報】8/6 公告本公司115年第三季財務報告" in event_text
    assert NEWS_NOTE in event_text
    assert any("近期焦點" in f.decode("utf-8") for f in event_files.values())

    assert "近期無符合條件的重大訊息（公告範圍至 8/6）" in shown["no_event"][0]
    # No snapshot and an unavailable snapshot are both "cannot confirm".
    for name in ("unavailable", "none"):
        assert "📰 近期焦點：資料暫時無法確認" in shown[name][0]
        assert "近期無符合條件" not in shown[name][0]


@pytest.mark.parametrize("value", ["off", "OFF", "false", "0", "no"])
def test_the_display_can_be_switched_off(value, ranked, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("NEWS_FOCUS_DISPLAY", value)
    output, files = printed_report(
        capsys, tmp_path, monkeypatch, news_snapshot_loader=lambda *_: event_snapshot()
    )
    assert "📰" not in output and NEWS_NOTE not in output
    assert not any("近期焦點" in f.decode("utf-8") for f in files.values())


def test_news_view_failure_never_fails_the_report(
    ranked, capsys, tmp_path, monkeypatch
):
    def broken(*_args, **_kwargs):
        raise RuntimeError("view bug")

    monkeypatch.setattr("app.jobs.daily_ranking.build_news_views", broken)
    output, _ = printed_report(
        capsys, tmp_path, monkeypatch, news_snapshot_loader=lambda *_: event_snapshot()
    )
    assert "1101" in output and "📰 近期焦點：資料暫時無法確認" in output


def test_message_versions_were_bumped_for_the_news_block():
    from app.jobs.daily_ranking import MESSAGE_VERSION, TEXT_MESSAGE_VERSION

    assert (MESSAGE_VERSION, TEXT_MESSAGE_VERSION) == ("flex-v5", "text-v17")


def test_optional_news_import_failure_is_nonfatal(ranked, monkeypatch, caplog):
    import sys

    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setitem(sys.modules, "app.news.runtime", None)
    assert run_job() == 0
    assert "news_snapshot_failed" in caplog.text
    assert "error_type=ModuleNotFoundError" in caplog.text


def test_a_market_holiday_is_skipped(monkeypatch, caplog):
    monkeypatch.setenv("TARGET_TRADING_DATE", "2026-12-25")  # 行憲紀念日
    with caplog.at_level(logging.INFO, logger="daily_ranking"):
        assert run_job() == 0
    assert "SKIPPED_NON_TRADING_DAY: 2026-12-25" in caplog.text


def test_a_date_beyond_the_holiday_table_is_flagged(monkeypatch, caplog):
    monkeypatch.setenv("TARGET_TRADING_DATE", "2028-01-05")
    with caplog.at_level(logging.WARNING, logger="daily_ranking"):
        run_job()  # the fake clients have no data for that date; only the log matters
    assert "trading_calendar_not_covered target_date=2028-01-05" in caplog.text


@pytest.mark.parametrize("mode", ["push", "broadcast", "invalid"])
def test_dry_run_forces_delivery_off(mode, ranked, monkeypatch, caplog):
    monkeypatch.setenv("REPORT_DRY_RUN", "true")
    monkeypatch.setenv("LINE_DELIVERY_MODE", mode)
    client = Mock()
    repository = Mock()
    outbound = Mock(side_effect=AssertionError("must not build live outbound messages"))
    monkeypatch.setattr("app.jobs.daily_ranking.build_outbound_messages", outbound)
    assert run_job(line_client=client, delivery_repository=repository) == 0
    assert not client.mock_calls
    assert not repository.mock_calls
    outbound.assert_not_called()
    assert "LINE delivery forced off" in caplog.text


def test_monday_report_can_show_sunday_announcement():
    from dataclasses import replace
    from app.jobs.daily_ranking import _build_news_views_safely

    monday = dt.date(2026, 8, 10)
    sunday = dt.date(2026, 8, 9)
    snapshot = event_snapshot()
    result = snapshot.results["1101"]
    notice = result.candidate.notice
    published = dt.datetime(2026, 8, 9, 10, tzinfo=TAIPEI_TZ)
    new_notice = replace(notice, first_published_at=published)
    candidate = replace(result.candidate, notice=new_notice)
    snapshot = replace(
        snapshot,
        report_date=monday,
        results={"1101": replace(result, candidate=candidate)},
    )
    views = _build_news_views_safely(snapshot, ["1101"], monday)
    assert views["1101"].published_date == sunday
    assert views["1101"].data_through == sunday


def test_snapshot_for_wrong_date_is_unavailable(monkeypatch):
    from app.jobs.daily_ranking import _build_news_views_safely
    from app.reports.news_view import NewsFocusStatus

    monkeypatch.setenv("NEWS_FOCUS_DISPLAY", "on")
    views = _build_news_views_safely(
        event_snapshot(), ["1101"], REPORT_DAY + dt.timedelta(days=1)
    )
    assert views["1101"].status is NewsFocusStatus.DATA_UNAVAILABLE
