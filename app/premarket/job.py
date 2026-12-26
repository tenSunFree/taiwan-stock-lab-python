"""Pre-market shadow job. No ranking imports. Never broadcasts.
Only an explicit --self-test plus opt-in credentials can address a single LINE test user.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from datetime import date, datetime, time
from pathlib import Path
from uuid import uuid4

import httpx
from sqlalchemy import (
    Column,
    Date,
    DateTime,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clients.idempotency import hash_target_id
from app.clients.line_client import LineMessagingClient
from app.db.delivery_repository import DeliveryRepository
from app.db.models import MessageDelivery
from app.delivery.service import DeliveryService, OutboundMessage

from .calendar import TW, dates, previous, tw_open
from .capture_samples import Reader, month_check
from .engine import RULE, score
from .flex import create
from .preview import render
from .sources import assemble, collect_tw

meta = MetaData()
events = Table(
    "market_premarket_observations",
    meta,
    Column("id", String(32), primary_key=True),
    Column("session_day", Date, nullable=False),
    Column("kind", String(16), nullable=False),
    Column("recorded", DateTime(timezone=True), nullable=False),
    Column("rule", String(32), nullable=False),
    Column("state", String(24), nullable=False),
    Column("body", Text, nullable=False),
)
outbox = Table(
    "market_premarket_frozen",
    meta,
    Column("session_day", Date, primary_key=True),
    Column("scope", String(64), primary_key=True),
    Column("rule", String(32), nullable=False),
    Column("template", String(24), nullable=False),
    Column("created", DateTime(timezone=True), nullable=False),
    Column("observation_id", String(32), nullable=False),
    Column("message", Text, nullable=False),
)
TEMPLATE = "am-card-v2"
TAG = "影子試算・廣度估算｜TWSE／TPEx／TAIFEX／FinMind"


def clock():
    return datetime.now(TW)


def compact(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def record(db, d, kind, state, body, when):
    id_ = uuid4().hex
    with db.begin() as c:
        c.execute(
            events.insert().values(
                id=id_,
                session_day=d,
                kind=kind,
                recorded=when,
                rule=RULE,
                state=state,
                body=compact(body),
            )
        )
    return id_


def quality(snap):
    # Prefer a complete run. A later failed request cannot destroy a good observation.
    return sum(x["status"] != "MATCH" for x in snap["audit"])


_CASH_SOURCES = {"taiex", "tpex", "tw_vix", "tx_base", "breadth"}


def cash_state(snap):
    items = snap["audit"]
    if (
        len(items) != len(_CASH_SOURCES)
        or {a.get("name") for a in items} != _CASH_SOURCES
    ):
        return "INCOMPLETE"
    pending = [a for a in items if a.get("status") != "MATCH"]
    if not pending:
        return "STORED"
    if all(
        a["name"] in {"taiex", "tx_base"} and a.get("status") == "NOT_READY"
        for a in pending
    ):
        return "PARTIAL"
    return "INCOMPLETE"


def exit_code(state):
    return 2 if state in ("EXPIRED", "ALERT_ONLY", "INCOMPLETE") else 0


def tx_log(items):
    for a in items:
        if a.get("name") in {"tx", "tx_base"}:
            attempts = a.get("attempts_by_source") or [a]
            print(
                a["name"],
                [
                    (x.get("source", "local"), x["status"], x.get("reason", ""))
                    for x in attempts
                ],
            )
            if len(attempts) > 1:
                print(
                    "::warning::premarket_tx_fallback", a["name"], attempts[0]["status"]
                )


def _combine_cash(rows, day, month=None):
    """Read a consistent view without overwriting any stored observation.

    Prefer complete observations. Fill holes only within the same rule, session
    and contract. Keep breadth and limits together and preserve source provenance.
    """
    eligible = [
        (oid, snap)
        for oid, snap in rows
        if (not month or snap.get("contract") == month)
        and snap.get("tw", {}).get("day", str(day)) == str(day)
    ]
    if not eligible:
        return None
    _, best = min(eligible, key=lambda item: quality(item[1]))
    if not quality(best):
        return best
    contract = best.get("contract")
    if not contract or best.get("tw", {}).get("day") != str(day):
        return best
    view = copy.deepcopy(best)
    slots = {e.get("name"): i for i, e in enumerate(view["audit"])}
    if set(slots) != _CASH_SOURCES or len(view["audit"]) != len(slots):
        return best
    # Newest first, but only fill failures in the selected run.
    for oid, candidate in eligible:
        if candidate.get("contract") != contract or candidate.get("tw", {}).get(
            "day"
        ) != str(day):
            continue
        for check in candidate["audit"]:
            name = check.get("name")
            if (
                name not in slots
                or check["status"] != "MATCH"
                or check.get("expected") != str(day)
                or view["audit"][slots[name]]["status"] == "MATCH"
            ):
                continue
            tw = candidate["tw"]
            if name == "tx_base":
                base = candidate.get("base")
                if (
                    not base
                    or not base.get("settlement")
                    or base.get("date") != str(day)
                    or base.get("session") != "一般"
                    or base.get("contract") != contract
                ):
                    continue
                view["base"] = base
            elif name == "breadth":
                if (
                    not tw.get("breadth")
                    or not tw.get("limits")
                    or not candidate.get("breadth_quality")
                ):
                    continue
                view["tw"].update(breadth=tw["breadth"], limits=tw["limits"])
                view["breadth_quality"] = candidate["breadth_quality"]
            else:
                key = "vix" if name == "tw_vix" else name
                if tw.get(key) is None:
                    continue
                view["tw"][key] = tw[key]
            view["audit"][slots[name]] = {**check, "filled_from": oid}
        if not quality(view):
            break
    return view


def load_tw(db, d, month=None):
    with db.connect() as c:
        rows = c.execute(
            select(events.c.id, events.c.body)
            .where(
                events.c.session_day == d,
                events.c.kind == "cash",
                events.c.rule == RULE,
            )
            .order_by(events.c.recorded.desc(), events.c.id.desc())
        )
        return _combine_cash(((oid, json.loads(body)) for oid, body in rows), d, month)


def read_slot(db, d, scope):
    with db.connect() as c:
        return (
            c.execute(
                select(outbox).where(outbox.c.session_day == d, outbox.c.scope == scope)
            )
            .mappings()
            .first()
        )


def lock(db, d, scope, obs, msg, now):
    try:
        with db.begin() as c:
            c.execute(
                outbox.insert().values(
                    session_day=d,
                    scope=scope,
                    rule=RULE,
                    template=TEMPLATE,
                    created=now,
                    observation_id=obs,
                    message=compact(msg),
                )
            )
    except IntegrityError:
        if not read_slot(db, d, scope):
            raise
    return read_slot(db, d, scope)


def policy(f):
    """08:25 is a fallback cutoff, 08:30 is a hard exclusive deadline."""
    t = f.as_of.astimezone(TW).time()
    if t < time(7, 30) or t >= time(8, 30):
        return "EXPIRED"
    if t < time(8):
        return "WARMUP"
    r = score(f)
    if r.gaps and t < time(8, 25):
        return "WAIT"
    if r.level is None or "tx" in r.gaps:
        return "ALERT_ONLY"
    return "DEGRADED" if r.gaps or f.night.status == "closed" else "READY"


def push_test(db, slot, user, line, now):
    if (
        not user
        or slot["scope"] != hash_target_id(user)
        or slot["session_day"] != now.astimezone(TW).date()
    ):
        raise ValueError("target/date mismatch")
    if not time(8) <= now.astimezone(TW).time() < time(8, 30):
        return "EXPIRED"
    if slot["rule"] != RULE or slot["template"] != TEMPLATE:
        raise ValueError("version conflict")
    with Session(db) as s:
        service = DeliveryService(repository=DeliveryRepository(s), line_client=line)
        return service.deliver_messages(
            trading_date=slot["session_day"],
            strategy_version=slot["rule"],
            target_id=user,
            message_version=slot["template"],
            messages=[
                OutboundMessage(
                    payload=json.loads(slot["message"]), fingerprint=slot["message"]
                )
            ],
        )[0]


def envdays(k):
    return dates(os.environ.get(k, "").replace(",", " "))


def execute(
    db,
    reader,
    phase,
    *,
    now_fn=clock,
    month=None,
    user=None,
    line=None,
    folder=None,
    cash_date=None,
):
    start = now_fn().astimezone(TW)
    d = start.date()
    extra = envdays("PREMARKET_TW_CLOSED")
    if cash_date is not None:
        latest = (
            d
            if tw_open(d, extra) and start.time() >= time(18)
            else previous(d, tw_open, extra)
        )
        if phase != "cash" or user or cash_date != latest:
            raise ValueError("only the latest completed cash session is supported")
        d = cash_date
    if not tw_open(d, extra):
        return "CLOSED"
    if phase == "cash":
        if cash_date is None and not time(18) <= start.time() < time(23, 50):
            return "OUTSIDE"
        snap = collect_tw(reader, d, tw_closed=extra, month=month)
        state = cash_state(snap)
        record(db, d, "cash", state, snap, now_fn())
        print("cash", [(i["name"], i["status"]) for i in snap["audit"]])
        tx_log(snap["audit"])
        if state == "PARTIAL":
            print("::warning::premarket_cash_partial")
        return state
    if phase != "am":
        raise ValueError("bad job")
    if not time(7, 30) <= start.time() < time(8, 30):
        return "OUTSIDE"
    scope = hash_target_id(user or "internal:premarket:shadow")
    prior = read_slot(db, d, scope)
    if prior:
        if user:
            return push_test(db, prior, user, line, now_fn())
        return "SKIPPED_ALREADY_FROZEN"
    prev = previous(d, tw_open, extra)
    snap = load_tw(db, prev, month)
    if snap is None or quality(snap) > 0:
        # A partial refresh cannot replace a previous complete snapshot.
        selected_month = month or (snap and snap.get("contract"))
        fresh = collect_tw(
            reader, prev, tw_closed=extra, month=selected_month, cached=snap
        )
        tx_log(fresh["audit"])
        record(
            db,
            prev,
            "cash",
            cash_state(fresh),
            fresh,
            now_fn(),
        )
        snap = load_tw(db, prev, fresh["contract"])
        if snap is None:
            raise ValueError("no valid prior session")
    if month and snap["contract"] != month:
        raise ValueError("month mismatch")
    f, audit = assemble(
        reader,
        start,
        snap,
        tw_closed=extra,
        us_closed=envdays("PREMARKET_US_CLOSED"),
        night_closed=envdays("PREMARKET_NIGHT_CLOSED"),
        clock=now_fn,
    )
    state = policy(f)
    r = score(f)
    msg = create(f, TAG)
    obs = record(
        db,
        d,
        "am",
        state,
        {
            "input": f.model_dump(mode="json"),
            "score": r.model_dump(mode="json"),
            "label": r.label,
            "cash_audit": snap["audit"],
            "audit": audit,
            "template": TEMPLATE,
            "cash_base": snap["base"],
            "breadth_quality": snap.get("breadth_quality"),
        },
        f.as_of,
    )
    print("am", [(i["name"], i["status"]) for i in audit], "gaps", r.gaps)
    tx_log(audit)
    if folder:
        render(folder / obs, "am", f, TAG)
    if state not in ("READY", "DEGRADED"):
        return state
    freeze_time = now_fn().astimezone(TW)
    if freeze_time.date() != d or not time(8) <= freeze_time.time() < time(8, 30):
        record(db, d, "deadline", "EXPIRED", {"observation_id": obs}, freeze_time)
        return "EXPIRED"
    slot = lock(db, d, scope, obs, msg, freeze_time)
    if state == "DEGRADED":
        print("::warning::premarket_degraded")
    return push_test(db, slot, user, line, now_fn()) if user else state


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=["cash", "am", "init-local"])
    p.add_argument(
        "--database",
        action="store_true",
        help="Use dedicated PREMARKET_DATABASE_URL, pre-create tables",
    )
    p.add_argument(
        "--self-test",
        action="store_true",
        help="Explicitly allow one real test push to PREMARKET_TEST_USER",
    )
    p.add_argument("--contract", type=month_check)
    p.add_argument("--use-token", action="store_true")
    p.add_argument(
        "--cash-date",
        type=date.fromisoformat,
        help="Local only. Bootstrap the latest completed session.",
    )
    a = p.parse_args()
    if a.cash_date and (a.phase != "cash" or a.database or a.self_test):
        p.error("cash-date is only valid for local cash")
    user = None
    line = None
    if a.self_test:
        if (
            a.phase != "am"
            or os.getenv("PREMARKET_ALLOW_TEST") != "yes"
            or os.getenv("REPORT_DRY_RUN", "true").lower() != "false"
        ):
            p.error("self-test requires explicit opt-in and dry run disabled")
        user = os.getenv("PREMARKET_TEST_USER", "").strip()
        token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
        if not re.fullmatch(r"U[0-9a-fA-F]{32}", user) or not token:
            p.error("single test user and LINE token required")
        line = LineMessagingClient(channel_access_token=token, max_attempts=1)
    if a.use_token and not os.getenv("FINMIND_TOKEN"):
        p.error("missing FINMIND_TOKEN")
    if a.database and (
        not os.getenv("PREMARKET_DATABASE_URL") or a.phase == "init-local"
    ):
        p.error("check database configuration")
    folder = Path("out/premarket")
    folder.mkdir(exist_ok=True, parents=True)
    db = create_engine(
        os.environ["PREMARKET_DATABASE_URL"]
        if a.database
        else "sqlite:///out/premarket/shadow.sqlite3",
        hide_parameters=True,
    )
    try:
        if not a.database:
            meta.create_all(db)
            if user:
                MessageDelivery.__table__.create(db, checkfirst=True)
        if a.phase == "init-local":
            return 0
        with httpx.Client(
            timeout=httpx.Timeout(35, connect=8), follow_redirects=False
        ) as client:
            reader = Reader(
                client, os.getenv("FINMIND_TOKEN", "").strip() if a.use_token else ""
            )
            state = execute(
                db,
                reader,
                a.phase,
                month=a.contract,
                cash_date=a.cash_date,
                user=user,
                line=line,
                folder=None if a.database else folder,
            )
            print("PREMARKET", state)
            return exit_code(state)
    finally:
        db.dispose()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - never include payloads, URLs or credentials
        print("::error::premarket_failure", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
