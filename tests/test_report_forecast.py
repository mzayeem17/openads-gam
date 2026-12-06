"""gam_report and gam_forecast in demo mode, and service-account auth."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client
from openads_core.connectors.base import ConnectorError
from openads_core.runtime import Runtime
from openads_core.server import build_server
from openads_core.tools import all_tools

from openads_gam.auth import SCOPE_ADMANAGER, SCOPE_SOAP, ServiceAccountTokens
from openads_gam.product import PRODUCT
from openads_gam.vocab import gam_metric, report_value


def tool(rt: Runtime, name: str):  # type: ignore[no-untyped-def]
    return {s.name: s.fn for s in all_tools(PRODUCT, rt)}[name]


# ---------------------------------------------------------------------- gam_report (demo)
def test_gam_report_demand_channels(rt: Runtime) -> None:
    out = tool(rt, "gam_report")(
        dimensions="DEMAND_CHANNEL_NAME", metrics="IMPRESSIONS,REVENUE,AVERAGE_ECPM"
    )
    rows = out["rows"]
    assert out["verdict"].startswith(f"{len(rows)} GAM row(s)")
    assert rows[0]["DEMAND_CHANNEL_NAME"] == "Ad Exchange"  # sorted by the first metric
    assert isinstance(rows[0]["IMPRESSIONS"], int) and isinstance(rows[0]["REVENUE"], float)
    assert {r["DEMAND_CHANNEL_NAME"] for r in rows} >= {"Ad server", "Open Bidding"}


def test_gam_report_daily_filtered_and_limited(rt: Runtime) -> None:
    out = tool(rt, "gam_report")(
        dimensions=["AD_UNIT_NAME"],
        metrics=["AD_REQUESTS", "FILL_RATE", "UNFILLED_IMPRESSIONS"],
        start_date="last 3 days",
        filters={"AD_UNIT_ID": ["au-1004"]},
        interval="day",
        limit=2,
    )
    assert len(out["rows"]) == 2 and "showing top 2 of 3" in out["notes"][-1]
    row = out["rows"][0]
    assert set(row) == {"DATE", "AD_UNIT_NAME", "AD_REQUESTS", "FILL_RATE", "UNFILLED_IMPRESSIONS"}
    assert 0 < row["FILL_RATE"] < 1
    hourly = tool(rt, "gam_report")(metrics="IMPRESSIONS", start_date="yesterday", interval="hour")
    assert len(hourly["rows"]) == 24 and "HOUR" in hourly["rows"][0]


def test_gam_report_errors(rt: Runtime) -> None:
    r = tool(rt, "gam_report")
    with pytest.raises(ConnectorError, match="interval"):
        r(interval="week")
    with pytest.raises(ConnectorError, match="cannot report by"):
        r(dimensions="PROGRAMMATIC_CHANNEL_NAME")
    with pytest.raises(ConnectorError, match="cannot filter"):
        r(filters={"KEY_VALUES_NAME": ["x"]})
    with pytest.raises(ConnectorError, match="cannot compute"):
        r(metrics="TOTAL_LINE_ITEM_LEVEL_CPM_AND_CPC_REVENUE")


def test_gam_metric_and_values() -> None:
    from openads_core.model import MetricRow

    empty = MetricRow()
    assert gam_metric(empty, "FILL_RATE") is None and gam_metric(empty, "NOPE") is None
    assert report_value({"intValue": "5"}) == 5
    assert report_value({"intValue": "2500000"}, "REVENUE") == 2.5  # micros
    assert report_value({"boolValue": True}) is True
    assert report_value({"stringListValue": {"values": ["a"]}}) == ["a"]
    assert report_value({}) is None


# ---------------------------------------------------------------------- gam_forecast (demo)
def test_forecast_prospective(rt: Runtime) -> None:
    f = tool(rt, "gam_forecast")
    ok = f(
        ad_units="au-3001, northwind-video/video/midroll",
        start_date="2026-12-10",
        end_date="2026-12-31",
        goal_impressions=1_500_000,
        sizes="640x480v",
        countries="US",
    )
    assert ok["verdict"].startswith("Yes") and ok["method"] == "estimate from history"
    assert ok["contending_line_items"][0]["id"] == "li-5001"  # competes for the video units
    assert ok["available_impressions"] < ok["matched_impressions"]
    assert any("28 days" in a for a in ok["assumed"])
    big = f(
        ad_units="au-3001",
        start_date="2026-12-10",
        end_date="2026-12-12",
        goal_impressions=50_000_000,
    )
    assert big["verdict"].startswith("No") and big["shortfall"] > 0
    none = f(ad_units="au-3001", start_date="2026-12-10", end_date="2026-12-12", sizes="1x1")
    assert none["verdict"].startswith("No matching inventory")
    open_ = f(ad_units="au-1001", start_date="2026-12-10", end_date="2026-12-12")
    assert open_["verdict"].startswith("About")


def test_forecast_existing_line(rt: Runtime) -> None:
    out = tool(rt, "gam_forecast")(line_item="li-5001")
    assert out["line_item"]["id"] == "li-5001"
    assert all(x["id"] != "li-5001" for x in out["contending_line_items"])  # not itself
    with pytest.raises(ConnectorError, match="STANDARD and SPONSORSHIP"):
        tool(rt, "gam_forecast")(line_item="li-9001")


def test_forecast_errors(rt: Runtime) -> None:
    f = tool(rt, "gam_forecast")
    with pytest.raises(ConnectorError, match="no GAM line item"):
        f(line_item="nothing like this")
    with pytest.raises(ConnectorError, match="STANDARD or SPONSORSHIP"):
        f(
            ad_units="au-1001",
            start_date="2026-12-10",
            end_date="2026-12-11",
            line_item_type="HOUSE",
        )
    with pytest.raises(ConnectorError, match="start_date and end_date"):
        f(ad_units="au-1001")
    with pytest.raises(ConnectorError, match="before"):
        f(ad_units="au-1001", start_date="2026-12-10", end_date="2026-12-01")
    with pytest.raises(ConnectorError, match="no GAM ad unit"):
        f(ad_units="li-5001", start_date="2026-12-10", end_date="2026-12-11")
    with pytest.raises(ConnectorError, match="at least one ad unit"):
        f(start_date="2026-12-10", end_date="2026-12-11")


@pytest.mark.anyio
async def test_new_tools_by_profile(rt: Runtime) -> None:
    for profile, expected in (
        ("adops", {"gam_report", "gam_forecast"}),
        ("yield", {"gam_report", "gam_forecast"}),
        ("troubleshoot", {"gam_report"}),
    ):
        async with Client(build_server(PRODUCT, rt, profile)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
        assert expected <= names
        if profile == "troubleshoot":
            assert "gam_forecast" not in names


# ---------------------------------------------------------------------- auth
def _key_info() -> dict[str, Any]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return {
        "type": "service_account",
        "client_email": "openads-test@example.iam.gserviceaccount.com",
        "private_key": pem,
        "private_key_id": "k1",
        "token_uri": "https://oauth2.example/token",
    }


def test_service_account_tokens(tmp_path: Path) -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
        seen.append(form)
        return httpx.Response(200, json={"access_token": f"t{len(seen)}", "expires_in": 3600})

    now = [1_000_000.0]
    info = _key_info()
    path = tmp_path / "key.json"
    path.write_text(json.dumps(info))
    tokens = ServiceAccountTokens(
        key_file=path,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=lambda: now[0],
    )
    assert tokens() == "t1" and tokens((SCOPE_ADMANAGER,)) == "t1"  # cached
    assert tokens((SCOPE_SOAP,)) == "t2"  # separate token per scope
    now[0] += 3400  # within 5 minutes of expiry → refresh
    assert tokens() == "t3"
    assert seen[0]["grant_type"].endswith("jwt-bearer")
    payload = seen[0]["assertion"].split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert claims["iss"] == info["client_email"] and claims["aud"] == info["token_uri"]
    assert "admanager" in claims["scope"]


def test_service_account_errors(tmp_path: Path) -> None:
    with pytest.raises(ConnectorError, match="GAM_SERVICE_ACCOUNT_KEY"):
        ServiceAccountTokens()
    with pytest.raises(ConnectorError, match="missing 'private_key'"):
        ServiceAccountTokens(key_info={"client_email": "x"})
    bad = ServiceAccountTokens(
        key_info=_key_info(),
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(400, text="invalid_grant"))
        ),
    )
    with pytest.raises(ConnectorError, match="invalid_grant"):
        bad()
