"""Live GAM connector against a fake Ad Manager API (no network, no credentials)."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from openads_core.cache import ReportCache
from openads_core.connectors.base import ConnectorError, UnsupportedError
from openads_core.guard import WriteGuard
from openads_core.model import Dimension as D
from openads_core.model import EntityType, Platform, ReportQuery, WriteAction

from openads_gam import forecast as fc
from openads_gam.live import GamLiveConnector, date_value, money, size_str
from openads_gam.pacing import creative_causes

NET = "networks/1234"
BASE = "https://admanager.googleapis.com/v1"


def line(i: int, **over: Any) -> dict[str, Any]:
    raw = {
        "name": f"{NET}/lineItems/{i}",
        "displayName": f"Contoso – Spring – Display {i}",
        "order": f"{NET}/orders/77",
        "orderDisplayName": "Contoso Spring",
        "lineItemType": "STANDARD",
        "priority": 8,
        "status": "DELIVERING",
        "startTime": "2026-12-01T05:00:00Z",
        "endTime": "2026-12-31T04:59:00Z",
        "rate": {"currencyCode": "USD", "units": "12", "nanos": 500000000},
        "costType": "CPM",
        "goal": {"goalType": "LIFETIME", "unitType": "IMPRESSIONS", "units": "1000000"},
        "stats": {"impressionsDelivered": "250000"},
        "creativePlaceholders": [{"size": {"width": 300, "height": 250}}],
        "frequencyCaps": [{"maxImpressions": 3, "numTimeUnits": 1, "timeUnit": "DAY"}],
        "targeting": {
            "inventoryTargeting": {"targetedAdUnits": [{"adUnit": f"{NET}/adUnits/55"}]},
            "geoTargeting": {"targetedGeos": [f"{NET}/geoTargets/2840"]},
        },
        "missingCreatives": False,
    }
    return raw | over


class FakeGam:
    """Just enough of the Ad Manager REST + SOAP APIs to exercise the connector."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.created: list[dict[str, Any]] = []
        self.polls_before_done = 1
        self.fail_once: dict[str, int] = {}
        self.run_404_once = False
        self.rows: list[dict[str, Any]] = [
            {
                "dimensionValues": [{"intValue": "20261204"}, {"stringValue": "Smartphone"}],
                "metricValueGroups": [
                    {
                        "primaryValues": [
                            {"intValue": "1000"},
                            {"intValue": "600"},
                            {"doubleValue": 3.25},
                            {"intValue": "4"},
                            {"intValue": "500"},
                            {"intValue": "300"},
                        ]
                    }
                ],
            },
            {
                "dimensionValues": [{"intValue": "20261205"}, {"stringValue": "Desktop"}],
                "metricValueGroups": [
                    {
                        "primaryValues": [
                            {"intValue": "2000"},
                            {"intValue": "1500"},
                            {"doubleValue": 9.0},
                            {"intValue": "10"},
                            {"intValue": "1400"},
                            {"intValue": "900"},
                        ]
                    }
                ],
            },
        ]
        self.soap_body = ""
        self.keys: list[dict[str, Any]] = []
        self.reject_metric = ""

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        self.calls.append((request.method, path))
        if request.url.host == "ads.google.com":
            self.soap_body = request.content.decode()
            assert request.headers["Authorization"] == "Bearer tok-soap"
            return httpx.Response(200, text=SOAP_OK)
        assert request.headers["Authorization"] == "Bearer tok"
        key = f"{request.method} {path}"
        if self.fail_once.get(key):
            code = self.fail_once.pop(key)
            return httpx.Response(code, headers={"Retry-After": "1"}, json={"error": {}})
        page = request.url.params.get("pageToken")
        if path == NET:
            return httpx.Response(
                200,
                json={
                    "name": NET,
                    "displayName": "Contoso Network",
                    "timeZone": "America/Los_Angeles",
                    "currencyCode": "EUR",
                },
            )
        if path == f"{NET}/lineItems" and request.method == "GET":
            if page == "p2":
                return httpx.Response(
                    200, json={"lineItems": [line(2, lineItemType="AD_EXCHANGE")]}
                )
            return httpx.Response(200, json={"lineItems": [line(1)], "nextPageToken": "p2"})
        if path == f"{NET}/lineItems/1":
            return httpx.Response(200, json=line(1))
        if path == f"{NET}/lineItems/1/creatives":
            return httpx.Response(
                200,
                json={
                    "lineItemCreativeAssociations": [
                        {"creative": f"{NET}/creatives/900", "status": "ACTIVE"},
                        {"creative": f"{NET}/creatives/901", "status": "INACTIVE"},
                    ]
                },
            )
        if path == f"{NET}/creatives/900":
            return httpx.Response(
                200,
                json={
                    "name": f"{NET}/creatives/900",
                    "displayName": "Contoso 300x250",
                    "size": {"width": 300, "height": 250},
                    "destinationUrl": "https://contoso.example/spring",
                    "advertiser": f"{NET}/companies/5",
                },
            )
        if path.startswith(f"{NET}/") and path.endswith("/404"):
            return httpx.Response(404, json={"error": {"status": "NOT_FOUND", "message": "no"}})
        if path == f"{NET}/adUnits":
            return httpx.Response(
                200,
                json={
                    "adUnits": [
                        {
                            "name": f"{NET}/adUnits/55",
                            "displayName": "contoso/home/top",
                            "adUnitCode": "home_top",
                            "status": "ACTIVE",
                            "parentAdUnit": f"{NET}/adUnits/1",
                            "adUnitSizes": [
                                {"size": {"width": 728, "height": 90}},
                                {
                                    "size": {"width": 640, "height": 480},
                                    "environmentType": "VIDEO_PLAYER",
                                },
                            ],
                        }
                    ]
                },
            )
        if path == f"{NET}/companies":
            assert request.url.params["filter"] == "type = ADVERTISER"
            return httpx.Response(
                200,
                json={"companies": [{"name": f"{NET}/companies/5", "displayName": "Contoso"}]},
            )
        if path == f"{NET}/orders":
            return httpx.Response(
                200,
                json={
                    "orders": [
                        {
                            "name": f"{NET}/orders/77",
                            "displayName": "Contoso Spring",
                            "advertiser": f"{NET}/companies/5",
                            "status": "APPROVED",
                        }
                    ]
                },
            )
        if path in (f"{NET}/pricingRules", f"{NET}/yieldGroups", f"{NET}/creatives"):
            key_ = path.rsplit("/", 1)[-1]
            item = {
                "name": f"{NET}/{key_}/3",
                "displayName": f"{key_} three",
                "status": "ACTIVE",
                "floorPrice": {"currencyCode": "USD", "units": "2"},
                "targeting": {
                    "inventoryTargeting": {"targetedAdUnits": [{"adUnit": f"{NET}/adUnits/55"}]}
                },
            }
            return httpx.Response(200, json={key_: [item]})
        if path == f"{NET}/changeEvents":
            assert "changeTime >=" in request.url.params["filter"]
            return httpx.Response(
                200,
                json={
                    "changeEvents": [
                        {
                            "changeTime": "2026-12-05T10:00:00Z",
                            "resourceType": "LINE_ITEM",
                            "entityId": "1",
                            "user": f"{NET}/users/42",
                            "operationType": "UPDATE",
                        },
                        {
                            "changeTime": "2026-12-04T10:00:00Z",
                            "resourceType": "LABEL",
                            "entityId": "8",
                            "operationType": "CREATE",
                        },
                        {
                            "changeTime": "2026-11-01T10:00:00Z",
                            "resourceType": "ORDER",
                            "entityId": "77",
                        },
                    ]
                },
            )
        if path == f"{NET}/customTargetingKeys":
            return httpx.Response(200, json={"customTargetingKeys": self.keys})
        if path == f"{NET}/reports" and request.method == "POST":
            body = json.loads(request.content)
            assert body["visibility"] == "HIDDEN"
            if self.reject_metric and self.reject_metric in body["reportDefinition"]["metrics"]:
                msg = f"{self.reject_metric} is not compatible with the dimensions"
                return httpx.Response(
                    400, json={"error": {"status": "INVALID_ARGUMENT", "message": msg}}
                )
            self.created.append(body["reportDefinition"])
            return httpx.Response(200, json={"name": f"{NET}/reports/{500 + len(self.created)}"})
        if path.endswith(":run"):
            if self.run_404_once:
                self.run_404_once = False
                return httpx.Response(404, json={"error": {"message": "report deleted"}})
            return httpx.Response(
                200, json={"name": f"{NET}/operations/reports/runs/9", "done": False}
            )
        if path == f"{NET}/operations/reports/runs/9":
            self.polls_before_done -= 1
            if self.polls_before_done >= 0:
                return httpx.Response(200, json={"name": path, "done": False})
            return httpx.Response(
                200,
                json={
                    "name": path,
                    "done": True,
                    "response": {"reportResult": f"{NET}/reports/501/results/7"},
                },
            )
        if path.endswith(":fetchRows"):
            if page == "r2":
                return httpx.Response(200, json={"rows": self.rows[1:]})
            return httpx.Response(200, json={"rows": self.rows[:1], "nextPageToken": "r2"})
        return httpx.Response(500, json={"error": {"message": f"unexpected {path}"}})


