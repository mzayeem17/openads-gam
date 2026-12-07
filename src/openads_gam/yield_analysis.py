"""Yield and demand analysis for GAM (OpenAds GAM module G4).

Demand channels, demand-partner leaderboard, unfilled impressions, viewability and a review of
Unified Pricing Rules. Every function reads reports through the connector, so demo and live
networks behave the same.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from openads_core.connectors.base import Connector
from openads_core.model import Dimension, EntityType, MetricRow, ReportQuery, sum_rows
from openads_core.tools.base import money, pct_change

# GAM demand channels that bid in the auction (pricing rules apply to these).
PROGRAMMATIC_CHANNELS = (
    "Ad Exchange",
    "Open Bidding",
    "Header bidding",
    "AdSense",
    "Preferred Deals",
    "Private Auction",
    "Programmatic Guaranteed",
)
NON_BIDDING_PARTNERS = ("Direct", "House")

HIGH_TIMEOUT = 0.05
LOW_VIEWABILITY = 0.5  # MRC display standard is 50 % of pixels for 1 s; most buyers want 70 %+
LOW_FLOOR_RATIO = 0.5  # floor below half the clearing eCPM is leaving money on the table


def _report(
    c: Connector,
    start: date,
    end: date,
    dims: list[Dimension],
    filters: dict[Dimension, list[str]] | None = None,
) -> list[MetricRow]:
    return c.report(
        ReportQuery(start_date=start, end_date=end, dimensions=dims, filters=filters or {})
    ).rows


def _r(x: float | None, n: int = 4) -> float | None:
    return None if x is None else round(x, n)


def _share(part: float, whole: float) -> float | None:
    return round(part / whole, 4) if whole else None


# --------------------------------------------------------------------------- channels


def demand_channels(
    c: Connector, start: date, end: date, pstart: date, pend: date
) -> dict[str, Any]:
    cur = {
        r.dimensions["demand_channel"]: r
        for r in _report(c, start, end, [Dimension.DEMAND_CHANNEL])
    }
    prev = {
        r.dimensions["demand_channel"]: r
        for r in _report(c, pstart, pend, [Dimension.DEMAND_CHANNEL])
    }
    rev = sum(r.revenue.amount for r in cur.values())
    imps = sum(r.impressions for r in cur.values())
    prev_rev = sum(r.revenue.amount for r in prev.values())
    rows: list[dict[str, Any]] = []
    for name, r in sorted(cur.items(), key=lambda kv: -kv[1].revenue.amount):
        p = prev.get(name)
        rows.append(
            {
                "demand_channel": name,
                "revenue": money(r.revenue.amount, c.currency),
                "revenue_share": _share(r.revenue.amount, rev),
                "impressions": round(r.impressions),
                "impression_share": _share(r.impressions, imps),
                "ecpm": money(r.ecpm or 0.0, c.currency),
                "revenue_change": _r(pct_change(r.revenue.amount, p.revenue.amount if p else None)),
                "ecpm_change": _r(pct_change(r.ecpm, p.ecpm if p else None)),
                "impression_change": _r(pct_change(r.impressions, p.impressions if p else None)),
                "viewability_rate": _r(r.viewability_rate),
            }
        )
    paid = [x for x in rows if x["revenue"]["amount"] > 0]
    top = paid[0] if paid else None
    movers = [x for x in rows if x["revenue_change"] is not None]
    mover = min(movers, key=lambda x: x["revenue_change"]) if movers else None
    total_change = pct_change(rev, prev_rev)
    parts = []
    if top:
        parts.append(
            f"{top['demand_channel']} earns the most ({top['revenue_share']:.0%} of revenue "
            f"at {top['ecpm']['amount']:.2f} eCPM)"
        )
    if mover and mover["revenue_change"] < -0.05:
        parts.append(
            f"{mover['demand_channel']} fell most ({mover['revenue_change']:+.0%} revenue vs "
            "the previous period)"
        )
    best_ecpm = max(paid, key=lambda x: x["ecpm"]["amount"], default=None)
    if best_ecpm and best_ecpm is not top:
        parts.append(f"{best_ecpm['demand_channel']} clears highest")
    verdict = (
        f"Revenue {rev:,.0f} {c.currency} across {len(rows)} demand channels "
        f"({'n/a' if total_change is None else f'{total_change:+.1%}'} vs previous period)."
        + (" " + "; ".join(parts) + "." if parts else "")
    )
    return {"verdict": verdict, "channels": rows}


# --------------------------------------------------------------------------- partners


def partner_leaderboard(
    c: Connector,
    start: date,
    end: date,
    pstart: date,
    pend: date,
    channel: str | None = None,
    include_direct: bool = False,
) -> dict[str, Any]:
    filters = {Dimension.DEMAND_CHANNEL: [channel]} if channel else None
    dims = [Dimension.DEMAND_PARTNER, Dimension.DEMAND_CHANNEL]
    cur = _report(c, start, end, dims, filters)
    prev = {
        (r.dimensions["demand_partner"], r.dimensions["demand_channel"]): r
        for r in _report(c, pstart, pend, dims, filters)
    }
    rows = [
        r
        for r in cur
        if include_direct or r.dimensions["demand_partner"] not in NON_BIDDING_PARTNERS
    ]
    rev = sum(r.revenue.amount for r in rows)
    win_rates = [
        r.win_rate
        for r in rows
        if r.win_rate
        and r.dimensions["demand_channel"] not in ("Preferred Deals", "Programmatic Guaranteed")
    ]
    median_win = statistics.median(win_rates) if win_rates else None
    board: list[dict[str, Any]] = []
    for r in sorted(rows, key=lambda r: -r.revenue.amount):
        key = (r.dimensions["demand_partner"], r.dimensions["demand_channel"])
        p = prev.get(key)
        change = pct_change(r.revenue.amount, p.revenue.amount if p else None)
        flags = []
        if (r.timeout_rate or 0) > HIGH_TIMEOUT:
            flags.append(f"timeouts {r.timeout_rate:.0%} (above {HIGH_TIMEOUT:.0%})")
        auction = key[1] not in ("Preferred Deals", "Programmatic Guaranteed")
        if auction and median_win and r.win_rate and r.win_rate < median_win * 0.6:
            flags.append(f"win rate {r.win_rate:.0%} vs median {median_win:.0%}")
        if change is not None and change < -0.15:
            flags.append(f"revenue {change:+.0%} vs previous period")
        board.append(
            {
                "rank": len(board) + 1,
                "demand_partner": key[0],
                "demand_channel": key[1],
                "revenue": money(r.revenue.amount, c.currency),
                "revenue_share": _share(r.revenue.amount, rev),
                "impressions": round(r.impressions),
                "ecpm": money(r.ecpm or 0.0, c.currency),
                "bid_rate": _r(r.bid_rate),
                "win_rate": _r(r.win_rate),
                "timeout_rate": _r(r.timeout_rate),
                "revenue_change": _r(change),
                "flags": flags,
            }
        )
    if not board:
        return {"verdict": "No demand partners delivered in this period.", "partners": []}
    best = board[0]
    flagged = [b for b in board if b["flags"]]
    verdict = (
        f"{best['demand_partner']} ({best['demand_channel']}) leads with "
        f"{best['revenue_share']:.0%} of programmatic revenue"
        if not include_direct
        else f"{best['demand_partner']} leads with {best['revenue_share']:.0%} of revenue"
    )
    if flagged:
        verdict += "; needs attention: " + "; ".join(
            f"{b['demand_partner']} on {b['demand_channel']} ({', '.join(b['flags'])})"
            for b in flagged
        )
    return {
        "verdict": verdict + ".",
        "partners": board,
        "notes": [
            "Win rate = wins / bids; header bidding and Open Bidding bids are counted where the "
            "network reports them. AdSense and house lines do not bid.",
        ],
    }


# --------------------------------------------------------------------------- unfilled


UNFILLED_DIMS = {
    "ad_size": Dimension.AD_SIZE,
    "ad_unit": Dimension.AD_UNIT,
    "device": Dimension.DEVICE,
    "country": Dimension.COUNTRY,
}


def unfilled(
    c: Connector, start: date, end: date, by: list[str], fmt: str | None
) -> dict[str, Any]:
    filters = {Dimension.FORMAT: [fmt]} if fmt else None
    total = sum_rows(_report(c, start, end, [], filters))
    network_fill = total.fill_rate or 0.0
    unfilled_total = total.unfilled_impressions or 0.0
    out: dict[str, Any] = {}
    worst: list[tuple[int, str, str, dict[str, Any]]] = []
    for name in by:
        dim = UNFILLED_DIMS[name]
        rows: list[dict[str, Any]] = []
        for r in _report(c, start, end, [dim], filters):
            u = r.unfilled_impressions or 0.0
            # Unfilled beyond what this slice would have at the network's fill rate.
            excess = u - r.requests * (1 - network_fill)
            rows.append(
                {
                    name: r.dimensions[dim.value],
                    "requests": round(r.requests),
                    "unfilled_impressions": round(u),
                    "fill_rate": _r(r.fill_rate),
                    "share_of_unfilled": _share(u, unfilled_total),
                    "excess_unfilled": round(excess),
                }
            )
        rows.sort(key=lambda x: -x["excess_unfilled"])
        out[name] = rows
        if rows and rows[0]["excess_unfilled"] > 0:
            worst.append((rows[0]["excess_unfilled"], name, str(rows[0][name]), rows[0]))
    worst.sort(reverse=True)
    verdict = (
        f"{unfilled_total:,.0f} unfilled impressions ({1 - network_fill:.0%} of "
        f"{total.requests:,.0f} requests)" + (f" in {fmt}" if fmt else "") + "."
    )
    if worst:
        _, name, value, row = worst[0]
        verdict += (
            f" Biggest gap: {name.replace('_', ' ')} {value} fills {row['fill_rate']:.0%} vs "
            f"{network_fill:.0%} overall ({row['excess_unfilled']:,} more unfilled than average)."
        )
    return {
        "verdict": verdict,
        "network_fill_rate": _r(network_fill),
        "breakdowns": out,
        "notes": [
            "excess_unfilled = unfilled impressions above what the slice would have at the "
            "overall fill rate; sorted by it, so the top row is where fill is worst, not just "
            "where traffic is biggest.",
            "Video and display fill very differently; pass format to compare like with like.",
        ],
    }


# --------------------------------------------------------------------------- viewability


def viewability(c: Connector, start: date, end: date, threshold: float) -> dict[str, Any]:
    rows = [r for r in _report(c, start, end, [Dimension.AD_UNIT]) if r.measurable_impressions > 0]
    total = sum_rows(rows) if rows else None
    units: list[dict[str, Any]] = sorted(
        (
            {
                "ad_unit": r.dimensions["ad_unit"],
                "impressions": round(r.impressions),
                "measurability_rate": _r(r.measurability_rate),
                "viewability_rate": _r(r.viewability_rate),
                "ecpm": money(r.ecpm or 0.0, c.currency),
                "below_threshold": (r.viewability_rate or 0) < threshold,
            }
            for r in rows
        ),
        key=lambda x: float(x["viewability_rate"] or 0),
    )
    low = [u for u in units if u["below_threshold"]]
    overall = total.viewability_rate if total else None
    verdict = f"Network viewability {overall:.0%}." if overall is not None else "Nothing measured."
    if low:
        verdict += f" Below {threshold:.0%}: " + ", ".join(
            f"{u['ad_unit']} ({u['viewability_rate']:.0%})" for u in low
        )
        verdict += (
            ". Low-viewability units drag down bids from viewability-optimised buyers; consider "
            "moving the slot, lazy-loading it, or refreshing only when in view."
        )
    return {
        "verdict": verdict,
        "viewability_rate": _r(overall),
        "ad_units": units,
        "notes": [
            "Active View; CTV and in-app video that Active View does not measure are left out."
        ],
    }


# --------------------------------------------------------------------------- pricing rules


def pricing_rules_review(c: Connector, start: date, end: date) -> dict[str, Any]:
    rules = c.entities(EntityType.PRICING_RULE)
    units = {e.id: e for e in c.entities(EntityType.AD_UNIT)}
    unit_fill = {r.dimensions["ad_unit"]: r for r in _report(c, start, end, [Dimension.AD_UNIT])}
    name_of = {uid: u.name for uid, u in units.items()}
    tz = ZoneInfo(c.timezone)
    since = start - timedelta(days=30)
    changes = c.changes(datetime.combine(since, time.min, tz), datetime.combine(end, time.max, tz))

    findings: list[dict[str, Any]] = []
    reviewed = []
    covering: dict[str, list[tuple[str, float]]] = {}
    for rule in rules:
        a = rule.attributes
        targets = list(a.get("targeted_units") or [])
        floor = float((a.get("floor") or {}).get("amount") or 0.0)
        for u in targets:
            covering.setdefault(u, []).append((rule.id, floor))
        channels = a.get("applies_to_channels") or ["all"]
        wanted = PROGRAMMATIC_CHANNELS if "all" in channels else tuple(channels)
        rows = _report(c, start, end, [Dimension.DEMAND_CHANNEL], {Dimension.AD_UNIT: targets})
        prog = sum_rows(
            [r for r in rows if r.dimensions["demand_channel"] in wanted],
            {"rule": rule.id},
        )
        clearing = prog.ecpm
        fmt = {units[u].attributes.get("format") for u in targets if u in units}
        inside = [unit_fill[name_of[u]] for u in targets if name_of.get(u) in unit_fill]
        outside = [
            r
            for uid, u in units.items()
            if uid not in targets
            and u.attributes.get("format") in fmt
            and (r := unit_fill.get(u.name)) is not None
        ]
        fill_in = sum_rows(inside).fill_rate if inside else None
        fill_out = sum_rows(outside).fill_rate if outside else None
        entry: dict[str, Any] = {
            "pricing_rule_id": rule.id,
            "name": rule.name,
            "floor": money(floor, c.currency),
            "targeted_units": targets,
            "applies_to_channels": channels,
            "programmatic_ecpm": money(clearing or 0.0, c.currency),
            "floor_to_ecpm": _r(floor / clearing) if clearing else None,
            "fill_rate": _r(fill_in),
            "fill_rate_same_format_elsewhere": _r(fill_out),
        }
        reviewed.append(entry)

        gap = (fill_out - fill_in) if fill_in is not None and fill_out is not None else None
        if clearing and floor >= clearing * 0.9 and (gap is None or gap > 0.05):
            findings.append(
                {
                    "issue": "floor_above_clearing",
                    "severity": "high" if gap and gap > 0.1 else "medium",
                    "pricing_rule_id": rule.id,
                    "finding": f"{rule.name}: floor {floor:.2f} is at or above where its demand "
                    f"clears ({clearing:.2f} eCPM)"
                    + (
                        f"; fill is {fill_in:.0%} vs {fill_out:.0%} on other "
                        f"{'/'.join(sorted(map(str, fmt)))} units"
                        if fill_in is not None and fill_out is not None
                        else ""
                    )
                    + ".",
                    "fix": "Lower the floor towards the clearing price (test in steps, e.g. "
                    "-10 %), or use target CPM, then compare revenue per request.",
                }
            )
        elif clearing and floor < clearing * LOW_FLOOR_RATIO:
            findings.append(
                {
                    "issue": "floor_well_below_clearing",
                    "severity": "low",
                    "pricing_rule_id": rule.id,
                    "finding": f"{rule.name}: floor {floor:.2f} is under half the clearing "
                    f"eCPM ({clearing:.2f}); it rarely binds.",
                    "fix": "Consider a modest raise and watch fill; simulate first.",
                }
            )

        for ch in changes:
            if (
                ch.entity_id != rule.id
                or ch.field != "floor"
                or ch.at.date() < start - timedelta(days=30)
            ):
                continue
            day = ch.at.astimezone(tz).date()
            n = min((end - day).days, (day - (start - timedelta(days=30))).days, 14)
            if n < 3:
                continue
            filt = {Dimension.AD_UNIT: targets}
            before = sum_rows(
                _report(c, day - timedelta(days=n), day - timedelta(days=1), [], filt)
            )
            after = sum_rows(_report(c, day + timedelta(days=1), day + timedelta(days=n), [], filt))
            rpm_change = pct_change(after.rpm, before.rpm)
            fill_change = pct_change(after.fill_rate, before.fill_rate)
            ecpm_change = pct_change(after.ecpm, before.ecpm)
            entry["last_floor_change"] = {
                "at": ch.at.isoformat(),
                "old": ch.old_value,
                "new": ch.new_value,
                "days_compared": n,
                "fill_change": _r(fill_change),
                "ecpm_change": _r(ecpm_change),
                "revenue_per_request_change": _r(rpm_change),
            }
            if rpm_change is not None and rpm_change < -0.05:
                findings.append(
                    {
                        "issue": "floor_change_cost_revenue",
                        "severity": "high",
                        "pricing_rule_id": rule.id,
                        "finding": f"{rule.name}: floor changed {ch.old_value} → {ch.new_value} on "
                        f"{day}; over {n} days eCPM {ecpm_change:+.0%}, fill {fill_change:+.0%}, "
                        f"revenue per request {rpm_change:+.0%}.",
                        "fix": f"Roll the floor back towards {ch.old_value}, or test a midpoint.",
                    }
                )

    for uid, hits in sorted(covering.items()):
        if len(hits) > 1:
            hits.sort(key=lambda h: -h[1])
            findings.append(
                {
                    "issue": "overlapping_rules",
                    "severity": "medium",
                    "ad_unit": uid,
                    "pricing_rule_ids": [h[0] for h in hits],
                    "finding": f"{name_of.get(uid, uid)} is targeted by "
                    + ", ".join(f"{rid} ({f:.2f})" for rid, f in hits)
                    + f"; Ad Manager applies the higher price, so {hits[0][0]} wins and "
                    f"{', '.join(h[0] for h in hits[1:])} has no effect there.",
                    "fix": "Remove the unit from one rule so the intended floor is explicit.",
                }
            )

    changed = {f["pricing_rule_id"] for f in findings if f["issue"] == "floor_change_cost_revenue"}
    findings = [
        f
        for f in findings
        if not (f["issue"] == "floor_above_clearing" and f["pricing_rule_id"] in changed)
    ]
    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: order[f["severity"]])
    if findings:
        verdict = (
            f"{len(findings)} issue(s) across {len(rules)} pricing rule(s). Most important: "
            + findings[0]["finding"]
        )
    else:
        verdict = (
            f"{len(rules)} pricing rule(s) reviewed; floors look in line with clearing prices."
        )
    return {
        "verdict": verdict,
        "findings": findings,
        "pricing_rules": reviewed,
        "notes": [
            "Clearing eCPM is the average programmatic eCPM on the rule's units for the channels "
            "it applies to; bid-level data (bids rejected by the floor) would sharpen this.",
            "When rules overlap, Ad Manager applies the higher price.",
        ],
    }
