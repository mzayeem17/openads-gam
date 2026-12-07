"""Availability forecasts: "can I book N impressions on these ad units for these dates?"

* Live: GAM SOAP v202608 ``ForecastService.getAvailabilityForecast`` (REST has no forecasting
  yet) or ``getAvailabilityForecastById`` for an existing line item.
* Demo (and any connector without SOAP): an estimate from history — average daily ad requests
  on the targeted units, scaled by size and country share, minus the remaining goals of direct
  line items that compete for the same units in the same dates. Flagged as an estimate.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol
from xml.sax.saxutils import escape

from openads_core.connectors.base import Connector, ConnectorError
from openads_core.model import Dimension, Entity, EntityType, Report, ReportQuery

SOAP_VERSION = "v202608"
SOAP_BASE = f"https://ads.google.com/apis/ads/publisher/{SOAP_VERSION}"
NS = f"https://www.google.com/apis/ads/publisher/{SOAP_VERSION}"
HISTORY_DAYS = 28
# Google geo criteria ids for common countries (live forecasts target geo ids, not ISO codes).
GEO_IDS = {
    "US": 2840,
    "CA": 2124,
    "GB": 2826,
    "AU": 2036,
    "DE": 2276,
    "FR": 2250,
    "IN": 2356,
    "JP": 2392,
    "BR": 2076,
    "MX": 2484,
    "ES": 2724,
    "IT": 2380,
    "NL": 2528,
}
LINE_TYPES = ("SPONSORSHIP", "STANDARD")


class Source(Protocol):
    """What the history estimate needs from a connector."""

    timezone: str

    def report(self, query: ReportQuery) -> Report: ...

    def entities(
        self, entity_type: EntityType | None = None, search: str | None = None
    ) -> list[Entity]: ...


@dataclass
class ForecastRequest:
    units: list[Entity]
    start: date
    end: date
    goal: int | None = None
    sizes: list[str] = field(default_factory=list)
    countries: list[str] = field(default_factory=list)
    line_item_type: str = "STANDARD"

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def verdict(goal: int | None, available: float, possible: float, matched: float) -> str:
    if matched <= 0:
        return "No matching inventory: nothing in history matches this targeting."
    if goal is None:
        return f"About {available:,.0f} impressions are available to book."
    if goal <= available:
        return (
            f"Yes — {goal:,} impressions fit: {available:,.0f} are available without "
            "affecting other bookings."
        )
    if goal <= possible:
        return (
            f"Only with risk — {available:,.0f} are free; booking {goal:,} takes inventory "
            f"from lower or same priority line items (possible up to {possible:,.0f})."
        )
    return (
        f"No — only {available:,.0f} of the {goal:,} requested impressions are available "
        f"(at most {possible:,.0f} by displacing other line items)."
    )


def _shape(
    req: ForecastRequest,
    matched: float,
    available: float,
    possible: float,
    reserved: float,
    contending: list[dict[str, Any]],
    method: str,
    assumed: list[str],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "verdict": verdict(req.goal, available, possible, matched),
        "flight": [req.start.isoformat(), req.end.isoformat()],
        "ad_units": [u.name for u in req.units],
        "matched_impressions": round(matched),
        "available_impressions": round(available),
        "possible_impressions": round(possible),
        "reserved_by_others": round(reserved),
        "sell_through": round(reserved / matched, 3) if matched else None,
        "contending_line_items": contending[:10],
        "method": method,
    }
    if req.goal is not None:
        out["requested_impressions"] = req.goal
        out["shortfall"] = max(0, round(req.goal - available))
    if assumed:
        out["assumed"] = assumed
    return out


# ---------------------------------------------------------------------- estimate from history
def estimate(c: Source, req: ForecastRequest, as_of: date) -> dict[str, Any]:
    unit_ids = [u.id for u in req.units]
    hist_start = as_of - timedelta(days=HISTORY_DAYS - 1)
    q = ReportQuery(
        start_date=hist_start,
        end_date=as_of,
        dimensions=[Dimension.AD_UNIT],
        filters={Dimension.AD_UNIT: unit_ids},
        timezone=c.timezone,
    )
    requests = sum(r.requests for r in c.report(q).rows)
    daily = requests / HISTORY_DAYS
    assumed = [
        f"Estimated from the last {HISTORY_DAYS} days of ad requests ({hist_start} to {as_of}); "
        "seasonality and future traffic changes are not modelled."
    ]
    share = 1.0
    if req.sizes:
        rows = c.report(q.model_copy(update={"dimensions": [Dimension.AD_SIZE]})).rows
        total = sum(r.impressions for r in rows)
        want = {s.lower() for s in req.sizes}
        part = sum(r.impressions for r in rows if r.dimensions.get("ad_size", "").lower() in want)
        if total:
            share *= part / total
            assumed.append(f"Sizes {', '.join(req.sizes)} are {part / total:.0%} of impressions.")
    if req.countries:
        rows = c.report(q.model_copy(update={"dimensions": [Dimension.COUNTRY]})).rows
        total = sum(r.requests for r in rows)
        want = {x.upper() for x in req.countries}
        part = sum(r.requests for r in rows if r.dimensions.get("country", "").upper() in want)
        if total:
            share *= part / total
            assumed.append(f"{', '.join(sorted(want))} is {part / total:.0%} of requests.")
    matched = daily * req.days * share

    reserved = higher = 0.0
    contending: list[dict[str, Any]] = []
    for line in c.entities(EntityType.LINE_ITEM):
        a = line.attributes
        if a.get("line_item_type") not in LINE_TYPES or line.status not in ("active", "paused"):
            continue
        overlap_units = set(a.get("targeted_units") or []) & set(unit_ids)
        if not overlap_units or not a.get("goal_impressions") or not a.get("end"):
            continue
        ls, le = date.fromisoformat(str(a["start"])[:10]), date.fromisoformat(str(a["end"])[:10])
        o_start, o_end = max(ls, req.start, as_of + timedelta(days=1)), min(le, req.end)
        if o_end < o_start:
            continue
        remaining = max(
            0.0, float(a["goal_impressions"]) - float(a.get("delivered_impressions", 0))
        )
        days_left = max(1, (le - max(ls, as_of + timedelta(days=1))).days + 1)
        unit_frac = len(overlap_units) / max(1, len(a.get("targeted_units") or []))
        need = remaining * ((o_end - o_start).days + 1) / days_left * unit_frac
        reserved += need
        if a.get("line_item_type") == "SPONSORSHIP" and req.line_item_type == "STANDARD":
            higher += need
        contending.append({"id": line.id, "name": line.name, "contending_impressions": round(need)})
    contending.sort(key=lambda x: -x["contending_impressions"])
    available = max(0.0, matched - reserved)
    possible = max(available, matched - higher)
    if contending:
        assumed.append(
            "Competing direct line items' remaining goals are spread evenly over their flights."
        )
    return _shape(
        req, matched, available, possible, reserved, contending, "estimate from history", assumed
    )


# ---------------------------------------------------------------------- SOAP (live)
def _dt(tag: str, d: date, hour: int, minute: int, tz: str) -> str:
    return (
        f"<{tag}><date><year>{d.year}</year><month>{d.month}</month><day>{d.day}</day></date>"
        f"<hour>{hour}</hour><minute>{minute}</minute><second>0</second>"
        f"<timeZoneId>{escape(tz)}</timeZoneId></{tag}>"
    )


def _raw_id(entity_id: str) -> str:
    raw = entity_id.split("-", 1)[-1]
    if not raw.isdigit():
        raise ConnectorError(f"{entity_id!r} is not a GAM id")
    return raw


def prospective_xml(req: ForecastRequest, tz: str) -> str:
    """A ``ProspectiveLineItem`` with fields in the WSDL's sequence order."""
    sizes = req.sizes or ["300x250"]
    placeholders = ""
    for s in sizes:
        w, _, h = s.lower().rstrip("v").partition("x")
        if not (w.isdigit() and h.isdigit()):
            raise ConnectorError(f"size {s!r} should look like 300x250")
        placeholders += (
            f"<creativePlaceholders><size><width>{w}</width><height>{h}</height>"
            "<isAspectRatio>false</isAspectRatio></size></creativePlaceholders>"
        )
    units = "".join(
        f"<targetedAdUnits><adUnitId>{_raw_id(u.id)}</adUnitId>"
        "<includeDescendants>true</includeDescendants></targetedAdUnits>"
        for u in req.units
    )
    geo = ""
    if req.countries:
        ids = []
        for x in req.countries:
            if x.isdigit():
                ids.append(x)
            elif x.upper() in GEO_IDS:
                ids.append(str(GEO_IDS[x.upper()]))
            else:
                raise ConnectorError(
                    f"no geo id for {x!r}; pass the Google geo criteria id (e.g. 2840 for US)"
                )
        geo = (
            "<geoTargeting>"
            + "".join(f"<targetedLocations><id>{i}</id></targetedLocations>" for i in ids)
            + "</geoTargeting>"
        )
    goal = (
        "<primaryGoal><goalType>LIFETIME</goalType><unitType>IMPRESSIONS</unitType>"
        f"<units>{req.goal or 1}</units></primaryGoal>"
    )
    video = any(s.lower().endswith("v") for s in sizes)
    return (
        "<lineItem><lineItem>"
        + _dt("startDateTime", req.start, 0, 0, tz)
        + _dt("endDateTime", req.end, 23, 59, tz)
        + f"<lineItemType>{escape(req.line_item_type)}</lineItemType>"
        + "<costType>CPM</costType>"
        + placeholders
        + f"<environmentType>{'VIDEO_PLAYER' if video else 'BROWSER'}</environmentType>"
        + goal
        + f"<targeting>{geo}<inventoryTargeting>{units}</inventoryTargeting></targeting>"
        + "</lineItem></lineItem>"
    )


