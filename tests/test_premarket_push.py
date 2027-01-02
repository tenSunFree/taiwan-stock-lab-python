"""Run the real CLI, delivery repository and HTTP client against local fakes."""

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import create_engine, func, select

from app.clients.idempotency import hash_target_id
from app.clients.line_client import (
    LINE_BROADCAST_ENDPOINT,
    LINE_PUSH_ENDPOINT,
    LineMessagingClient,
)
from app.db.models import MessageDelivery
from app.premarket import job, push, runner
from app.premarket.capture_samples import Reader
from tests.test_premarket_runner import WORKFLOW, Clock
from tests.test_premarket_v22 import feed, normal, sample, web_page

DAY = "2027-01-04"
USER = "U" + "a" * 32
TOKEN = "test-secret-do-not-echo"
SELF = "send --to self"
ALL = "send --to broadcast"


@pytest.fixture
def clock():
    return Clock("08:02:00", DAY)


@pytest.fixture
def db(tmp_path, monkeypatch):
    for name in (
        "GITHUB_ACTIONS",
        "REPORT_DRY_RUN",
        "PREMARKET_TW_CLOSED",
        "PREMARKET_NIGHT_CLOSED",
        "PREMARKET_US_CLOSED",
    ):
        monkeypatch.delenv(name, raising=False)
    url = f"sqlite:///{(tmp_path / 'shadow.sqlite').as_posix()}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("LINE_TARGET_ID", USER)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", TOKEN)
    # Even hostile leftover settings must not decide the audience.
    monkeypatch.setenv("PREMARKET_PUSH", "broadcast")
    monkeypatch.setenv("LINE_DELIVERY_MODE", "broadcast")
    engine = create_engine(url)
    job.meta.create_all(engine)
    MessageDelivery.__table__.create(engine)
    yield engine
    engine.dispose()


def freeze(db, clock, *, state="READY", scope=runner.SCOPE, template=None):
    when = clock.now
    body = {"template": template or job.TEMPLATE}
    obs = job.record(db, when.date(), "am", state, body, when)
    message = {
        "type": "flex",
        "altText": "台股盤前風險",
        "contents": {
            "type": "bubble",
            "body": {
                "type": "box",
                "layout": "vertical",
                "contents": [{"type": "text", "text": str(when.date())}],
            },
        },
    }
    job.lock(db, when.date(), hash_target_id(scope), obs, message, when)
    return message


@pytest.fixture
def cli(db, clock, monkeypatch):
    def reply(request):
        run.calls.append(request)
        code = run.codes.pop(0) if run.codes else 200
        headers = {"x-line-accepted-request-id": "first"} if run.has_id else {}
        body = run.body or f"{USER} {TOKEN}"
        return httpx.Response(code, text=body, headers=headers)

    def run(command):
        return push.main(
            command.split(), now_fn=clock, transport=httpx.MockTransport(reply)
        )

    run.calls = []
    run.codes = []
    run.body = None
    run.has_id = True
    monkeypatch.setattr(LineMessagingClient, "_sleep", lambda *_: None)
    monkeypatch.setattr(
        "builtins.input", lambda _: pytest.fail("unexpected broadcast prompt")
    )
    return run


def count(engine):
    with engine.connect() as conn:
        return conn.scalar(select(func.count()).select_from(MessageDelivery))


