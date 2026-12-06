"""G5: trafficking QA finds every planted setup mistake and every IO mismatch."""

from pathlib import Path
from typing import Any

import pytest
from conftest import END
from mcp import Client
from openads_core.connectors.base import ConnectorError
from openads_core.connectors.demo.world import PLANTED, DemoWorld
from openads_core.runtime import Runtime
from openads_core.server import build_server
from openads_core.tools import all_tools

from openads_gam.fixtures import IO_MISMATCHES, io_csv
from openads_gam.product import PRODUCT
from openads_gam.qa import check_line, read_io


def tool(rt: Runtime, name: str):  # type: ignore[no-untyped-def]
    return {s.name: s.fn for s in all_tools(PRODUCT, rt)}[name]


def checks(li: dict[str, Any]) -> list[str]:
    return [i["check"] for i in li["issues"]]


def test_qa_line_items_finds_planted_setup_mistakes(rt: Runtime) -> None:
    out = tool(rt, "gam_qa_line_items")()
    lis = {li["line_item_id"]: li for li in out["line_items"]}
    assert checks(lis[PLANTED["creative_size_mismatch"]["line_item"]]) == ["creative_size_mismatch"]
    assert checks(lis[PLANTED["creative_not_approved"]["line_item"]]) == ["creatives_not_approved"]
    http = lis["li-5301"]["issues"][0]
    assert http["check"] == "click_url" and http["evidence"]["creative"] == "cr-7301"
    tracker = lis["li-5501"]["issues"][0]
    assert tracker["check"] == "tracker" and tracker["evidence"]["creative"] == "cr-7502"
    assert checks(lis["li-5201"]) == ["naming"]  # "Proseware – Homepage Sponsorship"
    assert {k for k, v in lis.items() if not v["ready_to_serve"]} == {
        "li-5101",
        "li-5601",
        "li-5301",
    }
    assert lis["li-5002"]["issues"] == [] and lis["li-9901"]["ready_to_serve"]
    assert list(lis)[:2] == ["li-5101", "li-5601"]  # blocking first
    assert "3 not ready to serve" in out["verdict"] and out["counts"]["blocking"] == 2
    assert "li-5302" not in lis and "li-9001" not in lis  # programmatic skipped by default


def test_qa_filters_and_programmatic(rt: Runtime) -> None:
    qa = tool(rt, "gam_qa_line_items")
    only = qa(search="tailspin")
    assert {li["line_item_id"] for li in only["line_items"]} == {"li-5001", "li-5002"}
    assert only["verdict"].endswith("all ready to serve.")
    everything = qa(include_programmatic=True)
    ids = {li["line_item_id"] for li in everything["line_items"]}
    assert {"li-9001", "li-9101", "li-9301"} <= ids


