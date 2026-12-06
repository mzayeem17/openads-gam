"""G6: guarded creation and bulk edits. Every write is dry-run first and needs a confirm token."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import END
from mcp import Client
from openads_core.connectors.base import ConnectorError
from openads_core.guard import WriteBlocked
from openads_core.model import EntityType
from openads_core.runtime import Runtime
from openads_core.server import build_server
from openads_core.tools import all_tools

from openads_gam.product import PRODUCT
from openads_gam.writes import GRANULARITIES, LineItemSpec, price_buckets

ORDER = "Northwind Traders – Spring Launch"
IO = (
    "line_name,start_date,end_date,impressions,cpm,geo,sizes,frequency_cap,type\n"
    f'{ORDER} – Display,2026-12-10,2027-01-10,"500,000",$7.50,US,300x250;728x90,'
    "3 per day,standard\n"
)


def tool(rt: Runtime, name: str):  # type: ignore[no-untyped-def]
    return {s.name: s.fn for s in all_tools(PRODUCT, rt)}[name]


def apply(rt: Runtime, name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Dry run, then apply with the token (what a user approval looks like)."""
    dry = tool(rt, name)(*args, **kwargs)
    assert "Nothing was changed" in dry["verdict"]
    out: dict[str, Any] = tool(rt, name)(
        *args, **kwargs, dry_run=False, confirm_token=dry["confirm_token"]
    )
    assert out["verdict"].startswith("Applied")
    return out


def test_create_order_flow(rt: Runtime) -> None:
    c = rt.one("gam")
    dry = tool(rt, "gam_create_order")(ORDER, "Northwind Traders")
    assert dry["writes_enabled"] and dry["confirm_token"]
    assert "will be created too" in dry["diff"]["warnings"][0]
    assert not any(o.name == ORDER for o in c.entities(EntityType.ORDER))
    # Refused without the token, and a token for a different order does not work.
    with pytest.raises(WriteBlocked, match="confirm_token"):
        tool(rt, "gam_create_order")(ORDER, "Northwind Traders", dry_run=False)
    with pytest.raises(WriteBlocked, match="does not match"):
        tool(rt, "gam_create_order")(
            ORDER + " 2", "Northwind Traders", dry_run=False, confirm_token=dry["confirm_token"]
        )
    tool(rt, "gam_create_order")(
        ORDER, "Northwind Traders", dry_run=False, confirm_token=dry["confirm_token"]
    )
    order = next(o for o in c.entities(EntityType.ORDER) if o.name == ORDER)
    assert order.status == "draft" and order.attributes["advertiser"] == "Northwind Traders"
    assert any(a.name == "Northwind Traders" for a in c.entities(EntityType.ADVERTISER))
    with pytest.raises(ConnectorError, match="already exists"):
        tool(rt, "gam_create_order")(ORDER, "Northwind Traders")
    # Known advertiser: no new advertiser entity.
    known = tool(rt, "gam_create_order")("Tailspin Toys – Spring", "Tailspin Toys")
    assert known["diff"]["warnings"] == [] and len(known["diff"]["changes"]) == 1
    with pytest.raises(ConnectorError, match="name and an advertiser"):
        tool(rt, "gam_create_order")(" ", "x")
    # Shows up in change history.
    now = datetime.now(UTC)
    hist = c.changes(now - timedelta(days=1), now + timedelta(days=1))
    assert any(ch.entity_id == order.id and ch.action == "create" for ch in hist)


def test_writes_disabled_blocks_everything(rt_readonly: Runtime) -> None:
    dry = tool(rt_readonly, "gam_create_order")(ORDER, "Northwind Traders")
    assert dry["writes_enabled"] is False and "confirm_token" not in dry
    assert "OPENADS_ENABLE_WRITES=1" in dry["next_step"]
    with pytest.raises(WriteBlocked, match="disabled"):
        tool(rt_readonly, "gam_create_order")(
            ORDER, "Northwind Traders", dry_run=False, confirm_token="x.y"
        )
    with pytest.raises(WriteBlocked, match="disabled"):
        tool(rt_readonly, "gam_bulk_update_line_items")(
            ["li-5001"], extend_days=3, dry_run=False, confirm_token="x.y"
        )


