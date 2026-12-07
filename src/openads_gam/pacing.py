"""Pacing and delivery diagnosis for GAM line items (OpenAds GAM module G3).

Delivery comes from reports (not the line item's cached stats), so the same code works on the
demo network and, later, on a live GAM network. Pacing assumes even delivery across the flight,
which is what GAM's EVENLY delivery rate targets; other delivery rates are called out.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from openads_core.connectors.base import Connector, ConnectorError
from openads_core.model import Dimension, Entity, EntityType, ReportQuery

RECENT_DAYS = 3  # window for the current daily run rate
OVER_PACE = 1.25  # delivered / expected above this is over-pacing
UNDER_PACE = 0.9  # below this is under-pacing
AT_RISK_DAYS = 3  # under-pacing with this few days left is at risk
EARLY_FINISH_DAYS = 3  # reaching the goal this many days before the end is over-pacing

STATUS_ORDER = (
    "not delivering",
    "at risk",
    "under-pacing",
    "over-pacing",
    "on pace",
    "not started",
)


def _day(value: Any) -> date:
    return date.fromisoformat(str(value)[:10])


@dataclass
class Pacing:
    line: Entity
    as_of: date
    start: date
    end: date
    goal: int
    delivered: float
    recent_daily: float
    daily: dict[date, float] = field(default_factory=dict)

    @property
    def flight_days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def elapsed_days(self) -> int:
        return max(0, min((self.as_of - self.start).days + 1, self.flight_days))

    @property
    def days_left(self) -> int:
        return max(0, (self.end - self.as_of).days)

    @property
    def expected(self) -> float:
        return self.goal * self.elapsed_days / self.flight_days

    @property
    def pace(self) -> float | None:
        return self.delivered / self.expected if self.expected else None

    @property
    def remaining(self) -> float:
        return max(self.goal - self.delivered, 0.0)

    @property
    def required_daily(self) -> float | None:
        return self.remaining / self.days_left if self.days_left else None

    @property
    def projected(self) -> float:
        """Projected final delivery at the recent run rate (GAM stops at the goal)."""
        return min(self.delivered + self.recent_daily * self.days_left, float(self.goal))

    @property
    def goal_reached_on(self) -> date | None:
        if self.delivered >= self.goal:
            return self.as_of
        if self.recent_daily <= 0:
            return None
        d = self.as_of + timedelta(days=math.ceil(self.remaining / self.recent_daily))
        return d if d <= self.end else None

    @property
    def status(self) -> str:
        if self.as_of < self.start:
            return "not started"
        if self.delivered <= 0:
            return "not delivering"
        pace = self.pace or 0.0
        hit = self.goal_reached_on
        if pace >= OVER_PACE or (hit and (self.end - hit).days >= EARLY_FINISH_DAYS):
            return "over-pacing"
        if pace < UNDER_PACE:
            return "at risk" if self.days_left <= AT_RISK_DAYS else "under-pacing"
        return "on pace"

    @property
    def cpm(self) -> float:
        rate = self.line.attributes.get("rate") or {}
        return float(rate.get("amount") or 0.0)

    def to_dict(self) -> dict[str, Any]:
        a = self.line.attributes
        # A line that has not started has no run rate yet; its whole goal is not "at risk".
        short = 0.0 if self.status == "not started" else max(self.goal - self.projected, 0.0)
        currency = (a.get("rate") or {}).get("currency", "USD")
        out: dict[str, Any] = {
            "line_item_id": self.line.id,
            "name": self.line.name,
            "status": self.status,
            "pace": None if self.pace is None else round(self.pace, 3),
            "goal_impressions": self.goal,
            "delivered_impressions": round(self.delivered),
            "expected_to_date": round(self.expected),
            "delivered_pct_of_goal": round(self.delivered / self.goal, 3),
            "flight": {
                "start": self.start.isoformat(),
                "end": self.end.isoformat(),
                "elapsed_pct": round(self.elapsed_days / self.flight_days, 3),
                "days_left": self.days_left,
            },
            "recent_daily": round(self.recent_daily),
            "required_daily": None if self.required_daily is None else round(self.required_daily),
            "projected_final": round(self.projected),
            "projected_pct_of_goal": round(self.projected / self.goal, 3),
            "delivery_rate_type": a.get("delivery_rate_type", "EVENLY"),
            "priority": a.get("priority"),
        }
        hit = self.goal_reached_on
        if hit and hit < self.end:
            out["goal_reached_on"] = hit.isoformat()
            out["days_early"] = (self.end - hit).days
        if short > 0:
            out["shortfall_impressions"] = round(short)
            out["revenue_at_risk"] = {
                "amount": round(short * self.cpm / 1000, 2),
                "currency": currency,
            }
        return out


def paced_lines(c: Connector, as_of: date, search: str | None = None) -> list[Entity]:
    """Line items with an impression goal whose flight has started by ``as_of`` and not ended
    more than a week earlier."""
    out = []
    for e in c.entities(EntityType.LINE_ITEM, search=search):
        a = e.attributes
        if not a.get("goal_impressions") or not a.get("start") or not a.get("end"):
            continue
        if _day(a["end"]) < as_of - timedelta(days=7):
            continue
        out.append(e)
    return out


def compute_pacing(c: Connector, lines: list[Entity], as_of: date) -> list[Pacing]:
    started = [e for e in lines if _day(e.attributes["start"]) <= as_of]
    daily: dict[str, dict[date, float]] = defaultdict(dict)
    if started:
        first = min(_day(e.attributes["start"]) for e in started)
        rep = c.report(
            ReportQuery(
                start_date=first,
                end_date=as_of,
                dimensions=[Dimension.DEMAND, Dimension.DATE],
                filters={Dimension.DEMAND: [e.id for e in started]},
            )
        )
        by_name = {e.name: e.id for e in started}
        for r in rep.rows:
            lid = by_name.get(r.dimensions["demand"], r.dimensions["demand"])
            daily[lid][date.fromisoformat(r.dimensions["date"])] = r.impressions
    out = []
    for e in lines:
        a = e.attributes
        start, end = _day(a["start"]), _day(a["end"])
        days = {d: v for d, v in daily[e.id].items() if start <= d <= as_of}
        window = [as_of - timedelta(days=i) for i in range(RECENT_DAYS)]
        window = [d for d in window if d >= start]
        recent = sum(days.get(d, 0.0) for d in window) / len(window) if window else 0.0
        out.append(
            Pacing(
                line=e,
                as_of=as_of,
                start=start,
                end=end,
                goal=int(a["goal_impressions"]),
                delivered=sum(days.values()),
                recent_daily=recent,
                daily=days,
            )
        )
    out.sort(key=lambda p: (STATUS_ORDER.index(p.status), p.pace or 0.0))
    return out


# --------------------------------------------------------------------------- delivery doctor


@dataclass
class Cause:
    key: str
    severity: str  # blocking / high / medium / low
    finding: str
    evidence: dict[str, Any]
    fix: str
    assumed: str | None = None

    @property
    def score(self) -> float:
        return {"blocking": 1.0, "high": 0.75, "medium": 0.5, "low": 0.25}[self.severity]

    def to_dict(self) -> dict[str, Any]:
        out = {
            "cause": self.key,
            "severity": self.severity,
            "finding": self.finding,
            "evidence": self.evidence,
            "fix": self.fix,
        }
        if self.assumed:
            out["assumed"] = self.assumed
        return out


def with_creatives(c: Connector, line: Entity) -> Entity:
    """The line item with its ``creatives`` list. Live list calls omit creatives, so this reads
    the single line item (which includes its creative associations) when they are missing."""
    if "creatives" in line.attributes:
        return line
    full = c.entity(line.id)
    return full if full is not None and "creatives" in full.attributes else line


def creative_causes(c: Connector, line: Entity) -> list[Cause]:
    line = with_creatives(c, line)
    a = line.attributes
    if "creatives" not in a and not a.get("missing_creatives"):
        return []  # creatives unknown and GAM does not flag them missing
    ids = a.get("creatives") or []
    creatives = [cr for cid in ids if (cr := c.entity(cid))]
    if not creatives:
        return [
            Cause(
                "no_creatives",
                "blocking",
                "No creatives are attached, so the line item cannot serve.",
                {"creatives": []},
                "Upload and associate creatives in the line item's sizes.",
            )
        ]
    causes: list[Cause] = []
    approved = [cr for cr in creatives if cr.status in ("approved", "active")]
    blocked = {
        cr.id: {"status": cr.status, "note": cr.attributes.get("policy_note")}
        for cr in creatives
        if cr not in approved
    }
    if blocked:
        causes.append(
            Cause(
                "creatives_not_approved",
                "blocking" if not approved else "medium",
                f"{len(blocked)} of {len(creatives)} creative(s) cannot serve "
                f"({', '.join(sorted({str(b['status']) for b in blocked.values()}))})"
                + ("; none are approved." if not approved else "."),
                {"creatives": blocked},
                "Fix the policy issue and resubmit, or swap in approved creatives.",
            )
        )
    line_sizes = set(a.get("sizes") or [])
    have = {str(cr.attributes.get("size")) for cr in approved}
    if line_sizes and approved:
        matching = line_sizes & have
        if not matching:
            causes.append(
                Cause(
                    "creative_size_mismatch",
                    "blocking",
                    f"No approved creative matches the line item's sizes "
                    f"({', '.join(sorted(line_sizes))}); creatives are {', '.join(sorted(have))}.",
                    {"line_sizes": sorted(line_sizes), "creative_sizes": sorted(have)},
                    "Upload creatives in the line item's sizes, or add the creative size to the "
                    "line item if the inventory supports it.",
                )
            )
        elif line_sizes - have:
            causes.append(
                Cause(
                    "missing_creative_sizes",
                    "low",
                    f"No creative for {', '.join(sorted(line_sizes - have))}: those slots "
                    "cannot be filled by this line.",
                    {"sizes_without_creative": sorted(line_sizes - have)},
                    "Add creatives for the missing sizes.",
                )
            )
    return causes


def _competition_cause(
    c: Connector, line: Entity, as_of: date, required: float | None
) -> list[Cause]:
    a = line.attributes
    units = list(a.get("targeted_units") or [])
    if not units:
        return []
    countries = [x for x in a.get("countries") or [] if x != "ALL"]
    start = max(as_of - timedelta(days=6), _day(a["start"]))
    days = (as_of - start).days + 1
    filters: dict[Dimension, list[str]] = {Dimension.AD_UNIT: units}
    if countries:
        filters[Dimension.COUNTRY] = countries
    supply = c.report(ReportQuery(start_date=start, end_date=as_of, filters=filters)).rows
    requests = sum(r.requests for r in supply) / days
    rows = c.report(
        ReportQuery(
            start_date=start, end_date=as_of, dimensions=[Dimension.DEMAND], filters=filters
        )
    ).rows
    lines = {e.name: e for e in c.entities(EntityType.LINE_ITEM)}
    mine = int(a.get("priority") or 12)
    total = sum(r.impressions for r in rows) or 1.0
    higher: dict[str, float] = {}
    for r in rows:
        other = lines.get(r.dimensions["demand"])
        if other is None or other.id == line.id:
            continue
        prio = int(other.attributes.get("priority") or 12)
        if prio < mine and r.impressions:
            higher[f"{other.name} ({other.id}, priority {prio})"] = r.impressions / total
    share = sum(higher.values())
    out: list[Cause] = []
    evidence = {
        "targeted_units": units,
        "countries": countries or ["ALL"],
        "daily_requests_on_targeting": round(requests),
        "required_daily": None if required is None else round(required),
    }
    if share >= 0.25:
        out.append(
            Cause(
                "higher_priority_competition",
                "high" if share >= 0.5 else "medium",
                f"Higher-priority line items take {share:.0%} of the impressions on this line's "
                "targeted inventory, so it only gets what they leave.",
                {**evidence, "higher_priority_share": {k: round(v, 3) for k, v in higher.items()}},
                "Add more inventory to the line, raise its priority, lower the competing "
                "sponsorship's share, or extend the flight.",
            )
        )
    if required and requests and required / requests > 0.3:
        out.append(
            Cause(
                "not_enough_inventory",
                "high" if required / requests > 0.6 else "medium",
                f"The line needs {required:,.0f} impressions a day but its targeting only sees "
                f"{requests:,.0f} requests a day ({required / requests:.0%}).",
                evidence,
                "Broaden targeting (units, geos, devices) or extend the flight; check the forecast "
                "before promising a makegood.",
            )
        )
    return out


def _targeting_causes(line: Entity) -> list[Cause]:
    a = line.attributes
    out: list[Cause] = []
    kv = a.get("key_values")
    if kv:
        out.append(
            Cause(
                "narrow_key_value_targeting",
                "medium",
                "Key-value targeting "
                + ", ".join(f"{k}={'/'.join(v)}" for k, v in kv.items())
                + " limits the eligible requests further than the ad unit and geo report shows.",
                {"key_values": kv},
                "Check how many requests carry these key-values (a key-value report or forecast), "
                "and widen them if the volume is low.",
                assumed="key-value volume is not in standard reports; the impact is estimated",
            )
        )
    cap = a.get("frequency_cap")
    if cap and str(cap).startswith("1 "):
        out.append(
            Cause(
                "tight_frequency_cap",
                "medium",
                f"Frequency cap {cap} limits each user to one impression in that period.",
                {"frequency_cap": cap},
                "Loosen the cap (e.g. 3 per day) if the advertiser allows it.",
            )
        )
    countries = [x for x in a.get("countries") or [] if x != "ALL"]
    if countries and len(countries) == 1:
        out.append(
            Cause(
                "single_country",
                "low",
                f"Geo targeting is {countries[0]} only.",
                {"countries": countries},
                "Add geos if the IO allows.",
            )
        )
    return out


def _flight_causes(line: Entity, p: Pacing) -> list[Cause]:
    out: list[Cause] = []
    if line.status not in ("active", "approved", "ready", "delivering"):
        out.append(
            Cause(
                "not_active",
                "blocking",
                f"The line item is {line.status}.",
                {"status": line.status},
                "Attach an active creative: GAM marks a line item inactive when it has none."
                if line.status == "inactive"
                else "Approve the order in GAM: draft line items cannot serve."
                if line.status == "draft"
                else "Resume the line item (and its order) if it should be serving.",
            )
        )
    if p.as_of < p.start:
        out.append(
            Cause(
                "not_started",
                "low",
                f"The flight starts on {p.start}.",
                {"start": p.start.isoformat()},
                "Nothing to fix; it has not started yet.",
            )
        )
    rate = p.line.attributes.get("delivery_rate_type", "EVENLY")
    if p.status == "over-pacing" and rate in ("AS_FAST_AS_POSSIBLE", "FRONTLOADED"):
        out.append(
            Cause(
                "delivery_rate_type",
                "high",
                f"Delivery rate is {rate}, so GAM serves it as fast as inventory allows instead "
                "of spreading the goal across the flight.",
                {"delivery_rate_type": rate, "pace": round(p.pace or 0, 2)},
                "Set the delivery rate to EVENLY (unless the advertiser asked for front-loading).",
            )
        )
    return out


def diagnose(
    c: Connector, line: Entity, as_of: date, changes_since: date | None = None
) -> dict[str, Any]:
    """Ranked causes for one line item's delivery, with its pacing and recent changes."""
    if line.type != EntityType.LINE_ITEM:
        raise ConnectorError(f"{line.id} is a {line.type.value}, not a line item")
    a = line.attributes
    pacing: Pacing | None = None
    if a.get("goal_impressions") and a.get("start") and a.get("end"):
        pacing = compute_pacing(c, [line], as_of)[0]
    causes: list[Cause] = []
    if pacing:
        causes += _flight_causes(line, pacing)
    causes += creative_causes(c, line)
    status = pacing.status if pacing else "not paced"
    if status in ("not delivering", "at risk", "under-pacing"):
        causes += _competition_cause(c, line, as_of, pacing.required_daily if pacing else None)
        causes += _targeting_causes(line)
    elif status == "on pace":
        causes = [x for x in causes if x.severity in ("blocking", "medium")]

    # Recent changes on the line item or its creatives.
    tz = ZoneInfo(c.timezone)
    since = changes_since or as_of - timedelta(days=14)
    ids = {line.id, *(a.get("creatives") or [])}
    changes = [
        ch
        for ch in c.changes(
            datetime.combine(since, time.min, tz), datetime.combine(as_of, time.max, tz)
        )
        if ch.entity_id in ids
    ]
    changes.sort(key=lambda ch: ch.at, reverse=True)

    if any(x.severity == "blocking" for x in causes):
        causes = [x for x in causes if x.severity == "blocking"]
    causes.sort(key=lambda x: -x.score)
    name = f"{line.name} ({line.id})"
    if status == "on pace" and not causes:
        verdict = f"{name} is on pace; nothing needs fixing."
    elif causes:
        top = causes[0]
        pace = (
            f" at {pacing.pace:.0%} of pace"
            if pacing and pacing.pace and status != "not delivering"
            else ""
        )
        verdict = f"{name} is {status}{pace}. Most likely cause: {top.finding}"
    else:
        verdict = f"{name} is {status}; no cause found in settings, creatives or competition."
    out: dict[str, Any] = {"verdict": verdict, "status": status}
    if pacing:
        out["pacing"] = pacing.to_dict()
    out["causes"] = [x.to_dict() for x in causes]
    out["recent_changes"] = [ch.model_dump(mode="json") for ch in changes]
    out["assumptions"] = [
        "Pacing assumes even delivery across the flight (GAM's EVENLY delivery rate).",
        f"Run rate is the average of the last {RECENT_DAYS} days.",
    ]
    return out
