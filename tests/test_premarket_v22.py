import json
from datetime import date, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine, func, select

from app.clients.line_client import LineMessagingClient
from app.db.models import MessageDelivery
from app.premarket import capture_samples as cap
from app.premarket import job
from app.premarket.calendar import TW, previous, tw_open, tx_end, tx_month, us_close
from app.premarket.engine import Frame, rank, score
from app.premarket.flex import create, note
from app.premarket.preview import examples
from app.premarket.sources import assemble

D = date.fromisoformat
frames = examples()
normal = frames["normal"]


def change(f=normal, **parts):
    fields = f.model_dump()
    for k, v in parts.items():
        if isinstance(v, dict):
            fields[k].update(v)
        else:
            fields[k] = v
    return Frame.model_validate(fields)


def at(t):
    return datetime.fromisoformat("2026-12-18T" + t + ":00+08:00")


def empty():
    return change(
        tw={
            "taiex": 0,
            "tpex": 0,
            "breadth": {"up": 60, "down": 40},
            "limits": {"up": 0, "down": 0},
            "vix": {"value": 14, "pct": 0},
        },
        us={"ixic": 0, "sox": 0, "tsm": 0, "vix": {"value": 14, "pct": 0}},
        night={"last": 30000},
    )


@pytest.mark.parametrize(
    "name,expected,label",
    [
        ("normal", "6", "高風險"),
        ("missing", "5–6", "偏高～高風險"),
        ("holiday", "4", "偏高風險"),
    ],
)
def test_images(name, expected, label):
    f = frames[name]
    r = score(f)
    assert (str(r.total), r.label) == (expected, label)
    assert r.tw + r.us + r.tx == r.total
    msg = create(f)
    assert msg["contents"]["type"] == "bubble"
    body = json.dumps(msg, ensure_ascii=False)
    assert len(body.encode()) < 30000 and "規則式判斷" in body and "晚報" not in body
    assert len(note(f, r)) <= 40
    bars = msg["contents"]["body"]["contents"][1]["contents"][1]["contents"]
    assert len(bars) == 6
    assert sum("borderColor" in b for b in bars) == r.total.hi - r.total.lo
    if name == "holiday":
        assert "11/27 05:00" in body and "沿用 11/25" in body and "12/18" not in body
    if name == "missing":
        assert "08:25" in body and "美國 VIX" in body


@pytest.mark.parametrize(
    "d,h",
    [
        ("2027-03-12", "03/13 05:00"),
        ("2027-03-14", None),
        ("2027-03-15", "03/16 04:00"),
        ("2027-11-05", "11/06 04:00"),
        ("2027-11-07", None),
        ("2027-11-08", "11/09 05:00"),
        ("2026-11-26", None),
        ("2026-11-27", "11/28 02:00"),
        ("2026-12-24", "12/25 02:00"),
        ("2027-11-26", "11/27 02:00"),
    ],
)
def test_times(d, h):
    r = us_close(D(d))
    assert (r.strftime("%m/%d %H:%M") if r else None) == h


def test_calendar():
    assert not tw_open(D("2026-12-25"))
    assert previous(D("2026-12-21"), tw_open) == D("2026-12-18")
    assert tx_end(D("2026-12-18")).date() == D("2026-12-19")
    assert previous(D("2027-01-04"), tw_open) == D("2026-12-31")
    assert previous(D("2026-12-21"), tw_open, {D("2026-12-18")}) == D("2026-12-17")
    with pytest.raises(ValueError):
        tw_open(D("2028-01-03"))
    assert tx_month(D("2026-12-15")) == "202612"
    assert tx_month(D("2026-12-16")) == "202701"
    assert tx_month(D("2026-12-18")) == "202701"


@pytest.mark.parametrize("n", [0, 1, 2, 3, 4, 5, 6])
def test_level(n):
    assert rank(n) == n // 2


@pytest.mark.parametrize(
    "n,label",
    [
        (0, "低風險"),
        (1, "低～中度風險"),
        (2, "中度風險"),
        (3, "中度～偏高風險"),
        (4, "偏高風險"),
        (5, "偏高～高風險"),
    ],
)
def test_all_ranges(n, label):
    f = change(
        empty(),
        us={"vix": None, "ixic": -2 if n > 3 else 0},
        tw={
            "taiex": -1 if n else 0,
            "breadth": {"up": 3, "down": 7} if n >= 2 else {"up": 8, "down": 2},
            "vix": {"value": 22 if n >= 3 else 15, "pct": 0},
        },
        night={"last": 29700 if n == 5 else 30000},
    )
    r = score(f)
    assert (r.total.lo, r.total.hi, r.label) == (n, n + 1, label)


