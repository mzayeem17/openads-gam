"""gam_refresh_report: demo breakdown, and the live key-value report against a fake GAM API."""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from openads_core.cache import ReportCache
from openads_core.connectors.base import ConnectorError
from openads_core.guard import WriteGuard
from openads_core.reports import refresh as R
from openads_core.runtime import Runtime
from openads_core.tools.reports import build as core_reports
from test_live import NET, FakeGam, tokens

from openads_gam import refresh as rf
from openads_gam.live import GamLiveConnector
from openads_gam.tools import build

KEY = {
    "name": f"{NET}/customTargetingKeys/8801",
    "adTagName": "refresh",
    "displayName": "Refresh count",
    "type": "FREEFORM",
    "status": "ACTIVE",
    "reportableType": "CUSTOM_DIMENSION",
}
OTHER_KEY = KEY | {
    "name": f"{NET}/customTargetingKeys/8802",
    "adTagName": "section",
    "displayName": "Section",
    "reportableType": "ON",
}


def row(value: str, *metrics: Any) -> dict[str, Any]:
    """One ``fetchRows`` row: AD_REQUESTS, IMPRESSIONS, REVENUE, CLICKS, measurable, viewable."""
    vals = [{"doubleValue": m} if isinstance(m, float) else {"intValue": str(m)} for m in metrics]
    return {
        "dimensionValues": [{"stringValue": value}],
        "metricValueGroups": [{"primaryValues": vals}],
    }


ROWS = [
    row("1", 2600, 2000, 2.0, 2, 1900, 950),
    row("0", 7000, 6000, 12.0, 8, 5700, 3990),
    row("", 500, 400, 0.6, 0, 380, 200),
    row("2", 1400, 1000, 0.5, 0, 950, 300),
]


def tool(rt: Runtime, name: str) -> Any:
    return next(t.fn for t in build(rt) if t.name == name)


@pytest.fixture
def fake() -> FakeGam:
    f = FakeGam()
    f.keys = [OTHER_KEY, KEY]
    f.rows = ROWS
    return f


@pytest.fixture
def gam(fake: FakeGam) -> GamLiveConnector:
    return GamLiveConnector(
        "1234",
        tokens,
        cache=ReportCache(),
        client=httpx.Client(transport=httpx.MockTransport(fake.handler)),
        sleep=lambda s: None,
    )


@pytest.fixture
def live_rt(gam: GamLiveConnector, tmp_path: Path) -> Runtime:
    guard = WriteGuard(enabled=False, secret=b"k" * 32, audit_path=tmp_path / "audit.jsonl")
    return Runtime(
        connectors=[gam], guard=guard, cache=ReportCache(), today_override=date(2026, 12, 6)
    )


# ---------------------------------------------------------------------- demo
def test_demo_breakdown_is_judged(rt: Runtime) -> None:
    out = tool(rt, "gam_refresh_report")()
    by = out["by_refresh"]
    assert [x["refresh"] for x in by["levels"]] == ["0", "1", "2", "3+"]
    assert by["suggested_cap"] == "1" and "capping at 1" in out["verdict"]
    assert [x["worth_serving"] for x in by["levels"]] == [True, True, False, False]
    assert out["measure"].startswith("revenue per 1,000 ad requests")
    assert any("No page views" in a for a in out["assumptions"])
    assert any("Demo data" in a for a in out["assumptions"])
    assert out == tool(rt, "gam_refresh_report")()  # deterministic
    # the split adds up to the demo network's own totals
    total = tool(rt, "gam_report")(metrics="IMPRESSIONS,REVENUE")["rows"][0]
    assert out["totals"]["impressions"] == pytest.approx(total["IMPRESSIONS"], abs=2)
    assert out["totals"]["revenue"] == pytest.approx(total["REVENUE"], abs=0.05)


