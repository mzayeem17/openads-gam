# Research notes — OpenAds GAM

What the GAM connector is built against, checked on 2026-12-06 (REST reference pages last updated 2026-12-01).

## Google Ad Manager

| Item | Finding | Source |
| --- | --- | --- |
| REST API | "Ad Manager API (Beta)", major version `v1`; in-place backward-compatible releases; clients must ignore unknown fields. Money fields use `{currencyCode, units, nanos}` alongside deprecated `*Micros`. | https://developers.google.com/ad-manager/api/beta/versioning |
| REST coverage | Still missing some SOAP services (e.g. forecasting, some line-item writes); see the community discussion. Use SOAP only for those gaps. | https://github.com/googleapis/googleapis/discussions/912 |
| SOAP API | Latest `v202608` (sunset Aug 2027). `v202605` sunsets May 2027; `v202602` deprecated Nov 2026. Build against `v202608`. | https://developers.google.com/ad-manager/api/soap/deprecation |

| Pricing rules | When more than one pricing rule applies to a request, the higher price takes precedence. `gam_pricing_rules_review` reports the losing rule as having no effect on that unit. | https://support.google.com/admanager/answer/9298008 |
| Demand channel | Reporting dimension values used in the demo: Ad server, Ad Exchange, Preferred Deals, Header bidding, Open Bidding, AdSense; house line items are shown as "House" (an OpenAds label; GAM reports them under Ad server). | https://support.google.com/admanager/table/16419917 |
| Line items per order | 450 (GAM system limit); Prebid line items are split across orders. | https://support.google.com/admanager/answer/1628457 |
| Prebid price granularity | low 0.50→5 (11 lines), medium 0.10→20 (201), high 0.01→20 (2001), auto 0.05→5 / 0.10→10 / 0.50→20 (171), dense 0.01→3 / 0.05→8 / 0.50→20 (425); bids round down; 0.00 bucket included. | https://docs.prebid.org/adops/price-granularity.html |
| Prebid in GAM | One PRICE_PRIORITY line per bucket targeting `hb_pb` (top bid) or `hb_pb_<bidder>` (send all bids, key cut to 20 chars); Prebid Universal Creative per size. Re-check the creative snippet before live use. | https://docs.prebid.org/adops/step-by-step.html |

## Live connector (G7)

| Item | Finding | Source |
| --- | --- | --- |
| Base URL, auth | `https://admanager.googleapis.com/v1/networks/{code}/…`; OAuth 2.0. Scopes `https://www.googleapis.com/auth/admanager` (reports) and `…/admanager.readonly` (reads only). OpenAds uses a service account (JWT bearer grant, key signed with `google-auth` 2.63.3). | https://developers.google.com/ad-manager/api/beta/reference/rest/v1/networks.lineItems/list |
| Reports | Create a report (`visibility` HIDDEN is the default and keeps it out of the UI) → `POST {report}:run` → poll `networks/{code}/operations/reports/runs/{id}` until `done` → `GET {result}:fetchRows` with `pageSize` / `pageToken`. Rows: `dimensionValues[]` and `metricValueGroups[].primaryValues[]` of `ReportValue` (`intValue` / `doubleValue` / `stringValue` / …). | https://developers.google.com/ad-manager/api/reports , https://developers.google.com/ad-manager/api/beta/reference/rest/v1/networks.reports |
| Report filters | `{"fieldFilter": {"field": {"dimension": X}, "operation": "IN", "values": [ReportValue]}}`; operations IN, NOT_IN, CONTAINS, MATCHES, … | same |
| Report time zone | `timeZoneSource` defaults to PUBLISHER (the network's time zone); OpenAds sends it explicitly and reads the zone and currency from `GET networks/{code}`. | same |
| Names used | Dimensions DATE, HOUR, SITE, AD_UNIT_NAME/ID, LINE_ITEM_NAME/ID, ORDER_NAME/ID, ADVERTISER_NAME/ID, COUNTRY_CODE, DEVICE_CATEGORY_NAME, DEMAND_CHANNEL_NAME, RENDERED_CREATIVE_SIZE, YIELD_GROUP_BUYER_NAME. Metrics AD_REQUESTS, IMPRESSIONS, REVENUE, CLICKS, ACTIVE_VIEW_MEASURABLE_IMPRESSIONS, ACTIVE_VIEW_VIEWABLE_IMPRESSIONS, YIELD_GROUP_CALLOUTS, YIELD_GROUP_BIDS. Release notes: UNIFIED_PRICING_RULE_* became PRICING_RULE_*. | same |
| MONEY values | The reference does not say how MONEY metrics are encoded in rows. OpenAds reads `doubleValue` as currency units and an `intValue` for a money metric as micros. **Verify with the opt-in live test.** | — |
| Entities | `adUnits`, `orders`, `lineItems` (+ `lineItems/{id}/creatives` = LineItemCreativeAssociation), `companies` (filter `type = ADVERTISER`), `creatives`, `pricingRules`, `yieldGroups`; list with `pageSize` ≤ 1000 and `nextPageToken`. Line items carry `goal`, `stats.impressionsDelivered`, `missingCreatives`, `targeting.inventoryTargeting.targetedAdUnits[].adUnit`, `targeting.geoTargeting.targetedGeos[]`. Filters use double-quoted strings and full resource names. | https://developers.google.com/ad-manager/api/beta/reference/rest/v1/networks.lineItems |
| Change history | `networks.changeEvents`: `changeTime`, `resourceType`, `entityId`, `user`, `operationType` (CREATE / UPDATE / DELETE). | https://developers.google.com/ad-manager/api/beta/reference/rest/v1/networks.changeEvents |
| Forecasting | SOAP `v202608` `ForecastService` at `https://ads.google.com/apis/ads/publisher/v202608/ForecastService`: `getAvailabilityForecast(ProspectiveLineItem, AvailabilityForecastOptions)` and `getAvailabilityForecastById`. Result: available, possible, matched, reserved and delivered units plus `contendingLineItems`. SOAP elements must follow the WSDL order (startDateTime, endDateTime, lineItemType, costType, creativePlaceholders, environmentType, primaryGoal, targeting). SOAP scope `https://www.googleapis.com/auth/dfp`. Only STANDARD and SPONSORSHIP line items get availability forecasts. | https://developers.google.com/ad-manager/api/reference/v202608/ForecastService , https://developers.google.com/ad-manager/api/reference/v202608/ForecastService.LineItem |
| Geo ids | Live forecasts target Google geo criteria ids (e.g. US 2840); OpenAds maps a few common ISO codes and accepts ids for the rest. | https://developers.google.com/google-ads/api/data/geotargets |
| Test networks | Test networks do not serve ads, so their delivery reports are empty. | https://developers.google.com/ad-manager/api/reports |
| Not verified live | No GAM credentials were used while building (hard rule: no live calls in development). Response shapes are taken from the reference and covered by a fake API in `tests/test_live.py`; run `uv run pytest -m live` with `.env` set to verify. | — |
