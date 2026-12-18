"""
Daily scheduled job entry point.

Wires real market data from BOTH TWSE (listed) and TPEx (OTC) through
to CandidateBuilder, then enriches each candidate with trailing
historical price features, institutional net-buy ratio, and monthly
revenue YoY from FinMind, then applies RiskPolicy and multi-factor
scoring to select a research-only Top N (see RANKING_LIMIT below).
When REPORT_DRY_RUN is
enabled, the selected results are adapted into the existing report
view model and rendered as LINE-compatible text, then printed to
stdout for manual inspection — no LINE call or delivery DB write.
    EPS observation writes can still occur; dry-run forces delivery off.
LINE_DELIVERY_MODE controls real delivery through DeliveryService:
"off" (default) does nothing; "push" sends to a single LINE_TARGET_ID
(for testing a report-format change without notifying every
subscriber); "broadcast" sends to every friend of this Official
Account (the real daily delivery to family/subscribers). Both live
modes reserve a DB row before calling LINE, with idempotency
guaranteed by MessageDelivery's UNIQUE constraint (see
app.db.delivery_repository's module docstring): a rerun for the same
trading_date/strategy_version/delivery-scope/message_version is
safely skipped rather than sending a duplicate message. Report
content must therefore be deterministic for the same inputs — see
DATA_UPDATED_LABEL below.

Data sources (see architecture discussion: FinMind's free tier
requires a per-stock data_id, making a whole-market daily scan
impractical without a paid tier):

    TWSE (TwseClient + twse_mapper)
        Today's full TWSE-listed (上市) market OHLC/volume/turnover,
        via the public STOCK_DAY_ALL open-data endpoint.
        reference_price is derived from the day's own 漲跌價差 (price
        change) field — no second day's data needs to be fetched.

    TPEx (TpexClient + tpex_mapper)
        Today's full TPEx-listed (上櫃) OTC market OHLC/volume/
        turnover, via the public tpex_mainboard_daily_close_quotes
        endpoint. reference_price is derived from Close - Change, the
        same provisional-fallback approach as TWSE.
        NextReferencePrice/NextLimitUp/NextLimitDown describe the
        NEXT trading session and are intentionally not used here —
        see tpex_mapper.py's module docstring.

    FinMind (FinMindClient.fetch_stock_info + finmind_mapper)
        Stock master metadata (stock_name, market, security_type) via
        TaiwanStockInfo. Still needed because neither TWSE's
        STOCK_DAY_ALL nor TPEx's daily close quotes classify
        instruments in a way this pipeline can rely on.

    FinMind (FinMindClient.fetch_stock_price_history)
        Per-candidate (at most MAXIMUM_CANDIDATES stocks) historical
        TaiwanStockPrice, used only for trading sessions strictly
        before target_date, to compute average_turnover_20d,
        volume_ratio_20d, return_5d, return_20d. Today's own
        close/volume/turnover come from the TWSE/TPEx candidate data,
        never from FinMind — FinMind's aggregation can lag behind the
        official exchange feeds on the same trading day.

    FinMind (FinMindClient.fetch_stock_institutional_investors)
        Per-candidate historical TaiwanStockInstitutionalInvestorsBuySell,
        used to compute institutional_net_buy_ratio_5d (trailing
        5-session net institutional buy shares / total trading
        volume shares, reusing the volume data already fetched for
        price-history enrichment). FinMind's institutional data
        updates ~20:00 on trading days — target_date's own row is
        never available when this job runs on its normal schedule.

    FinMind (FinMindClient.fetch_stock_monthly_revenue)
        Per-candidate TaiwanStockMonthRevenue history, used to compute
        revenue_yoy from the newest revenue month known to have been
        available as of target_date and the same month one year
        earlier. create_time is carried into
        MonthlyRevenuePoint.available_at so current-period revenue is
        never accepted solely because its revenue month has already
        ended — see app.domain.monthly_revenue_builder's module
        docstring for the full look-ahead rationale.

    FinancialStatementClient (TWSE t187ap06_L_ci + TPEx t187ap06_O_ci)
        Whole-market general-industry quarterly comprehensive-income-
        statement open data — see app.ingestion.financial_statement_client's
        module docstring. Parsed via parse_twse_json_rows/
        parse_tpex_csv_rows -> eps_mapper.build_raw_cumulative_eps_points
        into RawCumulativeEps, grouped per stock_id (Step 1e), then
        turned into a look-ahead-safe, revision-safe
        eps_growth_sustained signal per candidate in build_stock_features
        (independent block 4) via EpsObservationRepository ->
        eps_availability_resolver -> eps_period_converter ->
        eps_growth_builder. See "EPS OBSERVATION DB LIFECYCLE" below for
        why this is the one enrichment source in this file that touches
        a real (not in-memory) database.

EPS OBSERVATION DB LIFECYCLE (deliberately scoped narrowly):

    Unlike every other raw snapshot in this file (still funneled
    through InMemoryRawPayloadRepository, a documented placeholder —
    see that class's own docstring), EpsObservationRepository's entire
    purpose is a PERMANENT, revision-safe record of when this
    pipeline first observed each distinct cumulative EPS figure (see
    app.db.models.EpsCumulativeObservation's docstring). That record
    cannot be reconstructed later from an in-memory stand-in, so this
    is the first enrichment source in this file that opens a real
    SQLAlchemy Session against DATABASE_URL rather than deferring
    persistence to "someday."

    This is intentionally NOT the start of migrating
    InMemoryRawPayloadRepository / raw_source_payloads to Postgres —
    that remains separate, larger, unrelated work. Only two tables are
    touched here: ingestion_runs (a row is created for THIS run,
    something no other code path in this file does yet) and
    eps_cumulative_observations.

    Same injectable-dependency pattern as delivery_repository/
    line_client below: pass eps_observation_repository=... (e.g. a
    Session against an in-memory SQLite engine) to skip the real
    DATABASE_URL/engine/session setup entirely — this is how tests
    exercise the EPS block without a real Postgres instance. See
    tests/test_daily_ranking.py's EPS tests for the exact pattern.

    Graceful degradation when DATABASE_URL is not set at all (e.g. a
    local dry run): eps_observation_repository stays None, and
    build_stock_features() falls back to passing first_seen_at=None
    into build_resolved_cumulative_eps_point() for every point — which
    is NOT a hack, it is
    app.ingestion.eps_availability_resolver.resolve_eps_availability's
    own designed second-priority path (batch_report_date), a real,
    observed date, never a synthetic one. The signal keeps working,
    just with coarser (dataset-batch-level rather than
    first-truly-seen) availability dating until DATABASE_URL is
    configured.

KNOWN LIMITATIONS in this checkpoint:

    - Both TWSE's STOCK_DAY_ALL and TPEx's daily close quotes only
      return the latest available trading day, not an arbitrary
      historical date. Manually overriding TARGET_TRADING_DATE to a
      past date will reliably hit WAITING_FOR_DATA below — that is
      expected, not a bug, until real historical data sources are
      wired in.
    - reference_price on both markets remains provisional (see each
      mapper's module docstring for the exact caveats — ex-rights
      days, no-trade days, etc.).
    - technical_low_first_limit_up_signal's "首板" (first board) leg
      relies on estimate_previous_session_limit_up()'s PROVISIONAL,
      single-day approximation of whether the PREVIOUS trading session
      itself closed at its own legal limit-up price — it uses the same
      "previous close as approximate reference price" convention as
      reference_price above, so it is wrong on the exact same days
      (ex-rights/ex-dividend/capital-reduction/newly-listed days). This
      is DISPLAY-ONLY and deliberately narrower than the general
      consecutive_limit_up_days gap below — see
      app.domain.technical_signal_builder's module docstring for why
      this narrow, explicitly-labeled approximation is acceptable for
      a single non-scoring report line, while a general
      consecutive_limit_up_days reconstruction (fed into RiskPolicy)
      is not.
    - If TPEx fails to fetch, has no usable rows, or its mapper
      filters out every row for target_date, the entire run fails
      rather than silently falling back to TWSE-only candidates (and
      vice versa) — an incomplete whole-market scan should never be
      treated as a complete one.
    - A single candidate's historical-price, institutional-flow,
      monthly-revenue, or EPS-growth enrichment failing does NOT fail
      the whole run — that stock's corresponding factor(s) simply stay
      None. All four enrichment types fail INDEPENDENTLY of each other
      (see build_stock_features() docstring): a failure in one must
      never clear factors already computed by the others for the same
      stock. This is deliberately different from the TWSE/TPEx
      whole-market failure policy above: one missing stock's
      history/flow/revenue/EPS is ordinary incompleteness; an entire
      market's price data being unavailable is not. The whole-market
      EPS fetch (Step 1e) follows the SAME non-fatal policy as Step
      1d's regulatory sources, not Step 1a/1b/1c's price/valuation
      policy — a failed EPS fetch just leaves every candidate's
      eps_growth_sustained None for this run, since EPS growth is a
      display/scoring-additive signal, not an eligibility gate.
    - RiskPolicy's is_managed input and consecutive_limit_up_days are
      still always None (unknown) — no wired-in official data source
      exists for full-cash-delivery status, and no reliable historical
      reference-price source exists for the latter (see
      app.domain.risk_inputs's module docstring). is_attention/
      is_disposition ARE wired in as of rule-v1.2.0 (see Step 1d
      below), but a per-source fetch/parse failure still leaves the
      affected market's candidates with those two inputs Unknown for
      that run — see _resolve_regulatory_flags. As long as is_managed/
      consecutive_limit_up_days remain unwired, risk_quality_raw stays
      None for every stock regardless of how attention/disposition
      resolve, since RiskPolicy.assess() requires ALL FOUR inputs to
      be confirmed before it will score risk_quality at all (see
      build_risk_quality_raw()'s docstring). A warning is logged on
      every build_stock_features() call to keep this remaining gap
      visible rather than silently assumed fixed.
    - candidate thresholds (minimum_turnover, maximum_candidates) are
      hardcoded here to match config/strategy-v1.yaml rather than
      loaded from it — a config loader is separate follow-up work.
"""

from __future__ import annotations

import truststore

truststore.inject_into_ssl()

import datetime as dt
import functools
import logging
import os
import sys
from decimal import Decimal
from typing import TYPE_CHECKING, Callable, Sequence

from app.domain.candidate_builder import Candidate, CandidateBuilder
from app.domain.chart_data import build_stock_chart_data, today_point_from_daily_price
from app.domain.feature_builder import build_price_features
from app.domain.features import StockFeatures
from app.clients.line_client import LineMessagingClient
from app.db.delivery_repository import DeliveryRepository
from app.db.eps_observation_repository import EpsObservationRepository
from app.db.models import EpsCumulativeObservation, IngestionRun, MessageDelivery
from app.delivery.service import DeliveryService, OutboundMessage
from app.domain.eps_growth_builder import build_eps_growth_sustained_signal
from app.domain.institutional_detail import build_institutional_detail
from app.domain.institutional_flow_builder import (
    build_institutional_net_buy_positive,
    build_institutional_net_buy_ratio,
    resolve_institutional_data_cutoff,
)
from app.domain.models import Market, RegulatoryRiskStatus, StockMaster, StockValuation
from app.domain.monthly_revenue_builder import (
    build_revenue_growth_sustained_signal,
    build_revenue_yoy,
)
from app.domain.risk_inputs import is_ky_stock, is_one_price_limit_up
from app.domain.risk_policy import RiskPolicy, build_risk_quality_raw
from app.domain.scoring import ScoredStock, score_candidates, select_top_n
from app.domain.technical_signal_builder import (
    build_low_first_limit_up_signal,
    build_low_with_rising_signal,
)
from app.domain.valuation_filter import filter_candidates_by_pe
from app.reports.chart_images import (
    prepare_chart_heroes,
    prepare_institutional_detail_links,
)
from app.reports.flex_builder import build_alt_text, build_flex_carousels
from app.reports.flex_preview import run_flex_preview
from app.reports.news_view import NewsFocusView, build_news_views
from app.reports.report_builder import build_report_stocks
from app.reports.text_renderer import (
    MAX_LINE_TEXT_UTF16_UNITS,
    render_daily_report_messages,
    render_no_qualified_stock_report,
    utf16_length,
)
from app.ingestion.eps_availability_resolver import build_resolved_cumulative_eps_point
from app.ingestion.eps_mapper import RawCumulativeEps, build_raw_cumulative_eps_points
from app.ingestion.eps_period_converter import build_standalone_eps_points
from app.ingestion.financial_statement_client import (
    FinancialStatementClient,
    parse_tpex_csv_rows,
    parse_twse_json_rows,
)
from app.ingestion.finmind_mapper import (
    build_historical_price_points,
    build_institutional_category_points,
    build_institutional_flow_points,
    build_monthly_revenue_points,
    build_stock_master,
)
from app.ingestion.market_data_client import (
    FinMindClient,
    RawSourcePayload,
    TpexClient,
    TwseClient,
    new_ingestion_run_id,
)
from app.ingestion.regulatory_mapper import (
    build_tpex_attention_statuses,
    build_tpex_disposition_statuses,
)
from app.ingestion.tpex_mapper import build_daily_prices as build_tpex_daily_prices
from app.ingestion.tpex_mapper import (
    roc_date_to_gregorian as tpex_roc_date_to_gregorian,
)
from app.ingestion.market_holidays import COVERED_THROUGH
from app.ingestion.trading_calendar import TradingCalendar
from app.ingestion.twse_mapper import build_daily_prices as build_twse_daily_prices
from app.ingestion.twse_mapper import parse_stock_day_all_csv
from app.ingestion.twse_mapper import (
    roc_date_to_gregorian as twse_roc_date_to_gregorian,
)
from app.ingestion.twse_regulatory_mapper import (
    build_twse_attention_statuses,
    build_twse_disposition_statuses,
)
from app.ingestion.valuation_mapper import build_tpex_valuations, build_twse_valuations
from app.storage.chart_image_uploader import (
    ChartImageUploader,
    build_uploader_from_env,
)
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from app.news.service import NewsSnapshot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("daily_ranking")

