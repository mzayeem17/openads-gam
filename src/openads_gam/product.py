"""The OpenAds GAM product: its connectors, tools and server instructions."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import typer
from openads_core.cache import ReportCache
from openads_core.config import Settings
from openads_core.connectors.base import Connector, ConnectorError
from openads_core.connectors.demo.connector import default_end_date, demo_connectors, get_world
from openads_core.model import Platform
from openads_core.product import Product

from openads_gam import __version__, tools

INSTRUCTIONS = """\
OpenAds GAM answers Google Ad Manager ad-ops questions end to end: reporting, orders and line
items, trafficking QA, pacing (under and over), delivery problems, yield by demand channel and
demand partner, pricing rules, and revenue drops. Writes (creating or changing orders and line
items) are always dry-run first and need the user's explicit approval.
"""


def live_factory(settings: Settings, cache: ReportCache) -> list[Connector]:
    from openads_gam.auth import ServiceAccountTokens
    from openads_gam.live import DEFAULT_BASE_URL, GamLiveConnector

    network = os.environ.get("GAM_NETWORK_CODE", "").strip()
    if not network:
        raise ConnectorError("live mode needs GAM_NETWORK_CODE and GAM_SERVICE_ACCOUNT_KEY")
    return [
        GamLiveConnector(
            network_code=network,
            tokens=ServiceAccountTokens(os.environ.get("GAM_SERVICE_ACCOUNT_KEY", "").strip()),
            base_url=os.environ.get("GAM_API_BASE_URL") or DEFAULT_BASE_URL,
            account_name=os.environ.get("GAM_ACCOUNT_NAME", "").strip(),
            timezone=os.environ.get("GAM_TIMEZONE", "").strip() or None,
            currency=os.environ.get("GAM_CURRENCY", "").strip() or None,
            cache=cache,
            allow_writes=settings.enable_writes,
        )
    ]


def extend_cli(app: typer.Typer) -> None:
    demo_app = typer.Typer(help="Demo-mode helpers.")
    app.add_typer(demo_app, name="demo")

    @demo_app.command("export")
    def demo_export(
        directory: Annotated[Path, typer.Argument(help="Where to write the sample files")] = Path(
            "openads-gam-demo"
        ),
    ) -> None:
        """Write the sample IO and DSP report CSVs that match the demo data."""
        from openads_gam.fixtures import export

        settings = Settings.from_env(PRODUCT.mode_env)
        world = get_world(settings.demo_end_date or default_end_date())
        for p in export(world, directory):
            typer.echo(str(p))


PRODUCT = Product(
    name="openads-gam",
    title="OpenAds GAM",
    version=__version__,
    platforms=(Platform.GAM,),
    env_prefix="OPENADS_GAM",
    instructions=INSTRUCTIONS,
    connectors={"demo": demo_connectors(Platform.GAM), "live": live_factory},
    tools=(tools.build,),
    extend_cli=extend_cli,
)