@pytest.mark.parametrize("k,v", [("sox", -2), ("tsm", -2), ("ixic", -1.5)])
def test_tech(k, v):
    assert score(change(empty(), us={k: v})).us.lo == 1
    assert score(change(empty(), us={k: v + 0.001})).us.lo == 0


@pytest.mark.parametrize(
    "key,x,y,n",
    [
        ("tw", 22, 0, 1),
        ("tw", 21, 10, 1),
        ("tw", 21.999, 9.999, 0),
        ("us", 25, 15, 1),
        ("us", 20, 15, 1),
        ("us", 24.99, 14.99, 0),
    ],
)
def test_vix(key, x, y, n):
    assert (
        score(change(empty(), **{key: {"vix": {"value": x, "pct": y}}})).total.lo == n
    )


def test_limits():
    assert score(change(empty(), tw={"taiex": -1, "tpex": -2})).tw.lo == 1
    assert score(change(empty(), tw={"breadth": {"up": 3, "down": 7}})).tw.lo == 1
    assert score(change(empty(), tw={"limits": {"up": 1, "down": 1}})).tw.lo == 0
    assert score(change(empty(), tw={"limits": {"up": 1, "down": 2}})).tw.lo == 1
    assert score(change(empty(), tw={"breadth": {"up": 0, "down": 0}})).gaps == (
        "breadth",
    )
    assert score(change(empty(), night={"last": 29700})).tx.lo == 1
    assert score(change(empty(), night={"last": 29701})).tx.lo == 0


def test_multiple_gaps():
    f = change(tw={"vix": None}, us={"vix": None}, as_of=at("08:26"))
    r = score(f)
    assert r.label == "無法判定" and r.total.lo == 4 and "至少偏高" in note(f, r)
    assert job.policy(f) == "ALERT_ONLY"
    assert score(change(us={"sox": None})).total.lo == 6
    assert score(change(us={"vix": {"value": 25, "pct": None}})).total.lo == 6


@pytest.mark.parametrize(
    "t,status",
    [
        ("07:29", "EXPIRED"),
        ("07:30", "WARMUP"),
        ("07:59", "WARMUP"),
        ("08:00", "WAIT"),
        ("08:24", "WAIT"),
        ("08:25", "DEGRADED"),
        ("08:29", "DEGRADED"),
        ("08:30", "EXPIRED"),
    ],
)
def test_window(t, status):
    assert job.policy(change(frames["missing"], as_of=at(t))) == status


def test_night_modes():
    off = change(night={"status": "closed", "last": None, "observed": None})
    assert not score(off).gaps and job.policy(off) == "DEGRADED"
    lost = change(off, as_of=at("08:26"), night={"status": "missing"})
    assert "tx" in score(lost).gaps and job.policy(lost) == "ALERT_ONLY"
    with pytest.raises(ValueError):
        change(night={"observed": at("08:10")})
    with pytest.raises(ValueError):
        change(night={"trade_day": "2026-12-17"})
    with pytest.raises(ValueError):
        change(us={"ixic": "NaN"})


def test_taiex_and_tpex():
    v = cap.taiex(
        [
            {
                "日期": "1151217",
                "指數": "發行量加權股價指數",
                "收盤指數": "9900",
                "漲跌": "-",
                "漲跌百分比": "1",
                "漲跌點數": "100",
            }
        ],
        normal.tw.day,
    )
    assert v["pct"] == "-1"
    assert (
        Decimal(
            cap.tpex(
                [{"Date": "20261217", "Close": "99", "Change": "-1"}], normal.tw.day
            )["pct"]
        )
        == -1
    )
    with pytest.raises(cap.NotReady):
        cap.tpex([{"Date": "20261218", "Close": "99", "Change": "-1"}], normal.tw.day)


def test_tw_vix_cross_month():
    def data(d, v):
        return (
            (
                "交易日期\\t時間(時/分/秒/毫秒)\\t臺指選擇權波動率指數\\t收盤前1分鐘平均指數\\r\\n---\\t----\\n"
                + d
                + "\\t13450000\\t\\t\\t"
                + v
                + "\\t\\t10.11\\r\\n"
            )
            .replace("\\t", "\t")
            .replace("\\r", "\r")
            .replace("\\n", "\n")
            .encode("cp950")
        )

    def fake(r):
        url = str(r.url)
        if url == cap.VIX_HOME:
            return httpx.Response(
                200,
                text=" ".join(
                    cap.VIX_DIR + m + "new.txt" for m in ("202611", "202612")
                ),
            )
        if "202612new.txt" in url:
            return httpx.Response(200, content=data("20261201", "22.00"))
        return httpx.Response(200, content=data("20261130", "20.00"))

    with httpx.Client(transport=httpx.MockTransport(fake)) as c:
        v = cap.Reader(c).tw_vix(D("2026-12-01"), D("2026-11-30"))
        assert Decimal(v["value"]) == 22 and Decimal(v["pct"]) == 10