def test_real_job_freezes_then_preview_and_broadcast_match(
    db, clock, cli, monkeypatch, capsys
):
    clock.now = normal.as_of + timedelta(minutes=1)
    job.record(db, normal.tw.day, "cash", "STORED", sample(), clock())
    with httpx.Client(transport=httpx.MockTransport(feed)) as client:
        assert (
            job.execute(db, Reader(client, sleep=lambda _: None), "am", now_fn=clock)
            == "READY"
        )
    slot = job.read_slot(db, normal.day, hash_target_id(runner.SCOPE))
    card = json.loads(slot["message"])
    assert "測試版" in card["altText"]
    assert cli(ALL) == 1 and not cli.calls
    assert cli(SELF) == cli(SELF) == 0
    assert cli("check --to self") == 0
    assert cli("check --to broadcast") == 1
    monkeypatch.setattr("builtins.input", lambda _: str(normal.day))
    assert cli(ALL) == 0
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("already sent"))
    assert cli(ALL) == 0
    assert count(db) == 2
    assert [str(c.url) for c in cli.calls] == [
        LINE_PUSH_ENDPOINT,
        LINE_BROADCAST_ENDPOINT,
    ]
    assert json.loads(cli.calls[0].content) == {"to": USER, "messages": [card]}
    assert json.loads(cli.calls[1].content) == {"messages": [card]}
    assert len({c.headers["x-line-retry-key"] for c in cli.calls}) == 2
    output = capsys.readouterr().out
    assert "PUSH SUCCESS" in output and "PUSH SKIPPED_ALREADY_SENT" in output
    monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN")
    clock.now += timedelta(hours=4)
    assert cli("check --to broadcast") == 0 and len(cli.calls) == 2


@pytest.mark.parametrize(
    "cmd", ["send", "check", "test --to broadcast", "send --to all", "send --t self"]
)
def test_no_default_audience(cli, cmd):
    with pytest.raises(SystemExit) as err:
        cli(cmd)
    assert err.value.code == 2 and not cli.calls


@pytest.mark.parametrize(
    "key,value",
    [
        ("GITHUB_ACTIONS", "true"),
        ("REPORT_DRY_RUN", "true"),
        ("REPORT_DRY_RUN", "typo"),
        ("LINE_TARGET_ID", ""),
        ("LINE_TARGET_ID", "C" + "0" * 32),
        ("LINE_CHANNEL_ACCESS_TOKEN", ""),
        ("DATABASE_URL", ""),
    ],
)
def test_invalid_or_unsafe_config_stops_before_network(
    db, clock, cli, monkeypatch, key, value
):
    freeze(db, clock)
    monkeypatch.setenv(key, value)
    for cmd in (SELF, ALL, "test"):
        assert cli(cmd) == 1
    assert not cli.calls and count(db) == 0


def test_replay_on_holiday_skips_future_and_nonshadow_and_does_not_unlock_broadcast(
    db, cli, clock
):
    freeze(db, Clock("08:01:00", "2026-12-30"))
    card = freeze(db, Clock("08:01:00", "2026-12-31"))
    freeze(db, Clock("08:01:00", "2027-01-01"), scope="private")
    freeze(db, clock)
    clock.now = Clock("12:00:00", "2027-01-01")()
    assert cli("test") == cli("test") == 0
    for call in cli.calls:
        assert str(call.url) == LINE_PUSH_ENDPOINT
        payload = json.loads(call.content)
        assert payload["to"] == USER
        message = payload["messages"][0]
        for field in (
            message["altText"],
            message["contents"]["body"]["contents"][0]["text"],
        ):
            assert field.startswith("【測試】2026-12-31")
    assert count(db) == 0
    slot = job.read_slot(
        db, Clock("08:01:00", "2026-12-31")().date(), hash_target_id(runner.SCOPE)
    )
    assert json.loads(slot["message"]) == card
    clock.now = Clock("08:02:00", DAY)()
    assert cli("test") == 0 and cli(ALL) == 1 and len(cli.calls) == 3


@pytest.mark.parametrize("hms", ["07:59:59", "09:00:00", "19:30:00"])
def test_outside_hours(db, clock, cli, hms):
    freeze(db, clock)
    clock.now = Clock(hms, DAY)()
    assert cli(SELF) == 1 and not cli.calls


@pytest.mark.parametrize("hms", ["08:00:00", "08:30:00", "08:59:59"])
def test_existing_frozen_card_valid_after_freeze_deadline(db, clock, cli, hms):
    freeze(db, Clock("08:00:00", DAY))
    clock.now = Clock(hms, DAY)()
    assert cli(SELF) == 0 and len(cli.calls) == 1


