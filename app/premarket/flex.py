"""Self-contained LINE Flex bubble. The local entry points only render previews."""

from __future__ import annotations

import json

from .engine import NAMES, TW, Frame, score

INK = "#131F40"
MUTED = "#4D5C72"
PALETTE = {
    0: ("#155A96", "#E6F2FF"),
    1: ("#805400", "#FFF3C1"),
    2: ("#A44602", "#FFEAD3"),
    3: ("#672382", "#F1E4FB"),
    None: ("#485368", "#EBEFF4"),
}


def text(s, *, size="sm", color=INK, bold=False, align="start", flex=0):
    return {
        "type": "text",
        "text": str(s),
        "size": size,
        "color": color,
        "weight": "bold" if bold else "regular",
        "wrap": True,
        "flex": flex,
        "align": align,
    }


def box(nodes, layout="vertical", **kw):
    return dict(type="box", layout=layout, contents=nodes, **kw)


def row(k, v, *, color=INK, head=False):
    return box(
        [
            text(k, bold=head, size="md" if head else "sm", flex=6),
            text(v, color=color, bold=True, flex=4, align="end"),
        ],
        "horizontal",
        spacing="sm",
        alignItems="center",
    )


def pct(v):
    return "—" if v is None else f"{v:+.2f}%"


def quote(label, v):
    return row(
        label, pct(v), color=MUTED if not v else "#BA2430" if v > 0 else "#15733F"
    )


def vix_row(k, v):
    val = "—" if not v or v.value is None else f"{v.value:.2f}"
    return quote(f"{k} VIX   {val}", v.pct if v else None)


def note(f, r):
    if r.level is None:
        return (
            "資料不足，已知風險至少偏高"
            if r.total.lo >= 4
            else "多項資料不足，暫不判定等級"
        )
    if r.gaps:
        return f"{NAMES[r.gaps[0]]}資料不全，已確認至少 {r.total.lo} 分"
    if f.night.status == "closed":
        return f"夜盤正常休市，已確認至少 {r.total.lo} 分"
    reasons = []
    if f.us.vix and f.us.vix.pct is not None and f.us.vix.pct >= 15:
        reasons.append("美國 VIX 明顯上升")
    elif "美國 VIX 達門檻" in r.reasons:
        reasons.append("美國 VIX 偏高")
    if "下跌家數占比高" in r.reasons:
        reasons.append("台股下跌家數偏多")
    elif "台股指數走弱" in r.reasons:
        reasons.append("台股指數走弱")
    elif "跌停多於漲停" in r.reasons:
        reasons.append("跌停多於漲停")
    elif "台灣 VIX 達門檻" in r.reasons:
        reasons.append("台灣 VIX 偏高")
    if "美股科技組走弱" in r.reasons:
        reasons.append("美股科技組走弱")
    if "台指期夜盤走弱" in r.reasons:
        reasons.append("夜盤跌幅達 1%")
    if not reasons:
        return "主要指標均未達計分門檻"
    return "，".join(reasons[:3]) + "。"


