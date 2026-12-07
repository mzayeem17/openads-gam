"""GAM-specific tools. Grows with each OpenAds GAM module (see PLAN.md)."""

from __future__ import annotations

from collections import Counter
from datetime import date
from typing import Any

from openads_core.connectors.base import ConnectorError
from openads_core.model import EntityType, Platform
from openads_core.runtime import Runtime
from openads_core.tools.adops import entity_detail
from openads_core.tools.base import RANGE_WORDS, ToolSpec, previous_period, resolve_range

from openads_gam import forecast as fc
from openads_gam import qa, writes
from openads_gam import refresh as rf
from openads_gam import yield_analysis as ya
from openads_gam.pacing import STATUS_ORDER, compute_pacing, diagnose, paced_lines

STATUSES = ("all", "problems", *STATUS_ORDER)
MAX_ROWS = 500
# Rates that can be undefined on a row (no impressions / requests): reported as null.
SUPPORTED_RATES = frozenset(
    {"AVERAGE_ECPM", "FILL_RATE", "CTR", "ACTIVE_VIEW_PERCENT_VIEWABLE_IMPRESSIONS"}
)
DEFAULT_GAM_METRICS = ["AD_REQUESTS", "IMPRESSIONS", "REVENUE", "AVERAGE_ECPM", "FILL_RATE"]


def _as_list(v: list[str] | str | None) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return [str(x) for x in v]