def test_tx_strict():
    row = {
        "Contract": "TX",
        "ContractMonth(Week)": "202701",
        "Date": "20261218",
        "TradingSession": "盤後",
        "Last": "9900",
        "Change": "-100",
        "%": "-1.00%",
    }
    assert Decimal(cap.tx_row([row], normal.day, "202701", base="10000")["pct"]) == -1
    for patch in [
        {"TradingSession": "一般"},
        {"Contract": "MTX"},
        {"ContractMonth(Week)": "202702"},
        {"Date": "20261217"},
    ]:
        with pytest.raises(cap.NotReady):
            cap.tx_row([row | patch], normal.day, "202701")
    with pytest.raises(cap.Schema):
        cap.tx_row([row], normal.day, "202701", base="9999")
    with pytest.raises(cap.Schema):
        cap.tx_row([row, row], normal.day, "202701")


def test_secret_and_retry():
    seen = []

    def fake(r):
        seen.append(r)
        if len(seen) == 1:
            return httpx.Response(503, text="sensitive")
        if str(r.url).startswith(cap.FM):
            return httpx.Response(429, text="sensitive")
        return httpx.Response(200, text="sensitive")

    with httpx.Client(transport=httpx.MockTransport(fake)) as c:
        rd = cap.Reader(c, "sensitive", sleep=lambda t: None)
        for url, state in (
            (cap.TWSE, "INVALID"),
            (cap.FM, "RATE_LIMIT"),
            (cap.FM, "RATE_LIMIT"),
        ):
            meta, result = rd.check("test", normal.day, lambda url=url: rd.data(url))
            assert (
                result is None
                and "sensitive" not in str(meta)
                and meta["status"] == state
            )
        assert (
            len(seen) == 3
            and "authorization" not in seen[0].headers
            and seen[2].headers["authorization"] == "Bearer sensitive"
        )


def test_us_prices():
    x = [
        {"stock_id": "TSM", "date": "2026-12-16", "Close": "100", "Adj_Close": "42"},
        {"stock_id": "TSM", "date": "2026-12-17", "Close": "98"},
    ]
    data = {"status": 200, "data": x}
    assert cap.us(data, "TSM", normal.us.day, D("2026-12-16"))["pct"] == "-2"
    with pytest.raises(cap.NotReady):
        cap.us(data, "TSM", normal.us.day, D("2026-12-15"))
    with pytest.raises(cap.Schema):
        cap.us(data, "^SOX", normal.us.day)
    with pytest.raises(cap.Limited):
        cap.us({"status": 402}, "TSM", normal.us.day)


def sample():
    return {
        "tw": normal.tw.model_dump(mode="json"),
        "contract": "202701",
        "base": {
            "contract": "202701",
            "date": "2026-12-17",
            "session": "一般",
            "settlement": "30000",
        },
        "audit": [{"status": "MATCH"}],
    }


def feed(req):
    if str(req.url).startswith(cap.FM):
        sym = req.url.params["data_id"]
        return httpx.Response(
            200,
            json={
                "status": 200,
                "data": [
                    {"date": d, "stock_id": sym, "Close": v}
                    for d, v in [
                        ("2026-12-16", "20"),
                        ("2026-12-17", "26" if sym == "^VIX" else "19"),
                    ]
                ],
            },
        )
    assert str(req.url).startswith(cap.TX_WEB)
    assert req.url.params["queryDate"] == "2026/12/18"
    return httpx.Response(200, text=web_page())


def web_page(
    shown="2026/12/18", start="2026/12/17", month="202701", last="29637", ch="▼-363"
):
    pc = "▼-1.21%" if ch.startswith("▼") else "▲1.21%"
    td = '<td align="right" class="12bk">{}</td>'
    row = (
        '<tr bgcolor="ivory"><td class="12bk"><div align="center"> TX </div></td>'
        f'<td class="12bk"><div align="center"> {month} </div></td>'
        + "".join(td.format(x) for x in ("29900", "30400", "29600", last, ch, pc))
        + td.format("24099")
        + td.format("-")
        + "</tr>"
    )
    empty = (
        '<tr><td class="12bk">TX</td><td class="12bk">202703</td>'
        + td.format("-") * 6
        + td.format("0")
        + td.format("-")
        + "</tr>"
    )
    return (
        f"<p>日期： {shown}</p><p>臺股期貨 &nbsp;( TX )&nbsp;行情表 </p>"
        f"<p>{start}&nbsp;&nbsp;15:00~次日05:00 盤後交易時段行情表</p>"
        "<table><tr><th>契約</th><th>到期<br>月份<br>(週別)</th><th>開盤價</th>"
        "<th>最高價</th><th>最低價</th><th>最後<br>成交價</th><th>漲跌價</th>"
        f"<th>漲跌%</th><th>*成交量</th><th>結算價</th></tr>{row}{empty}</table>"
        "<p>價差行情表</p><table><tr><td>TX</td><td>202701</td>"
        + td.format("1") * 6
        + "</tr></table>"
    )


