"""
Adapter between the scoring layer and the report-rendering layer.

ScoredStock (app/domain/scoring.py) intentionally has no stock_name or
rank — it's a pure scoring result, keyed by stock_id, indifferent to
display concerns. The report renderer should never import from
app.domain.scoring directly; this module is the single place that
bridges the two, so display formatting changes never leak into the
scoring domain and scoring changes never leak into the report format.

As of text-v2, this module also merges in Candidate (see
app.domain.candidate_builder) so the report can show close price,
change percent, and derived risk-input pattern features (one-price
limit-up) without re-fetching anything — CandidateBuilder already
carries the raw DailyPrice + LimitUpResult that the ranked stocks came
from.

As of text-v5, also merges in RegulatoryRiskStatus (see
app.domain.models) so the report can show WHY a stock is flagged
ATTENTION_STOCK/DISPOSITION_STOCK (short reason text) and, for
disposition, the active period — not just the bare flag name. Unlike
stock_master/candidates above, a missing regulatory_by_stock entry is
NOT a pipeline invariant violation: most ranked stocks simply aren't
under attention/disposition at all, so a lookup miss here just means
"no detail to show," the same everyday case as a stock having no
risk_flags.

As of text-v6, also merges in StockFeatures (see
app.domain.features) — required, not optional, unlike
regulatory_by_stock above: ranked_stocks is ALWAYS produced from
StockFeatures via score_candidates/select_top_n, so every ranked
stock_id is guaranteed to have a matching StockFeatures entry the same
way it's guaranteed to have a matching Candidate entry. A missing
entry here is therefore a pipeline invariant violation, handled with
the same fail-fast policy as the existing `candidates` check below —
never silently dropped or defaulted. This is what supplies
volume_ratio_20d for the "漲停結構" block, and factor_scores /
risk_missing_inputs are carried straight through from ScoredStock to
drive the "訊號" and "監管狀態" blocks.

As of text-v8, also carries StockFeatures.institutional_net_buy_3d_positive
through to ReportStockView so the report can render the "法人籌碼"
block (see app.reports.text_renderer). This is a display-only signal,
independent of the "institutional" scoring factor already carried via
factor_scores above.

As of text-v9, also carries StockFeatures.technical_low_with_rising_signal
through to ReportStockView so the report can render the "技術面" block
(see app.reports.text_renderer). Same display-only convention as
institutional_net_buy_3d_positive above — independent of the
"momentum" scoring factor already carried via factor_scores.

As of text-v10, also carries StockFeatures.fundamental_growth_sustained
through to ReportStockView so the report can render the "基本面" block
(see app.reports.text_renderer). Same display-only convention as
institutional_net_buy_3d_positive/technical_low_with_rising_signal
above — independent of the "fundamental" scoring factor already
carried via factor_scores (that factor is built from the single
newest revenue_yoy value; this signal looks at a 3-month window). At
this point fundamental_growth_sustained is REVENUE ONLY.

As of text-v11, also carries StockFeatures.eps_growth_sustained
through to ReportStockView — the sibling signal to
fundamental_growth_sustained above, sourced from TWSE/TPEx's
financial-statement EPS pipeline instead of FinMind's monthly revenue
(see app.domain.eps_growth_builder / app.ingestion.financial_statement_client).
Deliberately passed through as its OWN field here too, NOT combined
with fundamental_growth_sustained into a single value at this layer —
per StockFeatures.fundamental_growth_sustained's own docstring, the
revenue-OR-EPS combination (the ORIGINAL spec: "營收或 EPS YoY >=
10%，且具持續性") is computed at the render layer instead (see
app.reports.text_renderer._render_fundamental_growth_lines, which
calls app.domain.eps_growth_builder.combine_fundamental_growth_signal
on demand), so both components stay independently inspectable all the
way through to the view model — this module included.

As of text-v12 (explainable signals), also carries the RAW inputs
that actually feed each of the six scoring factors — turnover,
average_turnover_20d, return_5d, return_20d,
institutional_net_buy_ratio_5d, revenue_yoy, risk_quality_raw —
through to ReportStockView. These are consumed by
app.reports.signal_explainer to turn each factor_scores[key] into
verifiable, template-based reasons (see that module's own docstring
for exactly which raw field feeds which factor — the mapping matters,
e.g. "liquidity" is scored on turnover alone, never on
turnover/average_turnover_20d). Same required-not-optional status as
StockFeatures itself: every ranked stock_id is guaranteed a matching
StockFeatures entry, so these fields are always populated from that
same entry, never defaulted independently.

As part of the Absolute Signal / Relative Score separation rollout,
also carries StockFeatures.institutional_data_cutoff and
ScoredStock.relative_sample_size / ScoredStock.relative_rank through
to ReportStockView unchanged (see those fields' own docstrings). Same
required-not-optional status as the rest of StockFeatures/ScoredStock
above. Not yet consumed by any rendering function — wiring these into
the actual report output is a later step in this rollout.

As of the K-line chart rollout, also carries StockFeatures.chart_data and
the four three-state statuses (limit_up / low_level / low_level_first_
limit_up / momentum_overheated) through to ReportStockView. Every one is a
Domain decision carried through unchanged (the only work done here is the
bool|None -> SignalStatus type conversion at the boundary), so the Text,
Chart and Flex renderers share one answer and none of them re-derives a
signal.
"""

