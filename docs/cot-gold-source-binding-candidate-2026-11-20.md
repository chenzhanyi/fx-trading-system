# Gold I01 COT source binding candidate

**Historical capsule:** this reproducible evidence record was captured against the earlier `9c6af5d82c5c5f4b8ffea27e705ee9bcc5c2ff0552372c79b851e07077cfeed7` eligibility snapshot, where `1q2OhsZVCBU:I01` was `blocked_unverified`. Its JSON and embedded hashes retain that historical state; they are not the current disposition. The key is verified in the current `4b7c60516e7632068d35b23c81d4d94f5aa3827d1acd10fb17c93434d346c285` manifest. See [`cot-gold-I01-qualification-2026-11-20.md`](cot-gold-I01-qualification-2026-11-20.md) and [`cot-three-key-source-bound-worker-acceptance-2026-11-20.json`](cot-three-key-source-bound-worker-acceptance-2026-11-20.json) for current authorization and worker evidence. Authorization binds the COT data contract; it does not assert generation or strategy results.

## Identity and candidate contract

- Source fingerprint: `e8f0f6dd05435f16adbbede94975f965ab639b6833705378f5dfda13ca97a3cc`
- Source requirement SHA256: `81a01d070a3fa4f1897b74e527cd886f0d586a948cf1cf8950c57a267ccbdd90`
- Eligibility manifest SHA256: `9c6af5d82c5c5f4b8ffea27e705ee9bcc5c2ff0552372c79b851e07077cfeed7`
- Strategy instrument: XAUUSD. It is explicitly configured in `config/symbols.yaml`.
- Candidate COT contract: COMEX Gold `088691`, Legacy futures-only, Non-Commercial, fields `long`, `short`, `net`, `change_long`, `change_short`; one report supplies latest as-of fields. This is a candidate only.

## Exact author example and official row

The author’s E004 says Gold net rose from +98k to +140k, +15,000 longs were added, 26,600 shorts were closed, with current gross 230k long and 90k short. The official 2023-03-14 Legacy futures-only Non-Commercial Gold row is long 230,823, short 90,492, net 140,331, change-long +15,249, change-short −26,608. The 2023-03-07 row is long 215,574, short 117,100, net 98,474. One consistent toward-zero display convention reproduces the author’s abbreviated values.

The paired official weekly files, annual archives, source URLs, footer evidence and SHA256 values are embedded in [the JSON capsule](cot-gold-source-binding-candidate-2026-11-20.json) and `docs/cot-source-semantic-checks-2026-11-20.json`. Same-date combined and disaggregated controls were also checked and do not reproduce the full tuple.

## Same-author tool cross-check

The author’s first-party site states that YouTube analysis uses the same Smart Money COT Data tool. The pinned tool exhibit checks 8 DXY weeks (40 displayed long/short/change/net values) and 15 comparison groups, each with 0/8 exact weeks; only Legacy futures-only Non-Commercial matched. This supports the author’s same-tool long/short/change/net field convention. A separate first-party 8-week DXY cross-check now verifies the displayed current % of OI long/short columns against official CFTC fields and independent recomputation (16/16). That does not define 52-week saturation/range labels or a per-strategy lookback. The image and HTML hashes are included in `docs/COT作者工具欄位核對-2026-11-20.json`.

## Historical evidence boundaries

- The paired 2024–26 CFTC extension is now pinned as `d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2`, bound to base `652912642b571f6f17024a58428178434beb2986e552e2bbb83f154fc7eec580`, and validated on both hosts. Gold reports are available through 2026-11-03; 32 rows for 2026-11-10 have no static release bound and require verified live evidence. No 2024+ price data was read for this review.
- The exact example is a dated teaching example, not a threshold. Video publication date is 2023-03-29; the recording date is unknown. The source policy therefore uses only rows whose verified availability is strictly before each strategy decision. Do not assume the 2023-03-14 row was latest at recording/upload.
- Exact-key trusted source-freeze/worker binding and native per-key generation receipt evidence remain pending. The verified platform acceptance file documents native as-of/truncation and forward-journal behavior; it does not by itself authorize this key.

No eligibility state, strategy, COT dataset, or formal work was changed by preparing this capsule.
