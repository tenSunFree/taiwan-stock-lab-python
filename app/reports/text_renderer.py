"""
Fixed-template report rendering (Traditional Chinese).

Phase 4 does not use an LLM — the report is produced entirely from
rule-based templates. This renderer must also stay in place after an
LLM summarizer is added in a later phase, as the fallback for when the
LLM output fails schema/content validation (see Roadmap).

Output must never use promotional or advisory language ("必買",
"明牌", "保證獲利", "最佳買點" etc.) and must always include the
research disclaimer verbatim.

As of text-v12 (explainable signals), the "訊號" block no longer just
prints a bare word per factor — it delegates to
app.reports.signal_explainer, which turns each factor's raw
StockFeatures input + its already-computed 0-100 score into fixed,
template-based, verifiable reasons. This module owns the emoji/
level-word decisions for liquidity/volume_price/momentum/risk_quality
(_signal_emoji / _signal_word / _momentum_signal_word below);
institutional/fundamental instead delegate that decision to
app.domain.absolute_signal (see the Absolute Signal / Relative Score
separation note below) — signal_explainer never decides the color or
the word for any factor, only explains WHY a score/raw value landed
where it did.

As part of the Absolute Signal / Relative Score separation rollout,
institutional/fundamental's 🟢/🟡/🔴/⚪ is decided by
app.domain.absolute_signal from the factor's RAW value (the 5-day
institutional net-buy ratio / latest-month revenue YoY), never from
the candidate-pool percentile also carried in factor_scores — a
percentile of 100 among today's candidates does not mean the
underlying number is good in absolute terms (see that module's own
docstring for the motivating bug). The percentile is still shown, just
as its own separate "候選池相對分數" line via
_render_relative_score_lines, degrading to a bare rank display when
the candidate pool is too small for a percentile to be a meaningful
statement (see MIN_SAMPLE_SIZE_FOR_WARNED_PERCENTILE below). This
applies ONLY to institutional/fundamental — liquidity/volume_price/
risk_quality keep their pre-existing "🟢/🟡/🔴 IS the pool-relative
percentile" behavior unchanged, and momentum keeps its pre-existing
absolute-rule behavior unchanged (see _momentum_signal_word).

Also as of text-v12, the header/footer sections of the daily report
are split out into their own render functions
(_render_report_header_lines / _render_report_footer_lines) and a
message-packing layer (_pack_report_messages /
render_daily_report_messages) is added. This is because a
fully-populated Top N report — with every factor now carrying
explanatory reasons — can genuinely exceed LINE's single-message
5000-UTF16-unit limit, which used to be a rare edge case and is now an
expected outcome. render_daily_report() (single string) is kept as-is
for backward-compatible callers (dry-run diffing, existing tests) and
still raises ValueError if the whole thing doesn't fit in one message;
render_daily_report_messages() is the one live delivery should use, as
it splits into as many messages as needed instead of raising.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from app.domain.absolute_signal import (
    AbsoluteSignal,
    fundamental_absolute_signal,
    institutional_absolute_signal,
)
from app.domain.chart_data import StockChartData
from app.domain.eps_growth_builder import combine_fundamental_growth_signal
from app.domain.institutional_detail import InstitutionalDetail10D
from app.domain.institutional_flow_builder import InstitutionalDataCutoff
from app.domain.momentum_signal import (
    WEAK_MOMENTUM_SCORE_THRESHOLD,
    build_momentum_overheated_status,
)
from app.domain.signal_status import SignalStatus
from app.domain.technical_signal_builder import LowFirstLimitUpSignal
from app.reports import signal_explainer as se
from app.reports.news_view import (
    NEWS_NOTE,
    NewsFocusView,
    text_lines as news_text_lines,
)

DISCLAIMER = (
    "本清單依公開市場資料及固定量化規則產生，"
    "僅供研究與資料整理，不構成買進、賣出或持有建議。"
)

# LINE text messages are limited to 5000 characters, counted in
# UTF-16 code units (not Python's len(), which counts Unicode code
# points and would undercount characters outside the Basic
# Multilingual Plane). See:
# https://developers.line.biz/en/docs/partner-docs/development-guidelines/
MAX_LINE_TEXT_UTF16_UNITS = 5000

# --- text-v14 (visual hierarchy) ----------------------------------------
#
# LINE text messages don't render Markdown (no real bold/headers), so
# visual separation has to come from literal characters — but a line
# in front of EVERY sub-block just turns into a ladder of identical
# marks with no signal about which boundary actually matters more.
# Instead this uses a deliberate 3-tier hierarchy:
#
#   STOCK_DIVIDER   — the biggest boundary: between the header and the
#       first stock, between one stock and the next, and between the
#       last stock and the closing disclaimer footer. Never used
#       anywhere else.
#   SECTION_DIVIDER — marks the three boundaries that are genuinely
#       more significant than a plain blank line within a single
#       stock: "🚦 訊號" (the six-factor block, by far the longest),
#       "🛡️ 監管狀態" (the entry point into the regulatory/reference
#       cluster — 監管狀態／法人籌碼／技術面／基本面 are grouped
#       together under this one divider rather than each getting its
#       own), and "⚠️ 主要風險" (the closing risk list). Every other
#       sub-block boundary WITHIN that cluster (法人籌碼／技術面／
#       基本面) and before 漲停結構 is just a blank line — those are
#       short, single-purpose blocks that don't need their own divider
#       to stay readable.
#   "" (blank line) — the default separator everywhere else.
#
# Both divider strings are pure display sugar — no data, never affect
# scoring or the emoji/word decisions elsewhere in this module. They
# ARE counted toward the existing MAX_LINE_TEXT_UTF16_UNITS budget the
# same as any other line, but each is only ~10 UTF-16 units, so the
# impact on the 5000-unit budget is negligible in practice — what
# actually consumes the budget is the per-factor explanation text (the
# long 模型說明 footer was removed in text-v15).
#
# Width: 6 characters. Originally 10, shortened after a real
# regression (see CHANGELOG/PR notes) — a fully-populated 5-stock
# report (each carrying 3 divider lines: 1 STOCK_DIVIDER + 2
# SECTION_DIVIDER) tipped a few units past MAX_LINE_TEXT_UTF16_UNITS
# purely from divider decoration, breaking
# render_daily_report()'s single-message contract for callers (e.g.
# dry-run diffing, existing tests) that don't expect the visual-only
# addition of dividers to change whether a report fits. 6 characters
# is still unambiguous as a divider on a phone screen and buys back
# ~60+ units across a 5-stock report — comfortably enough margin for
# this to not recur from divider width alone as reports grow.
STOCK_DIVIDER = "━━━━━━"
SECTION_DIVIDER = "──────"


def utf16_length(text: str) -> int:
    """Length of `text` as LINE counts it: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


# Display names for factor scores, used when rendering the report.
# Still imported by report_builder.py to build top_factor_names —
# kept even though the current template no longer renders a
# standalone "主要得分來源" section, so that call site doesn't need
# to change as part of this rollout.
FACTOR_DISPLAY_NAMES: dict[str, str] = {
    "liquidity": "流動性",
    "volume_price": "量價",
    "momentum": "動能",
    "institutional": "籌碼",
    "fundamental": "基本面",
    "risk_quality": "風險品質",
}

# Order the six factors appear in the "訊號" block. Deliberately
# includes risk_quality — its factor_scores entry is already a
# normalized 0-100 value (or None when risk_missing_inputs is
# non-empty), so it renders through the exact same emoji/word logic
# as every other factor; no separate special-casing needed here.
_SIGNAL_FACTOR_ORDER: tuple[tuple[str, str], ...] = (
    ("liquidity", "流動性"),
    ("volume_price", "量價"),
    ("momentum", "動能"),
    ("institutional", "籌碼"),
    ("fundamental", "基本面"),
    ("risk_quality", "風險品質"),
)