SOAP_OK = f"""<?xml version="1.0"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>
<getAvailabilityForecastResponse xmlns="{fc.NS}"><rval>
<unitType>IMPRESSIONS</unitType><availableUnits>400000</availableUnits>
<deliveredUnits>0</deliveredUnits><matchedUnits>900000</matchedUnits>
<possibleUnits>650000</possibleUnits><reservedUnits>500000</reservedUnits>
<contendingLineItems><lineItemId>1</lineItemId><contendingImpressions>300000</contendingImpressions></contendingLineItems>
<contendingLineItems><lineItemId>2</lineItemId><contendingImpressions>200000</contendingImpressions></contendingLineItems>
</rval></getAvailabilityForecastResponse></soap:Body></soap:Envelope>"""

SOAP_FAULT = """<?xml version="1.0"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>
<soap:Fault><faultcode>soap:Server</faultcode>
<faultstring>[RequiredError.REQUIRED @ lineItem.targeting]</faultstring></soap:Fault>
</soap:Body></soap:Envelope>"""


def tokens(scopes: tuple[str, ...]) -> str:
    return "tok-soap" if any(s.endswith("/dfp") for s in scopes) else "tok"


@pytest.fixture
def fake() -> FakeGam:
    return FakeGam()


@pytest.fixture
def gam(fake: FakeGam) -> GamLiveConnector:
    return GamLiveConnector(
        "1234",
        tokens,
        cache=ReportCache(),
        client=httpx.Client(transport=httpx.MockTransport(fake.handler)),
        sleep=lambda s: None,
    )


