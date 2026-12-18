# taiwan-stock-lab-python

[![Tests](https://github.com/tenSunFree/taiwan-stock-lab-python/actions/workflows/tests.yml/badge.svg)](https://github.com/tenSunFree/taiwan-stock-lab-python/actions/workflows/tests.yml)
[![Daily Ranking](https://github.com/tenSunFree/taiwan-stock-lab-python/actions/workflows/daily-limit-up-ranking.yml/badge.svg?event=schedule)](https://github.com/tenSunFree/taiwan-stock-lab-python/actions/workflows/daily-limit-up-ranking.yml)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org)
[![Architecture](https://img.shields.io/badge/Architecture-Layered%20Domain%20Design-4CAF50)](#architecture)
[![Data](https://img.shields.io/badge/Data-Cloud%20SQL%20PostgreSQL%20%2B%20Raw%20Snapshots-336791?logo=postgresql&logoColor=white)](#environment)
[![Auth](https://img.shields.io/badge/GCP%20Auth-Workload%20Identity%20Federation-4285F4?logo=googlecloud&logoColor=white)](#environment)
[![Scheduling](https://img.shields.io/badge/Scheduling-GitHub%20Actions%20%C2%B7%2030--min%20Retry-2088FF?logo=githubactions&logoColor=white)](#git-workflow--cicd)
[![Delivery](https://img.shields.io/badge/Delivery-LINE%20Broadcast%20%2B%20Push-06C755?logo=line&logoColor=white)](#delivery)
[![Testing](https://img.shields.io/badge/Testing-pytest-0A9EDC?logo=pytest&logoColor=white)](#testing)
[![CodeRabbit Reviews](https://img.shields.io/badge/Code%20Review-CodeRabbit-FF6B35)](https://coderabbit.ai)
[![style: strategy-versioned](https://img.shields.io/badge/config-strategy--versioned-B22C89.svg)](#configuration)

---

## Introduction

A daily-batch quantitative research pipeline that scans Taiwan Stock
Exchange (TWSE) and Taipei Exchange (TPEx) common stocks for the day's
limit-up (漲停) closes, filters them on a hard P/E-ratio eligibility
rule, enriches the survivors with historical price, institutional-flow,
and monthly-revenue data from FinMind, filters through a configurable
risk policy, scores the remainder with a transparent multi-factor
model, renders a fixed-template research report, and delivers it to
LINE — either to a single test recipient or broadcast to every
subscriber of the Official Account. Built with a layered domain design
so that data ingestion, business rules, scoring, and delivery can each
be tested and evolved independently.

This project is for research, learning, and personal technical
practice. It is **not** investment advice, and the generated reports
are designed to say so explicitly (see [Disclaimer](#disclaimer)).

---

## Related Backend

This is currently a self-contained batch pipeline with no separate
backend service — data flows from public market data sources through
PostgreSQL and out to LINE. A dashboard/admin backend may be added in
a later phase (see [Roadmap](#roadmap)).

---

## Preview

<p align="left">
  <img src="docs/images/line-report-preview.png" alt="Sample daily limit-up ranking report as delivered via LINE" width="160"/>
</p>

---

## Features

### Data Pipeline

- Trading-day determination that accounts for weekends and holidays,
  not just a Monday-Friday assumption
- Multi-source ingestion (FinMind as the primary enrichment source,
  TWSE / TPEx as the authoritative same-day close/volume/turnover
  source) behind a common `MarketDataClient` base
- Every raw API response is snapshotted before any parsing or cleaning
  happens, keyed by a fresh `ingestion_run_id` per run — reruns never
  overwrite a previous snapshot
- Source-date verification to avoid silently reusing the previous
  trading day's data (`WAITING_FOR_DATA`, not a crash, when TWSE/TPEx
  haven't published today's close yet)
- Valuation (P/E ratio) ingestion uses a different date-matching
  policy than price data: "newest available date at or before the
  target date" rather than strict same-day equality, since P/E
  depends on data (EPS, dividends) that isn't finalized as fast as a
  closing price is — bounded by a staleness ceiling so a genuinely
  stalled source is still caught, not silently accepted forever
- Official regulatory risk ingestion (attention/disposition) from
  TWSE's HTML report pages (`announcement/notice`,
  `announcement/punish`) and TPEx's JSON bulletin endpoints
  (`bulletin/attention`, `bulletin/disposal`). Each of the four
  sources (TWSE attention, TWSE disposition, TPEx attention, TPEx
  disposition) fetches and parses independently and fails
  non-fatally — a failed source leaves that market's
  `is_attention`/`is_disposition` flags `None` (unconfirmed) for every
  candidate on that market this run, never silently assumed `False`.
  TWSE's `announcement/notice` endpoint only ever reports on the
  current calendar day's query window (no historical date parameter
  is exposed), so a backfill run for a past `TARGET_TRADING_DATE`
  will correctly fail this one source rather than risk mismatching a
  different day's data
- Financial-statement (EPS) ingestion from TWSE's `t187ap06_L_ci` and
  TPEx's `t187ap06_O_ci` general-industry quarterly income-statement
  open data — see Enrichment (TWSE / TPEx Financial Statements) below
  for the full pipeline, including revision-safe availability dating
- Legally correct tick-size table and limit-up price calculation using
  `Decimal` arithmetic, verified against the official TWSE worked
  example (reference price 40.60 → limit-up price 44.65) and against a
  tick-by-tick walk-up reference implementation across every tick-size
  band boundary
- Automatic retry with exponential backoff for transient upstream read
  timeouts AND HTTP 5xx server errors (confirmed via direct IP-level
  testing that TWSE's serving infrastructure has genuinely
  time-varying node/edge health, not a fixed set of broken hosts, and
  via a real production incident where TPEx returned 520 on one
  endpoint while a sibling endpoint responded normally seconds later —
  see `market_data_client.py`'s `fetch_and_snapshot()` docstring). 4xx
  responses are deliberately never retried — an explicit rejection is
  a different failure mode from a transient upstream/edge issue

### Candidate Pool

- Filters to active common stocks only (ETFs, ETNs, warrants, and
  depositary receipts are excluded at this layer)
- Hard exclusion on missing required fields or data-quality failures
- Minimum turnover threshold, sorted by turnover descending, capped at
  50 candidates
- Distinguishes close-limit-up (`is_close_limit_up`, used for
  selection) from intraday-touch-limit-up (`has_touched_limit_up`,
  recorded only) — a stock that opened at limit-up and was later sold
  off is not the same signal as one that closed locked at limit-up

### Valuation Eligibility

- Hard eligibility rule: `0 < P/E <= 20` (configurable via
  `MAXIMUM_PE_RATIO`), applied **before** FinMind enrichment so a
  disqualified candidate never costs an enrichment API call — this is
  an eligibility rule, not a scoring factor: a candidate either passes
  or is excluded entirely, with no partial credit
- Sourced from TWSE's `BWIBBU_ALL` and TPEx's
  `tpex_mainboard_peratio_analysis` — whole-market open-data
  snapshots, fetched the same way as daily price data
- Fail-closed on every kind of uncertainty: no valuation record for a
  stock, a missing P/E (commonly because trailing EPS is zero or
  negative), or a non-positive value are all treated as "cannot verify
  eligibility" and excluded, never assumed to pass
- A whole-market valuation source that can't be fetched, parsed, or
  that returns no data within a reasonable staleness window fails the
  entire run (`WAITING_FOR_DATA`) rather than silently publishing a
  ranking that only partially checked this rule

### Enrichment (FinMind)

- Trailing 20-day average turnover, 20-day volume ratio, and 5/20-day
  cumulative return, computed only from sessions strictly before the
  target date, plus two independent, DISPLAY-ONLY technical signals
  computed from that same trailing history — see Report Rendering
  below for both:
  - "low position + early rally" (`bool | None`)
  - "low position + first limit-up board" (`LowFirstLimitUpSignal |
    None` — a structured breakdown, not a bare `bool`, precisely
    because it also reuses `CandidateBuilder`'s own
    `is_close_limit_up` result and a PROVISIONAL previous-session
    limit-up estimate; see Enrichment (FinMind) → 低檔首板 detail
    below and Architecture's `technical_signal_builder.py` entry)
- 5-day trailing institutional net-buy ratio, reusing the same volume
  data already fetched for price-history enrichment, plus an
  independent 3-day cumulative institutional net-buy sign check
  (`bool | None`, strictly `> 0`) computed from the same fetched data
  — used purely as a report display signal (see Report Rendering
  below), never as a scoring factor, and never changing the 5-day
  ratio's own value or meaning
- Monthly revenue year-over-year, gated on FinMind's `create_time`
  field (not the calendar month alone) so a revenue figure is only
  used once its own disclosure date has actually passed — avoids
  look-ahead bias
- An independent revenue-growth-sustained display signal
  (`bool | None`): whether the latest known-available calendar
  month's YoY is `>= 10%` AND at least 2 of the trailing 3 STRICTLY
  CONSECUTIVE calendar months clear that same bar — computed from the
  same monthly-revenue points already fetched for revenue YoY above,
  never a second FinMind call. The 3-month window is built by walking
  backward one calendar month at a time from the latest available
  month (never "whichever 3 calendar months happen to have data"), so
  a gap inside the window (a missing calendar month) is never silently
  bridged by an older month — it makes the whole signal `None` rather
  than a partial-window guess
- Each enrichment type (price history, institutional flow, monthly
  revenue) fails **independently**: one FinMind endpoint being briefly
  unavailable never clears factors already computed from another
  successful fetch for the same stock

#### 低檔首板 ("low position + first limit-up board") in detail

A SIBLING of the low-position/early-rally signal above, not an OR'd
variant of it (see `technical_signal_builder.py`'s own module
docstring for why a second signal type gets its own function and its
own reason rather than being merged into the first). It answers a
different, more literal question: is today's close (a) the legal
limit-up price (reusing `CandidateBuilder`'s own
`is_close_limit_up` — never recomputed here), (b) near the low end of
that same trailing 20-session range, AND (c) NOT a continuation of a
limit-up that already happened on the immediately preceding trading
session.

(c) is the one genuinely new piece of data this project didn't
already need: whether the PREVIOUS session itself closed at its own
legal limit-up price. This project deliberately does **not**
reconstruct a general `consecutive_limit_up_days` count from raw
closes (see `risk_inputs.py`'s own module docstring and the "Known
data gaps" note under Roadmap) — "previous close × 1.10" is unreliable
on ex-rights/ex-dividend/capital-reduction days, precisely the days it
matters most for a `RiskPolicy` scoring input.
`estimate_previous_session_limit_up()` uses that exact same
approximation, but scoped narrowly and explicitly:

- a single trading day, not a general historical reconstruction
- PROVISIONAL by name and by contract — the field is never called
  `is_previous_session_limit_up`
- never fed into `RiskPolicy`, `consecutive_limit_up_days`, or any
  `FACTOR_WEIGHTS` scoring factor — display-only, same restriction as
  every other technical/fundamental display signal in this project

The result is a `LowFirstLimitUpSignal` dataclass (not a bare
`bool | None`): `matched` is the overall tri-state result (the
equivalent of the old plain bool, and the only field
`text_renderer.py` currently reads), with `is_low`, `range_position`,
`is_close_limit_up`, and `previous_session_limit_up_estimated` kept as
their own fields alongside it — a caller can see *why* `matched` came
out the way it did without recomputing anything. `is_low` and
`previous_session_limit_up_estimated` are resolved **independently**:
a stock with fewer than 20 valid trailing sessions can't have
`is_low` computed, but may still have enough sessions (just 2) for
`previous_session_limit_up_estimated` to resolve on its own, so
`matched` staying `None` never hides a sub-result that was actually
available.

### Enrichment (TWSE / TPEx Financial Statements — EPS)

- A separate, dedicated ingestion path from FinMind's enrichment
  above: TWSE's `t187ap06_L_ci` (JSON) and TPEx's `t187ap06_O_ci`
  (CSV) general-industry quarterly comprehensive-income-statement open
  data, fetched once for the WHOLE market per run (same tier as the
  TWSE/TPEx price/valuation/regulatory snapshots), not per-candidate —
  neither endpoint has FinMind's per-stock rate limit, so there's no
  reason to repeat the call for every candidate
- The TPEx dataset is only served at its `.csv` download path
  (`https://mopsfin.twse.com.tw/opendata/t187ap06_O_ci.csv`); the
  extension-less path returns HTTP 404. Because a fetch failure is
  fail-soft (see below), such a regression does not fail the run — it
  only shows up as `eps_growth_sustained = None` for every TPEx
  candidate plus a "TPEx t187ap06_O_ci fetch/parse failed" log line,
  so check that line after any change to this endpoint
- TWSE/TPEx report cumulative (year-to-date) EPS per quarter, not
  standalone per-quarter figures — verified directly against real
  台泥/1101 data. A dedicated converter reconstructs genuine
  standalone quarterly EPS (`Q2 = H1 cumulative − Q1 cumulative`, etc.)
  before any YoY comparison is made
- A revision-safe, append-only observation table
  (`eps_cumulative_observations`) records the first calendar date this
  pipeline itself ever observed each distinct `(stock_id, fiscal_year,
  quarter, cumulative_eps)` VALUE — keying on the value itself, not
  just the period, so a later restatement (TWSE revising a prior
  quarter's EPS) gets its own new `first_seen_at` rather than
  inheriting the original disclosure's date, which would otherwise
  reintroduce look-ahead bias for a figure the market didn't actually
  know at the time. When `DATABASE_URL` isn't configured for a given
  run, this degrades gracefully to the dataset's own `出表日期` (batch
  report date) — a real, observed date, never a synthetic one — rather
  than failing the run
- An independent EPS-growth-sustained display signal (`bool | None`),
  the direct sibling of the revenue-growth-sustained signal above:
  whether standalone quarterly EPS YoY has cleared `>= 10%` and been
  sustained across the required trailing quarters. Kept as its own
  field end-to-end (never pre-combined with the revenue signal in
  `StockFeatures` or `ReportStockView`) — the "revenue OR EPS"
  combination is computed on demand at the report-rendering layer
  instead, so a reader can always see which component actually drove
  the combined result (see Report Rendering below)
- Fails non-fatally at the whole-market level, same policy as the
  regulatory (attention/disposition) sources above: a fetch/parse
  failure on either TWSE's or TPEx's endpoint simply leaves that
  market's candidates with `eps_growth_sustained = None` for the run,
  never silently treated as "confirmed not sustained"

### News Events (official announcements)

Each ranked stock carries a **近期焦點** block (text report and Flex card,
`text-v17` / `flex-v5`): the most notable official announcement of the last
3 trading days (widened to 5 only when a stock has nothing suitable), shown
with its own title, type, date and the label 公開資訊觀測站 plus
`公告範圍至 M/D`. Three states, never merged: an announcement, `近期無符合條件的
重大訊息`, or `資料暫時無法確認` (collection not reliable, database
unreachable, no snapshot). Only MEDIUM and HIGH tier announcements are
shown; the date is an upper bound, not proof of collection completeness.
Report-day announcements are never used; the collection cutoff is 17:00. It is
**display only**: scoring, ranking and Top N never read it, a news failure
never blocks the quantitative report, and the block is excluded from the
Flex idempotency fingerprint. Text fallback still hashes the complete text,
so changed text can fail closed on retries. Do not manually re-broadcast a
partially delivered report without checking its delivery records. Set
`NEWS_FOCUS_DISPLAY=off` to remove the block without a code change. News is
only ever framed as recent developments, never as an explanation of why a
stock hit limit-up, and the report says so.

- TWSE `t187ap04_L` and TPEx `mopsfin_t187ap04_O` 每日重大訊息 open data
  are fetched by `AnnouncementClient`, a `MarketDataClient` subclass, so
  it inherits raw-snapshot-before-parse and the bounded retry policy
  (timeouts and 5xx retried, 4xx never). Run `python -m app.jobs.news_spike`
  to check both endpoints and their column names against live data; each
  market is reported independently, so one failing never hides the other
- No assumption is made about how many historical days the open-data
  endpoints return; each run stores whatever batch it sees, so the
  multi-day window builds up from repeated runs. The `news-collect` workflow
  runs `python -m app.jobs.news_collect` three times a day (09:17 / 15:17 /
  21:17 Taipei, including weekends). It is idempotent (rows keyed by
  `article_id`, existing rows untouched), handles TWSE and TPEx
  independently, and exits 1 if either source failed. It does not touch
  ranking or LINE.
- `RawArticle` keeps `published_at` and `fetched_at` as separate,
  timezone-aware fields. Only `published_at` decides 盤中/盤後 (13:30
  Taipei cut-off); `fetched_at` is when this pipeline happened to see it
- The open data carries no per-announcement URL, so `original_url` is
  `None` for official announcements and `source_url` records the data
  source instead. A source-page link is never presented as the article
  itself; consumers use `RawArticle.link` to get the honest label
- A payload missing required columns raises `AnnouncementFormatError`
  (every row may be misread); an individual row with no stock code, no
  title, or an unparseable date/time is dropped and counted. An empty
  time is never read as 00:00:00, which would turn missing data into a
  fake 盤中 announcement
- `article_id` is `sha256(market | stock_id | published_at | title)`.
  Official announcements are de-duplicated by `article_id` only (they
  share one `source_url`, which must never merge distinct announcements);
  media articles would additionally be de-duplicated by canonical URL
- `app.news.classify` labels each announcement title with an event type
  (財報, 股利盈餘, 增資減資發債, 人事異動, 資金貸與背書保證, ...) using
  ordered keyword rules written against real TWSE/TPEx titles, and flags
  notices a parent files on behalf of a subsidiary. The type is a coarse,
  title-only label, not an event identity or a materiality score, and a
  title that is ambiguous stays 其他 rather than being guessed. Most days a
  company files several announcements that are different events rather
  than duplicates, so type-aware grouping is planned; today
  `preprocess.cluster_candidates` still groups by title similarity only,
  which would merge e.g. 總經理異動 with 副總經理異動 (the classifier
  itself types the deputy titles 副總經理 / 副董事長 / 副執行長 as
  人事異動_其他, not 人事異動_高層). 股價異常公告 (a stock reaching the
  注意交易資訊 criteria) is typed separately because it follows price action
  rather than explaining it. 交易方式或停止買賣 (變更交易方法, 全額交割,
  停止買賣, 暫停交易, 股票可能被終止上市的風險提示) is a regulatory status, typed separately and, unlike 股價異常公告,
  kept as a candidate. 銀行授信, 訴訟與法律 and 新藥研發進展 are separate types
  too, matched only on specific wording (a bare 法院 or 臨床 is not enough;
  訴訟與法律 covers 假扣押, 損害賠償訴訟, 調解結果 and 受主管機關裁罰);
  財務警示 is matched in two layers: an explicit signal (累積虧損 reaching a
  stated share of capital, a creditor-bank 債務協商案, a single trade
  reaching its N% 損失上限) is typed before 財報, so a report that carries one
  is not hidden as 財報, while softer disclosures (a 自結報表 listing 負債比率
  and 流動比率, a weekly list of 到期票據) are checked after it; a bare
  累積虧損, 流動比率 or 損失上限, or a policy title such as 累積虧損改善計畫,
  stays 其他;
  a transfer of 授信資產 is 資產交易, and 理財產品 counts as 資產交易 only
  with an action word (取得, 處分, 贖回). A title that starts with 補充 or
  更正 (or carries one in parentheses, or follows 代子公司…公告) is typed
  補充公告 before the type rules, because it refers to an earlier
  announcement and is not a new event of that type; 補充承諾, 補充資本 and
  補充營運資金 are not corrections. Titles are HTML-unescaped and
  NFKC-normalized before matching (the source sometimes sends
  `&#12070;` for 子). The rules were written and adjusted against titles
  seen from 2026-11-16 to 11-27, so those weeks are no longer out-of-sample;
  the share of 其他 on them says nothing about accuracy on new titles, which
  needs a fresh week and manual labels
- `app.news.preprocess`: `published_at` window filter, exact de-duplication,
  `collapse_repeats`, title normalization, and similarity clustering into
  **candidate** groups. `collapse_repeats` merges a notice the source
  re-publishes unchanged (a company rename must be announced daily for
  three months) and keeps the first occurrence with its first/last date and
  count. The key is market, stock, title **and** 說明: the title alone would
  merge different events that share a title (e.g. 處分有價證券 on separate
  days, each a different trade), and an announcement without 說明 is never
  merged. Only official TWSE/TPEx notices are merged and the comparison keeps
  punctuation (NFKC and whitespace only). It is window-local: a notice that
  recurs for months looks new in every window that starts after its first
  day, so judge "new" by collapsing over a longer history and comparing
  `first_published_at` with the window start.
  No LLM is involved here; candidate groups are only suggestions for a
  later confirmation step, and wrongly merging two different events is
  considered worse than leaving duplicates un-merged
- `app.news.select`: picks one representative official notice per stock.
  Order: importance tier (V1 heuristic per event type; 財報 is MEDIUM,
  as are 交易方式或停止買賣, 銀行授信, 訴訟與法律 and 新藥研發進展),
  per-type priority, newer FIRST publication, then article_id. Routine
  subsidiary notices drop one tier (not 重大事件/重大契約/財務警示/
  訴訟與法律/新藥研發進展);
  注意交易資訊 is never a candidate; `since` ignores notices first
  announced before the window. The tiers are not read from
  `config/news-v1.yaml` yet.
- `app.news.service.select_news`: the "recent focus" pick for the stocks of
  one report (pure logic, consumed by the display layer). Window: the last
  3 trading days before the report day, widened to 5 per stock only when it
  has nothing suitable; only MEDIUM and HIGH notices count. Only rows first
  fetched by a fixed cutoff (17:00 Taipei on the report day) are used, so a
  later collection run is kept out of the result, provided every row up to
  the cutoff is already committed when the report is first built
  (`fetched_at` is the start time of a collection run); the storage-backed
  `app.news.loader` guarantees that from the collection-run records.
  Notices published on the report day are
  never used. `history_start()` is a bounded look-back (90 days before the
  widest window): a notice first announced earlier, with no copy in
  between, still looks new. Statuses: HAS_EVENT, NO_SUITABLE_EVENT, and
  DATA_UNAVAILABLE (only set by `app.news.loader`, when collection was not
  reliable enough to say either way).
- `python -m app.jobs.news_validate --start YYYY-MM-DD --end YYYY-MM-DD`:
  read-only check of the pipeline on stored announcements (Taipei dates).
  Runs `collapse_repeats` / `classify_title` / `pick_representatives` and
  writes `notices.csv`, `samples.csv` (資產交易 / 其他 / every picked 其他 / picked stocks, with
  empty `expected_type` and `review_note` columns for manual review) and
  `report.md`. It prepares the sample; precision and missed-event counts
  need the manual columns. Needs `DATABASE_URL`.
- `raw_articles` table with idempotent `NewsRepository.save_new()`:
  re-fetching never duplicates a row or rewrites the original
  `fetched_at`. Created through the same `checkfirst=True` bootstrap as
  the other tables (`ensure_news_tables()`), which `app.jobs.news_collect`
  calls before storing; the daily ranking job reads the existing tables
- `news_collection_runs` table: one row per source per collection run
  (`app.news.runs.CollectionRun`: started/finished time, success, raw /
  mapped / inserted row counts, published date range, error class name).
  `started_at` equals the `fetched_at` of the rows that run inserted;
  `finished_at` is taken after the articles are committed, so
  `CollectionRunRepository.successful_finished_by(cutoff)` returns exactly
  the runs whose rows were all visible at the cutoff, and
  `snapshot_horizon(cutoff, market=...)` gives the latest such run's
  `started_at`: rows with `fetched_at` up to it are the snapshot. A failed
  source is recorded as failed; a run that crashes before writing its
  record leaves no row, and its rows join the snapshot of the next cutoff
  that a later successful run finished before. This relies on collection
  runs never overlapping (the workflow's concurrency group). If a record
  cannot be written, `news_collect` exits 1
- `app.news.loader.load_news_snapshot(session, stock_ids, report_date=...,
  now=..., is_trading_day=...)`: reads stored announcements for `select_news`
  through those run records. Per market only rows fetched up to the latest
  successful run that finished by the 17:00 cutoff are used, so a run that
  straddles the cutoff is never half-visible. A run's record is committed a
  moment after its `finished_at` is read, so a load earlier than the cutoff
  plus 5 minutes (`RECORD_COMMIT_GRACE`, judged by the caller's `now`) is
  `DATA_UNAVAILABLE`; after that a rebuild gives the same rows. If a market has no such run, or its latest one started before that
  market's floor on the report day (TWSE 09:00, TPEx 15:00: the previous
  day's notices first appear in the 09:17 and 15:17 runs), every stock is
  `DATA_UNAVAILABLE` and `unavailable_reason` says why; V1 is all-or-nothing
  across markets. The floors are observed collector timings, adjustable. Used by
  `daily_ranking` after ranking is final
- `config/news-v1.yaml` holds the planned window lengths and ranking
  weights. Like `strategy-v1.yaml`'s penalty table, no loader reads it
  yet

### Risk Policy

- Official attention/disposition/managed status is tri-state
  (`bool | None`) and, as of `rule-v1.2.0`, defaults to **allowed but
  flagged** rather than hard exclusion: a disposition or
  managed/full-cash-delivery stock still reaches scoring and the
  report with a `DISPOSITION_STOCK`/`MANAGED_STOCK` flag, instead of
  silently vanishing from the candidate pool with no explanation.
  This is a more serious official signal than an attention stock, but
  hard exclusion is deliberately deferred until the flag has been
  observed and backtested — display the official status honestly
  first, decide whether to actually exclude later. Each is
  independently configurable back to hard exclusion via
  `RiskPolicyConfig.allow_disposition_stock` /
  `allow_managed_stock` (and the pre-existing
  `allow_attention_stock`)
- Score penalties for `ATTENTION_STOCK`/`DISPOSITION_STOCK`/
  `MANAGED_STOCK` are `0.0` (display-only) in `rule-v1.2.0` — flagging
  a stock never changes its `risk_quality` score yet, only what's
  shown in the report. `RISK_FLAG_PENALTIES` is the single place to
  change once backtesting justifies a real penalty for any of the
  three
- Soft risk flags that were already display-only before this change
  (KY stock, one-price limit-up, excessive consecutive limit-up days,
  elevated 5-day return) are unaffected
- Tri-state inputs (`bool | None`, not `bool`): `None` means "no data
  source has confirmed this status yet," and is never silently
  coerced into `False`/"confirmed clean" — an unconfirmed input is
  tracked in `missing_inputs` and disqualifies that stock's
  `risk_quality_raw` from being scored as if it were verified. A
  source failure for attention/disposition data (see Data Pipeline
  above) is exactly this case: it leaves the affected market's
  candidates with `None`, not `False`
- `RiskAssessment.missing_inputs` is carried all the way through
  `StockFeatures.risk_missing_inputs` → `ScoredStock.risk_missing_inputs`
  → the rendered report, so the reader-facing text can explain
  *which* specific inputs are still unconfirmed for a given stock
  (e.g. "全額交割／變更交易方法狀態、連續漲停天數尚未確認"), not just
  that `risk_quality` couldn't be scored — see Report Rendering below
- Every threshold lives in a versioned `RiskPolicyConfig`
  (`config/strategy-v1.yaml`) rather than being hardcoded

### Multi-Factor Scoring

- Six transparent, equally-documented factors: liquidity, volume/price
  structure, momentum, institutional flow, fundamentals, and risk
  quality
- Cross-sectional percentile normalization (Winsorized 5%-95%) so
  factors on different units and scales become comparable, except for
  momentum, which uses a dedicated non-monotonic absolute scoring rule
  (see below) rather than a percentile — the report distinguishes the
  two explicitly (see Report Rendering)
- A dedicated non-monotonic momentum scoring function — an already
  extended rally is treated as elevated chase-in risk, not as an
  automatically higher score
- Missing factors are never backfilled with a neutral score; the total
  score is renormalized over the factors that are actually available,
  and `data_completeness` is recorded per stock
- Stocks below the minimum data-completeness threshold are ineligible
  for the published ranking (Top N, configurable via `RANKING_LIMIT`),
  regardless of score
- As of `rule-v1.2.0`'s report layer (not a scoring-formula change —
  see Report Rendering below), the institutional and fundamental
  factors' cross-sectional percentile still feeds `total_score`
  exactly as before, but no longer by itself decides that factor's
  report-facing 🟢/🟡/🔴 light: a stock's institutional net-buy ratio
  or revenue YoY can rank best in an unusually small candidate pool
  (percentile 100) while still being negative in absolute terms (net
  selling / negative YoY) — the percentile and the absolute value now
  answer two different questions, shown as two separate report lines,
  rather than one collapsing into the other

### Report Rendering

- Fixed-template renderer (no LLM) producing LINE-compatible text,
  with explicit counts distinguishing "entered the candidate pool"
  from "cleared the completeness gate" — no field is named in a way
  that overstates what it actually measures
- Each stock's per-line "今日排名：N / M" denominator (`M`) is the
  number of stocks ACTUALLY appearing in today's report
  (`len(ranked_stocks)`), not the configured `ranking_limit` ("Top N"
  display cap) — the two legitimately differ whenever fewer stocks
  clear the completeness gate than `ranking_limit` allows for (e.g.
  only 5 stocks qualified even though `ranking_limit` is 10); showing
  "1 / 10" next to a 5-stock list would read as a contradiction, since
  there's no stock ranked 6th–10th anywhere in the report to justify
  that denominator. The "顯示 Top N" checklist line and "展示範圍：
  綜合分數 Top N" line are unaffected by this and still describe the
  configured cap itself
- Each stock's block shows a **signal-light summary** (🟢 strong /
  🟡 moderate / 🔴 weak / ⚪ insufficient data) for all six scoring
  factors — including `volume_price`, which an earlier template
  version never surfaced on its own — so a reader can scan relative
  strength across every factor at a glance, not just the top 1-2
  highest-scoring names
- A **tri-state regulatory status display** (`✅` confirmed clean /
  `⚠️`/`🚨` flagged / `⚪` unconfirmed) for attention, disposition, and
  managed status, shown individually rather than folded into a single
  risk-flag bullet list. An officially-confirmed-clean `False` and a
  genuinely-unknown `None` (e.g. because that market's regulatory
  source failed to fetch this run) are never rendered as the same
  thing — this is the report-facing expression of the tri-state
  design in Risk Policy above
- As of `text-v7`, attention is labeled "今日公布注意" (announced
  TODAY) and disposition is labeled "目前處置" (currently ACTIVE) —
  reflecting the genuinely different time semantics of the two
  official datasets: attention is matched by an EXACT announcement
  date (see `twse_regulatory_mapper.build_twse_attention_statuses`'s
  own docstring — a per-day announcement, not a persistent state),
  while disposition is matched by an ACTIVE PERIOD (start <=
  target_date <= end). The two can legitimately disagree — e.g. "今日
  公布注意：否" alongside "🚨 目前處置：是" — without that being a
  contradiction, since they answer different-shaped questions on
  different time axes. A flagged disposition entry also closes with
  "處置措施：請依交易所該次公告為準" — concrete trading measures
  (matching mechanism, credit-trading restrictions, advance-deposit
  requirements) are deliberately never hardcoded here, since they vary
  by announcement round and by the exchange's own rule revisions
- The momentum signal renders "漲多過熱" instead of a generic "偏弱"
  specifically when `HIGH_FIVE_DAY_RETURN` is also raised, since
  `bounded_momentum_score` is intentionally non-monotonic (an
  already-extended rally is penalized, not rewarded) — a low momentum
  score can therefore mean either genuinely weak recent momentum or an
  overheated rally, and the generic wording collapsed both into a
  potentially misleading label. This is a display-only distinction:
  `HIGH_FIVE_DAY_RETURN` is reused purely as a report-level hint, and
  `rule-v1.2.0`'s `FACTOR_WEIGHTS` and scoring logic are unchanged
- As of `text-v8`, a **法人籌碼 (institutional net-buy) tri-state
  section** shows whether cumulative institutional net-buy over the
  trailing 3 sessions is strictly positive (`✅` yes / `❌` no / `⚪`
  insufficient data). This is a display signal independent of the
  "institutional" scoring factor already shown in the signal-light
  summary above — a different window (3 sessions vs. 5) and a
  different calculation (a plain sign check vs. a normalized
  net-buy/volume ratio) — so the two can legitimately show different
  results for the same stock without that being a contradiction, and
  are never conflated or allowed to influence one another
- As of `text-v9`, a **技術面 (low-position + early-rally) tri-state
  section** shows whether today's close is both (a) within the bottom
  30% of its own trailing 20-session closing-price range and (b) just
  crossed above its own 5-session moving average today — a bullish
  crossover check (previous close at/below its MA5, today's close
  above today's MA5), not a "currently sitting above MA5" snapshot, so
  a stock that has been strong for weeks doesn't get relabeled as
  "just starting to rise." This is a display signal independent of
  the "momentum" scoring factor already shown in the signal-light
  summary above — a completely different calculation (a price-range
  position plus a moving-average crossover, vs. 5-day/20-day
  cumulative returns) — so the two can legitimately disagree for the
  same stock without that being a contradiction
- As of `text-v10`, a **基本面 (revenue-growth-sustained) tri-state
  section** shows whether monthly revenue YoY growth has been
  sustained over the trailing 3 known-available calendar months (`✅`
  yes / `❌` no / `⚪` insufficient data). This is a display signal
  independent of the "fundamental" scoring factor already shown in
  the signal-light summary above — that factor is built from a single
  newest-month YoY value, while this signal requires persistence
  (latest month `>= 10%` AND at least 2 of the trailing 3 strictly
  consecutive calendar months `>= 10%`) — so the two can legitimately
  disagree for the same stock (e.g. a strong single-month YoY that
  hasn't yet been sustained, or vice versa) without that being a
  contradiction
- As of `text-v11`, the 基本面 section's headline answers the
  ORIGINALLY intended question — "has revenue OR EPS YoY growth of
  `>= 10%` been sustained" — combined via a tri-state OR at render
  time from the independent revenue and EPS signals above (`✅` yes /
  `❌` no, only when BOTH components are confirmed `False` / `⚪`
  unconfirmed, if either component is still unknown and neither is
  confirmed `True`). The two underlying components are still shown as
  their own sub-lines beneath the combined headline, so a reader can
  see exactly whether revenue, EPS, or both actually drove the
  result — the combination never erases that distinction the moment
  either component becomes `True`
- As of `text-v12`, each factor's signal-light gains a **fixed-template
  explanation** underneath it — the score (with an explicit
  "候選池相對" pool-relative-percentile / "絕對規則" absolute-rule
  qualifier, since only momentum uses an absolute non-monotonic rule
  and every other factor is a same-day cross-sectional percentile),
  followed by 1-3 verifiable, numeric reasons generated entirely by
  `app.reports.signal_explainer` — no LLM, every sentence comes from
  an if/elif against a value already present in `StockFeatures`.
  `signal_explainer` enforces a strict distinction between `reasons`
  (facts that actually drove the factor's score — e.g. liquidity's
  reason is today's turnover, never the 20-day average ratio, since
  the "liquidity" factor is scored on turnover alone) and
  `supplemental` (verifiable, useful context that did NOT affect the
  score — e.g. that same 20-day average ratio, or momentum's 20-day
  cumulative return alongside its scoring 5-day figure). For
  `risk_quality`, every currently-penalizing flag (per
  `RISK_FLAG_PENALTIES`) is merged into a single reason line rather
  than one-flag-per-line-then-truncated, so a stock triggering 3+
  penalty flags at once never silently loses one from the explanation;
  zero-penalty/display-only flags (`ATTENTION_STOCK`/
  `DISPOSITION_STOCK`/`MANAGED_STOCK` in `rule-v1.2.0`) always render
  as `supplemental`, never mixed into the same sentence as an actual
  score-driving reason. As of `text-v13` (see below), `text_renderer.py`
  still owns 100% of the emoji/level-word decision for
  liquidity/volume_price/momentum/risk_quality; institutional/
  fundamental instead delegate that decision to `app.domain.absolute_signal`.
  Either way, `signal_explainer` never decides the color or the word
  for any factor — only explains *why* a score/raw value landed where
  it did
- Because every factor now carries explanatory text, a fully-populated
  Top N report can genuinely exceed LINE's single-message
  5000-UTF-16-unit limit — no longer a rare edge case.
  `render_daily_report_messages()` packs the header, each stock's
  full block, and the footer into as few LINE messages as needed,
  never splitting a single stock's block across two messages, and
  each message is independently size-validated. `render_daily_report()`
  (single string) is kept for backward-compatible callers (dry-run
  diffing, existing tests) and still raises `ValueError` if the whole
  report doesn't fit in one message — this is now an expected outcome
  of the explainable-signals rollout, not a bug, and callers doing
  live delivery should use `render_daily_report_messages()` instead
- A **漲停結構 (limit-up structure)** section combining
  `is_one_price_limit_up` and the 20-day volume ratio; a missing
  volume ratio is rendered as an explicit "資料不足," never silently
  omitted
- The "資料缺口" line explaining why `risk_quality` couldn't be scored
  is built **dynamically** from the stock's actual
  `risk_missing_inputs`, rather than a single fixed sentence — this
  replaced an earlier bug where the sentence kept saying
  "attention/disposition not yet wired in" even after those two
  sources were actually wired in and healthy
- Attention/disposition flags render with their official reason text
  and, for disposition, the active period (e.g. `2026/08/24 ~
  2026/08/28`) — not just the bare flag name — so the reader sees
  *why* a stock is flagged, not only that it is. The full legal-text
  description (`disposition_measure`, which can run several hundred
  characters in real TWSE/TPEx responses) is deliberately never
  reproduced in the report, to stay within LINE's message length
  budget; the reader is pointed to the official announcement instead
- Always renders a report even when zero stocks qualify, rather than
  silently sending nothing — the reader can confirm the pipeline ran
  normally
- Enforces LINE's 5000-UTF-16-unit text message limit at render time
- As of `text-v13`, the institutional and fundamental factors' 🟢/🟡/
  🔴/⚪ light is decided by `app.domain.absolute_signal` from the
  factor's RAW value (5-day institutional net-buy ratio sign / latest
  monthly revenue YoY vs. a 10% threshold), never from the
  candidate-pool percentile that still separately feeds `total_score`
  unchanged — a percentile of 100 among today's candidates does not
  mean the underlying number is good in absolute terms. That
  percentile is still shown, just as its own separate "候選池相對分數"
  line, and degrades to a plain rank ("候選池排名：第 N / M") once the
  candidate pool is too small (under 10, warned; under 5, rank-only)
  for a percentile to be a meaningful statement. Every institutional-
  derived line (this factor's light, its relative-score line, and the
  independent 3-day net-buy tri-state section above) also states an
  explicit T-1 data-cutoff date, since FinMind's institutional-flow
  data for the report's own target date is never available at run
  time — if that cutoff resolves as stale (T-1 itself hasn't landed
  yet), the institutional light renders ⚪ (data unavailable)
  regardless of whatever raw ratio value happens to be present,
  rather than risk showing a confident color derived from an
  unconfirmed session. `liquidity`/`volume_price`/`risk_quality` are
  unaffected — their light is still directly the pool percentile —
  and `momentum` is unaffected — it was already using
  `bounded_momentum_score`'s absolute rule, never a percentile
- As of `text-v14`, the same 技術面 section gains a second, independent
  tri-state line — **低檔首板 (low position + first limit-up
  board)** — answering whether today's close is (a) the legal
  limit-up price, (b) near the same trailing-range low end as the
  `text-v9` line above, AND (c) NOT a continuation of a limit-up that
  already happened on the immediately preceding trading session (see
  Enrichment (FinMind) → 低檔首板 above for the full rule and the
  PROVISIONAL previous-session estimate it relies on). The two 技術面
  lines are fully independent of each other — a stock can be a
  genuine first board without having crossed its MA5 yet, or vice
  versa — and this line is likewise independent of the "momentum"
  scoring factor. The report footer explicitly calls out that the
  previous-session leg is an approximation, never presented as an
  official historical determination (originally a sentence in the
  "ℹ️ 模型說明" footer; a dedicated one-line note since `text-v15`). Rendering only ever reads the
  underlying `LowFirstLimitUpSignal.matched` field — the richer
  breakdown behind it (`is_low`, `range_position`,
  `previous_session_limit_up_estimated`) is carried on
  `StockFeatures`/`ReportStockView` for future explainability/
  debugging/backtesting use, not rendered in the LINE report yet
- As of `text-v15`, the long "ℹ️ 模型說明" methodology footer is no
  longer rendered in the LINE report — the methodology lives in this
  README instead, keeping every daily message shorter. The footer is
  reduced to two lines that are disclosures rather than explanations
  and are therefore kept: a one-line note that 低檔首板's
  previous-session check is an approximation
  (`FIRST_BOARD_APPROXIMATION_NOTE`), and the verbatim disclaimer
  (see [Disclaimer](#disclaimer)), which is always the report's last
  line. The "📌 功能進度" checklist at the top is unchanged. This is a
  display-only change; scoring, ranking, and signals are unaffected
- `REPORT_DRY_RUN=true` prints the report and forces LINE delivery off,
  regardless of `LINE_DELIVERY_MODE`. No LINE calls, GCS uploads or delivery
  DB writes occur. EPS observation writes can still occur whenever
  `DATABASE_URL` is configured (append-only, revision-safe).
- As of `flex-v1` the default LINE message is a Flex carousel, so
  `REPORT_DRY_RUN=true` also previews it **locally**: each stock's K-line
  chart is drawn to `flex_preview/<code>_<YYYYMMDD>.png` and the
  carousel is written to `flex_preview/carousel_NN.json` (paste into
  LINE's Flex Message Simulator) and `flex_preview/message_NN.json`
  (the full message object), with a size summary printed against LINE's
  limits. Set `REPORT_PREVIEW_DIR` to change the directory. Nothing is
  uploaded to GCS and nothing is sent: the hero URLs in the JSON are
  placeholders on `preview.invalid`, so the simulator shows a broken
  image there — open the PNG for the real chart. The plain-text report
  printed above it is what production sends only as the fallback

### Delivery

- `LINE_DELIVERY_MODE` selects one of three modes: `off` (default, no
  side effect), `push` (send to a single `LINE_TARGET_ID` — for
  testing a report-format change without notifying every subscriber),
  or `broadcast` (send to every friend of the Official Account — the
  real daily delivery to subscribers). Scheduled GitHub Actions runs
  are always `broadcast`. A manual `workflow_dispatch` run can choose
  `push`, which sends to the `LINE_TARGET_ID` repository secret; a
  manual run never counts toward the scheduled gate, so a test push
  cannot suppress the real broadcast. `daily_ranking.py` exits 1 if
  `push` is selected without a `LINE_TARGET_ID`
- Report content is deterministic for a given trading date/strategy
  version (no wall-clock timestamp embedded in it), which is what
  makes database-level idempotency actually hold across reruns
- The report FORMAT itself is separately versioned via
  `MESSAGE_VERSION` (currently `flex-v5` for the Flex carousel; the
  plain-text fallback report is `text-v17`) — bumped whenever the
  rendered template's shape or line semantics change, independent of
  `STRATEGY_VERSION`'s scoring-logic versioning, so a format-only
  change and a scoring-only change can each be tracked and
  idempotency-keyed without conflating the two
- As of `flex-v4` every card carries a **法人籌碼｜近10交易日** block
  (外資／投信／自營商 10-session net buy/sell in 張, streaks, 合計買超／賣超
  day counts, data cut-off date) and a tappable **📊 明細** URI action that
  opens a pre-rendered portrait PNG hosted next to the K-line charts
  (`institutional/YYYY/MM/DD/{stock_id}_{YYYYMMDD}_{hash}.png`, immutable).
  It is DISPLAY-ONLY: scoring, `FACTOR_WEIGHTS` and the existing 3-day /
  5-day institutional signals are untouched. If the 10 sessions cannot be
  fully confirmed the card says `⚪ 法人籌碼｜資料不足` and hides the button;
  a failed image upload drops only the button. Dry-run previews
  (`REPORT_DRY_RUN`) also write `*_institutional.png` next to the charts.
- As of `flex-v3` (still true in `flex-v5`) the carousel is preceded by a one-line plain-text
  headline (`每日漲停股量化觀察 MM/DD｜N 檔`, N = the total number of
  stocks shown), sent as its own delivery part: a one-carousel day is
  `p01-of-02` (headline) + `p02-of-02` (cards), and a 13-stock day is
  `p01-of-03` (headline) + two carousels. If any part fails the run
  fails and later parts are not attempted; a rerun that rebuilds the
  same `flex-v5` parts skips the ones already sent and resumes from the
  failed one. If a later rerun falls back to the plain-text report
  instead (`text-v17`), that is a different message version and
  therefore a separate delivery identity, not a resume
- Two intentionally separate idempotency mechanisms:
  a SHA-256 **database idempotency key** (trading date + strategy
  version + delivery target/scope + message version) for
  duplicate-delivery detection, and one UUID **`X-Line-Retry-Key`** per
  logical delivery part, generated when its row is first reserved and
  persisted with it, so every HTTP retry of that part — and a rerun that
  picks up the same reserved row after a crash — reuses the same key
  (LINE honors a retry key only for a limited time window)
- Push and Broadcast share one retry/409/4xx/5xx implementation in the
  LINE client, and one reserve→send→mark-success/failed orchestration
  in `DeliveryService`, so a future change to that logic can't
  silently apply to one send mode and not the other
- Since `text-v12`, a report that `render_daily_report_messages()`
  split into multiple LINE messages is delivered via
  `deliver_many()` / `deliver_broadcast_many()`, not a naive loop
  over `deliver()`/`deliver_broadcast()`: the database idempotency
  key is `(trading_date, strategy_version, target/scope,
  message_version)` and does NOT include message content, so reusing
  the SAME `message_version` for every part would make the second
  part's `reserve()` call collide with the first part's already-
  persisted row and raise `DeliveryContentConflict`. Each part
  instead gets its own per-part identity via
  `build_message_part_version()` (e.g. `text-v12:p01-of-03`), with
  the total part count baked into the string so a future run that
  splits into a different number of parts never collides with a
  prior day's keys. This gives per-part crash recovery for free — a
  crash after part 2 of 3 succeeds, followed by a rerun, correctly
  `SKIPPED_ALREADY_SENT`s parts 1-2 and only (re)sends part 3, using
  the exact same reserve→send→mark-success/failed machinery as a
  single-message delivery
- Broadcast has no single LINE target to hash into the idempotency key
  the way Push does; it reuses the same mechanism with a fixed logical
  scope label instead of changing the database schema — verified
  end-to-end against the real LINE API: first run → `SUCCESS`, rerun
  minutes later → `SKIPPED_ALREADY_SENT` with no second HTTP call

---


### Chart image hosting (GCS)

The Flex carousel's K-line hero images are PNGs hosted in a **public,
dedicated Google Cloud Storage bucket** (LINE fetches them over HTTPS).
Hosting is off until `CHART_GCS_BUCKET` is set; without it every card is
sent without a hero image (the push still succeeds).

One-time setup (replace the bucket name with your own — names are global):

```bash
gcloud config set project travel-audio-guide-508205
gcloud storage buckets create gs://taiwan-stock-lab-charts-508205 \
  --location=asia-east1 --uniform-bucket-level-access
# anyone may READ the (non-sensitive, hash-named) chart images
gcloud storage buckets add-iam-policy-binding gs://taiwan-stock-lab-charts-508205 \
  --member=allUsers --role=roles/storage.objectViewer
# the pipeline's service account may only CREATE objects (never overwrite/delete)
gcloud storage buckets add-iam-policy-binding gs://taiwan-stock-lab-charts-508205 \
  --member=serviceAccount:github-taiwan-stock-lab@travel-audio-guide-508205.iam.gserviceaccount.com \
  --role=roles/storage.objectCreator
```

Then set the repository **variable** (not a secret — the bucket name is
visible in every image URL) `CHART_GCS_BUCKET` under Settings → Secrets and
variables → Actions → Variables. If `allUsers` is rejected, an organization
policy (public access prevention) is blocking public buckets.

Verify with the real bucket, as the real identity: run the manual workflow
**chart-hosting-smoke** (Actions tab → Run workflow, on `main`). It uploads
a small PNG, re-uploads it (must report "already existed"), then fetches
the public URL anonymously and checks HTTP 200, `image/png`, an `immutable`
`Cache-Control`, and byte-for-byte equality. Locally the same check is
`python -m app.storage.smoke` with `CHART_GCS_BUCKET` set and Application
Default Credentials available (`gcloud auth application-default login`,
plus `GOOGLE_CLOUD_PROJECT`). Each run leaves one small
`charts/.../SMOKE_*` object; the pipeline account cannot delete it, so remove it
manually as an admin. Do NOT add a short-TTL lifecycle rule to `charts/`:
production images share that prefix, and old LINE cards would lose their
images.

The chart text needs a Traditional-Chinese capable font: both workflows
install `fonts-noto-cjk` on the runner; locally Microsoft JhengHei (Windows)
or PingFang TC (macOS) is picked up automatically, or point `CHART_FONT_PATH`
(and optionally `CHART_FONT_BOLD_PATH`) at a `.ttf`/`.otf` file.

#### Real-device check of the Flex carousel (one account)

The daily pipeline only produces a Flex card on a day when at least one
stock qualifies, so a real-device check cannot be scheduled. This manual
tool feeds three deterministic **synthetic** stocks (`E2E001`–`E2E003`,
names prefixed `【測試】`) through the production path — chart renderer,
real GCS upload, public-URL fetch, Flex builder, LINE push — and sends the
result to **one** account only (`LINE_TARGET_ID`):

```bash
python -m app.jobs.test_line_flex_push --no-send   # everything except the LINE push
python -m app.jobs.test_line_flex_push             # also push to LINE_TARGET_ID
```

It needs `CHART_GCS_BUCKET`, Application Default Credentials that may
create objects in the bucket, and (unless `--no-send`)
`LINE_CHANNEL_ACCESS_TOKEN` and `LINE_TARGET_ID` in the environment or
`.env`. It is deliberately fail-fast (any missing chart, unreachable hero
URL or Flex problem exits non-zero, unlike production's graceful
fallback), never touches the delivery database, and can never broadcast.
It validates rendering and hosting, not stock selection, P/E filtering,
risk policy or scoring. Each run leaves a few small `E2E00N_*.png`
objects under `charts/`; remove them manually as an admin.

On the phone, confirm in order:

1. A text message `每日漲停股量化觀察 MM/DD｜3 檔` arrives first, then the
   carousel (the chat-list preview of the carousel shows the same text).
2. The carousel scrolls sideways through three cards.
3. Each card shows its K-line image; the three test stocks cover the
   `低檔首板` badge, the `漲多過熱` badge and no badge.
4. The regulatory rows read as "not confirmed" / confirmed as expected,
   and no card shows buy/sell wording.

## Recent-focus rollout safeguards

- The built-in TWSE calendar covers 2026–2027 scheduled closures; emergency
  closures are not automatic. Extend the table for 2028 and later.
- Use the latest available market session for live-data preview; historical
  overrides can return WAITING_FOR_DATA because exchange APIs are latest-only.
- A message-version bump, text fallback, or changed part count can produce new
  delivery identities. Never broadcast the same trading date again merely to
  test the new format. Keep the display flag stable during a partial retry.
- `news-collect` remains enabled. Keep V6.7 frozen until the planned sample
  validation. No classification rules or database schema are changed here.

## Roadmap

- **News events (in progress)** — official-announcement ingestion,
  storage, preprocessing and recent-focus display exist (see Features → News Events). Still to
  come, in this order: LLM-assisted same-event grouping, category and
  neutral summary (strict schema validation, falling back to the original
  title on any failure), explainable event ranking with a stored score
  breakdown and a persisted per-run snapshot. A "更多新聞" button that replies on tap needs an HTTPS
  webhook receiver, which this batch-only project does not have yet (the
  same prerequisite as Phase 6 below); the alternative is a pre-rendered
  page linked by URI, like the 📊 明細 button
- **Phase 6** — Multi-recipient subscriber management: today's
  Broadcast mode sends to every current friend of the Official
  Account, which is intentionally simple for a small family/friend
  audience. If audience segmentation is ever needed (e.g. different
  content per subscriber tier), that requires a webhook receiver plus
  a subscriber table and would move to LINE's Multicast API instead.
- **Phase 7** — Performance tracking: T+1 / T+5 / T+20 returns, a fill
  simulation model that distinguishes signal return from assumed-fill
  return, and transaction cost modeling. The report already carries a
  placeholder note ("歷史分位及 T+1／T+5 統計尚未納入目前版本") so
  readers aren't left guessing why these numbers don't appear yet.
  `LowFirstLimitUpSignal.range_position` (a continuous value, not just
  the rendered boolean) was deliberately kept on `StockFeatures` ahead
  of this phase, so a future backtest doesn't need to recompute it
  from raw history.
- **Phase 8** — LLM-assisted report writing on top of the existing
  rule-based renderer, with strict JSON-schema validation and
  automatic fallback to the fixed template on any validation failure
- **Phase 9** — Productionization: real database migrations (Alembic
  is already a dependency but no migration workflow is wired in yet —
  schema changes currently go through a `checkfirst=True` bootstrap
  meant only for local/manual validation), Cloud Scheduler + Cloud Run
  Job as an alternative to GitHub Actions scheduling, and an optional
  web dashboard for historical ranking queries
- **Known data gaps** — `is_managed` (full-cash-delivery status) still
  has no wired-in official data source and remains `None` for every
  stock; `RiskPolicy.assess()` still accepts it as a parameter, it's
  just never supplied a non-`None` value yet. `is_attention` /
  `is_disposition` are now wired to TWSE's `announcement/notice` /
  `announcement/punish` and TPEx's `bulletin/attention` /
  `bulletin/disposal` endpoints (see Data Pipeline above) — a
  per-source fetch/parse failure leaves that market's flags `None`
  (unconfirmed) for the run, never silently coerced to `False`.
  `consecutive_limit_up_days` still has no reliable historical
  reference-price source and is not reconstructed from raw closing
  prices, since doing so would violate this project's own rule
  against inferring limit-up status via "previous close × 1.10." The
  one deliberate, narrow exception is
  `technical_low_first_limit_up_signal`'s single-day, PROVISIONAL
  `previous_session_limit_up_estimated` leg (see Enrichment (FinMind)
  → 低檔首板 above) — display-only, never fed into `RiskPolicy` or
  treated as a real `consecutive_limit_up_days` value, unlike a
  general reconstruction would be.
  EPS/financial-statement data is now ingested (TWSE's `t187ap06_L_ci`
  + TPEx's `t187ap06_O_ci` — see Enrichment above), so the report's
    基本面 section now answers the originally intended "revenue OR EPS"
    condition rather than revenue alone. The revision-safe
    `eps_cumulative_observations` table this relies on for a precise
    `first_seen_at` is optional at runtime, not a hard requirement: when
    `DATABASE_URL` isn't configured, the pipeline still computes
    `eps_growth_sustained` correctly, just with coarser (dataset-batch-
    level rather than first-truly-observed) availability dating — see
    Enrichment above. All remaining gaps are logged as an explicit
    warning on every run rather than silently assumed fixed, and are
    reflected per-stock in the report's dynamic "資料缺口" line (see
    Report Rendering above).

---

## Disclaimer

Every generated report includes, verbatim:

> 本清單依公開市場資料及固定量化規則產生，僅供研究與資料整理，不構成買進、賣出或持有建議。
>
> ("This list is generated from public market data and fixed
> quantitative rules. It is for research and data organization
> purposes only and does not constitute a recommendation to buy, sell,
> or hold any security.")

Promotional or advisory language ("必買/must buy," "明牌/hot tip,"
"保證獲利/guaranteed profit," "最佳買點/best pick") is explicitly
excluded and covered by tests (`tests/test_text_renderer.py`).

---

## Tech Stack

- **Python 3.12** — `dataclasses`, `Protocol`, and `StrEnum` used
  throughout to keep domain models explicit and dependency-light
- **Decimal** — all price, tick-size, and P/E-ratio arithmetic uses
  `Decimal`, never `float`, to avoid floating-point rounding errors in
  financial comparisons
- **pandas** — cross-sectional percentile normalization for
  multi-factor scoring
- **httpx** — HTTP client for market-data ingestion and the LINE
  Messaging API client; tested via `httpx.MockTransport` without any
  real network call
- **Hand-rolled retry loop** (no external retry library) for both
  market-data fetches and LINE sends — deliberately explicit so a
  LINE `X-Line-Retry-Key` can be pinned once, outside the loop, and
  reused across every attempt inside it; see `market_data_client.py`
  and `line_client.py`
- **SQLAlchemy** — ORM models for raw source payload snapshots and
  message delivery idempotency tracking
- **truststore** — routes TLS certificate verification through the
  OS trust store, working around a Python 3.13 + OpenSSL 3.5.x
  certificate-chain-validation issue observed when connecting to TPEx
- **PyYAML** — versioned strategy configuration (`config/strategy-v1.yaml`)
- **pytest** — unit and integration tests across data ingestion, risk
  policy, scoring, report rendering, and LINE delivery (push +
  broadcast)
- **GitHub Actions** — scheduled weekday job (every 30 minutes from
  18:00 to 23:30 Asia/Taipei, via the native `schedule.timezone`
  field) with a success-gate job, `concurrency` guards, and a manual
  `workflow_dispatch` trigger for backfilling a specific trading date
  or running a safe dry-run preview
- **Google Cloud SQL for PostgreSQL** — the persistent production
  database, reached from GitHub-hosted runners via the **Cloud SQL
  Auth Proxy** (checksum-pinned release) authenticated through
  **Workload Identity Federation** (`google-github-actions/auth`) — no
  long-lived service account key and no public database port opened to
  the internet

---

## Environment

- Python: `3.12+`
- PostgreSQL: for delivery idempotency tracking (`message_deliveries`
  table) and revision-safe EPS observations
  (`eps_cumulative_observations`). **Must be a persistent database**
  — not a local SQLite file — for any scheduled/CI environment, since
  GitHub Actions runners are ephemeral and a fresh SQLite file every
  run would defeat idempotency entirely. SQLite is fine for local
  manual testing only.
- Production database: **Google Cloud SQL for PostgreSQL**, accessed
  from GitHub Actions through the Cloud SQL Auth Proxy running on the
  runner itself. The `DATABASE_URL` secret therefore intentionally
  points at `127.0.0.1:5432` — that address only becomes valid once the
  workflow has started the proxy (see Git Workflow & CI/CD below).
  Connection chain:

  ```
  GitHub Actions OIDC token
    -> Workload Identity Federation
    -> impersonate a dedicated service account (roles/cloudsql.client only)
    -> Cloud SQL Auth Proxy on the runner (IAM + mTLS to the instance's public IP)
    -> 127.0.0.1:5432
    -> DATABASE_URL (postgresql+psycopg://...)
  ```

  GCP prerequisites: the Cloud SQL Admin API enabled, the instance
  having a public IP (no authorized networks needed — the proxy
  authenticates via IAM), a `roles/iam.workloadIdentityUser` binding on
  the service account scoped to this repository's
  `attribute.repository`, a provider attribute condition limiting
  tokens to this repository's `refs/heads/main`, and
  `roles/cloudsql.client` on the service account.

## Local Development

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate

pip install -r requirements.txt
```

### Useful commands

```bash
pytest -v                          # run the full test suite
pytest -x --tb=short               # fail fast, short traceback (mirrors CI)
python -m app.jobs.daily_ranking   # run the pipeline locally
python -m app.jobs.news_spike      # check TWSE/TPEx announcement endpoints against live data (no DB, no LINE)
python -m app.jobs.news_collect    # store today's announcements in raw_articles (needs DATABASE_URL)
```

### Configuration

Strategy thresholds and factor weights are centralized in
`config/strategy-v1.yaml` and never hardcoded into domain logic.
When tuning thresholds after backtesting, create a new
`strategy_version` (e.g. `rule-v1.2.0`) rather than overwriting the
existing file, so historical ranking results keep a stable reference
baseline.

News-module settings (planned window lengths and ranking weights) live
separately in `config/news-v1.yaml` and follow the same rule: tune by
creating a new version, not by overwriting. No code reads that file yet.

Environment variables consumed by the job (see
`.github/workflows/daily-limit-up-ranking.yml`):

| Variable                    | Purpose                                                                                      |
|-----------------------------|------------------------------------------------------------------------------------------------|
| `FINMIND_TOKEN`             | FinMind API token                                                                            |
| `DATABASE_URL`              | PostgreSQL connection string (delivery idempotency + EPS observations); in CI, `127.0.0.1:5432` via Cloud SQL Auth Proxy |
| `TARGET_TRADING_DATE`       | Manual override for `workflow_dispatch` backfills; defaults to today                         |
| `REPORT_DRY_RUN`            | `true` → print report and force LINE delivery off |
| `NEWS_FOCUS_DISPLAY`        | `off` disables recent-focus display (default on); GitHub repository variable of the same name |
| `REPORT_PREVIEW_DIR`        | Directory for the dry-run Flex preview files (default `flex_preview`) |
| `CHART_GCS_BUCKET`          | GCS bucket for the Flex K-line images. Empty/unset → cards are sent without a hero image (repository **variable**, not a secret) |
| `CHART_PUBLIC_BASE_URL`     | Optional public base URL for the images (CDN / custom domain); default `https://storage.googleapis.com/<bucket>` |
| `CHART_FONT_PATH`           | Optional `.ttf`/`.otf` used for chart text instead of the auto-detected CJK font (`CHART_FONT_BOLD_PATH` for the bold face) |
| `LINE_DELIVERY_MODE`        | `off` (default) / `push` (single target) / `broadcast` (all OA friends)                      |
| `LINE_CHANNEL_ACCESS_TOKEN` | Required when `LINE_DELIVERY_MODE` is `push` or `broadcast`                                  |
| `LINE_TARGET_ID`            | Required only when `LINE_DELIVERY_MODE=push` (CI: repository secret `LINE_TARGET_ID`, manual test runs only)      |

> **Note:** TWSE's `announcement/notice` (attention) endpoint only
> ever reports the current calendar day's data — it has no verified
> historical date-query parameter. A `TARGET_TRADING_DATE` backfill
> for a date other than today will correctly fail this one source
> (logged, non-fatal) rather than risk mismatching a different day's
> attention list; the rest of the pipeline still completes normally.

---

## Testing

```bash
pytest -v
```

- Unit tests for tick-size bands, the official TWSE limit-up worked
  example, and a tick-by-tick walk-up reference implementation used to
  regression-test every tick-size boundary crossing
- Candidate-pool tests covering instrument-type exclusion, minimum
  turnover exclusion, sort-and-cap-at-50 behavior, and non-limit-up
  exclusion
- Valuation-filter and valuation-mapper tests covering the full
  `0 < P/E <= 20` boundary table, fail-closed handling of missing or
  invalid P/E, and the look-ahead-safe "newest available date at or
  before target" date-matching policy (including the staleness ceiling
  that catches a genuinely stalled valuation source)
- Enrichment tests covering independent fail-soft behavior across
  price-history, institutional-flow, and monthly-revenue fetches, a
  look-ahead-bias regression test for revenue YoY (a figure is only
  usable once its own disclosure date has passed, not just once its
  calendar month has), dedicated tests for the 3-day institutional
  net-buy sign check (`build_institutional_net_buy_positive`)
  confirming it uses a strict `> 0` comparison, returns `None` rather
  than a partial answer when any required session lacks data, and can
  legitimately disagree with the 5-day scoring ratio for the same
  stock without that being a bug, and dedicated tests for the
  low-position/early-rally technical signal
  (`build_low_with_rising_signal`) confirming the 20-session range
  position and the 5-day moving-average crossover are each evaluated
  independently, that a stock already sitting above its MA5 for a
  while is correctly distinguished from one just crossing above it
  today, and that a degenerate flat trading range never triggers a
  division-by-zero
- Dedicated tests for the low-position/first-limit-up-board sibling
  signal (`build_low_first_limit_up_signal`,
  `estimate_previous_session_limit_up`) covering the short-circuit on
  `is_close_limit_up=False` (the overall result is `False` without
  even attempting the range/previous-session checks), the genuine
  first-board happy path against the full
  `LowFirstLimitUpSignal` breakdown (`is_low`, `range_position`,
  `previous_session_limit_up_estimated`, and the always-`True`
  `previous_session_check_provisional` marker), a stock whose previous
  session was itself already a limit-up (a connected board, not a
  first one), a stock that is a genuine first board but outside the
  low-range threshold, the duplicate-trading-date defense leaving
  BOTH sub-checks unresolved (not just the range one, since a
  duplicate date makes the whole window untrustworthy), and — the
  core explainability regression — a stock with fewer than 20 valid
  trailing sessions but at least 2, confirming
  `previous_session_limit_up_estimated` still resolves on its own
  even though `is_low`/`matched` correctly stay `None`
- Revenue-growth-sustained signal tests
  (`build_revenue_growth_sustained_signal`) confirming the 3-month
  window is built from STRICTLY CONSECUTIVE calendar months walking
  backward from the latest available month — never "whichever 3
  months happen to have data" — including a dedicated regression test
  for a gap month inside the window (a missing calendar month must
  not be silently bridged by an older month, which would otherwise
  produce a false "sustained" reading) and a calendar year-boundary
  test (December → January rollover). Also covered: the requirement
  that the LATEST month individually clear the threshold even when
  older months in the window pass, a single soft (non-passing) month
  elsewhere in the window not by itself breaking an otherwise-
  sustained trend, and the same no-look-ahead / no-best-effort
  philosophy as `build_revenue_yoy` — any single unresolvable required
  month (missing current-side point, or missing/non-positive
  previous-year denominator) makes the whole signal `None` rather than
  a partial-window guess
- EPS pipeline tests spanning every layer independently plus one
  end-to-end integration test: `financial_statement_client.py`'s TWSE
  JSON / TPEx CSV fetch and parse (including a real-shaped BOM-prefixed
  TPEx CSV response, to catch a BOM leaking into the first header's
  key and silently making every row look like it's missing that
  field), `eps_mapper.py`'s row-dropping rules, `eps_period_converter.py`'s
  cumulative-to-standalone conversion, `eps_growth_builder.py`'s YoY
  and sustained-growth threshold/window logic and its revenue-OR-EPS
  tri-state combiner's full truth table, `eps_observation_repository.py`'s
  revision-safety guarantee (a restated value gets a new row and a new
  `first_seen_at`; re-observing an unchanged value never overwrites the
  original `first_seen_at`, proven with a case where naive `float`
  comparison would otherwise wrongly treat two textually-identical
  figures as different due to binary floating-point noise), and one
  full `daily_ranking.run()` integration test that feeds a real
  TWSE `t187ap06_L_ci`-shaped JSON response all the way through to the
  actual rendered report text — not just verified piecewise the way
  each layer's own unit tests do it
- Regulatory-mapper tests (TWSE HTML via `twse_regulatory_mapper.py`,
  TPEx JSON via `regulatory_mapper.py`) covering exact-announcement-date
  matching for attention data vs active-period matching for
  disposition data, title/date-range validation that raises rather
  than silently trusting a wrong-day or malformed response, and an
  end-to-end regression proving a real attention/disposition hit flows
  all the way from the raw fetch through to the rendered report text
- Risk-policy tests covering tri-state input handling (an unconfirmed
  status is never scored as if it were confirmed clean), the
  `rule-v1.2.0` allowed-but-flagged default for disposition/managed
  stocks alongside the still-available hard-exclusion configuration,
  and threshold-driven soft flags
- Scoring tests covering factor-weight integrity, liquidity ordering,
  missing-factor renormalization (never backfilled with a neutral
  score), and Top-N selection under a data-completeness floor
- Explainable-signal tests (`test_signal_explainer.py`) covering all
  six `explain_*` functions: that liquidity's reason is built from
  today's turnover alone (never the 20-day average ratio, which is
  supplemental-only and never affects `data_status`), that
  fundamental's reason never mentions EPS, that momentum correctly
  distinguishes "genuinely weak" from "overheated" wording and never
  mislabels a decent, non-overheated score as overheated, and a
  dedicated regression test confirming risk_quality merges every
  currently-penalizing flag into its reason even when 3+ flags fire
  at once (a prior version silently truncated to the first two)
- Signal-light and tri-state regulatory-status renderer tests covering
  all six factors' emoji/word mapping (including the "unconfirmed ≠
  confirmed clean" distinction for attention/disposition/managed), a
  dynamic-missing-reason regression test guarding against the old
  stale-hardcoded-sentence bug recurring once a previously-unwired
  input gets wired in, attention-vs-disposition time-semantics
  regression tests confirming the two can disagree without being a
  contradiction, a momentum-overheating regression test confirming a
  low momentum score paired with `HIGH_FIVE_DAY_RETURN` renders "漲多
  過熱" rather than the generic "weak" label, a 法人籌碼 tri-state
  rendering test confirming it stays independent of the
  "institutional" signal-light score for the same stock, a 技術面
  tri-state rendering test confirming it stays independent of the
  "momentum" signal-light score for the same stock (both for the
  `text-v9` low-position/early-rally line and the `text-v14`
  low-position/first-board line — including a dedicated test proving
  the two 技術面 lines are independent of EACH OTHER, not just of
  momentum), a 基本面 tri-state rendering test confirming it stays
  independent of the "fundamental" signal-light score for the same
  stock, dedicated tests for the revenue-OR-EPS combined headline's
  tri-state-OR truth table (including the case where one component is
  confirmed `False` and the other is still unknown — the combined
  result must stay unconfirmed, never prematurely resolve to "否" just
  because one side already has an answer), a progress-checklist
  regression test confirming the "基本面" line correctly flips from ⬜
  to ✅ with wording that no longer claims EPS isn't wired in, and a
  matching progress-checklist regression test (in both
  `render_daily_report`'s and `render_no_qualified_stock_report`'s
  independent checklists) confirming "低檔首板" flips from ⬜ to ✅
  and that the footer explicitly names the previous-session check as
  an approximation
- Multi-message report-packing tests (`test_text_renderer.py`)
  confirming `render_daily_report_messages()` splits a
  no-longer-single-message-sized Top N report into multiple messages
  each within the LINE limit, that a small report still stays a
  single message, that no single stock's block is ever split across
  two messages, and that `render_daily_report()` (the single-string,
  backward-compatible API) correctly raises once a fully-populated
  Top 10 no longer fits in one message
- Report-renderer tests asserting the disclaimer is always present,
  that promotional language never appears in output, that
  candidate/eligible counts are labeled accurately, that a
  disposition stock's rendered period/reason never leaks the full
  legal-text description, and a regression test confirming each
  stock's "今日排名" denominator matches the actual number of stocks
  listed that day rather than the configured `ranking_limit` (while
  the "顯示 Top N" / "展示範圍" lines still correctly reflect
  `ranking_limit` itself)
- LINE client tests using `httpx.MockTransport` to simulate 200 / 409
  / 429 / 500 responses for both Push and Broadcast endpoints,
  verifying retry-key propagation, duplicate handling, and
  retry/backoff behavior — no real token required
- Delivery-service and end-to-end `daily_ranking.run()` tests covering
  first-send/rerun idempotency for both Push and Broadcast, confirming
  they're tracked as independent deliveries, and a direct regression
  test asserting report content stays byte-identical across a real
  wall-clock time gap (a prerequisite for delivery idempotency to hold
  at all)
- Multi-part delivery tests (`test_delivery_service.py`) covering
  `deliver_many()`/`deliver_broadcast_many()`'s per-part idempotency
  identity, that a rerun of an already-fully-delivered multi-part
  report skips every part without a new LINE call, and a crash-
  recovery regression test simulating a mid-batch failure (part 1
  succeeds, part 2 fails) followed by a rerun that correctly skips
  part 1 and resumes from part 2
- Retry-policy tests (`test_market_data_client.py`) covering the 5xx
  retry-then-succeed path, bounded retry exhaustion for a persistent
  5xx (propagating the original `HTTPStatusError` rather than retrying
  forever), and confirming 4xx responses are never retried — a
  regression test born directly from a real TPEx 520 incident
  encountered in production

- Absolute Signal / Relative Score separation tests
  (`test_absolute_signal.py`, `test_normalization.py`) covering the
  institutional/fundamental gate boundaries (`>0`/`=0`/`<0`,
  `>=10%`/`>=0%`/`<0%`, and `None` → unconfirmed rather than a guessed
  color) in isolation, plus `relative_score_sample_size`/
  `rank_within_pool`'s tie-handling and missing-value behavior;
  `test_institutional_flow_builder.py` covering
  `resolve_institutional_data_cutoff`'s three T-1 cases (confirmed
  current, resolved-but-unconfirmed/stale, and unresolvable — no
  trading-day history at all) independent of whether the ratio/3-day
  calculations themselves succeed; `test_text_renderer.py` covering
  the rendered Absolute-Signal-vs-Relative-Score disagreement case
  (a negative raw value that still ranks best in the candidate pool
  must never render 🟢), the small-sample percentile-to-rank degrade
  at both threshold boundaries, and a dedicated regression test for
  the T-1-stale defensive invariant (a present-but-unconfirmed raw
  value must render ⚪, never the color its own sign would otherwise
  imply); and end-to-end tests (`test_report_builder.py`,
  `test_daily_ranking.py`) proving the full
  `ScoredStock -> build_report_stocks() -> render_daily_report()`
  chain — not each layer's own isolated unit tests — produces the
  correct light and that `total_score` is provably unaffected by
  which Absolute Signal ends up rendered

- News-module tests (`test_announcement_mapper.py`,
  `test_announcement_client.py`, `test_news_models.py`,
  `test_news_preprocess.py`, `test_news_repository.py`,
  `test_news_classify.py`, `test_news_spike.py`, `test_news_select.py`,
  `test_news_service.py`, `test_news_runs.py`, `test_news_loader.py`,
  `test_news_collect.py`, `test_news_validate.py`) covering ROC date/time parsing (an empty time is
  `None`, never midnight), header cleanup (stray spaces and BOM),
  loud failure on a missing required column vs. counted per-row drops,
  the 13:30 盤後 boundary, rejection of naive datetimes and empty URLs,
  window filtering on `published_at` rather than `fetched_at`,
  de-duplication that never merges distinct announcements sharing one
  source URL, clustering that never crosses stock codes, raw snapshotting
  and 4xx-not-retried behavior through the real `MarketDataClient` base
  with `httpx.MockTransport`, a spike run where one market fails while
  the other is still reported, and an idempotent SQLite repository
  round-trip that preserves `original_url = None`. No test touches the
  network

See the badge at the top of this file for current test status.

---

## Architecture

Clean separation between data ingestion, domain rules, report
rendering, and delivery:

```
app/domain/          Pure business logic — no I/O, no framework dependency
  price_ticks.py         Tick-size table + limit-up price calculation
  limit_up.py             Close-limit-up vs touched-limit-up detection
  models.py                StockMaster / DailyPrice / StockValuation /
                            RegulatoryRiskStatus, decoupled from any
                            data source
  features.py               StockFeatures, including risk_missing_inputs
                            (carried through from RiskAssessment),
                            institutional_net_buy_3d_positive,
                            institutional_data_cutoff (see
                            institutional_flow_builder.py below),
                            technical_low_with_rising_signal,
                            technical_low_first_limit_up_signal (its
                            structured LowFirstLimitUpSignal sibling —
                            see technical_signal_builder.py below),
                            fundamental_growth_sustained (revenue-only),
                            and eps_growth_sustained (its independent
                            EPS sibling — all display-only)
  candidate_builder.py     Common-stock filtering + turnover ranking
  valuation_filter.py       P/E ratio hard eligibility filter (0 < P/E <= 20)
  feature_builder.py        Trailing price-history factor computation
  technical_signal_builder.py
                             Two independent, look-ahead-safe display
                             signals, neither a scoring factor:
                             build_low_with_rising_signal() (20-session
                             range position + 5-session MA crossover)
                             and build_low_first_limit_up_signal()
                             (today's legal limit-up price, reusing
                             CandidateBuilder's own is_close_limit_up,
                             + the same range check + a PROVISIONAL
                             single-day estimate of whether the
                             PREVIOUS session itself closed at its own
                             limit-up price, via
                             estimate_previous_session_limit_up()),
                             which returns a structured
                             LowFirstLimitUpSignal dataclass rather
                             than a bare bool so is_low and the
                             previous-session estimate stay visible
                             even when the overall matched result is
                             None
  institutional_flow_builder.py
                             Institutional net-buy ratio (5-day, scoring
                             factor) and net-buy positive sign check
                             (3-day, display-only) — both look-ahead-safe;
                             also resolve_institutional_data_cutoff(),
                             which determines the explicit T-1 data-cutoff
                             date to display alongside both of the above,
                             independent of whether either calculation
                             itself succeeds (FinMind's institutional-flow
                             data for the report's own target date is
                             never available at run time — see
                             InstitutionalDataCutoff's own docstring)
  absolute_signal.py         Maps a factor's RAW value (institutional
                             net-buy ratio sign / revenue YoY vs. a 10%
                             threshold) to its ABSOLUTE financial-meaning
                             🟢/🟡/🔴/⚪, completely independent of the
                             candidate pool — see Multi-Factor Scoring and
                             Report Rendering above for why a percentile-
                             best value isn't necessarily good in absolute
                             terms. Scoped to institutional/fundamental
                             only; momentum already uses an absolute rule
                             via bounded_momentum_score and needs no gate
                             here
  monthly_revenue_builder.py
                             Revenue YoY (look-ahead-safe via available_at,
                             scoring factor) and an independent
                             revenue-growth-sustained display signal
                             (latest month >= 10% AND at least 2 of the
                             trailing 3 STRICTLY CONSECUTIVE calendar
                             months >= 10%; a gap month inside the window
                             is never bridged by an older month) — both
                             computed from the same fetched monthly-
                             revenue points, no second API call
  risk_inputs.py             Reliable/heuristic RiskPolicy input reconstruction
  risk_policy.py              Tri-state hard exclusion + soft risk flagging,
                              configurable allow/exclude per official flag,
                              and RISK_FLAG_PENALTIES — the single source
                              of truth for which flags actually deduct from
                              risk_quality_raw vs. which are display-only
  scoring.py / normalization.py
                             Multi-factor scoring, Top-N selection,
                             risk_missing_inputs propagation to
                             ScoredStock, (normalization.py)
                             MOMENTUM_IDEAL_LOW/HIGH/DANGEROUS_HIGH as
                             named constants shared with
                             app.reports.signal_explainer so the scoring
                             rule and its explanation never drift apart,
                             and (scoring.py) relative_sample_size/
                             relative_rank per RELATIVE_SCORE_FACTORS —
                             additive report-layer metadata for the
                             small-sample percentile-to-rank degrade (see
                             Report Rendering above) that never feeds back
                             into total_score/data_completeness/
                             factor_scores itself
  eps_growth_builder.py       Standalone quarterly EPS YoY + sustained-growth
                            signal, and the revenue-OR-EPS tri-state OR
                            combiner used at the report-rendering layer

app/ingestion/        Data source integration
  trading_calendar.py     Trading-day checks
  market_data_client.py    Raw-snapshot-first ingestion clients with
                            bounded, exponential-backoff retry on both
                            transient timeouts and HTTP 5xx server errors
                            (4xx responses fail fast, never retried),
                            including TWSE/TPEx attention + disposition
                            fetches
  financial_statement_client.py
                             Unified TWSE (t187ap06_L_ci JSON) / TPEx
                            (t187ap06_O_ci CSV) financial-statement fetch
                            client + row parsers, feeding the EPS pipeline
  finmind_mapper.py / twse_mapper.py / tpex_mapper.py
                             Provider-specific row parsing
  valuation_mapper.py       TWSE/TPEx P/E ratio row parsing
  regulatory_mapper.py       TPEx attention/disposition JSON parsing
  twse_regulatory_mapper.py  TWSE attention/disposition HTML parsing
  eps_mapper.py               Raw cumulative-EPS row parsing (TWSE/TPEx
                            general-industry income-statement rows)
  eps_availability_resolver.py
                             Resolves each EPS point's look-ahead-safe
                            available_at: first_seen_at (from the revision-
                            safe observation DB) when known, else the
                            dataset's own batch report date
  eps_period_converter.py    Converts cumulative (year-to-date) EPS into
                            genuine standalone per-quarter EPS
  announcement_client.py    TWSE / TPEx 每日重大訊息 fetch client (a
                            MarketDataClient subclass, source name "mops")
  announcement_mapper.py    Announcement rows -> RawArticle; loud on a
                            missing column, per-row drop counting

app/reports/           Report rendering
  report_builder.py         ScoredStock + StockFeatures -> ReportStockView
                            adaptation, merging in official regulatory detail,
                            factor_scores, volume_ratio_20d,
                            institutional_net_buy_3d_positive,
                            technical_low_with_rising_signal,
                            technical_low_first_limit_up_signal (the
                            full LowFirstLimitUpSignal, not just its
                            matched bool — carried through unchanged
                            for future report/explainability use),
                            fundamental_growth_sustained,
                            eps_growth_sustained, risk_missing_inputs,
                            (as of text-v12) the raw per-factor inputs
                            (turnover, average_turnover_20d, return_5d,
                            return_20d, institutional_net_buy_ratio_5d,
                            revenue_yoy, risk_quality_raw) that
                            signal_explainer.py needs to explain each
                            factor_scores value — revenue and EPS are
                            passed through as their OWN independent fields,
                            never pre-combined here — and (as of text-v13)
                            institutional_data_cutoff/relative_sample_size/
                            relative_rank, unchanged from StockFeatures/
                            ScoredStock
  signal_explainer.py         Turns each of the six scoring factors' raw
                            input + its already-computed 0-100 score into
                            1-3 fixed-template, verifiable reasons — no
                            LLM. Strictly separates reasons (what actually
                            drove the score) from supplemental (verifiable
                            but non-scored context); merges all currently-
                            penalizing risk flags into one line rather than
                            truncating; never decides the emoji/level-word,
                            only explains why a score landed where it did
  text_renderer.py            Fixed-template LINE-compatible text output:
                            per-factor signal lights (with a momentum-
                            overheating override; institutional/
                            fundamental delegate their light to
                            app.domain.absolute_signal as of text-v13 —
                            see Report Rendering above) each backed by
                            signal_explainer's reasons, tri-state
                            regulatory status with distinct
                            per-day-announcement vs active-period wording,
                            a 法人籌碼 tri-state institutional net-buy
                            display (with its own T-1 cutoff line as of
                            text-v13), a 技術面 section with two
                            independent tri-state lines (low-position/
                            early-rally as of text-v9, low-position/
                            first-limit-up-board as of text-v14 — reading
                            only LowFirstLimitUpSignal.matched), a 基本面
                            section combining revenue and EPS
                            growth-sustained via a tri-state OR at render
                            time (with both components still shown as
                            sub-lines), limit-up structure, a dynamically
                            built risk_quality gap explanation,
                            render_daily_report_messages() /
                            _pack_report_messages() (as of text-v12) for
                            splitting a fully-populated report across
                            multiple LINE messages when it exceeds the
                            5000-UTF-16-unit single-message limit, and
                            (as of text-v13) the Relative Score display
                            (_render_relative_score_lines, with its
                            small-sample percentile-to-rank degrade) and
                            the institutional T-1 cutoff line
                            (_render_institutional_cutoff_line)

app/news/              News-event domain (pure logic, no I/O)
  models.py                RawArticle / StockEvent / RankingBreakdown,
                           ContentLevel, SummaryType, and the 13:30
                           盤後 rule driven by published_at only
  preprocess.py            Window filter, exact de-duplication, title
                           normalization, similarity clustering into
                           candidate groups
  classify.py              Rule-based event typing of announcement
                           titles (財報, 股利, 人事異動, ...) and the
                           "filed on behalf of a subsidiary" flag
  select.py                One representative notice per stock: importance
                           tier, per-type priority, newest first publication
  service.py               select_news: 3-day window widened to 5, 17:00
                           cutoff, HAS_EVENT / NO_SUITABLE_EVENT
  runs.py                  CollectionRun: one record per source per
                           collection run
  loader.py                Storage-backed snapshot: checks collection runs,
                           then calls select_news

app/clients/           External API clients
  line_client.py             LINE Messaging API push/broadcast client
  idempotency.py              Idempotency key + retry key derivation

app/delivery/          Delivery orchestration
  service.py                 Reserve -> send -> mark-success/failed, for
                            both Push and Broadcast, plus (as of text-v12)
                            deliver_many()/deliver_broadcast_many() for a
                            multi-message report — each part gets its own
                            idempotency identity via
                            build_message_part_version() so a crash
                            mid-batch and a subsequent rerun correctly
                            skip already-succeeded parts and resume from
                            the failed one

app/db/                SQLAlchemy ORM models
  models.py                    IngestionRun, RawSourcePayloadRow,
                            MessageDelivery, and the revision-safe
                            EpsCumulativeObservation table (unique on
                            stock_id + fiscal_year + quarter +
                            cumulative_eps, so a restated figure gets its
                            own row and its own first_seen_at rather than
                            overwriting the original disclosure's)
  delivery_repository.py     Delivery idempotency persistence
  eps_observation_repository.py
                             Revision-safe first_seen_at read/write —
                            observe() never overwrites an existing row's
                            first_seen_at once a given EPS value has been
                            recorded once, the same crash/concurrency-safe
                            "insert, catch the UNIQUE-constraint conflict,
                            return the existing row" pattern as
                            delivery_repository.py
  news_models.py             raw_articles and news_collection_runs tables
                             (+ ensure_news_tables())
  news_repository.py         Idempotent raw-article save / window load,
                             per-run collection records

app/jobs/              Scheduled job entry points
  daily_ranking.py            Full pipeline orchestration
  news_spike.py               Manual check of the announcement endpoints
                              against live data (no DB, no LINE)
  news_collect.py             Idempotent daily store of TWSE/TPEx
                              announcements into raw_articles
  news_validate.py            Read-only check of stored announcements:
                              classification, picks, review samples
```

---

## Git Workflow & CI/CD

- Feature-branch workflow: one branch per unit of work, merged into
  `main` via Pull Request once its test suite is green
- Commit messages follow a structured, scope-prefixed summary format
  (`feat:`, `fix:`, `chore:`) so `git log` doubles as a changelog
- Two GitHub Actions workflows:
  - `tests.yml` — runs the full test suite on every push/PR, no
    external credentials required; this is what the Tests badge above
    reflects
  - `daily-limit-up-ranking.yml` — the production pipeline, triggered
    every 30 minutes from 18:00 to 23:30 Asia/Taipei on weekdays
    (`cron: "0,30 18-23 * * 1-5"` with `timezone: "Asia/Taipei"`).
    Stops at 23:30 so every attempt belongs to one Taiwan calendar
    day. Structured as two jobs:
    - `gate` (`actions: read` only) refuses any ref other than
      `refs/heads/main`, then pins the intended trading date from the
      run's own `created_at` timestamp rather than the current clock —
      GitHub can delay scheduled triggers, so a trigger created outside
      the 18:00–23:59 Taipei window (e.g. a 23:30 run delayed past
      midnight) is skipped instead of processing the next day. It then
      queries this workflow's run history and skips everything if a
      scheduled run's `ranking` job (not merely the workflow run, since
      GitHub reports skipped jobs as success) already succeeded for that
      date — so a failure
      (exit 1, or exit 2 `WAITING_FOR_DATA`) is retried 30 minutes
      later, and the first success ends the evening's attempts without
      re-fetching TWSE/TPEx/FinMind or re-scoring. The pinned date is
      passed to `ranking` as `TARGET_TRADING_DATE`, so a run that
      starts late still processes the evening it was scheduled for
    - `ranking` (`contents: read` + `id-token: write` only; runs only
      on `refs/heads/main`) authenticates to GCP via Workload Identity Federation, starts
      the checksum-verified Cloud SQL Auth Proxy on `127.0.0.1:5432`,
      runs a `SELECT 1` connectivity check to fail fast on
      IAM/credential problems, then runs `python -m app.jobs.daily_ranking`.
      Scheduled runs are always a live broadcast; pytest is not
      re-run here since `tests.yml` already gates `main`
    - Manual `workflow_dispatch` accepts `trading_date`, `dry_run`
      (default on — forces `LINE_DELIVERY_MODE=off`, since the two
      dry run also forces delivery off in code) and `delivery_mode` (`off` /
      `push` / `broadcast`)
  - Three independent layers prevent duplicate sends: the `gate` job
    (avoids re-running the pipeline after a success), the
    `message_deliveries` database idempotency key (avoids a duplicate
    LINE send even if the pipeline does re-run, including per-part
    crash recovery), and the per-request `X-Line-Retry-Key` (avoids
    LINE processing one in-flight HTTP retry twice). The `concurrency`
    group (with `queue: max`, so a pending retry is queued rather than
    replaced by the next trigger) only prevents overlapping execution
  - Production credentials are main-only on both sides: the workflow
    refuses non-main refs, and the GCP Workload Identity provider's
    attribute condition restricts `assertion.ref` to
    `refs/heads/main` — the GCP-side condition is the real enforcement
    boundary, since another branch could edit the workflow file itself
- Automated AI-assisted code review via CodeRabbit on every Pull
  Request to identify potential bugs, security concerns,
  maintainability issues, and consistency violations before merging
- Secrets (`FINMIND_TOKEN`, `DATABASE_URL`, `LINE_CHANNEL_ACCESS_TOKEN`)
  are injected via GitHub Actions secrets and never committed to the
  repository. GCP access uses Workload Identity Federation, so no
  service account key is stored as a secret at all; the non-secret
  GCP identifiers (project, WIF provider, service account, Cloud SQL
  instance connection name) live in the workflow's top-level `env:`

---

## Project Structure

> High-level overview, not an exhaustive file listing.

```
taiwan-stock-lab-python
├─ app
│  ├─ domain              # Pure business logic (see Architecture above)
│  ├─ news                 # News-event domain models and preprocessing
│  ├─ ingestion             # Market data providers and raw snapshot clients
│  ├─ reports                # Report rendering
│  ├─ clients                # External API clients (LINE, idempotency)
│  ├─ delivery                # Delivery orchestration
│  ├─ db                       # SQLAlchemy ORM models
│  └─ jobs                     # Scheduled job entry points
├─ config
│  ├─ strategy-v1.yaml     # Versioned candidate/risk/factor-weight configuration
│  └─ news-v1.yaml          # News-module windows and ranking weights (not yet read by code)
├─ tests                    # Mirrors app/, one module per domain component
├─ .github
│  └─ workflows
│     ├─ tests.yml           # Test-only CI, drives the README badge
│     └─ daily-limit-up-ranking.yml
├─ requirements.txt
└─ README.md
```

---

## Credits

This project is created for independent learning and demonstration
purposes.

---

## Notes

All market data references (TWSE, TPEx, FinMind) are used for
research and educational purposes only. Verify current rules, quotas,
and licensing terms directly with each provider before relying on this
project for anything beyond personal research.

---

## License

This repository is intended for learning and demonstration.

If you plan to open-source it, please choose a license and confirm
that any public distribution or paid offering built on top of it has
been separately reviewed for compliance with securities investment
advisory regulations in your jurisdiction — a disclaimer alone does
not satisfy that requirement.
