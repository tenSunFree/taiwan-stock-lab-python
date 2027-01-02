"""Local, manual LINE delivery of the frozen shadow card. No data collection.

test                   replay the latest stored card to one user (repeatable)
send --to self         send today's exact frozen message to LINE_TARGET_ID
send --to broadcast    require the same self preview, then operator confirmation
check --to TARGET      read today's recorded API acceptance, without sending
"""

from __future__ import annotations

import argparse
import json
import os
import re
from contextlib import contextmanager
from datetime import time

import httpx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.clients.idempotency import (
    create_delivery_idempotency_key,
    create_message_hash,
    hash_target_id,
)
from app.clients.line_client import (
    LineMessagingClient,
    LineNonRetryableError,
    LinePushError,
)
from app.db.delivery_repository import DeliveryRepository
from app.db.models import MessageDelivery
from app.delivery.service import (
    BROADCAST_DELIVERY_SCOPE,
    DeliveryService,
    OutboundMessage,
    build_message_part_version,
)

from . import job
from .calendar import TW, tw_open
from .runner import DEADLINE, SCOPE, now_tw

OPEN = time(8)
CLOSE = time(9)


class Refused(Exception):
    """Only fixed, safe messages. Never include DB URLs or credentials."""


def user_id():
    user = os.getenv("LINE_TARGET_ID", "").strip()
    if not re.fullmatch(r"U[0-9a-fA-F]{32}", user):
        raise Refused("LINE_TARGET_ID must be one LINE user ID")
    return user


def require_window(now, day):
    if now.date() != day or not OPEN <= now.time() < CLOSE:
        raise Refused("OUTSIDE_WINDOW 08:00 <= Taipei time < 09:00")


def rejection(response):
    """Name the invalid card field of a 400 without echoing any credential."""
    try:
        response.read()
        body = response.json()
        parts = [body["message"]]
        for item in body.get("details", []):
            parts.append(f"{item.get('property', '')}: {item.get('message', '')}")
        text = " | ".join(parts)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    for name in ("LINE_TARGET_ID", "LINE_CHANNEL_ACCESS_TOKEN"):
        value = os.getenv(name, "").strip()
        if value:
            text = text.replace(value, "***")
    return " " + " ".join(text.encode("ascii", "replace").decode().split())[:300]


@contextmanager
def line_client(transport, *, now_fn, day=None):
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    if not token:
        raise Refused("LINE_CHANNEL_ACCESS_TOKEN is missing")

    def before_request(request):
        # HTTPX runs the hook again for each retry after backoff.
        if day is not None:
            try:
                require_window(now_fn().astimezone(TW), day)
            except Refused as err:
                raise LineNonRetryableError(str(err)) from None

    def response_status(response):
        # Intercept 4xx before the shared client can persist a raw error body.
        status = response.status_code
        if status == 409:
            if not response.headers.get("x-line-accepted-request-id", "").strip():
                raise LineNonRetryableError("409 without accepted request ID")
        elif 400 <= status < 500:
            reason = rejection(response) if status == 400 else ""
            raise LineNonRetryableError(f"LINE HTTP {status}{reason}")

    hooks = {"request": [before_request], "response": [response_status]}
    with httpx.Client(
        transport=transport, timeout=10, follow_redirects=False, event_hooks=hooks
    ) as http:
        yield LineMessagingClient(channel_access_token=token, http_client=http)


def stored_message(slot):
    msg = json.loads(slot["message"])
    bubble = msg.get("contents", {})
    if (
        msg.get("type") != "flex"
        or not msg.get("altText")
        or bubble.get("type") != "bubble"
        or not bubble.get("body", {}).get("contents")
    ):
        raise Refused("INVALID_FLEX_CARD")
    return msg


def replay(db, now_fn, transport):
    """Use a copy so neither the frozen payload nor the delivery ledger changes."""
    today = now_fn().astimezone(TW).date()
    table = job.outbox
    with db.connect() as conn:
        slot = (
            conn.execute(
                select(table)
                .where(
                    table.c.scope == hash_target_id(SCOPE), table.c.session_day <= today
                )
                .order_by(table.c.session_day.desc())
                .limit(1)
            )
            .mappings()
            .first()
        )
    if slot is None:
        raise Refused("NO_STORED_CARD")
    day = slot["session_day"]
    msg = stored_message(slot)
    badge = f"【測試】{day} 歷史定稿"
    msg["altText"] = (badge + "｜" + msg["altText"])[:200]
    msg["contents"]["body"]["contents"].insert(
        0,
        {
            "type": "text",
            "text": badge,
            "color": "#A44602",
            "weight": "bold",
            "wrap": True,
        },
    )
    if len(job.compact(msg["contents"]).encode("utf-8")) > 30000:
        raise Refused("TEST_CARD_TOO_LARGE")
    user = user_id()
    with line_client(transport, now_fn=now_fn) as line:
        line.push_messages(target_id=user, messages=[msg])
    print(f"TEST_CARD_ACCEPTED {day} (self only, repeatable)")
    return 0


