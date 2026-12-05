"""``openads-gam`` command line: serve, tools, call, demo export."""

from openads_core.cli import make_cli

from openads_gam.product import PRODUCT

app = make_cli(PRODUCT)
