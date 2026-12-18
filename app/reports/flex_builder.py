"""
LINE Flex builder — one bubble per stock, bubbles grouped into carousels.

Responsibility boundary (LINE chart spec §26-§35, §40):
    * This module only LAYS OUT values the Domain already decided. It
      never recomputes a signal: 低檔首板 / 漲多過熱 are read from the
      three-state ReportStockView fields and shown as ✅ 是 / ❌ 否 /
      ⚪ 資料不足 (INSUFFICIENT_DATA is never turned into "否").
    * It never renders a chart and never uploads anything. Hero image
      URLs are INPUT (stock_id -> https URL) prepared elsewhere
      (app.reports.chart_images); a stock without an entry simply gets a
      bubble without a hero image.
    * It does not talk to LINE. It returns plain dicts + a fingerprint;
      app.delivery.service sends them.

Bubble layout (per stock):
    hero    4:3 image, aspectMode "fit", URI action -> the HTTPS original
            (only when a valid hero URL exists)
    body    name+code / close｜change / 綜合｜rank / 量比｜5D / 低檔首板 /
            漲多過熱 / 法人籌碼 (10 sessions, + 📊 明細 link) /
            資料完整度 / [K-line note] / risks
    footer  disclaimer (+ the 低檔首板 approximation note)

Idempotency fingerprint:
    DeliveryRepository hashes a string per message to catch "same key,
    different content". For Flex that string is `fingerprint`, built from
    the text rows that carry meaning PLUS each stock's full 10-session
    institutional table (dates and all 30 values). It deliberately EXCLUDES the hero
    URLs and the K-line status note: whether a chart could be drawn or
    uploaded is a property of one particular run (a transient GCS error
    on a rerun must not turn into DeliveryContentConflict for data that
    is otherwise identical). Everything else — stocks, scores, signals,
    wording — is covered, so a real content change without a
    MESSAGE_VERSION bump is still caught.

LINE limits enforced here: <= 12 bubbles per carousel (more stocks are
split into several carousel messages), <= 50 KB per Flex message
(otherwise FlexBuildError -> the caller falls back to the text report),
hero action URI <= 1000 chars and https.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Mapping, Sequence

from app.domain.institutional_detail import (
    CATEGORIES,
    CATEGORY_LABELS,
    InstitutionalDetail10D,
    format_lots,
)
from app.domain.signal_status import SignalStatus
from app.reports.news_view import NEWS_NOTE, NewsFocusView
from app.reports.news_view import flex_lines as news_flex_lines
from app.reports.text_renderer import (
    DISCLAIMER,
    FIRST_BOARD_APPROXIMATION_NOTE,
    ReportStockView,
)

MAX_BUBBLES_PER_CAROUSEL = 12
MAX_FLEX_BYTES = 50_000
MAX_ALT_TEXT_CHARS = 400
MAX_ACTION_URI_CHARS = 1000

NOTE_CHART_UNAVAILABLE = "⚪ K 線圖暫時無法產生"
NOTE_CHART_INSUFFICIENT = "⚪ K 線資料不足"

_STATUS_LABEL: dict[SignalStatus, str] = {
    SignalStatus.TRUE: "✅ 是",
    SignalStatus.FALSE: "❌ 否",
    SignalStatus.INSUFFICIENT_DATA: "⚪ 資料不足",
}

# Compact, bubble-sized labels for the risk line. The long wording stays
# in the text report. HIGH_FIVE_DAY_RETURN is described factually rather
# than as "過熱": 漲多過熱 is a separate Domain decision shown on its own
# line, and the two must not read like competing verdicts.
_RISK_FLAG_LABELS: dict[str, str] = {
    "ATTENTION_STOCK": "注意股",
    "DISPOSITION_STOCK": "處置股",
    "MANAGED_STOCK": "全額交割或變更交易",
    "KY_STOCK": "KY 股",
    "ONE_PRICE_LIMIT_UP": "一字漲停",
    "EXCESSIVE_CONSECUTIVE_LIMIT_UP": "連續漲停偏高",
    "HIGH_FIVE_DAY_RETURN": "近 5 日漲幅偏高",
}
_BASE_RISK_LABELS = ("追價風險", "開板風險")
# risk input -> the short name shown when that status is unconfirmed. Order
# is display order. Only the inputs that are actually missing are named: a
# stock whose 注意/處置 status IS confirmed must not be shown as if it were not
# just because 全額交割 has no data source.
_REGULATORY_INPUT_LABELS: dict[str, str] = {
    "is_attention": "注意",
    "is_disposition": "處置",
    "is_managed": "全額交割",
}

_COLOR_UP = "#D32F2F"  # Taiwan convention: red = up
_COLOR_DOWN = "#2E7D32"
_COLOR_FLAT = "#666666"
_COLOR_TEXT = "#333333"
_COLOR_MUTED = "#888888"
_COLOR_RISK = "#B26A00"
_COLOR_LINK = "#1565C0"

DETAIL_BUTTON_LABEL = "📊 明細"
# A one-day "streak" says nothing; only runs of 2+ sessions are labelled.
MIN_STREAK_LABEL_DAYS = 2


class FlexBuildError(Exception):
    """A valid Flex message cannot be built. The caller falls back to
    the plain-text report."""


@dataclass(frozen=True)
class FlexCarousel:
    alt_text: str
    contents: dict  # the carousel container (type == "carousel")
    fingerprint: str  # idempotency content, see module docstring
    stock_ids: tuple[str, ...]


@dataclass(frozen=True)
class _Row:
    # title | price | normal | risk | inst_title | inst_line | inst_total |
    # inst_meta | inst_missing
    kind: str
    text: str
    color: str | None = None
    # inst_line / inst_total only: (label, value, streak) shown in columns.
    # `text` is the same content joined for the idempotency fingerprint.
    parts: tuple[str, ...] = ()


def status_label(status: SignalStatus) -> str:
    return _STATUS_LABEL[status]


def _format_close(stock: ReportStockView) -> str:
    return "—" if stock.close_price is None else f"{stock.close_price:f}"


def _price_color(change_percent: float | None) -> str:
    if change_percent is None or change_percent == 0:
        return _COLOR_FLAT
    return _COLOR_UP if change_percent > 0 else _COLOR_DOWN


def _risk_labels(stock: ReportStockView) -> list[str]:
    labels = list(_BASE_RISK_LABELS)
    for flag in stock.risk_flags:
        label = _RISK_FLAG_LABELS.get(flag)
        if label and label not in labels:
            labels.append(label)
    return labels


def _institutional_rows(detail: InstitutionalDetail10D | None) -> list[_Row]:
    """法人籌碼 block rows. Every number comes from the ONE detail object the
    明細 image also draws; nothing is recomputed here. None -> an explicit
    資料不足 row (never a zero, never a stale figure)."""
    if detail is None:
        return [_Row("inst_missing", "⚪ 法人籌碼｜資料不足")]

    rows = [_Row("inst_title", "法人籌碼｜近10交易日")]
    for category in CATEGORIES:
        total = detail.category_total(category)
        streak = detail.streak(category)
        streak_text = (
            streak.label if streak and streak.days >= MIN_STREAK_LABEL_DAYS else ""
        )
        value_text = f"{format_lots(total)}張"
        label = CATEGORY_LABELS[category]
        rows.append(
            _Row(
                "inst_line",
                f"{label} {value_text}" + (f"｜{streak_text}" if streak_text else ""),
                _price_color(total),
                (label, value_text, streak_text),
            )
        )
    grand = detail.grand_total
    grand_text = f"{format_lots(grand)}張"
    rows.append(
        _Row(
            "inst_total",
            f"合計 {grand_text}",
            _price_color(grand),
            ("合計", grand_text, ""),
        )
    )
    days = f"合計買超 {detail.total_buy_days} 日／賣超 {detail.total_sell_days} 日"
    if detail.total_flat_days:
        days += f"／持平 {detail.total_flat_days} 日"
    rows.append(_Row("inst_meta", days))
    rows.append(_Row("inst_meta", f"資料截至 {detail.as_of_date:%m/%d}"))
    return rows


def _summary_rows(stock: ReportStockView, *, total_shown: int) -> list[_Row]:
    """Every row that carries meaning, in display order. This list IS the
    fingerprint source, so anything run-specific must not be added here."""
    price_text = _format_close(stock)
    if stock.change_percent is not None:
        price_text += f"｜{stock.change_percent:+.2f}%"

    volume_ratio = (
        "資料不足"
        if stock.volume_ratio_20d is None
        else f"{stock.volume_ratio_20d:.2f}×"
    )
    return_5d = "資料不足" if stock.return_5d is None else f"{stock.return_5d:+.1%}"

    rows = [
        _Row("title", f"{stock.stock_name} {stock.stock_id}"),
        _Row("price", price_text, _price_color(stock.change_percent)),
        _Row("normal", f"綜合 {stock.total_score:.2f}｜{stock.rank}/{total_shown}"),
        _Row("normal", f"量比 {volume_ratio}｜5D {return_5d}"),
        _Row(
            "normal",
            f"低檔首板：{status_label(stock.low_level_first_limit_up_status)}",
        ),
        _Row(
            "normal",
            f"漲多過熱：{status_label(stock.momentum_overheated_status)}",
        ),
        *_institutional_rows(stock.institutional_detail_10d),
        _Row("normal", f"資料完整度：{stock.data_completeness:.0%}"),
    ]
    unconfirmed = [
        label
        for name, label in _REGULATORY_INPUT_LABELS.items()
        if name in stock.risk_missing_inputs
    ]
    if unconfirmed:
        rows.append(_Row("normal", f"⚪ {'／'.join(unconfirmed)}狀態未確認"))
    rows.append(_Row("risk", "⚠️ " + "／".join(_risk_labels(stock))))
    return rows


def _chart_note(stock: ReportStockView) -> str:
    """Why a bubble has no hero image (spec §33/§34)."""
    if stock.chart_data is None:
        return NOTE_CHART_INSUFFICIENT
    return NOTE_CHART_UNAVAILABLE


def _news_components(news: NewsFocusView) -> list[dict]:
    """The 近期焦點 block. Deliberately NOT part of `_summary_rows`: like the
    chart note it can differ between two runs of the same day (e.g. the
    database was unreachable on one), and that must not turn a harmless
    rerun into DeliveryContentConflict. A change of wording is covered by
    the MESSAGE_VERSION bump instead."""
    sizes = {"head": ("sm", _COLOR_TEXT), "body": ("sm", _COLOR_TEXT)}
    components: list[dict] = [{"type": "separator", "margin": "md"}]
    for role, text in news_flex_lines(news):
        size, color = sizes.get(role, ("xxs", _COLOR_MUTED))
        component: dict = {
            "type": "text",
            "text": text,
            "wrap": True,
            "size": size,
            "color": color,
        }
        if role == "head":
            component["weight"] = "bold"
        components.append(component)
    return components


def _valid_hero_url(url: str | None) -> bool:
    return bool(url) and url.startswith("https://") and len(url) <= MAX_ACTION_URI_CHARS


# The 明細 link has exactly the same constraints as the hero action URI.
_valid_detail_url = _valid_hero_url


def _text_component(row: _Row) -> dict:
    component: dict = {
        "type": "text",
        "text": row.text,
        "wrap": True,
        "color": row.color or _COLOR_TEXT,
    }
    if row.kind == "title":
        component.update(size="lg", weight="bold")
    elif row.kind == "price":
        component.update(size="xl", weight="bold")
    elif row.kind == "risk":
        component.update(size="sm", color=_COLOR_RISK)
    else:
        component.update(size="sm")
    return component


def _institutional_component(row: _Row, *, detail_url: str | None) -> dict:
    """Layout for one 法人籌碼 row. `detail_url` only matters for the title
    row: valid -> a tappable 📊 明細 on the right (URI action to the hosted
    image); None / invalid -> the title alone, rest of the block unchanged."""
    if row.kind == "inst_title":
        header: list[dict] = [
            {
                "type": "text",
                "text": row.text,
                "size": "sm",
                "weight": "bold",
                "color": _COLOR_TEXT,
                "flex": 1,
                "gravity": "center",
            }
        ]
        if _valid_detail_url(detail_url):
            header.append(
                {
                    "type": "box",
                    "layout": "vertical",
                    "flex": 0,
                    "paddingAll": "xs",
                    "action": {"type": "uri", "label": "明細", "uri": detail_url},
                    "contents": [
                        {
                            "type": "text",
                            "text": DETAIL_BUTTON_LABEL,
                            "size": "sm",
                            "weight": "bold",
                            "color": _COLOR_LINK,
                            "align": "end",
                        }
                    ],
                }
            )
        return {
            "type": "box",
            "layout": "horizontal",
            "margin": "md",
            "contents": header,
        }

    if row.kind in ("inst_line", "inst_total"):
        label, value, streak = row.parts
        bold = row.kind == "inst_total"
        columns = [
            {
                "type": "text",
                "text": label,
                "size": "sm",
                "flex": 2,
                "color": _COLOR_TEXT,
                **({"weight": "bold"} if bold else {}),
            },
            {
                "type": "text",
                "text": value,
                "size": "sm",
                "flex": 5,
                "align": "end",
                "weight": "bold",
                "color": row.color or _COLOR_TEXT,
            },
            {
                "type": "text",
                "text": streak or " ",
                "size": "xs",
                "flex": 3,
                "align": "end",
                "gravity": "center",
                "color": _COLOR_MUTED,
            },
        ]
        return {"type": "box", "layout": "horizontal", "contents": columns}

    if row.kind == "inst_meta":
        return {
            "type": "text",
            "text": row.text,
            "wrap": True,
            "size": "xs",
            "color": _COLOR_MUTED,
        }

    # inst_missing
    return {
        "type": "text",
        "text": row.text,
        "wrap": True,
        "size": "sm",
        "color": _COLOR_MUTED,
        "margin": "md",
    }


def build_stock_bubble(
    stock: ReportStockView,
    *,
    total_shown: int,
    hero_url: str | None,
    detail_url: str | None = None,
) -> dict:
    """One bubble. `hero_url` None / invalid -> no hero + a K-line note.
    `detail_url` None / invalid -> the 法人籌碼 block has no 📊 明細 button."""
    rows = _summary_rows(stock, total_shown=total_shown)

    contents: list[dict] = []
    has_hero = _valid_hero_url(hero_url)
    for row in rows:
        if row.kind.startswith("inst_"):
            if row.kind == "inst_total":
                contents.append({"type": "separator", "margin": "sm"})
            contents.append(_institutional_component(row, detail_url=detail_url))
            continue
        if row.kind == "risk":
            if not has_hero:
                contents.append(
                    {
                        "type": "text",
                        "text": _chart_note(stock),
                        "wrap": True,
                        "size": "sm",
                        "color": _COLOR_MUTED,
                    }
                )
            if stock.news is not None:
                contents.extend(_news_components(stock.news))
            contents.append({"type": "separator", "margin": "md"})
        contents.append(_text_component(row))

    footer_notes = [FIRST_BOARD_APPROXIMATION_NOTE]
    if stock.news is not None:
        footer_notes.append(NEWS_NOTE)
    footer_notes.append(DISCLAIMER)

    bubble: dict = {
        "type": "bubble",
        "size": "mega",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": contents,
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "spacing": "xs",
            "contents": [
                {
                    "type": "text",
                    "text": note,
                    "wrap": True,
                    "size": "xxs",
                    "color": _COLOR_MUTED,
                }
                for note in footer_notes
            ],
        },
    }
    if has_hero:
        bubble["hero"] = {
            "type": "image",
            "url": hero_url,
            "size": "full",
            "aspectRatio": "4:3",
            "aspectMode": "fit",
            "backgroundColor": "#FFFFFF",
            "action": {"type": "uri", "uri": hero_url},
        }
    return bubble


def build_alt_text(trading_date: dt.date, count: int) -> str:
    return f"每日漲停股量化觀察 {trading_date:%m/%d}｜{count} 檔"


def _institutional_fingerprint(detail: InstitutionalDetail10D | None) -> list | None:
    """The full 10 x 3 table behind the 明細 image, not just the summary.

    The summary rows (totals, streaks, buy/sell day counts) can stay equal
    while individual days differ — e.g. FinMind revises two days in
    opposite directions. The image would change, so the fingerprint must
    too. The hosted URL is still excluded (see module docstring)."""
    if detail is None:
        return None
    return [
        [day.trading_date.isoformat(), day.foreign, day.trust, day.dealer]
        for day in detail.days
    ]


def _fingerprint(
    *, alt_text: str, stocks: Sequence[ReportStockView], total_shown: int
) -> str:
    document = {
        "shape": "flex-carousel",
        "alt": alt_text,
        "bubbles": [
            {
                "id": stock.stock_id,
                "institutional_detail": _institutional_fingerprint(
                    stock.institutional_detail_10d
                ),
                "rows": [
                    [row.kind, row.text]
                    for row in _summary_rows(stock, total_shown=total_shown)
                ],
            }
            for stock in stocks
        ],
        "footer": [FIRST_BOARD_APPROXIMATION_NOTE, DISCLAIMER],
    }
    return json.dumps(
        document, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def build_flex_carousels(
    stocks: Sequence[ReportStockView],
    *,
    trading_date: dt.date,
    hero_urls: Mapping[str, str] | None = None,
    detail_urls: Mapping[str, str] | None = None,
) -> list[FlexCarousel]:
    """Carousel message(s) for today's stocks, in rank order.

    More than MAX_BUBBLES_PER_CAROUSEL stocks are split into several
    carousels (each is its own LINE message / delivery part). Raises
    FlexBuildError when nothing can be built or a message is over LINE's
    size limit; a missing/invalid hero URL is NOT an error.
    """
    if not stocks:
        raise FlexBuildError("no stocks to build a carousel from")
    hero_urls = hero_urls or {}
    detail_urls = detail_urls or {}
    total_shown = len(stocks)

    carousels: list[FlexCarousel] = []
    for start in range(0, total_shown, MAX_BUBBLES_PER_CAROUSEL):
        chunk = stocks[start : start + MAX_BUBBLES_PER_CAROUSEL]
        alt_text = build_alt_text(trading_date, len(chunk))
        if len(alt_text) > MAX_ALT_TEXT_CHARS:
            raise FlexBuildError("altText is over LINE's 400 character limit")
        contents = {
            "type": "carousel",
            "contents": [
                build_stock_bubble(
                    stock,
                    total_shown=total_shown,
                    hero_url=hero_urls.get(stock.stock_id),
                    detail_url=detail_urls.get(stock.stock_id),
                )
                for stock in chunk
            ],
        }
        size = len(json.dumps(contents, ensure_ascii=False).encode("utf-8"))
        if size > MAX_FLEX_BYTES:
            raise FlexBuildError(
                f"Flex message is {size} bytes, over LINE's {MAX_FLEX_BYTES} byte limit"
            )
        carousels.append(
            FlexCarousel(
                alt_text=alt_text,
                contents=contents,
                fingerprint=_fingerprint(
                    alt_text=alt_text, stocks=chunk, total_shown=total_shown
                ),
                stock_ids=tuple(stock.stock_id for stock in chunk),
            )
        )
    return carousels