OPTIONS = (
    "<forecastOptions><includeTargetingCriteriaBreakdown>false"
    "</includeTargetingCriteriaBreakdown><includeContendingLineItems>true"
    "</includeContendingLineItems></forecastOptions>"
)


def envelope(network_code: str, method: str, body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
        f'<soapenv:Header><RequestHeader xmlns="{NS}"><networkCode>{escape(network_code)}'
        "</networkCode><applicationName>OpenAds GAM</applicationName></RequestHeader>"
        f'</soapenv:Header><soapenv:Body><{method} xmlns="{NS}">{body}</{method}>'
        "</soapenv:Body></soapenv:Envelope>"
    )


def parse_forecast(xml_text: str) -> dict[str, Any]:
    root = ET.fromstring(xml_text)
    fault = root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    if fault is not None:
        msg = fault.findtext("faultstring") or "SOAP fault"
        raise ConnectorError(f"GAM forecast failed: {msg}")
    rval = root.find(f".//{{{NS}}}rval")
    if rval is None:
        raise ConnectorError("GAM forecast returned no result")

    def num(tag: str) -> float:
        return float(rval.findtext(f"{{{NS}}}{tag}") or 0)

    contending = [
        {
            "id": f"li-{x.findtext(f'{{{NS}}}lineItemId')}",
            "contending_impressions": int(float(x.findtext(f"{{{NS}}}contendingImpressions") or 0)),
        }
        for x in rval.findall(f"{{{NS}}}contendingLineItems")
    ]
    return {
        "matched": num("matchedUnits"),
        "available": num("availableUnits"),
        "possible": num("possibleUnits"),
        "reserved": num("reservedUnits"),
        "delivered": num("deliveredUnits"),
        "contending": sorted(contending, key=lambda x: -x["contending_impressions"]),
    }


