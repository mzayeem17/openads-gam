"""OpenAds GAM: product wiring, GAM tools and the demo sample files."""

import csv
import io
from pathlib import Path

import pytest
from conftest import END
from mcp import Client
from openads_core.config import Settings
from openads_core.connectors.base import ConnectorError
from openads_core.connectors.demo.world import DemoWorld
from openads_core.runtime import Runtime, build_connectors
from openads_core.server import build_server
from openads_core.tools import all_tools
from typer.testing import CliRunner

from openads_gam.cli import app
from openads_gam.fixtures import DSP_DISCREPANCIES, dsp_report_csv, io_csv
from openads_gam.product import PRODUCT


def tool(rt: Runtime, name: str):  # type: ignore[no-untyped-def]
    return {s.name: s.fn for s in all_tools(PRODUCT, rt)}[name]


def test_get_line_item(rt: Runtime) -> None:
    li = tool(rt, "get_line_item")("li-5101")
    assert li["entity"]["attributes"]["sizes"] == ["300x250", "728x90"]
    assert li["creatives"][0]["attributes"]["size"] == "970x250"
    assert tool(rt, "get_line_item")("Woodgrove Bank")["entity"]["id"] == "li-5101"
    with pytest.raises(ConnectorError):
        tool(rt, "get_line_item")("dt-8001")


@pytest.mark.anyio
async def test_why_did_revenue_drop_over_mcp(rt: Runtime) -> None:
    async with Client(build_server(PRODUCT, rt, "troubleshoot")) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        res = await client.call_tool("diagnose_revenue_drop", {"day": "yesterday"})
    assert "get_line_item" in names and "pause_or_resume" not in names
    out = res.structured_content
    assert not res.is_error and out["platform"] == "gam" and out["started_at_hour"] == 11
    assert out["changes"][0]["entity_id"] == "li-9001"
    assert "other_drops" not in out or not out["other_drops"]  # GAM only


def test_live_mode_needs_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("GAM_NETWORK_CODE", "GAM_SERVICE_ACCOUNT_KEY", "GAM_TIMEZONE", "GAM_CURRENCY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ConnectorError, match="GAM_NETWORK_CODE"):
        build_connectors(PRODUCT, Settings(mode="live"))
    monkeypatch.setenv("GAM_NETWORK_CODE", "1234")
    with pytest.raises(ConnectorError, match="GAM_SERVICE_ACCOUNT_KEY"):
        build_connectors(PRODUCT, Settings(mode="live"))
    monkeypatch.setenv("GAM_SERVICE_ACCOUNT_KEY", str(tmp_path / "missing.json"))
    with pytest.raises(ConnectorError, match="not found"):
        build_connectors(PRODUCT, Settings(mode="live"))
    key = tmp_path / "key.json"
    key.write_text('{"client_email": "sa@example.iam.gserviceaccount.com", "private_key": "x"}')
    monkeypatch.setenv("GAM_SERVICE_ACCOUNT_KEY", str(key))
    monkeypatch.setenv("GAM_ACCOUNT_NAME", "Contoso GAM")
    monkeypatch.setenv("GAM_TIMEZONE", "Europe/London")
    (c,) = build_connectors(PRODUCT, Settings(mode="live"))  # no network call until used
    assert c.account_name == "Contoso GAM" and c.timezone == "Europe/London"
    assert not c.is_demo


def test_cli_and_demo_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENADS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENADS_DEMO_END_DATE", END.isoformat())
    monkeypatch.delenv("OPENADS_GAM_MODE", raising=False)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    assert "openads-gam" in runner.invoke(app, ["--version"]).output
    res = runner.invoke(app, ["demo", "export", str(tmp_path / "out")])
    assert res.exit_code == 0
    assert (tmp_path / "out" / "sample_io.csv").exists()
    assert (tmp_path / "out" / "dsp_report.csv").exists()


def test_fixtures_contain_planted_items() -> None:
    w = DemoWorld(END)
    io_rows = list(csv.DictReader(io.StringIO(io_csv(w))))
    assert io_rows[0]["cpm_usd"] == "18.00" and "300x600" in io_rows[1]["sizes"]
    dsp = list(csv.DictReader(io.StringIO(dsp_report_csv(w))))
    assert {r["line_item_id"] for r in dsp} >= set(DSP_DISCREPANCIES)
    mobile = [r for r in dsp if r["line_item_id"] == "li-5301" and r["device"] == "mobile"]
    served = sum(
        f.impressions
        for f in w.demand_facts
        if f.demand == "li-5301"
        and f.device == "mobile"
        and f.day.isoformat() >= min(r["date"] for r in mobile)
    )
    ratio = sum(int(r["impressions"]) for r in mobile) / served
    assert 0.74 < ratio < 0.82
