"""GAM report vocabulary: unified dimensions ↔ GAM REST v1 dimension and metric names.

Names are from the Ad Manager API (v1) ``networks.reports`` reference (see research-notes.md).
"""

from __future__ import annotations

from typing import Any

from openads_core.model import Dimension, MetricRow

# Unified dimension → GAM dimension shown in rows (names, so answers read well).
DIM_TO_GAM: dict[Dimension, str] = {
    Dimension.DATE: "DATE",
    Dimension.HOUR: "HOUR",
    Dimension.SITE: "SITE",
    Dimension.AD_UNIT: "AD_UNIT_NAME",
    Dimension.DEMAND: "LINE_ITEM_NAME",
    Dimension.ORDER: "ORDER_NAME",
    Dimension.ADVERTISER: "ADVERTISER_NAME",
    Dimension.COUNTRY: "COUNTRY_CODE",
    Dimension.DEVICE: "DEVICE_CATEGORY_NAME",
    Dimension.DEMAND_CHANNEL: "DEMAND_CHANNEL_NAME",
    Dimension.AD_SIZE: "RENDERED_CREATIVE_SIZE",
    Dimension.DEMAND_PARTNER: "YIELD_GROUP_BUYER_NAME",
}
# Filters on entity dimensions use the ID twin when every value is numeric.
ID_TWIN: dict[str, str] = {
    "AD_UNIT_NAME": "AD_UNIT_ID",
    "LINE_ITEM_NAME": "LINE_ITEM_ID",
    "ORDER_NAME": "ORDER_ID",
    "ADVERTISER_NAME": "ADVERTISER_ID",
}

# Metrics OpenAds asks for on every unified report.
SUPPLY_METRICS = [
    "AD_REQUESTS",
    "IMPRESSIONS",
    "REVENUE",
    "CLICKS",
    "ACTIVE_VIEW_MEASURABLE_IMPRESSIONS",
    "ACTIVE_VIEW_VIEWABLE_IMPRESSIONS",
]
# Ad requests cannot be split by line item, order or advertiser in GAM: those rows count no
# requests, so fill rate is not available at demand level (noted on the report).
DEMAND_METRICS = [m for m in SUPPLY_METRICS if m != "AD_REQUESTS"]
# Open Bidding / mediation partners report their own callouts and bids.
PARTNER_METRICS = [*DEMAND_METRICS, "YIELD_GROUP_CALLOUTS", "YIELD_GROUP_BIDS"]
MONEY_METRICS = frozenset({"REVENUE", "AVERAGE_ECPM", "YIELD_GROUP_ESTIMATED_REVENUE"})

UNSUPPORTED = {
    Dimension.FORMAT: "GAM has no display/video/CTV dimension; filter by ad unit instead.",
    Dimension.VAST_ERROR_CODE: "GAM reports VAST errors as metrics (VIDEO_ERROR_<code>_COUNT); "
    "use gam_report with those metric names.",
    Dimension.PLATFORM: "every row is GAM",
}

# GAM-native name → (unified dimension or measure) for the demo translation in gam_report.
GAM_DIM_TO_UNIFIED: dict[str, Dimension] = {v: k for k, v in DIM_TO_GAM.items()} | {
    "AD_UNIT_ID": Dimension.AD_UNIT,
    "LINE_ITEM_ID": Dimension.DEMAND,
    "ORDER_ID": Dimension.ORDER,
    "ADVERTISER_ID": Dimension.ADVERTISER,
    "COUNTRY_NAME": Dimension.COUNTRY,
    "YIELD_GROUP_NAME": Dimension.DEMAND_PARTNER,
    "BIDDER_NAME": Dimension.DEMAND_PARTNER,
    "BUYER_NETWORK_NAME": Dimension.DEMAND_PARTNER,
}


def _ratio(n: float, d: float) -> float | None:
    return n / d if d else None


def gam_metric(row: MetricRow, name: str) -> float | None:
    """A GAM metric computed from a unified row (demo mode). ``None`` if not derivable."""
    simple: dict[str, float] = {
        "AD_REQUESTS": row.requests,
        "IMPRESSIONS": row.impressions,
        "AD_SERVER_IMPRESSIONS": row.impressions,
        "REVENUE": row.revenue.amount,
        "CLICKS": row.clicks,
        "ACTIVE_VIEW_MEASURABLE_IMPRESSIONS": row.measurable_impressions,
        "ACTIVE_VIEW_VIEWABLE_IMPRESSIONS": row.viewable_impressions,
        "YIELD_GROUP_BIDS": row.bids,
        "BIDS": row.bids,
        "YIELD_GROUP_CALLOUTS": row.requests,
        "VIDEO_VIEWERSHIP_TOTAL_ERROR_COUNT": row.errors,
        "UNFILLED_IMPRESSIONS": max(row.requests - row.impressions, 0.0),
        "RESPONSES_SERVED": row.impressions,
    }
    if name in simple:
        return float(simple[name])
    derived: dict[str, float | None] = {
        "AVERAGE_ECPM": _ratio(row.revenue.amount * 1000, row.impressions),
        "FILL_RATE": _ratio(row.impressions, row.requests),
        "CTR": _ratio(row.clicks, row.impressions),
        "ACTIVE_VIEW_PERCENT_VIEWABLE_IMPRESSIONS": _ratio(
            row.viewable_impressions, row.measurable_impressions
        ),
    }
    return derived.get(name)


def report_value(v: dict[str, Any], metric: str | None = None) -> Any:
    """Decode a GAM ``ReportValue`` (one of intValue / doubleValue / stringValue / …)."""
    if "intValue" in v:
        n = int(v["intValue"])
        # MONEY normally arrives as doubleValue in currency units; if an int arrives for a
        # money metric we read it as micros (verified by the opt-in live test).
        return n / 1_000_000 if metric in MONEY_METRICS else n
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "stringValue" in v:
        return str(v["stringValue"])
    if "boolValue" in v:
        return bool(v["boolValue"])
    for key in ("stringListValue", "intListValue", "doubleListValue"):
        if key in v:
            return list(v[key].get("values", []))
    return None