def soap_forecast(
    c: Any, req: ForecastRequest | None, line_id: str | None = None
) -> dict[str, Any]:
    """Call ForecastService on a live connector (``GamLiveConnector``)."""
    from openads_gam.auth import SCOPE_SOAP

    if line_id:
        method = "getAvailabilityForecastById"
        body = f"<lineItemId>{_raw_id(line_id)}</lineItemId>{OPTIONS}"
    else:
        assert req is not None
        method = "getAvailabilityForecast"
        body = prospective_xml(req, c.timezone) + OPTIONS
    c.limiter.acquire("gam:api")
    resp = c._http.post(
        f"{SOAP_BASE}/ForecastService",
        content=envelope(c.network_code, method, body).encode(),
        headers={
            "Authorization": f"Bearer {c._tokens((SCOPE_SOAP,))}",
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": '""',
        },
    )
    if resp.status_code >= 400 and "Fault" not in resp.text:
        raise ConnectorError(f"GAM forecast failed: HTTP {resp.status_code} {resp.text[:200]}")
    return parse_forecast(resp.text)


def forecast(c: Connector, req: ForecastRequest, as_of: date) -> dict[str, Any]:
    if hasattr(c, "network_code") and not c.is_demo:
        f = soap_forecast(c, req)
        names = {e.id: e.name for e in c.entities(EntityType.LINE_ITEM)}
        for x in f["contending"]:
            x["name"] = names.get(x["id"], x["id"])
        return _shape(
            req,
            f["matched"],
            f["available"],
            f["possible"],
            f["reserved"],
            f["contending"],
            f"GAM ForecastService ({SOAP_VERSION})",
            [],
        )
    return estimate(c, req, as_of)


