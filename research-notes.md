# Research notes — OpenAds GAM

What the GAM connector is built against, checked on 2026-12-06. Re-check before building the live connector (G7).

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
