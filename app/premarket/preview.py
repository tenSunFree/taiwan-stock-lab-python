"""Offline only. Three synthetic cards and replay of a normalized JSON case."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .engine import Frame, score
from .flex import create


def examples():
    common = {
        "tw": {
            "day": "2026-12-17",
            "taiex": "-1.35",
            "tpex": "-1.68",
            "vix": {"value": "25.30", "pct": "12.44"},
            "breadth": {"up": 382, "down": 1420},
            "limits": {"up": 18, "down": 35},
        },
        "us": {
            "day": "2026-12-17",
            "vix": {"value": "26", "pct": "40.54"},
            "ixic": "-1.82",
            "sox": "-2.35",
            "tsm": "-2.65",
        },
        "as_of": "2026-12-18T08:00:00+08:00",
        "night": {
            "trade_day": "2026-12-18",
            "status": "final",
            "contract": "202701",
            "last": "29637",
            "base": "30000",
            "observed": "2026-12-18T05:00:00+08:00",
        },
    }
    good = Frame.model_validate(common)
    missing = Frame.model_validate(
        {
            **common,
            "us": {**common["us"], "vix": None},
            "as_of": "2026-12-18T08:25:00+08:00",
        }
    )
    holiday = Frame.model_validate(
        {
            "tw": {**common["tw"], "day": "2026-11-26"},
            "us": {
                "day": "2026-11-25",
                "vix": {"value": "18.50", "pct": "-2.10"},
                "ixic": "0.40",
                "sox": "0.60",
                "tsm": "0.35",
            },
            "night": {
                **common["night"],
                "trade_day": "2026-11-27",
                "contract": "202612",
                "observed": "2026-11-27T05:00:00+08:00",
            },
            "as_of": "2026-11-27T08:00:00+08:00",
            "us_holiday": "2026-11-26",
        }
    )
    return {"normal": good, "missing": missing, "holiday": holiday}


def render(folder, key, f, tag):
    folder.mkdir(parents=True, exist_ok=True)
    msg = create(f, tag)
    r = score(f)
    for name, data in (
        ("input", f.model_dump(mode="json")),
        ("message", msg),
        ("score", {"label": r.label, **r.model_dump(mode="json")}),
        ("bubble", msg["contents"]),
    ):
        (folder / f"{key}.{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(key, r.label, str(r.total) + "/6", f"TW={r.tw} US={r.us} TX={r.tx}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", default="out/premarket/preview", type=Path)
    p.add_argument("--input", type=Path)
    a = p.parse_args()
    if a.input:
        render(
            a.out, "replay", Frame.model_validate_json(a.input.read_bytes()), "離線試算"
        )
    else:
        for key, f in examples().items():
            render(a.out, key, f, "模擬行情")


if __name__ == "__main__":
    main()