def load_today(db, now):
    day = now.date()
    slot = job.read_slot(db, day, hash_target_id(SCOPE))
    if slot is None:
        raise Refused(f"NO_FROZEN_CARD {day}")
    created = slot["created"]
    # The existing SQLite fixtures store Taipei wall time without a timezone.
    if created.tzinfo:
        created = created.astimezone(TW)
    if (
        created.date() != day
        or not OPEN <= created.time() < DEADLINE
        or created.time() > now.time()
        or slot["rule"] != job.RULE
        or slot["template"] not in {"am-card-v2", job.TEMPLATE}
    ):
        raise Refused("INVALID_FROZEN_TIME_OR_VERSION")
    e = job.events.c
    with db.connect() as conn:
        observation = conn.execute(
            select(e.state, e.body).where(
                e.id == slot["observation_id"],
                e.kind == "am",
                e.session_day == day,
                e.rule == slot["rule"],
            )
        ).first()
    if not observation or observation.state not in {"READY", "DEGRADED"}:
        raise Refused("INVALID_OR_MISSING_OBSERVATION")
    body = json.loads(observation.body)
    if body.get("template") != slot["template"]:
        raise Refused("OBSERVATION_TEMPLATE_MISMATCH")
    print(f"FROZEN {day} {created:%H:%M:%S} {observation.state} {slot['template']}")
    return slot, observation.state


def accepted(db, slot, target):
    """Check the persisted payload fingerprint as well as the delivery key."""
    key = create_delivery_idempotency_key(
        trading_date=slot["session_day"].isoformat(),
        strategy_version=slot["rule"],
        target_id=target,
        message_version=build_message_part_version(
            base_version=slot["template"], part_index=1, part_count=1
        ),
    )
    with db.connect() as conn:
        row = conn.execute(
            select(
                MessageDelivery.status,
                MessageDelivery.sent_at,
                MessageDelivery.message_hash,
            ).where(MessageDelivery.idempotency_key == key)
        ).first()
    if row and row.message_hash != create_message_hash(slot["message"]):
        raise Refused("DELIVERY_CONTENT_CONFLICT")
    return bool(row and row.status == "SUCCESS" and row.sent_at is not None)


def confirm_broadcast(day, state):
    phrase = str(day)
    if state == "DEGRADED":
        print("WARNING DEGRADED: review data gaps or a closed night session.")
        phrase += " DEGRADED"
    try:
        reply = input(
            f"Check the card on your phone. Send to ALL friends? Type {phrase} to confirm: "
        )
    except (EOFError, KeyboardInterrupt, OSError):
        raise Refused("BROADCAST_CANCELLED") from None
    if reply.strip() != phrase:
        raise Refused("BROADCAST_CANCELLED")


def process(db, args, now_fn, transport):
    if args.command == "test":
        return replay(db, now_fn, transport)

    now = now_fn().astimezone(TW)
    day = now.date()
    sending = args.command == "send"
    if sending:
        require_window(now, day)
        if not tw_open(day, job.envdays("PREMARKET_TW_CLOSED")):
            raise Refused("MARKET_CLOSED")
    slot, state = load_today(db, now)
    broadcast = args.to == "broadcast"
    target = BROADCAST_DELIVERY_SCOPE if broadcast else user_id()
    done = accepted(db, slot, target)
    if not sending:
        print(f"{'PUSH_CONFIRMED' if done else 'NOT_CONFIRMED'} {day} ({args.to})")
        return 0 if done else 1
    if done:
        print(f"PUSH SKIPPED_ALREADY_SENT {day} ({args.to})")
        return 0

    msg = stored_message(slot)
    if broadcast:
        if not accepted(db, slot, user_id()):
            raise Refused("SELF_PREVIEW_REQUIRED: send --to self first")
        confirm_broadcast(day, state)

    require_window(now_fn().astimezone(TW), day)
    fields = {
        "trading_date": day,
        "strategy_version": slot["rule"],
        "message_version": slot["template"],
        "messages": [OutboundMessage(payload=msg, fingerprint=slot["message"])],
    }
    with line_client(transport, now_fn=now_fn, day=day) as line, Session(db) as session:
        service = DeliveryService(
            repository=DeliveryRepository(session), line_client=line
        )
        if broadcast:
            result = service.deliver_broadcast_messages(**fields)[0]
        else:
            result = service.deliver_messages(target_id=target, **fields)[0]
    print(f"PUSH {result} {day} ({args.to})")
    return 0


def main(argv=None, *, now_fn=now_tw, transport=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("test", help="send one marked replay to yourself")
    for name in ("send", "check"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("--to", required=True, choices=("self", "broadcast"))
    args = parser.parse_args(argv)
    try:
        if args.command != "check":
            if os.getenv("GITHUB_ACTIONS", "").strip().lower() == "true":
                raise Refused("LOCAL_ONLY")
            if os.getenv("REPORT_DRY_RUN", "false").strip().lower() not in (
                "false",
                "0",
                "no",
                "off",
            ):
                raise Refused("DRY_RUN_BLOCKED")
        url = os.getenv("DATABASE_URL", "").strip()
        if not url:
            raise Refused("DATABASE_URL is missing")
        db = create_engine(url, hide_parameters=True)
        try:
            return process(db, args, now_fn, transport)
        finally:
            db.dispose()
    except Refused as err:
        print(f"PUSH_BLOCKED {err}")
    except LinePushError as err:
        # Fixed messages, plus the redacted reason of a 400.
        print(f"PUSH_FAILED {err}")
    except Exception as err:  # noqa: BLE001 - keep URLs and payloads private
        print(f"PUSH_FAILED {type(err).__name__}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