def test_tx_web_night():
    day, start = D("2026-12-18"), D("2026-12-17")
    v = cap.tx_web_night(web_page(), day, "202701", start=start, base="30000")
    assert (v["last"], v["base"], v["base_verified"]) == ("29637", "30000", True)
    assert round(Decimal(v["pct"]), 2) == Decimal("-1.21")
    up = cap.tx_web_night(web_page(last="30363", ch="▲363"), day, "202701", start=start)
    assert Decimal(up["pct"]) > 0
    for kwargs in (
        {"start": D("2026-12-16")},
        {"start": start, "month": "202702"},
        {"start": start, "month": "202703"},
    ):
        month = kwargs.pop("month", "202701")
        with pytest.raises(cap.NotReady):
            cap.tx_web_night(web_page(), day, month, **kwargs)
    with pytest.raises(cap.NotReady):
        cap.tx_web_night(web_page(shown="2026/12/17"), day, "202701", start=start)
    with pytest.raises(cap.Schema):
        cap.tx_web_night(web_page(), day, "202701", start=start, base="29999")
    with pytest.raises(cap.Schema):
        cap.tx_web_night(web_page(ch="363"), day, "202701", start=start)
    assert cap.tx_web_params(day)["queryDate"] == "2026/12/18"


def test_assembly():
    with httpx.Client(transport=httpx.MockTransport(feed)) as c:
        rd = cap.Reader(c, sleep=lambda t: None)
        f, log = assemble(rd, normal.as_of, sample())
        assert score(f).total.lo == 6 and len(log) == 5
        f, _ = assemble(rd, normal.as_of, sample() | {"base": None})
        assert f.night.status == "missing"
        f, _ = assemble(rd, normal.as_of, sample(), night_closed={normal.day})
        assert f.night.status == "closed"
        with pytest.raises(ValueError):
            assemble(
                rd,
                at("08:10"),
                sample() | {"tw": frames["holiday"].tw.model_dump(mode="json")},
            )


def test_end_to_end(tmp_path, monkeypatch):
    for k in ("TW_CLOSED", "US_CLOSED", "NIGHT_CLOSED"):
        monkeypatch.delenv("PREMARKET_" + k, raising=False)
    db = create_engine("sqlite://")
    job.meta.create_all(db)
    MessageDelivery.__table__.create(db)
    job.record(db, normal.tw.day, "cash", "STORED", sample(), at("07:09"))
    job.record(
        db,
        normal.tw.day,
        "cash",
        "INCOMPLETE",
        sample() | {"audit": [{"status": "INVALID"}]},
        at("07:10"),
    )
    assert job.quality(job.load_tw(db, normal.tw.day)) == 0
    sent = []

    def line(req):
        sent.append((req.headers["x-line-retry-key"], req.content))
        assert req.url.path.endswith("/push")
        return httpx.Response(
            503 if len(sent) == 1 else 200, headers={"x-line-request-id": "qa"}
        )

    with (
        httpx.Client(transport=httpx.MockTransport(feed)) as fc,
        httpx.Client(transport=httpx.MockTransport(line)) as lc,
    ):
        rd = cap.Reader(fc, sleep=lambda t: None)
        assert job.execute(db, rd, "am", now_fn=lambda: at("07:40")) == "WARMUP"
        assert (
            job.execute(db, rd, "am", now_fn=lambda: at("08:01"), folder=tmp_path)
            == "READY"
        )
        assert (
            job.execute(db, rd, "am", now_fn=lambda: at("08:10"))
            == "SKIPPED_ALREADY_FROZEN"
        )
        assert not sent
        cli = LineMessagingClient(
            channel_access_token="mock", http_client=lc, max_attempts=1
        )

        def attempt(t):
            return job.execute(
                db, rd, "am", now_fn=lambda: at(t), line=cli, user="U" + "a" * 32
            )

        from app.clients.line_client import LinePushError

        with pytest.raises(LinePushError):
            attempt("08:01")
        assert attempt("08:05") == "SUCCESS"
        assert attempt("08:10") == "SKIPPED_ALREADY_SENT"
        assert attempt("08:30") == "OUTSIDE"
        assert len(sent) == 2 and sent[0] == sent[1]
        with db.connect() as c:
            assert c.execute(select(func.count()).select_from(job.outbox)).scalar() == 2
    assert (
        job.execute(db, None, "am", now_fn=lambda: datetime(2026, 12, 19, 8, tzinfo=TW))
        == "CLOSED"
    )