def test_naming_pattern_override(rt: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENADS_GAM_NAMING_PATTERN", r".+ – .+")
    lis = {li["line_item_id"]: li for li in tool(rt, "gam_qa_line_items")()["line_items"]}
    assert "naming" not in checks(lis["li-5201"])
    monkeypatch.setenv("OPENADS_GAM_NAMING_PATTERN", r"^ZZ_.*")
    lis = {li["line_item_id"]: li for li in tool(rt, "gam_qa_line_items")()["line_items"]}
    assert "naming" in checks(lis["li-5002"])


def test_check_line_synthetic_cases(rt: Runtime) -> None:
    c = rt.one("gam")
    base = c.entity("li-5002")
    assert base is not None
    a = base.attributes

    def run(**attrs: Any) -> list[str]:
        e = base.model_copy(update={"attributes": {**a, **attrs}})
        return [i["check"] for i in check_line(c, e, END)]

    assert "priority" in run(priority=12)
    assert "goal" in run(goal_impressions=None)
    assert "rate" in run(rate={"amount": 0, "currency": "USD"})
    assert "flight" in run(end="2026-01-01T00:00:00-05:00")
    assert run(creatives=[]) == ["no_creatives"]
    spons = c.entity("li-5201")
    assert spons is not None
    e = spons.model_copy(update={"attributes": {**spons.attributes, "goal_percent": None}})
    assert "goal" in [i["check"] for i in check_line(c, e, END)]
    # A started line with no delivery and no blocking cause is flagged for the doctor.
    trey = c.entity("li-5601")
    assert trey is not None
    fixed = trey.model_copy(
        update={"attributes": {**trey.attributes, "creatives": ["cr-7002", "cr-7003"]}}
    )
    assert [i["check"] for i in check_line(c, fixed, END)] == ["not_delivering"]


def test_qa_against_sample_io(rt: Runtime) -> None:
    out = tool(rt, "gam_qa_against_io")(io_csv(DemoWorld(END)))
    found: dict[str, list[str]] = {}
    for m in out["mismatches"]:
        found.setdefault(m["line_item_id"], []).append(m["field"])
    want = {"end_date": "end_date", "cpm": "cpm", "frequency_cap": "frequency_cap"}
    assert sorted(found["li-5001"]) == sorted(want[f] for f in IO_MISMATCHES["li-5001"])
    assert sorted(found["li-5002"]) == sorted(IO_MISMATCHES["li-5002"])
    geo = next(m for m in out["mismatches"] if m["field"] == "geo")
    assert geo["missing_on_line"] == ["GB"]
    sizes = next(m for m in out["mismatches"] if m["field"] == "sizes")
    assert sizes["missing_on_line"] == ["300x600"]
    assert out["mismatches"][0]["severity"] == "high"
    assert all(line["matched_by"] == "name" for line in out["lines"])
    assert "5 mismatch(es)" in out["verdict"]


def test_qa_against_io_variants(rt: Runtime, tmp_path: Path) -> None:
    check = tool(rt, "gam_qa_against_io")
    # Different headers, an id column, a matching row and an untrafficked row; from a file.
    io_text = (
        "Line Item ID,Impressions,Net CPM,Countries,Freq Cap,Landing Page,Type\n"
        "li-5301,4000000,$6.00,ALL,,https://advertiser.example/landing?utm_source=demo,"
        "standard\n"
    )
    path = tmp_path / "io.csv"
    path.write_text(io_text)
    out = check(str(path))
    fields = {m["field"] for m in out["mismatches"]}
    # IO 'ALL' matches an untargeted line; the only mismatch is the planted http click URL.
    assert fields == {"click_url"} and out["lines"][0]["matched_by"] == "id"
    narrow = check("line_item_id,geo\nli-5301,US\n")
    assert narrow["mismatches"][0]["extra_on_line"] == ["ALL"]
    clean = check(
        "line_name,start,end,impressions,cpm,geo,devices,sizes,frequency cap,timezone\n"
        "Tailspin Toys - Q4 Holiday - Display,"
        f"{DemoWorld(END).day(-30)},{DemoWorld(END).day(15)},3000000,9,US;CA,"
        "desktop;tablet;mobile,300x250;728x90;320x50,3/day,America/New_York\n"
        "Tailspin Toys – Q4 Holiday – Video,,,,,,,,1 per day,\n"
    )
    assert clean["mismatches"] == [], clean["mismatches"]
    assert clean["verdict"].endswith("trafficking matches the IO.")
    missing = check("line_name,cpm\nNorthwind Traders – Spring – Display,5\n")
    assert missing["mismatches"][0]["field"] == "line_item"
    assert missing["mismatches"][0]["severity"] == "blocking"
    partial = check("line_name,cpm\nTailspin Toys – Q4 Holiday – Video,16\n")
    extra = [m for m in partial["mismatches"] if m["field"] == "line_item"]
    assert [m["line_item_id"] for m in extra] == ["li-5002"]  # same order, not on the IO


def test_read_io_errors(tmp_path: Path) -> None:
    with pytest.raises(ConnectorError, match="not found"):
        read_io(str(tmp_path / "nope.csv"))
    with pytest.raises(ConnectorError, match="line name"):
        read_io("cpm,geo\n5,US\n")
    with pytest.raises(ConnectorError, match="no line rows"):
        read_io("line_name,cpm\n,\n")
    with pytest.raises(ConnectorError, match="header"):
        read_io("")


@pytest.mark.anyio
async def test_qa_over_mcp(rt: Runtime) -> None:
    async with Client(build_server(PRODUCT, rt, "adops")) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        res = await client.call_tool("gam_qa_against_io", {"io": io_csv(DemoWorld(END))})
    assert {"gam_qa_line_items", "gam_qa_against_io"} <= names
    assert not res.is_error and len(res.structured_content["mismatches"]) == 5