# Why a given (non-risk_quality) factor is missing, keyed by the raw
# factor name (see app.domain.scoring.FACTOR_WEIGHTS). risk_quality is
# deliberately NOT in this dict — its reason is computed dynamically
# from risk_missing_inputs by _risk_quality_missing_reason() below,
# since "why risk_quality is missing" can be any combination of four
# different underlying inputs, not a single fixed sentence.
MISSING_FACTOR_REASON: dict[str, str] = {
    "liquidity": "流動性（成交量/成交金額資料缺失）",
    "volume_price": "量價結構（歷史量價資料不足）",
    "momentum": "動能（近期報酬率資料不足）",
    "institutional": "法人籌碼（法人買賣超資料缺失）",
    "fundamental": "基本面（月營收資料缺失）",
}

# Display labels for RiskAssessment's missing_inputs entries (see
# app.domain.risk_policy.RiskAssessment.missing_inputs) — these are
# the FOUR underlying tri-state inputs RiskPolicy needs, distinct from
# the six scoring factors above. is_attention/is_disposition being
# regulatory-source-fetch failures is why this can appear even though
# TWSE/TPEx attention & disposition are wired in (see
# app.jobs.daily_ranking's Step 1d) — a source failure this run still
# leaves that specific input Unknown for this run.
_RISK_MISSING_INPUT_DISPLAY: dict[str, str] = {
    "is_attention": "注意股狀態",
    "is_disposition": "處置股狀態",
    "is_managed": "全額交割／變更交易方法狀態",
    "consecutive_limit_up_days": "連續漲停天數",
}


def _risk_quality_missing_reason(missing_inputs: tuple[str, ...]) -> str:
    """
    Builds the "風險品質" gap sentence FROM THE ACTUAL missing inputs
    for this stock, rather than a single hardcoded sentence — the
    bug this replaces: a static string that said "注意／處置狀態尚未
    串接官方資料源" even after attention/disposition were wired in,
    because it never looked at which inputs were actually still
    missing. See RiskAssessment.missing_inputs / RiskPolicy.assess()
    for where this tuple originates.
    """
    if not missing_inputs:
        return "風險品質（資料不足，暫無法評分）"
    labels = [_RISK_MISSING_INPUT_DISPLAY.get(name, name) for name in missing_inputs]
    return f"風險品質（{'、'.join(labels)}尚未確認，暫無法完整評分）"


