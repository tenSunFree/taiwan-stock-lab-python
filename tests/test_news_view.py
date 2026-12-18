"""近期焦點: display model, wording, text report, Flex bubble, builder."""

import datetime as dt
import json
from decimal import Decimal

import pytest

from app.domain.scoring import ScoredStock
from app.news.classify import EventType
from app.news.models import TAIPEI_TZ, ContentLevel, RawArticle
from app.news.service import NewsResult, NewsSnapshot, NewsStatus, select_news
from app.reports.flex_builder import build_flex_carousels, build_stock_bubble
from app.reports.news_view import (
    NEWS_NOTE,
    NewsFocusStatus,
    NewsFocusView,
    build_news_views,
    clean_title,
    event_label,
    flex_lines,
    shorten,
    text_lines,
)
from app.reports.report_builder import build_report_stocks
from app.reports.text_renderer import (
    MAX_LINE_TEXT_UTF16_UNITS,
    ReportStockView,
    render_daily_report,
    render_daily_report_messages,
    utf16_length,
)
from tests.test_report_builder import _make_candidate, _make_features, _make_stock

REPORT_DAY = dt.date(2026, 8, 7)
THROUGH = dt.date(2026, 8, 6)


def article(title, stock_id="1101", published=dt.datetime(2026, 8, 6, 10)):
    published = published.replace(tzinfo=TAIPEI_TZ)
    return RawArticle(
        article_id=f"id-{stock_id}-{title}",
        market="TWSE",
        stock_id=stock_id,
        title=title,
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


def snapshot_for(*articles, stock_ids=("1101",)):
    return select_news(
        list(articles),
        stock_ids,
        report_date=REPORT_DAY,
        is_trading_day=lambda d: d.weekday() < 5,
    )


def event_view(title="公告本公司與甲公司簽訂重大契約", label="重大契約"):
    return NewsFocusView(
        NewsFocusStatus.HAS_EVENT,
        THROUGH,
        event_label=label,
        title=title,
        published_date=dt.date(2026, 8, 6),
    )


NO_EVENT = NewsFocusView(NewsFocusStatus.NO_SUITABLE_EVENT, THROUGH)
UNAVAILABLE = NewsFocusView(NewsFocusStatus.DATA_UNAVAILABLE, THROUGH)


def stock(news=None, **overrides) -> ReportStockView:
    values = dict(
        rank=1,
        stock_id="1101",
        stock_name="台泥",
        total_score=80.0,
        data_completeness=0.9,
        top_factor_names=(),
        risk_flags=(),
        close_price=Decimal("50.0"),
        change_percent=9.9,
        news=news,
    )
    values.update(overrides)
    return ReportStockView(**values)


# --- build_news_views ------------------------------------------------------


def test_each_state_becomes_its_own_view():
    snapshot = snapshot_for(
        article("公告本公司與甲公司簽訂重大契約"),
        stock_ids=("1101", "2330"),
    )
    views = build_news_views(snapshot, ["1101", "2330"], data_through=THROUGH)
    assert views["1101"].status is NewsFocusStatus.HAS_EVENT
    assert views["1101"].event_label == "重大契約"
    assert views["1101"].published_date == dt.date(2026, 8, 6)
    assert views["1101"].data_through == THROUGH
    assert views["2330"].status is NewsFocusStatus.NO_SUITABLE_EVENT


def test_no_snapshot_is_unavailable_never_no_news():
    views = build_news_views(None, ["1101"], data_through=THROUGH)
    assert views["1101"].status is NewsFocusStatus.DATA_UNAVAILABLE


def test_a_stock_the_snapshot_does_not_answer_for_is_unavailable():
    snapshot = snapshot_for(stock_ids=("2330",))
    views = build_news_views(snapshot, ["1101"], data_through=THROUGH)
    assert views["1101"].status is NewsFocusStatus.DATA_UNAVAILABLE


def test_a_data_unavailable_result_stays_unavailable():
    snapshot = NewsSnapshot(
        {"1101": NewsResult("1101", NewsStatus.DATA_UNAVAILABLE, None, None)},
        REPORT_DAY,
        dt.datetime(2026, 8, 7, 17, tzinfo=TAIPEI_TZ),
        None,
        "no run",
    )
    views = build_news_views(snapshot, ["1101"], data_through=None)
    assert views["1101"].status is NewsFocusStatus.DATA_UNAVAILABLE
    assert views["1101"].data_through is None


def test_an_inconsistent_has_event_without_candidate_is_unavailable():
    snapshot = NewsSnapshot(
        {"1101": NewsResult("1101", NewsStatus.HAS_EVENT, None, 3)},
        REPORT_DAY,
        dt.datetime(2026, 8, 7, 17, tzinfo=TAIPEI_TZ),
        None,
    )
    views = build_news_views(snapshot, ["1101"], data_through=THROUGH)
    assert views["1101"].status is NewsFocusStatus.DATA_UNAVAILABLE


def test_view_validation():
    with pytest.raises(ValueError):
        NewsFocusView(NewsFocusStatus.HAS_EVENT, THROUGH)
    with pytest.raises(ValueError):
        NewsFocusView(NewsFocusStatus.NO_SUITABLE_EVENT, THROUGH, title="x")


def test_executive_change_label_has_no_underscore():
    assert event_label(EventType.EXECUTIVE_CHANGE) == "高層人事異動"
    assert event_label(EventType.CONTRACT) == "重大契約"


# --- title cleaning --------------------------------------------------------


def test_clean_title_decodes_entities_and_collapses_spaces():
    assert (
        clean_title("代&#12070;公司  隆揚電&#12070;\n公告") == "代子公司 隆揚電子 公告"
    )


def test_shorten():
    assert shorten("短標題", 10) == "短標題"
    out = shorten("一二三四五六七八九十", 5)
    assert out == "一二三四…" and len(out) == 5
    with pytest.raises(ValueError):
        shorten("abc", 1)


# --- wording ---------------------------------------------------------------


def test_text_lines_for_an_event():
    assert text_lines(event_view()) == [
        "📰 近期焦點（公開資訊觀測站，公告範圍至 8/6）",
        "【重大契約】8/6 公告本公司與甲公司簽訂重大契約",
    ]


def test_text_lines_for_no_event_and_unavailable():
    assert text_lines(NO_EVENT) == [
        "📰 近期焦點：近期無符合條件的重大訊息（公告範圍至 8/6）"
    ]
    assert text_lines(UNAVAILABLE) == ["📰 近期焦點：資料暫時無法確認"]


def test_the_date_is_omitted_when_unknown():
    view = NewsFocusView(NewsFocusStatus.NO_SUITABLE_EVENT, None)
    assert text_lines(view) == ["📰 近期焦點：近期無符合條件的重大訊息"]


def test_long_titles_are_shortened_in_text():
    lines = text_lines(event_view(title="很長的標題" * 40))
    assert lines[1].endswith("…") and len(lines[1]) < 100


def test_flex_lines():
    rows = flex_lines(event_view())
    assert [role for role, _ in rows] == ["head", "body", "meta"]
    assert rows[1][1] == "【重大契約】公告本公司與甲公司簽訂重大契約"
    assert rows[2][1] == "8/6 公告｜公開資訊觀測站｜公告範圍至 8/6"
    assert flex_lines(UNAVAILABLE) == [("head", "📰 近期焦點：資料暫時無法確認")]


@pytest.mark.parametrize("view", [event_view(), NO_EVENT, UNAVAILABLE])
def test_the_wording_never_claims_a_cause(view):
    joined = "".join(text_lines(view)) + "".join(t for _, t in flex_lines(view))
    for word in ("因為", "導致", "原因", "利多", "利空", "帶動", "推升"):
        assert word not in joined


# --- text report -----------------------------------------------------------


def test_the_text_report_shows_the_block_and_the_note_once():
    text = render_daily_report(
        trading_date=REPORT_DAY,
        data_updated_at="收盤後",
        candidate_count=1,
        eligible_count=1,
        strategy_version="v",
        ranked_stocks=[stock(event_view())],
    )
    assert "【重大契約】8/6 公告本公司與甲公司簽訂重大契約" in text
    assert text.count(NEWS_NOTE) == 1
    assert text.index("📰") < text.index("⚠️ 主要風險")


def test_no_news_means_no_block_and_no_note():
    text = render_daily_report(
        trading_date=REPORT_DAY,
        data_updated_at="收盤後",
        candidate_count=1,
        eligible_count=1,
        strategy_version="v",
        ranked_stocks=[stock(None)],
    )
    assert "📰" not in text and NEWS_NOTE not in text


def test_a_full_report_with_news_still_fits_line_limits():
    stocks = [
        stock(event_view(title="很長的標題" * 40), rank=i, stock_id=str(1100 + i))
        for i in range(1, 11)
    ]
    messages = render_daily_report_messages(
        trading_date=REPORT_DAY,
        data_updated_at="收盤後",
        candidate_count=10,
        eligible_count=10,
        strategy_version="v",
        ranked_stocks=stocks,
    )
    assert all(utf16_length(m) <= MAX_LINE_TEXT_UTF16_UNITS for m in messages)
    assert sum(m.count("📰") for m in messages) == 10
    assert sum(m.count(NEWS_NOTE) for m in messages) == 1


# --- Flex ------------------------------------------------------------------


def flex_texts(bubble):
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "text":
                found.append(node["text"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(bubble)
    return found


def test_the_flex_bubble_shows_the_news_and_the_note():
    bubble = build_stock_bubble(stock(event_view()), total_shown=1, hero_url=None)
    texts = flex_texts(bubble)
    assert "📰 近期焦點" in texts
    assert "【重大契約】公告本公司與甲公司簽訂重大契約" in texts
    assert NEWS_NOTE in texts
    assert texts.index("📰 近期焦點") < texts.index("⚠️ 追價風險／開板風險")


def test_the_flex_bubble_without_news_is_unchanged():
    texts = flex_texts(build_stock_bubble(stock(None), total_shown=1, hero_url=None))
    assert not any("近期焦點" in t for t in texts) and NEWS_NOTE not in texts


@pytest.mark.parametrize("view", [event_view(), NO_EVENT, UNAVAILABLE, None])
def test_news_is_not_part_of_the_idempotency_fingerprint(view):
    def fingerprint(news):
        return build_flex_carousels([stock(news)], trading_date=REPORT_DAY)[
            0
        ].fingerprint

    assert fingerprint(view) == fingerprint(None)


def test_the_flex_message_stays_valid_json_under_the_size_limit():
    carousel = build_flex_carousels(
        [stock(event_view(title="很長的標題" * 40))], trading_date=REPORT_DAY
    )[0]
    assert len(json.dumps(carousel.contents, ensure_ascii=False).encode()) < 50_000


# --- report builder --------------------------------------------------------


def test_build_report_stocks_attaches_news_by_stock_id():
    scored = [
        ScoredStock(
            stock_id=sid,
            total_score=80.0 - i,
            data_completeness=0.9,
            factor_scores={"liquidity": 90.0},
            risk_flags=(),
        )
        for i, sid in enumerate(["1234", "5678"])
    ]
    kwargs = dict(
        ranked_stocks=scored,
        stock_master={
            "1234": _make_stock("1234", "A"),
            "5678": _make_stock("5678", "B"),
        },
        candidates={
            "1234": _make_candidate(stock_id="1234"),
            "5678": _make_candidate(stock_id="5678"),
        },
        features_by_stock={
            "1234": _make_features("1234"),
            "5678": _make_features("5678"),
        },
    )
    without = build_report_stocks(**kwargs)
    assert all(view.news is None for view in without)

    with_news = build_report_stocks(**kwargs, news_by_stock={"1234": NO_EVENT})
    assert with_news[0].news is NO_EVENT
    assert with_news[1].news is None  # a missing key renders no block
    # Scores, ranks and everything else are untouched by the news input.
    strip = lambda v: (v.rank, v.stock_id, v.total_score, v.factor_scores)
    assert [strip(v) for v in without] == [strip(v) for v in with_news]


def test_ten_stock_flex_carousel_with_long_news_titles():
    from dataclasses import replace

    stocks = [
        replace(
            stock(event_view(title="很長的標題" * 40)),
            stock_id=str(1000 + i),
            rank=i + 1,
        )
        for i in range(10)
    ]
    carousels = build_flex_carousels(stocks, trading_date=REPORT_DAY)
    assert sum(len(c.stock_ids) for c in carousels) == 10
    assert all(
        len(json.dumps(c.contents, ensure_ascii=False).encode()) < 50_000
        for c in carousels
    )