# Provisional MVP thresholds, matching config/strategy-v1.yaml by
# hand for now — a real config loader is separate follow-up work.
MINIMUM_TURNOVER = Decimal("50000000")
MAXIMUM_CANDIDATES = 50

# How many stocks the daily ranking publishes at most. Matches
# config/strategy-v1.yaml's candidate.ranking_limit by hand for now,
# same status as MINIMUM_TURNOVER/MAXIMUM_CANDIDATES above.
RANKING_LIMIT = 10

# P/E eligibility threshold: 0 < P/E <= MAXIMUM_PE_RATIO (see
# app.domain.valuation_filter.filter_candidates_by_pe). Matches
# config/strategy-v1.yaml's candidate.maximum_pe_ratio by hand for
# now, same status as MINIMUM_TURNOVER/MAXIMUM_CANDIDATES above.
MAXIMUM_PE_RATIO = Decimal("20")

# How many calendar days a valuation snapshot's own date (see
# app.ingestion.valuation_mapper's module docstring for why it's
# allowed to lag behind target_date at all) may fall behind
# target_date before it's treated as stale rather than merely
# "a day or two behind, as expected." "Accept a short lag" (the
# mapper's job) is a different policy from "accept arbitrarily old
# data" (this bound's job) — 5 calendar days covers a normal long
# weekend/holiday gap plus one buffer day; a real gap this size
# usually means the source itself is broken, not merely running a
# day behind schedule.
MAXIMUM_VALUATION_STALENESS_DAYS = 5

# Matches config/strategy-v1.yaml's strategy_version by hand for now,
# same status as MINIMUM_TURNOVER/MAXIMUM_CANDIDATES above.
#
# rule-v1.1.0: the P/E eligibility filter (Step 4.5) — 0 < P/E <=
# MAXIMUM_PE_RATIO changes WHICH candidates are even eligible to be
# scored at all, not just the display cutoff.
#
# rule-v1.2.0: RiskPolicyConfig's disposition/managed-stock handling
# changed from unconditional hard exclusion to configurable (default:
# allowed, flagged) — a disposition/managed stock that used to
# silently vanish from every report now appears with a
# DISPOSITION_STOCK/MANAGED_STOCK flag instead. ATTENTION_STOCK's
# score penalty also dropped from 0.15 to 0.0 (display-only for now —
# see RISK_FLAG_PENALTIES's own docstring). Both are real changes to
# which candidates end up in the published ranking and what score
# they get, so per this file's own versioning rule (see the yaml's
# comment: "when tuning, create a new strategy_version instead of
# overwriting this one, otherwise historical ranking results lose
# their reference baseline"), this needs its own version too.
STRATEGY_VERSION = "rule-v1.2.0"

# Change only when the rendered report FORMAT changes (not the
# content within it) — see app.clients.idempotency's module docstring
# for why reusing a message_version for genuinely different content
# is a bug, not a valid rerun.
#
# text-v5: report-display step (Step 6) — the risk section rendered
# multi-line entries (ATTENTION_STOCK/DISPOSITION_STOCK with reason
# text, DISPOSITION_STOCK additionally with a period line and a 🚨
# marker instead of a plain "・" bullet).
#
# text-v6: replaced the per-stock block's rendering entirely — new
# "訊號" section (all six factor scores as 🟢/🟡/🔴/⚪ lights, including
# volume_price, which the old template never surfaced on its own),
# new "監管狀態" section (explicit tri-state attention/disposition/
# managed display instead of folding them into risk_flags bullets),
# new "漲停結構" section (one-price-limit-up + 20-day volume ratio),
# an explicit "今日排名：N / ranking_limit" line, and the risk_quality
# gap sentence in "資料缺口" built dynamically from
# ReportStockView.risk_missing_inputs instead of a single hardcoded
# string.
#
# text-v7: display-semantics-only clarifications, NOT a scoring or
# schema change (ReportStockView gained no new fields; RiskPolicy,
# FACTOR_WEIGHTS, and bounded_momentum_score are all untouched):
#   - "注意股：正常／注意中" → "今日公布注意：是／否／待確認" — attention
#     is matched by EXACT announcement date (see
#     twse_regulatory_mapper.build_twse_attention_statuses's own
#     docstring), a per-day announcement, not a persistent state; the
#     old wording implied a continuous "status" that doesn't actually
#     exist for this data.
#   - "處置股：正常／處置中" → "目前處置：是／否／待確認" — disposition
#     is matched by an ACTIVE PERIOD (start <= target_date <= end, see
#     build_twse_disposition_statuses), a genuinely different time
#     semantics from attention's per-day announcement above. The old
#     parallel wording made "✅ 注意股：正常" + "🚨 處置股：處置中" read
#     as a contradiction when it is not one.
#   - Disposition entries now add a closing line ("處置措施：請依交易
#     所該次公告為準") instead of implying no further detail exists —
#     concrete trading measures (matching mechanism, credit-trading
#     restrictions, advance-deposit requirements) are deliberately
#     never hardcoded here, since they vary by announcement round and
#     by the exchange's own rule revisions.
#   - Momentum's signal word now renders "漲多過熱" instead of the
#     generic "偏弱" specifically when HIGH_FIVE_DAY_RETURN is also
#     raised — bounded_momentum_score is intentionally non-monotonic
#     (an already-extended rally is penalized, not rewarded), so a low
#     momentum score can mean either genuinely weak recent momentum or
#     an overheated one, and the old generic wording collapsed both
#     into a misleading "weak" label. HIGH_FIVE_DAY_RETURN is reused
#     here purely as a report-level display hint — it is NOT a new
#     scoring factor and does not alter rule-v1.2.0 in any way.
#   - Model explanation gained one sentence clarifying the "漲多過熱"
#     wording so readers don't misread it as "no momentum."
#
# text-v8: adds the "法人籌碼" report block — whether cumulative
# institutional net-buy shares over the trailing 3 sessions is
# strictly positive (see
# app.domain.institutional_flow_builder.build_institutional_net_buy_positive).
# This IS a new field on both StockFeatures and ReportStockView
# (institutional_net_buy_3d_positive), but it is DISPLAY-ONLY: it does
# not participate in FACTOR_WEIGHTS, does not change the existing
# "institutional" scoring factor (still the 5-session net-buy/volume
# ratio), and does not alter RiskPolicy or bounded_momentum_score.
# Tri-state (True/False/None) rendered explicitly, same convention as
# every other optional signal in this report.
#
# text-v9: adds the "技術面" report block — whether today's close is
# both (a) near the low end of its own trailing 20-session trading
# range and (b) just crossed above its own 5-session moving average
# today (see
# app.domain.technical_signal_builder.build_low_with_rising_signal).
# This IS a new field on both StockFeatures and ReportStockView
# (technical_low_with_rising_signal), but it is DISPLAY-ONLY, same as
# institutional_net_buy_3d_positive above — it does not participate in
# FACTOR_WEIGHTS, does not touch the existing "momentum" scoring
# factor (still return_5d/return_20d-derived), and does not alter
# RiskPolicy. Computed from the same history_points/today_close
# already fetched for block 1's price-features calculation — no
# second FinMind call. Tri-state, rendered explicitly, same convention
# as every other optional signal in this report.
# text-v10: fundamental_growth_sustained's report display ("基本面"
# block, revenue-only at this point) — this entry predates the EPS
# work below; kept here for a complete version history.
#
# text-v11: adds EPS to the "基本面" block — StockFeatures.
# eps_growth_sustained now flows through to ReportStockView and is
# combined with fundamental_growth_sustained (revenue) at render time
# via combine_fundamental_growth_signal's tri-state OR (see
# app.reports.text_renderer._render_fundamental_growth_lines), so the
# headline now answers the ORIGINAL spec: "營收或 EPS YoY >= 10%，且具
# 持續性". Both components are still shown as their own sub-lines so a
# reader can see which one actually drove the combined result. This is
# a real, visible change to rendered report content for the same
# StockFeatures inputs, so it needs its own message_version per this
# file's own idempotency rule — the "功能進度" checklist line and the
# model-explanation paragraph for 基本面 both changed wording too.
#
# text-v12: the "訊號" block's per-factor lines gain explainable
# reasons (score + 1-3 verifiable sentences via
# app.reports.signal_explainer, plus a "候選池相對"/"絕對規則"
# qualifier next to each score) — another real, visible content
# change requiring its own version. Also: a fully-populated Top N
# report can now genuinely exceed LINE's single-message limit, so
# rendering switched from render_daily_report() (single string) to
# render_daily_report_messages() (list[str]) below, and delivery now
# uses deliver_many()/deliver_broadcast_many() with a per-part
# idempotency identity (see app.delivery.service.build_message_part_version)
# instead of a single deliver()/deliver_broadcast() call.
#
# NOTE: app.reports.text_renderer's own module comments describe a
# "text-v14 (visual hierarchy)" STOCK_DIVIDER/SECTION_DIVIDER change
# that has no matching changelog entry (or version bump) here — this
# was discovered while adding text-v14 below, not introduced by it.
# Worth reconciling separately (was that divider change ever actually
# shipped under text-v13, or is this changelog simply out of sync with
# text_renderer.py?) — out of scope for this change.
#
# text-v14: adds the "低檔首板" sub-signal to the existing "技術面"
# block (see
# app.domain.technical_signal_builder.build_low_first_limit_up_signal).
# This IS a new field on both StockFeatures and ReportStockView
# (technical_low_first_limit_up_signal), but it is DISPLAY-ONLY, same
# as technical_low_with_rising_signal above — it does not participate
# in FACTOR_WEIGHTS, does not touch the existing "momentum" scoring
# factor, and does not alter RiskPolicy. Computed from the same
# history_points/today_close already fetched for block 1, plus
# candidate.limit_up.is_close_limit_up (already computed by
# CandidateBuilder, not recomputed here) — no second FinMind call.
# Tri-state, rendered explicitly, same convention as every other
# optional signal in this report. The "📌 功能進度" checklist line
# changes from "⬜ 技術面：低檔首板" to "✅ 技術面：低檔首板" in both
# render_daily_report()/render_daily_report_messages() and
# render_no_qualified_stock_report(), and the "ℹ️ 模型說明" footer
# gains a sentence explaining that the previous-session limit-up check
# this relies on is a PROVISIONAL approximation (see
# app.domain.technical_signal_builder.estimate_previous_session_limit_up's
# own docstring for why).
#
# POST-text-v14 (no new MESSAGE_VERSION needed): StockFeatures.
# technical_low_first_limit_up_signal / ReportStockView's field of the
# same name were later upgraded from a bare bool | None to a
# structured app.domain.technical_signal_builder.LowFirstLimitUpSignal
# carrying the is_low / range_position / previous_session_limit_up_estimated
# breakdown behind `.matched` — purely for future explainability/
# debugging/backtesting. The RENDERED report text is unchanged
# (app.reports.text_renderer only ever reads `.matched`, which is
# exactly the old bool), so this did not need its own message_version
# bump per this file's own idempotency rule — no visible content
# changed, only an internal data shape.
#
# text-v15: removes the long "ℹ️ 模型說明" methodology footer from every
# rendered report (the methodology is documented in README.md
# instead). The footer is reduced to two lines that are disclosures
# rather than explanations and are therefore kept:
# app.reports.text_renderer.FIRST_BOARD_APPROXIMATION_NOTE ("低檔首板"
# relies on a PROVISIONAL previous-session estimate) and DISCLAIMER
# (required verbatim in every report). Applies to both
# render_daily_report()/render_daily_report_messages() and
# render_no_qualified_stock_report(). The "📌 功能進度" checklist is
# unchanged. No scoring, ranking, or signal logic changed.
#
# text-v16: the "📌 功能進度" checklist line changes from "⬜ 日K線圖" to
# "✅ 日K線圖" in every text report variant (the K-line chart feature
# shipped). Visible content change -> new version. The text report is now
# the FALLBACK / no-qualified-stock message; it is sent under
# TEXT_MESSAGE_VERSION below.
#
# flex-v1: the daily report's default shape changes from plain text to a
# LINE Flex CAROUSEL (one bubble per stock: K-line hero image, quantified
# summary, three-state signals, risk line, disclaimer footer — see
# app.reports.flex_builder). A different message shape -> new
# MESSAGE_VERSION, so no old text-v15 delivery record can collide with
# it. Each carousel is one delivery part; its DB content hash covers the
# Flex builder's fingerprint, which excludes the hosted image URLs (see
# app.delivery.service.OutboundMessage).
#
# Fallback ladder (each level only when the one above cannot be built):
#   chart cannot be drawn/uploaded  -> that stock's bubble has no hero
#   Flex cannot be built            -> plain-text report (TEXT_MESSAGE_VERSION)
# A LINE send failure is NOT swallowed into a fallback: it fails the run
# so the next scheduled attempt retries the same idempotent delivery.
#
# flex-v2: the Flex bubble's regulatory-status line names only the statuses
# that are actually unconfirmed (e.g. "⚪ 全額交割狀態未確認") instead of
# always printing "注意／處置／全額交割狀態未確認" — a stock whose 注意/處置
# status was confirmed was shown as less certain than the text report says.
# Visible wording change -> new version (flex-v1 rows can never collide).
#
# flex-v3: the carousel is now preceded by a one-line text message
# ("每日漲停股量化觀察 MM/DD｜N 檔") so the headline shows above the cards.
# That adds a delivery part, so part numbers shift (p01 is the headline, the
# carousel(s) follow) -> new version.
#
# flex-v4: every bubble gains the 法人籌碼 block (10-session 外資／投信／自營商
# summary, or "資料不足") and, when the detail image is hosted, a 📊 明細 URI
# action. Visible content change -> new version, so a same-day rerun after
# deploy cannot collide with flex-v3 delivery records.
#
# flex-v5 / text-v17: every stock gains a 近期焦點 block — the most notable
# recent official announcement (公開資訊觀測站), "no suitable announcement",
# or "資料暫時無法確認" — and a one-line note that it is not the reason for the
# limit-up. Display only: scoring, ranking and Top N never read it. The news
# text is NOT part of the Flex idempotency fingerprint (like the chart note,
# it can differ between two runs of one day, e.g. a database outage), so the
# wording change is covered by this version bump. Text fallback still
# hashes the full text; changed fallback content can fail closed.
# NEWS_FOCUS_DISPLAY=off
# removes the block again without a code change.
MESSAGE_VERSION = "flex-v5"
TEXT_MESSAGE_VERSION = "text-v17"

