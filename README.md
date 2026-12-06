# OpenAds GAM

**An MCP server for end-to-end Google Ad Manager ad ops: reporting, orders and line items, trafficking QA, pacing, yield and demand analysis. It leads with a verdict and shows the evidence behind it.**

*OpenAds by Zayeem.* Part of OpenAds: see also **OpenAds SpringServe**. Both are built on **OpenAds core**.

> Status: early development (v0.1 in progress). Demo mode works with no credentials. The live GAM connector and most GAM modules are being built now; see [PLAN.md](PLAN.md).

## 60-second quick start (demo mode, no credentials)

Needs [uv](https://docs.astral.sh/uv/).

```bash
git clone <this repo> openads-gam
cd openads-gam
uv sync
uv run openads-gam call diagnose_revenue_drop '{}'
```

You get a verdict like:

```
GAM revenue on Sat 2026-12-05 was 17,015.61 USD, 6.1% below the usual Saturday… The drop is in Google Ad Exchange → mobile → acme-news: -57.8% … starting 11:00 America/New_York. … Most likely cause: AdX Backfill — Display (li-9001) — update targeting.custom → NOT page_template = 'amp' … 20 min before the drop started.
```

The numbers are synthetic: a fictional publisher group with planted problems for the tools to find.

### Use it from Claude Code

```bash
claude mcp add openads-gam -- uv run --directory /absolute/path/to/openads-gam openads-gam serve
```

### Use it from Claude Desktop

Add this to `claude_desktop_config.json` (Settings → Developer → Edit Config), then restart Claude Desktop:

```json
{
  "mcpServers": {
    "openads-gam": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/openads-gam", "openads-gam", "serve"]
    }
  }
}
```

## Tools today

| Tool | Profile | What it does |
| --- | --- | --- |
| `diagnose_revenue_drop` | yield, troubleshoot | Verdict, revenue bridge, where (partner → device → site …) and when the drop started, the change that lines up, outside causes, Slack-ready summary |
| `revenue_bridge` | yield, troubleshoot | Splits a revenue change into request, fill and eCPM effects that add up exactly |
| `detect_anomalies` | yield, troubleshoot | Revenue, requests, fill or eCPM outside the normal range for that weekday, per slice |
| `revenue_summary`, `run_report`, `change_history` | yield, troubleshoot | Reports and change history |
| `gam_demand_channels` | yield | Revenue, share, eCPM and change per demand channel: Ad server, Ad Exchange, Preferred Deals, header bidding, Open Bidding, AdSense, house |
| `gam_partner_leaderboard` | yield | Demand partners ranked by revenue with eCPM, bid, win and timeout rates; flags weak partners |
| `gam_unfilled_analysis` | yield, troubleshoot | Where unfilled impressions come from, by ad size, ad unit, device and country |
| `gam_viewability` | yield | Active View viewability and measurability per ad unit, worst first |
| `gam_pricing_rules_review` | yield, troubleshoot | Unified Pricing Rules: floors vs clearing eCPM, fill vs similar units, overlaps, and what the last floor change did |
| `gam_qa_line_items` | adops, troubleshoot | Will it serve? Creatives (attached, approved, sizes), click URLs and trackers (HTTPS, cache-buster), type vs priority, goal, rate, flight, naming |
| `gam_qa_against_io` | adops | IO CSV (text or file) vs trafficking: dates, time zone, goal, CPM, type, geo, devices, sizes, frequency cap, click URL; missing and extra lines |
| `get_line_item` | adops, troubleshoot | Full line item settings with creatives |
| `gam_pacing_report` | adops, troubleshoot, yield | Every line item with a goal: delivered vs expected, run rate, projected finish, goal date, revenue at risk; flags not delivering, at risk, under- and over-pacing |
| `gam_delivery_doctor` | troubleshoot, adops | Why one line item is under- or over-delivering: ranked causes (creative approval or sizes, higher-priority competition, inventory vs goal, key-values, frequency cap, delivery rate, status) with evidence, a fix each, and recent changes |
| `find_campaign` | adops, troubleshoot | Typo-tolerant search for orders, line items and creatives |
| `pause_or_resume` | adops | **Write, guarded.** Pause or resume a line item |
| `gam_create_order` | adops | **Write, guarded.** New order (and advertiser if new), created as a draft |
| `gam_create_line_items` | adops | **Write, guarded.** Direct line items from specs or straight from an IO CSV, as drafts, with pre-flight QA warnings |
| `gam_create_prebid_line_items` | adops | **Write, guarded.** Prebid price-bucket line items (low, medium, high, auto, dense or custom), Universal Creatives per size, split into orders of 450 |
| `gam_bulk_update_line_items` | adops | **Write, guarded.** End date or extend N days, goal, CPM, priority, frequency cap, delivery rate, status across many line items |
| `list_accounts`, `inventory_tree`, `targeting_lookup` | all | Network, sites, ad units, key-values |

Coming next (see [PLAN.md](PLAN.md)):

- **Live connection:** native GAM reporting and forecasting through the live API.

Profiles: `all` (default), `adops`, `yield`, `troubleshoot`, for example `uv run openads-gam serve --profile yield`.

## Safety

- **Read-only by default.** Write tools only preview unless `OPENADS_ENABLE_WRITES=1`.
- **Dry run first.** A write returns a diff and a `confirm_token`. Applying needs a second call with that token, which is tied to that exact change, expires in 10 minutes and works once.
- **Drafts.** Created orders and line items start as drafts; nothing serves until someone activates it in GAM.
- **Audit log.** Every applied write is appended to `~/.openads/audit.jsonl`.
- **No telemetry.**

## Command line

```bash
uv run openads-gam --version
uv run openads-gam tools [--profile yield]
uv run openads-gam call <tool> '<json args>'
uv run openads-gam serve [--profile adops] [--transport stdio|http] [--port 8765]
uv run openads-gam demo export ./openads-gam-demo   # sample IO and DSP report CSVs
```

## Development

```bash
uv sync
uv run pytest --cov
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```

## License

MIT — see [LICENSE](LICENSE). OpenAds by Zayeem · © 2026 Mohttashim Zayeem Chekan.