@dataclass(frozen=True)
class ReportStockView:
    """Minimal data needed to render a report entry. Kept separate
    from ScoredStock so the report layer never depends directly on the
    scoring module's internal structure."""

    rank: int
    stock_id: str
    stock_name: str
    total_score: float
    data_completeness: float
    top_factor_names: tuple[str, ...]  # kept for callers/tests; not rendered directly
    risk_flags: tuple[str, ...]
    close_price: Decimal | None = None
    change_percent: float | None = None  # vs. reference (previous close) price
    missing_factor_names: tuple[str, ...] = field(default_factory=tuple)
    is_one_price_limit_up: bool = False

    # Official regulatory risk detail (see app.domain.models.
    # RegulatoryRiskStatus) — deliberately just the SHORT fields here,
    # not disposition_measure's full legal-text paragraph. A real
    # disposition_measure can run several hundred characters (verified
    # against real TWSE/TPEx fixtures), and this view can hold many
    # stocks in one LINE message capped at
    # text_renderer.MAX_LINE_TEXT_UTF16_UNITS — reproducing the full
    # legal text per flagged stock risks blowing that budget on a day
    # with several disposition stocks. attention_reason and
    # disposition_reason are the SHORT trigger-condition fields
    # (observed ~20-40 characters in real fixtures), safe to include
    # directly; the reader is pointed to the official announcement for
    # the full text instead of it being reproduced here.
    attention_reason: str | None = None
    disposition_start_date: dt.date | None = None
    disposition_end_date: dt.date | None = None
    disposition_reason: str | None = None

    # Every factor's own 0-100 normalized score (or None when that
    # factor couldn't be scored) — same dict ScoredStock.factor_scores
    # carries. Drives the "訊號" block; deliberately the FULL dict, not
    # just the top 1-2 names, so volume_price and risk_quality (which
    # may not be "top factors") are still visible.
    factor_scores: dict[str, float | None] = field(default_factory=dict)

    # From StockFeatures — used for the "漲停結構" block's volume-ratio
    # line. None means "not computed" (e.g. insufficient trailing
    # history), rendered as an explicit "資料不足", never silently
    # omitted (see _render_limit_up_structure_lines).
    volume_ratio_20d: float | None = None

    # --- text-v12: raw factor inputs, consumed by
    # app.reports.signal_explainer to explain factor_scores above.
    # See that module's docstring for the exact factor <-> raw-field
    # mapping (e.g. "liquidity" is scored on turnover ALONE, never on
    # turnover/average_turnover_20d — that ratio is supplemental-only).
    turnover: float | None = None
    average_turnover_20d: float | None = None
    return_5d: float | None = None
    return_20d: float | None = None
    institutional_net_buy_ratio_5d: float | None = None
    revenue_yoy: float | None = None
    risk_quality_raw: float | None = None

    # From StockFeatures — DISPLAY-ONLY signal for the "法人籌碼"
    # block: whether cumulative institutional net-buy shares over the
    # trailing 3 sessions is strictly positive (see
    # app.domain.institutional_flow_builder.build_institutional_net_buy_positive).
    # Tri-state: True/False are confirmed answers, None means
    # insufficient data — always rendered explicitly (never silently
    # omitted), matching this module's convention for every other
    # optional signal. Independent of the "institutional" scoring
    # factor already carried via factor_scores above (a different
    # window and a different calculation — see that module's
    # docstring for why the two must not be conflated).
    institutional_net_buy_3d_positive: bool | None = None

    # From StockFeatures — ANOTHER DISPLAY-ONLY signal, for the
    # "技術面" block: whether today's close is both near the low end
    # of its own trailing 20-session trading range AND just crossed
    # above its own 5-session moving average today (see
    # app.domain.technical_signal_builder.build_low_with_rising_signal
    # for the exact thresholds and crossover definition). Tri-state,
    # same rendering convention as institutional_net_buy_3d_positive
    # above. Independent of the "momentum" scoring factor already
    # carried via factor_scores (a completely different calculation —
    # a price-range/moving-average check, not a return-based one).
    technical_low_with_rising_signal: bool | None = None

    # From StockFeatures — SIBLING of technical_low_with_rising_signal
    # above, for the SAME "技術面" block: whether today's close is (a)
    # the legal limit-up price, (b) near the low end of its own
    # trailing 20-session trading range, AND (c) NOT a continuation of
    # a limit-up that already happened on the immediately preceding
    # trading session (see
    # app.domain.technical_signal_builder.build_low_first_limit_up_signal).
    # Carried through as the FULL LowFirstLimitUpSignal, not just its
    # `.matched` bool — this module currently only renders `.matched`
    # (the rendered "低檔首板：是／否／資料不足" line is unchanged from
    # before this became a structured type), but keeping the full
    # breakdown on this view model means a future report change (or a
    # debugging session) doesn't need to thread new fields through
    # report_builder.py again. (c) relies on a PROVISIONAL, single-day
    # approximation (see
    # app.domain.technical_signal_builder.estimate_previous_session_limit_up's
    # own docstring), so the rendered footer explicitly calls that
    # caveat out rather than presenting it as an official
    # determination. Independent of technical_low_with_rising_signal
    # itself — a stock can be True on one and False/None on the other
    # (e.g. a stock that's low + first-board but has NOT yet crossed
    # its own MA5). None means this was never computed at all this run
    # (see StockFeatures.technical_low_first_limit_up_signal's own
    # docstring for exactly when).
    technical_low_first_limit_up_signal: LowFirstLimitUpSignal | None = None

    # From StockFeatures — ANOTHER DISPLAY-ONLY signal, for the
    # "基本面" block: whether monthly revenue YoY growth has been
    # sustained over the trailing 3 STRICTLY CONSECUTIVE calendar
    # months ending at the latest known-available month (latest month
    # >= 10% AND at least 2 of those 3 consecutive months >= 10%) —
    # see
    # app.domain.monthly_revenue_builder.build_revenue_growth_sustained_signal
    # for the exact rule. NOT "whichever 3 months happen to have
    # data": a gap month inside the window is never bridged by an
    # older month — it makes this field None ("資料不足" in the
    # rendered report), the same tri-state rendering convention as
    # institutional_net_buy_3d_positive/technical_low_with_rising_signal
    # above. Independent of the "fundamental" scoring factor already
    # carried via factor_scores (that factor is built from a single
    # newest-month revenue_yoy value; this signal looks at a
    # strictly-consecutive 3-month window instead). REVENUE ONLY — see
    # eps_growth_sustained below for its EPS sibling, and
    # _render_fundamental_growth_lines for where the two are combined
    # into the report's single "基本面" determination.
    fundamental_growth_sustained: bool | None = None

    # From StockFeatures — SIBLING of fundamental_growth_sustained
    # above: whether quarterly EPS YoY growth has been sustained over
    # its own trailing window (see
    # app.domain.eps_growth_builder.build_eps_growth_sustained_signal),
    # sourced from TWSE/TPEx's financial-statement pipeline rather
    # than FinMind's monthly revenue. Same tri-state rendering
    # convention as every other optional signal above. Kept as its OWN
    # field rather than pre-combined with fundamental_growth_sustained
    # — the ORIGINAL spec these two fields jointly answer is "營收或
    # EPS YoY >= 10%，且具持續性" (revenue OR EPS), computed at render
    # time by _render_fundamental_growth_lines via
    # app.domain.eps_growth_builder.combine_fundamental_growth_signal's
    # tri-state OR, so a reader can still see which component (revenue,
    # EPS, or both) actually drove the combined result rather than that
    # distinction being erased the moment either one becomes True.
    eps_growth_sustained: bool | None = None

    # RiskAssessment.missing_inputs, carried all the way through
    # StockFeatures -> ScoredStock -> here. This is what lets the
    # renderer distinguish "officially confirmed clean" (False, not in
    # this tuple) from "genuinely unknown" (the underlying input is
    # None, present in this tuple) for is_attention/is_disposition/
    # is_managed — and is also what _risk_quality_missing_reason uses
    # to build an accurate sentence instead of a stale hardcoded one.
    risk_missing_inputs: tuple[str, ...] = field(default_factory=tuple)

    # --- Absolute Signal / Relative Score separation ---------------
    #
    # See app.domain.absolute_signal's module docstring for the full
    # rationale. institutional_data_cutoff carries
    # app.domain.institutional_flow_builder.InstitutionalDataCutoff
    # through so every institutional-derived line (the "訊號" block's
    # "institutional" factor, AND the separate "法人籌碼" tri-state
    # block) can state an explicit T-1 cutoff instead of leaving a
    # reader to guess whether a figure already includes target_date's
    # own activity. None means no trading-day history exists to anchor
    # a cutoff against at all (distinct from "cutoff resolved but T-1
    # flow itself missing" — see InstitutionalDataCutoff.is_current).
    #
    # Consumed by _render_signal_lines: when this cutoff resolves as
    # stale (is_current is False), the institutional factor's Absolute
    # Signal/Relative Score are both forced to show as unavailable
    # for this render, regardless of whatever
    # institutional_net_buy_ratio_5d itself holds — see that
    # function's own comments for why.
    institutional_data_cutoff: InstitutionalDataCutoff | None = None

    # From StockFeatures.institutional_detail_10d: the one object the Flex
    # 法人籌碼 summary, the 📊 明細 image's chart and its table all read.
    # DISPLAY-ONLY; None -> the card says "法人籌碼｜資料不足".
    institutional_detail_10d: InstitutionalDetail10D | None = None

    # relative_sample_size[factor] / relative_rank[factor]: carried
    # straight through from ScoredStock (see that dataclass's own
    # docstring) for the small-sample Relative Score degrade rule
    # (see MIN_SAMPLE_SIZE_FOR_WARNED_PERCENTILE /
    # _render_relative_score_lines). Only meaningful for keys in
    # app.domain.scoring.RELATIVE_SCORE_FACTORS — "momentum" is never a
    # key in either dict, since it is scored by an absolute rule, not a
    # pool percentile (see that constant's own docstring). Both default
    # to {} so existing callers/tests that don't set them keep working
    # unchanged (treated the same as a normal-sized pool — see
    # _render_relative_score_lines).
    relative_sample_size: dict[str, int] = field(default_factory=dict)
    relative_rank: dict[str, int | None] = field(default_factory=dict)

    # --- K-line chart / Flex card (single report model for all renderers) ---
    #
    # The Text renderer, the Chart renderer and the Flex builder all read
    # THESE fields; none of them may re-derive a signal. Every judgement
    # is a three-state SignalStatus decided exactly once in the Domain
    # (INSUFFICIENT_DATA must never be rendered as "否"). They are
    # populated by app.reports.report_builder.build_report_stocks; the
    # defaults below mean "not computed" for callers/tests that build a
    # ReportStockView by hand.
    #
    # chart_data: drawable series + the T-20..T-1 High/Low range (see
    # app.domain.chart_data). None -> render a card without a hero image.
    chart_data: StockChartData | None = None
    # Today closed at the legal limit-up price (CandidateBuilder's own
    # determination, never re-derived from change_percent).
    limit_up_status: SignalStatus = SignalStatus.INSUFFICIENT_DATA
    # Stock sat in the low zone BEFORE today's limit-up: Close[T-1] within
    # the T-20..T-1 High/Low range (app.domain.price_structure).
    low_level_status: SignalStatus = SignalStatus.INSUFFICIENT_DATA
    # 低檔首板 overall result (same value the text report's 低檔首板 line
    # shows, as a SignalStatus).
    low_level_first_limit_up_status: SignalStatus = SignalStatus.INSUFFICIENT_DATA
    # 漲多過熱 (app.domain.momentum_signal).
    momentum_overheated_status: SignalStatus = SignalStatus.INSUFFICIENT_DATA

    # --- text-v17 / flex-v5: 近期焦點 (recent official announcement) ---
    # Display only. Never read by scoring, ranking or Top N, and never an
    # explanation of the limit-up (see app.reports.news_view). None means
    # "no news block at all" (news display switched off); a NewsFocusView
    # always says one of its three states.
    news: NewsFocusView | None = None


def top_factors(
    factor_scores: dict[str, float | None], limit: int = 2
) -> tuple[str, ...]:
    """Pick the N highest-scoring factor names (display form). Not
    used by the current per-stock template (superseded by the "訊號"
    block, which shows every factor), but kept as a standalone utility
    since report_builder.py still calls it to populate
    ReportStockView.top_factor_names."""
    available = [
        (name, value) for name, value in factor_scores.items() if value is not None
    ]
    available.sort(key=lambda item: item[1], reverse=True)
    return tuple(FACTOR_DISPLAY_NAMES.get(name, name) for name, _ in available[:limit])


# --- 訊號 (factor signal lights) ---------------------------------------------


def _signal_emoji(score: float | None) -> str:
    """0-100 的因子分數轉成燈號。None（尚未評分）用 ⚪，不用紅燈——
    紅燈代表「已知表現差」，None 代表「不知道」，兩者語意不同，不該
    混在一起顯示成同一個顏色。"""
    if score is None:
        return "⚪"
    if score >= 70:
        return "🟢"
    if score >= 40:
        return "🟡"
    return "🔴"


# _signal_word 的「普通／強」分界值。_momentum_signal_word 的過熱覆寫
# 只在分數落在這個分界值以下（即會被標成「偏弱」的區間）時才生效，
# 所以兩處共用同一個常數，避免未來各自改動、產生分界不一致的 bug。
_WEAK_SIGNAL_THRESHOLD = (
    WEAK_MOMENTUM_SCORE_THRESHOLD  # single source: app.domain.momentum_signal
)


def _signal_word(score: float | None) -> str:
    if score is None:
        return "資料不足"
    if score >= 70:
        return "強"
    if score >= _WEAK_SIGNAL_THRESHOLD:
        return "普通"
    return "偏弱"


