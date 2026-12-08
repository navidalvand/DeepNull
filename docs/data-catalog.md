# Data catalog and independent research evidence

No provider is enabled by P01. All external observations are unadmitted until the explicit P02 contract is verified and approval/rights recorded. The source records below are findings, not checked-in data or a live validation report.

| Source | Verified observation | Remaining admission work |
|---|---|---|
| PriceDB / TGJU | Direct 18K-per-gram archive returned 7,415 distinct local timestamp records; excluding 721 exact-midnight records gives 4,595 **candidate** same-calendar-day pairs within 55–65 minutes. Median adjacent quote separation was about 60 min overall and 30 min during Nov–Dec 2026; Apr 28 to Oct 3 gap. The downloaded JSON SHA-256 was `0c48c7ed14f47a7b5d76519ffdfa69aa548131e03674dc4d2b4b284a104ecfcc`. | Align a real calendar and genuine free-market USD/XAU. Do not equate archive quote times with historical availability. [API documentation](https://prices.readme.io/reference/introduction) says personal use; legal rights for deployment, long-term retention and redistribution not established. |
| Hesabdari Rates / TGJU | Sampled genuine 18K quotes in Git snapshots and repeated stale overnight quotes. The branch head reviewed had latest rate snapshot December 2, 2026. | Separate original quote time and commit/capture time; audit full span/terms. Not independent validation of another TGJU source. |
| Talasanj | [Developer docs](https://talasanj.info/توسعه-دهندگان) show minute history only in the current session, longer archives are daily. Its [methodology](https://talasanj.info/) derives gram price from the melted-gold mithqal quote, so it is not the observed target series. One documented no-key read returned 200 and declared toman with a response-wide update time. | Not a direct domestic benchmark. Terms restrict downstream API/resale; check permitted auxiliary use and per-instrument availability before enablement. |
| Rial Rates / TGJU | [Collector code](https://github.com/h-sadegh/rial-rates/blob/main/collector.py) copies native TGJU values unchanged even though outbound field names say `_tmn`; compared source timestamp and snapshot. | Quarantine unit claims until pinned+verified. Do not apply a multiplier based on field names. Not independent of PriceDB/Hesabdari. |
| Dukascopy / XAUUSD | [Data feed FAQ](https://www.dukascopy.com/swiss/english/about/faq/) describes indicative bid/ask quotes and quoted sizes, not executed domestic gold trades. [Website terms](https://www.dukascopy.com/swiss/english/legal-pages/terms-of-use/) require express consent for automated acquisition. | No automated archive collection. The [bulk route](https://wiki.dukascopy.com/en/development/data-export/) is Requester Pays; blocked at zero approved spend. Find a licensed, free alternative or ask owner only when blocking. |
| Wallex / USDT–TMN | [Exchange API docs](https://api-docs.wallex.ir/) show UDF OHLCV history, `USDTTMN`, Unix bar-open seconds. Bounded probe could not establish live response. | Display exchange identity; candidate documented toman conversion applies only after exact endpoint validation. Verify volume denomination and rights. Never fill `USD_IRR_FREE` with this proxy. |
| Nobitex / USDT–IRT | [Market-data docs](https://github.com/nobitex/docs-api/blob/master/source/includes/_market_data.md) show UDF bar-open seconds and `USDTIRT`; differently scoped docs use both rial and toman terminology. No live payload verified. | Do not infer price multiplier or volume denominator from ticker; verify endpoint and policy before enablement. Not free-market USD. |
| TGJU direct | [Official free USD description](https://www.tgju.org/profile/price_dollar_rl); several candidate histories share this lineage. | Separate daily and intraday; freeze lawful source/retention policy, explicit source timestamps, and native units before admission. |

The exploratory pair count is not a dataset sign-off, cadence gate, confidence score or financial claim. Do not reuse the December 8, 2026 and earlier inspected archive as an untouched final holdout. Keep real/fixture namespaces separate and preserve revisions, units, observed/available times, and source lineage.

### PriceDB event-time co-coverage (exploratory, not historical availability)

The [free-market USD archive](https://api.priceto.day/tgju/current/price_dollar_rl/hourly-history.json) returned 6,505 rows; bytes SHA-256 `3d917ef770b6582a854b86a941564d8183b335f97e45fecca303316aa7b4de0f`. After removing exact-midnight markers and deduplicating timestamps, there were 6,694 gold / 5,862 FX timestamps across 736 / 656 local dates (656 shared). At each gold quote event time, the last USD quote on that date and not in the future was within 5 minutes for 1,348 cutoff candidates, 15 minutes for 1,456, and 60 minutes for 3,620. Do not mix these counts with resolved forecast labels or interpret archived timestamp as contemporaneous availability. Source-local time handling is documented in [PriceDB's parser](https://github.com/margani/pricedb/blob/8ae04fbc066148af2349822b7ab8ae628ce38379/worker/src/time.js); its data and the other TGJU mirrors are not independent. [TGJU terms](https://www.tgju.org/terms) and data rights remain a distinct gate. No production feed or data export is enabled.

### Additional candidates

- [Standard Bullion Market Data](https://standardbullion.com/market-data) documents a free anonymous XAU feed, with clickable attribution and no bulk raw redistribution or resale. Two bounded anonymous GETs succeeded for the [24-hour method](https://standardbullion.com/api/v1/market/history?metal=XAU&range=24h) and [one-month method](https://standardbullion.com/api/v1/market/history?metal=XAU&range=1m). The former contained 96 unique UTC points, 15-minute median spacing, SHA-256 `78cf0c1760625055f8945bf2b4e064d2d1fb3826ce65a2166dfe308984b5eb24`; the latter contained 271 points, 240-minute median spacing, SHA-256 `210abf826d7472ee50bb6bc1e9c1631685e3ecf96de8a21aeb70fae67311f505`. Treat as an indicative XAU/USD-per-troy-ounce auxiliary, not trades or domestic gold. No raw sample retained; validate storage/ML rights and availability before production.
- [AlanChand](https://alanchand.com/en/methodology) describes domestic dealer quotes and granular updates, but its [API](https://alanchand.com/en/media/api) requires a paid subscription after a short trial and its standard archive is daily. It may also use a backup reference, so examine lineage before use. No token, signup, or payment initiated.
- [HistData format documentation](https://www.histdata.com/f-a-q/data-files-detailed-specification/) describes bid-based M1 bars and fixed EST without DST; it lists XAU/USD among research downloads. No archive or reuse rights verified. Do not infer exchange trade volume from these formats.


## Regenerate the current offline source audit

```sh
umask 077
mkdir -p artifacts/reports
uv run --locked deepnull data audit > artifacts/reports/source-audit.json
```

This checks registry policy/configuration, not feed reachability or genuine historical coverage. The 2026-12-08 exact run showed all three required assets not admitted, no point-in-time dataset, no network attempted, and `COLLECT_ONLY`. The output is stored in the checkout's ignored artifact directory, not mixed with raw provider records or checked into public history.
