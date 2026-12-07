"""Guarded creation and bulk edits for GAM (OpenAds GAM module G6).

Nothing here changes an ad server by itself. Each function builds a ``WriteAction`` (with
deterministic ids, so a dry run and its apply describe exactly the same change) and hands it to
the core ``WriteGuard``: writes must be enabled, the first call is a dry run with a diff, and
applying needs the confirm token from that dry run.
"""

from __future__ import annotations

import zlib
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from openads_core.connectors.base import Connector, ConnectorError
from openads_core.model import Entity, EntityType, Platform, WriteAction
from pydantic import BaseModel, Field, field_validator

from openads_gam import qa

MAX_LINES_PER_ORDER = 450  # GAM system limit
DELIVERY_RATES = ("EVENLY", "FRONTLOADED", "AS_FAST_AS_POSSIBLE")
LINE_TYPES = tuple(qa.TYPE_PRIORITY)
DIFF_PREVIEW = 12  # changes shown in a large dry run; the token still covers all of them

# Prebid.js built-in price granularities: (increment, cap) ranges, lowest first.
# https://docs.prebid.org/adops/price-granularity.html
GRANULARITIES: dict[str, list[tuple[str, str]]] = {
    "low": [("0.50", "5.00")],
    "medium": [("0.10", "20.00")],
    "high": [("0.01", "20.00")],
    "auto": [("0.05", "5.00"), ("0.10", "10.00"), ("0.50", "20.00")],
    "dense": [("0.01", "3.00"), ("0.05", "8.00"), ("0.50", "20.00")],
}

# Prebid Universal Creative, as in Prebid's GAM step-by-step guide. ``{s}`` is the key suffix
# ("" for top-bid keys, "_bidder" for send-all-bids keys). Check the current snippet before
# going live: https://docs.prebid.org/adops/gam-creative-banner-sbs.html
PUC_SNIPPET = """<script src="https://cdn.jsdelivr.net/npm/prebid-universal-creative@latest/dist/%%PATTERN:hb_format{s}%%.js"></script>
<script>
  var ucTagData = {{}};
  ucTagData.adServerDomain = "";
  ucTagData.pubUrl = "%%PATTERN:url%%";
  ucTagData.adId = "%%PATTERN:hb_adid{s}%%";
  ucTagData.cacheHost = "%%PATTERN:hb_cache_host{s}%%";
  ucTagData.cachePath = "%%PATTERN:hb_cache_path{s}%%";
  ucTagData.uuid = "%%PATTERN:hb_cache_id{s}%%";
  ucTagData.mediaType = "%%PATTERN:hb_format{s}%%";
  ucTagData.env = "%%PATTERN:hb_env{s}%%";
  ucTagData.size = "%%PATTERN:hb_size{s}%%";
  ucTagData.hbPb = "%%PATTERN:hb_pb{s}%%";
  try {{ ucTag.renderAd(document, ucTagData); }} catch (e) {{ console.log(e); }}
</script>"""


def _id(prefix: str, *parts: object) -> str:
    return f"{prefix}-{zlib.crc32('|'.join(map(str, parts)).encode()):08x}"


def _guarded(
    rt_guard: Any,
    c: Connector,
    kind: str,
    entity_id: str,
    params: dict[str, Any],
    dry_run: bool,
    confirm_token: str | None,
) -> dict[str, Any]:
    action = WriteAction(
        platform=Platform.GAM,
        account_id=c.account_id,
        kind=kind,
        entity_id=entity_id,
        params=params,
    )
    out: dict[str, Any] = rt_guard.run(c, action, dry_run=dry_run, confirm_token=confirm_token)
    changes = out.get("diff", {}).get("changes", [])
    if len(changes) > DIFF_PREVIEW:
        out["diff"]["changes"] = changes[:DIFF_PREVIEW]
        out["diff"]["changes_total"] = len(changes)
        out["diff"]["note"] = (
            f"Showing {DIFF_PREVIEW} of {len(changes)} changes; the confirm token covers all."
        )
    return out


def _resolve_units(c: Connector, refs: list[str]) -> list[str]:
    units = c.entities(EntityType.AD_UNIT)
    out = []
    for ref in refs:
        hit = next((u for u in units if ref in (u.id, u.name)), None)
        if hit is None:
            close = [u.name for u in units if ref.lower() in u.name.lower()][:5]
            raise ConnectorError(
                f"unknown ad unit {ref!r}" + (f"; did you mean {close}?" if close else "")
            )
        out.append(hit.id)
    return out