def _momentum_signal_word(score: float | None, risk_flags: tuple[str, ...]) -> str:
    """
    Momentum is intentionally non-monotonic (see
    app.domain.normalization.bounded_momentum_score's own docstring:
    3%-15% cumulative 5-day return is the ideal/full-score band, and
    the score is deliberately penalized above that — an already
    extended rally is chase-in risk, not automatically a stronger
    signal). A LOW momentum score can therefore mean either
    (1) recent price momentum is genuinely weak, or (2) the stock has
    already rallied too much and is being penalized for overheating —
    these are very different situations for a reader to act on, and
    the generic "偏弱" wording collapses them into one misleading label.

    HIGH_FIVE_DAY_RETURN (RiskPolicy's own excessive-5-day-return flag,
    threshold configurable via RiskPolicyConfig.excessive_return_5d) is
    reused here purely as a REPORT-LEVEL display hint to distinguish
    case (2) from case (1) — it is not introduced as a new scoring
    factor, and does not change rule-v1.2.0's FACTOR_WEIGHTS or
    bounded_momentum_score in any way. The two signals are correlated
    but not identical (their thresholds don't line up exactly), so
    this is a display-only proxy, not a formal redefinition of what
    "momentum" measures.

    IMPORTANT — the override only fires when the score itself is
    already in the "偏弱" range (score < _WEAK_SIGNAL_THRESHOLD).
    RiskPolicyConfig.excessive_return_5d is independently configurable
    from bounded_momentum_score's own thresholds, so HIGH_FIVE_DAY_RETURN
    can in principle be raised on a stock whose momentum score is still
    40+ ("普通") or even 70+ ("強") — e.g. if excessive_return_5d is
    tuned lower than the return level that actually tanks the score.
    In that case the momentum reading is genuinely fine and must keep
    showing its real "普通"/"強" word; blindly overwriting a decent or
    strong score with "漲多過熱" would itself be a misleading label,
    which is the exact failure mode this function exists to avoid.
    """
    if score is None:
        return "資料不足"
    # The rule itself lives in the Domain (app.domain.momentum_signal) so
    # the chart and Flex layers share it; this function only maps the
    # result to report wording.
    if (
        build_momentum_overheated_status(momentum_score=score, risk_flags=risk_flags)
        is SignalStatus.TRUE
    ):
        return "漲多過熱"
    return _signal_word(score)


def _render_factor_block(
    *,
    key: str,
    label: str,
    score: float | None,
    risk_flags: tuple[str, ...],
    explanation: se.FactorExplanation,
    absolute: AbsoluteSignal | None = None,
    sample_size: int | None = None,
    rank: int | None = None,
    cutoff_line: str | None = None,
) -> list[str]:
    """
    One factor's full block: emoji + level word (+ pool-relative
    score / absolute-rule qualifier, or a separate Relative Score
    section — see below), then its verifiable reasons/confirmed/
    missing/supplemental lines, then a data-status line (omitted when
    data_status == "完整"), then an optional cutoff_line.

    `absolute`, when given (institutional/fundamental only — see
    app.domain.absolute_signal's module docstring), decides the
    emoji/word from the factor's ABSOLUTE financial meaning instead of
    _signal_emoji/_signal_word/_momentum_signal_word, and the
    candidate-pool percentile (still real, still feeds total_score
    unchanged) is rendered as its OWN "候選池相對..." line via
    _render_relative_score_lines instead of an inline
    "｜NN/100（候選池相對）" suffix on the header. For every other
    factor (absolute=None) this function's behavior is exactly what it
    was before this rollout.
    """
    if absolute is not None:
        emoji, word = absolute.emoji, absolute.word
    else:
        emoji = _signal_emoji(score)
        word = (
            _momentum_signal_word(score, risk_flags)
            if key == "momentum"
            else _signal_word(score)
        )
    header = f"{emoji} {label}：{word}"
    if absolute is None and score is not None:
        qualifier = "絕對規則" if key == "momentum" else "候選池相對"
        header += f"｜{score:.0f}/100（{qualifier}）"

    lines = [header]
    if explanation.reasons:
        lines.extend(f"• {reason}" for reason in explanation.reasons)
    if explanation.confirmed:
        lines.append("已確認：")
        lines.extend(f"• {item}" for item in explanation.confirmed)
    if explanation.missing:
        lines.append("缺失：")
        lines.extend(f"• {item}" for item in explanation.missing)
    if explanation.supplemental:
        lines.append("補充：")
        lines.extend(f"• {item}" for item in explanation.supplemental)
    if explanation.data_status != "完整":
        lines.append(f"資料狀態：{explanation.data_status}")

    if cutoff_line is not None:
        lines.append(cutoff_line)

    if absolute is not None and score is not None:
        lines.extend(
            _render_relative_score_lines(
                score=score, sample_size=sample_size, rank=rank
            )
        )

    return lines


# --- Relative Score display (Absolute Signal / Relative Score separation) ---
#
# Small-sample degrade thresholds. n here is
# ScoredStock.relative_sample_size[factor] (see that field's own
# docstring): how many candidates in TODAY's pool had a non-missing
# raw value for this factor — NOT len(ranked_stocks)/ranking_limit.
# These specific numbers are not invented in this module — they come
# from the original requirements doc's "小樣本 Relative Score 降級"
# section:
#   n >= 10        -> show the percentile normally
#   5 <= n < 10     -> show the percentile, with a small-sample caveat
#   n < 5           -> show a plain rank instead of a percentile
MIN_SAMPLE_SIZE_FOR_NORMAL_PERCENTILE = 10
MIN_SAMPLE_SIZE_FOR_WARNED_PERCENTILE = 5


def _render_relative_score_lines(
    *, score: float, sample_size: int | None, rank: int | None
) -> list[str]:
    """
    Renders the candidate-pool Relative Score as its OWN line(s),
    separate from the Absolute Signal header — see
    app.domain.absolute_signal's module docstring for why the two must
    never be collapsed into one number. This function ONLY decides
    Relative Score display; it never touches the Absolute Signal
    emoji/word.

    sample_size is None whenever the caller wasn't able to supply it
    (e.g. an older ScoredStock/test fixture built before this
    rollout's relative_sample_size field existed) — treated the same
    as a normal-sized pool (n >= 10) rather than triggering a spurious
    small-sample warning purely from missing metadata.
    """
    if sample_size is not None and sample_size < MIN_SAMPLE_SIZE_FOR_WARNED_PERCENTILE:
        if rank is not None:
            return [f"候選池相對：第 {rank} / {sample_size}（樣本偏少）"]
        # score is not None implies this stock's own raw value existed,
        # which implies rank should also be set — this branch is a
        # defensive fallback only, not an expected path.
        return [f"候選池相對分數：{score:.0f}/100（樣本偏少）"]

    if sample_size is not None and sample_size < MIN_SAMPLE_SIZE_FOR_NORMAL_PERCENTILE:
        return [
            f"候選池相對分數：{score:.0f}/100（樣本 {sample_size}）",
            "⚠ 樣本偏少，相對結果僅供參考",
        ]

    if sample_size is not None:
        return [f"候選池相對分數：{score:.0f}/100（樣本 {sample_size}）"]

    return [f"候選池相對分數：{score:.0f}/100"]


def _render_institutional_cutoff_line(cutoff: InstitutionalDataCutoff | None) -> str:
    """
    Renders the explicit T-1 data-cutoff disclosure required for the
    institutional factor (see InstitutionalDataCutoff's own docstring).
    Three distinct wordings so they can never be mistaken for one
    another:

        1. cutoff unresolved (no trading-day history, or this
           ReportStockView was built before this rollout's
           institutional_data_cutoff field was wired in) -> "資料不足"
        2. T-1 confirmed present -> concrete date + "T-1"
        3. T-1 confirmed missing -> explicit "資料尚未確認", NEVER a
           date that could be mistaken for a confirmed T-1
    """
    if cutoff is None or cutoff.expected_as_of_date is None:
        return "法人資料截止：資料不足"
    if cutoff.is_current:
        return f"法人資料截止：T-1（{cutoff.confirmed_as_of_date:%Y/%m/%d}）"
    return f"法人資料截止：T-1（{cutoff.expected_as_of_date:%Y/%m/%d}）資料尚未確認"


