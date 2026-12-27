"""Ingest the prior cash session separately. No calls to the ranking job."""

from __future__ import annotations

from app.ingestion.finmind_mapper import build_stock_master
from app.ingestion.tpex_mapper import build_daily_prices as otc_prices
from app.ingestion.twse_mapper import build_daily_prices as tw_prices
from app.ingestion.twse_mapper import parse_stock_day_all_csv

from . import capture_samples as api
from .breadth import summarize
from .calendar import TW, carry_day, previous, tw_open, tx_end, tx_month, us_close
from .engine import Frame, Taiwan

STOCKS = "https://www.twse.com.tw/exchangeReport/STOCK_DAY_ALL"
OTC = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"


def get_breadth(reader, d):
    rows = parse_stock_day_all_csv(
        reader.get(STOCKS, {"response": "open_data"}).decode("utf-8-sig")
    )
    other = api.require_list(reader.data(OTC))
    if {api.day(r["日期"]) for r in rows} != {d} or {
        api.day(r["Date"]) for r in other
    } != {d}:
        raise api.NotReady()
    master = reader.data(api.FM, {"dataset": "TaiwanStockInfo"})
    if str(master["status"]) != "200":
        raise api.Denied()
    mapped = build_stock_master(api.require_list(master["data"]))
    s = summarize(
        d,
        mapped,
        tw_prices(target_date=d, rows=rows),
        otc_prices(target_date=d, rows=other),
    )
    if s["down_ratio"] is None:
        raise api.NotReady()
    # Conservative smoke checks, not certification of issuer coverage.
    n = s["counts"]
    if n["twse"] < 500 or n["tpex"] < 400:
        raise api.NotReady()
    return s


def vix(q):
    return None if q is None else {"value": q["value"], "pct": q["pct"]}


def rate(q):
    return None if q is None else q["pct"]


def checked_tx(reader, d, contract, *, start=None, base=None):
    """Regular settlement prefers the API. Night prefers a dated web report."""
    regular = start is None
    key = "tx_base" if regular else "tx"

    def via_api():
        return api.tx_row(
            reader.data(api.TX),
            d,
            contract,
            session="一般" if regular else "盤後",
            base=base,
        )

    def via_web():
        page = reader.get(api.TX_WEB, api.tx_web_params(d, regular=regular))
        if regular:
            return api.tx_web_regular(page, d, contract)
        return api.tx_web_night(page, d, contract, start=start, base=base)

    endpoints = [("taifex_openapi", via_api), ("taifex_web", via_web)]
    history = []
    if not regular and base is None:
        raise ValueError("missing settlement")
    for name, fetch in endpoints if regular else reversed(endpoints):
        info, quote = reader.check(key, d, fetch)
        info.update(source=name, contract=contract)
        history.append(info)
        if info["status"] not in ("NOT_READY", "NETWORK_ERROR"):
            break
    if (
        not quote
        and info["status"] == "NOT_READY"
        and history[0]["status"] == "NETWORK_ERROR"
    ):
        info = history[0]
    summary = {
        **info,
        "attempts_by_source": history,
        "requests": sum(a["requests"] for a in history),
        "elapsed_ms": sum(a["elapsed_ms"] for a in history),
    }
    return summary, quote