def _order(c: Connector, ref: str) -> Entity:
    e = c.entity(ref)
    if e is None:
        e = next((o for o in c.entities(EntityType.ORDER) if o.name.lower() == ref.lower()), None)
    if e is None or e.type != EntityType.ORDER:
        raise ConnectorError(f"no GAM order {ref!r}; create it with gam_create_order first")
    return e


def _advertiser_entities(c: Connector, advertiser: str) -> list[dict[str, Any]]:
    """The advertiser to create alongside an order, or nothing if it already exists."""
    known = {str(o.attributes.get("advertiser", "")).lower() for o in c.entities(EntityType.ORDER)}
    known |= {a.name.lower() for a in c.entities(EntityType.ADVERTISER)}
    if advertiser.lower() in known:
        return []
    return [
        Entity(
            id=_id("adv", advertiser.lower()),
            platform=Platform.GAM,
            type=EntityType.ADVERTISER,
            name=advertiser,
            attributes={"company_type": "ADVERTISER"},
        ).model_dump(mode="json")
    ]


def _at(c: Connector, d: date, end: bool = False) -> str:
    t = time(23, 59) if end else time(0, 0)
    return datetime.combine(d, t, ZoneInfo(c.timezone)).isoformat()


# --------------------------------------------------------------------------- orders


