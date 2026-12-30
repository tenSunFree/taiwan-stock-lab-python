import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine

from app.clients.idempotency import hash_target_id
from app.premarket import job, runner
from app.premarket.calendar import TW

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/premarket-shadow.yml"


class Clock:
    def __init__(self, hms, day="2026-12-30"):
        self.now = datetime.fromisoformat(f"{day}T{hms}+08:00").astimezone(TW)
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(round(seconds))
        self.now += timedelta(seconds=seconds)


def drive(clock, *results, took=15):
    """Run collect() against scripted (code, output) pairs."""
    queue, limits, reasons = list(results), [], []

    def run(phase, timeout):
        assert phase == "am"
        limits.append(timeout)
        clock.now += timedelta(seconds=took)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def check(reason):
        reasons.append(reason)
        return 7

    code = runner.collect(now_fn=clock, sleep=clock.sleep, run=run, check=check)
    return code, reasons, limits


def out(state, extra=""):
    return f"am [...]\n{extra}\nPREMARKET {state}\n"


@pytest.fixture(autouse=True)
def no_extra_holidays(monkeypatch):
    monkeypatch.delenv("PREMARKET_TW_CLOSED", raising=False)


@pytest.mark.parametrize(
    ("trigger", "requested", "hms", "phase"),
    [
        (runner.EVENING, "auto", "19:40:00", "cash"),
        (runner.MORNING[1], "auto", "08:12:00", "am"),
        (runner.AUDIT, "auto", "09:20:00", "audit"),
        ("", "auto", "19:00:00", "cash"),
        ("", "auto", "08:10:00", "am"),
        ("", "auto", "12:00:00", "audit"),
        ("", "audit", "19:00:00", "audit"),
    ],
)
def test_phase(trigger, requested, hms, phase):
    assert runner.plan(trigger, requested, now_fn=Clock(hms)) == phase


def test_early_start_waits_for_the_window():
    clock = Clock("07:39:30")
    assert runner.plan(runner.MORNING[0], "auto", now_fn=clock) == "am"
    runner.wait_for_window(now_fn=clock, sleep=clock.sleep)
    assert clock.now.strftime("%H:%M:%S") == "08:00:30"
    runner.wait_for_window(now_fn=clock, sleep=clock.sleep)
    assert len(clock.sleeps) == 1


def test_closed_day_and_unknown_schedule(monkeypatch):
    holiday = Clock("07:39:30", "2027-01-01")
    assert runner.plan(runner.MORNING[0], "auto", now_fn=holiday) == "closed"
    monkeypatch.setenv("PREMARKET_TW_CLOSED", "2026-12-30")
    assert runner.plan(runner.AUDIT, "auto", now_fn=Clock("08:40:00")) == "closed"
    monkeypatch.delenv("PREMARKET_TW_CLOSED")
    with pytest.raises(ValueError):
        runner.plan("0 0 * * *", "auto", now_fn=Clock("08:00:00"))


@pytest.mark.parametrize("state", ["READY", "DEGRADED", "SKIPPED_ALREADY_FROZEN"])
def test_success_is_still_verified(state):
    clock = Clock("08:00:40")
    assert drive(clock, (0, out(state))) == (7, [state], [runner.ATTEMPT_SECONDS])
    assert not clock.sleeps


def test_missing_data_retries_until_the_fallback():
    clock = Clock("08:00:40")
    pending = [(0, out("WAIT"))] * 6
    code, reasons, _ = drive(clock, *pending, (0, out("DEGRADED")))
    assert code == 7 and reasons == ["DEGRADED"]
    assert "08:25:05" <= clock.now.strftime("%H:%M:%S") < "08:28:00"


def test_crash_retries_quickly_and_rate_limit_backs_off():
    clock = Clock("08:00:40")
    drive(clock, (1, "::error::premarket_failure X"), (0, out("READY")))
    assert clock.sleeps == [60]
    clock = Clock("08:00:40")
    limited = out("WAIT", "am [('us_vix', 'RATE_LIMIT')]")
    drive(clock, (0, limited), (0, out("DEGRADED")))
    assert len(clock.sleeps) == 1
    assert clock.now.strftime("%H:%M:%S") == "08:25:20"


