# COT cohort instrument support review (2026-11-20)

Scope: 187 pinned COT cohort ideas. This is a read-only instrument-scope check, not a COT eligibility decision.

Configured price symbols: EURUSD, XAUUSD.
Classification totals: {'unsupported_price_symbol': 142, 'configured_price_symbol': 43, 'multi_instrument_scope': 2}; by type: {'main': {'unsupported_price_symbol': 135, 'configured_price_symbol': 41, 'multi_instrument_scope': 1}, 'variant': {'unsupported_price_symbol': 7, 'multi_instrument_scope': 1, 'configured_price_symbol': 2}}.

Only explicit `demo_instruments` pairs/assets were mapped. Currency hints used for COT matching are not treated as trade symbols. No prices or price columns were read; this uses `config/symbols.yaml` and frozen source inventory text only. Unsupported instruments are not rewritten to EURUSD/XAUUSD.

## Numeric source matches

- `-EmyT5j6rbg:I01` (main; demo NZD/CAD（E001—E005）; support `unsupported_price_symbol`): E004 source quote: “from a COT perspective……if we check the nzd……net positions have increased from 14.7k all the way up to 15.9k……with another 1.8k longs added with the last report and only 590 shorts……on the cad we can see that the cad is getting even stronger in fact we went from having -21.2k net positions……with 49.9k shorts and only 28.7k longs all the way up to having the completely opposite scenario so +10.3k net positions so positive with 43.6k long positions and 33.3k shorts”
- `1q2OhsZVCBU:I01` (main; demo XAU/USD (Gold)（E001—E005）; support `configured_price_symbol`): E004 source quote: “when it comes to the commitment of Traders……check the data specifically for gold what we can see is that with the last report we had a huge increase of the net positioning from an Institutional perspective we went from having +98k net positions all the way up to having +140k net positions with 15,000 longs added with the last report and 26.6k shorts getting closed on the institutional side of the market bringing the shorts down to 90k and the longs up to 230k”
- `ES6H5gn5Zqk:I01` (main; demo CAD/CHF（E001—E005）; support `unsupported_price_symbol`): E004 source quote: “commitment of traders……for the cad……went from having 3.5k to now having 26.8k net positions with 4.9k longs added with the last report and almost 700 shorts getting closed so the cad has been getting quite strong……on the chf……still in the negative territory with minus 5k net positions……no longs are getting added to the last report actually longs are getting closed”
- `cV7jNJ9pOAw:I01` (main; demo EUR/USD（E001—E003）; support `configured_price_symbol`): E003 source quote: “if we check the [COT] data……on the euro/usd……currently we are sitting with 118k net positions so way more longs than shorts however we have [190k longs] which is the highest level that we had in quite some time and we can expect some profit taking from all these [longs] okay very very important so that is why we always must be reactive in the market and not predictive……just because we want to see the market move to the upside we can't just take the long we have to wait for proper confirmations on the four hours”
- `i0obul0-TtM:I01` (main; demo XAU/USD（Gold 黄金，见 E001—E005）; support `configured_price_symbol`): E003 source quote: “from a COT perspective……lately with the last reports net positions have been increasing we went from having 168.3k net positions up to having 193k net positions and we can clearly see how we now have 1.3k long positions added with the last report and 6.4k shorts getting closed and already with the previous three reports we can see thousands of shorts getting closed and thousands of longs getting opened”

## Per-key inventory