# CRITICAL for delivery idempotency: the same
# trading_date + strategy_version + target + message_version MUST
# render byte-identical content, or DeliveryRepository.reserve()
# correctly raises DeliveryContentConflict on a same-day rerun instead
# of returning SKIPPED_ALREADY_SENT (see app/db/delivery_repository.py's
# module docstring). A wall-clock timestamp (e.g. datetime.now()) must
# NEVER appear in report content for this reason — use a fixed label
# instead.
DATA_UPDATED_LABEL = "收盤後"

# Retrieval buffers only — the real windows are counted in trading
# sessions, these calendar spans just give FinMind enough room to cover
# weekends and market holidays.
#
# PRICE history feeds the 5/20-session factors AND the K-line chart,
# which needs up to 120 sessions (60 displayed + MA60 warm-up): 200
# calendar days ~= 135-140 sessions after weekends/holidays. It is the
# SAME request as before (one FinMind call per candidate) — only the
# date range is wider; FinMind already returns open/max/min in it.
PRICE_HISTORY_LOOKBACK_CALENDAR_DAYS = 200

# INSTITUTIONAL flow keeps its original 60-day window: it only needs the
# trailing 5 sessions, so widening it together with the price window
# would just download ~3x more rows per candidate for nothing.
INSTITUTIONAL_LOOKBACK_CALENDAR_DAYS = 60

# Retrieval buffer only. ~18 months ensures the response normally
# contains both the latest disclosed revenue month and the same
# revenue month one year earlier — this window is NOT the look-ahead
# guard. Actual availability is enforced by
# MonthlyRevenuePoint.available_at inside build_revenue_yoy().
REVENUE_LOOKBACK_CALENDAR_DAYS = 550


class InMemoryRawPayloadRepository:
    """
    Temporary raw-snapshot repository used by the provisional E2E
    pipeline. Replace with the PostgreSQL-backed implementation
    before production.
    """

    def __init__(self) -> None:
        self.saved: list[RawSourcePayload] = []

    def save(self, payload: RawSourcePayload) -> None:
        self.saved.append(payload)
        logger.info(
            "saved raw payload source=%s target_date=%s hash=%s",
            payload.source,
            payload.target_date,
            payload.payload_hash[:8],
        )