def test_csv_feeds_refresh_impact(rt: Runtime) -> None:
    out = tool(rt, "gam_refresh_report")(start_date="last_14_days")
    table = R.read_test(out["csv"])
    assert table.has_refresh and not table.has_group and not table.has_page_views
    judged = next(t.fn for t in core_reports(rt) if t.name == "refresh_impact")(report=out["csv"])
    assert judged["by_refresh"] == out["by_refresh"]
    assert any("No page views" in a for a in judged["assumptions"])


def test_demo_ad_units_and_page_views(rt: Runtime) -> None:
    f = tool(rt, "gam_refresh_report")
    one = f(ad_units="acme-news/desktop/leaderboard", page_views=50_000)
    assert one["ad_units"] == ["acme-news/desktop/leaderboard"]
    assert one["totals"]["impressions"] < f()["totals"]["impressions"]
    assert one["measure"].startswith("page RPM") and one["totals"]["page_rpm"] > 0
    assert not any("No page views" in a for a in one["assumptions"])
    assert "page_views" in one["csv"].splitlines()[0]
    assert R.read_test(one["csv"]).has_page_views
    with pytest.raises(ConnectorError, match="no GAM ad unit"):
        f(ad_units="nope")


def test_breakdown_edges() -> None:
    with pytest.raises(ValueError, match="returned no rows"):
        rf.breakdown([])
    with pytest.raises(ValueError, match=r"found \['\(empty\)', 'true'\]"):
        rf.breakdown([{"value": "true", "IMPRESSIONS": 5}, {"value": "", "IMPRESSIONS": 5}])
    even = rf.breakdown(
        [{"value": v, "IMPRESSIONS": 1000, "REVENUE": 2.0, "CLICKS": 1} for v in ("0", "1")]
    )
    assert even["analysis"]["by_refresh"]["suggested_cap"] == "1"
    assert even["csv"].splitlines()[0] == "refresh_count,impressions,revenue,clicks"


# ---------------------------------------------------------------------- live (fake API)
def test_key_lookup(gam: GamLiveConnector, fake: FakeGam) -> None:
    k = gam.custom_key("Refresh")
    assert k == {
        "id": "8801",
        "name": "refresh",
        "status": "ACTIVE",
        "reportable_type": "CUSTOM_DIMENSION",
    }
    n = len(fake.calls)
    assert gam.custom_key("refresh") == k and len(fake.calls) == n  # cached
    assert gam.custom_key("Refresh count")["id"] == "8801"  # display name
    assert gam.custom_key("8802")["name"] == "section"  # id
    with pytest.raises(ConnectorError, match="no GAM key-value key named 'rfc'"):
        gam.custom_key("rfc")


def test_key_value_report_definition_and_rows(gam: GamLiveConnector, fake: FakeGam) -> None:
    out = gam.key_value_report(
        "refresh", date(2026, 12, 1), date(2026, 12, 5), filters={"AD_UNIT_NAME": ["au-55"]}
    )
    d = fake.created[0]
    assert d["customDimensionKeyIds"] == ["8801"]
    assert d["dimensions"] == ["CUSTOM_DIMENSION_0_VALUE"]
    assert d["metrics"][:3] == ["AD_REQUESTS", "IMPRESSIONS", "REVENUE"]
    flt = d["filters"][0]["fieldFilter"]
    assert flt["field"] == {"dimension": "AD_UNIT_ID"} and flt["values"] == [{"intValue": "55"}]
    assert out["rows"][1] == {
        "value": "0",
        "AD_REQUESTS": 7000,
        "IMPRESSIONS": 6000,
        "REVENUE": 12.0,
        "CLICKS": 8,
        "ACTIVE_VIEW_MEASURABLE_IMPRESSIONS": 5700,
        "ACTIVE_VIEW_VIEWABLE_IMPRESSIONS": 3990,
    }
    assert out["currency"] == "EUR" and out["cached"] is False and out["notes"] == []
    assert gam.key_value_report("refresh", date(2026, 12, 1), date(2026, 12, 5))["rows"]
    assert all(m == "GET" or p.endswith(("/reports", ":run")) for m, p in fake.calls)  # read-only