# ---------------------------------------------------------------------- helpers
def test_value_helpers() -> None:
    assert money({"currencyCode": "EUR", "units": "3", "nanos": 250000000}, "USD") == {
        "amount": 3.25,
        "currency": "EUR",
    }
    assert money(None, "USD") == {"amount": 0.0, "currency": "USD"}
    assert size_str({"width": 640, "height": 480}, video=True) == "640x480v"
    assert size_str({}) == ""
    assert date_value(20261205) == "2026-12-05"
    assert date_value({"year": 2026, "month": 1, "day": 2}) == "2026-01-02"
    assert date_value("x") == "x"


def test_needs_numeric_network_code() -> None:
    with pytest.raises(ConnectorError, match="GAM_NETWORK_CODE"):
        GamLiveConnector("", tokens)


# ---------------------------------------------------------------------- safety
def test_read_only_http_layer(gam: GamLiveConnector, fake: FakeGam) -> None:
    for method, path in (
        ("POST", f"{NET}/lineItems:batchPause"),
        ("PATCH", f"{NET}/lineItems/1"),
        ("DELETE", f"{NET}/reports/5"),
        ("POST", f"{NET}/orders"),
    ):
        with pytest.raises(UnsupportedError, match="read-only"):
            gam._request(method, path)
    assert fake.calls == []  # refused before anything was sent