from __future__ import annotations

from typing import Mapping

from app.domain.candidate_builder import Candidate
from app.domain.features import StockFeatures
from app.domain.models import RegulatoryRiskStatus, StockMaster
from app.domain.risk_inputs import is_one_price_limit_up
from app.domain.scoring import FACTOR_WEIGHTS, ScoredStock
from app.domain.signal_status import SignalStatus
from app.reports.news_view import NewsFocusView
from app.reports.text_renderer import FACTOR_DISPLAY_NAMES, ReportStockView


def build_report_stocks(
    *,
    ranked_stocks: list[ScoredStock],
    stock_master: dict[str, StockMaster],
    candidates: dict[str, Candidate],
    features_by_stock: dict[str, StockFeatures],
    regulatory_by_stock: dict[str, RegulatoryRiskStatus] | None = None,
    news_by_stock: Mapping[str, NewsFocusView] | None = None,
) -> list[ReportStockView]:
    """
    candidates: stock_id -> Candidate, keyed from the same
        CandidateBuilder output ranked_stocks was selected from. Every
        stock_id in ranked_stocks MUST have a matching entry here —
        ranked_stocks is a subset of the candidate pool by
        construction, so a missing entry means a pipeline invariant
        broke upstream and this function refuses to silently drop the
        stock or produce a report that quietly looks normal but is
        missing data.
    features_by_stock: stock_id -> StockFeatures, keyed from the same
        build_stock_features() output ranked_stocks was scored from.
        Same fail-fast guarantee as `candidates` above — every
        ranked_stocks entry traces back to a StockFeatures record via
        score_candidates(), so a missing entry here is also an
        invariant violation, not ordinary incompleteness.
    regulatory_by_stock: stock_id -> RegulatoryRiskStatus, the same
        merged dict app.jobs.daily_ranking builds in Step 1d/Step 5.
        Optional and defaults to {} — unlike `candidates`/
        `features_by_stock` above, an absent entry here is the
        ordinary case (most stocks aren't flagged), not an invariant
        violation.
    news_by_stock: stock_id -> NewsFocusView (app.reports.news_view), the
        "近期焦點" display. None (default) or a missing key means that
        stock's block is not rendered at all. Display only: nothing here
        feeds back into scoring or ranking.
    """
    regulatory_by_stock = regulatory_by_stock or {}
    news_by_stock = news_by_stock or {}
    results: list[ReportStockView] = []

    for rank, scored in enumerate(ranked_stocks, start=1):
        stock = stock_master.get(scored.stock_id)
        stock_name = stock.stock_name if stock is not None else scored.stock_id

        candidate = candidates.get(scored.stock_id)
        if candidate is None:
            raise RuntimeError(
                "Report invariant violated: ranked stock_id="
                f"{scored.stock_id!r} does not exist in CandidateBuilder "
                "output. Ranked stocks must always be a subset of the "
                "candidate pool passed in via `candidates`."
            )

        features = features_by_stock.get(scored.stock_id)
        if features is None:
            raise RuntimeError(
                "Report invariant violated: ranked stock_id="
                f"{scored.stock_id!r} does not exist in "
                "features_by_stock. Ranked stocks must always trace "
                "back to a StockFeatures record via score_candidates()."
            )

        available_factors = [
            (name, value)
            for name, value in scored.factor_scores.items()
            if value is not None and name in FACTOR_WEIGHTS
        ]
        available_factors.sort(key=lambda item: item[1], reverse=True)
        top_factor_names = tuple(
            FACTOR_DISPLAY_NAMES.get(name, name) for name, _ in available_factors[:2]
        )

        # Preserve FACTOR_WEIGHTS' declared ordering so the "資料缺口"
        # list renders in a stable, predictable order.
        missing_factor_names = tuple(
            name for name in FACTOR_WEIGHTS if scored.factor_scores.get(name) is None
        )

        close_price = candidate.price.close_price
        reference_price = candidate.price.reference_price

        change_percent: float | None = None
        if (
            close_price is not None
            and reference_price is not None
            and reference_price > 0
        ):
            change_percent = float((close_price / reference_price - 1) * 100)

        one_price_limit_up = is_one_price_limit_up(
            price=candidate.price,
            limit_up_price=candidate.limit_up.limit_up_price,
        )

        regulatory = regulatory_by_stock.get(scored.stock_id)

        # Three-state statuses for the chart / Flex layers. This builder
        # DECIDES NOTHING: low-level / first-board come from the Domain's
        # LowFirstLimitUpSignal, limit-up from CandidateBuilder, and
        # momentum-overheated from ScoredStock.momentum_overheated_status.
        # The only work here is the bool|None -> SignalStatus type
        # conversion at the boundary. A signal that was never computed
        # this run (e.g. the FinMind history fetch failed -> signal is
        # None) becomes INSUFFICIENT_DATA, never FALSE.
        first_board = features.technical_low_first_limit_up_signal
        low_level_status = SignalStatus.from_optional_bool(
            first_board.is_low if first_board is not None else None
        )
        low_level_first_limit_up_status = SignalStatus.from_optional_bool(
            first_board.matched if first_board is not None else None
        )
        limit_up_status = SignalStatus.from_optional_bool(
            candidate.limit_up.is_close_limit_up
        )

        results.append(
            ReportStockView(
                rank=rank,
                stock_id=scored.stock_id,
                stock_name=stock_name,
                total_score=scored.total_score,
                data_completeness=scored.data_completeness,
                top_factor_names=top_factor_names,
                risk_flags=scored.risk_flags,
                close_price=close_price,
                change_percent=change_percent,
                missing_factor_names=missing_factor_names,
                is_one_price_limit_up=one_price_limit_up,
                attention_reason=(
                    regulatory.attention_reason if regulatory is not None else None
                ),
                disposition_start_date=(
                    regulatory.disposition_start_date
                    if regulatory is not None
                    else None
                ),
                disposition_end_date=(
                    regulatory.disposition_end_date if regulatory is not None else None
                ),
                disposition_reason=(
                    regulatory.disposition_reason if regulatory is not None else None
                ),
                factor_scores=dict(scored.factor_scores),
                volume_ratio_20d=features.volume_ratio_20d,
                # --- text-v12: raw inputs behind each factor score, for
                # app.reports.signal_explainer. See that module's
                # docstring for the exact factor <-> raw-field mapping
                # (e.g. "liquidity" is scored on turnover alone, never
                # on turnover/average_turnover_20d).
                turnover=features.turnover,
                average_turnover_20d=features.average_turnover_20d,
                return_5d=features.return_5d,
                return_20d=features.return_20d,
                institutional_net_buy_ratio_5d=(
                    features.institutional_net_buy_ratio_5d
                ),
                revenue_yoy=features.revenue_yoy,
                risk_quality_raw=features.risk_quality_raw,
                institutional_net_buy_3d_positive=(
                    features.institutional_net_buy_3d_positive
                ),
                technical_low_with_rising_signal=(
                    features.technical_low_with_rising_signal
                ),
                technical_low_first_limit_up_signal=(
                    features.technical_low_first_limit_up_signal
                ),
                fundamental_growth_sustained=(features.fundamental_growth_sustained),
                eps_growth_sustained=(features.eps_growth_sustained),
                risk_missing_inputs=scored.risk_missing_inputs,
                # --- Absolute Signal / Relative Score separation ---
                institutional_data_cutoff=features.institutional_data_cutoff,
                institutional_detail_10d=features.institutional_detail_10d,
                relative_sample_size=dict(scored.relative_sample_size),
                relative_rank=dict(scored.relative_rank),
                # --- K-line chart / Flex: one report model, three renderers ---
                chart_data=features.chart_data,
                limit_up_status=limit_up_status,
                low_level_status=low_level_status,
                low_level_first_limit_up_status=low_level_first_limit_up_status,
                momentum_overheated_status=scored.momentum_overheated_status,
                news=news_by_stock.get(scored.stock_id),
            )
        )

    return results
