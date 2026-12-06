"""Ad-refresh breakdown from GAM: impressions and revenue per value of the refresh key-value.

Live mode reports by the key as a custom dimension (``GamLiveConnector.key_value_report``).
Demo mode splits the demo network's own totals across refresh levels with fixed shares, so the
tool works with no credentials. Either way the rows go to the shared refresh analysis in
``openads_core.reports.refresh`` and come back as CSV that ``refresh_impact`` accepts.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date
from typing import Any

from openads_core.model import Dimension, ReportQuery
from openads_core.reports import refresh as R

# Canonical row field → GAM metric.
FIELDS: dict[str, str] = {
    "requests": "AD_REQUESTS",
    "impressions": "IMPRESSIONS",
    "revenue": "REVENUE",
    "measurable": "ACTIVE_VIEW_MEASURABLE_IMPRESSIONS",
    "viewable": "ACTIVE_VIEW_VIEWABLE_IMPRESSIONS",
    "clicks": "CLICKS",
}
CSV_HEADERS: dict[str, str] = {
    "refresh": "refresh_count",
    "page_views": "page_views",
    "requests": "ad_requests",
    "impressions": "impressions",
    "revenue": "revenue",
    "measurable": "measurable_impressions",
    "viewable": "viewable_impressions",
    "clicks": "clicks",
}
# Demo: share of impressions, eCPM vs the unit's average, viewable share and CTR per refresh
# level (a 30-second refresh where levels 2 and 3+ earn little and are mostly not viewable).
DEMO_LEVELS: list[tuple[str, float, float, float, float]] = [
    ("0", 0.61, 1.30, 0.68, 0.0012),
    ("1", 0.21, 0.65, 0.50, 0.0008),
    ("2", 0.10, 0.40, 0.32, 0.0005),
    ("3+", 0.08, 0.22, 0.20, 0.0003),
]
DEMO_MEASURABLE = 0.95
_LEVEL = re.compile(r"\d+\+?")


def demo_rows(c: Any, start: date, end: date, unit_ids: list[str]) -> list[dict[str, Any]]:
    """A deterministic synthetic breakdown that adds up to the demo network's own totals."""
    flt = {Dimension.AD_UNIT: unit_ids} if unit_ids else {}
    rep = c.report(ReportQuery(start_date=start, end_date=end, dimensions=[], filters=flt))
    imps = sum(r.impressions for r in rep.rows)
    reqs = sum(r.requests for r in rep.rows)
    rev = sum(r.revenue.amount for r in rep.rows)
    weight = sum(share * ecpm for _, share, ecpm, _, _ in DEMO_LEVELS)
    out = []
    for level, share, ecpm, view, ctr in DEMO_LEVELS:
        n = imps * share
        out.append(
            {
                "value": level,
                "AD_REQUESTS": round(reqs * share),
                "IMPRESSIONS": round(n),
                "REVENUE": round(rev * share * ecpm / weight, 2),
                "ACTIVE_VIEW_MEASURABLE_IMPRESSIONS": round(n * DEMO_MEASURABLE),
                "ACTIVE_VIEW_VIEWABLE_IMPRESSIONS": round(n * DEMO_MEASURABLE * view),
                "CLICKS": round(n * ctr),
            }
        )
    return out


def split(raw: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """GAM rows → (refresh-level rows, rows whose value is not a refresh count).

    A refresh count is a number, optionally with a plus sign (0, 1, 2, 3+). Anything else,
    such as requests that carried no value for the key, is kept apart and not analysed.
    """
    levels: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    for r in raw:
        value = str(r.get("value", "")).strip()
        row: dict[str, Any] = {"refresh": value}
        for field, metric in FIELDS.items():
            if r.get(metric) is not None:
                row[field] = float(r[metric])
        (levels if _LEVEL.fullmatch(value) else other).append(row)
    levels.sort(key=lambda x: R._level_key(x["refresh"]))
    return levels, other


def to_csv(rows: list[dict[str, Any]]) -> str:
    """CSV in the column names ``refresh_impact`` reads."""
    cols = [k for k in CSV_HEADERS if any(k in r for r in rows)]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow([CSV_HEADERS[k] for k in cols])
    for r in rows:
        w.writerow(
            [
                r.get(k, 0) if k in ("refresh", "revenue") else round(float(r.get(k, 0)))
                for k in cols
            ]
        )
    return buf.getvalue()


def breakdown(
    raw: list[dict[str, Any]], page_views: float | None = None, label: str = "ad refresh"
) -> dict[str, Any]:
    """Judge a refresh breakdown with the shared analysis; ``page_views`` come from analytics."""
    levels, other = split(raw)
    if not levels:
        seen = sorted({str(r["refresh"]) or "(empty)" for r in other})[:8]
        raise ValueError(
            "no refresh counts in the report: the key's values should be numbers (0, 1, 2, …)"
            + (f"; found {seen}" if seen else "; GAM returned no rows for these dates")
        )
    rows = [dict(r) for r in levels]
    if page_views:
        rows[0]["page_views"] = float(page_views)  # one page view is counted once, at level 0
    table = R.TestTable(
        rows=rows, has_page_views=bool(page_views), has_refresh=True, has_group=False
    )
    out = R.analyse(table, label)
    return {"analysis": out, "rows": rows, "other": other, "csv": to_csv(rows)}
