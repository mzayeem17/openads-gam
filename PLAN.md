# Plan — OpenAds GAM

OpenAds GAM covers Google Ad Manager end to end. Shared pieces (model, write guard, demo world, revenue analysis, server kit) come from `openads-core`.

## What ad-ops people ask for (Reddit r/adops, 2026-12-06)

| Pain | Seen in |
| --- | --- |
| Direct line items over-pacing (500%+) and finishing weeks early | "Direct campaigns over pacing and delivering out too quickly" |
| Big campaigns under-delivering; "check which line items are short only for lack of inventory, not priority" | "Big ad campaign underdelivering when it should not be", "Google Ad Manager Diagnosing" |
| Units unfilled despite eligible line items: missing sizes, too few creatives for multi-unit line items, house line items capped | "Why would a unit be unfilled despite seemingly eligible line items", "High unfilled rate on GAM", "Unfilled GAM impressions despite RON house ads" |
| Creating and bulk-editing 2,000–20,000 Prebid price-bucket line items | "Create Prebid Line Items in GAM", "Bulk edit prebid line items?" |
| Trafficking QA mistakes even with checklists | "I keep making mistakes even with an extensive QA process", "Campaign QA Process" |
| Unified Pricing Rules across AdX / Open Bidding / Prebid; outdated floors | "Unified Pricing Rules, AdX & Prebid Mess", "GAM floor pricing strategy?" |
| AdX / Open Bidding vs header bidding revenue: which channel earns what | "Google AdX and OpenBidding revenues dropped after Header Bidding", "Header Bidding revenue from GAM reports" |
| Forecasts showing 0 or confusing availability | "GAM showing 0 impressions available in forecasting", "GAM Forecasting Practices" |
| Frequency caps only at line level; viewability gaps | "How does GAM frequency capping work?", "Worth chasing the last percentage points…" |

## Modules (build order)

| # | Module | Tools (planned) | Notes |
| --- | --- | --- | --- |
| G1 | Scaffold | `get_line_item`, shared OpenAds tools, `demo export` | Done |
| G2 ✅ | Richer GAM demo world (in openads-core) | — | Demand channels (direct, AdX, Open Bidding, header bidding, AdSense, house), unfilled by size, viewability, UPRs, more orders and flights with planted over- and under-pacing |
| G3 ✅ | Pacing and delivery | `gam_pacing_report`, `gam_delivery_doctor` | Every active direct line item: delivered vs expected to date, projected finish, required daily; over-pacing alerts; ranked under-delivery causes (priority competition, targeting, frequency cap, creative sizes or approval, forecast) |
| G4 ✅ | Yield and demand | `gam_demand_channels`, `gam_partner_leaderboard`, `gam_unfilled_analysis`, `gam_viewability`, `gam_pricing_rules_review` | Revenue, eCPM, share of impressions and fill per channel and partner; where unfilled impressions go (size, unit, device); floors vs clearing prices |
| G5 ✅ | Trafficking QA | `gam_qa_line_items`, `gam_qa_against_io` | IO vs setup diff (dates, goal, rate, sizes, targeting, frequency cap, creatives, click URLs, trackers), naming rules, "will it serve" pre-launch checks |
| G6 ✅ | Orders and line items (guarded writes) | `gam_create_order`, `gam_create_line_items`, `gam_create_prebid_line_items`, `gam_bulk_update_line_items` | Dry-run diff first; Prebid price-bucket generator (low / medium / high / dense / custom) |
| G7 ✅ | Reporting and live connector | `gam_report`, `gam_forecast` | Ad Manager REST v1 for reports, entities and change history; SOAP `v202608` ForecastService; service-account auth. Read-only: live writes are preview-only |
| G8 ✅ | Refresh report | `gam_refresh_report` | Ad-refresh breakdown from a key-value reported as a custom dimension (`customDimensionKeyIds` + `CUSTOM_DIMENSION_0_VALUE`), judged by the shared refresh analysis and returned as CSV for `refresh_impact`; demo mode splits the demo totals across refresh counts |

G3–G6 also cover the GAM side of the brainstorm's P0.3 (Campaign Launch QA), P0.4 (Delivery Doctor) and P0.6 (Floor Lab).