def create_order(
    guard: Any,
    c: Connector,
    name: str,
    advertiser: str,
    trafficker: str = "",
    notes: str = "",
    dry_run: bool = True,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    name, advertiser = name.strip(), advertiser.strip()
    if not name or not advertiser:
        raise ConnectorError("an order needs a name and an advertiser")
    orders = c.entities(EntityType.ORDER)
    if any(o.name.lower() == name.lower() for o in orders):
        raise ConnectorError(f"an order named {name!r} already exists")
    entities = _advertiser_entities(c, advertiser)
    warnings = []
    if entities:
        warnings.append(f"advertiser {advertiser!r} is new and will be created too")
    oid = _id("ord", name.lower())
    entities.append(
        Entity(
            id=oid,
            platform=Platform.GAM,
            type=EntityType.ORDER,
            name=name,
            status="draft",
            attributes={"advertiser": advertiser, "trafficker": trafficker, "notes": notes},
        ).model_dump(mode="json")
    )
    return _guarded(
        guard,
        c,
        "create",
        oid,
        {"entities": entities, "label": f"order {name}", "warnings": warnings},
        dry_run,
        confirm_token,
    )


# --------------------------------------------------------------------------- line items


class LineItemSpec(BaseModel):
    """One line item to create. Dates are in the network time zone."""

    name: str
    start_date: date
    end_date: date
    goal_impressions: int | None = None
    cpm: float = Field(ge=0)
    line_item_type: str = "STANDARD"
    priority: int | None = None
    ad_units: list[str] = Field(default_factory=list)
    sizes: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    frequency_cap: str | None = None
    delivery_rate_type: str = "EVENLY"
    key_values: dict[str, list[str]] = Field(default_factory=dict)
    creatives: list[str] = Field(default_factory=list)

    @field_validator("line_item_type", "delivery_rate_type")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper().replace(" ", "_")


def specs_from_io(io_text: str, ad_units: list[str]) -> list[LineItemSpec]:
    specs = []
    for row in qa.read_io(io_text):
        if not row.get("line_name"):
            raise ConnectorError("creating from an IO needs a line name column")
        missing = [f for f in ("start_date", "end_date", "cpm") if not row.get(f)]
        if missing:
            raise ConnectorError(f"IO line {row['line_name']!r} is missing {missing}")
        goal = row.get("goal_impressions")
        specs.append(
            LineItemSpec(
                name=row["line_name"],
                start_date=date.fromisoformat(row["start_date"]),
                end_date=date.fromisoformat(row["end_date"]),
                goal_impressions=int(float(goal.replace(",", ""))) if goal else None,
                cpm=float(row["cpm"].replace("$", "")),
                line_item_type=qa.IO_TYPES.get(row.get("priority", "").lower(), "STANDARD"),
                ad_units=ad_units,
                sizes=sorted(qa._split(row.get("sizes", ""))),
                countries=sorted(qa._countries(row.get("geo", ""))),
                frequency_cap=row.get("frequency_cap") or None,
            )
        )
    return specs


def create_line_items(
    guard: Any,
    c: Connector,
    order_ref: str,
    specs: list[LineItemSpec],
    as_of: date,
    dry_run: bool = True,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    if not specs:
        raise ConnectorError("give at least one line item (line_items or io)")
    order = _order(c, order_ref)
    siblings = [e for e in c.entities(EntityType.LINE_ITEM) if e.parent_id == order.id]
    if len(siblings) + len(specs) > MAX_LINES_PER_ORDER:
        raise ConnectorError(
            f"order would have {len(siblings) + len(specs)} line items; GAM allows "
            f"{MAX_LINES_PER_ORDER} per order"
        )
    taken = {e.name.lower() for e in siblings}
    names = [s.name.lower() for s in specs]
    dupes = sorted({n for n in names if names.count(n) > 1 or n in taken})
    if dupes:
        raise ConnectorError(f"line item names already used in this order: {dupes}")

    entities: list[dict[str, Any]] = []
    warnings: list[str] = []
    for s in specs:
        if s.line_item_type not in LINE_TYPES:
            raise ConnectorError(f"{s.name}: line_item_type must be one of {LINE_TYPES}")
        if s.delivery_rate_type not in DELIVERY_RATES:
            raise ConnectorError(f"{s.name}: delivery_rate_type must be one of {DELIVERY_RATES}")
        if s.end_date < s.start_date:
            raise ConnectorError(f"{s.name}: end_date is before start_date")
        if not s.ad_units:
            raise ConnectorError(f"{s.name}: give at least one ad unit to target")
        if s.start_date <= as_of:
            warnings.append(f"{s.name}: start date {s.start_date} is not in the future")
        lo, _hi = qa.TYPE_PRIORITY[s.line_item_type]
        attrs: dict[str, Any] = {
            "line_item_type": s.line_item_type,
            "priority": s.priority if s.priority is not None else (8 if lo == 6 else lo),
            "kind": "house" if s.line_item_type == "HOUSE" else "direct",
            "demand_channel": "House" if s.line_item_type == "HOUSE" else "Ad server",
            "demand_partner": "House" if s.line_item_type == "HOUSE" else "Direct",
            "targeted_units": _resolve_units(c, s.ad_units),
            "countries": [x.upper() for x in s.countries] or ["ALL"],
            "sizes": s.sizes,
            "rate": {"amount": s.cpm, "currency": c.currency, "type": "CPM"},
            "start": _at(c, s.start_date),
            "end": _at(c, s.end_date, end=True),
            "goal_impressions": s.goal_impressions,
            "delivery_rate_type": s.delivery_rate_type,
            "creatives": s.creatives,
        }
        if s.frequency_cap:
            attrs["frequency_cap"] = s.frequency_cap
        if s.key_values:
            attrs["key_values"] = s.key_values
        ent = Entity(
            id=_id("li", order.id, s.name.lower()),
            platform=Platform.GAM,
            type=EntityType.LINE_ITEM,
            name=s.name,
            status="draft",
            parent_id=order.id,
            attributes=attrs,
        )
        # Pre-flight trafficking QA on the line as it would be created.
        for issue in qa.check_line(c, ent, as_of):
            if issue["check"] == "not_delivering":
                continue
            warnings.append(f"{s.name}: {issue['check']} ({issue['severity']}): {issue['finding']}")
        entities.append(ent.model_dump(mode="json"))
    return _guarded(
        guard,
        c,
        "create",
        order.id,
        {
            "entities": entities,
            "label": f"{len(entities)} line item(s) in {order.name}",
            "warnings": warnings,
        },
        dry_run,
        confirm_token,
    )


# --------------------------------------------------------------------------- Prebid


def price_buckets(granularity: str, custom: list[dict[str, float]] | None = None) -> list[str]:
    """Every hb_pb value for a Prebid price granularity, including the 0.00 bucket."""
    if granularity == "custom":
        if not custom:
            raise ConnectorError("custom granularity needs ranges: [{increment, max}, …]")
        ranges = [(str(r["increment"]), str(r["max"])) for r in custom]
    elif granularity in GRANULARITIES:
        ranges = GRANULARITIES[granularity]
    else:
        raise ConnectorError(f"granularity must be one of {[*GRANULARITIES, 'custom']}")
    out = ["0.00"]
    price = Decimal("0")
    for inc_s, cap_s in ranges:
        inc, cap = Decimal(inc_s), Decimal(cap_s)
        if inc <= 0 or cap <= price:
            raise ConnectorError("each range needs a positive increment and a higher max")
        while price + inc <= cap:
            price += inc
            out.append(f"{price:.2f}")
    return out


def create_prebid_line_items(
    guard: Any,
    c: Connector,
    bidder: str,
    granularity: str,
    ad_units: list[str],
    sizes: list[str],
    custom: list[dict[str, float]] | None = None,
    order_prefix: str = "Prebid",
    dry_run: bool = True,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    if not sizes:
        raise ConnectorError("give the creative sizes the Prebid ad units use (e.g. 300x250)")
    unit_ids = _resolve_units(c, ad_units)
    top = bidder.strip().lower() in ("", "all", "top", "top bid")
    label = "top bid" if top else bidder.strip()
    suffix = "" if top else "_" + bidder.strip().lower().replace(" ", "")
    key = ("hb_pb" + suffix)[:20]  # GAM key names: 20 characters max (Prebid truncates too)
    buckets = price_buckets(granularity, custom)
    chunks = [
        buckets[i : i + MAX_LINES_PER_ORDER] for i in range(0, len(buckets), MAX_LINES_PER_ORDER)
    ]
    existing_orders = {o.name.lower() for o in c.entities(EntityType.ORDER)}
    entities: list[dict[str, Any]] = []
    warnings = [
        f"{len(buckets)} line items for {label}, key {key}, across {len(chunks)} order(s)",
        "Check the Prebid Universal Creative snippet against Prebid's current docs before "
        "activating.",
    ]
    if len(key) < len("hb_pb" + suffix):
        warnings.append(f"key name truncated to 20 characters: {key}")

    creative_ids = []
    for size in sizes:
        cid = _id("cr-puc", size, suffix)
        creative_ids.append(cid)
        if c.entity(cid) is None:
            entities.append(
                Entity(
                    id=cid,
                    platform=Platform.GAM,
                    type=EntityType.CREATIVE,
                    name=f"Prebid Universal Creative {size}{suffix}",
                    status="approved",
                    attributes={
                        "size": size,
                        "advertiser": "Prebid",
                        "creative_type": "THIRD_PARTY",
                        "snippet": PUC_SNIPPET.format(s=suffix),
                        "safe_frame_compatible": True,
                    },
                ).model_dump(mode="json")
            )

    entities += _advertiser_entities(c, "Prebid")

    for n, chunk in enumerate(chunks, start=1):
        oname = f"{order_prefix} – {label} – {granularity}"
        if len(chunks) > 1:
            oname += f" – {n} of {len(chunks)}"
        if oname.lower() in existing_orders:
            raise ConnectorError(
                f"order {oname!r} already exists; Prebid lines may already be set up"
            )
        oid = _id("ord", oname.lower())
        entities.append(
            Entity(
                id=oid,
                platform=Platform.GAM,
                type=EntityType.ORDER,
                name=oname,
                status="draft",
                attributes={"advertiser": "Prebid", "notes": f"{granularity} price buckets"},
            ).model_dump(mode="json")
        )
        for price in chunk:
            entities.append(
                Entity(
                    id=_id("li-pb", oid, price),
                    platform=Platform.GAM,
                    type=EntityType.LINE_ITEM,
                    name=f"Prebid – {label} – {price}",
                    status="draft",
                    parent_id=oid,
                    attributes={
                        "line_item_type": "PRICE_PRIORITY",
                        "priority": 12,
                        "kind": "programmatic",
                        "demand_channel": "Header bidding",
                        "demand_partner": label,
                        "rate": {"amount": float(price), "currency": c.currency, "type": "CPM"},
                        "key_values": {key: [price]},
                        "targeted_units": unit_ids,
                        "countries": ["ALL"],
                        "sizes": sizes,
                        "creatives": creative_ids,
                        "delivery_rate_type": "EVENLY",
                        "unlimited": True,
                    },
                ).model_dump(mode="json")
            )
    out = _guarded(
        guard,
        c,
        "create",
        _id("prebid", key, granularity),
        {
            "entities": entities,
            "label": f"Prebid {granularity} line items for {label}",
            "warnings": warnings,
        },
        dry_run,
        confirm_token,
    )
    out["plan"] = {
        "key": key,
        "line_items": len(buckets),
        "orders": len(chunks),
        "first_buckets": buckets[:5],
        "last_bucket": buckets[-1],
    }
    return out


# --------------------------------------------------------------------------- bulk update


def bulk_update_line_items(
    guard: Any,
    c: Connector,
    refs: list[str] | None,
    search: str | None,
    changes: dict[str, Any],
    dry_run: bool = True,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    changes = {k: v for k, v in changes.items() if v is not None}
    if not changes:
        raise ConnectorError("give at least one change (end_date, extend_days, goal, cpm, …)")
    if "end_date" in changes and "extend_days" in changes:
        raise ConnectorError("use end_date or extend_days, not both")
    lines: list[Entity] = []
    for ref in refs or []:
        e = c.entity(ref) or next(
            (x for x in c.entities(EntityType.LINE_ITEM) if x.name.lower() == ref.lower()), None
        )
        if e is None or e.type != EntityType.LINE_ITEM:
            raise ConnectorError(f"no GAM line item {ref!r}")
        lines.append(e)
    if search:
        lines += [e for e in c.entities(EntityType.LINE_ITEM, search=search) if e not in lines]
    if not lines:
        raise ConnectorError("no line items matched")

    updates: list[dict[str, Any]] = []
    warnings: list[str] = []
    for e in lines:
        a = e.attributes

        def put(field: str, value: Any, e: Entity = e) -> None:
            updates.append({"entity_id": e.id, "field": field, "value": value})

        start = date.fromisoformat(str(a["start"])[:10]) if a.get("start") else None
        new_end: date | None = None
        if "end_date" in changes:
            new_end = date.fromisoformat(str(changes["end_date"]))
        elif "extend_days" in changes:
            if not a.get("end"):
                raise ConnectorError(f"{e.id} has no end date to extend")
            new_end = date.fromisoformat(str(a["end"])[:10]) + timedelta(
                days=int(changes["extend_days"])
            )
        if new_end is not None:
            if start and new_end < start:
                raise ConnectorError(f"{e.id}: new end {new_end} is before its start {start}")
            put("attributes.end", _at(c, new_end, end=True))
        if "goal_impressions" in changes:
            goal = int(changes["goal_impressions"])
            if goal <= 0:
                raise ConnectorError("goal_impressions must be positive")
            put("attributes.goal_impressions", goal)
        if "cpm" in changes:
            cpm = float(changes["cpm"])
            if cpm < 0:
                raise ConnectorError("cpm cannot be negative")
            put("attributes.rate", {**(a.get("rate") or {}), "amount": cpm})
            warnings.append(f"{e.id}: rate change affects billing for future impressions")
        if "priority" in changes:
            prio = int(changes["priority"])
            lt = str(a.get("line_item_type") or "")
            if lt in qa.TYPE_PRIORITY:
                lo, hi = qa.TYPE_PRIORITY[lt]
                if not lo <= prio <= hi:
                    warnings.append(f"{e.id}: priority {prio} is unusual for {lt} ({lo}–{hi})")
            put("attributes.priority", prio)
        if "frequency_cap" in changes:
            put("attributes.frequency_cap", str(changes["frequency_cap"]))
        if "delivery_rate_type" in changes:
            rate = str(changes["delivery_rate_type"]).upper()
            if rate not in DELIVERY_RATES:
                raise ConnectorError(f"delivery_rate_type must be one of {DELIVERY_RATES}")
            put("attributes.delivery_rate_type", rate)
        if "status" in changes:
            status = str(changes["status"]).lower()
            if status not in ("active", "paused"):
                raise ConnectorError("status must be active or paused")
            put("status", status)
    return _guarded(
        guard,
        c,
        "update",
        "bulk:" + ",".join(sorted(e.id for e in lines))[:200],
        {
            "updates": updates,
            "label": f"{len(lines)} line item(s)",
            "warnings": warnings,
        },
        dry_run,
        confirm_token,
    )