def env_flag(name: str) -> bool:
    """Parse a boolean-ish environment variable. Centralizes truthy
    parsing so REPORT_DRY_RUN and any future feature flags
    (LINE_DRY_RUN, ENABLE_DELIVERY, etc.) all agree on what counts as
    "on"."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def ensure_delivery_table(engine) -> None:
    """Temporary bootstrap for local/manual delivery validation.

    Alembic is listed as a dependency (see requirements.txt) but a
    migration workflow (alembic.ini / migrations env) is not wired
    into this repository yet. This checkfirst=True create() is a
    no-op against a database where the table already exists — fine
    for local SQLite smoke tests, but production schema changes
    should go through a real migration once one exists, not through
    application startup silently creating tables.
    """
    MessageDelivery.__table__.create(engine, checkfirst=True)


def ensure_eps_observation_tables(engine) -> None:
    """Same temporary-bootstrap status as ensure_delivery_table above
    — no real migration workflow exists yet. Creates BOTH tables
    EpsObservationRepository's FK actually needs: ingestion_runs (this
    is the ONLY code path in this file that persists a real
    IngestionRun row — everything else still goes through
    InMemoryRawPayloadRepository) and eps_cumulative_observations.
    Deliberately does NOT create raw_source_payloads or any other
    table — see this module's "EPS OBSERVATION DB LIFECYCLE" docstring
    section for why that migration is out of scope here."""
    IngestionRun.__table__.create(engine, checkfirst=True)
    EpsCumulativeObservation.__table__.create(engine, checkfirst=True)


def resolve_target_date() -> dt.date:
    override = os.environ.get("TARGET_TRADING_DATE")
    if override:
        return dt.date.fromisoformat(override)
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()


def extract_data_rows(payload: RawSourcePayload) -> list[dict]:
    """Defensively extract FinMind's raw `data` rows (JSON responses
    only — TWSE's CSV and TPEx's JSON-array responses are parsed via
    their own mappers instead, not this function)."""
    if not isinstance(payload.raw_payload, dict):
        return []
    rows = payload.raw_payload.get("data")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _merge_regulatory_status(
    a: RegulatoryRiskStatus, b: RegulatoryRiskStatus
) -> RegulatoryRiskStatus:
    """
    OR-merges two RegulatoryRiskStatus records for the SAME stock_id —
    used when a stock appears in both an attention-source hit and a
    disposition-source hit from the same market (see
    app.domain.models.RegulatoryRiskStatus's own "MERGE TARGET"
    docstring for why this is necessary: attention and disposition are
    two separate reports, so a single mapper call only ever populates
    one side's fields). Takes whichever side has a True flag / non-None
    detail field for each attribute — never lets one side's defaults
    silently clobber the other's real data.
    """
    return RegulatoryRiskStatus(
        trading_date=a.trading_date,
        stock_id=a.stock_id,
        is_attention=a.is_attention or b.is_attention,
        attention_reason=a.attention_reason or b.attention_reason,
        is_disposition=a.is_disposition or b.is_disposition,
        disposition_start_date=a.disposition_start_date or b.disposition_start_date,
        disposition_end_date=a.disposition_end_date or b.disposition_end_date,
        disposition_reason=a.disposition_reason or b.disposition_reason,
        disposition_measure=a.disposition_measure or b.disposition_measure,
    )


def _resolve_regulatory_flags(
    *,
    stock_id: str,
    market: Market,
    regulatory_by_stock: dict[str, RegulatoryRiskStatus],
    twse_attention_ok: bool,
    twse_disposition_ok: bool,
    tpex_attention_ok: bool,
    tpex_disposition_ok: bool,
) -> tuple[bool | None, bool | None]:
    """
    Resolves (is_attention, is_disposition) for one candidate, per this
    feature's fail-closed-to-UNKNOWN policy (not fail-closed-to-False):

    - A positive hit in regulatory_by_stock is always True, regardless
      of source health — a stock that's already IN the list has
      obviously been checked successfully as far as that one row goes.
    - An ABSENCE from the dict is only trustworthy as "confirmed not
      flagged" (False) when the specific market+category source that
      would have found it actually succeeded this run. Otherwise it
      must stay None (unconfirmed) — see RiskPolicy.assess()'s own
      tri-state handling, which already does the right thing with
      None (tracked in missing_inputs, never treated as "confirmed
      clean"). This is the actual enforcement point for this
      project's "資料抓不到時要標 Unknown，不能因為 API 失敗就當成不是
      注意股" requirement — Step 1d in run() only RECORDS which
      sources succeeded; this function is what turns that into the
      correct per-candidate tri-state value.

    Only the candidate's OWN market's sources matter — a TPEx stock's
    is_attention is never affected by whether TWSE's fetch succeeded,
    since TWSE's attention list could never have contained a TPEx
    stock_id in the first place.
    """
    status = regulatory_by_stock.get(stock_id)

    if market == Market.TWSE:
        attention_source_ok = twse_attention_ok
        disposition_source_ok = twse_disposition_ok
    else:
        attention_source_ok = tpex_attention_ok
        disposition_source_ok = tpex_disposition_ok

    if status is not None and status.is_attention:
        is_attention: bool | None = True
    else:
        is_attention = False if attention_source_ok else None

    if status is not None and status.is_disposition:
        is_disposition: bool | None = True
    else:
        is_disposition = False if disposition_source_ok else None

    return is_attention, is_disposition


def log_candidates(candidates: list[Candidate]) -> None:
    logger.info("CandidateBuilder produced %d provisional candidates", len(candidates))
    for index, candidate in enumerate(candidates, start=1):
        logger.info(
            "candidate=%02d stock_id=%s name=%s market=%s close=%s "
            "reference(provisional)=%s limit_up(provisional)=%s turnover=%s source=%s",
            index,
            candidate.stock.stock_id,
            candidate.stock.stock_name,
            candidate.stock.market.value,
            candidate.price.close_price,
            candidate.price.reference_price,
            candidate.limit_up.limit_up_price,
            candidate.price.turnover,
            candidate.limit_up.limit_up_source.value,
        )


def log_top_ranked(
    ranked_stocks: list[ScoredStock], stock_master: dict[str, StockMaster]
) -> None:
    """
    Manual-review checkpoint before report rendering / LINE delivery
    exist. Logs the full factor_scores breakdown, not just the
    aggregate total_score, so ranking order can be inspected and
    explained ("why did #1 beat #2") rather than taken on faith.
    """
    if not ranked_stocks:
        logger.info("=== Ranking (人工檢視用) === 無符合資格股票")
        return

    logger.info("=== Top %d (人工檢視用,尚未產生報告/推播) ===", len(ranked_stocks))
    for rank, scored in enumerate(ranked_stocks, start=1):
        stock = stock_master.get(scored.stock_id)
        name = stock.stock_name if stock else scored.stock_id
        logger.info(
            "#%d %s(%s) score=%.2f completeness=%.0f%% risk_flags=%s factor_scores=%s",
            rank,
            name,
            scored.stock_id,
            scored.total_score,
            scored.data_completeness * 100,
            scored.risk_flags,
            scored.factor_scores,
        )


def build_stock_features(
    *,
    candidates: list[Candidate],
    target_date: dt.date,
    finmind_client: FinMindClient,
    ingestion_run_id: str,
    risk_policy: RiskPolicy,
    regulatory_by_stock: dict[str, RegulatoryRiskStatus] | None = None,
    twse_attention_ok: bool = False,
    twse_disposition_ok: bool = False,
    tpex_attention_ok: bool = False,
    tpex_disposition_ok: bool = False,
    raw_eps_by_stock: dict[str, list[RawCumulativeEps]] | None = None,
    eps_observation_repository: EpsObservationRepository | None = None,
) -> list[StockFeatures]:
    """
    Enrich candidate stocks with trailing historical price features,
    institutional net-buy ratio, monthly revenue YoY, EPS growth
    sustained, and a risk assessment.

    Today's close / volume / turnover always come from the already
    validated TWSE / TPEx candidate data. FinMind is queried only for
    sessions strictly before target_date, for price history,
    institutional flow, and monthly revenue alike. EPS data itself was
    already fetched whole-market in run()'s Step 1e — this function
    only consumes raw_eps_by_stock, it makes no HTTP calls of its own
    for EPS.

    Failure policy — deliberately INDEPENDENT per data source:
        Price-history enrichment, institutional-flow enrichment,
        monthly-revenue enrichment, and EPS-growth enrichment each
        have their OWN try/except block. A failure in one must never
        clear factors already successfully computed by the others —
        e.g. FinMind's institutional endpoint being briefly
        unavailable must not wipe out average_turnover_20d/return_5d
        that were already computed from a successful price-history
        fetch for the same stock, and vice versa for revenue/EPS.

        Institutional net-buy ratio reuses the volume data already
        fetched for price-history enrichment (see
        app.domain.institutional_flow_builder's module docstring) —
        it is not fetched again. If price-history enrichment failed
        for a stock, the institutional ratio simply has no volume
        data to divide by and naturally comes back None; no separate
        coordination logic is needed between the two blocks for that
        case.

        EPS-growth enrichment additionally depends on
        eps_observation_repository (see run()'s "EPS OBSERVATION DB
        LIFECYCLE" docstring section): when it's None (DATABASE_URL
        not configured), first_seen_at is passed as None into
        build_resolved_cumulative_eps_point for every point, which is
        that function's own designed fallback to batch_report_date —
        not a failure, and not counted as one.

        Missing core candidate data (today's close/volume/turnover)
        is different: CandidateBuilder should already have rejected
        such a record, so seeing it here indicates an internal
        invariant violation, not ordinary enrichment-data absence —
        that raises immediately rather than being silently patched.

    Risk assessment (final block) is deliberately NOT part of the same
    fail-soft family as the enrichment blocks above — see the inline
    comment at that block for why. is_attention/is_disposition/
    is_managed and consecutive_limit_up_days are tri-state (bool|None
    / int|None): None means unknown, never treated as False. is_
    attention/is_disposition are wired in as of rule-v1.2.0 (see
    run()'s Step 1d), so they resolve to True/False/None per candidate
    via _resolve_regulatory_flags; is_managed and
    consecutive_limit_up_days still always hit this gap (see the
    warning logged below), so risk_quality_raw remains None for every
    stock until those two are wired in as well.
    """
    logger.warning(
        "RiskPolicy input gap: is_managed has no wired-in data source and "
        "is always None (unknown), not False; consecutive_limit_up_days is "
        "always None (no reliable historical reference-price source — see "
        "app.domain.risk_inputs's module docstring for why this is not "
        "reconstructed from raw closes). is_attention/is_disposition ARE "
        "wired in as of rule-v1.2.0, but a per-source fetch/parse failure "
        "this run still leaves the affected market's candidates with those "
        "two Unknown for this run — see _resolve_regulatory_flags. "
        "risk_quality_raw is None for every stock affected by any of these "
        "gaps — see build_risk_quality_raw()'s docstring."
    )

    if not candidates:
        logger.info("No candidates require enrichment")
        return []

    price_history_start_date = target_date - dt.timedelta(
        days=PRICE_HISTORY_LOOKBACK_CALENDAR_DAYS
    )
    institutional_start_date = target_date - dt.timedelta(
        days=INSTITUTIONAL_LOOKBACK_CALENDAR_DAYS
    )
    history_end_date = target_date - dt.timedelta(days=1)

    revenue_start_date = target_date - dt.timedelta(days=REVENUE_LOOKBACK_CALENDAR_DAYS)
    revenue_end_date = target_date - dt.timedelta(days=1)

    raw_eps_by_stock = raw_eps_by_stock or {}

    features: list[StockFeatures] = []
    price_success_count = 0
    price_empty_count = 0
    price_failure_count = 0
    institutional_success_count = 0
    institutional_none_count = 0
    institutional_failure_count = 0
    institutional_detail_count = 0
    revenue_success_count = 0
    revenue_none_count = 0
    revenue_failure_count = 0
    eps_success_count = 0
    eps_none_count = 0
    eps_failure_count = 0
    risk_excluded_count = 0
    risk_flagged_count = 0
    risk_clean_count = 0
    risk_incomplete_count = 0
    risk_assessment_failure_count = 0

    for candidate in candidates:
        stock_id = candidate.stock.stock_id
        today_close = candidate.price.close_price
        today_volume = candidate.price.volume
        today_turnover = candidate.price.turnover

        if today_close is None or today_volume is None or today_turnover is None:
            raise RuntimeError(
                f"Candidate invariant violated for stock_id={stock_id}: "
                f"close, volume, and turnover must all be present "
                f"(CandidateBuilder should have excluded this record)"
            )

        # --- Independent block 1: historical price factors ---
        average_turnover_20d = None
        volume_ratio_20d = None
        return_5d = None
        return_20d = None
        volume_by_date: dict[dt.date, float] = {}
        # DISPLAY-ONLY signal for the report's "技術面" block — see
        # app.domain.technical_signal_builder.build_low_with_rising_signal.
        # Computed from the same history_points/today_close already
        # fetched for the price-features calculation above, so it
        # shares this block's try/except and success/failure counters
        # rather than needing its own.
        technical_low_with_rising_signal = None
        # SIBLING DISPLAY-ONLY signal for the same "技術面" block — see
        # app.domain.technical_signal_builder.build_low_first_limit_up_signal.
        # Also computed from history_points/today_close already fetched
        # here, PLUS candidate.limit_up.is_close_limit_up (already
        # computed by CandidateBuilder, never recomputed) — still no
        # second FinMind call, still shares this block's try/except.
        technical_low_first_limit_up_signal = None
        # K-line series for the LINE chart (display-only, never scored).
        # Built from the SAME history_points as the signals above, plus
        # today's official TWSE/TPEx candle, so the chart's High/Low
        # range and the 低檔首板 signal share one price basis.
        chart_data = None

        try:
            history_payload = finmind_client.fetch_stock_price_history(
                ingestion_run_id=ingestion_run_id,
                stock_id=stock_id,
                start_date=price_history_start_date,
                end_date=history_end_date,
                target_date=target_date,
            )
            history_rows = extract_data_rows(history_payload)

            if not history_rows:
                price_empty_count += 1
                logger.warning(
                    "FinMind history returned no usable rows for stock_id=%s; "
                    "technical factors remain None",
                    stock_id,
                )
            else:
                history_points = build_historical_price_points(history_rows)
                volume_by_date = {
                    point.trading_date: point.volume for point in history_points
                }

                price_features = build_price_features(
                    target_date=target_date,
                    today_close=float(today_close),
                    today_volume=float(today_volume),
                    history=history_points,
                )
                average_turnover_20d = price_features.average_turnover_20d
                volume_ratio_20d = price_features.volume_ratio_20d
                return_5d = price_features.return_5d
                return_20d = price_features.return_20d
                technical_low_with_rising_signal = build_low_with_rising_signal(
                    target_date=target_date,
                    today_close=float(today_close),
                    history=history_points,
                )
                technical_low_first_limit_up_signal = build_low_first_limit_up_signal(
                    target_date=target_date,
                    today_close=float(today_close),
                    is_close_limit_up=candidate.limit_up.is_close_limit_up,
                    history=history_points,
                )
                price_success_count += 1

                # Own try/except (same independence policy as the
                # blocks below): a chart-assembly failure must never
                # clear the price factors/signals computed above.
                try:
                    today_point = today_point_from_daily_price(candidate.price)
                    if today_point is not None:
                        chart_data = build_stock_chart_data(
                            history=history_points, today=today_point
                        )
                    if chart_data is None:
                        logger.warning(
                            "chart_data_unavailable stock_id=%s report_date=%s "
                            "today_candle_complete=%s",
                            stock_id,
                            target_date,
                            today_point is not None,
                        )
                except Exception:
                    chart_data = None
                    logger.exception(
                        "chart_data_failed stock_id=%s report_date=%s",
                        stock_id,
                        target_date,
                    )

        except Exception:
            price_failure_count += 1
            logger.exception(
                "FinMind historical-price enrichment failed for stock_id=%s; "
                "technical factors remain None",
                stock_id,
            )

        # --- Independent block 2: institutional net-buy ratio ---
        institutional_net_buy_ratio_5d = None
        # DISPLAY-ONLY signal for the report's "法人籌碼" block — see
        # app.domain.institutional_flow_builder.build_institutional_net_buy_positive
        # for why this is a separate calculation from the ratio above
        # (different window, not a scoring factor). Computed from the
        # same flow_points/volume_by_date as the ratio, so it shares
        # the ratio's failure handling below rather than needing its
        # own separate counters.
        institutional_net_buy_3d_positive = None
        # DISPLAY-ONLY 10-session 外資/投信/自營商 detail (see
        # app.domain.institutional_detail). Built from the SAME rows and
        # volume_by_date as above, but in its own try/except further down
        # (after the scoring block) so neither path can hide the other.
        institutional_detail_10d = None
        # Populated below from whatever institutional_rows we manage
        # to fetch and parse, regardless of whether the ratio/3d-
        # positive calculations themselves ultimately succeed —
        # initialized here (same pattern as volume_by_date in block 1
        # above) so resolve_institutional_data_cutoff() after the
        # try/except can always compute a cutoff from whatever flow
        # data was actually obtained this run, even on total fetch
        # failure (empty list, same as "no flow data confirmed").
        flow_points: list = []
        # The raw FinMind rows, kept outside the try below so the 10-session
        # detail (its own try/except further down) can still run when the
        # scoring path above raised, and vice versa.
        institutional_rows: list = []

        try:
            institutional_payload = finmind_client.fetch_stock_institutional_investors(
                ingestion_run_id=ingestion_run_id,
                stock_id=stock_id,
                start_date=institutional_start_date,
                end_date=history_end_date,
                target_date=target_date,
            )
            institutional_rows = extract_data_rows(institutional_payload)

            if not institutional_rows:
                institutional_none_count += 1
                logger.warning(
                    "FinMind institutional data returned no usable rows for "
                    "stock_id=%s; institutional_net_buy_ratio_5d remains None",
                    stock_id,
                )
            else:
                flow_points = build_institutional_flow_points(
                    institutional_rows, expected_stock_id=stock_id
                )
                institutional_net_buy_ratio_5d = build_institutional_net_buy_ratio(
                    target_date=target_date,
                    flow_points=flow_points,
                    volume_by_date=volume_by_date,
                )
                institutional_net_buy_3d_positive = (
                    build_institutional_net_buy_positive(
                        target_date=target_date,
                        flow_points=flow_points,
                        volume_by_date=volume_by_date,
                    )
                )
                if institutional_net_buy_ratio_5d is None:
                    institutional_none_count += 1
                else:
                    institutional_success_count += 1

        except Exception:
            institutional_failure_count += 1
            logger.exception(
                "FinMind institutional-flow enrichment failed for stock_id=%s; "
                "institutional_net_buy_ratio_5d remains None",
                stock_id,
            )

        # --- 10-session 外資/投信/自營商 detail: DISPLAY-ONLY, fully decoupled ---
        # Same rows, independent failure domain: an exception in the
        # ratio / 3-day signal path above does not hide the detail, and an
        # exception here never touches scoring (the reverse of the above).
        if institutional_rows:
            try:
                institutional_detail_10d = build_institutional_detail(
                    target_date=target_date,
                    category_points=build_institutional_category_points(
                        institutional_rows, expected_stock_id=stock_id
                    ),
                    volume_by_date=volume_by_date,
                )
            except Exception:  # noqa: BLE001 - display-only
                institutional_detail_10d = None
                logger.exception(
                    "institutional_detail_failed stock_id=%s; 法人籌碼 shows 資料不足",
                    stock_id,
                )
            if institutional_detail_10d is not None:
                institutional_detail_count += 1

        # Resolved unconditionally from volume_by_date (always
        # populated from block 1 above, independent of this block's
        # own fetch/parse success) plus whatever flow_points we did
        # manage to obtain (possibly [] on total failure or empty
        # rows). See
        # app.domain.institutional_flow_builder.resolve_institutional_data_cutoff's
        # own docstring — this must be able to state an explicit T-1
        # cutoff (or explicitly say it couldn't be confirmed) even
        # when institutional_net_buy_ratio_5d itself ends up None,
        # which is exactly the "3022 @ 2026/09/04"-style scenario the
        # Absolute Signal / Relative Score rollout's requirements doc
        # calls out: the report must never silently imply T-1 data is
        # current when it isn't.
        institutional_data_cutoff = resolve_institutional_data_cutoff(
            target_date=target_date,
            flow_points=flow_points,
            volume_by_date=volume_by_date,
        )

        # --- Independent block 3: monthly revenue YoY ---
        revenue_yoy = None
        # DISPLAY-ONLY signal for the report's "基本面" block — see
        # app.domain.monthly_revenue_builder.build_revenue_growth_sustained_signal.
        # REVENUE ONLY — see StockFeatures.fundamental_growth_sustained's
        # own docstring for why this stays narrowly scoped to revenue
        # rather than being silently redefined now that a sibling
        # eps_growth_sustained field exists (block 4 below).
        fundamental_growth_sustained = None

        try:
            revenue_payload = finmind_client.fetch_stock_monthly_revenue(
                ingestion_run_id=ingestion_run_id,
                stock_id=stock_id,
                start_date=revenue_start_date,
                end_date=revenue_end_date,
                target_date=target_date,
            )
            revenue_rows = extract_data_rows(revenue_payload)

            if not revenue_rows:
                revenue_none_count += 1
                logger.warning(
                    "FinMind monthly revenue returned no usable rows for "
                    "stock_id=%s; revenue_yoy remains None",
                    stock_id,
                )
            else:
                revenue_points = build_monthly_revenue_points(
                    revenue_rows, expected_stock_id=stock_id
                )
                revenue_yoy = build_revenue_yoy(
                    target_date=target_date, points=revenue_points
                )
                fundamental_growth_sustained = build_revenue_growth_sustained_signal(
                    target_date=target_date, points=revenue_points
                )
                if revenue_yoy is None:
                    revenue_none_count += 1
                else:
                    revenue_success_count += 1

        except Exception:
            revenue_failure_count += 1
            logger.exception(
                "FinMind monthly-revenue enrichment failed for stock_id=%s; "
                "revenue_yoy remains None",
                stock_id,
            )

        # --- Independent block 4: EPS growth sustained (revision-safe) ---
        # No HTTP call here — TWSE/TPEx's whole-market financial-
        # statement snapshot was already fetched once in run()'s Step
        # 1e, not per-candidate (see this project's earlier discussion
        # of FinMind's per-stock rate-limit constraints; TWSE/TPEx's
        # own OpenAPI endpoints have no such per-stock limit, so
        # fetching once for the whole market up front, like Steps
        # 1a-1d, is strictly better than repeating it per candidate
        # here). Deliberately stored as StockFeatures.eps_growth_sustained
        # on its OWN, not OR-combined into fundamental_growth_sustained
        # here — see that field's own docstring for why the combination
        # belongs at the report-rendering layer instead (Step 15), not
        # this enrichment step.
        eps_growth_sustained = None
        stock_raw_eps_points = raw_eps_by_stock.get(stock_id, [])

        if not stock_raw_eps_points:
            eps_none_count += 1
        else:
            try:
                resolved_points = []
                for raw_point in stock_raw_eps_points:
                    if eps_observation_repository is not None:
                        observation_result = eps_observation_repository.observe(
                            stock_id=raw_point.stock_id,
                            market=candidate.stock.market.value.lower(),
                            fiscal_year=raw_point.fiscal_year,
                            quarter=raw_point.quarter,
                            cumulative_eps=raw_point.cumulative_eps,
                            batch_report_date=raw_point.batch_report_date,
                            first_seen_at=target_date,
                            ingestion_run_id=ingestion_run_id,
                        )
                        first_seen_at = observation_result.observation.first_seen_at
                    else:
                        # DATABASE_URL not configured this run — fall
                        # back to eps_availability_resolver's own
                        # second-priority signal (batch_report_date).
                        # See run()'s "EPS OBSERVATION DB LIFECYCLE"
                        # docstring section.
                        first_seen_at = None

                    resolved_points.append(
                        build_resolved_cumulative_eps_point(
                            raw=raw_point, first_seen_at=first_seen_at
                        )
                    )

                standalone_points = build_standalone_eps_points(
                    cumulative_points=resolved_points
                )
                eps_growth_sustained = build_eps_growth_sustained_signal(
                    target_date=target_date, points=standalone_points
                )
                if eps_growth_sustained is None:
                    eps_none_count += 1
                else:
                    eps_success_count += 1

            except Exception:
                eps_failure_count += 1
                logger.exception(
                    "EPS-growth enrichment failed for stock_id=%s; "
                    "eps_growth_sustained remains None",
                    stock_id,
                )

        # --- Final block: risk assessment (hard exclusion + soft flags) ---
        # Deliberately NOT symmetric with the enrichment blocks above:
        # those fail-soft (leave a factor None, keep the stock). Risk
        # assessment can hard-exclude a stock entirely (disposition/
        # managed status), which is a "should this candidate exist at
        # all" decision, not a "this one factor is missing" decision.
        try:
            one_price = is_one_price_limit_up(
                price=candidate.price, limit_up_price=candidate.limit_up.limit_up_price
            )
            resolved_is_attention, resolved_is_disposition = _resolve_regulatory_flags(
                stock_id=stock_id,
                market=candidate.stock.market,
                regulatory_by_stock=regulatory_by_stock or {},
                twse_attention_ok=twse_attention_ok,
                twse_disposition_ok=twse_disposition_ok,
                tpex_attention_ok=tpex_attention_ok,
                tpex_disposition_ok=tpex_disposition_ok,
            )
            assessment = risk_policy.assess(
                stock_id=stock_id,
                is_attention=resolved_is_attention,
                is_disposition=resolved_is_disposition,
                # No verified TWSE/TPEx source for managed/full-cash-
                # delivery status yet (unlike attention/disposition
                # above) — see app.domain.models.RegulatoryRiskStatus's
                # own docstring for why this field simply doesn't exist
                # there yet, same "known data gap" status as
                # consecutive_limit_up_days below.
                is_managed=None,
                is_ky=is_ky_stock(candidate.stock.stock_name),
                is_one_price_limit_up=one_price,
                # No reliable historical reference-price/limit-up
                # source is wired in yet — see app.domain.risk_inputs's
                # module docstring for why this is not reconstructed
                # from raw closes as a heuristic.
                consecutive_limit_up_days=None,
                return_5d=return_5d,
            )
        except Exception:
            risk_assessment_failure_count += 1
            logger.exception(
                "Risk assessment failed for stock_id=%s; excluding defensively "
                "rather than scoring with unknown risk",
                stock_id,
            )
            continue

        if assessment.is_excluded:
            risk_excluded_count += 1
            logger.info(
                "stock_id=%s excluded by RiskPolicy: %s",
                stock_id,
                assessment.exclusion_reason,
            )
            continue  # this candidate never becomes a StockFeatures

        risk_flags = assessment.risk_flags
        risk_quality_raw = build_risk_quality_raw(assessment)

        if assessment.missing_inputs:
            risk_incomplete_count += 1
        elif risk_flags:
            risk_flagged_count += 1
        else:
            risk_clean_count += 1

        stock_features = StockFeatures(
            stock_id=stock_id,
            turnover=float(today_turnover),
            average_turnover_20d=average_turnover_20d,
            volume_ratio_20d=volume_ratio_20d,
            return_5d=return_5d,
            return_20d=return_20d,
            institutional_net_buy_ratio_5d=institutional_net_buy_ratio_5d,
            institutional_net_buy_3d_positive=institutional_net_buy_3d_positive,
            institutional_data_cutoff=institutional_data_cutoff,
            institutional_detail_10d=institutional_detail_10d,
            chart_data=chart_data,
            technical_low_with_rising_signal=technical_low_with_rising_signal,
            technical_low_first_limit_up_signal=technical_low_first_limit_up_signal,
            revenue_yoy=revenue_yoy,
            fundamental_growth_sustained=fundamental_growth_sustained,
            eps_growth_sustained=eps_growth_sustained,
            risk_quality_raw=risk_quality_raw,
            risk_flags=risk_flags,
            risk_missing_inputs=assessment.missing_inputs,
        )
        features.append(stock_features)

        logger.info(
            "features stock_id=%s turnover=%s avg_turnover_20d=%s "
            "volume_ratio_20d=%s return_5d=%s return_20d=%s "
            "institutional_net_buy_ratio_5d=%s "
            "institutional_net_buy_3d_positive=%s "
            "institutional_data_cutoff_expected=%s "
            "institutional_data_cutoff_confirmed=%s "
            "technical_low_with_rising_signal=%s "
            "technical_low_first_limit_up_signal=%s revenue_yoy=%s "
            "fundamental_growth_sustained=%s eps_growth_sustained=%s "
            "risk_quality_raw=%s risk_flags=%s risk_missing_inputs=%s",
            stock_id,
            stock_features.turnover,
            stock_features.average_turnover_20d,
            stock_features.volume_ratio_20d,
            stock_features.return_5d,
            stock_features.return_20d,
            stock_features.institutional_net_buy_ratio_5d,
            stock_features.institutional_net_buy_3d_positive,
            stock_features.institutional_data_cutoff.expected_as_of_date,
            stock_features.institutional_data_cutoff.confirmed_as_of_date,
            stock_features.technical_low_with_rising_signal,
            stock_features.technical_low_first_limit_up_signal,
            stock_features.revenue_yoy,
            stock_features.fundamental_growth_sustained,
            stock_features.eps_growth_sustained,
            stock_features.risk_quality_raw,
            stock_features.risk_flags,
            stock_features.risk_missing_inputs,
        )

    logger.info(
        "Price-history enrichment: candidates=%d success=%d empty=%d failed=%d",
        len(candidates),
        price_success_count,
        price_empty_count,
        price_failure_count,
    )
    logger.info(
        "Institutional-flow enrichment: candidates=%d success=%d none=%d failed=%d",
        len(candidates),
        institutional_success_count,
        institutional_none_count,
        institutional_failure_count,
    )
    logger.info(
        "Institutional-detail (10 sessions): candidates=%d available=%d",
        len(candidates),
        institutional_detail_count,
    )
    logger.info(
        "Monthly-revenue enrichment: candidates=%d success=%d none=%d failed=%d",
        len(candidates),
        revenue_success_count,
        revenue_none_count,
        revenue_failure_count,
    )
    logger.info(
        "EPS-growth enrichment: candidates=%d success=%d none=%d failed=%d "
        "db_backed=%s",
        len(candidates),
        eps_success_count,
        eps_none_count,
        eps_failure_count,
        eps_observation_repository is not None,
    )
    logger.info(
        "Risk assessment: candidates=%d excluded=%d flagged=%d clean=%d "
        "incomplete=%d assessment_failed=%d",
        len(candidates),
        risk_excluded_count,
        risk_flagged_count,
        risk_clean_count,
        risk_incomplete_count,
        risk_assessment_failure_count,
    )
    return features


def _validate_shared_repository(
    *,
    repository: InMemoryRawPayloadRepository,
    twse_client: TwseClient | None,
    tpex_client: TpexClient | None,
    finmind_client: FinMindClient | None,
    financial_statement_client: FinancialStatementClient | None,
) -> None:
    """
    A caller could pass repository=A but hand run() a client that was
    actually built with a different repository (repository=B). The
    "repository must be provided" guard alone doesn't catch that — it
    only checks that *something* was passed, not that it's the same
    object every injected client is writing snapshots to.
    """
    for name, client in (
        ("twse_client", twse_client),
        ("tpex_client", tpex_client),
        ("finmind_client", finmind_client),
        ("financial_statement_client", financial_statement_client),
    ):
        if client is not None and client.repository is not repository:
            raise ValueError(
                f"{name} was constructed with a different repository than the "
                f"one passed to run(). All injected clients must share the same "
                f"repository instance, or raw-snapshot bookkeeping silently "
                f"splits across repositories."
            )


def _default_news_snapshot_loader(
    stock_ids: Sequence[str],
    report_date: dt.date,
    *,
    database_url: str,
    is_trading_day: Callable[[dt.date], bool],
) -> NewsSnapshot | None:
    # Import inside the guarded call: an optional news-module import error
    # must not prevent the quantitative job from starting.
    from app.news.runtime import load_news_snapshot_non_fatal

    return load_news_snapshot_non_fatal(
        stock_ids,
        report_date,
        database_url=database_url,
        is_trading_day=is_trading_day,
    )


# (stock_ids, report_date) -> snapshot, or None when it cannot be built.
NewsSnapshotLoader = Callable[[Sequence[str], dt.date], "NewsSnapshot | None"]


def _load_news_snapshot_safely(
    loader: NewsSnapshotLoader, stock_ids: list[str], report_date: dt.date
) -> NewsSnapshot | None:
    """Call the loader; whatever it does, the ranking job carries on.

    The default loader already catches everything.  This second layer exists
    because an injected loader (or a future one) may not, and because the
    cost of being wrong is a missing quantitative report.
    """
    if not stock_ids:
        return None
    try:
        return loader(stock_ids, report_date)
    except Exception as exc:  # noqa: BLE001 - news is optional
        logger.error(
            "news_snapshot_failed report_date=%s stocks=%d error_type=%s (loader raised)",
            report_date,
            len(stock_ids),
            type(exc).__name__,
        )
        return None


def news_display_enabled() -> bool:
    """NEWS_FOCUS_DISPLAY=off|false|0|no switches the 近期焦點 block off."""
    value = os.environ.get("NEWS_FOCUS_DISPLAY", "on").strip().lower()
    return value not in {"off", "false", "0", "no"}


def _build_news_views_safely(
    snapshot: NewsSnapshot | None,
    stock_ids: Sequence[str],
    report_date: dt.date,
) -> dict[str, NewsFocusView] | None:
    """Render all requested stocks; only the explicit off switch hides the block."""
    if not news_display_enabled():
        logger.info("news_focus_display=off: no 近期焦點 block in this report")
        return None
    try:
        if snapshot is not None and snapshot.report_date != report_date:
            logger.warning("news_snapshot_date_mismatch report_date=%s", report_date)
            snapshot = None
        return build_news_views(
            snapshot, stock_ids, data_through=report_date - dt.timedelta(days=1)
        )
    except Exception as exc:  # noqa: BLE001 - news must never fail the report
        logger.error(
            "news_view_failed report_date=%s error_type=%s",
            report_date,
            type(exc).__name__,
        )
        from app.reports.news_view import NewsFocusStatus

        return {
            stock_id: NewsFocusView(NewsFocusStatus.DATA_UNAVAILABLE)
            for stock_id in stock_ids
        }


def build_outbound_messages(
    *,
    report_stocks: list,
    report_messages: list[str],
    target_date: dt.date,
    chart_uploader: ChartImageUploader | None,
) -> tuple[list[OutboundMessage], str]:
    """The messages to deliver and the message_version they go out under.

    Qualified stocks -> a one-line headline text, then the Flex carousel(s)
    (flex-v5). Anything that stops the
    carousel from being built -> the plain-text report (text-v17). A
    stock-level chart problem never gets here: prepare_chart_heroes only
    drops that stock's hero image. No qualified stock -> the text
    "nothing today" report, as before.
    """
    text_messages = [OutboundMessage.text(text) for text in report_messages]
    if not report_stocks:
        return text_messages, TEXT_MESSAGE_VERSION

    try:
        uploader = (
            chart_uploader if chart_uploader is not None else build_uploader_from_env()
        )
        hero_urls = prepare_chart_heroes(
            report_stocks, trading_date=target_date, uploader=uploader
        )
        detail_urls = prepare_institutional_detail_links(
            report_stocks, trading_date=target_date, uploader=uploader
        )
        carousels = build_flex_carousels(
            report_stocks,
            trading_date=target_date,
            hero_urls=hero_urls,
            detail_urls=detail_urls,
        )
        flex_messages = [
            OutboundMessage.flex(
                alt_text=carousel.alt_text,
                contents=carousel.contents,
                fingerprint=carousel.fingerprint,
            )
            for carousel in carousels
        ]
    except Exception:  # noqa: BLE001 - any failure -> text report, never no report
        logger.exception(
            "flex_build_failed report_date=%s stock_count=%d",
            target_date,
            len(report_stocks),
        )
        return text_messages, TEXT_MESSAGE_VERSION
    headline = OutboundMessage.text(build_alt_text(target_date, len(report_stocks)))
    return [headline, *flex_messages], MESSAGE_VERSION


def run(
    *,
    repository: InMemoryRawPayloadRepository | None = None,
    twse_client: TwseClient | None = None,
    tpex_client: TpexClient | None = None,
    finmind_client: FinMindClient | None = None,
    financial_statement_client: FinancialStatementClient | None = None,
    eps_observation_repository: EpsObservationRepository | None = None,
    delivery_repository: DeliveryRepository | None = None,
    line_client: LineMessagingClient | None = None,
    chart_uploader: ChartImageUploader | None = None,
    news_snapshot_loader: NewsSnapshotLoader | None = None,
) -> int:
    if (
        twse_client is not None
        or tpex_client is not None
        or finmind_client is not None
        or financial_statement_client is not None
    ) and repository is None:
        raise ValueError(
            "repository must be provided whenever twse_client, tpex_client, "
            "finmind_client, or financial_statement_client is injected, "
            "otherwise raw-snapshot bookkeeping (the 'raw snapshots' count in "
            "the completion log) can silently under-count. Pass all injected "
            "clients together with repository, or none of them for "
            "production behavior."
        )

    if repository is not None:
        _validate_shared_repository(
            repository=repository,
            twse_client=twse_client,
            tpex_client=tpex_client,
            finmind_client=finmind_client,
            financial_statement_client=financial_statement_client,
        )

    target_date = resolve_target_date()
    calendar = TradingCalendar()  # production should use the DB-backed trading_calendar

    if news_snapshot_loader is None:
        # Read at call time so a test (or a workflow) can change the
        # environment; DATABASE_URL may be empty, which skips the step.
        news_snapshot_loader = functools.partial(
            _default_news_snapshot_loader,
            database_url=os.environ.get("DATABASE_URL", "").strip(),
            is_trading_day=calendar.is_trading_day,
        )

    if not calendar.is_covered(target_date):
        logger.warning(
            "trading_calendar_not_covered target_date=%s: the built-in holiday "
            "table ends %s, so only weekends are known to be closed; extend "
            "app/ingestion/market_holidays.py",
            target_date,
            COVERED_THROUGH,
        )

    if not calendar.is_trading_day(target_date):
        logger.info("SKIPPED_NON_TRADING_DAY: %s", target_date)
        return 0

    ingestion_run_id = new_ingestion_run_id()
    logger.info("ingestion_run_id=%s target_date=%s", ingestion_run_id, target_date)

    # One repository per ingestion run — production uses this same
    # repository for all providers so every raw source snapshot
    # belonging to the run is collected together. NOTE: this is a
    # SEPARATE, still-provisional (in-memory) concern from the EPS
    # observation DB session set up below — see this module's "EPS
    # OBSERVATION DB LIFECYCLE" docstring section for why the two are
    # deliberately not unified in this checkpoint.
    repo = repository or InMemoryRawPayloadRepository()

    if twse_client is None:
        twse_client = TwseClient(repo)

    if tpex_client is None:
        tpex_client = TpexClient(repo)

    if financial_statement_client is None:
        financial_statement_client = FinancialStatementClient(repo)

    if finmind_client is None:
        api_token = os.environ.get("FINMIND_TOKEN", "").strip()
        if not api_token:
            logger.error("FINMIND_TOKEN not set")
            return 1
        finmind_client = FinMindClient(repo, api_token=api_token)

    # --- EPS observation DB lifecycle setup (see module docstring) ---
    # Deliberately happens early (before any early-return branch below
    # would otherwise skip it) so that eps_engine/eps_session are
    # always defined for the cleanup at the bottom of this function,
    # regardless of which return path is taken.
    eps_engine = None
    eps_session = None
    if eps_observation_repository is None:
        database_url = os.environ.get("DATABASE_URL", "").strip()
        if not database_url:
            logger.warning(
                "DATABASE_URL not set — EPS growth signal will be computed "
                "without first_seen_at persistence this run. This is NOT a "
                "look-ahead-safety regression: eps_availability_resolver "
                "falls back to batch_report_date, its own designed second-"
                "priority signal (a real, observed date), never a "
                "synthetic one — see build_stock_features()'s docstring."
            )
        else:
            try:
                eps_engine = create_engine(database_url)
                ensure_eps_observation_tables(eps_engine)
                eps_session = Session(eps_engine)
                eps_session.add(
                    IngestionRun(
                        ingestion_run_id=ingestion_run_id,
                        target_date=target_date,
                        started_at=dt.datetime.now(dt.timezone.utc),
                        status="RUNNING",
                    )
                )
                eps_session.commit()
                eps_observation_repository = EpsObservationRepository(eps_session)
            except Exception:
                # Non-fatal: same reasoning as the DATABASE_URL-not-set
                # branch above — EPS growth degrades gracefully to the
                # batch_report_date fallback rather than failing the
                # whole run over a DB connectivity problem for a
                # display/scoring-additive signal.
                logger.exception(
                    "EPS observation DB setup failed — EPS growth signal will "
                    "fall back to batch_report_date for this run (see above)"
                )
                if eps_session is not None:
                    eps_session.close()
                if eps_engine is not None:
                    eps_engine.dispose()
                eps_engine = None
                eps_session = None
                eps_observation_repository = None

    try:
        return _run_pipeline(
            repo=repo,
            twse_client=twse_client,
            tpex_client=tpex_client,
            finmind_client=finmind_client,
            financial_statement_client=financial_statement_client,
            eps_observation_repository=eps_observation_repository,
            delivery_repository=delivery_repository,
            line_client=line_client,
            chart_uploader=chart_uploader,
            news_snapshot_loader=news_snapshot_loader,
            target_date=target_date,
            ingestion_run_id=ingestion_run_id,
        )
    finally:
        if eps_session is not None:
            eps_session.close()
        if eps_engine is not None:
            eps_engine.dispose()


def _run_pipeline(
    *,
    repo: InMemoryRawPayloadRepository,
    twse_client: TwseClient,
    tpex_client: TpexClient,
    finmind_client: FinMindClient,
    financial_statement_client: FinancialStatementClient,
    eps_observation_repository: EpsObservationRepository | None,
    delivery_repository: DeliveryRepository | None,
    line_client: LineMessagingClient | None,
    chart_uploader: ChartImageUploader | None,
    news_snapshot_loader: NewsSnapshotLoader,
    target_date: dt.date,
    ingestion_run_id: str,
) -> int:
    """
    The actual pipeline body, factored out of run() so that run()
    itself can guarantee the EPS observation Session/engine (if any)
    are always closed via a single try/finally, regardless of which of
    this function's several early `return` statements is hit.
    """
    # --- Step 1a: today's whole-market price data from TWSE ---
    try:
        twse_price_payload = twse_client.fetch_daily_price(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
    except Exception:
        logger.exception("TWSE fetch_daily_price failed")
        return 1

    if not isinstance(twse_price_payload.raw_payload, str):
        logger.error(
            "TWSE STOCK_DAY_ALL returned unexpected raw payload type: %s",
            type(twse_price_payload.raw_payload).__name__,
        )
        return 1

    twse_rows = parse_stock_day_all_csv(twse_price_payload.raw_payload)

    if not twse_rows:
        logger.warning(
            "WAITING_FOR_DATA: TWSE returned no usable STOCK_DAY_ALL rows for %s",
            target_date,
        )
        return 2

    twse_reported_dates = {
        twse_roc_date_to_gregorian(row.get("日期", "")) for row in twse_rows
    }
    twse_reported_dates.discard(None)

    if target_date not in twse_reported_dates:
        logger.warning(
            "WAITING_FOR_DATA: TWSE has not returned price data for %s yet "
            "(reported_dates=%s; target_date may also be a past date this "
            "endpoint cannot serve)",
            target_date,
            sorted(twse_reported_dates),
        )
        return 2

    logger.info(
        "TWSE source ready: rows=%d reported_dates=%s",
        len(twse_rows),
        sorted(twse_reported_dates),
    )

    # --- Step 1b: today's whole-market price data from TPEx ---
    try:
        tpex_price_payload = tpex_client.fetch_daily_price(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
    except Exception:
        logger.exception("TPEx fetch_daily_price failed")
        return 1

    if not isinstance(tpex_price_payload.raw_payload, list):
        logger.error(
            "TPEx daily close quotes returned unexpected raw payload type: %s",
            type(tpex_price_payload.raw_payload).__name__,
        )
        return 1

    tpex_rows = [row for row in tpex_price_payload.raw_payload if isinstance(row, dict)]

    if not tpex_rows:
        logger.warning(
            "WAITING_FOR_DATA: TPEx returned no usable daily close quote rows for %s",
            target_date,
        )
        return 2

    tpex_reported_dates = {
        tpex_roc_date_to_gregorian(row.get("Date", "")) for row in tpex_rows
    }
    tpex_reported_dates.discard(None)

    if target_date not in tpex_reported_dates:
        logger.warning(
            "WAITING_FOR_DATA: TPEx has not returned price data for %s yet "
            "(reported_dates=%s; target_date may also be a past date this "
            "endpoint cannot serve)",
            target_date,
            sorted(tpex_reported_dates),
        )
        return 2

    logger.info(
        "TPEx source ready: rows=%d reported_dates=%s",
        len(tpex_rows),
        sorted(tpex_reported_dates),
    )

    # --- Step 1c: today's whole-market P/E valuation snapshot (TWSE + TPEx) ---
    # Fetched at the same "whole-market snapshot" tier as Steps 1a/1b, not
    # deferred until after CandidateBuilder — TWSE/TPEx's valuation open
    # data returns the WHOLE market in a single call, just like their price
    # data, so there's no rate-limit reason to wait. The P/E hard filter
    # itself is applied later, at Step 4.5, right after CandidateBuilder and
    # before the per-candidate FinMind enrichment it's meant to protect.
    #
    # Date handling — DIFFERENT from Steps 1a/1b's strict-equality check:
    # confirmed via a real dry run that BWIBBU_ALL / peratio_analysis lag
    # one or more calendar days behind their price-endpoint counterparts
    # (P/E depends on data that isn't finalized as fast as a closing
    # price). build_twse_valuations/build_tpex_valuations use "newest
    # available date <= target_date" instead of requiring an exact match
    # — see valuation_mapper.py's module docstring for the full reasoning.
    #
    # Failure policy (deliberately stricter than a per-stock gap): if
    # either whole-market valuation source can't be fetched or parsed at
    # all, this is treated the same as a TWSE/TPEx price-data failure —
    # fail the whole run rather than silently publish a ranking that only
    # partially checked the P/E eligibility rule against some candidates.
    # A single candidate with no valuation record is a different, much
    # narrower case (handled per-stock by app.domain.valuation_filter).
    try:
        twse_valuation_payload = twse_client.fetch_valuation(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
    except Exception:
        logger.exception("TWSE fetch_valuation failed")
        return 1

    if not isinstance(twse_valuation_payload.raw_payload, list):
        logger.error(
            "TWSE BWIBBU_ALL returned unexpected raw payload type: %s",
            type(twse_valuation_payload.raw_payload).__name__,
        )
        return 1

    twse_valuation_rows = [
        row for row in twse_valuation_payload.raw_payload if isinstance(row, dict)
    ]
    twse_valuations = build_twse_valuations(
        target_date=target_date, rows=twse_valuation_rows
    )

    if not twse_valuations:
        logger.warning(
            "WAITING_FOR_DATA: TWSE BWIBBU_ALL returned no usable valuation rows "
            "at or before %s (raw rows=%d) — P/E cannot be verified for any "
            "TWSE candidate today, so no ranking will be published rather "
            "than one that silently skipped every TWSE stock's eligibility "
            "check",
            target_date,
            len(twse_valuation_rows),
        )
        return 2

    try:
        tpex_valuation_payload = tpex_client.fetch_valuation(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
    except Exception:
        logger.exception("TPEx fetch_valuation failed")
        return 1

    if not isinstance(tpex_valuation_payload.raw_payload, list):
        logger.error(
            "TPEx tpex_mainboard_peratio_analysis returned unexpected raw "
            "payload type: %s",
            type(tpex_valuation_payload.raw_payload).__name__,
        )
        return 1

    tpex_valuation_rows = [
        row for row in tpex_valuation_payload.raw_payload if isinstance(row, dict)
    ]
    tpex_valuations = build_tpex_valuations(
        target_date=target_date, rows=tpex_valuation_rows
    )

    if not tpex_valuations:
        logger.warning(
            "WAITING_FOR_DATA: TPEx tpex_mainboard_peratio_analysis returned "
            "no usable valuation rows at or before %s (raw rows=%d) — same "
            "policy as the TWSE valuation check above",
            target_date,
            len(tpex_valuation_rows),
        )
        return 2

    valuations_by_stock: dict[str, StockValuation] = {
        valuation.stock_id: valuation
        for valuation in [*twse_valuations, *tpex_valuations]
    }

    # Valuation snapshot dates may lag behind target_date by a day or
    # two (P/E depends on data that isn't finalized as fast as a
    # closing price — see valuation_mapper's module docstring for why
    # a short lag is accepted rather than rejected). A SHORT lag is
    # expected and fine; an implausibly LONG one is a different
    # problem — likely a genuinely broken/stalled source, not just
    # running a day behind schedule — and must not be silently
    # accepted just because build_twse_valuations/build_tpex_valuations
    # found *some* date <= target_date.
    twse_valuation_date = twse_valuations[0].trading_date
    tpex_valuation_date = tpex_valuations[0].trading_date
    twse_valuation_staleness_days = (target_date - twse_valuation_date).days
    tpex_valuation_staleness_days = (target_date - tpex_valuation_date).days

    if twse_valuation_staleness_days > MAXIMUM_VALUATION_STALENESS_DAYS:
        logger.warning(
            "WAITING_FOR_DATA: TWSE BWIBBU_ALL's newest available date %s "
            "is %dd behind target_date %s, exceeding "
            "MAXIMUM_VALUATION_STALENESS_DAYS=%d — treated as a stalled "
            "source, not merely a short expected lag",
            twse_valuation_date,
            twse_valuation_staleness_days,
            target_date,
            MAXIMUM_VALUATION_STALENESS_DAYS,
        )
        return 2

    if tpex_valuation_staleness_days > MAXIMUM_VALUATION_STALENESS_DAYS:
        logger.warning(
            "WAITING_FOR_DATA: TPEx tpex_mainboard_peratio_analysis's newest "
            "available date %s is %dd behind target_date %s, exceeding "
            "MAXIMUM_VALUATION_STALENESS_DAYS=%d — same policy as the TWSE "
            "valuation check above",
            tpex_valuation_date,
            tpex_valuation_staleness_days,
            target_date,
            MAXIMUM_VALUATION_STALENESS_DAYS,
        )
        return 2

    logger.info(
        "Valuation snapshot ready: twse=%d (as of %s, %dd before target) "
        "tpex=%d (as of %s, %dd before target) merged=%d",
        len(twse_valuations),
        twse_valuation_date,
        twse_valuation_staleness_days,
        len(tpex_valuations),
        tpex_valuation_date,
        tpex_valuation_staleness_days,
        len(valuations_by_stock),
    )

    # --- Step 1d: official regulatory risk data (attention/disposition) ---
    # TWSE + TPEx, whole-market. UNLIKE Step 1c's valuation snapshot, a
    # failure fetching or parsing any ONE of these four sources does NOT
    # fail the whole run — this data is display-only in rule-v1.2.0
    # (RiskPolicy defaults to NOT excluding on it; see
    # RiskPolicyConfig.allow_disposition_stock's own docstring), so there
    # is no "cannot verify eligibility" reason to block the pipeline the
    # way Step 1c's P/E check does. Per this feature's own requirement
    # ("資料抓不到時要標 Unknown，不能因為 API 失敗就當成不是注意股"): a
    # failed source just means every candidate on THAT MARKET's
    # is_attention/is_disposition stays None (unconfirmed) rather than
    # being assumed False — see _resolve_regulatory_flags below, which is
    # the only place that distinction is actually enforced.
    twse_attention_by_stock: dict[str, RegulatoryRiskStatus] = {}
    twse_attention_ok = False
    try:
        twse_attention_payload = twse_client.fetch_attention(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
        twse_attention_by_stock = build_twse_attention_statuses(
            target_date=target_date, html_text=twse_attention_payload.raw_payload
        )
        twse_attention_ok = True
    except Exception:
        logger.exception(
            "TWSE announcement/notice fetch/parse failed — is_attention "
            "will be Unknown for every TWSE candidate this run, not "
            "assumed False"
        )

    twse_disposition_by_stock: dict[str, RegulatoryRiskStatus] = {}
    twse_disposition_ok = False
    try:
        twse_disposition_payload = twse_client.fetch_disposition(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
        twse_disposition_by_stock = build_twse_disposition_statuses(
            target_date=target_date, html_text=twse_disposition_payload.raw_payload
        )
        twse_disposition_ok = True
    except Exception:
        logger.exception(
            "TWSE announcement/punish fetch/parse failed — is_disposition "
            "will be Unknown for every TWSE candidate this run, not "
            "assumed False"
        )

    tpex_attention_by_stock: dict[str, RegulatoryRiskStatus] = {}
    tpex_attention_ok = False
    try:
        tpex_attention_payload = tpex_client.fetch_attention(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
        tpex_attention_by_stock = build_tpex_attention_statuses(
            target_date=target_date, payload=tpex_attention_payload.raw_payload
        )
        tpex_attention_ok = True
    except Exception:
        logger.exception(
            "TPEx bulletin/attention fetch/parse failed — is_attention "
            "will be Unknown for every TPEx candidate this run, not "
            "assumed False"
        )

    tpex_disposition_by_stock: dict[str, RegulatoryRiskStatus] = {}
    tpex_disposition_ok = False
    try:
        tpex_disposition_payload = tpex_client.fetch_disposition(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
        tpex_disposition_by_stock = build_tpex_disposition_statuses(
            target_date=target_date, payload=tpex_disposition_payload.raw_payload
        )
        tpex_disposition_ok = True
    except Exception:
        logger.exception(
            "TPEx bulletin/disposal fetch/parse failed — is_disposition "
            "will be Unknown for every TPEx candidate this run, not "
            "assumed False"
        )

    # OR-merge: a stock can appear in both an attention hit and a
    # disposition hit (from the same market) — combine into one
    # RegulatoryRiskStatus per stock_id rather than letting the later
    # source's dict silently overwrite the earlier one's fields. A given
    # stock_id is only ever produced by ONE market's mappers (TWSE and
    # TPEx list disjoint stock_ids), so cross-market collisions can't
    # happen here — only attention-vs-disposition, within the same market.
    regulatory_by_stock: dict[str, RegulatoryRiskStatus] = {}
    for source_dict in (
        twse_attention_by_stock,
        twse_disposition_by_stock,
        tpex_attention_by_stock,
        tpex_disposition_by_stock,
    ):
        for stock_id, status in source_dict.items():
            existing = regulatory_by_stock.get(stock_id)
            regulatory_by_stock[stock_id] = (
                status
                if existing is None
                else _merge_regulatory_status(existing, status)
            )

    logger.info(
        "Regulatory risk snapshot: twse_attention_ok=%s(%d) "
        "twse_disposition_ok=%s(%d) tpex_attention_ok=%s(%d) "
        "tpex_disposition_ok=%s(%d) merged=%d",
        twse_attention_ok,
        len(twse_attention_by_stock),
        twse_disposition_ok,
        len(twse_disposition_by_stock),
        tpex_attention_ok,
        len(tpex_attention_by_stock),
        tpex_disposition_ok,
        len(tpex_disposition_by_stock),
        len(regulatory_by_stock),
    )

    # --- Step 1e: whole-market EPS financial-statement snapshot (TWSE + TPEx) ---
    # Same non-fatal failure policy as Step 1d above, NOT Step 1c's
    # hard-fail policy — see this module's docstring "KNOWN LIMITATIONS"
    # entry for why: EPS growth is a display/scoring-additive signal, not
    # an eligibility gate, so a fetch/parse failure here just leaves every
    # candidate's eps_growth_sustained None for this run (via
    # raw_eps_by_stock.get(stock_id, []) coming back empty in
    # build_stock_features), never a reason to abort the whole ranking.
    raw_eps_points: list[RawCumulativeEps] = []

    twse_eps_ok = False
    try:
        twse_fs_payload = financial_statement_client.fetch_twse_financial_statement(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
        twse_fs_rows = parse_twse_json_rows(twse_fs_payload.raw_payload)
        raw_eps_points.extend(build_raw_cumulative_eps_points(rows=twse_fs_rows))
        twse_eps_ok = True
    except Exception:
        logger.exception(
            "TWSE t187ap06_L_ci fetch/parse failed — eps_growth_sustained "
            "will be None for every TWSE candidate this run, not assumed "
            "unavailable-forever"
        )

    tpex_eps_ok = False
    try:
        tpex_fs_payload = financial_statement_client.fetch_tpex_financial_statement(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
        tpex_fs_rows = parse_tpex_csv_rows(tpex_fs_payload.raw_payload)
        raw_eps_points.extend(build_raw_cumulative_eps_points(rows=tpex_fs_rows))
        tpex_eps_ok = True
    except Exception:
        logger.exception(
            "TPEx t187ap06_O_ci fetch/parse failed — eps_growth_sustained "
            "will be None for every TPEx candidate this run, not assumed "
            "unavailable-forever"
        )

    raw_eps_by_stock: dict[str, list[RawCumulativeEps]] = {}
    for point in raw_eps_points:
        raw_eps_by_stock.setdefault(point.stock_id, []).append(point)

    logger.info(
        "EPS financial-statement snapshot: twse_ok=%s tpex_ok=%s "
        "raw_points=%d distinct_stocks=%d",
        twse_eps_ok,
        tpex_eps_ok,
        len(raw_eps_points),
        len(raw_eps_by_stock),
    )

    # --- Step 2: stock master reference data from FinMind ---
    try:
        stock_info_payload = finmind_client.fetch_stock_info(
            ingestion_run_id=ingestion_run_id, target_date=target_date
        )
    except Exception:
        logger.exception("FinMind fetch_stock_info failed")
        return 1

    stock_info_rows = extract_data_rows(stock_info_payload)
    if not stock_info_rows:
        logger.error("TaiwanStockInfo returned no usable rows")
        return 1

    logger.info("FinMind stock info ready: rows=%d", len(stock_info_rows))

    # --- Step 3: map source rows into domain models ---
    stock_master = build_stock_master(stock_info_rows)
    twse_daily_prices = build_twse_daily_prices(target_date=target_date, rows=twse_rows)
    tpex_daily_prices = build_tpex_daily_prices(target_date=target_date, rows=tpex_rows)

    if not twse_daily_prices:
        logger.warning(
            "WAITING_FOR_DATA: TWSE mapper produced zero DailyPrice records for %s "
            "even though raw rows were present — treating as not-ready rather than "
            "silently proceeding with a TPEx-only pool",
            target_date,
        )
        return 2

    if not tpex_daily_prices:
        logger.warning(
            "WAITING_FOR_DATA: TPEx mapper produced zero DailyPrice records for %s "
            "even though raw rows were present — treating as not-ready rather than "
            "silently proceeding with a TWSE-only pool",
            target_date,
        )
        return 2

    daily_prices = twse_daily_prices + tpex_daily_prices

    logger.info(
        "mapped stock_master=%d daily_prices=%d (twse=%d, tpex=%d)",
        len(stock_master),
        len(daily_prices),
        len(twse_daily_prices),
        len(tpex_daily_prices),
    )

    if not stock_master:
        logger.error("FinMind mapper produced no StockMaster records")
        return 1

    # --- Step 4: candidate pool (whole market: TWSE + TPEx) ---
    candidate_builder = CandidateBuilder(
        minimum_turnover=MINIMUM_TURNOVER, maximum_candidates=MAXIMUM_CANDIDATES
    )
    candidates = candidate_builder.build(list(stock_master.values()), daily_prices)
    log_candidates(candidates)

    # --- Step 4.5: P/E ratio eligibility filter (0 < P/E <= MAXIMUM_PE_RATIO) ---
    # Deliberately BEFORE Step 5's FinMind enrichment, not after — a
    # candidate that fails this filter never costs a FinMind API call for
    # price history / institutional flow / monthly revenue. This is an
    # eligibility rule, not a scoring factor (see
    # app.domain.valuation_filter's module docstring for why it's kept out
    # of app.domain.scoring's FACTOR_WEIGHTS entirely).
    candidate_count_before_pe_filter = len(candidates)
    candidates = filter_candidates_by_pe(
        candidates,
        valuations_by_stock,
        maximum_pe_ratio=MAXIMUM_PE_RATIO,
    )
    logger.info(
        "P/E eligibility filter: before=%d after=%d maximum_pe_ratio=%s",
        candidate_count_before_pe_filter,
        len(candidates),
        MAXIMUM_PE_RATIO,
    )

    # --- Step 5: per-candidate enrichment (price history + institutional flow + monthly revenue + EPS growth + risk) ---
    risk_policy = RiskPolicy()  # matches config/strategy-v1.yaml by hand for now
    features = build_stock_features(
        candidates=candidates,
        target_date=target_date,
        finmind_client=finmind_client,
        ingestion_run_id=ingestion_run_id,
        risk_policy=risk_policy,
        regulatory_by_stock=regulatory_by_stock,
        twse_attention_ok=twse_attention_ok,
        twse_disposition_ok=twse_disposition_ok,
        tpex_attention_ok=tpex_attention_ok,
        tpex_disposition_ok=tpex_disposition_ok,
        raw_eps_by_stock=raw_eps_by_stock,
        eps_observation_repository=eps_observation_repository,
    )
    logger.info(
        "Built StockFeatures for %d of %d candidates after RiskPolicy",
        len(features),
        len(candidates),
    )

    # --- Step 6: multi-factor scoring + Top N (manual-review checkpoint) ---
    # Deliberately stops here: no report rendering, no LINE delivery.
    # See log_top_ranked()'s docstring for why the full factor breakdown
    # is logged rather than just the final score.
    scored = score_candidates(features)
    logger.info("Scored %d StockFeatures", len(scored))

    turnover_by_stock = {f.stock_id: f.turnover for f in features}
    minimum_data_completeness = risk_policy.config.minimum_data_completeness

    eligible_count = sum(
        1 for stock in scored if stock.data_completeness >= minimum_data_completeness
    )

    top_ranked = select_top_n(
        scored,
        turnover_by_stock,
        limit=RANKING_LIMIT,
        minimum_data_completeness=minimum_data_completeness,
    )

    logger.info(
        "Scoring eligibility: scored=%d eligible=%d minimum_data_completeness=%.0f%%",
        len(scored),
        eligible_count,
        minimum_data_completeness * 100,
    )
    log_top_ranked(top_ranked, stock_master)

    # --- Step 6.5: recent-focus news snapshot (display only) ---
    # Looks up official announcements for the stocks that will be reported.
    # It runs after ranking is final, uses its own database engine and never
    # raises (any failure is logged and becomes None). Its result is NOT
    # passed to scoring, ranking or Top N; it only feeds the 近期焦點 block of
    # the report below, where None / a missing answer is shown as
    # "資料暫時無法確認", never as "no news".
    news_snapshot = _load_news_snapshot_safely(
        news_snapshot_loader,
        [stock.stock_id for stock in top_ranked],
        target_date,
    )

    # --- Step 7: report rendering (shared by dry-run preview and live delivery) ---
    report_dry_run = env_flag("REPORT_DRY_RUN")
    line_delivery_mode = os.environ.get("LINE_DELIVERY_MODE", "off").strip().lower()

    if report_dry_run:
        if line_delivery_mode != "off":
            logger.warning("REPORT_DRY_RUN=true: LINE delivery forced off")
        line_delivery_mode = "off"

    if line_delivery_mode not in {"off", "push", "broadcast"}:
        logger.error(
            "Invalid LINE_DELIVERY_MODE=%r; expected off, push, or broadcast",
            line_delivery_mode,
        )
        return 1

    line_live_delivery = line_delivery_mode != "off"
    report_messages: list[str] = []

    if report_dry_run or line_live_delivery:
        candidates_by_stock_id = {
            candidate.stock.stock_id: candidate for candidate in candidates
        }
        features_by_stock_id = {feature.stock_id: feature for feature in features}
        report_stocks = build_report_stocks(
            ranked_stocks=top_ranked,
            stock_master=stock_master,
            candidates=candidates_by_stock_id,
            features_by_stock=features_by_stock_id,
            regulatory_by_stock=regulatory_by_stock,
            news_by_stock=_build_news_views_safely(
                news_snapshot,
                [stock.stock_id for stock in top_ranked],
                target_date,
            ),
        )

        # IMPORTANT: must stay deterministic for same-day idempotent
        # reruns — see DATA_UPDATED_LABEL's definition above.
        data_updated_at = DATA_UPDATED_LABEL

        if report_stocks:
            report_messages = render_daily_report_messages(
                trading_date=target_date,
                data_updated_at=data_updated_at,
                # candidate_count_before_pe_filter, not len(candidates):
                # `candidates` was reassigned in Step 4.5 to the P/E-
                # eligible subset, so len(candidates) here would report
                # the POST-filter count under a label ("進入候選池")
                # that means "entered CandidateBuilder's pool" — using
                # it would silently redefine what this field measures.
                candidate_count=candidate_count_before_pe_filter,
                eligible_count=eligible_count,
                strategy_version=STRATEGY_VERSION,
                ranked_stocks=report_stocks,
                ranking_limit=RANKING_LIMIT,
            )
        else:
            report_messages = [
                render_no_qualified_stock_report(
                    trading_date=target_date,
                    data_updated_at=data_updated_at,
                    candidate_count=candidate_count_before_pe_filter,
                    strategy_version=STRATEGY_VERSION,
                    ranking_limit=RANKING_LIMIT,
                )
            ]

    if report_dry_run:
        assert report_messages

        print()
        for index, message in enumerate(report_messages, start=1):
            print("=" * 72)
            print(f"REPORT_DRY_RUN preview {index}/{len(report_messages)}")
            print("NOT sent to LINE / NOT written to delivery DB")
            print("=" * 72)
            print(message)
            print("=" * 72)
            print(
                f"UTF-16 length: {utf16_length(message)} / {MAX_LINE_TEXT_UTF16_UNITS}"
            )
            print("=" * 72)
            print()

        # The text above is what production sends only as the FALLBACK
        # (or when no stock qualified). The default message is the Flex
        # carousel: preview it locally (PNG + JSON files; no upload, no
        # LINE call). Never raises.
        run_flex_preview(report_stocks, trading_date=target_date)

    # --- Step 8: LINE live delivery (real side effect — opt-in only) ---
    # off       -> no LINE call, no DB write (default)
    # push      -> send to ONE target (LINE_TARGET_ID) — for testing a
    #              report-format change without notifying every
    #              subscriber
    # broadcast -> send to ALL friends of this Official Account — the
    #              real daily delivery to family/subscribers
    if line_live_delivery:
        assert report_messages

        target_id: str | None = None
        if line_delivery_mode == "push":
            target_id = os.environ.get("LINE_TARGET_ID", "").strip()
            if not target_id:
                logger.error("LINE_DELIVERY_MODE=push requires LINE_TARGET_ID")
                return 1

        if line_client is None:
            channel_access_token = os.environ.get(
                "LINE_CHANNEL_ACCESS_TOKEN", ""
            ).strip()
            if not channel_access_token:
                logger.error(
                    "LINE_DELIVERY_MODE=%s is enabled but "
                    "LINE_CHANNEL_ACCESS_TOKEN is missing",
                    line_delivery_mode,
                )
                return 1
            line_client = LineMessagingClient(channel_access_token=channel_access_token)

        outbound_messages, delivery_message_version = build_outbound_messages(
            report_stocks=report_stocks,
            report_messages=report_messages,
            target_date=target_date,
            chart_uploader=chart_uploader,
        )

        def _run_delivery(service: DeliveryService) -> list[str]:
            if line_delivery_mode == "push":
                return service.deliver_messages(
                    trading_date=target_date,
                    strategy_version=STRATEGY_VERSION,
                    target_id=target_id,
                    message_version=delivery_message_version,
                    messages=outbound_messages,
                )
            return service.deliver_broadcast_messages(
                trading_date=target_date,
                strategy_version=STRATEGY_VERSION,
                message_version=delivery_message_version,
                messages=outbound_messages,
            )

        try:
            if delivery_repository is not None:
                # Injected (e.g. by a test) — ownership of the
                # session's lifecycle belongs to the caller, not to
                # this function. Do not close it here.
                delivery_service = DeliveryService(
                    repository=delivery_repository, line_client=line_client
                )
                delivery_results = _run_delivery(delivery_service)
            else:
                database_url = os.environ.get("DATABASE_URL", "").strip()
                if not database_url:
                    logger.error(
                        "LINE_DELIVERY_MODE=%s is enabled but DATABASE_URL is missing",
                        line_delivery_mode,
                    )
                    return 1

                engine = create_engine(database_url)
                try:
                    ensure_delivery_table(engine)
                    with Session(engine) as session:
                        delivery_service = DeliveryService(
                            repository=DeliveryRepository(session),
                            line_client=line_client,
                        )
                        delivery_results = _run_delivery(delivery_service)
                finally:
                    engine.dispose()
        except Exception:
            logger.exception(
                "line_send_failed report_date=%s delivery_mode=%s "
                "strategy_version=%s message_version=%s",
                target_date,
                line_delivery_mode,
                STRATEGY_VERSION,
                delivery_message_version,
            )
            return 1

        logger.info(
            "LINE delivery mode=%s result=%s trading_date=%s strategy_version=%s "
            "message_version=%s parts=%d",
            line_delivery_mode,
            ", ".join(delivery_results),
            target_date,
            STRATEGY_VERSION,
            delivery_message_version,
            len(outbound_messages),
        )

    logger.info(
        "Provisional pipeline complete: %d raw snapshots, %d mapped stocks, "
        "%d prices, %d candidates, %d features built, %d scored, %d eligible, "
        "%d in Top %d",
        len(repo.saved),
        len(stock_master),
        len(daily_prices),
        len(candidates),
        len(features),
        len(scored),
        eligible_count,
        len(top_ranked),
        RANKING_LIMIT,
    )
    return 0


if __name__ == "__main__":
    sys.exit(run())
