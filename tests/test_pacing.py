"""G3: pacing report and delivery doctor find every planted pacing scenario."""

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

from openads_gam.pacing import compute_pacing, diagnose
from openads_gam.product import PRODUCT


def tool(rt: Runtime, name: str):  # type: ignore[no-untyped-def]
    return {s.name: s.fn for s in all_tools(PRODUCT, rt)}[name]


def by_id(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {li["line_item_id"]: li for li in report["line_items"]}


def causes(out: dict[str, Any]) -> list[str]:
    return [c["cause"] for c in out["causes"]]


def test_pacing_report_classifies_every_line(rt: Runtime) -> None:
    rep = tool(rt, "gam_pacing_report")()
    lis = by_id(rep)
    assert rep["as_of"] == END.isoformat()
    assert {k: v["status"] for k, v in lis.items()} == {
        "li-5101": "not delivering",
        "li-5601": "not delivering",
        PLANTED["underpacing_competition"]["line_item"]: "at risk",
        PLANTED["underdelivery_gam"]["line_item"]: "under-pacing",
        PLANTED["overpacing_gam"]["line_item"]: "over-pacing",
        "li-5002": "on pace",
        "li-5301": "on pace",
    }
    # Worst first.
    assert list(lis)[:2] == ["li-5101", "li-5601"] and list(lis)[-2:] == ["li-5002", "li-5301"]
    over = lis["li-5401"]
    assert over["pace"] > 2.2 and over["days_early"] > 10
    assert over["goal_reached_on"] == (END + timedelta(days=3)).isoformat()
    assert "revenue_at_risk" not in over
    under = lis["li-5001"]
    assert 0.5 < under["pace"] < 0.6 and under["revenue_at_risk"]["amount"] > 10_000
    assert under["required_daily"] > under["recent_daily"]
    assert lis["li-5501"]["flight"]["days_left"] == 2
    assert not rep["verdict"].endswith("..") and "USD of booked revenue" in rep["verdict"]
    assert rep["counts"]["not delivering"] == 2


def test_pacing_filters(rt: Runtime) -> None:
    pr = tool(rt, "gam_pacing_report")
    assert set(by_id(pr(status="over-pacing"))) == {"li-5401"}
    assert set(by_id(pr(status="problems"))) == {
        "li-5101",
        "li-5601",
        "li-5501",
        "li-5001",
        "li-5401",
    }
    assert set(by_id(pr(search="tailspin"))) == {"li-5001", "li-5002"}
    with pytest.raises(ConnectorError, match="status must be"):
        pr(status="behind")


def test_pacing_before_a_flight_starts(rt: Runtime) -> None:
    day = END - timedelta(days=5)
    lis = by_id(tool(rt, "gam_pacing_report")(as_of=day.isoformat()))
    assert lis["li-5601"]["status"] == "not started"
    assert lis["li-5601"]["delivered_impressions"] == 0


def test_doctor_underdelivery_targeting(rt: Runtime) -> None:
    out = tool(rt, "gam_delivery_doctor")("li-5001")
    assert out["status"] == "under-pacing" and "55%" in out["verdict"]
    assert causes(out)[:2] == ["narrow_key_value_targeting", "tight_frequency_cap"]
    assert out["causes"][0]["assumed"]
    assert all(c["fix"] for c in out["causes"])


def test_doctor_competition(rt: Runtime) -> None:
    out = tool(rt, "gam_delivery_doctor")("Alpine Ski House")
    assert out["status"] == "at risk"
    top = out["causes"][0]
    assert top["cause"] == "higher_priority_competition" and top["severity"] == "high"
    assert any("li-5201" in k for k in top["evidence"]["higher_priority_share"])
    assert "not_enough_inventory" in causes(out)


def test_doctor_creatives(rt: Runtime) -> None:
    doctor = tool(rt, "gam_delivery_doctor")
    size = doctor(PLANTED["creative_size_mismatch"]["line_item"])
    assert causes(size) == ["creative_size_mismatch"]
    approval = doctor(PLANTED["creative_not_approved"]["line_item"])
    assert causes(approval) == ["creatives_not_approved"]
    assert set(approval["causes"][0]["evidence"]["creatives"]) == {"cr-7601", "cr-7602"}
    assert approval["recent_changes"][0]["entity_id"] == "cr-7601"
    assert "not delivering." in approval["verdict"]


def test_doctor_overpacing_and_on_pace(rt: Runtime) -> None:
    doctor = tool(rt, "gam_delivery_doctor")
    over = doctor("li-5401")
    assert causes(over) == ["delivery_rate_type"]
    assert over["recent_changes"][0]["new_value"] == "AS_FAST_AS_POSSIBLE"
    ok = doctor("li-5002")
    assert ok["status"] == "on pace" and ok["causes"] == []
    assert ok["verdict"].endswith("nothing needs fixing.")
    assert ok["recent_changes"][0]["field"] == "frequency_cap"  # shown as context


def test_doctor_errors(rt: Runtime) -> None:
    doctor = tool(rt, "gam_delivery_doctor")
    with pytest.raises(ConnectorError, match="no GAM line item"):
        doctor("nothing like this")
    with pytest.raises(ConnectorError, match="not a line item"):
        doctor("yg-9201")


def test_doctor_synthetic_edge_cases(rt: Runtime) -> None:
    c = rt.one("gam")
    base = c.entity("li-5002")
    assert base is not None
    paused = base.model_copy(update={"status": "paused"})
    assert "not_active" in causes(diagnose(c, paused, END))
    bare = base.model_copy(
        update={"attributes": {**base.attributes, "creatives": [], "goal_impressions": None}}
    )
    out = diagnose(c, bare, END)
    assert out["status"] == "not paced" and causes(out) == ["no_creatives"]
    assert "pacing" not in out
    under = c.entity("li-5001")
    assert under is not None
    partial = under.model_copy(
        update={"attributes": {**under.attributes, "sizes": ["640x480v", "300x250"]}}
    )
    assert compute_pacing(c, [partial], END)[0].status == "under-pacing"
    assert "missing_creative_sizes" in causes(diagnose(c, partial, END))
    sponsorship = c.entity("li-5201")
    assert sponsorship is not None
    assert diagnose(c, sponsorship, END)["status"] == "not paced"


@pytest.mark.anyio
async def test_pacing_tools_over_mcp(rt: Runtime) -> None:
    async with Client(build_server(PRODUCT, rt, "adops")) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        res = await client.call_tool("gam_pacing_report", {"status": "over-pacing"})
    assert {"gam_pacing_report", "gam_delivery_doctor"} <= names
    assert not res.is_error
    assert res.structured_content["line_items"][0]["line_item_id"] == "li-5401"