def test_writes_preview_only(gam: GamLiveConnector, tmp_path: Path) -> None:
    guard = WriteGuard(enabled=True, secret=b"k" * 32, audit_path=tmp_path / "a.jsonl")
    action = WriteAction(
        platform=Platform.GAM,
        account_id="1234",
        kind="update",
        entity_id="li-1",
        params={"updates": [{"entity_id": "li-1", "field": "status", "value": "paused"}]},
    )
    out = guard.run(gam, action, dry_run=True, confirm_token=None)
    change = out["diff"]["changes"][0]
    assert change["before"] == "active" and change["after"] == "paused"
    assert any("will not apply" in w for w in out["diff"]["warnings"])
    with pytest.raises(UnsupportedError, match="Writes are off"):
        guard.run(gam, action, dry_run=False, confirm_token=out["confirm_token"])

    create = WriteAction(
        platform=Platform.GAM,
        account_id="1234",
        kind="create",
        entity_id="ord-new",
        params={
            "entities": [{"id": "ord-new", "platform": "gam", "type": "order", "name": "New order"}]
        },
    )
    diff = gam.preview_write(create)
    assert diff.changes[0].field == "create order ord-new"
    status = WriteAction(
        platform=Platform.GAM,
        account_id="1234",
        kind="set_status",
        entity_id="li-1",
        params={"status": "paused"},
    )
    assert gam.preview_write(status).changes[0].field == "li-1.status"
    with pytest.raises(UnsupportedError):
        gam.preview_write(status.model_copy(update={"kind": "set_priorities"}))
    missing = WriteAction(
        platform=Platform.GAM,
        account_id="1234",
        kind="set_status",
        entity_id="li-404",
        params={"status": "paused"},
    )
    with pytest.raises(ConnectorError, match="no GAM entity"):
        gam.preview_write(missing)


# ---------------------------------------------------------------------- http behaviour
def test_retry_on_429_and_error_hints(gam: GamLiveConnector, fake: FakeGam) -> None:
    fake.fail_once[f"GET {NET}"] = 429
    gam.describe()
    assert fake.calls.count(("GET", NET)) == 2
    fake.fail_once[f"GET {NET}/adUnits"] = 403
    with pytest.raises(ConnectorError, match="API user"):
        gam.entities(EntityType.AD_UNIT)


def test_network_settings(gam: GamLiveConnector) -> None:
    d = gam.describe()
    assert d["timezone"] == "America/Los_Angeles"
    assert d["currency"] == "EUR"
    assert d["account_name"] == "Contoso Network"


def test_overrides_win(fake: FakeGam) -> None:
    c = GamLiveConnector(
        "1234",
        tokens,
        account_name="Mine",
        timezone="UTC",
        currency="USD",
        client=httpx.Client(transport=httpx.MockTransport(fake.handler)),
    )
    d = c.describe()
    assert (d["timezone"], d["currency"], d["account_name"]) == ("UTC", "USD", "Mine")


# ---------------------------------------------------------------------- entities
def test_line_items_mapped_and_paged(gam: GamLiveConnector) -> None:
    lines = gam.entities(EntityType.LINE_ITEM)
    assert [x.id for x in lines] == ["li-1", "li-2"]
    a = lines[0].attributes
    assert lines[0].status == "active" and lines[0].parent_id == "ord-77"
    assert a["rate"] == {"amount": 12.5, "currency": "USD", "type": "CPM"}
    assert a["goal_impressions"] == 1_000_000 and a["delivered_impressions"] == 250_000
    assert a["sizes"] == ["300x250"] and a["targeted_units"] == ["au-55"]
    assert a["geo_targets"] == ["2840"] and a["frequency_cap"] == "3 per 1 day"
    assert a["kind"] == "direct" and a["demand_channel"] == "Ad server"
    assert "creatives" not in a  # list calls do not include creatives
    assert lines[1].attributes["demand_channel"] == "Ad Exchange"
    assert gam.entities(EntityType.LINE_ITEM, search="display 2")[0].id == "li-2"
    assert gam.entities(EntityType.SITE) == []


