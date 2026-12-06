"""G4: demand channels, partner leaderboard, unfilled, viewability and pricing-rule review."""

from datetime import timedelta
from typing import Any

import pytest
from conftest import END
from mcp import Client
from openads_core.connectors.base import ConnectorError
from openads_core.connectors.demo.world import PLANTED
from openads_core.runtime import Runtime
from openads_core.server import build_server
from openads_core.tools import all_tools

from openads_gam.product import PRODUCT


def tool(rt: Runtime, name: str):  # type: ignore[no-untyped-def]
    return {s.name: s.fn for s in all_tools(PRODUCT, rt)}[name]


def test_demand_channels(rt: Runtime) -> None:
    out = tool(rt, "gam_demand_channels")()
    chans = {c["demand_channel"]: c for c in out["channels"]}
    assert len(chans) == 7 and out["channels"][0]["demand_channel"] == "Ad server"
    assert abs(sum(c["revenue_share"] for c in out["channels"]) - 1) < 0.001
    assert chans["Preferred Deals"]["ecpm"]["amount"] > chans["Ad Exchange"]["ecpm"]["amount"]
    # The planted AdX drop yesterday makes Ad Exchange the biggest faller this week.
    assert "Ad Exchange fell most" in out["verdict"]
    assert chans["House"]["revenue_change"] is None
    assert out["period"] == [(END - timedelta(days=6)).isoformat(), END.isoformat()]


def test_partner_leaderboard(rt: Runtime) -> None:
    lb = tool(rt, "gam_partner_leaderboard")
    out = lb()
    board = out["partners"]
    assert board[0]["demand_partner"] == "Google Ad Exchange"
    assert {b["demand_partner"] for b in board}.isdisjoint({"Direct", "House"})
    weak = next(b for b in board if b["demand_partner"] == "Osprey Ads")
    assert weak["flags"] and any("timeouts" in f for f in weak["flags"])
    flagged = [b["demand_partner"] for b in board if b["flags"]]
    assert flagged == ["Osprey Ads"]  # deals are not judged on win rate
    assert PLANTED["weak_open_bidding_partner"]["demand"] == "yg-9202"
    assert "Osprey Ads on Open Bidding" in out["verdict"]
    ob = lb(demand_channel="Open Bidding")
    assert [b["demand_partner"] for b in ob["partners"]] == ["Kestrel Exchange", "Osprey Ads"]
    everyone = lb(include_direct=True)
    assert everyone["partners"][0]["demand_partner"] == "Direct"
    assert "leads with" in everyone["verdict"]
    assert lb(demand_channel="Programmatic Guaranteed")["partners"] == []


def test_unfilled_analysis(rt: Runtime) -> None:
    un = tool(rt, "gam_unfilled_analysis")
    out = un(format="display")
    assert out["breakdowns"]["ad_size"][0]["ad_size"] == PLANTED["weak_size_fill"]["size"]
    assert out["breakdowns"]["ad_unit"][0]["ad_unit"].startswith("fabrikam-living")
    assert "320x50" in out["verdict"]
    sizes = out["breakdowns"]["ad_size"]
    assert abs(sum(s["share_of_unfilled"] for s in sizes) - 1) < 0.001
    only = un(by="device")
    assert set(only["breakdowns"]) == {"device"}
    with pytest.raises(ConnectorError, match="by must use"):
        un(by="browser")


def test_viewability(rt: Runtime) -> None:
    out = tool(rt, "gam_viewability")()
    low = [u for u in out["ad_units"] if u["below_threshold"]]
    assert [u["ad_unit"] for u in low] == ["acme-news/mobile/article_mid"]
    assert out["ad_units"][0]["viewability_rate"] == pytest.approx(0.38, abs=0.01)
    assert "article_mid" in out["verdict"]
    strict = tool(rt, "gam_viewability")(threshold=0.7)
    assert len([u for u in strict["ad_units"] if u["below_threshold"]]) > 1


def _by_issue(out: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    res: dict[str, list[dict[str, Any]]] = {}
    for f in out["findings"]:
        res.setdefault(f["issue"], []).append(f)
    return res


def test_pricing_rules_review(rt: Runtime) -> None:
    out = tool(rt, "gam_pricing_rules_review")()
    issues = _by_issue(out)
    # Planted: the Northwind video floor raise 10 days ago cost revenue per request.
    change = issues["floor_change_cost_revenue"][0]
    assert change["pricing_rule_id"] == "pr-401" and out["findings"][0] is change
    rules = {r["pricing_rule_id"]: r for r in out["pricing_rules"]}
    last = rules["pr-401"]["last_floor_change"]
    assert last["ecpm_change"] > 0.15 and last["fill_change"] < -0.3
    # Planted: pr-404 sits above where Fabrikam's demand clears.
    above = issues["floor_above_clearing"]
    assert [f["pricing_rule_id"] for f in above] == [
        PLANTED["upr_floor_above_clearing"]["pricing_rule"]
    ]
    assert above[0]["severity"] == "high"
    assert rules["pr-404"]["floor_to_ecpm"] > 1.5
    # Planted: two rules on one unit; the higher price wins.
    overlap = issues["overlapping_rules"][0]
    assert overlap["ad_unit"] == PLANTED["upr_overlap"]["ad_unit"]
    assert overlap["pricing_rule_ids"] == ["pr-404", "pr-403"]
    assert [f["pricing_rule_id"] for f in issues["floor_well_below_clearing"]] == ["pr-403"]
    assert "pr-402" not in {f.get("pricing_rule_id") for f in out["findings"]}


def test_pricing_review_without_recent_change(rt: Runtime) -> None:
    # Long before the floor raise: no change compared, and nothing to compare inside the window.
    start = (END - timedelta(days=60)).isoformat()
    out = tool(rt, "gam_pricing_rules_review")(start, (END - timedelta(days=54)).isoformat())
    assert "floor_change_cost_revenue" not in _by_issue(out)
    assert all("last_floor_change" not in r for r in out["pricing_rules"])


@pytest.mark.anyio
async def test_yield_profile_over_mcp(rt: Runtime) -> None:
    async with Client(build_server(PRODUCT, rt, "yield")) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        res = await client.call_tool("gam_demand_channels", {"start_date": "yesterday"})
    assert {
        "gam_demand_channels",
        "gam_partner_leaderboard",
        "gam_unfilled_analysis",
        "gam_viewability",
        "gam_pricing_rules_review",
    } <= names
    assert "gam_delivery_doctor" not in names
    assert not res.is_error
    assert res.structured_content["period"] == [END.isoformat(), END.isoformat()]
