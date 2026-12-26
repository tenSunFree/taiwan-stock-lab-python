"""V2.2 shadow rules. Units are percent points, not decimal returns."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .calendar import TW, tx_end

D = Decimal


RULE = "am-v2.2"
LABELS = ("低風險", "中度風險", "偏高風險", "高風險")
NAMES = {
    "us_vix": "美國 VIX",
    "tw_vix": "台灣 VIX",
    "sox": "費半",
    "ixic": "那斯達克",
    "tsm": "台積電 ADR",
    "taiex": "加權",
    "tpex": "櫃買",
    "breadth": "漲跌家數",
    "limits": "漲跌停",
    "tx": "台指期夜盤",
}


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Vix(Model):
    value: Decimal | None = Field(default=None, gt=0)
    pct: Decimal | None = Field(default=None, gt=-100)


class Pair(Model):
    up: int = Field(ge=0, strict=True)
    down: int = Field(ge=0, strict=True)


class Taiwan(Model):
    day: date
    taiex: Decimal | None = Field(gt=-100)
    tpex: Decimal | None = Field(gt=-100)
    vix: Vix | None
    breadth: Pair | None
    limits: Pair | None

    @model_validator(mode="after")
    def check_counts(self):
        if (
            self.breadth
            and self.limits
            and (
                self.limits.up > self.breadth.up or self.limits.down > self.breadth.down
            )
        ):
            raise ValueError("limit count exceeds advancers/decliners")
        return self


class America(Model):
    day: date
    vix: Vix | None
    ixic: Decimal | None = Field(gt=-100)
    sox: Decimal | None = Field(gt=-100)
    tsm: Decimal | None = Field(gt=-100)


class Night(Model):
    trade_day: date
    status: Literal["final", "closed", "missing"]
    contract: str | None = Field(default=None, pattern=r"^20\d{2}(0[1-9]|1[0-2])$")
    base: Decimal | None = Field(default=None, gt=0)
    last: Decimal | None = Field(default=None, gt=0)
    observed: AwareDatetime | None = None

    @property
    def pct(self):
        if self.last is None:
            return None
        return (self.last - self.base) * 100 / self.base

    @model_validator(mode="after")
    def check_trade(self):
        if self.status == "final":
            if None in (self.contract, self.base, self.last, self.observed):
                raise ValueError("incomplete TX")
        elif self.last is not None or self.observed is not None:
            raise ValueError("no quote allowed for missing/closed")
        return self


class Frame(Model):
    as_of: AwareDatetime
    tw: Taiwan
    us: America
    night: Night
    us_holiday: date | None = None
    rule: str = RULE

    @property
    def day(self):
        return self.as_of.astimezone(TW).date()

    @model_validator(mode="after")
    def dates(self):
        if (
            self.rule != RULE
            or self.us.day >= self.day
            or self.tw.day >= self.day
            or self.night.trade_day != self.day
        ):
            raise ValueError("wrong session")
        if self.us_holiday is not None and not self.us.day < self.us_holiday < self.day:
            raise ValueError("wrong holiday")
        if self.night.observed and (
            self.night.observed > self.as_of
            or self.night.observed != tx_end(self.tw.day)
        ):
            raise ValueError("wrong night close")
        return self


class Band(Model):
    lo: int
    hi: int

    def __add__(self, b):
        return Band(lo=self.lo + b.lo, hi=self.hi + b.hi)

    def __str__(self):
        return str(self.lo) if self.lo == self.hi else f"{self.lo}–{self.hi}"


class Result(Model):
    tw: Band
    us: Band
    tx: Band
    total: Band
    level: int | None
    gaps: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def label(self):
        if self.level is None:
            return "無法判定"
        a, b = rank(self.total.lo), rank(self.total.hi)
        return (
            LABELS[a] if a == b else LABELS[a].removesuffix("風險") + "～" + LABELS[b]
        )


def rank(n):
    return n // 2


def score(f: Frame) -> Result:
    if f.rule != RULE:
        raise ValueError("unsupported rule")
    gaps = []
    reasons = []

    def test(key, val, fn):
        if val is None:
            if key not in gaps:
                gaps.append(key)
            return None
        return fn(val)

    def one(tests, reason):
        if any(t is True for t in tests):
            reasons.append(reason)
            return Band(lo=1, hi=1)
        return Band(lo=0, hi=int(None in tests))

    def vix(key, v, level, pct):
        v = v or Vix()
        return one(
            [
                test(key, v.value, lambda x: x >= level),
                test(key, v.pct, lambda x: x >= pct),
            ],
            NAMES[key] + " 達門檻",
        )

    tw, us, n = f.tw, f.us, f.night
    a = vix("tw_vix", tw.vix, 22, 10)
    b = vix("us_vix", us.vix, 25, 15)
    tech = one(
        [
            test("sox", us.sox, lambda x: x <= -2),
            test("ixic", us.ixic, lambda x: x <= D("-1.5")),
            test("tsm", us.tsm, lambda x: x <= -2),
        ],
        "美股科技組走弱",
    )
    indices = one(
        [
            test("taiex", tw.taiex, lambda x: x <= -1),
            test("tpex", tw.tpex, lambda x: x <= -1),
        ],
        "台股指數走弱",
    )
    p = tw.breadth
    if p and p.up + p.down == 0:
        p = None
    breadth = one(
        [test("breadth", p, lambda x: 10 * x.down >= 7 * (x.up + x.down))],
        "下跌家數占比高",
    )
    limits = one([test("limits", tw.limits, lambda x: x.down > x.up)], "跌停多於漲停")
    raw = indices + breadth + limits
    market = Band(lo=min(2, raw.lo), hi=min(2, raw.hi))
    tx = (
        Band(lo=0, hi=1)
        if n.status == "closed"
        else one([test("tx", n.pct, lambda x: x <= -1)], "台指期夜盤走弱")
    )
    tw_band, us_band = market + a, tech + b
    total = tw_band + us_band + tx
    level = (
        (rank(total.lo) if total.lo == 5 else rank(total.hi))
        if rank(total.hi) - rank(total.lo) <= 1 and len(gaps) < 2
        else None
    )
    return Result(
        tw=tw_band,
        us=us_band,
        tx=tx,
        total=total,
        level=level,
        gaps=tuple(gaps),
        reasons=tuple(reasons),
    )