def test_other_entity_types(gam: GamLiveConnector) -> None:
    unit = gam.entities(EntityType.AD_UNIT)[0]
    assert unit.id == "au-55" and unit.parent_id == "au-1"
    assert unit.attributes["sizes"] == ["728x90", "640x480v"]
    assert unit.attributes["format"] == "video"
    order = gam.entities(EntityType.ORDER)[0]
    assert order.attributes["advertiser"] == "Contoso" and order.status == "active"
    rule = gam.entities(EntityType.PRICING_RULE)[0]
    assert rule.id == "pr-3" and rule.attributes["floor"]["amount"] == 2.0
    yg = gam.entities(EntityType.YIELD_GROUP)[0]
    assert yg.attributes["targeted_units"] == ["au-55"]
    assert gam.entities(EntityType.CREATIVE)[0].status == "approved"
    every = gam.entities()
    assert {e.type for e in every} >= {EntityType.LINE_ITEM, EntityType.ADVERTISER}


def test_single_line_reads_creatives(gam: GamLiveConnector, fake: FakeGam) -> None:
    li = gam.entity("li-1")
    assert li is not None and li.attributes["creatives"] == ["cr-900"]
    assert gam.entity("1") is li  # bare GAM id, cached
    assert fake.calls.count(("GET", f"{NET}/lineItems/1")) == 1
    assert gam.entity("li-404") is None
    cr = gam.entity("cr-900")
    assert cr is not None and cr.attributes["click_url"].startswith("https://")
    assert gam.entity("cr-404") is None
    gam.entities(EntityType.ORDER)
    assert gam.entity("ord-77") is not None  # from the loaded list
    assert gam.entity("not-an-id") is None


def test_creative_check_uses_single_line_read(gam: GamLiveConnector) -> None:
    listed = gam.entities(EntityType.LINE_ITEM)[0]
    causes = creative_causes(gam, listed)
    assert causes == []  # cr-900 is approved and 300x250 matches


def test_unknown_creatives_not_flagged(gam: GamLiveConnector) -> None:
    listed = gam.entities(EntityType.LINE_ITEM)[1].model_copy(update={"id": "li-404"})
    assert creative_causes(gam, listed) == []
    flagged = listed.model_copy(
        update={"attributes": listed.attributes | {"missing_creatives": True}}
    )
    assert creative_causes(gam, flagged)[0].key == "no_creatives"


# ---------------------------------------------------------------------- change history
def test_changes(gam: GamLiveConnector) -> None:
    gam.entities(EntityType.LINE_ITEM)
    ev = gam.changes(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 6, tzinfo=UTC))
    assert [e.entity_id for e in ev] == ["8", "li-1"]
    assert ev[1].entity_name.startswith("Contoso") and ev[1].user == "user 42"
    assert ev[0].entity_type == EntityType.KEY_VALUE and ev[0].user == "unknown"


# ---------------------------------------------------------------------- reports
def q(**kw: Any) -> ReportQuery:
    base: dict[str, Any] = {
        "start_date": date(2026, 12, 4),
        "end_date": date(2026, 12, 5),
        "dimensions": [D.DATE, D.DEVICE],
    }
    return ReportQuery(**(base | kw))


def test_report_flow_and_cache(gam: GamLiveConnector, fake: FakeGam) -> None:
    rep = gam.report(q(filters={D.DEVICE: ["mobile"]}))
    assert [r.dimensions for r in rep.rows] == [
        {"date": "2026-12-04", "device": "mobile"},
        {"date": "2026-12-05", "device": "desktop"},
    ]
    r = rep.rows[0]
    assert (r.requests, r.impressions, r.revenue.amount, r.clicks) == (1000, 600, 3.25, 4)
    assert r.revenue.currency == "EUR" and rep.timezone == "America/Los_Angeles"
    assert r.viewability_rate == pytest.approx(0.6)
    d = fake.created[0]
    assert d["metrics"][0] == "AD_REQUESTS" and d["timeZoneSource"] == "PUBLISHER"
    assert d["dateRange"]["fixed"]["startDate"] == {"year": 2026, "month": 12, "day": 4}
    flt = d["filters"][0]["fieldFilter"]
    assert flt["field"] == {"dimension": "DEVICE_CATEGORY_NAME"}
    assert flt["values"] == [{"stringValue": "Smartphone"}]
    assert rep.cached is False
    n = len(fake.calls)
    again = gam.report(q(filters={D.DEVICE: ["mobile"]}))
    assert again.cached is True and len(fake.calls) == n


