# Research notes — OpenAds GAM

What the GAM connector is built against, checked on 2026-12-06. Re-check before building the live connector (G7).

## Google Ad Manager

| Item | Finding | Source |
| --- | --- | --- |
| REST API | "Ad Manager API (Beta)", major version `v1`; in-place backward-compatible releases; clients must ignore unknown fields. Money fields use `{currencyCode, units, nanos}` alongside deprecated `*Micros`. | https://developers.google.com/ad-manager/api/beta/versioning |
| REST coverage | Still missing some SOAP services (e.g. forecasting, some line-item writes); see the community discussion. Use SOAP only for those gaps. | https://github.com/googleapis/googleapis/discussions/912 |
| SOAP API | Latest `v202608` (sunset Aug 2027). `v202605` sunsets May 2027; `v202602` deprecated Nov 2026. Build against `v202608`. | https://developers.google.com/ad-manager/api/soap/deprecation |