def test_create_line_items_from_io_and_specs(rt: Runtime) -> None:
    apply(rt, "gam_create_order", ORDER, "Northwind Traders")
    c = rt.one("gam")
    dry = tool(rt, "gam_create_line_items")(
        ORDER, io=IO, ad_units=["au-1002", "acme-news/desktop/leaderboard"]
    )
    warn = dry["diff"]["warnings"]
    assert any("no_creatives" in w for w in warn)  # pre-flight QA
    after = dry["diff"]["changes"][0]["after"]
    assert after["goal_impressions"] == 500_000 and after["rate"]["amount"] == 7.5
    assert after["targeted_units"] == ["au-1002", "au-1001"] and after["countries"] == ["US"]
    assert after["priority"] == 8 and after["status"] == "draft"
    tool(rt, "gam_create_line_items")(
        ORDER,
        io=IO,
        ad_units=["au-1002", "acme-news/desktop/leaderboard"],
        dry_run=False,
        confirm_token=dry["confirm_token"],
    )
    made = [e for e in c.entities(EntityType.LINE_ITEM) if e.name.startswith(ORDER)]
    assert len(made) == 1 and made[0].attributes["frequency_cap"] == "3 per day"
    with pytest.raises(ConnectorError, match="already used"):
        tool(rt, "gam_create_line_items")(ORDER, io=IO, ad_units=["au-1002"])
    spec = LineItemSpec(
        name=f"{ORDER} – Sponsorship",
        start_date=END,
        end_date=END.replace(day=20),
        cpm=12,
        line_item_type="sponsorship",
        ad_units=["au-1001"],
        sizes=["728x90"],
        creatives=["cr-7201"],
    )
    sp = tool(rt, "gam_create_line_items")(ORDER, line_items=[spec])
    assert sp["diff"]["changes"][0]["after"]["priority"] == 4
    assert any("not in the future" in w for w in sp["diff"]["warnings"])
    assert any("goal (medium)" in w for w in sp["diff"]["warnings"])


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"end_date": "2026-01-01"}, "before start_date"),
        ({"ad_units": []}, "at least one ad unit"),
        ({"ad_units": ["acme"]}, "did you mean"),
        ({"line_item_type": "deal"}, "line_item_type must be"),
        ({"delivery_rate_type": "slow"}, "delivery_rate_type must be"),
    ],
)
def test_create_line_items_validation(rt: Runtime, change: dict[str, Any], match: str) -> None:
    base = {
        "name": "Tailspin Toys – Q4 Holiday – Extra",
        "start_date": "2026-12-10",
        "end_date": "2026-12-20",
        "cpm": 5,
        "ad_units": ["au-1001"],
    }
    order = next(o for o in rt.one("gam").entities(EntityType.ORDER) if "Tailspin" in o.name)
    with pytest.raises(ConnectorError, match=match):
        tool(rt, "gam_create_line_items")(order.id, line_items=[LineItemSpec(**(base | change))])


def test_create_line_items_errors(rt: Runtime) -> None:
    with pytest.raises(ConnectorError, match="no GAM order"):
        tool(rt, "gam_create_line_items")("Nope", io=IO, ad_units=["au-1001"])
    with pytest.raises(ConnectorError, match="at least one line item"):
        tool(rt, "gam_create_line_items")("Tailspin Toys – Q4 Holiday")
    with pytest.raises(ConnectorError, match="missing"):
        tool(rt, "gam_create_line_items")(
            "Tailspin Toys – Q4 Holiday", io="line_name,cpm\nX,5\n", ad_units=["au-1001"]
        )


def test_price_buckets_match_prebid_counts() -> None:
    # Line items per bidder, from Prebid's price-granularity docs.
    expected = {"low": 11, "medium": 201, "high": 2001, "auto": 171, "dense": 425}
    assert {g: len(price_buckets(g)) for g in GRANULARITIES} == expected
    dense = price_buckets("dense")
    assert dense[:3] == ["0.00", "0.01", "0.02"] and "3.00" in dense and "3.05" in dense
    assert "3.01" not in dense[dense.index("3.00") + 1 :] and dense[-1] == "20.00"
    custom = price_buckets("custom", [{"increment": 0.25, "max": 1}, {"increment": 1, "max": 3}])
    assert custom == ["0.00", "0.25", "0.50", "0.75", "1.00", "2.00", "3.00"]
    with pytest.raises(ConnectorError, match="ranges"):
        price_buckets("custom")
    with pytest.raises(ConnectorError, match="granularity must be"):
        price_buckets("fine")
    with pytest.raises(ConnectorError, match="higher max"):
        price_buckets("custom", [{"increment": 0.5, "max": 2}, {"increment": 0.1, "max": 1}])