def test_gives_up_before_the_deadline():
    clock = Clock("08:24:00")
    code, reasons, limits = drive(clock, (2, out("ALERT_ONLY")))
    assert code == 7 and reasons == ["ALERT_ONLY"]
    assert clock.now.strftime("%H:%M") == "08:28" and min(limits) > 0


def test_a_hung_attempt_cannot_pass_the_deadline():
    clock = Clock("08:27:59")
    _, _, limits = drive(clock, (124, "timeout"), took=5)
    assert limits == [121]


@pytest.mark.parametrize("state", ["OUTSIDE", "EXPIRED"])
def test_late_result_is_checked_in_the_database(state):
    clock = Clock("08:29:30")
    assert drive(clock, (0, out(state)))[1] == [state]
    assert drive(Clock("08:54:00"), (0, "unused"))[1:] == (["window closed"], [])


def test_unknown_state_is_not_success():
    assert drive(Clock("08:01:00"), (0, "no state line"))[1] == ["unknown state"]
    assert drive(Clock("08:01:00"), (0, out("CLOSED")))[:2] == (0, [])


def test_confirm_reads_only_todays_shadow_row(tmp_path, monkeypatch, capsys):
    path = tmp_path / "shadow.sqlite"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    url = f"sqlite:///{path.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    clock = Clock("08:40:00")
    assert runner.confirm("audit", now_fn=clock) == 1
    assert "AUDIT_ERROR" in capsys.readouterr().out

    db = create_engine(url)
    job.meta.create_all(db)
    today = clock.now.date()
    created = clock.now.replace(hour=8, minute=1, second=5)
    job.lock(db, today, "someone-else", "a", {}, created)
    scope = hash_target_id(runner.SCOPE)
    job.lock(db, today - timedelta(days=1), scope, "b", {}, created)
    assert runner.confirm("audit", now_fn=clock) == 1
    assert "NO_FROZEN_RESULT 2026-12-30" in capsys.readouterr().out

    job.lock(db, today, scope, "c", {}, created)
    db.dispose()
    before = path.read_bytes()
    assert runner.confirm("audit", now_fn=clock) == 0
    assert "FROZEN_CONFIRMED 2026-12-30 at 08:01:05" in capsys.readouterr().out
    assert path.read_bytes() == before
    assert "FROZEN_CONFIRMED" in summary.read_text(encoding="utf-8")


def test_database_errors_do_not_leak_the_url(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "nosuchdb://user:hunter2@127.0.0.1/x")
    assert runner.confirm("audit", now_fn=Clock("08:40:00")) == 1
    text = capsys.readouterr().out
    assert "AUDIT_ERROR" in text and "hunter2" not in text


def test_plan_needs_no_installed_packages():
    code = (
        "import sys; import app.premarket.runner; "
        "assert not {'sqlalchemy', 'httpx', 'pydantic'} & set(sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=WORKFLOW.parents[2])


def test_workflow_matches_the_runner():
    flow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # PyYAML reads the bare key `on` as True.
    crons = {item["cron"] for item in flow[True]["schedule"]}
    assert crons == {runner.EVENING, *runner.MORNING, runner.AUDIT}
    group = flow["concurrency"]["group"]
    assert runner.AUDIT in group and "inputs.phase == 'audit'" in group
    # The longest accepted wait starts at 07:00:30 and may collect until 08:30.
    assert flow["jobs"]["observe"]["timeout-minutes"] >= 95
    assert runner.ATTEMPT_SECONDS > 220
    steps = flow["jobs"]["observe"]["steps"]
    commands = [step.get("run", step.get("uses", "")) for step in steps]
    order = [
        next(i for i, text in enumerate(commands) if key in text)
        for key in ("runner plan", "pip install", "runner wait", "/auth@", "$PHASE")
    ]
    assert order == sorted(order)
    env = steps[-1]["env"]
    assert env["LINE_DELIVERY_MODE"] == "off" and env["REPORT_DRY_RUN"] == "true"
    assert not any("LINE_CHANNEL" in key for key in env)
