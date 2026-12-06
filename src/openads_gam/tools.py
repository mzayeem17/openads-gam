"""GAM-specific tools. Grows with each OpenAds GAM module (see PLAN.md)."""

from __future__ import annotations

from collections import Counter
from typing import Any

from openads_core.connectors.base import ConnectorError
from openads_core.model import EntityType, Platform
from openads_core.runtime import Runtime
from openads_core.tools.adops import entity_detail
from openads_core.tools.base import ToolSpec, resolve_range

from openads_gam.pacing import STATUS_ORDER, compute_pacing, diagnose, paced_lines

STATUSES = ("all", "problems", *STATUS_ORDER)


def build(rt: Runtime) -> list[ToolSpec]:
    def get_line_item(line_item_id: str) -> dict[str, Any]:
        """Full GAM line item settings: dates, goal, rate, priority, targeting, sizes, creatives.

        line_item_id: the id (e.g. li-5001) or a name.
        """
        return entity_detail(rt, line_item_id, Platform.GAM, (EntityType.LINE_ITEM,))

    def gam_pacing_report(
        as_of: str = "yesterday", status: str = "all", search: str | None = None
    ) -> dict[str, Any]:
        """Pacing for every GAM line item with an impression goal: delivered vs expected to
        date, run rate, projected finish, goal date and revenue at risk. Flags over-pacing
        (will finish early), under-pacing, at-risk (ending soon) and not delivering.

        as_of: last full day to count (yesterday by default, or YYYY-MM-DD).
        status: all, problems, or one of: not delivering, at risk, under-pacing, over-pacing,
            on pace.
        search: only line items whose name contains this text (advertiser, order, campaign).
        """
        if status not in STATUSES:
            raise ConnectorError(f"status must be one of {', '.join(STATUSES)}")
        day = resolve_range(rt, as_of, None)[1]
        c = rt.one("gam")
        paced = compute_pacing(c, paced_lines(c, day, search), day)
        counts = Counter(p.status for p in paced)
        if status == "problems":
            shown = [p for p in paced if p.status not in ("on pace", "not started")]
        elif status != "all":
            shown = [p for p in paced if p.status == status]
        else:
            shown = paced
        parts = [f"{counts[s]} {s}" for s in STATUS_ORDER if counts[s]]
        at_risk = sum(p.to_dict().get("revenue_at_risk", {}).get("amount", 0.0) for p in paced)
        verdict = f"{len(paced)} paced line item(s) as of {day}: " + (", ".join(parts) or "none")
        if at_risk:
            verdict += f". About {at_risk:,.0f} USD of booked revenue is at risk at current pace"
        return {
            "verdict": verdict + ".",
            "as_of": day.isoformat(),
            "counts": dict(counts),
            "line_items": [p.to_dict() for p in shown],
            "assumptions": [
                "Expected-to-date assumes even delivery across the flight.",
                "Projection uses the last 3 days' run rate; GAM stops a line at its goal.",
            ],
        }

    def gam_delivery_doctor(line_item: str, as_of: str = "yesterday") -> dict[str, Any]:
        """Why is this GAM line item under- or over-delivering? Ranked causes with evidence and
        a fix for each: flight and status, creative approval and sizes, higher-priority
        competition, inventory vs goal, key-values, frequency cap, delivery rate, plus recent
        changes to the line item and its creatives.

        line_item: the id (e.g. li-5001) or a name.
        as_of: last full day to count (yesterday by default, or YYYY-MM-DD).
        """
        day = resolve_range(rt, as_of, None)[1]
        c = rt.one("gam")
        e = c.entity(line_item)
        if e is None:
            e = next((m for m in c.entities(EntityType.LINE_ITEM, search=line_item)), None)
        if e is None:
            raise ConnectorError(f"no GAM line item {line_item!r}")
        return diagnose(c, e, day)

    return [
        ToolSpec("get_line_item", get_line_item, ("adops", "troubleshoot")),
        ToolSpec("gam_pacing_report", gam_pacing_report, ("adops", "troubleshoot", "yield")),
        ToolSpec("gam_delivery_doctor", gam_delivery_doctor, ("troubleshoot", "adops")),
    ]