def test_create_prebid_line_items(rt: Runtime) -> None:
    c = rt.one("gam")
    out = apply(
        rt,
        "gam_create_prebid_line_items",
        ["au-1001", "au-1002"],
        ["300x250", "728x90"],
        bidder="bluefinexchange_longname",
        granularity="dense",
    )
    plan = out["plan"]
    assert plan["line_items"] == 425 and plan["orders"] == 1
    assert plan["key"] == "hb_pb_bluefinexchang" and len(plan["key"]) == 20
    assert out["diff"]["changes_total"] == 2 + 1 + 1 + 425  # creatives, advertiser, order, lines
    assert len(out["diff"]["changes"]) == 12
    lines = [e for e in c.entities(EntityType.LINE_ITEM) if e.name.startswith("Prebid – ")]
    assert len(lines) == 425
    li = next(e for e in lines if e.attributes["rate"]["amount"] == 1.5)
    assert li.attributes["key_values"] == {"hb_pb_bluefinexchang": ["1.50"]}
    assert li.attributes["line_item_type"] == "PRICE_PRIORITY" and li.attributes["priority"] == 12
    puc = c.entity(li.attributes["creatives"][0])
    assert puc is not None and "%%PATTERN:hb_adid_bluefinexchange_longname%%" in str(
        puc.attributes["snippet"]
    )
    with pytest.raises(ConnectorError, match="already exists"):
        tool(rt, "gam_create_prebid_line_items")(
            ["au-1001"], ["300x250"], bidder="bluefinexchange_longname", granularity="dense"
        )
    # Top-bid keys, split across orders of at most 450 lines; reuses no creatives across keys.
    high = tool(rt, "gam_create_prebid_line_items")(["au-1001"], ["300x250"], granularity="high")
    assert high["plan"]["orders"] == 5 and high["plan"]["key"] == "hb_pb"
    assert "Prebid advertiser" not in str(high["diff"]["warnings"])
    with pytest.raises(ConnectorError, match="creative sizes"):
        tool(rt, "gam_create_prebid_line_items")(["au-1001"], [])


def test_bulk_update(rt: Runtime) -> None:
    c = rt.one("gam")
    out = apply(rt, "gam_bulk_update_line_items", search="Tailspin", extend_days=7, cpm=17.0)
    assert out["diff"]["entity_name"] == "2 line item(s)"
    li = c.entity("li-5001")
    assert li is not None and li.attributes["end"].startswith("2026-12-27")
    assert li.attributes["rate"] == {"amount": 17.0, "currency": "USD", "type": "CPM"}
    dry = tool(rt, "gam_bulk_update_line_items")(
        ["li-5401", "Alpine Ski House – Weekend Push – Display"],
        end_date="2026-12-31",
        goal_impressions=900_000,
        priority=12,
        frequency_cap="5 per day",
        delivery_rate_type="evenly",
        status="paused",
    )
    fields = {ch["field"] for ch in dry["diff"]["changes"]}
    assert "li-5401.attributes.delivery_rate_type" in fields and "li-5501.status" in fields
    assert any("unusual for STANDARD" in w for w in dry["diff"]["warnings"])


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"line_items": ["li-5001"]}, "at least one change"),
        ({"line_items": ["li-5001"], "end_date": "2026-12-30", "extend_days": 2}, "not both"),
        ({"line_items": ["li-9999"], "extend_days": 2}, "no GAM line item"),
        ({"search": "zzz", "extend_days": 2}, "no line items matched"),
        ({"line_items": ["li-5001"], "end_date": "2026-01-01"}, "before its start"),
        ({"line_items": ["li-5001"], "goal_impressions": 0}, "positive"),
        ({"line_items": ["li-5001"], "cpm": -1}, "negative"),
        ({"line_items": ["li-5001"], "delivery_rate_type": "fast"}, "delivery_rate_type"),
        ({"line_items": ["li-5001"], "status": "archived"}, "active or paused"),
        ({"line_items": ["li-5201"], "extend_days": 2, "goal_impressions": None}, None),
    ],
)
def test_bulk_update_validation(rt: Runtime, kwargs: dict[str, Any], match: str | None) -> None:
    if match is None:
        assert tool(rt, "gam_bulk_update_line_items")(**kwargs)["diff"]["changes"]
        return
    with pytest.raises(ConnectorError, match=match):
        tool(rt, "gam_bulk_update_line_items")(**kwargs)


@pytest.mark.anyio
async def test_write_tools_only_in_adops_profile(rt: Runtime) -> None:
    write_tools = {
        "gam_create_order",
        "gam_create_line_items",
        "gam_create_prebid_line_items",
        "gam_bulk_update_line_items",
    }
    async with Client(build_server(PRODUCT, rt, "adops")) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        res = await client.call_tool(
            "gam_create_line_items",
            {
                "order": "Tailspin Toys – Q4 Holiday",
                "line_items": [
                    {
                        "name": "Tailspin Toys – Q4 Holiday – Extra",
                        "start_date": "2026-12-10",
                        "end_date": "2026-12-20",
                        "cpm": 5,
                        "ad_units": ["au-1001"],
                    }
                ],
            },
        )
    assert write_tools <= set(tools)
    ann = tools["gam_create_order"].annotations
    assert ann is not None and ann.destructive_hint and not ann.read_only_hint
    assert not res.is_error and res.structured_content["confirm_token"]
    for profile in ("yield", "troubleshoot"):
        async with Client(build_server(PRODUCT, rt, profile)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
        assert not names & write_tools
