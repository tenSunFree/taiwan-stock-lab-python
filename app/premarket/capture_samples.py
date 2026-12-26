"""Read-only premarket endpoint checks. Only httpx is required. No DB or LINE.
Default writes metadata only. --save-values stores selected numeric fields locally.
Dates are independent: --tw-date cash close, --us-date New York, --tx-date TX attribution.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from uuid import uuid4

import httpx

TZ = timezone(timedelta(hours=8))
FM = "https://api.finmindtrade.com/api/v4/data"
TWSE = "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX"
TPEX = "https://www.tpex.org.tw/openapi/v1/tpex_index"
TX = "https://openapi.taifex.com.tw/v1/DailyMarketReportFut"
VIX_HOME = "https://www.taifex.com.tw/cht/7/vixDaily3MNew"
VIX_DIR = "https://www.taifex.com.tw/file/taifex/Dailydownload/vix/log2data/"
# Publication times differ by endpoint. Always verify dates and the contract.
TX_WEB = "https://www.taifex.com.tw/cht/3/futDailyMarketReport"
WEB_AGENT = {"User-Agent": "Mozilla/5.0"}
US = {"us_vix": "^VIX", "ixic": "^IXIC", "sox": "^SOX", "tsm": "TSM"}
D = Decimal


class NotReady(ValueError):
    pass


class Limited(ValueError):
    pass


class Denied(ValueError):
    pass


class Schema(ValueError):
    pass


def day(s):
    s = str(s).strip().replace("-", "").replace("/", "")
    if not s.isascii() or not s.isdigit():
        raise Schema()
    if len(s) == 7:
        s = str(int(s[:3]) + 1911) + s[3:]
    if len(s) != 8:
        raise Schema()
    return datetime.strptime(s, "%Y%m%d").date()


def number(x, positive=False):
    raw = str(x).strip().replace(",", "").removesuffix("%")
    if not re.fullmatch(r"[+-]?\d{1,13}(?:\.\d{1,16})?", raw):
        raise Schema()
    x = D(raw)
    if positive and x <= 0:
        raise Schema()
    return x


def pct(value, base):
    return (value - base) * 100 / base


def only(rows):
    if not rows:
        raise NotReady()
    if len(rows) != 1:
        raise Schema()
    return rows[0]


def require_list(data):
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise Schema()
    return data


def taiex(rows, expected):
    entries = require_list(rows)
    if entries and not any("指數" in x and "日期" in x for x in entries):
        raise Schema()
    r = only(
        [
            x
            for x in entries
            if x.get("指數") == "發行量加權股價指數" and day(x["日期"]) == expected
        ]
    )
    close = number(r["收盤指數"], True)
    p = number(r["漲跌百分比"])
    sign = r["漲跌"].strip()
    if sign == "-":
        p = -abs(p)
    elif sign == "+" and p < 0 or sign not in ("+", "-") and p != 0:
        raise Schema()
    if "漲跌點數" in r and sign in ("+", "-"):
        change = abs(number(r["漲跌點數"])) * (-1 if sign == "-" else 1)
        if close <= change or abs(pct(close, close - change) - p) > D("0.011"):
            raise Schema()
    return {"date": str(expected), "value": str(close), "pct": str(p)}


def tpex(rows, expected):
    r = only([x for x in require_list(rows) if day(x["Date"]) == expected])
    c = number(r["Close"], True)
    base = c - number(r["Change"])
    if base <= 0:
        raise Schema()
    return {"date": str(expected), "value": str(c), "pct": str(pct(c, base))}


def month_check(x):
    if not re.fullmatch(r"20[0-9]{2}(0[1-9]|1[0-2])", x):
        raise argparse.ArgumentTypeError("expected YYYYMM")
    return x


class TxInvalid(Schema):
    """Only fixed reason codes are safe to copy to job logs."""


class TxPending(NotReady):
    pass


def _tx_price(text):
    raw = str(text).strip()
    if raw in ("", "-", "--", "NULL"):
        raise TxPending("PRICE_PENDING")
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.0+)?", raw):
        raise TxInvalid("PRICE_FORMAT")
    return number(raw, True)


def _night_result(meta, last, change, published, base):
    estimated = last - change
    if (
        estimated <= 0
        or change * published < 0
        or abs(pct(last, estimated) - published) > D("0.011")
    ):
        raise TxInvalid("PERCENT_MISMATCH")
    if base is not None and estimated != _tx_price(base):
        raise TxInvalid("BASE_MISMATCH")
    return {
        **meta,
        "last": str(last),
        "pct": str(pct(last, estimated)),
        "base": str(estimated),
        "base_verified": base is not None,
    }


def tx_row(rows, expected, month, *, session="盤後", base=None):
    month_check(month)
    if session not in ("盤後", "一般"):
        raise Schema()
    entries = require_list(rows)
    if entries and not {
        "Contract",
        "ContractMonth(Week)",
        "TradingSession",
        "Date",
    }.issubset(entries[0]):
        raise TxInvalid("API_COLUMNS")
    r = only(
        [
            r
            for r in entries
            if str(r["Contract"]).strip() == "TX"
            and str(r["ContractMonth(Week)"]).strip() == month
            and str(r["TradingSession"]).strip() == session
            and day(r["Date"]) == expected
        ]
    )
    meta = {
        "date": str(expected),
        "contract": month,
        "session": session,
        "source": "taifex_openapi",
    }
    if session == "一般":
        return {**meta, "settlement": str(_tx_price(r["SettlementPrice"]))}
    last = _tx_price(r["Last"])
    if "Volume" in r and number(r["Volume"]) <= 0:
        raise TxPending("NO_TRADES")
    return _night_result(meta, last, number(r["Change"]), number(r["%"]), base)


def tx_web_params(expected, *, regular=False):
    code = "0" if regular else "1"
    return {
        "queryType": "1" if regular else "2",
        "marketCode": code,
        "MarketCode": code,
        "dateaddcnt": "",
        "commodity_id": "TX",
        "commodity_idt": "TX",
        "commodity_id2": "",
        "commodity_id2t": "",
        "queryDate": expected.strftime("%Y/%m/%d"),
    }


# Match the caption immediately before a table. Never take dates from the
# form, JavaScript or footnotes, or prices from the subsequent spread table.
_CAPTION = re.compile(
    r"日期[：:](\d{4}/\d{2}/\d{2})[臺台]股期貨\(TX\)行情表"
    r"(\d{4}/\d{2}/\d{2})(\d\d:\d\d[~～](?:次日)?\d\d:\d\d)"
    r"(盤後|一般)交易時段行情表"
)
_COLUMNS = (
    "契約",
    "到期月份(週別)",
    "開盤價",
    "最高價",
    "最低價",
    "最後成交價",
    "漲跌價",
    "漲跌%",
)


class _TxTables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.hidden = False
        self.caption = self.row = self.cell = None
        self.tables = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        if tag == "table":
            if self.caption:
                raise TxInvalid("NESTED_TABLE")
            captions = _CAPTION.findall("".join(self.text))
            self.text.clear()
            if captions:
                self.caption = only(captions)
                self.rows = []
        elif self.caption and tag == "tr":
            if self.row is not None:
                raise TxInvalid("ROW_FORMAT")
            self.row = []
        elif self.row is not None and tag in ("th", "td"):
            if self.cell is not None:
                raise TxInvalid("CELL_FORMAT")
            self.cell = []

    def handle_data(self, data):
        if not self.hidden:
            if self.cell is not None:
                self.cell.append("".join(data.split()))
            elif not self.caption:
                self.text.append("".join(data.split()))

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False
        if tag in ("th", "td") and self.cell is not None:
            self.row.append("".join(self.cell))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.cell is not None:
                raise TxInvalid("CELL_FORMAT")
            self.rows.append(self.row)
            self.row = None
        elif tag == "table":
            if self.caption:
                if self.row is not None:
                    raise TxInvalid("ROW_FORMAT")
                self.tables.append((self.caption, self.rows))
                self.caption = None
            self.text.clear()


def _tx_table(content, expected, month, start, regular):
    month_check(month)
    if len(content) > 16_000_000:
        raise TxInvalid("PAGE_SIZE")
    page = content.decode("utf-8-sig") if isinstance(content, bytes) else content
    parser = _TxTables()
    parser.feed(page)
    parser.close()
    if parser.caption or not parser.tables:
        if not parser.caption and "查無資料" in page:
            raise TxPending("NO_REPORT")
        raise TxInvalid("REPORT_LAYOUT")
    if len(parser.tables) != 1:
        raise TxInvalid("MULTIPLE_REPORTS")
    (shown, opened, hours, session), rows = parser.tables[0]
    if day(shown) != expected or day(opened) != start:
        raise TxPending("DATE_MISMATCH")
    if (session, hours.replace("～", "~")) != (
        ("一般", "08:45~13:45") if regular else ("盤後", "15:00~次日05:00")
    ):
        raise TxInvalid("SESSION_MISMATCH")
    extra = (
        ("*盤後交易時段成交量", "*一般交易時段成交量", "*合計成交量", "結算價")
        if regular
        else ("*成交量", "結算價")
    )
    cols = _COLUMNS + extra
    if not rows or tuple(rows[0][: len(cols)]) != cols:
        raise TxInvalid("REPORT_COLUMNS")
    hits = [r for r in rows[1:] if r[:2] == ["TX", month]]
    if not hits:
        raise TxPending("MONTH_MISSING")
    if len(hits) != 1 or len(hits[0]) < len(cols):
        raise TxInvalid("ROW_COUNT_OR_COLUMNS")
    return dict(zip(cols, hits[0]))


def _signed(text):
    if not re.fullmatch(r"(?:▲\+?|▼-?)?[0-9]+(?:\.[0-9]+)?", text):
        raise TxInvalid("SIGN_FORMAT")
    value = number(text.lstrip("▲▼+-"))
    if value and text[0] not in "▲▼":
        raise TxInvalid("SIGN_MISSING")
    return -value if text.startswith("▼") else value


def tx_web_regular(content, expected, month):
    r = _tx_table(content, expected, month, expected, True)
    return {
        "date": str(expected),
        "contract": month,
        "session": "一般",
        "source": "taifex_web",
        "settlement": str(_tx_price(r["結算價"])),
    }


def tx_web_night(content, expected, month, *, start, base=None):
    """The attribution day and the prior cash day can straddle a weekend."""
    if start >= expected:
        raise TxInvalid("DATE_ORDER")
    r = _tx_table(content, expected, month, start, False)
    last = _tx_price(r["最後成交價"])
    if number(r["*成交量"]) <= 0:
        raise TxPending("NO_TRADES")
    low, high = _tx_price(r["最低價"]), _tx_price(r["最高價"])
    if not (low <= last <= high and low <= _tx_price(r["開盤價"]) <= high):
        raise TxInvalid("PRICE_RANGE")
    if not r["漲跌%"].endswith("%"):
        raise TxInvalid("PERCENT_FORMAT")
    return _night_result(
        {
            "date": str(expected),
            "contract": month,
            "session": "盤後",
            "source": "taifex_web",
        },
        last,
        _signed(r["漲跌價"]),
        _signed(r["漲跌%"][:-1]),
        base,
    )


def values_for_dates(by_day, expected, prev):
    if expected not in by_day:
        raise NotReady()
    if prev is None:
        prev = max((d for d in by_day if d < expected), default=None)
    if prev is None or prev >= expected or prev not in by_day:
        raise NotReady()
    value = by_day[expected]
    return {
        "date": str(expected),
        "previous_date": str(prev),
        "value": str(value),
        "previous": str(by_day[prev]),
        "pct": str(pct(value, by_day[prev])),
    }


def us(data, symbol, expected, prev=None):
    if not isinstance(data, dict):
        raise Schema()
    if str(data.get("status")) in {"402", "429"}:
        raise Limited()
    if str(data.get("status")) in {"401", "403"}:
        raise Denied()
    if str(data.get("status")) != "200":
        raise Schema()
    by_day = {}
    for r in require_list(data["data"]):
        if r["stock_id"] != symbol:
            raise Schema()
        d = day(r["date"])
        if d in by_day:
            raise Schema()
        if d <= expected:
            by_day[d] = number(r["Close"], True)
    return values_for_dates(by_day, expected, prev)


def vix_month(content):
    # TAIFEX official download uses Big5/CP950, adjacent tabs, *two* distinct close fields.
    try:
        raw = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raw = content.decode("cp950")
    lines = raw.splitlines()
    if not lines or lines[0].split()[:4] != [
        "交易日期",
        "時間(時/分/秒/毫秒)",
        "臺指選擇權波動率指數",
        "收盤前1分鐘平均指數",
    ]:
        raise Schema()
    by_day = {}
    for line in lines[1:]:
        if not line.strip() or line.startswith("---"):
            continue
        parts = line.split()
        if len(parts) != 4 or parts[1] != "13450000":
            raise Schema()
        d = day(parts[0])
        if d in by_day:
            raise Schema()
        by_day[d] = number(parts[2], True)
    return by_day


class Reader:
    def __init__(self, client, token="", sleep=time.sleep):
        self.client = client
        self.token = token
        self.sleep = sleep
        self.blocked = set()
        self.http = None
        self.attempts = 0
        self.previous_fm = False

    def get(self, url, params=None):
        host = httpx.URL(url).host
        self.http = None
        if host in self.blocked:
            raise Limited()
        if url == FM:
            if self.previous_fm:
                self.sleep(1)
            self.previous_fm = True
        headers = (
            {"Authorization": "Bearer " + self.token}
            if url == FM and self.token
            else WEB_AGENT
            if url == TX_WEB
            else {}
        )
        for attempt in range(3):
            self.attempts += 1
            try:
                with self.client.stream(
                    "GET", url, params=params, headers=headers, follow_redirects=False
                ) as r:
                    self.http = r.status_code
                    if self.http == 429 or (url == FM and self.http == 402):
                        self.blocked.add(host)
                        raise Limited()
                    if self.http in (401, 403):
                        raise Denied()
                    if self.http >= 500 and attempt < 2:
                        pass
                    elif self.http >= 500:
                        r.raise_for_status()
                    elif self.http != 200:
                        raise Schema()
                    else:
                        data = bytearray()
                        for block in r.iter_bytes():
                            data.extend(block)
                            if len(data) > 16_000_000:
                                raise Schema()
                        return bytes(data)
            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
            ):
                if attempt == 2:
                    raise
            self.sleep(2**attempt)
        raise NotReady()

    def data(self, url, params=None):
        value = json.loads(self.get(url, params), parse_float=D)
        if url == FM and isinstance(value, dict):
            # FinMind can also report quota exhaustion in a 200 JSON body.
            status = str(value.get("status"))
            if status in {"402", "429"}:
                self.blocked.add(httpx.URL(FM).host)
                raise Limited()
            if status in {"401", "403"}:
                raise Denied()
        return value

    def fm(self, symbol, d, prev=None):
        start = prev if prev else d - timedelta(days=12)
        data = self.data(
            FM,
            {
                "dataset": "USStockPrice",
                "data_id": symbol,
                "start_date": str(start),
                "end_date": str(d),
            },
        )
        return us(data, symbol, d, prev)

    def tw_vix(self, d, prev=None):
        index = self.get(VIX_HOME)

        def read_month(m):
            url = VIX_DIR + m + "new.txt"
            if url.encode() not in index:
                raise NotReady()
            return vix_month(self.get(url))

        by_day = read_month(d.strftime("%Y%m"))
        if (prev and prev.month != d.month) or (
            not prev and not any(x < d for x in by_day)
        ):
            before = prev or d.replace(day=1) - timedelta(days=1)
            earlier = read_month(before.strftime("%Y%m"))
            if by_day.keys() & earlier.keys():
                raise Schema()
            by_day.update(earlier)
        return {**values_for_dates(by_day, d, prev), "time": "13:45:00+08:00"}

    def check(self, key, expected, fn):
        start = time.monotonic()
        self.attempts = 0
        self.http = None
        info = {"name": key, "expected": str(expected)}
        value = None
        try:
            value = fn()
            status = "MATCH"
        except (TxInvalid, TxPending) as exc:
            info["reason"] = str(exc)
            status = "INVALID" if isinstance(exc, TxInvalid) else "NOT_READY"
        except NotReady:
            status = "NOT_READY"
        except Limited:
            status = "RATE_LIMIT"
        except Denied:
            status = "DENIED"
        except httpx.HTTPError:
            status = "NETWORK_ERROR"
        except (
            ValueError,
            InvalidOperation,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
        ):
            status = "INVALID"
        info.update(
            status=status,
            http=self.http,
            requests=self.attempts,
            elapsed_ms=round((time.monotonic() - start) * 1000),
            retrieved_at=datetime.now(TZ).isoformat(timespec="seconds"),
        )
        return info, value


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for opt in ("tw-date", "us-date", "tx-date"):
        p.add_argument("--" + opt, type=date.fromisoformat, required=True)
    p.add_argument("--tx-contract", type=month_check, required=True)
    p.add_argument("--previous-us", type=date.fromisoformat)
    p.add_argument("--previous-tw", type=date.fromisoformat)
    p.add_argument("--out", default="out/market_risk_samples", type=Path)
    p.add_argument(
        "--save-values", action="store_true", help="local use only, contains quotes"
    )
    p.add_argument(
        "--use-token",
        action="store_true",
        help="opt in to FINMIND_TOKEN for FinMind only",
    )
    a = p.parse_args()
    if (a.previous_us and a.previous_us >= a.us_date) or (
        a.previous_tw and a.previous_tw >= a.tw_date
    ):
        p.error("previous must be earlier")
    token = os.getenv("FINMIND_TOKEN", "").strip() if a.use_token else ""
    if a.use_token and (not token or not token.isascii() or not token.isprintable()):
        p.error("set a valid FINMIND_TOKEN")
    out = a.out / (datetime.now(TZ).strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
    out.mkdir(parents=True, exist_ok=False)
    code = 0
    report = []
    with httpx.Client(
        timeout=httpx.Timeout(40, connect=10), follow_redirects=False
    ) as client:
        rd = Reader(client, token)
        checks = [
            ("TAIEX", a.tw_date, lambda: taiex(rd.data(TWSE), a.tw_date)),
            ("TPEX", a.tw_date, lambda: tpex(rd.data(TPEX), a.tw_date)),
            (
                "TX_AFTER",
                a.tx_date,
                lambda: tx_row(rd.data(TX), a.tx_date, a.tx_contract),
            ),
            ("TW_VIX", a.tw_date, lambda: rd.tw_vix(a.tw_date, a.previous_tw)),
        ]
        checks.extend(
            (
                k.upper(),
                a.us_date,
                lambda symbol=symbol: rd.fm(symbol, a.us_date, a.previous_us),
            )
            for k, symbol in US.items()
        )
        for k, d, fn in checks:
            meta, value = rd.check(k, d, fn)
            if value is None:
                code = 2
            report.append(meta)
            doc = {**meta, "selected": value if a.save_values else None}
            (out / (k + ".json")).write_text(
                json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(k, d, meta["status"], flush=True)
    summary = {
        "checks": report,
        "contract": a.tx_contract,
        "scope": "schema and date only, not timing, rights or a combined report",
        "previous_dates_explicit": bool(a.previous_us and a.previous_tw),
        "exit_code": code,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(out.resolve())
    return code


if __name__ == "__main__":
    raise SystemExit(main())
