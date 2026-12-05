"""Sample files for the demo: an IO with planted mismatches and a DSP report with planted gaps.

Both are generated from the same ``DemoWorld`` so they line up with demo-mode reports.
Planted items are listed in ``IO_MISMATCHES`` and ``DSP_DISCREPANCIES`` for tests.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from openads_core.connectors.demo.world import DemoWorld, _noise

# What the IO says vs what is trafficked in the demo GAM network.
IO_MISMATCHES = {
    "li-5001": ["end_date", "cpm", "frequency_cap"],
    "li-5002": ["geo", "sizes"],
}

DSP_DISCREPANCIES = {
    # line item: (cause, device or None, DSP / ad server ratio)
    "li-5301": (
        "counting method: DSP counts rendered (viewable-eligible) mobile impressions",
        "mobile",
        0.78,
    ),
    "li-5002": ("time zone: DSP reports in UTC, ad server in America/New_York", None, 1.0),
}


def io_csv(world: DemoWorld) -> str:
    """The insertion order for 'Tailspin Toys – Q4 Holiday' as a buyer would send it."""
    d = world.day
    rows = [
        {
            "line_name": "Tailspin Toys – Q4 Holiday – Video",
            "start_date": d(-30).isoformat(),
            "end_date": d(20).isoformat(),  # trafficked: d(15)
            "time_zone": "America/New_York",
            "goal_impressions": "2000000",
            "cpm_usd": "18.00",  # trafficked: 16.00
            "priority": "standard",
            "geo": "US",
            "devices": "desktop;mobile",
            "sizes": "640x480v",
            "frequency_cap": "3 per day",  # trafficked: 1 per day
            "click_url": "https://advertiser.example/landing?utm_source=demo",
        },
        {
            "line_name": "Tailspin Toys – Q4 Holiday – Display",
            "start_date": d(-30).isoformat(),
            "end_date": d(15).isoformat(),
            "time_zone": "America/New_York",
            "goal_impressions": "3000000",
            "cpm_usd": "9.00",
            "priority": "standard",
            "geo": "US;CA;GB",  # trafficked: US;CA
            "devices": "desktop;tablet;mobile",
            "sizes": "300x250;728x90;320x50;300x600",  # trafficked lacks 300x600
            "frequency_cap": "3 per day",
            "click_url": "https://advertiser.example/landing?utm_source=demo",
        },
    ]
    return _to_csv(rows)


def dsp_report_csv(world: DemoWorld, days: int = 30) -> str:
    """A buyer-side daily delivery report for the direct GAM line items (last ``days`` days).

    Dates for the time-zone case are shifted by the 5-hour UTC offset, which moves part of
    each day's delivery into the next day without changing the monthly total much.
    """
    start = world.end_date - timedelta(days=days - 1)
    per: dict[tuple[str, str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    for f in world.demand_facts:
        if f.platform.value != "gam" or f.day < start or not f.demand.startswith("li-5"):
            continue
        k = (f.demand, f.day.isoformat(), f.device)
        per[k][0] += f.impressions
        per[k][1] += f.revenue

    rows: list[dict[str, Any]] = []
    for (li, day, device), (imps, spend) in sorted(per.items()):
        if imps <= 0:
            continue
        ratio = _noise("dsp", li, day, device, spread=0.025)  # normal 0–3 % noise
        planted = DSP_DISCREPANCIES.get(li)
        if planted and planted[1] == device:
            ratio *= planted[2]
        rows.append(
            {
                "date": day,
                "line_item_id": li,
                "device": device,
                "impressions": round(imps * ratio),
                "spend_usd": round(spend * ratio, 2),
            }
        )

    # Time-zone case: move ~21 % (5 of 24 hours) of each day's li-5002 delivery forward a day.
    tz_rows = [r for r in rows if r["line_item_id"] == "li-5002"]
    others = [r for r in rows if r["line_item_id"] != "li-5002"]
    shifted: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    for r in tz_rows:
        day = str(r["date"])
        nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        imps, spend = float(r["impressions"]), float(r["spend_usd"])
        shifted[(day, str(r["device"]))][0] += imps * 0.79
        shifted[(day, str(r["device"]))][1] += spend * 0.79
        if nxt <= world.end_date.isoformat():
            shifted[(nxt, str(r["device"]))][0] += imps * 0.21
            shifted[(nxt, str(r["device"]))][1] += spend * 0.21
    for (day, device), (imps, spend) in shifted.items():
        others.append(
            {
                "date": day,
                "line_item_id": "li-5002",
                "device": device,
                "impressions": round(imps),
                "spend_usd": round(spend, 2),
            }
        )
    others.sort(key=lambda r: (str(r["date"]), str(r["line_item_id"]), str(r["device"])))
    return _to_csv(others)


def _to_csv(rows: Sequence[Mapping[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0]), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def export(world: DemoWorld, directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    out = []
    for name, text in (("sample_io.csv", io_csv(world)), ("dsp_report.csv", dsp_report_csv(world))):
        p = directory / name
        p.write_text(text, encoding="utf-8")
        out.append(p)
    return out
