# Four additional matched COT-source segments

These are the four non-Gold matches among the five high-confidence numeric source matches. Each exact match is checked against official CFTC rows; this supports report/series interpretation but does not unlock live strategy execution. The report preserves source-key and exact author evidence references.

| Key | Demo instrument | Source match | Notes |
|---|---|---|---|
| `-EmyT5j6rbg:I01` | NZD/CAD（E001—E005） (`unsupported_price_symbol`) | E004 exact official row match | NZD and CAD joint tuple resolves Legacy futures-only Non-Commercial. NZD 2021-01-12→01-19 net 14,707→15,983, Δlong +1,866 / Δshort +590; CAD endpoints 2020-12-01→2021-01-19 net −21,243→+10,326. Seven-report-interval CAD change; exact author source binds pair, not generic lookback. |
| `ES6H5gn5Zqk:I01` | CAD/CHF（E001—E005） (`unsupported_price_symbol`) | E004 exact official row match | CAD 090741 Legacy futures-only Non-Commercial exact: 2022-07-12 net 3,505→2022-08-16 net 26,867; current Δlong +4,945 / Δshort −699. CHF “−5k”/longs closing is not independently unique. CAD/CHF pair not configured. |
| `cV7jNJ9pOAw:I01` | EUR/USD（E001—E003） (`configured_price_symbol`) | E003 exact official row match | EUR 099741 Legacy futures-only Non-Commercial exact on 2020-06-23: long 190,816, short 72,368, net 118,448; official update footer 2020-06-26. EURUSD is configured. |
| `i0obul0-TtM:I01` | XAU/USD（Gold 黄金，见 E001—E005） (`configured_price_symbol`) | E003 exact official row match | Gold 088691 Legacy futures-only Non-Commercial exact: net 168,399 (2021-09-28)→193,349 (2021-10-19); current long +1,379, short −6,431. XAUUSD is configured. Three prior weekly rows still require a separate runtime sequence/coverage check. |

## Interpretation limits

- Numeric source agreement supports the relevant market/report/series, using a consistent truncation convention in the cited examples. It does not establish a strategy-wide threshold or lookback.
- The CAD/CHF example’s CAD figures are discriminating; the CHF wording does not carry a separate unique numeric match.
- Only exact demo assets that match product configuration are marked supported; no symbol is remapped.
- All four remain `blocked_unverified` until formal COT coverage/revision/as-of and native freeze/worker chain pass.