def _render_signal_lines(stock: ReportStockView) -> list[str]:
    """
    Builds the "訊號" block: one _render_factor_block per factor, each
    fed by its own app.reports.signal_explainer.explain_* function —
    see that module's docstring for exactly which raw field feeds
    which factor (the mapping matters; e.g. "fundamental" is scored on
    revenue_yoy alone, never on fundamental_growth_sustained/
    eps_growth_sustained, which stay in their own separate "基本面"
    block below via _render_fundamental_growth_lines).
    """
    scores = stock.factor_scores
    risk_flags = stock.risk_flags

    explanations: dict[str, se.FactorExplanation] = {
        "liquidity": se.explain_liquidity(
            turnover=stock.turnover,
            average_turnover_20d=stock.average_turnover_20d,
            score=scores.get("liquidity"),
        ),
        "volume_price": se.explain_volume_price(
            volume_ratio_20d=stock.volume_ratio_20d,
            score=scores.get("volume_price"),
        ),
        "momentum": se.explain_momentum(
            return_5d=stock.return_5d,
            return_20d=stock.return_20d,
            score=scores.get("momentum"),
            risk_flags=risk_flags,
        ),
        "institutional": se.explain_institutional(
            institutional_net_buy_ratio_5d=stock.institutional_net_buy_ratio_5d,
            score=scores.get("institutional"),
        ),
        "fundamental": se.explain_fundamental(
            revenue_yoy=stock.revenue_yoy,
            score=scores.get("fundamental"),
        ),
        "risk_quality": se.explain_risk_quality(
            risk_quality_raw=stock.risk_quality_raw,
            score=scores.get("risk_quality"),
            risk_flags=risk_flags,
            risk_missing_inputs=stock.risk_missing_inputs,
        ),
    }

    # --- Absolute Signal / Relative Score separation ----------------
    #
    # institutional/fundamental delegate their emoji/word decision to
    # app.domain.absolute_signal, using the RAW value rather than the
    # candidate-pool percentile in `scores` (see that module's
    # docstring). Every other factor keeps absolute=None, which makes
    # _render_factor_block fall back to its pre-existing
    # _signal_emoji/_signal_word/_momentum_signal_word behavior
    # unchanged.
    institutional_cutoff = stock.institutional_data_cutoff
    # Defensive invariant: if the cutoff explicitly says T-1 flow data
    # is stale/unconfirmed, the institutional Absolute Signal — and
    # everything else about this factor for this render — must show
    # ⚪ 資料不足, regardless of whatever institutional_net_buy_ratio_5d
    # happens to hold (a fixture, an older caller, or a future bug
    # could otherwise leave a stale/mismatched value in place). cutoff
    # being None (an older ReportStockView built before this rollout's
    # institutional_data_cutoff field existed) does NOT trigger this
    # override — see the InstitutionalDataCutoff import's own
    # docstring for why "resolved as stale" and "never resolved at
    # all" are deliberately different states here.
    institutional_is_stale = (
        institutional_cutoff is not None and not institutional_cutoff.is_current
    )
    if institutional_is_stale:
        explanations["institutional"] = se.FactorExplanation(data_status="資料不足")

    absolutes: dict[str, AbsoluteSignal | None] = {
        "institutional": institutional_absolute_signal(
            None if institutional_is_stale else stock.institutional_net_buy_ratio_5d
        ),
        "fundamental": fundamental_absolute_signal(stock.revenue_yoy),
    }
    # Relative Score must never be shown alongside a stale-forced ⚪ —
    # the whole institutional factor is being treated as unavailable
    # for this render, not merely re-labeled.
    display_scores = dict(scores)
    if institutional_is_stale:
        display_scores["institutional"] = None

    lines = ["🚦 訊號"]
    for key, label in _SIGNAL_FACTOR_ORDER:
        lines.extend(
            _render_factor_block(
                key=key,
                label=label,
                score=display_scores.get(key),
                risk_flags=risk_flags,
                explanation=explanations[key],
                absolute=absolutes.get(key),
                sample_size=stock.relative_sample_size.get(key),
                rank=stock.relative_rank.get(key),
                cutoff_line=(
                    _render_institutional_cutoff_line(institutional_cutoff)
                    if key == "institutional"
                    else None
                ),
            )
        )
        lines.append("")  # 因子間空一行，避免整段黏在一起
    return lines[:-1]  # 去掉最後多的空行


# --- 監管狀態 (tri-state regulatory status) -----------------------------------


def _is_risk_input_missing(stock: ReportStockView, name: str) -> bool:
    return name in stock.risk_missing_inputs


def _attention_status_line(stock: ReportStockView) -> str:
    """
    Labeled "今日公布注意" (announced TODAY), not "注意股：正常" —
    attention is a per-day announcement (see
    twse_regulatory_mapper.build_twse_attention_statuses's own
    docstring: matched by EXACT announcement date, not an active
    range), so the correct question this line answers is "was this
    stock announced as an attention security today," not "is this
    stock currently an attention stock" — the latter isn't even a
    well-defined question for a per-day announcement. This wording
    also prevents readers from misreading "今日公布注意：否" alongside
    an active "🚨 目前處置：是" as a contradiction — the two lines
    deliberately answer different-shaped questions (today's
    announcement vs. an active period), so they can disagree without
    either being wrong.
    """
    if "ATTENTION_STOCK" in stock.risk_flags:
        if stock.attention_reason:
            return f"⚠️ 今日公布注意：是（{stock.attention_reason}）"
        return "⚠️ 今日公布注意：是"
    if _is_risk_input_missing(stock, "is_attention"):
        return "⚪ 今日公布注意：待確認"
    return "✅ 今日公布注意：否"


def _disposition_status_lines(stock: ReportStockView) -> list[str]:
    """
    Labeled "目前處置" (currently active), not "處置股：處置中" —
    disposition is evaluated against an ACTIVE PERIOD (see
    build_twse_disposition_statuses's own docstring: start <=
    target_date <= end), a genuinely different time semantics from
    attention's per-day announcement above. The concrete trading
    measures (matching mechanism, credit-trading restrictions,
    advance-deposit requirements) are deliberately NOT rendered here,
    even though disposition_measure carries the full official text —
    those measures vary by announcement round and by the exchange's
    own rule revisions (e.g. TWSE's disposition-measure overhaul
    effective 2026-08-10), so hardcoding any specific measure text
    risks describing rules that no longer apply to this particular
    announcement. Pointing the reader to the official announcement is
    safer than a plausible-looking but potentially wrong summary.
    """
    if "DISPOSITION_STOCK" in stock.risk_flags:
        lines = ["🚨 目前處置：是"]
        if stock.disposition_start_date and stock.disposition_end_date:
            lines.append(
                "　處置期間："
                f"{stock.disposition_start_date:%Y/%m/%d}～"
                f"{stock.disposition_end_date:%Y/%m/%d}"
            )
        if stock.disposition_reason:
            lines.append(f"　處置原因：{stock.disposition_reason}")
        lines.append("　處置措施：請依交易所該次公告為準")
        return lines
    if _is_risk_input_missing(stock, "is_disposition"):
        return ["⚪ 目前處置：待確認"]
    return ["✅ 目前處置：否"]


def _managed_status_line(stock: ReportStockView) -> str:
    if "MANAGED_STOCK" in stock.risk_flags:
        return "🚨 全額交割／變更交易方法：是"
    if _is_risk_input_missing(stock, "is_managed"):
        return "⚪ 全額交割／變更交易方法：待確認"
    return "✅ 全額交割／變更交易方法：否"


def _render_regulatory_status_lines(stock: ReportStockView) -> list[str]:
    lines = ["🛡️ 監管狀態", _attention_status_line(stock)]
    lines.extend(_disposition_status_lines(stock))
    lines.append(_managed_status_line(stock))
    return lines