def test_report_definition_reused(gam: GamLiveConnector, fake: FakeGam) -> None:
    gam.report(q())
    gam.cache._db.execute("DELETE FROM cache WHERE key LIKE '%:rows:%'")  # rows expired
    rep = gam.report(q())
    assert rep.cached is False
    assert len(fake.created) == 1  # the saved (hidden) report definition was reused
    assert sum(1 for m, p in fake.calls if p.endswith(":run")) == 2


def test_deleted_report_is_recreated(gam: GamLiveConnector, fake: FakeGam) -> None:
    fake.run_404_once = True
    rep = gam.report(q())
    assert len(rep.rows) == 2 and len(fake.created) == 2


def test_demand_level_metrics_and_id_filters(gam: GamLiveConnector, fake: FakeGam) -> None:
    rep = gam.report(q(dimensions=[D.DEMAND], filters={D.DEMAND: ["li-1", "li-2"]}))
    d = fake.created[0]
    assert "AD_REQUESTS" not in d["metrics"]
    flt = d["filters"][0]["fieldFilter"]
    assert flt["field"] == {"dimension": "LINE_ITEM_ID"}
    assert flt["values"] == [{"intValue": "1"}, {"intValue": "2"}]
    assert "fill rate" in rep.notes[0]
    gam.report(q(dimensions=[D.DEMAND_PARTNER], filters={D.AD_UNIT: ["contoso/home/top"]}))
    d2 = fake.created[1]
    assert "YIELD_GROUP_CALLOUTS" in d2["metrics"]
    assert d2["filters"][0]["fieldFilter"]["field"] == {"dimension": "AD_UNIT_NAME"}


def test_unsupported_dimensions(gam: GamLiveConnector) -> None:
    with pytest.raises(ConnectorError, match="display/video"):
        gam.report(q(dimensions=[D.FORMAT]))
    with pytest.raises(ConnectorError, match="cannot filter"):
        gam.report(q(filters={D.PLATFORM: ["gam"]}))