@pytest.mark.parametrize("hms", ["07:59:59", "08:30:00", "08:29:59"])
def test_invalid_or_future_freeze_time(db, clock, cli, hms):
    freeze(db, Clock(hms, DAY))
    assert cli(SELF) == 1 and not cli.calls


def test_wrong_date_or_scope_never_used_for_send(db, clock, cli):
    assert cli("test") == 1
    freeze(db, Clock("08:00:00", "2026-12-31"))
    freeze(db, clock, scope="other")
    assert cli(SELF) == 1 and cli(ALL) == 1 and not cli.calls


def test_holiday_and_extra_closure(db, clock, cli, monkeypatch):
    freeze(db, clock)
    monkeypatch.setenv("PREMARKET_TW_CLOSED", DAY)
    assert cli(SELF) == 1
    clock.now = Clock("08:12:00", "2027-01-01")()
    freeze(db, clock)
    assert cli(SELF) == 1 and not cli.calls


@pytest.mark.parametrize("state", ["WAIT", "EXPIRED", "ALERT_ONLY"])
def test_unusable_observation(db, clock, cli, state):
    freeze(db, clock, state=state)
    assert cli(SELF) == 1 and not cli.calls


def test_mismatched_observation_and_unsupported_template(db, clock, cli):
    freeze(db, clock, template="unknown-v1")
    assert cli(SELF) == 1
    with db.begin() as conn:
        conn.execute(job.outbox.update().values(template="unknown-v1"))
    assert cli(SELF) == 1 and not cli.calls


def test_preview_must_match_current_user_and_exact_content(db, clock, cli, monkeypatch):
    card = freeze(db, clock)
    assert cli(SELF) == 0
    monkeypatch.setenv("LINE_TARGET_ID", "U" + "b" * 32)
    assert cli(ALL) == 1
    monkeypatch.setenv("LINE_TARGET_ID", USER)
    with db.begin() as conn:
        conn.execute(
            job.outbox.update().values(
                message=job.compact(card | {"altText": "changed"})
            )
        )
    assert cli(ALL) == 1 and cli(SELF) == 1 and cli("check --to self") == 1
    assert len(cli.calls) == 1


def test_degraded_needs_explicit_review(db, clock, cli, monkeypatch):
    freeze(db, clock, state="DEGRADED")
    assert cli(SELF) == 0
    for answer in ("", DAY, "2027-01-03 DEGRADED"):
        monkeypatch.setattr("builtins.input", lambda _, reply=answer: reply)
        assert cli(ALL) == 1 and len(cli.calls) == 1
    monkeypatch.setattr("builtins.input", lambda _: DAY + " DEGRADED")
    assert cli(ALL) == 0 and len(cli.calls) == 2


def test_cutoff_during_confirmation(db, clock, cli, monkeypatch):
    freeze(db, clock)
    assert cli(SELF) == 0

    def late(_):
        clock.now += timedelta(hours=1)
        return DAY

    monkeypatch.setattr("builtins.input", late)
    assert cli(ALL) == 1 and len(cli.calls) == 1 and count(db) == 1


def test_no_retry_after_cutoff(db, clock, cli, monkeypatch):
    freeze(db, clock)
    cli.codes = [503, 200]
    monkeypatch.setattr(LineMessagingClient, "_sleep", lambda *_: clock.sleep(3600))
    assert cli(SELF) == 1 and len(cli.calls) == 1
    assert cli("check --to self") == 1


def test_retry_key_reused_and_response_body_private(db, clock, cli, capsys):
    freeze(db, clock)
    cli.codes = [429, 503, 409]
    assert cli(SELF) == 1
    with db.connect() as conn:
        assert conn.scalar(select(MessageDelivery.error_message)) == "LINE HTTP 429"
    assert cli(ALL) == 1 and cli(SELF) == 0
    assert len(cli.calls) == 3
    assert len({c.headers["x-line-retry-key"] for c in cli.calls}) == 1
    output = capsys.readouterr().out
    assert "SUCCESS_ALREADY_ACCEPTED" in output
    assert TOKEN not in output and USER not in output