# --- 法人籌碼 (institutional net-buy, display-only tri-state) ------------------
#
# This is intentionally NOT the same thing as the "institutional"
# entry in factor_scores/訊號 above: that is a 0-100 normalized score
# built from a 5-session net-buy/volume ratio, used in the weighted
# total score. This block instead answers a much narrower, literal
# question — "did institutions net-buy in aggregate over the last 3
# sessions" — as a plain yes/no/unknown fact, independent of scoring.
# See app.domain.institutional_flow_builder.build_institutional_net_buy_positive
# for the calculation and its no-look-ahead / strict-window rules.


def _render_institutional_flow_lines(stock: ReportStockView) -> list[str]:
    """
    法人籌碼 tri-state 區塊 —— 顯示近 3 個交易日累積買超是否 > 0。

    institutional_net_buy_3d_positive 跟「訊號」區塊裡籌碼因子用的
    institutional_net_buy_ratio_5d 是同一組 flow_points/volume_by_date
    算出來的，所以理論上兩者的 T-1 資料狀態應該一致。但這裡刻意不假設
    這件事永遠成立——比照 _render_signal_lines 對籌碼因子做的
    T-1 stale 防護，這個區塊也必須獨立檢查 cutoff：只要 cutoff 明確
    表示 T-1 尚未確認，就強制顯示「資料不足」，不能信任
    institutional_net_buy_3d_positive 本身碰巧仍有值（例如未來某次
    計算邏輯調整、或測試 fixture 手動塞入不一致的資料）。
    """
    cutoff = stock.institutional_data_cutoff
    is_stale = cutoff is not None and not cutoff.is_current

    value = None if is_stale else stock.institutional_net_buy_3d_positive
    if value is None:
        line = "⚪ 近 3 個交易日累積買超 > 0：資料不足"
    elif value:
        line = "✅ 近 3 個交易日累積買超 > 0：是"
    else:
        line = "❌ 近 3 個交易日累積買超 > 0：否"
    return ["法人籌碼", line, _render_institutional_cutoff_line(cutoff)]


# --- 技術面 (low-position + early-rally / low-position-first-board, ------------
#     display-only tri-states) --------------------------------------------------
#
# This is intentionally NOT the same thing as the "momentum" entry in
# factor_scores/訊號 above: that is a 0-100 normalized score built from
# 5-day/20-day cumulative RETURNS, used in the weighted total score.
# This block instead answers two much narrower, literal questions,
# each as its own plain yes/no/unknown fact, independent of scoring
# and independent of EACH OTHER (per this module's own design
# decision — see app.domain.technical_signal_builder's module
# docstring for why a second signal type carries its own line rather
# than being silently OR'd into the first):
#
#   低檔且具起漲訊號 — "is today's close both near the bottom of its
#       own recent trading range AND has it just crossed above its own
#       5-day moving average today" (see
#       app.domain.technical_signal_builder.build_low_with_rising_signal).
#
#   低檔首板 — "is today's close (a) the legal limit-up price, (b)
#       near the bottom of that same trading range, AND (c) NOT a
#       continuation of a limit-up that already happened on the
#       immediately preceding trading session" (see
#       app.domain.technical_signal_builder.build_low_first_limit_up_signal).
#       (c) relies on a PROVISIONAL, single-day approximation — see
#       estimate_previous_session_limit_up's own docstring — so the
#       footer explicitly calls this out as an approximation, never
#       presented as an official historical determination.


def _render_technical_signal_lines(stock: ReportStockView) -> list[str]:
    lines = ["技術面"]

    rising = stock.technical_low_with_rising_signal
    if rising is None:
        lines.append("⚪ 低檔且具起漲訊號：資料不足")
    elif rising:
        lines.append("✅ 低檔且具起漲訊號：是")
    else:
        lines.append("❌ 低檔且具起漲訊號：否")

    # technical_low_first_limit_up_signal is a full LowFirstLimitUpSignal
    # (see that dataclass's own docstring), not a bare bool | None —
    # this block only ever renders `.matched`, the exact same tri-state
    # bool it used to receive directly, so the rendered text below is
    # byte-for-byte unchanged from before that type became structured.
    first_board = stock.technical_low_first_limit_up_signal
    first_board_matched = first_board.matched if first_board is not None else None
    if first_board_matched is None:
        lines.append("⚪ 低檔首板：資料不足")
    elif first_board_matched:
        lines.append("✅ 低檔首板：是")
    else:
        lines.append("❌ 低檔首板：否")

    return lines


# --- 基本面 (revenue-or-EPS-growth-sustained, display-only tri-state) --------
#
# This is intentionally NOT the same thing as the "fundamental" entry
# in factor_scores/訊號 above: that is a 0-100 normalized score built
# from the SINGLE newest month's revenue_yoy, used in the weighted
# total score. This block instead answers the ORIGINAL spec's literal
# question — "has revenue OR EPS YoY growth of >= 10% been sustained
# over each figure's own trailing window" (see
# app.domain.monthly_revenue_builder.build_revenue_growth_sustained_signal
# and app.domain.eps_growth_builder.build_eps_growth_sustained_signal
# for the two exact, independent rules) — as a plain yes/no/unknown
# fact, independent of scoring.
#
# The combined determination is computed HERE, at render time, via
# app.domain.eps_growth_builder.combine_fundamental_growth_signal's
# tri-state OR — never pre-combined upstream in StockFeatures or
# ReportStockView (see both of those fields' own docstrings for why:
# collapsing revenue/EPS into one stored value the moment either
# becomes True would erase which component actually drove the result).
# The two components are still shown as their own sub-lines below the
# combined headline so a reader can see exactly that.


def _render_fundamental_growth_lines(stock: ReportStockView) -> list[str]:
    combined = combine_fundamental_growth_signal(
        revenue=stock.fundamental_growth_sustained, eps=stock.eps_growth_sustained
    )

    def _sub_line(label: str, value: bool | None) -> str:
        if value is None:
            return f"　{label}：資料不足"
        return f"　{label}：{'是' if value else '否'}"

    if combined is None:
        headline = "⚪ 營收或 EPS YoY ≥ 10%，且具持續性：資料不足"
    elif combined:
        headline = "✅ 營收或 EPS YoY ≥ 10%，且具持續性：是"
    else:
        headline = "❌ 營收或 EPS YoY ≥ 10%，且具持續性：否"

    return [
        "基本面",
        headline,
        _sub_line("營收 YoY ≥ 10%，且具持續性", stock.fundamental_growth_sustained),
        _sub_line("EPS YoY ≥ 10%，且具持續性", stock.eps_growth_sustained),
    ]


# --- 漲停結構 (Phase A subset — no intraday data yet) --------------------------


def _render_limit_up_structure_lines(stock: ReportStockView) -> list[str]:
    lines = ["漲停結構"]
    lines.append("・一字漲停" if stock.is_one_price_limit_up else "・非一字漲停")
    if stock.volume_ratio_20d is not None:
        lines.append(f"・成交量 {stock.volume_ratio_20d:.1f}×20 日均量")
    else:
        lines.append("・20 日量比：資料不足")
    return lines


# --- 主要風險 ------------------------------------------------------------------

# Regulatory flags (ATTENTION_STOCK/DISPOSITION_STOCK/MANAGED_STOCK)
# are deliberately NOT in this dict — they're already covered in full
# detail by the 監管狀態 block above; listing them again here would be
# redundant.
_PRIMARY_RISK_FLAG_LABELS: dict[str, str] = {
    "ONE_PRICE_LIMIT_UP": "一字漲停，流動性與成交機會風險",
    "EXCESSIVE_CONSECUTIVE_LIMIT_UP": "連續漲停天數偏高",
    "HIGH_FIVE_DAY_RETURN": "短線過熱",
    "KY_STOCK": "KY 股制度與資訊揭露差異風險",
}


def _render_primary_risk_lines(stock: ReportStockView) -> list[str]:
    # Base risks every limit-up stock carries, always shown first —
    # flag-driven risks are ADDITIONAL to these, never a replacement
    # for them (a stock with HIGH_FIVE_DAY_RETURN still also carries
    # ordinary next-day chase-in / opening risk).
    labels = ["隔日追價風險", "開板風險"]
    for flag in stock.risk_flags:
        label = _PRIMARY_RISK_FLAG_LABELS.get(flag)
        if label and label not in labels:
            labels.append(label)
    return ["⚠️ 主要風險", *(f"・{label}" for label in labels)]