def demo_native_report(
    c: Any,
    start: Any,
    end: Any,
    dimensions: list[str],
    metrics: list[str],
    filters: dict[str, list[str]] | None,
    interval: str,
) -> dict[str, Any]:
    """GAM-native names answered from the unified demo data (the demo has no GAM API)."""
    from openads_core.model import Dimension, ReportQuery

    from openads_gam.vocab import GAM_DIM_TO_UNIFIED, MONEY_METRICS, gam_metric

    dims = list(dimensions)
    if interval in ("day", "hour") and "DATE" not in dims:
        dims.insert(0, "DATE")
    if interval == "hour" and "HOUR" not in dims:
        dims.insert(1, "HOUR")
    unknown = [d for d in dims if d not in GAM_DIM_TO_UNIFIED]
    if unknown:
        raise ConnectorError(
            f"demo mode cannot report by {unknown}; it supports "
            f"{', '.join(sorted(GAM_DIM_TO_UNIFIED))}. Live mode supports every GAM dimension."
        )
    flt: dict[Dimension, list[str]] = {}
    for k, v in (filters or {}).items():
        if k not in GAM_DIM_TO_UNIFIED:
            raise ConnectorError(f"demo mode cannot filter by {k!r}")
        flt[GAM_DIM_TO_UNIFIED[k]] = list(v)
    udims = list(dict.fromkeys(GAM_DIM_TO_UNIFIED[d] for d in dims))
    rep = c.report(ReportQuery(start_date=start, end_date=end, dimensions=udims, filters=flt))
    rows = []
    for r in rep.rows:
        out: dict[str, Any] = {d: r.dimensions.get(GAM_DIM_TO_UNIFIED[d].value, "") for d in dims}
        for m in metrics:
            val = gam_metric(r, m)
            if val is None and m not in SUPPORTED_RATES:
                raise ConnectorError(f"demo mode cannot compute {m!r}")
            if val is None or m in SUPPORTED_RATES:
                out[m] = None if val is None else round(val, 6)
            else:
                out[m] = round(val, 2) if m in MONEY_METRICS else round(val)
        rows.append(out)
    return {
        "rows": rows,
        "timezone": c.timezone,
        "notes": ["Demo data, translated to GAM report names."],
        "cached": False,
    }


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
        line_items: list[writes.LineItemSpec | dict[str, Any]] | None = None,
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
        # The CLI passes plain dicts; MCP clients send validated specs. Accept both.
        specs = [writes.LineItemSpec.model_validate(x) for x in line_items or []]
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

    def gam_report(
        dimensions: list[str] | str | None = None,
        metrics: list[str] | str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        filters: dict[str, list[str]] | None = None,
        interval: str = "total",
        limit: int = 100,
    ) -> dict[str, Any]:
        """Any GAM report, in GAM's own report names (Ad Manager API v1) — use for GAM
        questions the other tools do not cover.

        dimensions: e.g. DATE, AD_UNIT_NAME, LINE_ITEM_NAME, ORDER_NAME, ADVERTISER_NAME,
          COUNTRY_CODE, DEVICE_CATEGORY_NAME, DEMAND_CHANNEL_NAME, RENDERED_CREATIVE_SIZE,
          YIELD_GROUP_BUYER_NAME, BIDDER_NAME, PRICING_RULE_NAME, SITE.
        metrics: e.g. AD_REQUESTS, IMPRESSIONS, AD_SERVER_IMPRESSIONS, REVENUE, AVERAGE_ECPM,
          FILL_RATE, CLICKS, UNFILLED_IMPRESSIONS, ACTIVE_VIEW_VIEWABLE_IMPRESSIONS,
          YIELD_GROUP_CALLOUTS, YIELD_GROUP_BIDS, VIDEO_VIEWERSHIP_TOTAL_ERROR_COUNT.
          Live mode accepts every GAM metric; demo mode the common ones above.
        filters: {{"AD_UNIT_NAME": ["acme-news/desktop/leaderboard"]}} or ids, e.g.
          {{"LINE_ITEM_ID": ["123"]}}.
        start_date / end_date: {range_words}. interval: total, day or hour.
        """
        if interval not in ("total", "day", "hour"):
            raise ConnectorError("interval must be total, day or hour")
        start, end = resolve_range(rt, start_date, end_date)
        dims, mets = _as_list(dimensions), _as_list(metrics) or DEFAULT_GAM_METRICS
        c = rt.one("gam")
        if c.is_demo:
            out = demo_native_report(c, start, end, dims, mets, filters, interval)
        else:
            out = c.native_report(start, end, dims, mets, filters, interval)
        rows = out["rows"]
        total = len(rows)
        key = next((m for m in mets if rows and isinstance(rows[0].get(m), int | float)), None)
        if key:
            rows = sorted(rows, key=lambda r: -(r.get(key) or 0))
        limit = max(1, min(limit, MAX_ROWS))
        notes = list(out["notes"])
        if total > limit:
            notes.append(f"showing top {limit} of {total} rows by {key}")
        return {
            "verdict": f"{total} GAM row(s), {start} to {end} ({out['timezone']})"
            + (" — served from cache." if out.get("cached") else "."),
            "rows": rows[:limit],
            "notes": notes,
            "cached": out.get("cached", False),
        }

    def gam_refresh_report(
        key: str = "refresh",
        ad_units: list[str] | str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page_views: float | None = None,
    ) -> dict[str, Any]:
        """Ad refresh straight from GAM: impressions, revenue, viewability, clicks and ad
        requests per refresh count, read from the key-value your page sets on each refresh
        (e.g. refresh=0, 1, 2, …). Says which refresh levels are worth serving, suggests a cap,
        and returns the same breakdown as CSV for refresh_impact.

        key: the key-value key that carries the refresh count (ad-tag name, e.g. refresh). In
          GAM it must be reportable as a custom dimension.
        ad_units: ad unit ids or names (comma-separated or a list); all units if omitted.
        start_date / end_date: {range_words}.
        page_views: page views for the same pages and dates, from analytics. GAM does not
          have them; without them revenue per 1,000 ad requests is used and flagged.
        To compare against a control group or a before period, add a test_group or period
        column to the returned csv and pass it to refresh_impact.
        """
        start, end = resolve_range(rt, start_date, end_date)
        c = rt.one("gam")
        units = []
        for u in _as_list(ad_units):
            hit = c.entity(u) or next(
                (x for x in c.entities(EntityType.AD_UNIT) if x.name.lower() == u.lower()), None
            )
            if hit is None or hit.type != EntityType.AD_UNIT:
                raise ConnectorError(f"no GAM ad unit {u!r}")
            units.append(hit)
        notes: list[str] = []
        if c.is_demo:
            raw = rf.demo_rows(c, start, end, [u.id for u in units])
            key_info: dict[str, Any] = {"name": key, "reportable_type": "CUSTOM_DIMENSION"}
            cached = False
        else:
            flt = {"AD_UNIT_NAME": [u.id for u in units]} if units else None
            rep = c.key_value_report(key, start, end, filters=flt)  # type: ignore[attr-defined]
            raw, key_info, cached = rep["rows"], rep["key"], rep["cached"]
            notes += rep["notes"]
        try:
            out = rf.breakdown(raw, page_views)
        except ValueError as exc:
            raise ConnectorError(f"GAM key {key!r}: {exc}") from exc
        a = out["analysis"]
        assumptions = list(a["assumptions"])
        if c.is_demo:
            assumptions.append(
                "Demo data: a synthetic split of the demo network's totals across refresh counts."
            )
        if out["other"]:
            n = sum(r.get("impressions", 0.0) for r in out["other"])
            assumptions.append(
                f"{round(n):,} impressions had no refresh count in {key!r} (key not set, or a "
                "value that is not a number); they are listed under other_values and left out."
            )
        verdict = a["verdict"]
        if verdict == "Not enough data to compare.":
            verdict = "Every refresh level is worth serving by the rule below."
        return {
            "verdict": f"{len(out['rows'])} refresh level(s) on key {key!r}, {start} to {end}. "
            + verdict,
            "key": key_info,
            "ad_units": [u.name for u in units] or "all",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "timezone": c.timezone,
            "currency": c.currency,
            "measure": a["measure"],
            "totals": a["groups"]["all"],
            "by_refresh": a["by_refresh"],
            "other_values": out["other"],
            "csv": out["csv"],
            "next": "Pass csv to refresh_impact(report=…) after adding a test_group or period "
            "column (control / test, before / after) and page_views, to judge the page.",
            "checks_before_rollout": a["checks_before_rollout"],
            "assumptions": assumptions,
            "notes": notes,
            "cached": cached,
        }

    def gam_forecast(
        ad_units: list[str] | str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        goal_impressions: int | None = None,
        sizes: list[str] | str | None = None,
        countries: list[str] | str | None = None,
        line_item_type: str = "STANDARD",
        line_item: str | None = None,
    ) -> dict[str, Any]:
        """Availability forecast: can this many impressions be booked on these ad units for
        these dates? Returns available, possible and matched impressions, what other line
        items have reserved, the competing line items and a yes / only-with-risk / no verdict.

        ad_units: ad unit ids or names (comma-separated or a list).
        start_date / end_date: the flight, YYYY-MM-DD.
        goal_impressions: impressions you want to book (optional).
        sizes: e.g. 300x250, 728x90 (video sizes end in v, e.g. 640x480v).
        countries: ISO codes (US, GB, …) or Google geo ids.
        line_item_type: STANDARD or SPONSORSHIP.
        line_item: instead of the above, forecast an existing line item (id or name).
        Live mode asks GAM's ForecastService; demo mode estimates from history.
        """
        c = rt.one("gam")
        as_of = rt.yesterday()
        if line_item:
            e = c.entity(line_item) or next(
                iter(c.entities(EntityType.LINE_ITEM, search=line_item)), None
            )
            if e is None or e.type != EntityType.LINE_ITEM:
                raise ConnectorError(f"no GAM line item {line_item!r}")
            return fc.forecast_line(c, e, as_of)
        if line_item_type not in fc.LINE_TYPES:
            raise ConnectorError("line_item_type must be STANDARD or SPONSORSHIP")
        if not start_date or not end_date:
            raise ConnectorError("give start_date and end_date (YYYY-MM-DD) for the flight")
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        if end < start:
            raise ConnectorError("end_date is before start_date")
        units = []
        for u in _as_list(ad_units):
            hit = c.entity(u) or next(
                (x for x in c.entities(EntityType.AD_UNIT) if x.name.lower() == u.lower()), None
            )
            if hit is None or hit.type != EntityType.AD_UNIT:
                raise ConnectorError(f"no GAM ad unit {u!r}")
            units.append(hit)
        if not units:
            raise ConnectorError("name at least one ad unit (or pass line_item)")
        req = fc.ForecastRequest(
            units=units,
            start=start,
            end=end,
            goal=goal_impressions,
            sizes=_as_list(sizes),
            countries=_as_list(countries),
            line_item_type=line_item_type,
        )
        return fc.forecast(c, req, as_of)

    for fn in (
        gam_report,
        gam_refresh_report,
        gam_demand_channels,
        gam_partner_leaderboard,
        gam_unfilled_analysis,
        gam_viewability,
        gam_pricing_rules_review,
    ):
        fn.__doc__ = (fn.__doc__ or "").format(range_words=RANGE_WORDS)

    return [
        ToolSpec("gam_report", gam_report, ("adops", "yield", "troubleshoot")),
        ToolSpec("gam_forecast", gam_forecast, ("adops", "yield")),
        ToolSpec("gam_refresh_report", gam_refresh_report, ("yield",)),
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