def test_bootstrap_weekend(monkeypatch):
    monkeypatch.delenv("PREMARKET_TW_CLOSED", raising=False)
    db = create_engine("sqlite://")
    job.meta.create_all(db)
    friday = date(2026, 12, 18)

    def sunday():
        return datetime(2026, 12, 20, 17, tzinfo=TW)

    def fake(reader, day, **kw):
        assert day == friday
        return {
            "audit": [{"name": key, "status": "MATCH"} for key in job._CASH_SOURCES]
        }

    monkeypatch.setattr(job, "collect_tw", fake)
    assert job.execute(db, None, "cash", now_fn=sunday, cash_date=friday) == "STORED"
    assert job.load_tw(db, friday) == fake(None, friday)
    for phase, d in [
        ("cash", date(2026, 12, 17)),
        ("am", friday),
        ("cash", date(2026, 12, 21)),
    ]:
        with pytest.raises(ValueError):
            job.execute(db, None, phase, now_fn=sunday, cash_date=d)


def test_breadth_filters():
    from types import SimpleNamespace as Obj

    from app.domain.models import Market, SecurityType
    from app.premarket.breadth import summarize

    day = normal.tw.day
    master = {}

    def mk(i, v, market=Market.TWSE, security=SecurityType.COMMON_STOCK):
        master[i] = Obj(market=market, is_active=True, security_type=security)
        return Obj(
            stock_id=i,
            trading_date=day,
            volume=1,
            reference_price=Decimal(100),
            close_price=Decimal(v),
            limit_up_price=Decimal(110),
            has_price_limit_today=True,
            data_quality_ok=True,
        )

    twse = [mk("1", 100), mk("2", 110), mk("3", 90, security=None)]
    tpex = [mk("4", 90, Market.TPEX), mk("5", 100, Market.TPEX)]
    data = summarize(day, master, twse, tpex)
    assert (
        data["down_ratio"] == 0.5
        and data["counts"]["flat"] == 2
        and data["counts"]["excluded"] == 1
    )
    assert data["limits_trigger_estimate"] is False
    assert summarize(day, master, twse[:1], tpex[1:])["down_ratio"] is None
    with pytest.raises(ValueError):
        summarize(day, master, twse + twse, tpex)


def partial_cash(*gaps):
    snap = sample()
    snap["audit"] = [
        {
            "name": k,
            "status": "NOT_READY" if k in gaps else "MATCH",
            "expected": str(normal.tw.day),
        }
        for k in sorted(job._CASH_SOURCES)
    ]
    snap["breadth_quality"] = {"mode": "shadow_estimate"}
    for k in gaps:
        if k == "tx_base":
            snap["base"] = None
        elif k == "breadth":
            snap["tw"].update(breadth=None, limits=None)
            snap["breadth_quality"] = None
        else:
            snap["tw"]["vix" if k == "tw_vix" else k] = None
    return snap


@pytest.mark.parametrize("field", ["tx_base", "breadth", "taiex", "tpex", "tw_vix"])
def test_complementary_snapshots(field):
    db = create_engine("sqlite://")
    job.meta.create_all(db)
    day = normal.tw.day
    old = partial_cash("taiex" if field == "tw_vix" else "tw_vix")
    recent = partial_cash(field)
    oid = job.record(db, day, "cash", "INCOMPLETE", old, at("07:30"))
    job.record(db, day, "cash", "INCOMPLETE", recent, at("07:40"))
    merged = job.load_tw(db, day)
    assert job.quality(merged) == 0
    assert merged["tw"] == sample()["tw"] and merged["base"] == sample()["base"]
    assert merged["breadth_quality"] == old["breadth_quality"]
    filled = [e for e in merged["audit"] if "filled_from" in e]
    assert (
        len(filled) == 1
        and filled[0]["filled_from"] == oid
        and filled[0]["name"] == field
    )
    with db.connect() as c:
        assert [
            json.loads(row[0])
            for row in c.execute(
                select(job.events.c.body).order_by(job.events.c.recorded)
            )
        ] == [old, recent]