# --- 資料缺口 -------------------------------------------------------------------


def _render_data_gap_line(stock: ReportStockView) -> str | None:
    gaps: list[str] = []
    for factor_name in stock.missing_factor_names:
        if factor_name == "risk_quality":
            continue  # handled separately below, using risk_missing_inputs
        reason = MISSING_FACTOR_REASON.get(factor_name)
        if reason:
            gaps.append(reason)
    if "risk_quality" in stock.missing_factor_names:
        gaps.append(_risk_quality_missing_reason(stock.risk_missing_inputs))
    if not gaps:
        return None
    return "資料缺口：" + "、".join(gaps)


# --- Per-stock block ------------------------------------------------------------


def _render_stock_block(stock: ReportStockView, *, total_shown: int) -> list[str]:
    # STOCK_DIVIDER marks "a new stock starts here" — the only major
    # divider inside this function. There is deliberately no matching
    # one at the end of the block: the caller (render_daily_report /
    # render_daily_report_messages) already separates stocks with a
    # blank line, and the NEXT stock's own leading STOCK_DIVIDER (or
    # the footer's) provides the closing edge — avoiding two heavy
    # dividers stacked back-to-back.
    lines = [
        STOCK_DIVIDER,
        f"{stock.rank}. {stock.stock_name}（{stock.stock_id}）",
    ]

    if stock.close_price is not None:
        lines.append(f"收盤價：{stock.close_price} 元")
    if stock.change_percent is not None:
        lines.append(f"漲幅：{stock.change_percent:+.2f}%")

    lines.append(f"綜合分數：{stock.total_score:.2f}")
    # Denominator is the number of stocks ACTUALLY appearing in today's
    # report (len(ranked_stocks) at the call site), not the configured
    # ranking_limit ("Top N" display cap) — those are two different
    # numbers. If fewer stocks cleared the completeness gate than
    # ranking_limit allows for, today's list is shorter than the cap,
    # and the rank line must reflect the list the reader is actually
    # looking at (e.g. "1 / 5" when only 5 stocks qualified), not the
    # unrelated configured maximum (e.g. "1 / 10"), which would read as
    # a contradiction next to a 5-stock list.
    lines.append(f"今日排名：{stock.rank} / {total_shown}")
    lines.append(f"資料完整度：{stock.data_completeness:.0%}")

    gap_line = _render_data_gap_line(stock)
    if gap_line is not None:
        lines.append(gap_line)

    # 3-tier spacing (see STOCK_DIVIDER/SECTION_DIVIDER's own module-
    # level comment): SECTION_DIVIDER marks the three boundaries that
    # are genuinely more significant than a plain blank line —
    # "🚦 訊號" (the six-factor block), "🛡️ 監管狀態" (the entry point
    # into the regulatory/reference cluster: 監管狀態／法人籌碼／
    # 技術面／基本面 are grouped together under this one divider rather
    # than each getting its own), and "⚠️ 主要風險" (the closing risk
    # list). Everything else — including the boundaries BETWEEN
    # 監管狀態／法人籌碼／技術面／基本面 within that cluster, and the
    # boundary before 漲停結構 — stays a blank line; a divider in front
    # of every single sub-block would turn the report into a ladder of
    # identical lines instead of highlighting the parts that actually
    # deserve extra emphasis.
    lines.append("")
    lines.extend(_render_limit_up_structure_lines(stock))

    lines.append("")
    lines.append(SECTION_DIVIDER)
    lines.extend(_render_signal_lines(stock))

    lines.append("")
    lines.append(SECTION_DIVIDER)
    lines.extend(_render_regulatory_status_lines(stock))

    lines.append("")
    lines.extend(_render_institutional_flow_lines(stock))

    lines.append("")
    lines.extend(_render_technical_signal_lines(stock))

    lines.append("")
    lines.extend(_render_fundamental_growth_lines(stock))

    if stock.news is not None:
        lines.append("")
        lines.extend(news_text_lines(stock.news))

    lines.append("")
    lines.append(SECTION_DIVIDER)
    lines.extend(_render_primary_risk_lines(stock))

    # Trailing blank line so this stock's last line never butts
    # directly against the next stock's STOCK_DIVIDER (or the
    # footer's) with no breathing room.
    lines.append("")

    return lines


# --- Report header / footer ------------------------------------------------
#
# Split out of render_daily_report() (text-v12) so both
# render_daily_report() (single-string) and
# render_daily_report_messages() (multi-message) render the exact same
# header/footer text from one source, instead of two copies that could
# drift apart.


def _render_report_header_lines(
    *,
    trading_date: dt.date,
    data_updated_at: str,
    candidate_count: int,
    eligible_count: int,
    strategy_version: str,
    ranking_limit: int,
) -> list[str]:
    return [
        f"【每日漲停股量化觀察｜{trading_date:%Y/%m/%d}】",
        "",
        "📌 功能進度",
        f"✅ 顯示 Top {ranking_limit}",
        "✅ 估值：0 < P/E ≤ 20",
        "✅ 注意／處置有價證券官方風控",
        "✅ 六大因子訊號燈號 ＋ 監管狀態明細（含注意／處置／全額交割 True／False／未知）",
        "✅ 注意／處置時間語意區分（今日公告 vs 目前生效）＋ 動能過熱識別",
        "✅ 法人籌碼：近 3 個交易日累積買超 > 0",
        "✅ 技術面：低檔且具起漲訊號",
        "✅ 基本面：營收或 EPS YoY ≥ 10%，且具持續性",
        "✅ 六大因子可解釋訊號（燈號＋判定依據＋缺失說明）",
        "✅ 評分模型：絕對訊號與候選池相對分數分離",
        "✅ 技術面：低檔首板",
        "✅ 日K線圖",
        "⬜ 產業題材：電子業且具 AI 相關性",
        "",
        "📊 資料概況",
        f"資料更新：{data_updated_at}",
        f"進入候選池：{candidate_count} 檔",
        f"通過資料完整度門檻：{eligible_count} 檔",
        f"展示範圍：綜合分數 Top {ranking_limit}",
        f"策略版本：{strategy_version}",
    ]


# text-v15: the long "ℹ️ 模型說明" (model explanation) block is no longer
# rendered in the LINE report — the full methodology is documented in
# README.md. Two lines are deliberately KEPT, because they are
# disclosures rather than explanations:
#
#   - FIRST_BOARD_APPROXIMATION_NOTE: "低檔首板" relies on a PROVISIONAL
#     previous-session limit-up estimate (see
#     app.domain.technical_signal_builder.estimate_previous_session_limit_up);
#     without this line a reader could mistake it for official
#     limit-up data.
#   - DISCLAIMER: required verbatim in every report (see README's
#     Disclaimer section); never remove it from any report variant.
FIRST_BOARD_APPROXIMATION_NOTE = (
    "註：「低檔首板」之前一交易日未漲停為近似判定，非官方漲停資料。"
)


def _render_report_footer_lines(*, show_news_note: bool = False) -> list[str]:
    lines = [STOCK_DIVIDER, FIRST_BOARD_APPROXIMATION_NOTE]
    if show_news_note:
        lines.append(NEWS_NOTE)
    lines.append(DISCLAIMER)
    return lines