def test_key_must_be_custom_dimension(gam: GamLiveConnector, fake: FakeGam) -> None:
    with pytest.raises(ConnectorError, match="not reportable as a custom dimension"):
        gam.key_value_report("section", date(2026, 12, 1), date(2026, 12, 5))
    assert fake.created == []


def test_falls_back_without_ad_requests(gam: GamLiveConnector, fake: FakeGam) -> None:
    fake.reject_metric = "AD_REQUESTS"
    fake.rows = [row("0", 6000, 12.0, 8, 5700, 3990), row("1", 2000, 2.0, 2, 1900, 950)]
    out = gam.key_value_report("refresh", date(2026, 12, 1), date(2026, 12, 5))
    assert "AD_REQUESTS" not in out["metrics"] and "AD_REQUESTS" not in out["rows"][0]
    assert out["rows"][0]["IMPRESSIONS"] == 6000 and "ad requests" in out["notes"][0]
    fake.reject_metric = "IMPRESSIONS"
    with pytest.raises(ConnectorError, match="HTTP 400"):
        gam.key_value_report("refresh", date(2026, 11, 1), date(2026, 11, 5))


def test_live_tool(live_rt: Runtime, fake: FakeGam) -> None:
    out = tool(live_rt, "gam_refresh_report")(
        ad_units="contoso/home/top",
        start_date="2026-12-01",
        end_date="2026-12-05",
        page_views=2000,
    )
    assert out["key"]["id"] == "8801" and out["ad_units"] == ["contoso/home/top"]
    by = out["by_refresh"]
    assert [x["refresh"] for x in by["levels"]] == ["0", "1", "2"]
    assert by["suggested_cap"] == "1"  # level 2: 32 % viewable, eCPM a quarter of the first
    assert by["levels"][0]["viewability"] == pytest.approx(0.7)
    assert out["totals"]["page_rpm"] == pytest.approx(14.5 / 2000 * 1000)
    assert out["totals"]["impressions_per_page_view"] == pytest.approx(4.5)
    assert out["other_values"][0]["impressions"] == 400
    assert any("400 impressions had no refresh count" in a for a in out["assumptions"])
    assert out["currency"] == "EUR" and out["timezone"] == "America/Los_Angeles"
    assert out["csv"].splitlines()[1] == "0,2000,7000,6000,12.0,5700,3990,8"
    fake.rows = []
    with pytest.raises(ConnectorError, match="GAM returned no rows"):
        tool(live_rt, "gam_refresh_report")(start_date="2026-11-01", end_date="2026-11-05")


# ---------------------------------------------------------------------- opt-in live test
@pytest.mark.live
def test_live_refresh_key_report() -> None:  # pragma: no cover - needs real credentials
    from openads_gam.auth import ServiceAccountTokens

    if not os.environ.get("GAM_NETWORK_CODE") or not os.environ.get("GAM_SERVICE_ACCOUNT_KEY"):
        pytest.skip("set GAM_NETWORK_CODE and GAM_SERVICE_ACCOUNT_KEY in .env")
    c = GamLiveConnector(
        os.environ["GAM_NETWORK_CODE"],
        ServiceAccountTokens(os.environ["GAM_SERVICE_ACCOUNT_KEY"]),
    )
    name = os.environ.get("GAM_REFRESH_KEY", "refresh")
    try:
        key = c.custom_key(name)
    except ConnectorError as exc:
        if "no GAM key-value key" in str(exc):
            pytest.skip(f"this network has no key named {name!r} (set GAM_REFRESH_KEY)")
        raise
    if key["reportable_type"] != "CUSTOM_DIMENSION":
        pytest.skip(f"key {name!r} is not a custom dimension in this network")
    end = date.today() - timedelta(days=1)
    out = c.key_value_report(name, end - timedelta(days=6), end)
    assert all("value" in r for r in out["rows"])  # test networks may have no rows