@pytest.mark.parametrize(
    "bad", ["month", "base_month", "expected", "session", "day", "base_day", "rule"]
)
def test_isolate_snapshots(bad):
    db = create_engine("sqlite://")
    job.meta.create_all(db)
    day = normal.tw.day
    old = partial_cash("tw_vix")
    if bad == "month":
        old["contract"] = "202702"
    elif bad == "base_month":
        old["base"]["contract"] = "202702"
    elif bad == "expected":
        next(e for e in old["audit"] if e["name"] == "tx_base")["expected"] = (
            "2026-12-16"
        )
    elif bad == "session":
        old["base"]["session"] = "盤後"
    elif bad == "day":
        old["tw"]["day"] = "2026-12-16"
    elif bad == "base_day":
        old["base"]["date"] = "2026-12-16"
    oid = job.record(db, day, "cash", "INCOMPLETE", old, at("07:31"))
    if bad == "rule":
        with db.begin() as c:
            c.execute(
                job.events.update().where(job.events.c.id == oid).values(rule="old")
            )
    job.record(db, day, "cash", "INCOMPLETE", partial_cash("tx_base"), at("07:39"))
    assert job.load_tw(db, day)["base"] is None
    assert job.load_tw(db, day, "202701")["base"] is None


def test_refresh_fills_gap_in_current_run(monkeypatch):
    db = create_engine("sqlite://")
    job.meta.create_all(db)
    job.record(
        db, normal.tw.day, "cash", "INCOMPLETE", partial_cash("tw_vix"), at("07:30")
    )

    def fresh(reader, d, **kw):
        assert d == normal.tw.day and kw["month"] == "202701"
        return partial_cash("tx_base")

    monkeypatch.setattr(job, "collect_tw", fresh)
    with httpx.Client(transport=httpx.MockTransport(feed)) as c:
        reader = cap.Reader(c, sleep=lambda t: None)
        assert job.execute(db, reader, "am", now_fn=lambda: at("08:01")) == "READY"
    assert job.load_tw(db, normal.tw.day)["base"] == sample()["base"]


def test_cross_cutoff_never_freezes():
    db = create_engine("sqlite://")
    job.meta.create_all(db)
    job.record(db, normal.tw.day, "cash", "STORED", partial_cash(), at("07:30"))
    times = iter([at("08:28"), at("08:29"), at("08:30")])
    with httpx.Client(transport=httpx.MockTransport(feed)) as c:
        reader = cap.Reader(c, sleep=lambda t: None)
        assert job.execute(db, reader, "am", now_fn=lambda: next(times)) == "EXPIRED"
    with db.connect() as c:
        assert c.execute(select(func.count()).select_from(job.outbox)).scalar() == 0
        assert (
            c.execute(
                select(job.events.c.state).where(job.events.c.kind == "deadline")
            ).scalar()
            == "EXPIRED"
        )


def test_invalid_test_user_stops_before_network(monkeypatch):
    monkeypatch.setattr(job.sys, "argv", ["job", "am", "--self-test"])
    for k, v in {
        "PREMARKET_TEST_USER": "U" + "z" * 32,
        "PREMARKET_ALLOW_TEST": "yes",
        "REPORT_DRY_RUN": "false",
        "LINE_CHANNEL_ACCESS_TOKEN": "mock",
    }.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit) as stopped:
        job.main()
    assert stopped.value.code == 2


@pytest.mark.parametrize(
    ("http_code", "body_status"), [(402, 402), (200, 402), (200, "429"), (429, 429)]
)
def test_finmind_quota_blocks_other_datasets(http_code, body_status):
    calls = []

    def respond(req):
        calls.append(req.url.host)
        if req.url.host == httpx.URL(cap.FM).host:
            return httpx.Response(
                http_code, json={"status": body_status, "msg": "internal details"}
            )
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(respond)) as c:
        rd = cap.Reader(c, sleep=lambda t: None)
        check, result = rd.check(
            "breadth",
            normal.tw.day,
            lambda: rd.data(cap.FM, {"dataset": "TaiwanStockInfo"}),
        )
        assert check["status"] == "RATE_LIMIT" and check["http"] == http_code
        assert "internal details" not in str(check) and result is None
        check, _ = rd.check(
            "us_vix", normal.us.day, lambda: rd.fm("^VIX", normal.us.day)
        )
        assert check["status"] == "RATE_LIMIT" and check["requests"] == 0
        assert rd.data(cap.TX) == {"ok": True}
        assert len(calls) == 2


def regular_page():
    return (
        web_page(shown="2026/12/17")
        .replace("15:00~次日05:00 盤後", "08:45~13:45 一般")
        .replace(
            "<th>*成交量</th>",
            "<th>*盤後交易時段<br>成交量</th><th>*一般交易時段成交量</th><th>*合計成交量</th>",
        )
        .replace(">24099</td>", ">1</td><td>2</td><td>3</td>")
        .replace(">-</td>", ">30000</td>", 1)
    )


def web_night(page):
    return cap.tx_web_night(
        page, normal.day, "202701", start=normal.tw.day, base="30000"
    )