def forecast_line(c: Connector, line: Entity, as_of: date) -> dict[str, Any]:
    """Forecast for an existing STANDARD / SPONSORSHIP line item."""
    a = line.attributes
    if a.get("line_item_type") not in LINE_TYPES:
        raise ConnectorError(
            f"{line.name} is {a.get('line_item_type')}: GAM only forecasts availability for "
            "STANDARD and SPONSORSHIP line items"
        )
    if hasattr(c, "network_code") and not c.is_demo:
        f = soap_forecast(c, None, line.id)
        note = (
            {"note": "This is a GAM test network: its forecast numbers are placeholders."}
            if getattr(c, "test_network", False)
            else {}
        )
        return note | {
            "verdict": f"{line.name}: {f['available']:,.0f} impressions available, "
            f"{f['delivered']:,.0f} delivered so far.",
            "line_item": {"id": line.id, "name": line.name},
            "matched_impressions": round(f["matched"]),
            "available_impressions": round(f["available"]),
            "possible_impressions": round(f["possible"]),
            "delivered_impressions": round(f["delivered"]),
            "contending_line_items": f["contending"][:10],
            "method": f"GAM ForecastService ({SOAP_VERSION})",
        }
    units = [u for uid in a.get("targeted_units") or [] if (u := c.entity(uid))]
    start = max(date.fromisoformat(str(a["start"])[:10]), as_of + timedelta(days=1))
    end = date.fromisoformat(str(a["end"])[:10])
    if end < start:
        raise ConnectorError(f"{line.name} has already ended ({end})")
    remaining = max(0, int(a.get("goal_impressions", 0)) - int(a.get("delivered_impressions", 0)))
    req = ForecastRequest(
        units=units,
        start=start,
        end=end,
        goal=remaining,
        sizes=list(a.get("sizes") or []),
        countries=[x for x in a.get("countries") or [] if x != "ALL"],
        line_item_type=str(a.get("line_item_type")),
    )
    out = estimate(_Excluding(c, line.id), req, as_of)
    out["line_item"] = {"id": line.id, "name": line.name, "remaining_goal": remaining}
    return out


class _Excluding:
    """A connector view that hides one line item (so it does not compete with itself)."""

    def __init__(self, c: Connector, line_id: str) -> None:
        self._c, self._id = c, line_id
        self.timezone = c.timezone

    def report(self, query: ReportQuery) -> Report:
        return self._c.report(query)

    def entities(
        self, entity_type: EntityType | None = None, search: str | None = None
    ) -> list[Entity]:
        return [e for e in self._c.entities(entity_type, search) if e.id != self._id]
