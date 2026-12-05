"""GAM-specific tools. Grows with each OpenAds GAM module (see PLAN.md)."""

from __future__ import annotations

from typing import Any

from openads_core.model import EntityType, Platform
from openads_core.runtime import Runtime
from openads_core.tools.adops import entity_detail
from openads_core.tools.base import ToolSpec


def build(rt: Runtime) -> list[ToolSpec]:
    def get_line_item(line_item_id: str) -> dict[str, Any]:
        """Full GAM line item settings: dates, goal, rate, priority, targeting, sizes, creatives.

        line_item_id: the id (e.g. li-5001) or a name.
        """
        return entity_detail(rt, line_item_id, Platform.GAM, (EntityType.LINE_ITEM,))

    return [ToolSpec("get_line_item", get_line_item, ("adops", "troubleshoot"))]