@pytest.mark.parametrize("body", [None, "[]", '{"message": 1}', '{"details": 1}'])
def test_rejected_card_names_the_field_but_no_credentials(db, clock, cli, capsys, body):
    freeze(db, clock)
    cli.codes = [400, 400]
    cli.body = body
    assert cli("test") == 1
    assert "PUSH_FAILED LINE HTTP 400\n" in capsys.readouterr().out
    cli.body = json.dumps(
        {
            "message": f"invalid {TOKEN} {USER}",
            "details": [{"property": "messages[0].contents", "message": "bad 值"}],
        }
    )
    assert cli(SELF) == 1
    output = capsys.readouterr().out
    assert "LINE HTTP 400 invalid *** *** | messages[0].contents: bad ?" in output
    assert TOKEN not in output and USER not in output


def test_unverified_409_does_not_count_as_success(db, clock, cli):
    freeze(db, clock)
    cli.codes = [409]
    cli.has_id = False
    assert cli(SELF) == 1 and cli("check --to self") == 1 and cli(ALL) == 1
    assert len(cli.calls) == 1


def test_database_errors_are_redacted(cli, monkeypatch, capsys):
    monkeypatch.setenv(
        "DATABASE_URL", "invaliddriver://user:secret-value@localhost/mydb"
    )
    assert cli(SELF) == 1
    assert "secret-value" not in capsys.readouterr().out


def test_workflow_stays_collection_only():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    for forbidden in (
        "app.premarket.push",
        "PREMARKET_PUSH",
        "LINE_CHANNEL_ACCESS_TOKEN",
        "LINE_TARGET_ID",
        "--self-test",
    ):
        assert forbidden not in workflow
    assert "LINE_DELIVERY_MODE: 'off'" in workflow
    assert "REPORT_DRY_RUN: 'true'" in workflow


def test_cross_year_ready_snapshot_from_december_is_used_for_january(db, clock, cli):
    """Fake the remote endpoints, including the night session dated January 4."""
    prior = Clock("19:37:00", "2026-12-31")()
    cash = sample()
    cash["tw"]["day"] = cash["base"]["date"] = str(prior.date())
    job.record(db, prior.date(), "cash", "STORED", cash, prior)

    def holiday_feed(request):
        params = request.url.params
        if "data_id" in params:
            assert params["end_date"] == "2026-12-31"
            assert params["start_date"] == "2026-12-30"
            symbol = params["data_id"]
            data = [
                {"stock_id": symbol, "date": "2026-12-30", "Close": "20"},
                {"stock_id": symbol, "date": "2026-12-31", "Close": "19"},
            ]
            return httpx.Response(200, json={"status": 200, "data": data})
        assert params["queryDate"] == "2027/01/04"
        return httpx.Response(
            200, text=web_page(shown="2027/01/04", start="2026/12/31")
        )

    with httpx.Client(transport=httpx.MockTransport(holiday_feed)) as client:
        reader = Reader(client, sleep=lambda _: None)
        assert job.execute(db, reader, "am", now_fn=clock) == "READY"
        assert job.execute(db, reader, "am", now_fn=clock) == "SKIPPED_ALREADY_FROZEN"
    assert cli(SELF) == 0
    slot = job.read_slot(db, clock().date(), hash_target_id(runner.SCOPE))
    assert json.loads(cli.calls[0].content)["messages"] == [json.loads(slot["message"])]
    assert "01/04 08:02" in slot["message"]
    assert "沿用 12/31" in slot["message"] and "12/31 收盤" in slot["message"]


def test_v2_card_remains_sendable_after_upgrade(db, clock, cli):
    freeze(db, clock, template="am-card-v2")
    with db.begin() as conn:
        conn.execute(job.outbox.update().values(template="am-card-v2"))
    assert cli(SELF) == 0 and len(cli.calls) == 1


def test_cancel_broadcast_at_end_of_input(db, clock, cli, monkeypatch):
    freeze(db, clock)
    assert cli(SELF) == 0

    def closed(_):
        raise EOFError()

    monkeypatch.setattr("builtins.input", closed)
    assert cli(ALL) == 1 and len(cli.calls) == 1 and count(db) == 1
