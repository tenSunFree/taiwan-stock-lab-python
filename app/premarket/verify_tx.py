"""Recheck a dated TX quote without running the job. No LINE, FinMind or DB writes.

--date alone queries the two dated TAIFEX reports. With --html, supply either
--regular-html or --base for completely offline verification. A matching local
morning observation is used for an optional, in-memory replay only.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import httpx

from . import capture_samples as api
from .calendar import TW, dates, previous, tw_open, tx_end, tx_month
from .engine import RULE, Frame, score


def saved_report(path):
    if path.stat().st_size > 16_000_000:
        raise api.TxInvalid("PAGE_SIZE")
    return path.read_bytes()


def replay(path, d, prior, quote):
    if not path.is_file():
        return "NO_LOCAL_DB"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as c:
        row = c.execute(
            """SELECT body FROM market_premarket_observations
               WHERE kind='am' AND session_day=? AND rule=?
               ORDER BY recorded DESC, id DESC LIMIT 1""",
            (str(d), RULE),
        ).fetchone()
    if not row:
        return "NO_AM_SAMPLE"
    body = json.loads(row[0])
    f = Frame.model_validate(body["input"])
    n = f.night
    if (
        f.day != d
        or f.tw.day != prior
        or n.contract != quote["contract"]
        or n.status == "closed"
        or quote["date"] != str(d)
        or quote["session"] != "盤後"
        or not quote["base_verified"]
    ):
        return "SESSION_CONFLICT"
    ref = body.get("cash_base")
    if ref and (
        ref.get("date") != str(prior)
        or ref.get("contract") != n.contract
        or ref.get("session") != "一般"
        or api.number(ref["settlement"], True) != Decimal(quote["base"])
    ):
        return "STORED_BASE_CONFLICT"
    if n.status == "final" and (
        n.last != Decimal(quote["last"]) or n.base != Decimal(quote["base"])
    ):
        return "STORED_QUOTE_CONFLICT"
    fields = f.model_dump()
    fields["night"].update(
        status="final", last=quote["last"], base=quote["base"], observed=tx_end(prior)
    )
    r = score(Frame.model_validate(fields))
    return f"{r.label} {r.total}/6 TW={r.tw} US={r.us} TX={r.tx} gaps={r.gaps}"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--date", required=True, type=date.fromisoformat)
    p.add_argument("--contract", type=api.month_check)
    p.add_argument("--html", type=Path, help="Saved TAIFEX TX night HTML (no network)")
    ref = p.add_mutually_exclusive_group()
    ref.add_argument("--regular-html", type=Path)
    ref.add_argument(
        "--base", help="Prior settlement independently checked by the operator"
    )
    p.add_argument("--no-replay", action="store_true", help="Never open local SQLite")
    args = p.parse_args(argv)
    if bool(args.html) != bool(args.regular_html or args.base):
        p.error("offline mode needs --html plus --base or --regular-html")
    d = args.date
    extra = dates(os.getenv("PREMARKET_TW_CLOSED", "").replace(",", " "))
    if not tw_open(d, extra) or d in dates(
        os.getenv("PREMARKET_NIGHT_CLOSED", "").replace(",", " ")
    ):
        print("TX_CHECK CLOSED")
        return 2
    prior = previous(d, tw_open, extra)
    if tx_end(prior) > datetime.now(TW):
        print("TX_CHECK SESSION_OPEN")
        return 2
    month = args.contract or tx_month(prior, extra)
    if args.html:
        page = saved_report(args.html)
        base = (
            api.tx_web_regular(saved_report(args.regular_html), prior, month)[
                "settlement"
            ]
            if args.regular_html
            else args.base
        )
        origin = "saved_reports" if args.regular_html else "manual_base"
    else:
        with httpx.Client(
            timeout=httpx.Timeout(35, connect=8), follow_redirects=False
        ) as client:
            reader = api.Reader(client)
            regular = reader.get(api.TX_WEB, api.tx_web_params(prior, regular=True))
            base = api.tx_web_regular(regular, prior, month)["settlement"]
            page = reader.get(api.TX_WEB, api.tx_web_params(d))
        origin = "dated_reports"
    quote = api.tx_web_night(page, d, month, start=prior, base=base)
    print(
        "TX_CHECK MATCH",
        d,
        month,
        "prior=" + str(prior),
        "base=" + quote["base"],
        "last=" + quote["last"],
        f"pct={Decimal(quote['pct']):+.2f}%",
        "source=" + origin,
    )
    if not args.no_replay:
        try:
            result = replay(Path("out/premarket/shadow.sqlite3"), d, prior, quote)
        except (sqlite3.Error, ValueError, KeyError, TypeError, OSError):
            result = "UNREADABLE_LOCAL_SAMPLE"
        print("REPLAY_ONLY", result)
        if result.endswith("_CONFLICT") or result == "UNREADABLE_LOCAL_SAMPLE":
            return 2
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (api.TxPending, api.TxInvalid) as exc:
        print(
            "TX_CHECK",
            "NOT_READY" if isinstance(exc, api.TxPending) else "INVALID",
            str(exc),
        )
        raise SystemExit(2) from None
    except (OSError, ValueError, httpx.HTTPError, KeyError) as exc:
        print("TX_CHECK FAILED", type(exc).__name__)
        raise SystemExit(2) from None
