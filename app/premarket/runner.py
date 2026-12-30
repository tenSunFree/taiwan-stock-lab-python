"""Scheduling wrapper for the shadow job. No scoring, no LINE.

GitHub can start scheduled runs late or drop them, so the morning run starts
early, waits for 08:00, retries inside one job, and trusts only the frozen row
in the database. A separate audit run reports days without a frozen result.

plan runs before the dependencies are installed, so third-party imports stay
inside the functions that need them.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time as clock
from datetime import datetime, time, timedelta

from .calendar import TW, dates, tw_open

EVENING = "37 11,13 * * 1-5"
MORNING = ("35,47 23 * * 0-4", "9 0 * * 1-5")
AUDIT = "37 0 * * 1-5"

OPEN = time(8, 0, 30)
FALLBACK = time(8, 25, 5)  # the job may freeze a degraded card from 08:25
STOP = time(8, 28)
DEADLINE = time(8, 30)
# Two sources that time out on every retry take about 220 seconds before the
# last fallback, so the cap must stay above that.
ATTEMPT_SECONDS = 280
SCOPE = "internal:premarket:shadow"  # same scope as job.execute()


def now_tw():
    return datetime.now(TW)


def choose(trigger, requested, now):
    if trigger == EVENING:
        return "cash"
    if trigger in MORNING:
        return "am"
    if trigger == AUDIT:
        return "audit"
    if trigger:
        raise ValueError("unknown schedule")
    if requested not in ("", "auto"):
        return requested
    if now.hour >= 18:
        return "cash"
    return "am" if now.time() < DEADLINE else "audit"


def seconds_until(now, target):
    return (datetime.combine(now.date(), target, TW) - now).total_seconds()


def report(text):
    """Print the result and show it on the run page without opening the log."""
    print(text, flush=True)
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text.replace("::error::", "FAILED ") + "\n")


def plan(trigger, requested, *, now_fn=now_tw):
    now = now_fn()
    extra = dates(os.getenv("PREMARKET_TW_CLOSED", "").replace(",", " "))
    if not tw_open(now.date(), extra):
        return "closed"
    return choose(trigger, requested, now)


def wait_for_window(*, now_fn=now_tw, sleep=clock.sleep):
    left = seconds_until(now_fn(), OPEN)
    if 0 < left <= 3600:
        print(f"Waiting {left:.0f}s for 08:00 Taipei", flush=True)
        sleep(left)


def run_job(phase, timeout=None):
    """Return the exit code and the output, which never holds credentials."""
    command = [sys.executable, "-m", "app.premarket.job", phase, "--database"]
    try:
        done = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "::warning::premarket_attempt_timeout"
    return done.returncode, done.stdout


def last_state(output):
    found = re.findall(r"^PREMARKET (\w+)\s*$", output, re.MULTILINE)
    return found[-1] if found else ""


def frozen_at(day):
    """Local time of today's frozen shadow card, or None. Read only."""
    from sqlalchemy import create_engine

    from app.clients.idempotency import hash_target_id

    from .job import read_slot

    db = create_engine(os.environ["DATABASE_URL"], hide_parameters=True)
    try:
        slot = read_slot(db, day, hash_target_id(SCOPE))
    finally:
        db.dispose()
    if not slot:
        return None
    created = slot["created"]
    return created.astimezone(TW) if created.tzinfo else created


def confirm(reason, *, now_fn=now_tw, lookup=frozen_at):
    day = now_fn().date()
    try:
        created = lookup(day)
    except Exception as exc:  # noqa: BLE001 - never print connection details
        report(f"::error::AUDIT_ERROR {type(exc).__name__}, result unknown for {day}")
        return 1
    if created is None:
        report(f"::error::NO_FROZEN_RESULT {day} ({reason})")
        return 1
    report(f"FROZEN_CONFIRMED {day} at {created:%H:%M:%S} ({reason})")
    return 0


def collect(*, now_fn=now_tw, sleep=clock.sleep, run=run_job, check=confirm):
    while True:
        left = seconds_until(now_fn(), DEADLINE)
        if left <= 0:
            return check("window closed")
        code, output = run("am", min(ATTEMPT_SECONDS, left))
        print(output, flush=True)
        state = last_state(output)
        if code == 0 and state == "CLOSED":
            return 0
        if state in ("OUTSIDE", "EXPIRED"):
            return check(state)
        if code == 0 and state not in ("WAIT", "WARMUP"):
            return check(state or "unknown state")

        now = now_fn()
        to_fallback = seconds_until(now, FALLBACK)
        to_stop = seconds_until(now, STOP)
        if to_stop <= 0:
            return check(state or f"exit {code}")
        if to_fallback <= 0:
            pause = min(60, to_stop)
        elif "RATE_LIMIT" in output:
            pause = to_fallback  # more requests would only extend the limit
        else:
            pause = min(60 if code else 240, to_fallback)
        print(f"Retry after {state or f'exit {code}'} in {pause:.0f}s", flush=True)
        sleep(max(pause, 1))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["plan", "wait", "cash", "am", "audit"])
    p.add_argument("--trigger", default="")
    p.add_argument("--phase", default="auto", choices=["auto", "cash", "am", "audit"])
    a = p.parse_args(argv)
    if a.command == "plan":
        phase = plan(a.trigger, a.phase)
        report(f"PHASE {phase}")
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as f:
            f.write(f"PHASE={phase}\n")
        return 0
    if a.command == "wait":
        wait_for_window()
        return 0
    if not os.getenv("DATABASE_URL"):
        p.error("DATABASE_URL is required")
    if a.command == "cash":
        code, output = run_job("cash", timedelta(minutes=10).total_seconds())
        print(output)
        report(f"PREMARKET {last_state(output) or f'cash failed, exit {code}'}")
        return code
    return collect() if a.command == "am" else confirm("audit")


if __name__ == "__main__":
    raise SystemExit(main())