| Key | Type | Exact demo asset(s) | Price support classification | COT market hints |
|---|---|---|---|---|
| `-EmyT5j6rbg:I01` | main | NZDCAD | `unsupported_price_symbol` | CAD, NZD |
| `08aFw0G70N8:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `09mJc3VJeEg:I01` | main | NZDCHF | `unsupported_price_symbol` | CHF, NZD |
| `0RymrEfOpk4:I01` | main | EURGBP | `unsupported_price_symbol` | EUR, GBP |
| `0RymrEfOpk4:I02` | variant | EURGBP | `unsupported_price_symbol` | EUR, GBP |
| `0VRXZcfnn9o:I01` | main | GBPCHF | `unsupported_price_symbol` | CHF, GBP |
| `1nkGovjmtZw:I01` | main | EURAUD | `unsupported_price_symbol` | AUD, EUR, GOLD |
| `1q2OhsZVCBU:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `2-C4q4z0-u0:I01` | main | AUDUSD | `unsupported_price_symbol` | AUD |
| `2OCDDA3WFS0:I01` | main | GBPAUD | `unsupported_price_symbol` | AUD, GBP |
| `2P3Q03iE7xM:I01` | main | NZDJPY | `unsupported_price_symbol` | JPY, NZD |
| `2Zwu8S-Iy60:I01` | main | CHFJPY | `unsupported_price_symbol` | CHF, JPY |
| `3Q78D4qexCA:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `3TOFss0zypw:I01` | main | GBPUSD | `unsupported_price_symbol` | GBP |
| `3Wh63ytxRYI:I01` | main | EURCAD | `unsupported_price_symbol` | GOLD |
| `3Wh63ytxRYI:I02` | main | EURCAD | `unsupported_price_symbol` | EUR, GOLD |
| `3vgJzqvk7XQ:I01` | main | CHFJPY | `unsupported_price_symbol` | CHF, JPY |
| `4MQXG_muX0I:I01` | main | USDJPY | `unsupported_price_symbol` | GOLD, JPY |
| `4_zVygQfzj4:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `4aFSbKqCcoY:I01` | main | GBPCHF | `unsupported_price_symbol` | CHF, GBP |
| `51DO6wKV7fQ:I01` | main | EURGBP | `unsupported_price_symbol` | EUR, GBP |
| `546IB6Yoqxo:I01` | main | EURCAD | `unsupported_price_symbol` | CAD, EUR |
| `5MIgX5P5tU4:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `6-XL-TbC15w:I01` | main | CADJPY | `unsupported_price_symbol` | CAD, JPY |
| `6hC-sUx_2fk:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `7kpy7Rh3bOI:I01` | main | NZDJPY | `unsupported_price_symbol` | JPY, NZD |
| `7s-xAuc0wac:I01` | main | GBPJPY | `unsupported_price_symbol` | GBP, JPY |
| `8_8wWPAA3Bo:I01` | main | USDCHF | `unsupported_price_symbol` | CHF |
| `8i79bRQEEfc:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `8wfoKR-6fw0:I01` | main | EURUSD | `configured_price_symbol` | none |
| `8wfoKR-6fw0:I02` | main | EURUSD | `configured_price_symbol` | none |
| `8y8jHXKVXPg:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `8y8jHXKVXPg:I02` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `92v8xI9Fuu8:I01` | main | GBPJPY | `unsupported_price_symbol` | GBP, JPY |
| `9ax10lXqcHk:I01` | main | EURCAD | `unsupported_price_symbol` | CAD, EUR, GOLD |
| `9m-y9_vZT1A:I01` | main | GBPUSD | `unsupported_price_symbol` | GBP |
| `9m-y9_vZT1A:I02` | variant | GBPUSD | `unsupported_price_symbol` | GBP |
| `9stiYwpVJts:I01` | main | EURJPY | `unsupported_price_symbol` | EUR, GOLD, JPY |
| `AIZUz7QoSsk:I01` | main | EURCAD | `unsupported_price_symbol` | CAD, EUR, GOLD |
| `BV6NgbicamE:I01` | main | GBPUSD | `unsupported_price_symbol` | GBP |
| `C4vQJjqm54w:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `CCAVV7eoSEI:I01` | main | GBPJPY | `unsupported_price_symbol` | GBP, GOLD, JPY |
| `CEm3c28MGFg:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `CGisWRRbfzQ:I01` | main | EURCAD | `unsupported_price_symbol` | CAD, EUR |
| `CRFgXh-g_2U:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `D5ETrJbAhXA:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `D7vM8WHA1So:I01` | main | USDCHF | `unsupported_price_symbol` | CHF |
| `D_Q-7_6oQ3g:I01` | main | EURNZD | `unsupported_price_symbol` | EUR, NZD |
| `Dy1hk_NXwfs:I01` | main | EURUSD | `configured_price_symbol` | EUR, GOLD |
| `ES6H5gn5Zqk:I01` | main | CADCHF | `unsupported_price_symbol` | CAD, CHF, GOLD |
| `ES6H5gn5Zqk:I02` | variant | CADCHF | `unsupported_price_symbol` | CAD, CHF, GOLD |
| `FRs5ePOdeZ8:I01` | main | USDCHF | `unsupported_price_symbol` | CHF |
| `G8JMeGfqlno:I01` | main | AUDCHF | `unsupported_price_symbol` | none |
| `GManxW_8rA0:I01` | main | USDCHF | `unsupported_price_symbol` | CHF |
| `Gl1g1iYlVKQ:I01` | main | GBPUSD | `unsupported_price_symbol` | GBP |
| `H4pl_u5zD24:I01` | main | EURUSD | `configured_price_symbol` | EUR, GBP, GOLD |
| `HNoE6yywi50:I01` | main | EURUSD | `configured_price_symbol` | EUR, GOLD |
| `HVNaAb7cbEQ:I01` | main | EURJPY | `unsupported_price_symbol` | EUR, JPY |
| `HZkCVnHaIL0:I01` | main | GBPAUD | `unsupported_price_symbol` | AUD, GBP |
| `Ht74f_6AzQc:I01` | main | EURNZD | `unsupported_price_symbol` | EUR, GOLD, NZD |
| `II-QTxRLTps:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `Ig215mikdu0:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `Ii-PfiSYh3o:I01` | main | USDCHF | `unsupported_price_symbol` | CHF, GOLD |
| `JHYuuePxZ0c:I01` | main | AUDUSD | `unsupported_price_symbol` | AUD |
| `JIOojHmokVo:I01` | main | GBPAUD | `unsupported_price_symbol` | AUD, GBP |
| `JIOojHmokVo:I02` | main | EURNZD | `unsupported_price_symbol` | EUR, NZD |
| `JLkD--GttdE:I01` | main | GBPJPY | `unsupported_price_symbol` | GBP, JPY |
| `KBcirGaLsyg:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `KXfnN0LHx1I:I01` | main | GBPUSD | `unsupported_price_symbol` | none |
| `KXfnN0LHx1I:I02` | variant | GBPUSD | `unsupported_price_symbol` | none |
| `KuipkIf-8DM:I01` | main | NZDUSD | `unsupported_price_symbol` | NZD |
| `LDCi9Mr34U4:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `Lg6r-6IY0L0:I01` | main | USDCHF | `unsupported_price_symbol` | CHF |
| `MH6XTqElh0M:I01` | main | CHFJPY | `unsupported_price_symbol` | CHF, JPY |
| `McqTlaVGOL4:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `MfKxfD4hIW4:I01` | main | CHFJPY | `unsupported_price_symbol` | CHF, JPY |
| `Mh-Carmaa1Q:I01` | main | CHFJPY | `unsupported_price_symbol` | CHF, JPY |
| `OQATCEYG1gA:I01` | main | GBPJPY | `unsupported_price_symbol` | GBP, JPY |
| `OQzzinOtoxY:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `OlABykyTGhQ:I01` | main | AUDNZD | `unsupported_price_symbol` | AUD, NZD |
| `PQe26_IbYjo:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `Pom_8BiQU1g:I01` | main | CHFJPY | `unsupported_price_symbol` | CHF, JPY |
| `PoqJHmdkoK0:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `QzqP3DgMhgU:I01` | main | USDCHF | `unsupported_price_symbol` | CAD, CHF, GBP |
| `R1-vEPq42O8:I01` | main | CADJPY | `unsupported_price_symbol` | CAD, JPY |
| `R8hzioLvs3s:I01` | main | EURJPY | `unsupported_price_symbol` | EUR, JPY |
| `R8hzioLvs3s:I02` | variant | EURJPY | `unsupported_price_symbol` | EUR, JPY |
| `RH8nlMYqtEo:I01` | main | GBPNZD | `unsupported_price_symbol` | GBP, NZD |
| `RTGgZwwhx9I:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `Rfudiq_mzOw:I01` | main | AUDCAD | `unsupported_price_symbol` | AUD, CAD |
| `Rz3-M53FYCM:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `Rz3-M53FYCM:I02` | main | CADCHF, USDCAD | `multi_instrument_scope` | CAD, CHF, GOLD |
| `S0p9d3K468M:I01` | main | AUDUSD | `unsupported_price_symbol` | AUD |
| `TNaYVvI3zJo:I01` | main | AUDUSD | `unsupported_price_symbol` | AUD |
| `Tgq7bh2tQnw:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `UBETt3Bc8S4:I01` | main | AUDCAD | `unsupported_price_symbol` | AUD, CAD |
| `Ub6pX4DF1qw:I01` | main | AUDCAD | `unsupported_price_symbol` | AUD, CAD |
| `Uee_fswCHqs:I01` | main | EURCAD | `unsupported_price_symbol` | CAD, EUR |
| `UxRkxjd7X-0:I01` | main | NZDUSD | `unsupported_price_symbol` | NZD |
| `VMEyKWv8BDo:I01` | main | AUDUSD | `unsupported_price_symbol` | AUD |
| `VjG0bAmxc-4:I01` | main | GBPUSD | `unsupported_price_symbol` | GBP |
| `Vsss8GRuxJU:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `W5ko_zcvYJg:I01` | main | EURJPY | `unsupported_price_symbol` | EUR, JPY |
| `WoJ37UiWDRE:I01` | main | USDCAD | `unsupported_price_symbol` | CAD, CHF, JPY |
| `XX29-ObzZtI:I01` | main | GBPCAD | `unsupported_price_symbol` | CAD, GBP |
| `Xsh-asU6y0E:I01` | main | GBPCHF | `unsupported_price_symbol` | CHF, GBP |
| `Xt3I9WVFCaQ:I01` | main | EURGBP | `unsupported_price_symbol` | EUR, GBP |
| `Xt3I9WVFCaQ:I02` | variant | EURGBP | `unsupported_price_symbol` | EUR, GBP |
| `Xz8Wh0nnLsU:I01` | main | USDJPY | `unsupported_price_symbol` | GOLD, JPY |
| `YPXbibpeUsk:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `YuRWewO-c_o:I02` | variant | XAGUSD, XAUUSD, US Oil, S&P 500, US30 | `multi_instrument_scope` | CAD, GOLD, JPY |
| `Z_YwyAUtYQk:I01` | main | AUDJPY | `unsupported_price_symbol` | AUD, JPY |
| `ZjxSZHCGkaM:I01` | main | EURCHF | `unsupported_price_symbol` | CHF, EUR |
| `ZzGWYZIgDmI:I01` | main | EURNZD | `unsupported_price_symbol` | EUR, NZD |
| `aCIuXJxE_XM:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `aHVlLAZi6_Q:I01` | main | EURGBP | `unsupported_price_symbol` | EUR, GBP |
| `apRZPnktD-E:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `aqgegmtpWDE:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `auf1sEcutHg:I01` | main | CHFJPY | `unsupported_price_symbol` | CHF, JPY |
| `b4XtsGxQCJg:I01` | main | EURJPY | `unsupported_price_symbol` | EUR, JPY |
| `bCtXonliiaI:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `bZl1S3Lu8qc:I01` | main | NZDJPY | `unsupported_price_symbol` | JPY, NZD |
| `bsHeXq0Lm88:I01` | main | GBPCHF | `unsupported_price_symbol` | CHF, GBP, GOLD |
| `cR-2EMNtJPw:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `cV7jNJ9pOAw:I01` | main | EURUSD | `configured_price_symbol` | EUR, GOLD |
| `ds4mihQ2AGM:I01` | main | EURCHF | `unsupported_price_symbol` | CHF, EUR, GOLD |
| `eaG69IIQ5rU:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `fVhB5itb3N8:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `fvaLx_OSGJM:I01` | main | USDCHF | `unsupported_price_symbol` | CHF |
| `gEjV76RQAZI:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `hHDOFJgdexE:I01` | main | GBPUSD | `unsupported_price_symbol` | GBP, GOLD |
| `hJY5rU1otSI:I01` | main | EURUSD | `configured_price_symbol` | none |
| `i0obul0-TtM:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `iOKisx9xf0c:I01` | main | GBPCAD | `unsupported_price_symbol` | CAD, GBP |
| `iUI8WaMdFEw:I01` | main | CADJPY | `unsupported_price_symbol` | CAD, JPY |
| `iaJPcxRQoiI:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `iieiBm4PyyU:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `jINlXagXlOk:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `jNwl1bhSqO8:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `k8RDNt8NoTI:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `kA-9j1Dd6r8:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `klxX91-zBvM:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `kuHkTK7hqS8:I01` | main | EURJPY | `unsupported_price_symbol` | EUR, JPY |
| `kw72HM406As:I01` | main | USDCAD | `unsupported_price_symbol` | CAD, GOLD |
| `m3k2qMdPkp4:I01` | main | AUDCAD | `unsupported_price_symbol` | AUD, CAD |
| `mGlM1dHxDns:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `nQjPX0-mM0Y:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `nWaST6z2h3w:I01` | main | EURAUD | `unsupported_price_symbol` | AUD, EUR |
| `ndcFi9OLcbU:I01` | main | NZDUSD | `unsupported_price_symbol` | NZD |
| `nucSVEeB4AA:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `oB2q4mSp26I:I01` | main | CADCHF | `unsupported_price_symbol` | CAD, CHF |
| `oh2Co4rymPE:I01` | main | EURUSD | `configured_price_symbol` | GOLD |
| `oh2Co4rymPE:I02` | variant | EURUSD | `configured_price_symbol` | GOLD |
| `os0luw3kOJU:I01` | main | GBPJPY | `unsupported_price_symbol` | GBP, JPY |
| `p8hSY5oIIPE:I01` | main | AUDCHF | `unsupported_price_symbol` | AUD, CHF |
| `pz6dmApFiAc:I01` | main | EURNZD | `unsupported_price_symbol` | EUR, NZD |
| `qJfUS5zvtzY:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `r0-lcrT_Exw:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `r8geOlqHzN4:I01` | main | EURAUD | `unsupported_price_symbol` | AUD, EUR |
| `rPxGwPZAMn0:I01` | main | EURGBP | `unsupported_price_symbol` | EUR, GBP |
| `rkJ91498RfM:I01` | main | USDCHF | `unsupported_price_symbol` | CHF, GOLD |
| `rkJ91498RfM:I02` | variant | USDCHF | `unsupported_price_symbol` | CHF, GOLD |
| `rm4onboZgVE:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `roEPMK1kbzU:I01` | main | XAGUSD | `unsupported_price_symbol` | EUR, GOLD |
| `s2vV0CZE7oc:I01` | main | EURAUD | `unsupported_price_symbol` | AUD, EUR |
| `s8mjN2QKu9s:I01` | main | AUDCHF | `unsupported_price_symbol` | AUD, CHF |
| `sQlk0wTiuW4:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `sQlk0wTiuW4:I02` | variant | XAUUSD | `configured_price_symbol` | GOLD |
| `tJt_Lb-N-sA:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `tJt_Lb-N-sA:I02` | main | GBPUSD | `unsupported_price_symbol` | GBP |
| `tUZWV82LQ_s:I01` | main | EURUSD | `configured_price_symbol` | EUR |
| `ujwEQ_yNJYY:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `vPBoCCMP3b4:I01` | main | GBPJPY | `unsupported_price_symbol` | GBP, JPY, NZD |
| `vUKximNKyO8:I01` | main | AUDUSD | `unsupported_price_symbol` | AUD |
| `w098MFtI0pk:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `w3XdnIklhM4:I01` | main | NZDJPY | `unsupported_price_symbol` | GOLD, JPY, NZD |
| `xSTDRrkuP1Y:I01` | main | EURUSD | `configured_price_symbol` | none |
| `xrrx1D81TJo:I01` | main | USDJPY | `unsupported_price_symbol` | JPY |
| `xytBZD5NhQI:I01` | main | USDCAD | `unsupported_price_symbol` | CAD |
| `y1C7hIJ_8JQ:I01` | main | EURNZD | `unsupported_price_symbol` | EUR, NZD |
| `yTXDg5c1R6A:I01` | main | NZDCAD | `unsupported_price_symbol` | CAD, CHF, EUR, GBP, JPY, NZD |
| `yqavZ51T3WQ:I01` | main | USDCHF | `unsupported_price_symbol` | CHF |
| `z6JhopCTST4:I01` | main | XAUUSD | `configured_price_symbol` | GOLD |
| `z6JhopCTST4:I02` | main | EURCHF | `unsupported_price_symbol` | CHF, EUR |
| `z6JhopCTST4:I03` | main | NZDJPY | `unsupported_price_symbol` | JPY, NZD |
| `z6JhopCTST4:I04` | main | GBPUSD | `unsupported_price_symbol` | GBP |
| `zUZlXIw4KiQ:I01` | main | AUDUSD | `unsupported_price_symbol` | AUD |

## Limits

This classification describes whether the explicitly demonstrated trade instrument is present in the current product symbol configuration. It does not prove strategy data quality, COT contract/category/series eligibility, or price-history coverage. Main/variant status is preserved. This report does not promote any key.