def create(f: Frame, tag="模擬行情"):
    t = f.as_of.astimezone(TW)
    tw, u, n = f.tw, f.us, f.night
    r = score(f)
    fg, bg = PALETTE[r.level]
    bars = []
    for i in range(6):
        color = fg if i < r.total.lo else "#FFFFFF" if i < r.total.hi else "#C8D0D9"
        border = (
            {"borderWidth": "2px", "borderColor": fg}
            if r.total.lo <= i < r.total.hi
            else {}
        )
        bars.append(
            box(
                [],
                backgroundColor=color,
                height="10px",
                cornerRadius="3px",
                flex=1,
                **border,
            )
        )
    title = "台股盤前風險"
    points = f"{r.total} / 6 分" if r.level is not None else f"至少 {r.total.lo} 分"
    scorebox = box(
        [
            row(r.label, points, head=True, color=fg),
            box(bars, "horizontal", spacing="xs"),
            text(note(f, r), bold=True),
            text(
                f"台股 {r.tw} 分　美股 {r.us} 分　夜盤 {r.tx} 分",
                bold=True,
                align="center",
                color=fg,
                size="xs",
            ),
        ],
        spacing="sm",
        paddingAll="11px",
        backgroundColor=bg,
        cornerRadius="10px",
    )
    alert = []
    if r.gaps:
        alert.append("、".join(NAMES[g] for g in r.gaps) + "資料不全")
    if f.us_holiday:
        alert.append(f"{f.us_holiday:%m/%d} 美股休市")
    if n.status == "closed":
        alert.append("夜盤休市")
    heading = row(
        "美股休市" if f.us_holiday else "美股收盤",
        f"沿用 {u.day:%m/%d}" if f.us_holiday else f"{u.day:%m/%d} 美東",
        head=True,
    )
    items = [row(title, f"{t:%m/%d %H:%M}", head=True), scorebox, heading]
    sep = {"type": "separator", "color": "#DCE2EC"}

    def vix_line(k, v):
        return (
            row(k + " VIX", "資料缺失", color="#A34705") if v is None else vix_row(k, v)
        )

    items.extend(
        [
            sep,
            vix_line("美國", u.vix),
            quote("那斯達克綜合", u.ixic),
            quote("費城半導體", u.sox),
            quote("台積電 ADR", u.tsm),
        ]
    )
    label = (
        f"TX {n.contract}｜{n.observed.astimezone(TW):%m/%d %H:%M} 收盤"
        if n.observed
        else ("正常休市" if n.status == "closed" else "無有效收盤資料")
    )
    items.append(
        box(
            [quote("台指期夜盤", n.pct), text(label, size="xs", color=MUTED)],
            paddingAll="9px",
            backgroundColor="#E5EEFC",
            cornerRadius="8px",
        )
    )
    items.extend(
        [
            row("台股前一交易日", f"{tw.day:%m/%d} 收盤", head=True),
            sep,
            quote("加權指數", tw.taiex),
            quote("櫃買指數", tw.tpex),
            vix_line("台灣", tw.vix),
        ]
    )
    p = tw.breadth
    if p and p.up + p.down:
        items.append(
            box(
                [
                    text(f"上漲 {p.up:,} 家", flex=1, bold=True, color="#BA2430"),
                    text(
                        f"下跌 {p.down:,} 家",
                        flex=1,
                        bold=True,
                        align="end",
                        color="#15733F",
                    ),
                ],
                "horizontal",
            )
        )
        items.append(
            box(
                [
                    box([], flex=x, height="7px", backgroundColor=c)
                    for x, c in ((p.up, "#BA2430"), (p.down, "#15733F"))
                    if x
                ],
                "horizontal",
                cornerRadius="4px",
            )
        )
        items.append(
            text(
                f"下跌占漲跌家數 {p.down * 100 / (p.up + p.down):.1f}%",
                color=MUTED,
                size="xs",
            )
        )
    else:
        items.append(text("漲跌家數不足", color=MUTED))
    if tw.limits:
        items.append(row(f"漲停 {tw.limits.up} 家", f"跌停 {tw.limits.down} 家"))
    else:
        items.append(text("漲跌停家數不足", color=MUTED))
    items.append(sep)
    if alert:
        items.append(
            text(
                "・".join(alert),
                size="xs",
                bold=True,
                color="#A34705" if r.gaps else "#155A96",
            )
        )
    items.extend(
        [
            text(tag, size="xs", color=MUTED),
            text("規則式判斷・非投資建議", size="xs", color=MUTED, align="end"),
        ]
    )
    bubble = {
        "type": "bubble",
        "size": "mega",
        "body": box(items, spacing="sm", paddingAll="14px"),
    }
    alt = f"{title}｜{r.label}｜{points}｜{tag}"
    if (
        len(json.dumps(bubble, ensure_ascii=False, separators=(",", ":")).encode())
        > 30000
        or len(alt.encode("utf-16-le")) // 2 > 400
    ):
        raise ValueError("LINE size")
    return {"type": "flex", "altText": alt, "contents": bubble}
