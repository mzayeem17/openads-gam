"""Applying writes to live GAM, against a fake Ad Manager API (no network, no credentials)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from openads_core.cache import ReportCache
from openads_core.connectors.base import ConnectorError, UnsupportedError
from openads_core.guard import WriteBlocked, WriteGuard
from openads_core.model import Platform, WriteAction

from openads_gam import writes
from openads_gam.live import GamLiveConnector
from openads_gam.live_writes import to_frequency_caps, to_money, to_placeholders

NET = "networks/1234"


class FakeNetwork:
    """A tiny in-memory GAM network that accepts the write routes OpenAds may call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[tuple[str, dict[str, Any]]] = []
        self.next_id = 9000
        self.companies = [{"name": f"{NET}/companies/1", "displayName": "Acme Media"}]
        self.orders: list[dict[str, Any]] = []
        self.lines: list[dict[str, Any]] = []
        self.creatives: list[dict[str, Any]] = []
        self.keys: list[dict[str, Any]] = []
        self.values: list[dict[str, Any]] = []
        self.licas: list[dict[str, Any]] = []
        self.deny: set[str] = set()  # path suffixes answered with 403
        self.refuse_pause = False

    def _new(self, collection: str, raw: dict[str, Any]) -> dict[str, Any]:
        self.next_id += 1
        return {**raw, "name": f"{NET}/{collection}/{self.next_id}"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        self.calls.append((request.method, path))
        body = json.loads(request.content) if request.content else {}
        if request.method != "GET":
            self.bodies.append((path, body))
        if request.method != "GET" and any(path.endswith(d) for d in self.deny):
            return httpx.Response(
                403, json={"error": {"status": "PERMISSION_DENIED", "message": "role"}}
            )
        tail = path.removeprefix(NET + "/")
        if request.method == "GET":
            flt = request.url.params.get("filter", "")
            if path == NET:
                return httpx.Response(
                    200, json={"timeZone": "America/New_York", "currencyCode": "USD"}
                )
            if tail == "users/me":
                return httpx.Response(200, json={"name": f"{NET}/users/5"})
            if tail == "users":
                hit = [{"name": f"{NET}/users/6"}] if "ops@acme.example" in flt else []
                return httpx.Response(200, json={"users": hit})
            if tail == "companies":
                return httpx.Response(200, json={"companies": self.companies})
            if tail == "orders":
                return httpx.Response(200, json={"orders": self.orders})
            if tail == "lineItems":
                return httpx.Response(200, json={"lineItems": self.lines})
            if tail == "adUnits":
                unit = {"name": f"{NET}/adUnits/55", "displayName": "news_top", "status": "ACTIVE"}
                return httpx.Response(200, json={"adUnits": [unit]})
            if tail == "creatives":
                return httpx.Response(200, json={"creatives": self.creatives})
            if tail in ("pricingRules", "yieldGroups"):
                return httpx.Response(200, json={})
            if tail == "geoTargets":
                hit = [{"name": f"{NET}/geoTargets/2840"}] if '"US"' in flt else []
                return httpx.Response(200, json={"geoTargets": hit})
            if tail == "customTargetingKeys":
                hit = [k for k in self.keys if f'"{k["adTagName"]}"' in flt]
                return httpx.Response(200, json={"customTargetingKeys": hit})
            if tail == "customTargetingValues":
                hit = [v for v in self.values if f'"{v["customTargetingKey"]}"' in flt]
                return httpx.Response(200, json={"customTargetingValues": hit})
            for coll in (self.lines, self.orders, self.creatives):
                for x in coll:
                    if x["name"] == path:
                        return httpx.Response(200, json=x)
            if tail.endswith("/creatives"):
                return httpx.Response(200, json={})
            return httpx.Response(404, json={"error": {"message": f"no {path}"}})
        if tail == "companies":
            made = self._new("companies", body)
            self.companies.append(made)
            return httpx.Response(200, json=made)
        if tail == "creatives":
            made = self._new("creatives", body)
            self.creatives.append(made)
            return httpx.Response(200, json=made)
        if tail == "orders:batchCreate":
            out = [self._new("orders", r["order"]) | {"status": "DRAFT"} for r in body["requests"]]
            self.orders += out
            return httpx.Response(200, json={"orders": out})
        if tail == "lineItems:batchCreate":
            out = [
                self._new("lineItems", r["lineItem"]) | {"status": "DRAFT"}
                for r in body["requests"]
            ]
            self.lines += out
            return httpx.Response(200, json={"lineItems": out})
        if tail == "lineItems:batchUpdate":
            for r in body["requests"]:
                target = next(x for x in self.lines if x["name"] == r["lineItem"]["name"])
                for f in r["updateMask"].split(","):
                    target[f] = r["lineItem"][f]
            return httpx.Response(200, json={})
        if tail in ("lineItems:batchPause", "lineItems:batchResume"):
            if self.refuse_pause:
                msg = "The action being applied is not valid for the current state"
                return httpx.Response(
                    400, json={"error": {"status": "INVALID_ARGUMENT", "message": msg}}
                )
            for x in self.lines:
                if x["name"] in body["names"]:
                    x["status"] = "PAUSED" if tail.endswith("Pause") else "READY"
            return httpx.Response(200, json={})
        if tail.endswith("/creatives"):
            self.licas.append(body)
            return httpx.Response(200, json=body)
        if tail == "customTargetingKeys":
            made = self._new("customTargetingKeys", body)
            self.keys.append(made)
            return httpx.Response(200, json=made)
        if tail == "customTargetingValues:batchCreate":
            out = [
                self._new("customTargetingValues", r["customTargetingValue"])
                for r in body["requests"]
            ]
            self.values += out
            return httpx.Response(200, json={"customTargetingValues": out})
        return httpx.Response(500, json={"error": {"message": f"unexpected {path}"}})


def existing_line(i: int, status: str = "READY") -> dict[str, Any]:
    return {
        "name": f"{NET}/lineItems/{i}",
        "displayName": f"Acme Media – Brand – Display {i}",
        "order": f"{NET}/orders/77",
        "lineItemType": "STANDARD",
        "priority": 8,
        "status": status,
        "startTime": "2027-01-01T05:00:00Z",
        "endTime": "2027-01-31T04:59:00Z",
        "rate": {"currencyCode": "USD", "units": "4"},
        "costType": "CPM",
        "goal": {"goalType": "LIFETIME", "unitType": "IMPRESSIONS", "units": "100000"},
        "creativePlaceholders": [{"size": {"width": 300, "height": 250}}],
        "targeting": {"inventoryTargeting": {"targetedAdUnits": [{"adUnit": f"{NET}/adUnits/55"}]}},
    }


@pytest.fixture
def net() -> FakeNetwork:
    return FakeNetwork()


def connector(net: FakeNetwork, allow_writes: bool = True) -> GamLiveConnector:
    return GamLiveConnector(
        "1234",
        lambda scopes: "tok",
        cache=ReportCache(),
        client=httpx.Client(transport=httpx.MockTransport(net.handler)),
        sleep=lambda s: None,
        allow_writes=allow_writes,
    )


@pytest.fixture
def guard(tmp_path: Path) -> WriteGuard:
    return WriteGuard(enabled=True, secret=b"k" * 32, audit_path=tmp_path / "audit.jsonl")


def apply(fn: Any, guard: WriteGuard, c: GamLiveConnector, *args: Any, **kw: Any) -> dict[str, Any]:
    dry = fn(guard, c, *args, **kw)
    out: dict[str, Any] = fn(
        guard, c, *args, **kw, dry_run=False, confirm_token=dry["confirm_token"]
    )
    return out


def writes_sent(net: FakeNetwork) -> list[str]:
    return [p.removeprefix(NET + "/") for m, p in net.calls if m != "GET"]


# ---------------------------------------------------------------------- value mapping
def test_value_mapping() -> None:
    assert to_money(4.5, "USD") == {"currencyCode": "USD", "units": "4", "nanos": 500000000}
    assert to_money("0.01", "EUR")["nanos"] == 10000000
    with pytest.raises(ConnectorError, match="negative"):
        to_money(-1, "USD")
    assert to_frequency_caps("3 per day; 10 per 7 days") == [
        {"maxImpressions": "3", "timeAmount": "1", "timeUnit": "DAY"},
        {"maxImpressions": "10", "timeAmount": "7", "timeUnit": "DAY"},
    ]
    assert to_frequency_caps("1/hour")[0]["timeUnit"] == "HOUR"
    with pytest.raises(ConnectorError, match="frequency cap"):
        to_frequency_caps("often")
    sizes, video = to_placeholders(["300x250", "640x480v"])
    assert video and sizes[1]["size"] == {"width": 640, "height": 480, "sizeType": "PIXEL"}
    with pytest.raises(ConnectorError, match="creative size"):
        to_placeholders(["big"])


# ---------------------------------------------------------------------- safety
def test_write_routes_refused_unless_enabled(net: FakeNetwork, guard: WriteGuard) -> None:
    c = connector(net, allow_writes=False)
    with pytest.raises(UnsupportedError, match="read-only"):
        c._request("POST", f"{NET}/orders:batchCreate", body={})
    dry = writes.create_order(guard, c, "Acme Media – Q1", "Acme Media")
    assert any("will not apply" in w for w in dry["diff"]["warnings"])
    with pytest.raises(UnsupportedError, match="Writes are off"):
        writes.create_order(
            guard,
            c,
            "Acme Media – Q1",
            "Acme Media",
            dry_run=False,
            confirm_token=dry["confirm_token"],
        )
    assert writes_sent(net) == []


def test_never_allowed_routes(net: FakeNetwork) -> None:
    c = connector(net)
    for method, path in (
        ("DELETE", f"{NET}/orders/1"),
        ("POST", f"{NET}/orders:batchDelete"),
        ("POST", f"{NET}/orders:batchApprove"),
        ("POST", f"{NET}/lineItems:batchArchive"),
        ("PATCH", f"{NET}/users/1"),
        ("POST", f"{NET}/adUnits"),
    ):
        with pytest.raises(UnsupportedError, match="read-only"):
            c._request(method, path, body={})
    assert net.calls == []


def test_apply_needs_the_token(net: FakeNetwork, guard: WriteGuard) -> None:
    c = connector(net)
    with pytest.raises(WriteBlocked, match="confirm_token"):
        writes.create_order(guard, c, "Acme Media – Q1", "Acme Media", dry_run=False)
    assert writes_sent(net) == []


# ---------------------------------------------------------------------- create
def test_create_order_with_new_advertiser(net: FakeNetwork, guard: WriteGuard) -> None:
    c = connector(net)
    out = apply(
        writes.create_order,
        guard,
        c,
        "Northwind Video – Spring",
        "Northwind Video",
        "ops@acme.example",
        "Synthetic",
    )
    assert writes_sent(net) == ["companies", "orders:batchCreate"]
    order = net.orders[0]
    assert order["advertiser"] == net.companies[-1]["name"]
    assert order["trafficker"] == f"{NET}/users/6" and order["notes"] == "Synthetic"
    fields = [ch["field"] for ch in out["diff"]["changes"]]
    assert fields == ["create advertiser adv-9001", "create order ord-9002"]  # real GAM ids
    assert c.entity("ord-9002") is not None  # cache was dropped, the new order is readable


def test_create_order_existing_advertiser_and_api_user(net: FakeNetwork, guard: WriteGuard) -> None:
    c = connector(net)
    apply(writes.create_order, guard, c, "Acme Media – Q1", "Acme Media")
    assert writes_sent(net) == ["orders:batchCreate"]
    assert net.orders[0]["advertiser"] == f"{NET}/companies/1"
    assert net.orders[0]["trafficker"] == f"{NET}/users/5"
    with pytest.raises(ConnectorError, match="email"):
        dry = writes.create_order(guard, c, "Acme Media – Q2", "Acme Media", "Sam")
        writes.create_order(
            guard,
            c,
            "Acme Media – Q2",
            "Acme Media",
            "Sam",
            dry_run=False,
            confirm_token=dry["confirm_token"],
        )


def spec(name: str, **over: Any) -> writes.LineItemSpec:
    base: dict[str, Any] = {
        "name": name,
        "start_date": "2027-02-01",
        "end_date": "2027-02-28",
        "goal_impressions": 250000,
        "cpm": 6.25,
        "ad_units": ["news_top"],
        "sizes": ["300x250"],
    }
    return writes.LineItemSpec.model_validate(base | over)


def test_create_line_items(net: FakeNetwork, guard: WriteGuard) -> None:
    from datetime import date

    net.orders.append(
        {"name": f"{NET}/orders/77", "displayName": "Acme Media – Q1", "status": "DRAFT"}
    )
    net.creatives.append({"name": f"{NET}/creatives/31", "displayName": "Acme 300x250"})
    c = connector(net)
    specs = [
        spec(
            "Acme Media – Q1 – Display",
            countries=["us"],
            frequency_cap="3 per day",
            key_values={"section": ["news", "sport"]},
            creatives=["cr-31"],
        ),
        spec("Acme Media – Q1 – House", line_item_type="HOUSE", cpm=0, goal_impressions=1),
        spec("Acme Media – Q1 – Video", sizes=["640x480v"], delivery_rate_type="FRONTLOADED"),
    ]
    out = apply(writes.create_line_items, guard, c, "ord-77", specs, date(2026, 12, 1))
    a, house, video = net.lines
    assert a["order"] == f"{NET}/orders/77" and a["lineItemType"] == "STANDARD"
    assert a["rate"] == {"currencyCode": "USD", "units": "6", "nanos": 250000000}
    assert a["startTime"] == "2027-02-01T00:00:00-05:00"  # the network's time zone
    assert a["targetEndTime"] == "2027-02-28T23:59:00-05:00"
    assert a["goal"] == {"goalType": "LIFETIME", "unitType": "IMPRESSIONS", "units": "250000"}
    t = a["targeting"]
    assert t["inventoryTargeting"]["targetedAdUnits"][0]["adUnit"] == f"{NET}/adUnits/55"
    assert t["geoTargeting"]["targetedGeos"] == [f"{NET}/geoTargets/2840"]
    literal = t["customTargeting"]["customTargetingClauses"][0]["customTargetingLiterals"][0]
    assert literal["customTargetingKey"] == net.keys[0]["name"]
    assert literal["customTargetingValues"] == [v["name"] for v in net.values]
    assert a["frequencyCaps"][0] == {"maxImpressions": "3", "timeAmount": "1", "timeUnit": "DAY"}
    assert house["goal"] == {"goalType": "DAILY", "unitType": "IMPRESSIONS", "units": "100"}
    assert video["environmentType"] == "VIDEO_PLAYER"
    assert video["maxVideoCreativeDuration"] == "30s"
    assert video["targeting"]["requestPlatformTargeting"] == {"requestPlatforms": ["VIDEO_PLAYER"]}
    assert "requestPlatformTargeting" not in a["targeting"]
    assert video["deliveryRateType"] == "FRONTLOADED"
    assert net.licas == [{"lineItem": a["name"], "creative": f"{NET}/creatives/31"}]
    # key-values are resolved before anything else is created
    sent = writes_sent(net)
    assert sent.index("customTargetingKeys") < sent.index("lineItems:batchCreate")
    assert len(out["diff"]["changes"]) == 5  # key, values, three line items


def test_permission_refusal_leaves_network_untouched(net: FakeNetwork, guard: WriteGuard) -> None:
    net.deny.add("customTargetingKeys")
    c = connector(net)
    dry = writes.create_prebid_line_items(guard, c, "", "low", ["news_top"], ["300x250"])
    net.calls.clear()
    with pytest.raises(ConnectorError, match=r"HTTP 403.*role allows"):
        writes.create_prebid_line_items(
            guard,
            c,
            "",
            "low",
            ["news_top"],
            ["300x250"],
            dry_run=False,
            confirm_token=dry["confirm_token"],
        )
    assert writes_sent(net) == ["customTargetingKeys"]
    assert not net.orders and not net.lines and not net.creatives


def test_prebid_line_items(net: FakeNetwork, guard: WriteGuard) -> None:
    c = connector(net)
    out = apply(writes.create_prebid_line_items, guard, c, "", "low", ["news_top"], ["300x250"])
    assert len(net.lines) == 11 and len(net.values) == 11 and len(net.creatives) == 1
    assert net.keys[0]["adTagName"] == "hb_pb"
    first = net.lines[0]
    assert first["lineItemType"] == "PRICE_PRIORITY" and first["priority"] == 12
    assert first["goal"]["goalType"] == "NONE" and first["endTimeUnlimited"] is True
    assert "targetEndTime" not in first and first["startTime"]
    assert net.creatives[0]["advertiser"] == net.companies[-1]["name"]
    assert net.creatives[0]["thirdPartyCreative"]["snippet"].startswith("<script")
    assert len(net.licas) == 11
    assert writes_sent(net).count("customTargetingValues:batchCreate") == 1
    assert out["plan"]["line_items"] == 11


def test_partial_failure_reports_what_exists(net: FakeNetwork, guard: WriteGuard) -> None:
    net.deny.add("orders:batchCreate")
    c = connector(net)
    dry = writes.create_order(guard, c, "Contoso Streaming – Q1", "Contoso Streaming")
    with pytest.raises(ConnectorError, match="Already applied in GAM: create advertiser adv-"):
        writes.create_order(
            guard,
            c,
            "Contoso Streaming – Q1",
            "Contoso Streaming",
            dry_run=False,
            confirm_token=dry["confirm_token"],
        )


# ---------------------------------------------------------------------- update
def test_bulk_update(net: FakeNetwork, guard: WriteGuard) -> None:
    net.lines += [existing_line(1), existing_line(2)]
    c = connector(net)
    changes = {
        "extend_days": 7,
        "goal_impressions": 150000,
        "cpm": 5.5,
        "priority": 10,
        "frequency_cap": "2 per 7 days",
        "delivery_rate_type": "FRONTLOADED",
        "status": "paused",
    }
    out = apply(writes.bulk_update_line_items, guard, c, ["li-1", "li-2"], None, changes)
    sent = writes_sent(net)
    assert sent == ["lineItems:batchUpdate", "lineItems:batchPause"]
    req = next(b for p, b in net.bodies if p.endswith("batchUpdate"))["requests"]
    assert len(req) == 2
    assert set(req[0]["updateMask"].split(",")) == {
        "targetEndTime",
        "goal",
        "rate",
        "priority",
        "frequencyCaps",
        "deliveryRateType",
    }
    one = net.lines[0]
    assert one["targetEndTime"].startswith("2027-02-07T23:59:00")
    assert one["goal"] == {"goalType": "LIFETIME", "unitType": "IMPRESSIONS", "units": "150000"}
    assert one["rate"]["units"] == "5" and one["rate"]["nanos"] == 500000000
    assert one["priority"] == 10 and one["status"] == "PAUSED"
    assert out["diff"]["changes_total"] == 14  # the diff the user approved (12 shown)
    assert c.entity("li-1").status == "paused"  # type: ignore[union-attr]


def test_resume_and_draft_refusal(net: FakeNetwork, guard: WriteGuard) -> None:
    net.lines.append(existing_line(1, status="PAUSED"))
    c = connector(net)
    apply(writes.bulk_update_line_items, guard, c, ["li-1"], None, {"status": "active"})
    assert writes_sent(net) == ["lineItems:batchResume"] and net.lines[0]["status"] == "READY"
    net.refuse_pause = True
    dry = writes.bulk_update_line_items(guard, c, ["li-1"], None, {"status": "paused"})
    with pytest.raises(ConnectorError, match="only once its order is approved"):
        writes.bulk_update_line_items(
            guard,
            c,
            ["li-1"],
            None,
            {"status": "paused"},
            dry_run=False,
            confirm_token=dry["confirm_token"],
        )


def test_set_status_and_unsupported(net: FakeNetwork, guard: WriteGuard) -> None:
    net.lines.append(existing_line(1))
    c = connector(net)
    action = WriteAction(
        platform=Platform.GAM,
        account_id="1234",
        kind="set_status",
        entity_id="li-1",
        params={"status": "paused"},
    )
    dry = guard.run(c, action)
    guard.run(c, action, dry_run=False, confirm_token=dry["confirm_token"])
    assert net.lines[0]["status"] == "PAUSED"
    bad = WriteAction(
        platform=Platform.GAM,
        account_id="1234",
        kind="update",
        entity_id="li-1",
        params={"updates": [{"entity_id": "li-1", "field": "attributes.sizes", "value": []}]},
    )
    with pytest.raises(UnsupportedError, match="cannot update 'sizes'"):
        c.apply_write(bad)
    order = WriteAction(
        platform=Platform.GAM,
        account_id="1234",
        kind="create",
        entity_id="x",
        params={"entities": [{"id": "au-x", "platform": "gam", "type": "ad_unit", "name": "x"}]},
    )
    with pytest.raises(UnsupportedError, match="cannot create ad_unit"):
        c.apply_write(order)


# ---------------------------------------------------------------------- opt-in live test
@pytest.mark.live
def test_live_gam_write_round_trip(tmp_path: Path) -> None:  # pragma: no cover - needs a network
    """Creates a draft order in a GAM *test* network. Needs OPENADS_LIVE_WRITE_TESTS=1 as well."""
    from datetime import UTC, datetime

    from openads_gam.auth import ServiceAccountTokens

    if os.environ.get("OPENADS_LIVE_WRITE_TESTS") != "1":
        pytest.skip("set OPENADS_LIVE_WRITE_TESTS=1 to write to your GAM test network")
    c = GamLiveConnector(
        os.environ["GAM_NETWORK_CODE"],
        ServiceAccountTokens(os.environ["GAM_SERVICE_ACCOUNT_KEY"]),
        allow_writes=True,
    )
    net = c._request("GET", c.parent)
    if not net.get("testNetwork"):
        pytest.skip("live write tests only run against a GAM test network")
    guard = WriteGuard(enabled=True, secret=b"k" * 32, audit_path=tmp_path / "audit.jsonl")
    name = f"Acme Media – live test {datetime.now(UTC):%Y%m%d-%H%M%S}"
    out = apply(writes.create_order, guard, c, name, "Acme Media (OpenAds test)")
    assert any(ch["field"].startswith("create order ord-") for ch in out["diff"]["changes"])
    assert any(o.name == name for o in c.entities())


# ---------------------------------------------------------------------- found on a real network
def test_error_names_the_field() -> None:
    body = {
        "error": {
            "status": "INVALID_ARGUMENT",
            "message": "Required value is missing.",
            "details": [
                {"fieldViolations": [{"field": "lineItem.targeting", "description": "Required"}]}
            ],
        }
    }
    msg = GamLiveConnector._error("POST", "x", httpx.Response(400, json=body))
    assert "lineItem.targeting: Required" in msg


def test_not_started_line_has_no_revenue_at_risk() -> None:
    from datetime import date

    from openads_core.model import Entity, EntityType

    from openads_gam.pacing import Pacing

    line = Entity(
        id="li-1",
        platform=Platform.GAM,
        type=EntityType.LINE_ITEM,
        name="Acme Media – Q1 – Display",
        attributes={"rate": {"amount": 5.0, "currency": "USD"}},
    )
    early = Pacing(line, date(2027, 1, 1), date(2027, 2, 1), date(2027, 2, 28), 100000, 0, 0)
    assert early.status == "not started" and "revenue_at_risk" not in early.to_dict()
    stalled = Pacing(line, date(2027, 2, 10), date(2027, 2, 1), date(2027, 2, 28), 100000, 0, 0)
    assert stalled.to_dict()["revenue_at_risk"]["amount"] == 500.0


def test_test_network_flag(net: FakeNetwork) -> None:
    c = connector(net)
    c.describe()
    assert c.test_network is False and c.timezone == "America/New_York"