def render_daily_report(
    *,
    trading_date: dt.date,
    data_updated_at: str,
    candidate_count: int,
    eligible_count: int,
    strategy_version: str,
    ranked_stocks: list[ReportStockView],
    ranking_limit: int = 10,
) -> str:
    """
    candidate_count: how many stocks entered CandidateBuilder's pool
        (already filtered by minimum_turnover and capped at
        maximum_candidates — NOT a raw "every limit-up common stock
        in the whole market today" count).
    eligible_count: how many of those cleared the RiskPolicy hard
        exclusions and the scoring completeness gate
        (data_completeness >= minimum_data_completeness), i.e. how
        many were actually eligible to be considered for the ranking.
    ranking_limit: how many stocks select_top_n() was asked to return
        AT MOST — used for the "顯示 Top N" checklist line and the
        "展示範圍：綜合分數 Top N" line, both of which describe the
        CONFIGURED display cap, not how many stocks actually made the
        list today.

        Deliberately NOT used as the denominator in each stock's
        "今日排名：N / ?" line — that denominator is len(ranked_stocks)
        instead, i.e. how many stocks are ACTUALLY in today's report.
        The two numbers legitimately differ whenever fewer stocks
        clear the completeness gate than ranking_limit allows for
        (e.g. only 5 stocks qualified today even though ranking_limit
        is 10): showing "1 / 10" next to a 5-stock list would read as
        a contradiction, since there is no stock ranked 6th through
        10th anywhere in the report to justify that denominator.

    Renders the entire report as ONE string and raises ValueError if it
    doesn't fit in a single LINE message. Kept for backward-compatible
    single-string callers (dry-run diffing, existing tests). For live
    delivery, prefer render_daily_report_messages() instead — it splits
    into as many messages as needed rather than raising, which is now
    the expected outcome once every factor carries explanatory reasons
    (see this module's own docstring).
    """
    lines = _render_report_header_lines(
        trading_date=trading_date,
        data_updated_at=data_updated_at,
        candidate_count=candidate_count,
        eligible_count=eligible_count,
        strategy_version=strategy_version,
        ranking_limit=ranking_limit,
    )
    lines.append("")

    total_shown = len(ranked_stocks)
    for stock in ranked_stocks:
        lines.extend(_render_stock_block(stock, total_shown=total_shown))

    lines.extend(
        _render_report_footer_lines(
            show_news_note=any(s.news is not None for s in ranked_stocks)
        )
    )

    result = "\n".join(lines)

    if utf16_length(result) > MAX_LINE_TEXT_UTF16_UNITS:
        raise ValueError(
            f"Rendered report exceeds LINE's {MAX_LINE_TEXT_UTF16_UNITS}-UTF16-unit "
            f"text message limit ({utf16_length(result)} units). Consider trimming "
            f"the number of reasons/risk flags per stock, or splitting into multiple "
            f"messages via render_daily_report_messages()."
        )
    return result


# --- Multi-message packing (text-v12) ---------------------------------------


def _join_sections(sections: list[str]) -> str:
    return "\n\n".join(section for section in sections if section)


def _assert_line_message_size(message: str, *, context: str) -> None:
    length = utf16_length(message)
    if length > MAX_LINE_TEXT_UTF16_UNITS:
        raise ValueError(
            f"{context} exceeds LINE's {MAX_LINE_TEXT_UTF16_UNITS}-UTF16-unit "
            f"limit on its own ({length} units) — cannot be split further "
            "without cutting content mid-section; trim its reasons/risk flags."
        )


def _pack_report_messages(
    *, header_lines: list[str], stock_blocks: list[str], footer_lines: list[str]
) -> list[str]:
    """
    Packs header + stock blocks + footer into as few LINE messages as
    possible, each within MAX_LINE_TEXT_UTF16_UNITS. A stock block is
    NEVER split across two messages — it moves to the next message in
    full, so a reader never sees a half-rendered stock. header and
    footer are each validated standalone first (a header/footer that
    alone exceeds the limit is a template bug, not something packing
    can fix).
    """
    header = "\n".join(header_lines)
    footer = "\n".join(footer_lines)
    _assert_line_message_size(header, context="Report header")
    _assert_line_message_size(footer, context="Report footer")
    for index, block in enumerate(stock_blocks, start=1):
        _assert_line_message_size(block, context=f"Stock block #{index}")

    messages: list[str] = []
    current_sections: list[str] = [header]

    for block in stock_blocks:
        candidate = _join_sections([*current_sections, block])
        if utf16_length(candidate) <= MAX_LINE_TEXT_UTF16_UNITS:
            current_sections.append(block)
            continue
        messages.append(_join_sections(current_sections))
        current_sections = [block]

    candidate_with_footer = _join_sections([*current_sections, footer])
    if utf16_length(candidate_with_footer) <= MAX_LINE_TEXT_UTF16_UNITS:
        current_sections.append(footer)
    else:
        messages.append(_join_sections(current_sections))
        current_sections = [footer]

    messages.append(_join_sections(current_sections))

    for index, message in enumerate(messages, start=1):
        _assert_line_message_size(message, context=f"Report message #{index}")

    return messages


def render_daily_report_messages(
    *,
    trading_date: dt.date,
    data_updated_at: str,
    candidate_count: int,
    eligible_count: int,
    strategy_version: str,
    ranked_stocks: list[ReportStockView],
    ranking_limit: int = 10,
) -> list[str]:
    """
    Same content as render_daily_report(), but split across as many
    LINE text messages as needed so every message stays within
    MAX_LINE_TEXT_UTF16_UNITS. Prefer this over render_daily_report()
    for live delivery — render_daily_report() is kept for
    backward-compatible single-string callers (dry-run diffing,
    existing tests) but will raise once a day's Top N genuinely no
    longer fits in one message, which is now an expected, not
    exceptional, outcome of the explainable-signals rollout.
    """
    header_lines = _render_report_header_lines(
        trading_date=trading_date,
        data_updated_at=data_updated_at,
        candidate_count=candidate_count,
        eligible_count=eligible_count,
        strategy_version=strategy_version,
        ranking_limit=ranking_limit,
    )
    footer_lines = _render_report_footer_lines(
        show_news_note=any(s.news is not None for s in ranked_stocks)
    )

    total_shown = len(ranked_stocks)
    stock_blocks = [
        "\n".join(_render_stock_block(stock, total_shown=total_shown))
        for stock in ranked_stocks
    ]

    return _pack_report_messages(
        header_lines=header_lines, stock_blocks=stock_blocks, footer_lines=footer_lines
    )


def render_no_qualified_stock_report(
    *,
    trading_date: dt.date,
    data_updated_at: str,
    candidate_count: int,
    strategy_version: str,
    ranking_limit: int = 10,
) -> str:
    """Some days will have limit-up stocks but none passing the
    data-completeness bar. This still needs to be pushed so the reader
    can confirm the pipeline ran normally — never fail silently."""
    result = "\n".join(
        [
            f"【每日漲停股量化觀察｜{trading_date:%Y/%m/%d}】",
            "",
            "📌 功能進度",
            f"✅ 顯示 Top {ranking_limit}",
            "✅ 估值：0 < P/E ≤ 20",
            "✅ 注意／處置有價證券官方風控",
            "✅ 六大因子訊號燈號 ＋ 監管狀態明細（含注意／處置／全額交割 True／False／未知）",
            "✅ 注意／處置時間語意區分（今日公告 vs 目前生效）＋ 動能過熱識別",
            "✅ 法人籌碼：近 3 個交易日累積買超 > 0",
            "✅ 技術面：低檔且具起漲訊號",
            "✅ 基本面：營收或 EPS YoY ≥ 10%，且具持續性",
            "✅ 六大因子可解釋訊號（燈號＋判定依據＋缺失說明）",
            "✅ 評分模型：絕對訊號與候選池相對分數分離",
            "✅ 技術面：低檔首板",
            "✅ 日K線圖",
            "⬜ 產業題材：電子業且具 AI 相關性",
            "",
            "📊 資料概況",
            f"資料更新：{data_updated_at}",
            f"進入候選池：{candidate_count} 檔",
            f"今日無符合資料完整度門檻的候選股，暫無 Top {ranking_limit} 名單。",
            f"策略版本：{strategy_version}",
            STOCK_DIVIDER,
            # text-v15: the "ℹ️ 模型說明" heading is no longer rendered;
            # the disclaimer is mandatory in every report variant and
            # stays (see README's Disclaimer section).
            DISCLAIMER,
        ]
    )

    if utf16_length(result) > MAX_LINE_TEXT_UTF16_UNITS:
        raise ValueError(
            "Rendered no-qualified-stock report exceeds LINE's "
            f"{MAX_LINE_TEXT_UTF16_UNITS}-UTF16-unit text message limit "
            f"({utf16_length(result)} units)."
        )

    return result
