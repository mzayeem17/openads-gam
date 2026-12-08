# OpenAds GAM

[![CI](https://github.com/mzayeem17/openads-gam/actions/workflows/ci.yml/badge.svg)](https://github.com/mzayeem17/openads-gam/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![MCP server](https://img.shields.io/badge/MCP-server-teal.svg)

**Ask Claude why revenue dropped, whether a campaign will deliver, or what a new floor would do. An open-source MCP server and CLI for Google Ad Manager ad ops: reporting, trafficking QA, pacing, delivery diagnosis, discrepancies and yield analysis.**

![OpenAds GAM](docs/social-preview.png)

Part of **OpenAds by Zayeem**, open-source tools for ad ops, yield and ad troubleshooting: [OpenAds GAM](https://github.com/mzayeem17/openads-gam) · [OpenAds SpringServe](https://github.com/mzayeem17/openads-springserve) · [OpenAds Buy Side](https://github.com/mzayeem17/openads-buyside) · [vast-inspector](https://github.com/mzayeem17/vast-inspector) · [adstxt-manager](https://github.com/mzayeem17/adstxt-manager) · [schain-validator](https://github.com/mzayeem17/schain-validator) · [ad-debugger-extension](https://github.com/mzayeem17/ad-debugger-extension) · [inapp-ad-debugger](https://github.com/mzayeem17/inapp-ad-debugger) · [creative-safety-scanner](https://github.com/mzayeem17/creative-safety-scanner)

> v0.2.0 · Demo mode needs no credentials · Read-only by default: every write is off until you enable it, previews first and needs a confirm token

## Why this exists

Most of an ad ops day is spent finding out why. Why did revenue fall yesterday? Why is this line item behind? Why does the buyer's number not match ours? The data to answer is in Google Ad Manager, but getting to it means building a report, exporting it, comparing it with last week in a spreadsheet, and then checking the change history by hand. A single question can take an hour, and it comes up every morning.

OpenAds GAM does that routine for you. You ask the question in plain words; it pulls the right report, compares it with a sensible baseline, checks what changed, and answers with a verdict first and the evidence behind it.

## What it does for you

| Your question | What you get |
| --- | --- |
| "Why did revenue drop yesterday?" | A verdict, the split into requests, fill and eCPM, the partner, device or site where it started, and the change that lines up with it |
| "Is this campaign set up correctly?" | Trafficking QA against the insertion order: dates, goals, rates, targeting, sizes, creatives and click URLs, with every mismatch listed |
| "Will these line items deliver?" | Pacing for every line item with a goal, the revenue at risk, and ranked causes with a fix for the ones behind |
| "Why does the partner's report not match ours?" | The gap per item, day, device and country, the likely cause, and an escalation note |
| "What happens if I raise the floor?" | Break-even fill, where the money sits by price band, and a simulated revenue range |
| "How are my demand partners doing?" | Channel and partner leaderboards with eCPM, bid, win and timeout rates, and the weak ones flagged |
| "Anything I should know this morning?" | A morning summary and alerts you can send to Slack or email |
| "Can I book this?" | An availability forecast with a yes, only-with-risk or no |

It can also create orders, line items and Prebid price-bucket line items, and update many line items at once. Those are guarded writes: off by default, shown as a preview, and applied only with a confirm token. This works on a live GAM network too: new orders and line items are created as drafts.

## Who it is for

- **Ad ops and trafficking teams** who launch, check and fix campaigns in Google Ad Manager.
- **Yield and revenue analysts** who explain revenue changes and test floors.
- **Publishers without a data team** who want the answer without building a dashboard.

## How it works

1. Install it and add it to Claude Desktop or Claude Code (below), or use the command line.
2. Start in demo mode, a synthetic publisher with planted problems to find, or connect your own network with a service account.
3. Ask a question. Each answer leads with a verdict, shows the evidence, and says what it assumed.

## 60-second quick start (demo mode, no credentials)

It is on [PyPI](https://pypi.org/project/openads-gam/), so there is nothing to clone. `uvx` comes with [uv](https://docs.astral.sh/uv/) and runs the tool in its own environment. If you prefer pip: `pip install openads-gam`, then run the same commands without `uvx`.

```bash
uvx openads-gam call diagnose_revenue_drop '{}'
```

You get a verdict like:

```
GAM revenue on Sat 2026-12-05 was 17,015.61 USD, 6.1% below the usual Saturday… The drop is in Google Ad Exchange → mobile → acme-news: -57.8% … starting 11:00 America/New_York. … Most likely cause: AdX Backfill — Display (li-9001) — update targeting.custom → NOT page_template = 'amp' … 20 min before the drop started.
```

The numbers are synthetic: a fictional publisher group with planted problems for the tools to find.

### Use it from Claude Code

```bash
claude mcp add openads-gam -- uvx openads-gam serve
```

### Use it from Claude Desktop

Add this to `claude_desktop_config.json` (Settings → Developer → Edit Config), then restart Claude Desktop:

```json
{
  "mcpServers": {
    "openads-gam": { "command": "uvx", "args": ["openads-gam", "serve"] }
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
| `reconcile_delivery` | adops, yield, troubleshoot | Partner report (try `demo:dsp_report`) (DSP, SSP, CM360, IAS, DV CSV) vs the ad server: matches items by ID or fuzzy name, gap per item, day, device and country, likely causes (time zone, served vs rendered, IVT, viewability, sudden change, geo, pricing), escalation note |
| `reconcile_billing` | adops, yield | Monthly billing view: what each partner should pay under the agreed terms, and the clawback risk |
| `morning_summary` | yield, troubleshoot, adops | Yesterday vs last week and the usual weekday: revenue bridge, top movers (site, ad unit, partner, device), partner mix shift, anything outside its normal range, Slack-ready text; can post it to Slack / email |
| `weekly_partner_review` | yield | Each demand partner, this week vs last: revenue, share, eCPM, fill, bid, win, timeout and error rates, with flags and one action each |
| `publisher_scorecard` | yield | Each site, this month vs last: revenue per day, fill, eCPM, RPM, viewability, top partners, a grade A–F and what moved it |
| `run_alerts` | yield, troubleshoot | Alert rules (built-in or your TOML file): a metric off its weekday baseline, too far from last week or past a line; sends new alerts to Slack / email only when asked |
| `refresh_impact` | yield | Did ad refresh or lazy-load help the page? Page RPM with viewability, impressions per page view and eCPM vs a control or the period before; per-refresh breakdown and a suggested cap (try `demo:refresh_test`, `demo:lazy_load_test`) |
| `gam_report` | adops, yield, troubleshoot | Any GAM report in GAM's own dimension and metric names (live: every API name; demo: the common ones) |
| `gam_refresh_report` | yield | Ad refresh straight from GAM: impressions, revenue, viewability, clicks and ad requests per refresh count, read from the refresh key-value (a key reportable as a custom dimension). Says which refresh levels are worth serving, suggests a cap, and returns CSV for `refresh_impact`. Page views come from analytics: pass `page_views`, or the result is flagged |
| `gam_forecast` | adops, yield | Availability forecast for ad units, dates, sizes and countries (or an existing line item): available, possible and matched impressions, competing line items, and a yes / only-with-risk / no verdict |
| `gam_demand_channels` | yield | Revenue, share, eCPM and change per demand channel: Ad server, Ad Exchange, Preferred Deals, header bidding, Open Bidding, AdSense, house |
| `gam_partner_leaderboard` | yield | Demand partners ranked by revenue with eCPM, bid, win and timeout rates; flags weak partners |
| `gam_unfilled_analysis` | yield, troubleshoot | Where unfilled impressions come from, by ad size, ad unit, device and country |
| `gam_viewability` | yield | Active View viewability and measurability per ad unit, worst first |
| `gam_pricing_rules_review` | yield, troubleshoot | Unified Pricing Rules: floors vs clearing eCPM, fill vs similar units, overlaps, and what the last floor change did |
| `floor_breakeven`, `floor_landscape`, `floor_simulate`, `floor_test_review` | yield | Floor and Pricing Lab: break-even fill, where the money sits by price band, what a new floor would do (with a range; give a pricing rule ID, an ad unit or a bid-range CSV), and whether a floor change paid off on revenue per 1,000 requests |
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

Profiles: `all` (default), `adops`, `yield`, `troubleshoot`, for example `uvx openads-gam serve --profile yield`.

## Live mode (your own GAM network)

1. In Google Cloud, create a service account and a JSON key, and enable the **Google Ad Manager API**.
2. In GAM, go to **Admin → Global settings → Network settings**, turn on **API access**, and add the service account's email as an **API user** with a role that can run reports and view inventory and orders. A read-only role is enough.
3. Create a `.env` file in the folder you run the command from (template: [`.env.example`](.env.example)) and set:

   ```bash
   OPENADS_GAM_MODE=live
   GAM_NETWORK_CODE=12345678                     # the number in your GAM URL
   GAM_SERVICE_ACCOUNT_KEY=/path/outside/repo/key.json
   ```

4. Check it: `uvx openads-gam call list_accounts '{}'`.

In Claude, the server does not start in your folder, so it will not find that `.env`. Point it there: use `uvx --directory /absolute/path/to/folder openads-gam serve` as the command (in Claude Desktop: `"args": ["--directory", "/absolute/path/to/folder", "openads-gam", "serve"]`).

What live mode uses:

- **Ad Manager API v1 (REST)** for reports, ad units, orders, line items, creatives, pricing rules, yield groups and change history. Each report is saved once as a *hidden* report (it does not appear in the GAM UI) and reused; results are cached locally (15 minutes for recent days, 6 hours for older ones) and calls are rate-limited, because GAM quotas are shared with the UI.
- **Key-value reports** for `gam_refresh_report`: the key is looked up by name in `networks.customTargetingKeys` and reported with `customDimensionKeyIds` + `CUSTOM_DIMENSION_0_VALUE`. In GAM the key must have Reporting set to *Custom dimension*; GAM collects it only from then on.
- **SOAP `v202608` ForecastService** for `gam_forecast` (REST has no forecasting yet).
- **Read-only unless you turn writes on.** With `OPENADS_ENABLE_WRITES` unset, the connector's HTTP layer refuses every call that is not a read or a report run.

### Writes on a live network

Set `OPENADS_ENABLE_WRITES=1` and the write tools apply their changes through the Ad Manager REST API, always after a dry run and a confirm token:

| Tool | What it changes in GAM |
| --- | --- |
| `gam_create_order` | Creates the order, and the advertiser if it is new |
| `gam_create_line_items` | Creates line items (display or video) with ad unit, country and key-value targeting, frequency caps and attached creatives |
| `gam_create_prebid_line_items` | Creates the price-bucket key and values, the Prebid Universal Creative, the order(s) and one line item per bucket |
| `gam_bulk_update_line_items` | Updates end date, goal, rate, priority, frequency cap and delivery pace, and pauses or resumes line items |

What to expect:

- **Everything is created as a draft.** OpenAds never approves an order, so nothing it creates can serve until someone approves it in GAM. It also never deletes or archives anything, and does not create ad units.
- **Your GAM role decides what is allowed.** The service account needs a role that can edit orders and line items (the built-in Trafficker role is enough). Creating key-values for Prebid needs a role that can edit key-values (Trafficker cannot; an administrator role can). If the role does not allow a step, the tool says so and stops before creating anything.
- **Pause and resume need an approved order, and resume needs an active creative.** GAM refuses otherwise; the tool tells you when that is the reason.
- **Large changes are several API requests.** If one fails part way, the error lists what was already created.
- Try it on a [GAM test network](https://developers.google.com/ad-manager/api/beta/getting-started) first. The opt-in live write test only runs against one.

Not available from the GAM API, so not in live answers: a display / video / CTV *format* dimension (filter by ad unit instead) and ad requests split by line item (fill rate is shown at ad unit level). Test networks do not serve ads, so their reports come back empty.

## Safety

- **Read-only by default.** Write tools are not offered at all unless `OPENADS_ENABLE_WRITES=1`. The same switch gates the live connector: without it, it refuses every write route.
- **Guarded file reads.** MCP tools only read `.csv`, `.tsv` and `.txt` inputs, never hidden files. Set `OPENADS_FILES_DIR` to confine reads to one folder.
- **HTTP transport needs a token** when bound beyond localhost (`OPENADS_HTTP_TOKEN`, 24+ characters).
- **Dry run first.** A write returns a diff and a `confirm_token`. Applying needs a second call with that token, which is tied to that exact change, expires in 10 minutes and works once.
- **Drafts.** Created orders and line items start as drafts; nothing serves until someone approves the order in GAM. OpenAds never approves, deletes or archives.
- **Audit log.** Every applied write is appended to `~/.openads/audit.jsonl`.
- **No telemetry.**

## Command line

```bash
uvx openads-gam --version
uvx openads-gam tools [--profile yield]
uvx openads-gam call <tool> '<json args>'
uvx openads-gam serve [--profile adops] [--transport stdio|http] [--port 8765]
uvx openads-gam demo export ./openads-gam-demo   # sample IO and DSP report CSVs
```

### Morning summary and alerts (cron)

```bash
uvx openads-gam morning                 # print yesterday's summary
uvx openads-gam alerts                  # check the alert rules; exit code 1 if any fired
uvx openads-gam alerts --send --rules alerts.toml   # post new alerts to Slack / email
```

Set `OPENADS_SLACK_WEBHOOK_URL` (a Slack incoming webhook) and/or `OPENADS_SMTP_HOST`, `OPENADS_ALERT_EMAIL_FROM` and `OPENADS_ALERT_EMAIL_TO` in `.env`. Alerts already sent for a day are not sent again. Nothing is sent without `--send` (or `send=true` from Claude).

## Development

```bash
git clone https://github.com/mzayeem17/openads-gam.git
cd openads-gam
uv sync
uv run pytest --cov
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```

## Feedback

If a report looks wrong or a question you ask every day is missing, please [open an issue](https://github.com/mzayeem17/openads-gam/issues). A star helps other ad ops teams find the project.

## License

MIT — see [LICENSE](LICENSE). OpenAds by Zayeem · © 2026 Mohttashim Zayeem Chekan.
