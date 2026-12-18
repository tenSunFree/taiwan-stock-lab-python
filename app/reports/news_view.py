"""Display model and wording of the "近期焦點" (recent focus) block.

Pure functions, no I/O.  The block is shown under each ranked stock in the
text report and in the Flex bubble.  Rules it must keep:

  * It is information, never an explanation: nothing here says or implies
    that an announcement caused the limit-up.  The wording is "近期焦點",
    followed by the announcement's own title, and a note says so.
  * It has no influence on scoring, ranking or Top N.  It only reads the
    `NewsSnapshot` built elsewhere (app.news.service / app.news.loader).
  * Three states, never silently merged:
      HAS_EVENT          an announcement is shown
      NO_SUITABLE_EVENT  the data is reliable and nothing qualifies
      DATA_UNAVAILABLE   the data cannot be trusted -> "資料暫時無法確認"
    "Nothing qualifies" is never shown when the real answer is "we could
    not check".
  * Only the official announcement's own title (cleaned of markup and
    spacing) is shown, truncated if long; there is no summary and no AI text.
"""

from __future__ import annotations

import datetime as dt
import html
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Iterable

from app.news.classify import EventType
from app.news.models import TAIPEI_TZ
from app.news.service import NewsSnapshot, NewsStatus

NEWS_SOURCE_LABEL = "公開資訊觀測站"
NEWS_NOTE = "近期焦點為公開資訊觀測站近期公告，與今日漲停原因無必然關係。"
UNAVAILABLE_TEXT = "資料暫時無法確認"
NO_EVENT_TEXT = "近期無符合條件的重大訊息"

TEXT_TITLE_MAX_CHARS = 70
FLEX_TITLE_MAX_CHARS = 56

# Labels that read badly as stored (e.g. with an underscore).
_LABEL_OVERRIDES: dict[EventType, str] = {
    EventType.EXECUTIVE_CHANGE: "高層人事異動",
}


class NewsFocusStatus(str, Enum):
    HAS_EVENT = "HAS_EVENT"
    NO_SUITABLE_EVENT = "NO_SUITABLE_EVENT"
    DATA_UNAVAILABLE = "DATA_UNAVAILABLE"


@dataclass(frozen=True)
class NewsFocusView:
    status: NewsFocusStatus
    # Publication-date upper bound, not a guarantee of complete collection.
    # None when unknown (the report then omits the date).
    data_through: dt.date | None = None
    event_label: str | None = None
    title: str | None = None
    published_date: dt.date | None = None

    def __post_init__(self) -> None:
        has_event = self.status is NewsFocusStatus.HAS_EVENT
        if has_event and not (self.event_label and self.title and self.published_date):
            raise ValueError("HAS_EVENT needs event_label, title and published_date")
        if not has_event and (self.event_label or self.title or self.published_date):
            raise ValueError("only HAS_EVENT may carry an announcement")


def clean_title(title: str) -> str:
    """Markup entities decoded, NFKC, whitespace collapsed (display only)."""
    normalized = unicodedata.normalize("NFKC", html.unescape(title))
    return " ".join(normalized.split())


def shorten(text: str, max_chars: int) -> str:
    if max_chars < 2:
        raise ValueError("max_chars must be at least 2")
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def event_label(event_type: EventType) -> str:
    return _LABEL_OVERRIDES.get(event_type, event_type.value)


def _unavailable() -> NewsFocusView:
    return NewsFocusView(NewsFocusStatus.DATA_UNAVAILABLE)


def build_news_views(
    snapshot: NewsSnapshot | None,
    stock_ids: Iterable[str],
    *,
    data_through: dt.date | None,
) -> dict[str, NewsFocusView]:
    """One view per stock.  No snapshot, or a stock the snapshot does not
    answer for, is DATA_UNAVAILABLE: a missing answer is never "no news"."""
    views: dict[str, NewsFocusView] = {}
    for stock_id in stock_ids:
        result = None if snapshot is None else snapshot.results.get(stock_id)
        if (
            result is None
            or result.stock_id != stock_id
            or result.status is NewsStatus.DATA_UNAVAILABLE
        ):
            views[stock_id] = _unavailable()
        elif result.status is NewsStatus.NO_SUITABLE_EVENT:
            views[stock_id] = NewsFocusView(
                NewsFocusStatus.NO_SUITABLE_EVENT, data_through
            )
        elif result.status is not NewsStatus.HAS_EVENT or result.candidate is None:
            views[stock_id] = _unavailable()
        else:
            candidate = result.candidate
            article = candidate.notice.article
            title = clean_title(article.title)
            published_date = candidate.notice.first_published_at.astimezone(
                TAIPEI_TZ
            ).date()
            if (
                not title
                or article.stock_id != stock_id
                or (data_through is not None and published_date > data_through)
            ):
                views[stock_id] = _unavailable()
                continue
            views[stock_id] = NewsFocusView(
                NewsFocusStatus.HAS_EVENT,
                data_through,
                event_label=event_label(candidate.event_type),
                title=title,
                published_date=published_date,
            )
    return views


def _through(view: NewsFocusView) -> str | None:
    if view.data_through is None:
        return None
    return f"公告範圍至 {view.data_through.month}/{view.data_through.day}"


def text_lines(view: NewsFocusView) -> list[str]:
    """Lines for the LINE text report."""
    head = "📰 近期焦點"
    if view.status is NewsFocusStatus.DATA_UNAVAILABLE:
        return [f"{head}：{UNAVAILABLE_TEXT}"]
    if view.status is NewsFocusStatus.NO_SUITABLE_EVENT:
        through = _through(view)
        return [f"{head}：{NO_EVENT_TEXT}" + (f"（{through}）" if through else "")]
    assert view.title and view.published_date and view.event_label
    through = _through(view)
    source = NEWS_SOURCE_LABEL + (f"，{through}" if through else "")
    return [
        f"{head}（{source}）",
        f"【{view.event_label}】{view.published_date.month}/{view.published_date.day} "
        f"{shorten(view.title, TEXT_TITLE_MAX_CHARS)}",
    ]


def flex_lines(view: NewsFocusView) -> list[tuple[str, str]]:
    """(role, text) rows for the Flex bubble; role is 'head', 'body' or 'meta'."""
    if view.status is NewsFocusStatus.DATA_UNAVAILABLE:
        return [("head", f"📰 近期焦點：{UNAVAILABLE_TEXT}")]
    if view.status is NewsFocusStatus.NO_SUITABLE_EVENT:
        through = _through(view)
        text = f"📰 近期焦點：{NO_EVENT_TEXT}"
        return [("head", text + (f"（{through}）" if through else ""))]
    assert view.title and view.published_date and view.event_label
    through = _through(view)
    meta = f"{view.published_date.month}/{view.published_date.day} 公告｜{NEWS_SOURCE_LABEL}"
    if through:
        meta += f"｜{through}"
    return [
        ("head", "📰 近期焦點"),
        (
            "body",
            f"【{view.event_label}】{shorten(view.title, FLEX_TITLE_MAX_CHARS)}",
        ),
        ("meta", meta),
    ]
