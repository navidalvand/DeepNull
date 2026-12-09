# Public data samples

These are **real, publicly reusable U.S. government data** with source receipts, not market fixtures or DeepNull forecasts. Both are `AUXILIARY_ONLY`. Neither supplies an observed Iranian 18K gold target, free-market USD/IRR, XAU/USD, authenticated historical availability, or a training cohort. They are not loaded by the application.

| File | Actual coverage | Source and rights |
|---|---|---|
| [Treasury 2-year and 10-year par yields](us-treasury-par-yield-2023-08-to-2026-12.json) | 828 distinct published daily dates, 2023-08-15–2026-12-08; yields in annual percent, as exact decimal strings | U.S. Department of the Treasury [documented XML feed](https://home.treasury.gov/treasury-daily-interest-rate-xml-feed), [official methodology](https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics/treasury-yield-curve-methodology), [U.S. government works](https://uscode.house.gov/us/usc/t17/s105/). Includes only Treasury-published computed rates, not any underlying third-party quotes. |
| [Federal Reserve monetary-policy release metadata](fed-board-monetary-policy-2026-12-09.json) | 15 official release links in one feed snapshot, with publisher-reported dates from 2026-06-17 to 2026-11-24 UTC | Board of Governors of the Federal Reserve System [monetary-policy RSS](https://www.federalreserve.gov/feeds/feeds.htm), [reuse notice](https://www.federalreserve.gov/disclaimer.htm). Only official link, timestamp and hash metadata are included, not article text, images or outside materials. |

The Treasury extract uses the documented year query for 2023–2026 and keeps only `NEW_DATE`, `BC_2YEAR`, and `BC_10YEAR` from August 15, 2023. The four retrievals are recorded independently. Another monthly query independently matched all 19 November 2026 dates and both decimal strings on each date. There are no duplicate dates or blank selected values; unreported dates were not interpolated. The date is a published reference date, not the clock time of an individual transaction or a guaranteed release deadline.

The Board feed receipt records the time **we** fetched the snapshot, separately from the publication timestamps in the feed. A retrieval on December 9 cannot prove when a historical forecast could have seen those records. Likewise, the Treasury's usual daily publication timing is not a per-record availability witness. Do not shift dates, create artificial intraday rows or use either snapshot as evidence of historical point-in-time eligibility.

All included source links are attributable to the named publishers. No Iranian vendor file or price row is included here. A publicly reachable archive or a third-party mirror's license label is not an upstream redistribution grant. See the [source catalog](../data-catalog.md) for what is withheld and why.

Verify the exact packaged data without starting DeepNull:

```sh
cd docs/public-data
sha256sum -c SHA256SUMS
```