def collect_tw(reader, d, *, tw_closed=(), month=None, cached=None):
    if not tw_open(d, tw_closed):
        raise ValueError("closed cash day")
    prev = previous(d, tw_open, tw_closed)
    contract = month or tx_month(d, tw_closed)
    audit = []
    reuse = {}
    if (
        cached
        and cached.get("contract") == contract
        and cached.get("tw", {}).get("day") == str(d)
    ):
        reuse = {
            a["name"]: a
            for a in cached["audit"]
            if a.get("status") == "MATCH"
            and a.get("expected") == str(d)
            and "name" in a
        }
    tw_old = (cached or {}).get("tw", {})

    def fetch(name, fn, old):
        if name in reuse and old is not None:
            audit.append({**reuse[name], "reused": True})
            return old
        info, res = reader.check(name, d, fn)
        audit.append(info)
        return res

    ta = fetch(
        "taiex", lambda: rate(api.taiex(reader.data(api.TWSE), d)), tw_old.get("taiex")
    )
    ot = fetch(
        "tpex", lambda: rate(api.tpex(reader.data(api.TPEX), d)), tw_old.get("tpex")
    )
    vx = fetch("tw_vix", lambda: vix(reader.tw_vix(d, prev)), tw_old.get("vix"))
    base = (cached or {}).get("base")
    if (
        "tx_base" in reuse
        and base
        and base.get("date") == str(d)
        and base.get("session") == "一般"
        and base.get("contract") == contract
        and base.get("settlement")
    ):
        audit.append({**reuse["tx_base"], "reused": True})
    else:
        info, base = checked_tx(reader, d, contract)
        audit.append(info)
    b = fetch(
        "breadth",
        lambda: get_breadth(reader, d),
        (cached or {}).get("breadth_quality")
        if tw_old.get("breadth") and tw_old.get("limits")
        else None,
    )
    if b and audit[-1].get("reused"):
        breadth, limits = tw_old["breadth"], tw_old["limits"]
    else:
        c = b["counts"] if b else None
        breadth = {"up": c["up"], "down": c["down"]} if c else None
        limits = {"up": c["estimated_up"], "down": c["estimated_down"]} if c else None
    tw = Taiwan(day=d, taiex=ta, tpex=ot, vix=vx, breadth=breadth, limits=limits)
    return {
        "tw": tw.model_dump(mode="json"),
        "base": base,
        "contract": contract,
        "breadth_quality": b,
        "audit": audit,
    }


def assemble(
    reader, now, snapshot, *, tw_closed=(), us_closed=(), night_closed=(), clock=None
):
    """night_closed holds official TX attribution days with no night session."""
    if now.tzinfo is None:
        raise ValueError("clock must include timezone")
    d = now.astimezone(TW).date()
    if not tw_open(d, tw_closed):
        raise ValueError("not an open date")
    prior = previous(d, tw_open, tw_closed)
    tw = Taiwan.model_validate(snapshot["tw"])
    if tw.day != prior:
        raise ValueError("wrong cash snapshot")
    u = previous(d, us_close, us_closed)
    if us_close(u, us_closed) > now:
        raise api.NotReady()
    prev = previous(u, us_close, us_closed)
    audit = []
    quotes = {}
    for k, symbol in api.US.items():
        info, q = reader.check(k, u, lambda symbol=symbol: reader.fm(symbol, u, prev))
        audit.append(info)
        quotes[k] = q
    am = {
        "day": u,
        "vix": vix(quotes["us_vix"]),
        **{k: rate(quotes[k]) for k in ("ixic", "sox", "tsm")},
    }
    contract = snapshot["contract"]
    night = {
        "trade_day": d,
        "contract": contract,
        "status": "closed" if d in night_closed else "missing",
    }
    if d not in night_closed:
        base = snapshot.get("base")

        def validate_reference():
            if not base:
                raise api.TxPending("BASE_MISSING")
            if tx_end(prior) > now:
                raise api.TxPending("SESSION_OPEN")
            if (
                base.get("date") != str(prior)
                or base.get("contract") != contract
                or base.get("session") != "一般"
                or not base.get("settlement")
            ):
                raise api.TxInvalid("BASE_IDENTITY")
            return api.number(base["settlement"], True)

        info, ref = reader.check("tx", d, validate_reference)
        tx = None
        if ref is not None:
            info, tx = checked_tx(reader, d, contract, start=prior, base=ref)
        audit.append(info)
        if tx:
            night.update(
                status="final", last=tx["last"], base=tx["base"], observed=tx_end(prior)
            )
    done = clock() if clock else now
    if done.astimezone(TW).date() != d:
        raise ValueError("crossed day")
    f = Frame(as_of=done, tw=tw, us=am, night=night, us_holiday=carry_day(d, us_closed))
    return f, audit