def test_report_failure(gam: GamLiveConnector, fake: FakeGam, monkeypatch: Any) -> None:
    def failed(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("runs/9"):
            return httpx.Response(
                200, json={"name": "x", "done": True, "error": {"message": "too big"}}
            )
        return fake.handler(request)

    gam._http = httpx.Client(transport=httpx.MockTransport(failed))
    with pytest.raises(ConnectorError, match="too big"):
        gam.report(q())


def test_native_report(gam: GamLiveConnector, fake: FakeGam) -> None:
    out = gam.native_report(
        date(2026, 12, 4),
        date(2026, 12, 5),
        ["DEVICE_CATEGORY_NAME"],
        ["AD_REQUESTS", "IMPRESSIONS", "REVENUE", "CLICKS", "X", "Y"],
        {"LINE_ITEM_NAME": ["Contoso"]},
        interval="day",
    )
    assert fake.created[0]["dimensions"] == ["DATE", "DEVICE_CATEGORY_NAME"]
    assert out["rows"][0]["DATE"] == "2026-12-04" and out["rows"][0]["REVENUE"] == 3.25
    gam.native_report(date(2026, 12, 4), date(2026, 12, 4), [], ["IMPRESSIONS"], None, "hour")
    assert fake.created[1]["dimensions"] == ["DATE", "HOUR"]


# ---------------------------------------------------------------------- forecast (SOAP)
def test_prospective_xml_order_and_validation(gam: GamLiveConnector) -> None:
    unit = gam.entities(EntityType.AD_UNIT)[0]
    req = fc.ForecastRequest(
        units=[unit],
        start=date(2026, 12, 10),
        end=date(2026, 12, 20),
        goal=500_000,
        sizes=["300x250"],
        countries=["US", "2124"],
    )
    xml = fc.prospective_xml(req, "America/New_York")
    order = [
        "<startDateTime>",
        "<endDateTime>",
        "<lineItemType>",
        "<costType>",
        "<creativePlaceholders>",
        "<environmentType>",
        "<primaryGoal>",
        "<targeting>",
    ]
    positions = [xml.index(tag) for tag in order]
    assert positions == sorted(positions)
    assert "<adUnitId>55</adUnitId>" in xml and "<id>2840</id>" in xml and "<id>2124</id>" in xml
    with pytest.raises(ConnectorError, match="geo id"):
        fc.prospective_xml(req.__class__(**{**req.__dict__, "countries": ["ZZ"]}), "UTC")
    with pytest.raises(ConnectorError, match="300x250"):
        fc.prospective_xml(req.__class__(**{**req.__dict__, "sizes": ["big"]}), "UTC")
    bad_unit = unit.model_copy(update={"id": "au-x"})
    with pytest.raises(ConnectorError, match="not a GAM id"):
        fc.prospective_xml(req.__class__(**{**req.__dict__, "units": [bad_unit]}), "UTC")


def test_live_forecast_via_soap(gam: GamLiveConnector, fake: FakeGam) -> None:
    unit = gam.entities(EntityType.AD_UNIT)[0]
    req = fc.ForecastRequest(units=[unit], start=date(2026, 12, 10), end=date(2026, 12, 20))
    out = fc.forecast(gam, req, date(2026, 12, 5))
    assert out["available_impressions"] == 400_000 and out["possible_impressions"] == 650_000
    assert out["contending_line_items"][0] == {
        "id": "li-1",
        "contending_impressions": 300_000,
        "name": "Contoso – Spring – Display 1",
    }
    assert "ForecastService" in out["method"]
    assert "<networkCode>1234</networkCode>" in fake.soap_body
    assert "getAvailabilityForecast" in fake.soap_body
    assert "<goalType>" in fake.soap_body
    no = fc.forecast(gam, fc.ForecastRequest(**{**req.__dict__, "goal": 800_000}), date.today())
    assert no["verdict"].startswith("No") and no["shortfall"] == 400_000
    risk = fc.forecast(gam, fc.ForecastRequest(**{**req.__dict__, "goal": 500_000}), date.today())
    assert risk["verdict"].startswith("Only with risk")


def test_live_forecast_existing_line(gam: GamLiveConnector, fake: FakeGam) -> None:
    li = gam.entity("li-1")
    assert li is not None
    out = fc.forecast_line(gam, li, date(2026, 12, 5))
    assert "<lineItemId>1</lineItemId>" in fake.soap_body
    assert out["available_impressions"] == 400_000
    adx = gam.entities(EntityType.LINE_ITEM)[1]
    with pytest.raises(ConnectorError, match="STANDARD and SPONSORSHIP"):
        fc.forecast_line(gam, adx, date(2026, 12, 5))


def test_soap_fault_and_empty() -> None:
    with pytest.raises(ConnectorError, match="RequiredError"):
        fc.parse_forecast(SOAP_FAULT)
    empty = '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"/>'
    with pytest.raises(ConnectorError, match="no result"):
        fc.parse_forecast(empty)


def test_soap_http_error(gam: GamLiveConnector) -> None:
    gam._http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500, text="x")))
    with pytest.raises(ConnectorError, match="HTTP 500"):
        fc.soap_forecast(gam, None, "li-1")


# ---------------------------------------------------------------------- opt-in live smoke test
@pytest.mark.live
def test_live_gam_smoke() -> None:  # pragma: no cover - needs real credentials
    from openads_gam.auth import ServiceAccountTokens

    if not os.environ.get("GAM_NETWORK_CODE") or not os.environ.get("GAM_SERVICE_ACCOUNT_KEY"):
        pytest.skip("set GAM_NETWORK_CODE and GAM_SERVICE_ACCOUNT_KEY in .env")
    c = GamLiveConnector(
        os.environ["GAM_NETWORK_CODE"],
        ServiceAccountTokens(os.environ["GAM_SERVICE_ACCOUNT_KEY"]),
    )
    assert c.describe()["timezone"]
    c.entities(EntityType.AD_UNIT)
    y = date.today().toordinal() - 1
    rep = c.report(
        ReportQuery(
            start_date=date.fromordinal(y - 6),
            end_date=date.fromordinal(y),
            dimensions=[D.DATE],
        )
    )
    assert all("date" in r.dimensions for r in rep.rows)  # test networks may have no rows
