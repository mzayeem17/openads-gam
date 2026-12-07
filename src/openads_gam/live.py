"""Live Google Ad Manager connector: Ad Manager API v1 (REST) plus SOAP v202608 for forecasts.

* Auth: a service account (``GAM_SERVICE_ACCOUNT_KEY``) added as an API user to the network.
* Reports: create a HIDDEN report (reused per definition) → ``:run`` → poll the operation →
  ``:fetchRows`` page by page. Rows are cached in SQLite; calls go through a rate limiter
  because GAM quotas are shared with the UI.
* Entities: ad units, orders, line items, advertisers, creatives, pricing rules and yield
  groups, with OpenAds ids (``li-123``) so ids never collide across types. ``entity()`` on a
  line item also reads its creative associations.
* Change history: ``networks.changeEvents``.
* Key-values: a key that is reportable as a custom dimension can be a report breakdown
  (``customDimensionKeyIds`` + ``CUSTOM_DIMENSION_0_VALUE``), e.g. the ad-refresh count.
* **Read-only.** The HTTP layer refuses every non-GET call except creating and running reports
  (which change nothing in delivery). Writes can be *previewed* (a diff of current → proposed)
  but ``apply_write`` is not available for live GAM in this release.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from openads_core.cache import RateLimiter, ReportCache
from openads_core.connectors.base import Connector, ConnectorError, UnsupportedError
from openads_core.model import (
    DEMAND_DIMENSIONS,
    ChangeEvent,
    Dimension,
    Entity,
    EntityType,
    FieldChange,
    MetricRow,
    Money,
    Platform,
    Report,
    ReportQuery,
    WriteAction,
    WriteDiff,
)

from openads_gam.auth import SCOPE_ADMANAGER
from openads_gam.live_writes import WRITE_ROUTES
from openads_gam.vocab import (
    DEMAND_METRICS,
    DIM_TO_GAM,
    ID_TWIN,
    PARTNER_METRICS,
    SUPPLY_METRICS,
    UNSUPPORTED,
    report_value,
)

DEFAULT_BASE_URL = "https://admanager.googleapis.com/v1"
LIMITS = {"gam:api": (120, 60.0), "gam:report": (20, 60.0)}
POLL_SECONDS = 2.0
POLL_MAX_SECONDS = 15.0
REPORT_TIMEOUT = 900.0
PAGE_ROWS = 10_000
OBJECT_TTL = 600.0
REPORT_DEF_TTL = 7 * 86400.0
KEY_VALUE_DIM = "CUSTOM_DIMENSION_0_VALUE"

TokenSource = Callable[[tuple[str, ...]], str]

# The only non-GET calls this connector may ever make (reports change nothing in delivery).
ALLOWED_WRITES = (
    re.compile(r"^POST networks/\d+/reports$"),
    re.compile(r"^POST networks/\d+/reports/\d+:run$"),
)

PREFIX: dict[EntityType, str] = {
    EntityType.AD_UNIT: "au",
    EntityType.ORDER: "ord",
    EntityType.LINE_ITEM: "li",
    EntityType.ADVERTISER: "adv",
    EntityType.CREATIVE: "cr",
    EntityType.PRICING_RULE: "pr",
    EntityType.YIELD_GROUP: "yg",
}
TYPE_OF_PREFIX = {v: k for k, v in PREFIX.items()}
COLLECTION: dict[EntityType, tuple[str, str]] = {
    EntityType.AD_UNIT: ("adUnits", "adUnits"),
    EntityType.ORDER: ("orders", "orders"),
    EntityType.LINE_ITEM: ("lineItems", "lineItems"),
    EntityType.ADVERTISER: ("companies", "companies"),
    EntityType.CREATIVE: ("creatives", "creatives"),
    EntityType.PRICING_RULE: ("pricingRules", "pricingRules"),
    EntityType.YIELD_GROUP: ("yieldGroups", "yieldGroups"),
}
CHANGE_TYPES = {
    "AD_UNIT": EntityType.AD_UNIT,
    "ORDER": EntityType.ORDER,
    "LINE_ITEM": EntityType.LINE_ITEM,
    "CREATIVE": EntityType.CREATIVE,
    "COMPANY": EntityType.ADVERTISER,
    "CUSTOM_KEY": EntityType.KEY_VALUE,
    "CUSTOM_VALUE": EntityType.KEY_VALUE,
}
LINE_STATUS = {
    "DELIVERING": "active",
    "READY": "active",
    "DELIVERY_EXTENDED": "active",
    "PAUSED": "paused",
    "PAUSED_INVENTORY_RELEASED": "paused",
    "INACTIVE": "inactive",  # approved but cannot serve, usually no active creative
    "COMPLETED": "completed",
    "DRAFT": "draft",
    "PENDING_APPROVAL": "draft",
    "NEEDS_CREATIVES": "active",
    "DISAPPROVED": "disapproved",
    "CANCELED": "canceled",
}
CHANNEL_OF_TYPE = {"AD_EXCHANGE": "Ad Exchange", "ADSENSE": "AdSense"}
DIRECT_TYPES = {"SPONSORSHIP", "STANDARD"}
DEVICE_TO_GAM = {
    "desktop": "Desktop",
    "mobile": "Smartphone",
    "smartphone": "Smartphone",
    "tablet": "Tablet",
    "ctv": "Connected TV",
}
DEVICE_FROM_GAM = {
    "desktop": "desktop",
    "smartphone": "mobile",
    "feature phone": "mobile",
    "tablet": "tablet",
    "connected tv": "ctv",
}


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def last(resource_name: str | None) -> str:
    """``networks/1/lineItems/42`` → ``42``."""
    return str(resource_name or "").rstrip("/").rsplit("/", 1)[-1]


def money(m: dict[str, Any] | None, default_currency: str) -> dict[str, Any]:
    """``google.type.Money`` (units + nanos) → ``{amount, currency}``."""
    m = m or {}
    amount = _num(m.get("units")) + _num(m.get("nanos")) / 1e9
    return {"amount": round(amount, 6), "currency": str(m.get("currencyCode") or default_currency)}


def size_str(s: dict[str, Any] | None, video: bool = False) -> str:
    s = s or {}
    w, h = int(_num(s.get("width"))), int(_num(s.get("height")))
    return f"{w}x{h}{'v' if video else ''}" if w and h else ""


def date_value(v: Any) -> str:
    """GAM DATE values arrive as 20261205 (int) or a date object; return ISO."""
    if isinstance(v, dict) and "year" in v:
        return f"{int(v['year']):04d}-{int(v['month']):02d}-{int(v['day']):02d}"
    s = str(v)
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if re.fullmatch(r"\d{8}", s) else s


def _date(d: date) -> dict[str, int]:
    return {"year": d.year, "month": d.month, "day": d.day}


class GamLiveConnector(Connector):
    platform = Platform.GAM

    def __init__(
        self,
        network_code: str,
        tokens: TokenSource,
        base_url: str = DEFAULT_BASE_URL,
        account_name: str = "",
        timezone: str | None = None,
        currency: str | None = None,
        cache: ReportCache | None = None,
        limiter: RateLimiter | None = None,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        allow_writes: bool = False,
    ) -> None:
        if not str(network_code).strip().isdigit():
            raise ConnectorError("GAM needs GAM_NETWORK_CODE (the number in your GAM URL)")
        self.network_code = str(network_code).strip()
        self.account_id = self.network_code
        self.account_name = account_name or f"GAM {self.network_code}"
        self._tz_override, self._ccy_override = timezone, currency
        self.timezone = timezone or "UTC"
        self.currency = currency or "USD"
        self._tokens = tokens
        self.base_url = base_url.rstrip("/")
        self.cache = cache or ReportCache()
        self.limiter = limiter or RateLimiter(LIMITS)
        self._http = client or httpx.Client(timeout=60.0)
        self._clock, self._sleep = clock, sleep
        self.allow_writes = allow_writes
        self.test_network = False
        self._network_loaded = False
        self._objects: dict[EntityType, tuple[float, list[Entity]]] = {}
        self._lines: dict[str, tuple[float, Entity]] = {}
        self._keys: dict[str, tuple[float, dict[str, str]]] = {}

    @property
    def parent(self) -> str:
        return f"networks/{self.network_code}"

    # ------------------------------------------------------------------ http
    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        buckets: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        method = method.upper()
        if method != "GET":
            allowed = ALLOWED_WRITES + (WRITE_ROUTES if self.allow_writes else ())
            if not any(p.match(f"{method} {path}") for p in allowed):
                raise UnsupportedError(f"OpenAds GAM is read-only: refused {method} {path}")
        for attempt in range(3):
            self.limiter.acquire("gam:api", *buckets)
            resp = self._http.request(
                method,
                f"{self.base_url}/{path}",
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {self._tokens((SCOPE_ADMANAGER,))}"},
            )
            if resp.status_code in (429, 500, 503) and attempt < 2:
                self._sleep(float(resp.headers.get("Retry-After") or 5 * (attempt + 1)))
                continue
            if resp.status_code >= 400:
                raise ConnectorError(self._error(method, path, resp))
            return dict(resp.json() or {})
        raise ConnectorError(f"GAM {method} {path} failed after retries")  # pragma: no cover

    @staticmethod
    def _error(method: str, path: str, resp: httpx.Response) -> str:
        try:
            err = resp.json().get("error", {})
            msg = f"{err.get('status', '')} {err.get('message', '')}".strip()
            fields = [
                f"{v.get('field')}: {v.get('description')}"
                for d in err.get("details") or []
                for v in d.get("fieldViolations") or []
                if v.get("field")
            ]
            if fields:  # GAM names the offending field; without it the message is a riddle
                msg += " (" + "; ".join(fields[:5]) + ")"
        except ValueError:
            msg = resp.text[:200]
        hint = {
            401: " Check the service account key.",
            403: " Check that the service account is an API user in GAM (Admin → Global "
            "settings, API access on) and that its role allows this action.",
        }.get(resp.status_code, "")
        return f"GAM {method} {path} failed: HTTP {resp.status_code} {msg}.{hint}"

    def _list(self, collection: str, key: str, params: dict[str, Any] | None = None) -> list[Any]:
        out: list[Any] = []
        token: str | None = None
        while True:
            p = {**(params or {}), "pageSize": 1000}
            if token:
                p["pageToken"] = token
            body = self._request("GET", f"{self.parent}/{collection}", params=p)
            items = body.get(key)
            if items is None:  # tolerate a differently named list field
                items = next((v for v in body.values() if isinstance(v, list)), [])
            out.extend(items)
            token = body.get("nextPageToken")
            if not token:
                return out

    def _ensure_network(self) -> None:
        if self._network_loaded:
            return
        net = self._request("GET", self.parent)
        self._network_loaded = True
        self.test_network = bool(net.get("testNetwork"))
        self.timezone = self._tz_override or str(net.get("timeZone") or self.timezone)
        self.currency = self._ccy_override or str(net.get("currencyCode") or self.currency)
        if self.account_name == f"GAM {self.network_code}" and net.get("displayName"):
            self.account_name = str(net["displayName"])

    def describe(self) -> dict[str, str | bool]:
        self._ensure_network()
        return super().describe()

    # ------------------------------------------------------------------ entities
    def _oid(self, et: EntityType, raw_id: Any) -> str:
        return f"{PREFIX[et]}-{raw_id}"

    def _to_entity(self, et: EntityType, raw: dict[str, Any]) -> Entity:
        rid = last(raw.get("name"))
        name = str(raw.get("displayName") or raw.get("name") or rid)
        status = str(raw.get("status") or "ACTIVE")
        attrs: dict[str, Any] = {"gam_status": status}
        parent: str | None = None
        if et == EntityType.LINE_ITEM:
            return self._to_line(raw)
        if et == EntityType.AD_UNIT:
            sizes = raw.get("adUnitSizes") or []
            video = any(s.get("environmentType") == "VIDEO_PLAYER" for s in sizes)
            attrs |= {
                "code": raw.get("adUnitCode"),
                "sizes": [
                    x
                    for s in sizes
                    if (x := size_str(s.get("size"), s.get("environmentType") == "VIDEO_PLAYER"))
                ],
                "format": "video" if video else "display",
                "devices": [],
            }
            if raw.get("parentAdUnit"):
                parent = self._oid(et, last(raw["parentAdUnit"]))
        elif et == EntityType.ORDER:
            adv = last(raw.get("advertiser"))
            attrs |= {
                "advertiser_id": self._oid(EntityType.ADVERTISER, adv) if adv else None,
                "advertiser": raw.get("advertiserDisplayName") or adv,
                "trafficker": raw.get("trafficker"),
                "external_order_id": raw.get("externalOrderId"),
            }
        elif et == EntityType.CREATIVE:
            approval = str(raw.get("policyStatus") or raw.get("reviewStatus") or "")
            video = any(k in raw for k in ("duration", "vastXmlUrl", "vastRedirectUrl"))
            attrs |= {
                "size": size_str(raw.get("size"), video),
                "click_url": raw.get("destinationUrl") or "",
                "approval_status": approval.lower() or "unknown",
                "policy_note": raw.get("policyViolations") or None,
                "trackers": [str(t) for t in raw.get("thirdPartyImpressionTrackingUrls") or []],
                "advertiser_id": self._oid(EntityType.ADVERTISER, last(raw.get("advertiser"))),
            }
            status = "approved" if approval in ("", "APPROVED", "ALLOWED") else approval
        elif et == EntityType.PRICING_RULE:
            attrs |= {
                "floor": money(raw.get("floorPrice") or raw.get("price"), self.currency),
                "targeted_units": self._targeted_units(raw.get("targeting")),
                "priority": raw.get("priority"),
            }
        elif et == EntityType.YIELD_GROUP:
            attrs |= {
                "targeted_units": self._targeted_units(raw.get("targeting")),
                "demand_channel": "Open Bidding",
                "kind": "programmatic",
                "format": raw.get("format") or raw.get("adFormat"),
            }
        elif et == EntityType.ADVERTISER:
            attrs |= {"company_type": raw.get("type")}
        return Entity(
            id=self._oid(et, rid),
            platform=self.platform,
            type=et,
            name=name,
            status="active" if status in ("ACTIVE", "APPROVED") else status.lower(),
            parent_id=parent,
            attributes=attrs,
        )

    def _targeted_units(self, targeting: dict[str, Any] | None) -> list[str]:
        inv = (targeting or {}).get("inventoryTargeting") or {}
        return [
            self._oid(EntityType.AD_UNIT, last(t.get("adUnit")))
            for t in inv.get("targetedAdUnits") or []
            if t.get("adUnit")
        ]

    def _to_line(self, raw: dict[str, Any]) -> Entity:
        rid = last(raw.get("name"))
        lt = str(raw.get("lineItemType") or "")
        video = raw.get("environmentType") == "VIDEO_PLAYER"
        goal = raw.get("goal") or {}
        stats = raw.get("stats") or {}
        targeting = raw.get("targeting") or {}
        geo = (targeting.get("geoTargeting") or {}).get("targetedGeos") or []
        caps = [
            f"{c.get('maxImpressions')} per {c.get('timeAmount') or c.get('numTimeUnits') or 1} "
            f"{str(c.get('timeUnit', '')).lower()}"
            for c in raw.get("frequencyCaps") or []
        ]
        attrs: dict[str, Any] = {
            "gam_status": raw.get("status"),
            "line_item_type": lt,
            "priority": raw.get("priority"),
            "sizes": [
                x
                for p in raw.get("creativePlaceholders") or []
                if (x := size_str(p.get("size"), video))
            ],
            "frequency_cap": "; ".join(caps),
            "delivery_rate_type": raw.get("deliveryRateType") or "EVENLY",
            "demand_channel": CHANNEL_OF_TYPE.get(lt, "Ad server"),
            "kind": "direct"
            if lt in DIRECT_TYPES
            else "programmatic"
            if raw.get("dealInfo")
            else "remnant",
            "targeted_units": self._targeted_units(targeting),
            "geo_targets": [last(g) for g in geo],
            "rate": money(raw.get("rate"), self.currency) | {"type": raw.get("costType", "CPM")},
            "delivered_impressions": int(_num(stats.get("impressionsDelivered"))),
            "start": raw.get("startTime"),
            "end": raw.get("endTime") or raw.get("targetEndTime"),
            "missing_creatives": bool(raw.get("missingCreatives")),
            "order_name": raw.get("orderDisplayName"),
        }
        if goal.get("unitType") == "IMPRESSIONS" and goal.get("goalType") == "LIFETIME":
            attrs["goal_impressions"] = int(_num(goal.get("units")))
        return Entity(
            id=self._oid(EntityType.LINE_ITEM, rid),
            platform=self.platform,
            type=EntityType.LINE_ITEM,
            name=str(raw.get("displayName") or rid),
            status=LINE_STATUS.get(str(raw.get("status")), str(raw.get("status", "")).lower()),
            parent_id=self._oid(EntityType.ORDER, last(raw.get("order"))),
            attributes=attrs,
        )

    def _load(self, et: EntityType) -> list[Entity]:
        hit = self._objects.get(et)
        if hit and self._clock() - hit[0] < OBJECT_TTL:
            return hit[1]
        self._ensure_network()  # dates and rates built from entities use the network's zone
        collection, key = COLLECTION[et]
        params = {"filter": "type = ADVERTISER"} if et == EntityType.ADVERTISER else None
        out = [self._to_entity(et, r) for r in self._list(collection, key, params)]
        if et == EntityType.ORDER:  # advertiser names for orders
            names = {a.id: a.name for a in self._load(EntityType.ADVERTISER)}
            for o in out:
                aid = o.attributes.get("advertiser_id")
                if aid in names:
                    o.attributes["advertiser"] = names[aid]
        self._objects[et] = (self._clock(), out)
        return out

    def entities(
        self, entity_type: EntityType | None = None, search: str | None = None
    ) -> list[Entity]:
        types = [entity_type] if entity_type else list(COLLECTION)
        out: list[Entity] = []
        for et in types:
            if et not in COLLECTION:
                return []
            out.extend(self._load(et))
        if search:
            s = search.lower()
            out = [e for e in out if s in e.name.lower() or e.id == search]
        return out

    def entity(self, entity_id: str) -> Entity | None:
        self._ensure_network()  # so dates built from this entity use the network's zone
        prefix, _, raw_id = entity_id.partition("-")
        et = TYPE_OF_PREFIX.get(prefix)
        if et is None and entity_id.isdigit():  # a bare GAM id: line items are asked for most
            et, raw_id = EntityType.LINE_ITEM, entity_id
        if et is None or not raw_id.isdigit():
            return super().entity(entity_id)
        if et == EntityType.LINE_ITEM:
            return self._line_with_creatives(raw_id)
        hit = self._objects.get(et)
        if hit and self._clock() - hit[0] < OBJECT_TTL:
            return next((e for e in hit[1] if e.id == f"{PREFIX[et]}-{raw_id}"), None)
        try:  # one GET instead of listing every creative / ad unit in the network
            raw = self._request("GET", f"{self.parent}/{COLLECTION[et][0]}/{raw_id}")
        except ConnectorError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        return self._to_entity(et, raw)

    def _line_with_creatives(self, raw_id: str) -> Entity | None:
        hit = self._lines.get(raw_id)
        if hit and self._clock() - hit[0] < OBJECT_TTL:
            return hit[1]
        try:
            raw = self._request("GET", f"{self.parent}/lineItems/{raw_id}")
        except ConnectorError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        line = self._to_line(raw)
        licas = self._list(f"lineItems/{raw_id}/creatives", "lineItemCreativeAssociations")
        line.attributes["creatives"] = [
            self._oid(EntityType.CREATIVE, last(x.get("creative")))
            for x in licas
            if x.get("creative") and x.get("status", "ACTIVE") == "ACTIVE"
        ]
        self._lines[raw_id] = (self._clock(), line)
        return line

    # ------------------------------------------------------------------ change history
    def changes(self, start: datetime, end: datetime) -> list[ChangeEvent]:
        s, e = start.astimezone(UTC), end.astimezone(UTC)
        flt = (
            f'changeTime >= "{s.isoformat().replace("+00:00", "Z")}" AND '
            f'changeTime <= "{e.isoformat().replace("+00:00", "Z")}"'
        )
        raw = self._list("changeEvents", "changeEvents", {"filter": flt})
        out = []
        for r in raw:
            at = datetime.fromisoformat(str(r["changeTime"]).replace("Z", "+00:00"))
            if not s <= at <= e:
                continue
            et = CHANGE_TYPES.get(str(r.get("resourceType")), EntityType.KEY_VALUE)
            rid = str(r.get("entityId", ""))
            eid = self._oid(et, rid) if et in PREFIX else rid
            loaded = self._objects.get(et)
            name = next((x.name for x in loaded[1] if x.id == eid), None) if loaded else None
            out.append(
                ChangeEvent(
                    at=at,
                    platform=self.platform,
                    account_id=self.account_id,
                    entity_type=et,
                    entity_id=eid,
                    entity_name=name or f"{str(r.get('resourceType', '')).lower()} {rid}",
                    user=f"user {last(r.get('user'))}" if r.get("user") else "unknown",
                    action=str(r.get("operationType") or "UPDATE").lower(),
                )
            )
        return sorted(out, key=lambda x: x.at)

    # ------------------------------------------------------------------ reports
    def _filter(self, gam_dim: str, values: list[str]) -> dict[str, Any]:
        stripped = [v.split("-", 1)[1] if re.fullmatch(r"[a-z]+-\d+", v) else v for v in values]
        if gam_dim in ID_TWIN and stripped and all(v.isdigit() for v in stripped):
            field, vals = ID_TWIN[gam_dim], [{"intValue": v} for v in stripped]
        else:
            field, vals = gam_dim, [{"stringValue": v} for v in values]
        return {"fieldFilter": {"field": {"dimension": field}, "operation": "IN", "values": vals}}

    def _definition(
        self,
        start: date,
        end: date,
        dims: list[str],
        metrics: list[str],
        filters: list[dict[str, Any]],
        custom_key_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        extra = {"customDimensionKeyIds": custom_key_ids} if custom_key_ids else {}
        return extra | {
            "dimensions": dims,
            "metrics": metrics,
            "filters": filters,
            "dateRange": {"fixed": {"startDate": _date(start), "endDate": _date(end)}},
            "reportType": "HISTORICAL",
            "timeZoneSource": "PUBLISHER",
            "currencyCode": self.currency,
        }

    def _report_name(self, key: str, definition: dict[str, Any], fresh: bool = False) -> str:
        ckey = f"gam:{self.network_code}:reportdef:{key}"
        hit = None if fresh else self.cache.get(ckey)
        if hit:
            return str(hit)
        created = self._request(
            "POST",
            f"{self.parent}/reports",
            body={
                "displayName": f"OpenAds {key[:12]}",
                "visibility": "HIDDEN",
                "reportDefinition": definition,
            },
            buckets=("gam:report",),
        )
        name = str(created["name"])
        self.cache.set(ckey, name, REPORT_DEF_TTL)
        return name

    def _run(self, definition: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """Run a report definition; rows as ``{GAM name: value}``. Cached by definition."""
        key = hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()
        ckey = f"gam:{self.network_code}:rows:{key}"
        hit = self.cache.get(ckey)
        if hit is not None:
            return list(hit), True
        name = self._report_name(key, definition)
        try:
            op = self._request("POST", f"{name}:run", body={}, buckets=("gam:report",))
        except ConnectorError as exc:
            if "HTTP 404" not in str(exc):
                raise
            name = self._report_name(key, definition, fresh=True)  # deleted in the UI
            op = self._request("POST", f"{name}:run", body={}, buckets=("gam:report",))
        waited, delay = 0.0, POLL_SECONDS
        while not op.get("done"):
            if waited >= REPORT_TIMEOUT:
                raise ConnectorError("GAM report did not finish in 15 minutes; try a smaller one")
            self._sleep(delay)
            waited += delay
            delay = min(delay * 1.5, POLL_MAX_SECONDS)
            op = self._request("GET", str(op["name"]))
        if op.get("error"):
            raise ConnectorError(f"GAM report failed: {op['error'].get('message', op['error'])}")
        result = str((op.get("response") or {}).get("reportResult", ""))
        if not result:
            raise ConnectorError("GAM report finished without a result")
        dims, metrics = definition["dimensions"], definition["metrics"]
        rows: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": PAGE_ROWS}
            if token:
                params["pageToken"] = token
            page = self._request("GET", f"{result}:fetchRows", params=params)
            for r in page.get("rows", []):
                out: dict[str, Any] = {}
                for d, v in zip(dims, r.get("dimensionValues", []), strict=False):
                    out[d] = report_value(v)
                groups = r.get("metricValueGroups") or [{}]
                for m, v in zip(metrics, groups[0].get("primaryValues", []), strict=False):
                    out[m] = report_value(v, m)
                rows.append(out)
            token = page.get("nextPageToken")
            if not token:
                break
        end = definition["dateRange"]["fixed"]["endDate"]
        recent = date(end["year"], end["month"], end["day"]) >= date.today() - timedelta(days=1)
        self.cache.set(ckey, rows, ttl_seconds=900 if recent else 6 * 3600)
        return rows, False

    def report(self, query: ReportQuery) -> Report:
        self._ensure_network()
        dims: list[str] = []
        for d in query.dimensions:
            if d in UNSUPPORTED:
                raise ConnectorError(f"GAM cannot report by {d.value!r}: {UNSUPPORTED[d]}")
            dims.append(DIM_TO_GAM[d])
        filters = []
        for d, vals in query.filters.items():
            if d not in DIM_TO_GAM:
                raise ConnectorError(f"cannot filter GAM by {d.value!r}")
            if d == Dimension.DEVICE:
                vals = [DEVICE_TO_GAM.get(v.lower(), v) for v in vals]
            filters.append(self._filter(DIM_TO_GAM[d], vals))
        used = set(query.dimensions) | set(query.filters)
        demand_level = bool(DEMAND_DIMENSIONS & used)
        if Dimension.DEMAND_PARTNER in used:
            metrics = PARTNER_METRICS
        else:
            metrics = DEMAND_METRICS if demand_level else SUPPLY_METRICS
        definition = self._definition(query.start_date, query.end_date, dims, metrics, filters)
        raw, cached = self._run(definition)
        rows = []
        for r in raw:
            dvals: dict[str, str] = {}
            for d, g in zip(query.dimensions, dims, strict=True):
                v = r.get(g, "")
                if d == Dimension.DATE:
                    v = date_value(v)
                elif d == Dimension.DEVICE:
                    v = DEVICE_FROM_GAM.get(str(v).lower(), str(v).lower())
                elif d == Dimension.AD_SIZE:
                    v = str(v).replace(" ", "")
                dvals[d.value] = str(v)
            rows.append(
                MetricRow(
                    dimensions=dvals,
                    requests=_num(r.get("AD_REQUESTS", r.get("YIELD_GROUP_CALLOUTS"))),
                    impressions=_num(r.get("IMPRESSIONS")),
                    revenue=Money(amount=_num(r.get("REVENUE")), currency=self.currency),
                    bids=_num(r.get("YIELD_GROUP_BIDS")),
                    clicks=_num(r.get("CLICKS")),
                    measurable_impressions=_num(r.get("ACTIVE_VIEW_MEASURABLE_IMPRESSIONS")),
                    viewable_impressions=_num(r.get("ACTIVE_VIEW_VIEWABLE_IMPRESSIONS")),
                )
            )
        notes = []
        if demand_level and Dimension.DEMAND_PARTNER not in used:
            notes.append(
                "GAM does not split ad requests by line item, order or advertiser, so fill rate "
                "is not available at this level."
            )
        return Report(
            platform=self.platform,
            account_id=self.account_id,
            query=query,
            rows=rows,
            currency=self.currency,
            timezone=self.timezone,
            cached=cached,
            notes=notes,
        )

    def native_report(
        self,
        start: date,
        end: date,
        dimensions: list[str],
        metrics: list[str],
        filters: dict[str, list[str]] | None = None,
        interval: str = "day",
    ) -> dict[str, Any]:
        self._ensure_network()
        dims = list(dimensions)
        if interval in ("day", "hour") and "DATE" not in dims:
            dims.insert(0, "DATE")
        if interval == "hour" and "HOUR" not in dims:
            dims.insert(1, "HOUR")
        flt = [self._filter(k, v) for k, v in (filters or {}).items()]
        raw, cached = self._run(self._definition(start, end, dims, list(metrics), flt))
        for r in raw:
            if "DATE" in r:
                r["DATE"] = date_value(r["DATE"])
        return {"rows": raw, "timezone": self.timezone, "notes": [], "cached": cached}

    # ------------------------------------------------------------------ key-value reports
    def custom_key(self, key: str) -> dict[str, str]:
        """Find a custom targeting key by its ad-tag name, display name or id."""
        hit = self._keys.get(key.lower())
        if hit and self._clock() - hit[0] < OBJECT_TTL:
            return hit[1]
        want = key.strip().lower()
        raw = self._list("customTargetingKeys", "customTargetingKeys")
        match = next(
            (
                k
                for field in ("adTagName", "displayName", "name")
                for k in raw
                if (last(k.get(field)) if field == "name" else str(k.get(field, ""))).lower()
                == want
            ),
            None,
        )
        if match is None:
            raise ConnectorError(
                f"no GAM key-value key named {key!r} (looked at {len(raw)} keys by ad-tag name, "
                "display name and id)"
            )
        out = {
            "id": last(match.get("name")),
            "name": str(match.get("adTagName") or match.get("displayName") or key),
            "status": str(match.get("status") or "ACTIVE"),
            "reportable_type": str(match.get("reportableType") or "OFF"),
        }
        self._keys[key.lower()] = (self._clock(), out)
        return out

    def key_value_report(
        self,
        key: str,
        start: date,
        end: date,
        metrics: list[str] | None = None,
        filters: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        """Totals per value of one key-value key (the key must be a custom dimension).

        Rows are ``{"value": …, <GAM metric>: …}``. If GAM rejects ad requests with this
        breakdown, the report is run again without them and a note says so.
        """
        self._ensure_network()
        k = self.custom_key(key)
        if k["reportable_type"] != "CUSTOM_DIMENSION":
            raise ConnectorError(
                f"GAM key {k['name']!r} is not reportable as a custom dimension (reporting is "
                f"{k['reportable_type']}). In GAM: Inventory → Key-values → edit the key → "
                "Reporting → Custom dimension. GAM only collects it from then on."
            )
        mets = list(metrics or SUPPLY_METRICS)
        flt = [self._filter(d, v) for d, v in (filters or {}).items()]
        notes: list[str] = []

        def run(m: list[str]) -> tuple[list[dict[str, Any]], bool]:
            return self._run(self._definition(start, end, [KEY_VALUE_DIM], m, flt, [k["id"]]))

        try:
            raw, cached = run(mets)
        except ConnectorError as exc:
            if "HTTP 400" not in str(exc) or "AD_REQUESTS" not in mets:
                raise
            mets = [m for m in mets if m != "AD_REQUESTS"]
            raw, cached = run(mets)
            notes.append(
                "GAM would not report ad requests by this key, so fill rate is not available."
            )
        rows = [{"value": str(r.get(KEY_VALUE_DIM, ""))} | {m: r.get(m) for m in mets} for r in raw]
        return {
            "key": k,
            "rows": rows,
            "metrics": mets,
            "currency": self.currency,
            "timezone": self.timezone,
            "cached": cached,
            "notes": notes,
        }

    # ------------------------------------------------------------------ writes
    def forget_objects(self) -> None:
        """Drop cached orders, line items and creatives so the next read sees a write."""
        self._objects.clear()
        self._lines.clear()

    def preview_write(self, action: WriteAction) -> WriteDiff:
        self._ensure_network()
        warn = (
            "This changes a live GAM network. New orders and line items start as drafts; "
            "nothing serves until the order is approved in GAM."
            if self.allow_writes
            else "Writes are off for this connector: this diff shows what would change, but "
            "OpenAds will not apply it."
        )
        if action.kind == "create":
            new = [Entity.model_validate(x) for x in action.params.get("entities", [])]
            changes = [
                FieldChange(
                    field=f"create {e.type.value} {e.id}",
                    before=None,
                    after={"name": e.name, "parent_id": e.parent_id} | e.attributes,
                )
                for e in new
            ]
            label = str(action.params.get("label") or f"{len(new)} new entities")
        elif action.kind in ("update", "set_status"):
            updates = action.params.get("updates") or [
                {"entity_id": action.entity_id, "field": "status", "value": action.params["status"]}
            ]
            changes = []
            for u in updates:
                e = self.entity(str(u["entity_id"]))
                if e is None:
                    raise ConnectorError(f"no GAM entity {u['entity_id']!r}")
                f = str(u["field"])
                before = (
                    e.attributes.get(f.split(".", 1)[1])
                    if f.startswith("attributes.")
                    else getattr(e, f, None)
                )
                changes.append(FieldChange(field=f"{e.id}.{f}", before=before, after=u["value"]))
            label = str(action.params.get("label") or f"{len(changes)} change(s)")
        else:
            raise UnsupportedError(f"GAM does not support {action.kind}")
        return WriteDiff(
            action=action,
            entity_name=label,
            changes=changes,
            warnings=[*list(action.params.get("warnings") or []), warn],
        )

    def apply_write(self, action: WriteAction) -> WriteDiff:
        if not self.allow_writes:
            raise UnsupportedError(
                "Writes are off for this GAM connector (set OPENADS_ENABLE_WRITES=1 to allow "
                "them). The dry-run diff lists every field."
            )
        from openads_gam.live_writes import apply

        return apply(self, action)
