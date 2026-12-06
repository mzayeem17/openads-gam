"""GAM-specific tools. Grows with each OpenAds GAM module (see PLAN.md)."""

from __future__ import annotations

from collections import Counter
from typing import Any

from openads_core.connectors.base import ConnectorError
from openads_core.model import EntityType, Platform
from openads_core.runtime import Runtime
from openads_core.tools.adops import entity_detail
from openads_core.tools.base import RANGE_WORDS, ToolSpec, previous_period, resolve_range

from openads_gam import qa, writes
from openads_gam import yield_analysis as ya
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

    def _range(start_date: str | None, end_date: str | None) -> tuple[Any, Any, Any, Any]:
        start, end = resolve_range(rt, start_date, end_date)
        return (start, end, *previous_period(start, end))

    def gam_demand_channels(
        start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, Any]:
        """How each GAM demand channel is doing: revenue, share, impressions, eCPM and change
        vs the previous period for Ad server (direct), Ad Exchange, Preferred Deals, header
        bidding (Prebid), Open Bidding, AdSense and house.

        start_date / end_date: {range_words}. Defaults to the last 7 days.
        """
        s, e, ps, pe = _range(start_date, end_date)
        return {
            "period": [s.isoformat(), e.isoformat()],
            **ya.demand_channels(rt.one("gam"), s, e, ps, pe),
        }

    def gam_partner_leaderboard(
        start_date: str | None = None,
        end_date: str | None = None,
        demand_channel: str | None = None,
        include_direct: bool = False,
    ) -> dict[str, Any]:
        """Which demand partners do best: ranked by revenue with share, eCPM, bid rate, win rate,
        timeout rate and change vs the previous period. Flags high timeouts, low win rates and
        falling revenue.

        start_date / end_date: {range_words}. Defaults to the last 7 days.
        demand_channel: only this channel (e.g. Open Bidding, Header bidding).
        include_direct: also list direct-sold and house demand.
        """
        s, e, ps, pe = _range(start_date, end_date)
        out = ya.partner_leaderboard(rt.one("gam"), s, e, ps, pe, demand_channel, include_direct)
        return {"period": [s.isoformat(), e.isoformat()], **out}

    def gam_unfilled_analysis(
        start_date: str | None = None,
        end_date: str | None = None,
        by: str = "ad_size,ad_unit,device,country",
        format: str | None = None,
    ) -> dict[str, Any]:
        """Where unfilled impressions come from: fill and unfilled by ad size, ad unit, device
        and country, sorted by excess unfilled (worse than the network's fill rate).

        start_date / end_date: {range_words}. Defaults to the last 7 days.
        by: comma-separated breakdowns from ad_size, ad_unit, device, country.
        format: display or video, to compare like with like.
        """
        dims = [x.strip() for x in by.split(",") if x.strip()]
        bad = [d for d in dims if d not in ya.UNFILLED_DIMS]
        if bad or not dims:
            raise ConnectorError(f"by must use {', '.join(ya.UNFILLED_DIMS)}")
        s, e = resolve_range(rt, start_date, end_date)
        out = ya.unfilled(rt.one("gam"), s, e, dims, format)
        return {"period": [s.isoformat(), e.isoformat()], **out}

    def gam_viewability(
        start_date: str | None = None, end_date: str | None = None, threshold: float = 0.5
    ) -> dict[str, Any]:
        """Active View viewability and measurability per ad unit, worst first, flagging units
        below the threshold.

        start_date / end_date: {range_words}. Defaults to the last 7 days.
        threshold: viewable share below which a unit is flagged (0.5 by default).
        """
        s, e = resolve_range(rt, start_date, end_date)
        out = ya.viewability(rt.one("gam"), s, e, threshold)
        return {"period": [s.isoformat(), e.isoformat()], **out}

    def gam_pricing_rules_review(
        start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, Any]:
        """Review Unified Pricing Rules: floor vs the clearing eCPM on their units, fill vs
        similar units, overlapping rules, and what the last floor change did to fill, eCPM and
        revenue per request.

        start_date / end_date: {range_words}. Defaults to the last 7 days.
        """
        s, e = resolve_range(rt, start_date, end_date)
        out = ya.pricing_rules_review(rt.one("gam"), s, e)
        return {"period": [s.isoformat(), e.isoformat()], **out}

    def gam_qa_line_items(
        search: str | None = None, include_programmatic: bool = False, as_of: str = "yesterday"
    ) -> dict[str, Any]:
        """Trafficking QA: will these line items serve, and are they set up right? Checks
        creatives (attached, approved, right sizes), click URLs and trackers (HTTPS,
        cache-buster), line type vs priority, goal, rate, flight, delivery since start, and
        naming ('Advertiser – Campaign – Format', or OPENADS_GAM_NAMING_PATTERN).

        search: only line items whose name contains this text (advertiser, order, campaign).
        include_programmatic: also check AdX, AdSense, Prebid and deal line items.
        as_of: the day to judge against (yesterday by default, or YYYY-MM-DD).
        """
        day = resolve_range(rt, as_of, None)[1]
        return qa.qa_line_items(rt.one("gam"), day, search, include_programmatic)

    def gam_qa_against_io(io: str) -> dict[str, Any]:
        """Compare an insertion order with what is trafficked in GAM: flight dates, time zone,
        goal, CPM, line type, geo, devices, sizes, frequency cap and click URL, plus IO lines
        not trafficked and trafficked lines not on the IO.

        io: the IO as CSV text (header row + one row per line), or a path to a .csv file.
            Columns are matched by common names (line name or line_item_id, start/end date,
            impressions, CPM, geo, devices, sizes, frequency cap, click URL).
        """
        return qa.qa_against_io(rt.one("gam"), io)

    def gam_create_order(
        name: str,
        advertiser: str,
        trafficker: str = "",
        notes: str = "",
        dry_run: bool = True,
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        """Create a GAM order (and its advertiser if new). WRITE — guarded.

        Always call first with dry_run=true: you get a diff and a confirm_token. Show the diff to
        the user; only after they approve, call again with dry_run=false and that token.
        """
        return writes.create_order(
            rt.guard, rt.one("gam"), name, advertiser, trafficker, notes, dry_run, confirm_token
        )

    def gam_create_line_items(
        order: str,
        line_items: list[writes.LineItemSpec] | None = None,
        io: str | None = None,
        ad_units: list[str] | None = None,
        dry_run: bool = True,
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        """Create direct line items in an order, from specs or straight from an IO CSV. New
        lines are drafts. The dry run includes pre-flight trafficking QA warnings (creatives,
        sizes, priority, naming). WRITE — guarded.

        order: order id or exact name.
        line_items: name, start_date, end_date, goal_impressions, cpm, line_item_type,
            priority, ad_units, sizes, countries, frequency_cap, delivery_rate_type,
            key_values, creatives.
        io: IO CSV text or .csv path instead of line_items; ad_units then applies to every line.
        Always dry run first; apply only with the user's approval and the confirm_token.
        """
        specs = list(line_items or [])
        if io:
            specs += writes.specs_from_io(io, list(ad_units or []))
        day = rt.yesterday()
        return writes.create_line_items(
            rt.guard, rt.one("gam"), order, specs, day, dry_run, confirm_token
        )

    def gam_create_prebid_line_items(
        ad_units: list[str],
        sizes: list[str],
        bidder: str = "all",
        granularity: str = "dense",
        custom_ranges: list[dict[str, float]] | None = None,
        order_prefix: str = "Prebid",
        dry_run: bool = True,
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        """Generate Prebid header-bidding line items: one PRICE_PRIORITY line per price bucket
        (hb_pb key-value), Prebid Universal Creatives per size, split into orders of at most
        450 lines. WRITE — guarded.

        bidder: "all" for top-bid keys (hb_pb), or a bidder code for send-all-bids keys
            (hb_pb_<bidder>, cut to 20 characters).
        granularity: low, medium, high, auto, dense (Prebid built-ins) or custom.
        custom_ranges: for custom: [{"increment": 0.10, "max": 10}, {"increment": 0.5, "max": 30}].
        Always dry run first; apply only with the user's approval and the confirm_token.
        """
        return writes.create_prebid_line_items(
            rt.guard,
            rt.one("gam"),
            bidder,
            granularity,
            ad_units,
            sizes,
            custom_ranges,
            order_prefix,
            dry_run,
            confirm_token,
        )

    def gam_bulk_update_line_items(
        line_items: list[str] | None = None,
        search: str | None = None,
        end_date: str | None = None,
        extend_days: int | None = None,
        goal_impressions: int | None = None,
        cpm: float | None = None,
        priority: int | None = None,
        frequency_cap: str | None = None,
        delivery_rate_type: str | None = None,
        status: str | None = None,
        dry_run: bool = True,
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        """Change many line items at once: end date (or extend by N days), goal, CPM,
        priority, frequency cap, delivery rate or status. WRITE — guarded.

        line_items: ids or exact names; search: name text (both can be combined).
        Always dry run first; apply only with the user's approval and the confirm_token.
        """
        return writes.bulk_update_line_items(
            rt.guard,
            rt.one("gam"),
            line_items,
            search,
            {
                "end_date": end_date,
                "extend_days": extend_days,
                "goal_impressions": goal_impressions,
                "cpm": cpm,
                "priority": priority,
                "frequency_cap": frequency_cap,
                "delivery_rate_type": delivery_rate_type,
                "status": status,
            },
            dry_run,
            confirm_token,
        )

    for fn in (
        gam_demand_channels,
        gam_partner_leaderboard,
        gam_unfilled_analysis,
        gam_viewability,
        gam_pricing_rules_review,
    ):
        fn.__doc__ = (fn.__doc__ or "").format(range_words=RANGE_WORDS)

    return [
        ToolSpec("gam_demand_channels", gam_demand_channels, ("yield",)),
        ToolSpec("gam_partner_leaderboard", gam_partner_leaderboard, ("yield",)),
        ToolSpec("gam_unfilled_analysis", gam_unfilled_analysis, ("yield", "troubleshoot")),
        ToolSpec("gam_viewability", gam_viewability, ("yield",)),
        ToolSpec("gam_pricing_rules_review", gam_pricing_rules_review, ("yield", "troubleshoot")),
        ToolSpec("gam_qa_line_items", gam_qa_line_items, ("adops", "troubleshoot")),
        ToolSpec("gam_qa_against_io", gam_qa_against_io, ("adops",)),
        ToolSpec("gam_create_order", gam_create_order, ("adops",), write=True),
        ToolSpec("gam_create_line_items", gam_create_line_items, ("adops",), write=True),
        ToolSpec(
            "gam_create_prebid_line_items", gam_create_prebid_line_items, ("adops",), write=True
        ),
        ToolSpec("gam_bulk_update_line_items", gam_bulk_update_line_items, ("adops",), write=True),
        ToolSpec("get_line_item", get_line_item, ("adops", "troubleshoot")),
        ToolSpec("gam_pacing_report", gam_pacing_report, ("adops", "troubleshoot", "yield")),
        ToolSpec("gam_delivery_doctor", gam_delivery_doctor, ("troubleshoot", "adops")),
    ]
