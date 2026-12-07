"""Applying guarded writes to a live GAM network through the Ad Manager REST API.

Nothing here runs by itself. ``GamLiveConnector.apply_write`` calls :func:`apply` only after the
core ``WriteGuard`` has checked that writes are enabled and that the confirm token matches the
dry run, and the connector refuses every write route unless it was built with
``allow_writes=True``.

What is supported:

* ``create``: advertisers (companies), third-party creatives, orders and line items, with the
  line items' creatives attached. New orders and line items start as drafts; nothing serves
  until the order is approved in GAM.
* ``update``: end date, impression goal, rate, priority, frequency cap and delivery pace of line
  items, plus pause and resume.
* ``set_status``: pause or resume one line item.

GAM applies each request as a unit, but a large change is several requests. If one fails part
way, the error lists what was already created so nothing is left unaccounted for.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from openads_core.connectors.base import ConnectorError, UnsupportedError
from openads_core.model import Entity, EntityType, FieldChange, WriteAction, WriteDiff

if TYPE_CHECKING:
    from openads_gam.live import GamLiveConnector

BATCH = 100  # GAM's limit for batchCreate / batchUpdate requests

# Non-GET routes a write-enabled connector may call. Everything else stays refused.
WRITE_ROUTES = (
    re.compile(r"^POST networks/\d+/companies$"),
    re.compile(r"^POST networks/\d+/creatives$"),
    re.compile(r"^POST networks/\d+/orders:batchCreate$"),
    re.compile(r"^POST networks/\d+/lineItems:(batchCreate|batchUpdate|batchPause|batchResume)$"),
    re.compile(r"^POST networks/\d+/lineItems/\d+/creatives$"),
    re.compile(r"^POST networks/\d+/customTargetingKeys$"),
    re.compile(r"^POST networks/\d+/customTargetingValues:batchCreate$"),
)

# Line item types whose goal is a share of impressions per day, not a lifetime total.
PERCENT_GOAL_TYPES = ("SPONSORSHIP", "NETWORK", "HOUSE")
_CAP = re.compile(
    r"^\s*(\d+)\s*(?:per|/|every)\s*(?:user\s*(?:per|/)\s*)?(\d+)?\s*"
    r"(minute|hour|day|week|month|lifetime|pod|stream)s?\s*$",
    re.I,
)
_SIZE = re.compile(r"^\s*(\d+)\s*x\s*(\d+)\s*(v?)\s*$", re.I)


# --------------------------------------------------------------------------- value mapping


def to_money(amount: Any, currency: str) -> dict[str, Any]:
    """``4.5`` → ``google.type.Money`` (whole units as a string, the rest in nanos)."""
    d = Decimal(str(amount))
    if d < 0:
        raise ConnectorError("a rate cannot be negative")
    units = int(d)
    return {
        "currencyCode": currency,
        "units": str(units),
        "nanos": int(((d - units) * Decimal(10**9)).to_integral_value()),
    }


def to_frequency_caps(text: str) -> list[dict[str, str]]:
    """``"3 per day"`` or ``"2 per 7 days; 1 per hour"`` → GAM frequency caps."""
    caps = []
    for part in re.split(r"[;,]", text):
        if not part.strip():
            continue
        m = _CAP.match(part)
        if m is None:
            raise ConnectorError(
                f"cannot read frequency cap {part.strip()!r}; write it like '3 per day' "
                "or '2 per 7 days'"
            )
        caps.append(
            {
                "maxImpressions": m.group(1),
                "timeAmount": m.group(2) or "1",
                "timeUnit": m.group(3).upper(),
            }
        )
    return caps


def to_placeholders(sizes: list[str]) -> tuple[list[dict[str, Any]], bool]:
    """``["300x250", "640x480v"]`` → creative placeholders, and whether any size is video."""
    out, video = [], False
    for s in sizes:
        m = _SIZE.match(str(s))
        if m is None:
            raise ConnectorError(f"cannot read creative size {s!r}; write it like '300x250'")
        video = video or bool(m.group(3))
        out.append(
            {"size": {"width": int(m.group(1)), "height": int(m.group(2)), "sizeType": "PIXEL"}}
        )
    return out, video


def _chunks(items: list[Any], n: int = BATCH) -> list[list[Any]]:
    return [items[i : i + n] for i in range(0, len(items), n)]


def _raw_id(entity_id: str) -> str:
    return entity_id.partition("-")[2] or entity_id


# --------------------------------------------------------------------------- the applier


class _Applier:
    """One apply. Remembers what it created so a failure can say what is already in GAM."""

    def __init__(self, c: GamLiveConnector) -> None:
        self.c = c
        self.done: list[FieldChange] = []
        self.names: dict[str, str] = {}  # dry-run id → GAM resource name
        self._companies: dict[str, str] | None = None
        self._geo: dict[str, str] = {}
        self._keys: dict[str, tuple[str, dict[str, str]]] = {}
        self._me: str | None = None

    # -- lookups ----------------------------------------------------------------------
    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.c._request("POST", f"{self.c.parent}/{path}", body=body)

    def companies(self) -> dict[str, str]:
        if self._companies is None:
            self._companies = {
                str(x.get("displayName", "")).lower(): str(x["name"])
                for x in self.c._list("companies", "companies")
            }
        return self._companies

    def me(self) -> str:
        if self._me is None:
            self._me = str(self.c._request("GET", f"{self.c.parent}/users/me")["name"])
        return self._me

    def user(self, ref: str) -> str:
        """A trafficker given as an email, or the API user when none is given."""
        ref = ref.strip()
        if not ref:
            return self.me()
        if "@" not in ref:
            raise ConnectorError(
                f"trafficker {ref!r} must be the user's email address in GAM "
                "(leave it empty to use the API user)"
            )
        hit = self.c._list("users", "users", {"filter": f'email = "{ref}"'})
        if not hit:
            raise ConnectorError(f"no GAM user with email {ref!r}")
        return str(hit[0]["name"])

    def geo(self, country: str) -> str:
        if country not in self._geo:
            hit = self.c._list(
                "geoTargets",
                "geoTargets",
                {"filter": f'regionCode = "{country}" AND type = "COUNTRY"'},
            )
            if not hit:
                raise ConnectorError(f"GAM has no country geo target for {country!r}")
            self._geo[country] = str(hit[0]["name"])
        return self._geo[country]

    def key_values(self, key: str, values: list[str]) -> tuple[str, list[str]]:
        """Resource names for a key and its values, creating whichever do not exist yet."""
        if key not in self._keys:
            hit = self.c._list(
                "customTargetingKeys",
                "customTargetingKeys",
                {"filter": f'adTagName = "{key}"'},
            )
            if hit:
                kname = str(hit[0]["name"])
            else:
                made = self._post(
                    "customTargetingKeys",
                    {"adTagName": key, "type": "PREDEFINED", "reportableType": "OFF"},
                )
                kname = str(made["name"])
                self.done.append(
                    FieldChange(field=f"create key {key}", before=None, after={"name": key})
                )
            known = {
                str(v.get("adTagName")): str(v["name"])
                for v in self.c._list(
                    "customTargetingValues",
                    "customTargetingValues",
                    {"filter": f'customTargetingKey = "{kname}"'},
                )
            }
            self._keys[key] = (kname, known)
        kname, known = self._keys[key]
        missing = [v for v in values if v not in known]
        for chunk in _chunks(missing):
            made = self._post(
                "customTargetingValues:batchCreate",
                {
                    "requests": [
                        {
                            "parent": self.c.parent,
                            "customTargetingValue": {
                                "customTargetingKey": kname,
                                "adTagName": v,
                                "matchType": "EXACT",
                            },
                        }
                        for v in chunk
                    ]
                },
            )
            for v in made.get("customTargetingValues") or []:
                known[str(v.get("adTagName"))] = str(v["name"])
        if missing:
            self.done.append(
                FieldChange(
                    field=f"create {len(missing)} value(s) for key {key}",
                    before=None,
                    after={"values": missing[:5]},
                )
            )
        return kname, [known[v] for v in values]

    def resource(self, et: EntityType, entity_id: str, collection: str) -> str:
        if entity_id in self.names:
            return self.names[entity_id]
        raw = _raw_id(entity_id)
        if not raw.isdigit():
            raise ConnectorError(f"{et.value} {entity_id!r} does not exist in GAM")
        return f"{self.c.parent}/{collection}/{raw}"

    def _created(self, et: EntityType, dry_id: str, raw: dict[str, Any]) -> None:
        self.names[dry_id] = str(raw["name"])
        real = self.c._oid(et, str(raw["name"]).rsplit("/", 1)[-1])
        self.done.append(
            FieldChange(
                field=f"create {et.value} {real}",
                before=None,
                after={"name": raw.get("displayName")},
            )
        )

    # -- create -----------------------------------------------------------------------
    def create(self, entities: list[Entity]) -> None:
        by_type: dict[EntityType, list[Entity]] = {}
        for e in entities:
            by_type.setdefault(e.type, []).append(e)
        unknown = set(by_type) - {
            EntityType.ADVERTISER,
            EntityType.CREATIVE,
            EntityType.ORDER,
            EntityType.LINE_ITEM,
        }
        if unknown:
            raise UnsupportedError(
                "live GAM cannot create " + ", ".join(sorted(t.value for t in unknown))
            )
        # Resolve everything that can fail on permissions or missing objects before creating
        # anything, so a refusal leaves the network untouched.
        wanted: dict[str, list[str]] = {}
        for e in by_type.get(EntityType.LINE_ITEM, []):
            a = e.attributes
            for u in a.get("targeted_units") or []:
                self.resource(EntityType.AD_UNIT, str(u), "adUnits")
            for x in a.get("countries") or []:
                if str(x).upper() != "ALL":
                    self.geo(str(x).upper())
            for key, values in (a.get("key_values") or {}).items():
                seen = wanted.setdefault(str(key), [])
                seen += [str(v) for v in values if str(v) not in seen]
            to_placeholders([str(s) for s in a.get("sizes") or []])
            if a.get("frequency_cap"):
                to_frequency_caps(str(a["frequency_cap"]))
        for key, values in wanted.items():  # one batch per key, not one request per line
            self.key_values(key, values)
        for e in by_type.get(EntityType.ADVERTISER, []):
            self._advertiser(e)
        for e in by_type.get(EntityType.CREATIVE, []):
            self._creative(e, by_type.get(EntityType.ADVERTISER, []))
        self._orders(by_type.get(EntityType.ORDER, []))
        self._lines(by_type.get(EntityType.LINE_ITEM, []))

    def _advertiser(self, e: Entity) -> None:
        known = self.companies()
        if e.name.lower() in known:
            self.names[e.id] = known[e.name.lower()]
            return
        raw = self._post(
            "companies",
            {
                "displayName": e.name,
                "type": str(e.attributes.get("company_type") or "ADVERTISER"),
            },
        )
        known[e.name.lower()] = str(raw["name"])
        self._created(EntityType.ADVERTISER, e.id, raw)

    def _company(self, name: str) -> str:
        hit = self.companies().get(name.strip().lower())
        if hit is None:
            raise ConnectorError(f"advertiser {name!r} does not exist in GAM")
        return hit

    def _creative(self, e: Entity, new_advertisers: list[Entity]) -> None:
        a = e.attributes
        advertiser = str(a.get("advertiser") or "")
        if not advertiser and len(new_advertisers) == 1:
            advertiser = new_advertisers[0].name
        if not advertiser:
            raise ConnectorError(f"creative {e.name!r} needs an advertiser")
        if not a.get("snippet"):
            raise UnsupportedError(
                f"creative {e.name!r}: live GAM creation supports third-party (snippet) "
                "creatives only; upload other creatives in the GAM UI"
            )
        sizes, _video = to_placeholders([str(a.get("size") or "")])
        raw = self._post(
            "creatives",
            {
                "displayName": e.name,
                "advertiser": self._company(advertiser),
                "size": sizes[0]["size"],
                "thirdPartyCreative": {
                    "snippet": str(a["snippet"]),
                    "safeFrameCompatible": bool(a.get("safe_frame_compatible", True)),
                    "destinationUrlType": "NONE",
                },
            },
        )
        self._created(EntityType.CREATIVE, e.id, raw)

    def _orders(self, orders: list[Entity]) -> None:
        for chunk in _chunks(orders):
            body = []
            for e in chunk:
                a = e.attributes
                order: dict[str, Any] = {
                    "displayName": e.name,
                    "advertiser": self._company(str(a.get("advertiser") or "")),
                    "trafficker": self.user(str(a.get("trafficker") or "")),
                }
                if a.get("notes"):
                    order["notes"] = str(a["notes"])
                body.append({"parent": self.c.parent, "order": order})
            made = self._post("orders:batchCreate", {"requests": body}).get("orders") or []
            self._match(EntityType.ORDER, chunk, made)

    def _match(self, et: EntityType, sent: list[Entity], made: list[dict[str, Any]]) -> None:
        if len(made) != len(sent):
            raise ConnectorError(
                f"GAM created {len(made)} of {len(sent)} {et.value}(s); check the network"
            )
        for e, raw in zip(sent, made, strict=True):
            self._created(et, e.id, raw)

    def line_body(self, e: Entity) -> dict[str, Any]:
        a = e.attributes
        lt = str(a.get("line_item_type") or "STANDARD")
        rate = a.get("rate") or {}
        sizes, video = to_placeholders([str(s) for s in a.get("sizes") or []])
        if not sizes:
            raise ConnectorError(f"{e.name}: a line item needs at least one creative size")
        units = [str(u) for u in a.get("targeted_units") or []]
        if not units:
            raise ConnectorError(f"{e.name}: a line item needs at least one ad unit")
        targeting: dict[str, Any] = {
            "inventoryTargeting": {
                "targetedAdUnits": [
                    {
                        "adUnit": self.resource(EntityType.AD_UNIT, u, "adUnits"),
                        "includeDescendants": True,
                    }
                    for u in units
                ]
            }
        }
        if video:  # GAM requires the request platform on video line items
            targeting["requestPlatformTargeting"] = {"requestPlatforms": ["VIDEO_PLAYER"]}
        countries = [str(x).upper() for x in a.get("countries") or [] if str(x).upper() != "ALL"]
        if countries:
            targeting["geoTargeting"] = {"targetedGeos": [self.geo(x) for x in countries]}
        literals = []
        for key, values in (a.get("key_values") or {}).items():
            kname, vnames = self.key_values(str(key), [str(v) for v in values])
            literals.append({"customTargetingKey": kname, "customTargetingValues": vnames})
        if literals:
            targeting["customTargeting"] = {
                "customTargetingClauses": [{"customTargetingLiterals": literals}]
            }
        body: dict[str, Any] = {
            "order": self.resource(EntityType.ORDER, str(e.parent_id), "orders"),
            "displayName": e.name,
            "lineItemType": lt,
            "costType": str(rate.get("type") or "CPM"),
            "rate": to_money(rate.get("amount") or 0, str(rate.get("currency") or self.c.currency)),
            "creativeRotationType": "EVENLY",
            "deliveryRateType": str(a.get("delivery_rate_type") or "EVENLY"),
            "creativePlaceholders": sizes,
            "environmentType": "VIDEO_PLAYER" if video else "BROWSER",
            "targeting": targeting,
            # GAM wants a start in the future; a line with no start begins in a few minutes.
            "startTime": str(a.get("start") or "")
            or (datetime.now(UTC) + timedelta(minutes=10)).isoformat(timespec="seconds"),
        }
        if video:  # required by GAM; 30 seconds unless the line says otherwise
            body["maxVideoCreativeDuration"] = f"{int(a.get('max_video_seconds') or 30)}s"
        if a.get("priority") is not None:
            body["priority"] = int(a["priority"])
        if a.get("end"):
            body["targetEndTime"] = str(a["end"])
        else:
            body["endTimeUnlimited"] = True
        goal = a.get("goal_impressions")
        if lt in PERCENT_GOAL_TYPES:
            body["goal"] = {
                "goalType": "DAILY",
                "unitType": "IMPRESSIONS",
                "units": str(int(a.get("goal_percent") or 100)),
            }
        elif goal:
            body["goal"] = {
                "goalType": "LIFETIME",
                "unitType": "IMPRESSIONS",
                "units": str(int(goal)),
            }
        else:
            body["goal"] = {"goalType": "NONE", "unitType": "IMPRESSIONS"}
        if a.get("frequency_cap"):
            body["frequencyCaps"] = to_frequency_caps(str(a["frequency_cap"]))
        return body

    def _lines(self, lines: list[Entity]) -> None:
        for chunk in _chunks(lines):
            body = [{"parent": self.c.parent, "lineItem": self.line_body(e)} for e in chunk]
            made = self._post("lineItems:batchCreate", {"requests": body}).get("lineItems") or []
            self._match(EntityType.LINE_ITEM, chunk, made)
            for e in chunk:
                line = self.names[e.id]
                for cid in e.attributes.get("creatives") or []:
                    creative = self.resource(EntityType.CREATIVE, str(cid), "creatives")
                    self.c._request(
                        "POST",
                        f"{line}/creatives",
                        body={"lineItem": line, "creative": creative},
                    )

    # -- update -----------------------------------------------------------------------
    def update(self, updates: list[dict[str, Any]]) -> None:
        per_line: dict[str, dict[str, Any]] = {}
        status: dict[str, list[str]] = {"paused": [], "active": []}
        for u in updates:
            eid, field, value = str(u["entity_id"]), str(u["field"]), u["value"]
            if not eid.startswith("li-") and not eid.isdigit():
                raise UnsupportedError(f"live GAM updates cover line items only, not {eid!r}")
            name = self.resource(EntityType.LINE_ITEM, eid, "lineItems")
            if field == "status":
                if value not in status:
                    raise ConnectorError("a line item can be set to active or paused only")
                status[str(value)].append(name)
                continue
            patch = per_line.setdefault(name, {"name": name})
            self._field(eid, patch, field.removeprefix("attributes."), value)
        requests = [
            {"lineItem": patch, "updateMask": ",".join(k for k in patch if k != "name")}
            for patch in per_line.values()
        ]
        for chunk in _chunks(requests):
            self._post("lineItems:batchUpdate", {"requests": chunk})
            self.done.append(
                FieldChange(field=f"updated {len(chunk)} line item(s)", before=None, after=None)
            )
        for verb, key in (("batchPause", "paused"), ("batchResume", "active")):
            for chunk in _chunks(status[key]):
                try:
                    self._post(f"lineItems:{verb}", {"names": chunk})
                except ConnectorError as exc:
                    if "no active creatives" in str(exc):
                        raise ConnectorError(
                            "GAM refused to resume: a line item needs at least one active "
                            f"creative before it can be activated. Details: {exc}"
                        ) from exc
                    if "NOT_APPLICABLE" in str(exc) or "not valid for the current state" in str(
                        exc
                    ):
                        raise ConnectorError(
                            "GAM refused the status change: a line item can be paused or "
                            "resumed only once its order is approved (drafts cannot). "
                            f"Details: {exc}"
                        ) from exc
                    raise
                self.done.append(
                    FieldChange(field=f"{key} {len(chunk)} line item(s)", before=None, after=key)
                )

    def _field(self, eid: str, patch: dict[str, Any], field: str, value: Any) -> None:
        if field == "end":
            patch["targetEndTime"] = str(value)
        elif field == "goal_impressions":
            raw = self.c._request("GET", patch["name"]).get("goal") or {}
            patch["goal"] = {
                "goalType": raw.get("goalType") or "LIFETIME",
                "unitType": raw.get("unitType") or "IMPRESSIONS",
                "units": str(int(value)),
            }
        elif field == "rate":
            patch["rate"] = to_money(
                value.get("amount") or 0, str(value.get("currency") or self.c.currency)
            )
        elif field == "priority":
            patch["priority"] = int(value)
        elif field == "frequency_cap":
            patch["frequencyCaps"] = to_frequency_caps(str(value))
        elif field == "delivery_rate_type":
            patch["deliveryRateType"] = str(value)
        else:
            raise UnsupportedError(f"live GAM cannot update {field!r} on {eid}")


def apply(c: GamLiveConnector, action: WriteAction) -> WriteDiff:
    """Apply ``action`` to the network and return what was actually changed."""
    preview = c.preview_write(action)
    ap = _Applier(c)
    try:
        if action.kind == "create":
            ap.create([Entity.model_validate(x) for x in action.params.get("entities", [])])
        elif action.kind == "update":
            ap.update(list(action.params.get("updates") or []))
        elif action.kind == "set_status":
            ap.update(
                [
                    {
                        "entity_id": action.entity_id,
                        "field": "status",
                        "value": action.params["status"],
                    }
                ]
            )
        else:
            raise UnsupportedError(f"GAM does not support {action.kind}")
    except ConnectorError as exc:
        c.forget_objects()
        if ap.done:
            already = "; ".join(ch.field for ch in ap.done[:20])
            raise ConnectorError(
                f"{exc} The change stopped part way. Already applied in GAM: {already}."
            ) from exc
        raise
    c.forget_objects()
    changes = preview.changes if action.kind != "create" else ap.done
    return WriteDiff(
        action=action,
        entity_name=preview.entity_name,
        changes=changes,
        warnings=preview.warnings,
    )