@pytest.mark.parametrize(
    "old,new",
    [
        ("成交價", "結算價"),
        ("▼-363", "▲-363"),
        ("▼-363", "▼+363"),
        ("▼-1.21%", "▼-1.21"),
        ("▼-1.21%", "▲1.21%"),
        ("29600", "29638"),
        ("15:00~次日05:00", "15:00~次日04:00"),
        ("臺股期貨", "小型臺指期貨"),
        ("</table>", ""),
        ("▼-363", "▼-364"),
        ("29637", "29,637,"),
    ],
)
def test_tx_rejects_bad_data(old, new):
    with pytest.raises(cap.Schema):
        web_night(web_page().replace(old, new))


def test_tx_day_section_and_duplicates():
    assert (
        cap.tx_web_regular(regular_page(), normal.tw.day, "202701")["settlement"]
        == "30000"
    )
    with pytest.raises(cap.Schema):
        web_night(web_page() + web_page())
    with pytest.raises(cap.Schema):
        web_night("<script>" + web_page() + "</script>")
    with pytest.raises(cap.NotReady):
        web_night("<p>日期： 2026/12/18</p>" + web_page(shown="2026/12/17"))
    with pytest.raises(cap.NotReady):
        web_night(web_page().replace("24099", "0"))
    with pytest.raises(cap.Schema):
        web_night(web_page().replace("202703", "202701"))
    with pytest.raises(cap.NotReady):
        web_night(web_page(month="202701/202702"))


def test_tx_weekend_flat():
    page = web_page(
        shown="2026/12/21", start="2026/12/18", last="30000", ch="0"
    ).replace("▲1.21%", "0.00%")
    q = cap.tx_web_night(
        page, D("2026-12-21"), "202701", start=D("2026-12-18"), base="30000"
    )
    assert Decimal(q["pct"]) == 0
    with pytest.raises(cap.NotReady):
        cap.tx_web_night(
            page, D("2026-12-21"), "202701", start=D("2026-12-20"), base="30000"
        )


def test_tx_near_threshold_uses_unrounded_price():
    page = web_page(last="29701", ch="▼-299").replace("▼-1.21%", "▼-1.00%")
    assert Decimal(web_night(page)["pct"]) > -1


@pytest.mark.parametrize(
    "case,expected,n",
    [
        ("stale", "MATCH", 2),
        ("conflict", "INVALID", 1),
        ("forbidden", "DENIED", 1),
        ("quota", "RATE_LIMIT", 1),
        ("timeout", "MATCH", 4),
        ("both_stale", "NOT_READY", 2),
        ("bad_backup", "INVALID", 2),
        ("503", "MATCH", 4),
    ],
)
def test_tx_failover(case, expected, n):
    from app.premarket.sources import checked_tx

    seen = []

    def serve(req):
        seen.append(req)
        assert "authorization" not in req.headers
        if str(req.url).startswith(cap.TX_WEB):
            if case == "timeout":
                raise httpx.ReadTimeout("no data")
            if case == "conflict":
                return httpx.Response(200, text=web_page(last="29638"))
            if case in ("forbidden", "quota", "503"):
                return httpx.Response(
                    {"forbidden": 403, "quota": 429, "503": 503}[case]
                )
            return httpx.Response(200, text=web_page(shown="2026/12/17"))
        assert str(req.url) == cap.TX
        return httpx.Response(
            200,
            json=[
                {
                    "Date": "20261217" if case == "both_stale" else "20261218",
                    "TradingSession": " 盤後 ",
                    "Contract": "TX",
                    "ContractMonth(Week)": "202701",
                    "Last": "29638" if case == "bad_backup" else "29637",
                    "Change": "-363",
                    "%": "-1.21%",
                    "Volume": "5",
                }
            ],
        )

    with httpx.Client(transport=httpx.MockTransport(serve)) as c:
        r = cap.Reader(c, "sensitive", sleep=lambda x: None)
        info, value = checked_tx(
            r, normal.day, "202701", start=normal.tw.day, base="30000"
        )
    assert info["status"] == expected and len(seen) == info["requests"] == n
    if expected == "MATCH":
        assert value["base_verified"] and value["source"] == "taifex_openapi"
        assert len(info["attempts_by_source"]) == 2
    else:
        assert value is None
    if case == "conflict":
        assert info["reason"] == "BASE_MISMATCH"


