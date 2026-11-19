# `1q2OhsZVCBU:I01` Gold COT qualification review

## Current disposition

**Current status:** `1q2OhsZVCBU:I01` is verified in the current COT eligibility manifest `4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285`. Its source-bound worker acceptance is recorded in [`cot-three-key-source-bound-worker-acceptance-2026-11-20.json`](cot-three-key-source-bound-worker-acceptance-2026-11-20.json). This authorization binds the COT data contract; it does not by itself establish a generation, screening, or strategy-performance outcome.

The paragraph below is preserved as the **pre-promotion snapshot** from the earlier `9c6af5…` manifest state. Read its `blocked_unverified` status and pending worker checks as historical, not as the current disposition.

The author's COT teaching example is an exact official-source match, and the strategy has a testable candidate COT contract. At that snapshot the key was `blocked_unverified`, and no generation, freeze, or formal job had been started. The separately pinned 2024–26 extension fills the historical gap through 2026-11-03 without changing the 2014–2023 base. The 2026-11-10 rows have no static release bound; they cannot be used unless verified live receipts provide availability.

## Source-faithful translation candidate

The source combines three layers. Preserve all three in controlled generation and later review:

1. **Higher-timeframe context:** monthly gold is only making a shallow test of historical resistance; weekly price is in an uptrend and its latest impulse's 0.382 retracement aligns with prior resistance turned support.
2. **Daily setup and execution:** daily green–red–green consolidation, then a break of the inner red candle's low into the weekly confluence zone (the described daily M sequence); only enter long after the 4H intraday structure shifts from bearish to bullish; target the daily M neckline.
3. **COT direction filter:** the latest usable weekly report shows gold speculative positioning strengthening: long positions are being added, short positions closed, and net positioning rising. The author does not define a minimum number or percentage for “large” / “huge”; do not turn the example values into thresholds.

**Candidate `COT_REQUIREMENTS` fields:** `088691` (COMEX Gold), `legacy`, `noncommercial`, `futures_only`; `long`, `short`, `net`, `change_long`, `change_short`; one current weekly report per as-of read. The COT source is COMEX futures positioning used as a directional proxy beside XAUUSD spot/CFD price bars; do not change the trading instrument to a futures price series. `change_long` and `change_short` are the current report's week-over-week fields, with the preceding report identity checked by the data store. No eight-report lookback is implied.

At each decision, use a report only if its verified `available_at_utc`, or conservative `available_after_utc`, is strictly earlier than that decision. A reliable after-of-day bound is sufficient when the rule does not require same-day or intraday publication timing. Never apply a report before its bound.

## Exact teaching-example evidence

The source E004 says the gold net position rose from about +98k to +140k, with about +15,000 longs added, 26.6k shorts closed, and gross positions around 230k long / 90k short. This matches Legacy futures-only Non-Commercial COMEX Gold (`088691`): report date 2023-03-14, previous report 2023-03-07; current long/short/net `230,823 / 90,492 / 140,331`, changes `+15,249 / -26,608`, previous net `98,474`. The source figures use one consistent display precision. Alternative Legacy combined and Disaggregated series do not match the tuple. Row, ZIP, weekly HTML and receipt hashes are in [`cot-source-semantic-checks-2026-11-20.json`](cot-source-semantic-checks-2026-11-20.json).

The source package states a publication date of **2023-03-29**, but no recording date. In the active conservative availability index, the 2023-03-14 report has `available_after_utc=2023-03-22T04:00:00Z`; the next 2023-03-21 report has `available_after_utc=2023-03-25T04:00:00Z`. Accordingly, an as-of query at 2023-03-29 returns the 2023-03-21 report, not the 2023-03-14 teaching example. The example's exact values are verified, but it does not prove that 2023-03-14 was still the latest report on the upload date; recording may predate upload, and the recording time is unknown.

## Active market data coverage

- `XAUUSD` M1 has 2015–2026 annual files. Read-only row inspection found 2015-01-01 23:00 UTC through 2026-11-10 16:02 UTC. `source=archive` for 2015–2023 and `source=oanda` for 2024–2026. `config/symbols.yaml` maps XAUUSD to `XAU_USD` for OANDA and to the XAUUSD archive directory. The active `H4` and `D1` derived files also cover 2015–2026; weekly and monthly bars are resampled from M1. Strategy-specific gap/quality checks still apply.
- The pinned COT base snapshot is `652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580`; separate historical extension is `d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2`; current live head is `81b43dc2bc4ebdf5d66d2f5201c95581b255383262ce718e5dd3eb227d3efff3`; composite is `b4980619e37b5bbc3df3b0b55366611a60225178ad88c8e6264e7075267f9c42`.
- The base contains 2014-01-07 through 2023-12-26; the pinned extension adds continuous CFTC-verified coverage through 2026-11-03 and does not overlap the base. The 2026-11-10 rows are retained but have no static availability bound. Querying the base alone still returns a stale 2023 row after its end; authorized timelines must explicitly compose base + extension + verified live feed.

## Evidence limits after promotion

- Use the pinned, two-host verified extension `d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2` over base `652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580`; both are immutable and non-overlapping.
- Historical reports use verified `available_after_utc` release bounds; the strategy must continue using strict `available < decision_time`. Rows dated 2026-11-10 lack static bound and remain excluded unless a pinned live receipt proves release availability.
- The current pin and source-bound worker acceptance bind this key's source fingerprint and requirements. The forward-journal proof shows the adapter can replay seven decisions and one synthetic-market trade identically across two COT heads; it does not certify this key's strategy-specific result.
- Preserve the native generation's determination of whether the technical sequence is fully specified. Source translation does not predetermine that judgment.