def test_tx_settlement_fallback_and_cash_reuse():
    from app.premarket.sources import collect_tw

    seen = []

    def serve(req):
        seen.append(req)
        if str(req.url) == cap.TX:
            return httpx.Response(200, json=[])
        assert (
            str(req.url).startswith(cap.TX_WEB) and req.url.params["queryType"] == "1"
        )
        assert (
            req.url.params["marketCode"] == "0"
            and req.url.params["queryDate"] == "2026/12/17"
        )
        return httpx.Response(200, text=regular_page())

    with httpx.Client(transport=httpx.MockTransport(serve)) as c:
        r = cap.Reader(c, sleep=lambda x: None)
        s = collect_tw(r, normal.tw.day, cached=partial_cash("tx_base"))
    assert s["base"]["settlement"] == "30000" and s["base"]["source"] == "taifex_web"
    assert len(seen) == 2 and job.cash_state(s) == "STORED"
    assert s["tw"] == normal.tw.model_dump(mode="json")
    assert sum(bool(a.get("reused")) for a in s["audit"]) == 4


@pytest.mark.parametrize(
    "missing,state,code",
    [
        ((), "STORED", 0),
        (("taiex",), "PARTIAL", 0),
        (("tx_base", "taiex"), "PARTIAL", 0),
        (("tpex",), "INCOMPLETE", 2),
        (("tw_vix", "tx_base"), "INCOMPLETE", 2),
        (("breadth",), "INCOMPLETE", 2),
    ],
)
def test_cash_exit(missing, state, code):
    s = partial_cash(*missing)
    assert job.cash_state(s) == state and job.exit_code(state) == code


@pytest.mark.parametrize("bad", ["DENIED", "RATE_LIMIT", "INVALID", "NETWORK_ERROR"])
def test_cash_bad_data_never_hidden(bad):
    s = partial_cash("tx_base")
    for a in s["audit"]:
        if a["name"] == "tx_base":
            a["status"] = bad
    assert job.exit_code(job.cash_state(s)) == 2
    assert job.exit_code(job.cash_state({"audit": []})) == 2


def test_replay_read_only(tmp_path, monkeypatch, capsys):
    from app.premarket import verify_tx

    class FakeClock:
        @staticmethod
        def now(tz):
            return at("10:01")

    monkeypatch.setattr(verify_tx, "datetime", FakeClock)
    monkeypatch.chdir(tmp_path)
    for name in ("PREMARKET_TW_CLOSED", "PREMARKET_NIGHT_CLOSED"):
        monkeypatch.delenv(name, raising=False)

    def no_network(*args, **kwargs):
        pytest.fail("offline replay unexpectedly tried network")

    monkeypatch.setattr(httpx, "Client", no_network)
    folder = tmp_path / "out" / "premarket"
    folder.mkdir(parents=True)
    path = folder / "shadow.sqlite3"
    db = create_engine("sqlite:///" + str(path))
    job.meta.create_all(db)
    inp = change(
        night={"status": "missing", "observed": None, "last": None, "base": None}
    )
    job.record(
        db,
        normal.day,
        "am",
        "WAIT",
        {"input": inp.model_dump(mode="json"), "cash_base": sample()["base"]},
        at("08:01"),
    )
    db.dispose()
    before = path.read_bytes()
    (tmp_path / "page.html").write_text(web_page(), encoding="utf-8")
    (tmp_path / "daily.html").write_text(regular_page(), encoding="utf-8")
    for args in (["--base", "30000"], ["--regular-html", "daily.html"]):
        assert (
            verify_tx.main(["--date", "2026-12-18", "--html", "page.html", *args]) == 0
        )
        out = capsys.readouterr().out
        assert "TX_CHECK MATCH" in out and "REPLAY_ONLY" in out and "6/6" in out
    assert path.read_bytes() == before
    assert (
        verify_tx.replay(
            path, normal.day, normal.tw.day, web_night(web_page()) | {"base": "31000"}
        )
        == "STORED_BASE_CONFLICT"
    )
    with pytest.raises(cap.TxInvalid):
        verify_tx.main(
            ["--date", "2026-12-18", "--html", "page.html", "--base", "30001"]
        )


def test_cash_api_schema_cannot_be_treated_as_late():
    with pytest.raises(cap.Schema):
        cap.taiex([{"error": "bad payload"}], normal.tw.day)
    with pytest.raises(cap.Schema):
        cap.tx_row([{"error": "bad payload"}], normal.tw.day, "202701", session="一般")


def test_morning_base_unavailable():
    with httpx.Client(transport=httpx.MockTransport(feed)) as c:
        r = cap.Reader(c, sleep=lambda x: None)
        for ref, reason in [
            (None, "BASE_MISSING"),
            (sample()["base"] | {"date": "2026-12-16"}, "BASE_IDENTITY"),
        ]:
            f, a = assemble(r, normal.as_of, sample() | {"base": ref})
            assert f.night.status == "missing" and a[-1]["reason"] == reason
            assert a[-1]["requests"] == 0
