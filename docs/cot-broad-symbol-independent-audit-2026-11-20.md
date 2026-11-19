# COT broad-scope / target-leg independent audit (2026-11-20)

Read-only cross-check against the formal native inbox index and original packet SHA receipts. This report does not approve eligibility.

- Keys: 187 (native index raw SHA `fcd1e953d51b0e452c4f40f2a4427e566fb9b49d632a3020816a0134b080e8a1`).
- Native symbols: {'EURUSD': 161, 'XAUUSD': 26}.
- Explicit source demo COT legs: {'single_explicit_COT_market': 97, 'two_explicit_COT_markets': 80, 'multiple_explicit_COT_markets_review_needed': 0, 'no_explicit_mapped_COT_market': 10}.
- COT provider target coverage: EURUSD→EUR only; XAUUSD→GOLD only. USD and Silver are unavailable.
- Mapping outcomes are detailed per key in the JSON; broad-scope text is not a signed per-key market substitution.

## Per-key source-to-target mapping

| Key | Index symbol | Source demo | Scope | Source COT legs | EURUSD outcome | XAUUSD outcome | Fingerprint |
|---|---|---|---|---|---|---|---|
| -EmyT5j6rbg:I01 | EURUSD | NZD/CAD（E001—E005） | FX | CAD,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `267621004e93…` |
| 08aFw0G70N8:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `fc864250d550…` |
| 09mJc3VJeEg:I01 | EURUSD | NZD/CHF（E001—E005） | FX | CHF,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `301eb6d882cd…` |
| 0RymrEfOpk4:I01 | EURUSD | EUR/GBP（实盘持仓中的1:3空单复盘与二次入场规划，见 E001—E005） | FX | EUR,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `41d6414a210b…` |
| 0RymrEfOpk4:I02 | EURUSD | EUR/GBP（E004、E005） | FX | EUR,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `e25d989e53a3…` |
| 0VRXZcfnn9o:I01 | EURUSD | GBP/CHF（E001—E005） | FX | CHF,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `08dcb5033b6a…` |
| 1nkGovjmtZw:I01 | EURUSD | EUR/AUD（E001—E005） | FX | AUD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `dc9622314de4…` |
| 1q2OhsZVCBU:I01 | XAUUSD | XAU/USD (Gold)（E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `e8f0f6dd0543…` |
| 2-C4q4z0-u0:I01 | EURUSD | AUD/USD（E001—E005） | FX | AUD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `2feef2d2145f…` |
| 2OCDDA3WFS0:I01 | EURUSD | GBP/AUD（E001—E005） | FX | AUD,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `e3d726db637d…` |
| 2P3Q03iE7xM:I01 | EURUSD | NZD/JPY（OANDA 图表与 COT 面板完整演示，见 E001—E005） | FX | JPY,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `5cae34e3fa4b…` |
| 2Zwu8S-Iy60:I01 | EURUSD | CHF/JPY（E001—E005） | FX | CHF,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `fcd9fbf28550…` |
| 3Q78D4qexCA:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `8e14c9731942…` |
| 3TOFss0zypw:I01 | EURUSD | GBP/USD（E001—E005） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `f094030d7fe0…` |
| 3Wh63ytxRYI:I01 | XAUUSD | EUR/CAD（E001—E005） | FX+Gold | EUR (single_explicit_COT_market) | broad_scope_single_EUR_leg_transfer_supported_manual_rule_check | blocked_unrelated_demo_leg_substitution | `22fd1e588127…` |
| 3Wh63ytxRYI:I02 | EURUSD | EUR/CAD（E004、E005） | FX+Gold | EUR (single_explicit_COT_market) | broad_scope_single_EUR_leg_transfer_supported_manual_rule_check | blocked_unrelated_demo_leg_substitution | `81fcaf2262d2…` |
| 3vgJzqvk7XQ:I01 | EURUSD | CHF/JPY（E001—E005） | FX | CHF,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `d8713a4e8c5c…` |
| 4MQXG_muX0I:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `c50b43c22a90…` |
| 4_zVygQfzj4:I01 | EURUSD | EUR/USD（连续两笔回踩日线10—20 EMA夹层后在1小时图突破前高、双双命中1:3止盈的回放案例，见 E003—E007） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `a9cff3372cd8…` |
| 4aFSbKqCcoY:I01 | EURUSD | GBP/CHF（E001—E005） | FX | CHF,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `9d3381daac6a…` |
| 51DO6wKV7fQ:I01 | EURUSD | EUR/GBP（E001—E005） | FX | EUR,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `34cabdb8ba50…` |
| 546IB6Yoqxo:I01 | EURUSD | EUR/CAD（E001—E005） | FX | CAD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `7d1a3d663052…` |
| 5MIgX5P5tU4:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `2ad1ac992871…` |
| 6-XL-TbC15w:I01 | EURUSD | CAD/JPY（E001—E005） | FX | CAD,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `683172b1b3e4…` |
| 6hC-sUx_2fk:I01 | XAUUSD | XAU/USD (Gold)（E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `0b2a451578f6…` |
| 7kpy7Rh3bOI:I01 | EURUSD | NZD/JPY（E001—E005） | FX | JPY,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `35c53e73957a…` |
| 7s-xAuc0wac:I01 | EURUSD | GBP/JPY（E001—E005） | FX | GBP,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `7a0ca17d65a0…` |
| 8_8wWPAA3Bo:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `d51282370f61…` |
| 8i79bRQEEfc:I01 | XAUUSD | XAU/USD (Gold)（E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `39be7a8b3519…` |
| 8wfoKR-6fw0:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `731bda569537…` |
| 8wfoKR-6fw0:I02 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `b09600750f7e…` |
| 8y8jHXKVXPg:I01 | XAUUSD | Gold / XAUUSD（E001—E005） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `bef14b93aa8f…` |
| 8y8jHXKVXPg:I02 | XAUUSD | Gold / XAUUSD（E001—E005） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `52e5cb91a5d1…` |
| 92v8xI9Fuu8:I01 | EURUSD | GBP/JPY（E001—E005） | FX | GBP,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `5d9c3963a971…` |
| 9ax10lXqcHk:I01 | EURUSD | EUR/CAD（E001—E005） | FX | CAD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `fedc022a5d7e…` |
| 9m-y9_vZT1A:I01 | EURUSD | GBP/USD（E001—E005） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `589340656f72…` |
| 9m-y9_vZT1A:I02 | EURUSD | GBP/USD（作者刚刚验证兑现的前一笔空单，见 E001、E003） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `94535a7a5a37…` |
| 9stiYwpVJts:I01 | EURUSD | EUR/JPY（E001—E005） | FX | EUR,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `120e12247891…` |
| AIZUz7QoSsk:I01 | EURUSD | EUR/CAD（E001—E005） | FX | CAD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `bbf735fd1821…` |
| BV6NgbicamE:I01 | EURUSD | GBP/USD（E001—E005） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `c35fd03be9f6…` |
| C4vQJjqm54w:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `2811bde0e4d8…` |
| CCAVV7eoSEI:I01 | EURUSD | GBP/JPY（E001—E006） | FX | GBP,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `b4f294efcd65…` |
| CEm3c28MGFg:I01 | XAUUSD | XAU/USD (Gold)（E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `152cd19fb243…` |
| CGisWRRbfzQ:I01 | EURUSD | EUR/CAD（E001—E005） | FX | CAD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `828e8ea628e2…` |
| CRFgXh-g_2U:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `fbeb7b2b1884…` |
| D5ETrJbAhXA:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `5bb044987474…` |
| D7vM8WHA1So:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `79337072252c…` |
| D_Q-7_6oQ3g:I01 | EURUSD | EUR/NZD（含刚刚止盈的1:3多单复盘与反手做空规划，见 E001—E005） | FX | EUR,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `6de368824387…` |
| Dy1hk_NXwfs:I01 | XAUUSD | EUR/USD（E001—E005） | FX+Gold | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | blocked_unrelated_demo_leg_substitution | `2676b9bc8ce3…` |
| ES6H5gn5Zqk:I01 | EURUSD | CAD/CHF（E001—E005） | FX | CAD,CHF (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `230769e766f8…` |
| ES6H5gn5Zqk:I02 | EURUSD | CAD/CHF（周线图M形态回抽颈线后顺势跌破前低回顾，见 E002） | FX | CAD,CHF (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `7784a82ff4c4…` |
| FRs5ePOdeZ8:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `0b8e732a73d1…` |
| G8JMeGfqlno:I01 | EURUSD | AUD/CHF（E001—E005） | FX | AUD,CHF (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `a3cac97bcd0d…` |
| GManxW_8rA0:I01 | EURUSD | USD/CHF（E001—E004） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `e9b82706d1a8…` |
| Gl1g1iYlVKQ:I01 | EURUSD | GBP/USD（E001—E005） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `21e72fb7637a…` |
| H4pl_u5zD24:I01 | EURUSD | EUR/USD（E001—E006） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `cf9b2c741e80…` |
| HNoE6yywi50:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `e98c469b4c3a…` |
| HVNaAb7cbEQ:I01 | EURUSD | EUR/JPY（E001—E005） | FX | EUR,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `5fe054a8b8f9…` |
| HZkCVnHaIL0:I01 | EURUSD | GBP/AUD（E001—E005） | FX | AUD,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `ba5a96e43b72…` |
| Ht74f_6AzQc:I01 | EURUSD | EUR/NZD（E001—E005） | FX | EUR,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `672f42cb0361…` |
| II-QTxRLTps:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `84a34039be7e…` |
| Ig215mikdu0:I01 | XAUUSD | Gold / XAUUSD（E001—E005） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `dc3c15811e93…` |
| Ii-PfiSYh3o:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `dc729cbe4693…` |
| JHYuuePxZ0c:I01 | EURUSD | AUD/USD（E001—E005） | FX | AUD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `1b2c6d493517…` |
| JIOojHmokVo:I01 | EURUSD | GBP/AUD（E001、E002） | FX | AUD,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `c418bbd9bb5f…` |
| JIOojHmokVo:I02 | EURUSD | EUR/NZD（E003—E005） | FX | EUR,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `0f143e1126c4…` |
| JLkD--GttdE:I01 | EURUSD | GBP/JPY（E001—E005） | FX | GBP,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `3d44bbbd3b4c…` |
| KBcirGaLsyg:I01 | XAUUSD | XAU/USD (Gold)（E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `c6386a8154ea…` |
| KXfnN0LHx1I:I01 | EURUSD | GBP/USD（E001—E005） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `0238530c786c…` |
| KXfnN0LHx1I:I02 | EURUSD | GBP/USD（E001、E003） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `bb7104b9d07e…` |
| KuipkIf-8DM:I01 | EURUSD | NZD/USD（E001—E005） | FX | NZD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `0a9365962dea…` |
| LDCi9Mr34U4:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `b0c23907f023…` |
| Lg6r-6IY0L0:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `0bdde664d8c0…` |
| MH6XTqElh0M:I01 | EURUSD | CHF/JPY（E001—E005） | FX | CHF,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `04a220c66f87…` |
| McqTlaVGOL4:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `432d650317e9…` |
| MfKxfD4hIW4:I01 | EURUSD | CHF/JPY（E001—E006） | FX | CHF,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `21921884fc06…` |
| Mh-Carmaa1Q:I01 | EURUSD | CHF/JPY（E001—E005） | FX | CHF,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `f2923a549859…` |
| OQATCEYG1gA:I01 | EURUSD | GBP/JPY（E001—E005） | FX | GBP,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `173a5bff0e51…` |
| OQzzinOtoxY:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `d087f1bbcb86…` |
| OlABykyTGhQ:I01 | EURUSD | AUD/NZD（E001—E005） | FX | AUD,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `f5af76a14d52…` |
| PQe26_IbYjo:I01 | XAUUSD | Gold / XAUUSD（E001—E005） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `5ddc8b042416…` |
| Pom_8BiQU1g:I01 | EURUSD | CHF/JPY（E001—E005） | FX | CHF,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `1e3f8de89395…` |
| PoqJHmdkoK0:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `d6acdd1368d4…` |
| QzqP3DgMhgU:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `419db85c6072…` |
| R1-vEPq42O8:I01 | EURUSD | CAD/JPY（E001—E005） | FX | CAD,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `75b550319356…` |
| R8hzioLvs3s:I01 | EURUSD | EUR/JPY（E001—E005） | FX | EUR,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `64d43cc43b09…` |
| R8hzioLvs3s:I02 | EURUSD | EUR/JPY（E003、E004） | FX | EUR,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `84ee438acd70…` |
| RH8nlMYqtEo:I01 | EURUSD | GBP/NZD（E001—E005） | FX | GBP,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `c7512ecc449f…` |
| RTGgZwwhx9I:I01 | EURUSD | USD/JPY（E001—E006） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `0d4e1446f006…` |
| Rfudiq_mzOw:I01 | EURUSD | AUD/CAD（E001—E005） | FX | AUD,CAD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `4bdcbd9e7cdf…` |
| Rz3-M53FYCM:I01 | XAUUSD | Gold / XAUUSD（E001—E003） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `12c43fa121e3…` |
| Rz3-M53FYCM:I02 | EURUSD | CAD/CHF（并联动对比 USD/CAD，见 E004、E005） | FX | CAD,CHF (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `efd4eb559ce2…` |
| S0p9d3K468M:I01 | EURUSD | AUD/USD（E001—E005） | FX | AUD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `b60d625131eb…` |
| TNaYVvI3zJo:I01 | EURUSD | AUD/USD（E001—E005） | FX | AUD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `067225955d48…` |
| Tgq7bh2tQnw:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `a6e435eaeed9…` |
| UBETt3Bc8S4:I01 | EURUSD | AUD/CAD（E001—E005） | FX | AUD,CAD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `41e074093a31…` |
| Ub6pX4DF1qw:I01 | EURUSD | AUD/CAD（E001—E005） | FX | AUD,CAD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `cebf366c7cde…` |
| Uee_fswCHqs:I01 | EURUSD | EUR/CAD（E001—E005） | FX | CAD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `8460dd5811eb…` |
| UxRkxjd7X-0:I01 | EURUSD | NZD/USD（E001—E005） | FX | NZD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `563b34acccaa…` |
| VMEyKWv8BDo:I01 | EURUSD | AUD/USD（E001—E005） | FX | AUD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `9ff85c61f8cc…` |
| VjG0bAmxc-4:I01 | EURUSD | GBP/USD（E001—E006） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `df0ef309deb6…` |
| Vsss8GRuxJU:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `d2509d0ce89e…` |
| W5ko_zcvYJg:I01 | EURUSD | EUR/JPY（E001—E005） | FX | EUR,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `0430434975b8…` |
| WoJ37UiWDRE:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `f53777e037a7…` |
| XX29-ObzZtI:I01 | EURUSD | GBP/CAD（E001—E005） | FX | CAD,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `11f438c68693…` |
| Xsh-asU6y0E:I01 | EURUSD | GBP/CHF（E001—E005） | FX | CHF,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `8ecfdda2d8e6…` |
| Xt3I9WVFCaQ:I01 | EURUSD | EUR/GBP（E001—E005） | FX | EUR,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `842d1231749f…` |
| Xt3I9WVFCaQ:I02 | EURUSD | EUR/GBP（E001—E005） | FX | EUR,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `2b9ee0f04b15…` |
| Xz8Wh0nnLsU:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `4d3d77774343…` |
| YPXbibpeUsk:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `18bc969b9da9…` |
| YuRWewO-c_o:I02 | XAUUSD | USD、EUR、JPY、AUD、NZD、CAD、ZAR、XAU/USD（Gold）、XAG/USD（Silver）、US Oil、S&P 500、US30（E0 | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `13b3059f7f08…` |
| Z_YwyAUtYQk:I01 | EURUSD | AUD/JPY（E001—E006） | FX | AUD,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `5d95807fa04f…` |
| ZjxSZHCGkaM:I01 | EURUSD | EUR/CHF（E001—E005） | FX | CHF,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `68f9e158843b…` |
| ZzGWYZIgDmI:I01 | EURUSD | EUR/NZD（E001—E005） | FX | EUR,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `27ee6a64e94b…` |
| aCIuXJxE_XM:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `7e7187b4d497…` |
| aHVlLAZi6_Q:I01 | EURUSD | EUR/GBP（E001—E005） | FX | EUR,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `b1471adfab89…` |
| apRZPnktD-E:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `f35252d3de51…` |
| aqgegmtpWDE:I01 | XAUUSD | XAU/USD (Gold)（E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `a7212d7ed490…` |
| auf1sEcutHg:I01 | EURUSD | CHF/JPY（E001—E005） | FX | CHF,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `90b57b53ae90…` |
| b4XtsGxQCJg:I01 | EURUSD | EUR/JPY（E001—E005） | FX | EUR,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `2baf4103ed34…` |
| bCtXonliiaI:I01 | XAUUSD | XAU/USD (Gold)（E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `99fa9ff5b8db…` |
| bZl1S3Lu8qc:I01 | EURUSD | NZD/JPY（E001—E005） | FX | JPY,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `d3db4dd05b27…` |
| bsHeXq0Lm88:I01 | EURUSD | GBP/CHF（E001—E005） | FX | CHF,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `bb3041361463…` |
| cR-2EMNtJPw:I01 | EURUSD | EUR/USD（E004—E006） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `443e6438e168…` |
| cV7jNJ9pOAw:I01 | EURUSD | EUR/USD（E001—E003） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `b9f211adc695…` |
| ds4mihQ2AGM:I01 | EURUSD | EUR/CHF（E001—E005） | FX | CHF,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `6f0ae2a4b4ad…` |
| eaG69IIQ5rU:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `576fae44a546…` |
| fVhB5itb3N8:I01 | XAUUSD | XAU/USD（Gold 黄金，见 E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `a169b498749e…` |
| fvaLx_OSGJM:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `c28943c9620f…` |
| gEjV76RQAZI:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `6f7dc673a2af…` |
| hHDOFJgdexE:I01 | EURUSD | GBP/USD（E001—E005） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `7f738f2226ef…` |
| hJY5rU1otSI:I01 | EURUSD | EUR/USD（E001—E006） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `4ce9996f3a00…` |
| i0obul0-TtM:I01 | XAUUSD | XAU/USD（Gold 黄金，见 E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `ab71d47adc78…` |
| iOKisx9xf0c:I01 | EURUSD | GBP/CAD（E001—E005） | FX | CAD,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `75a0687b6285…` |
| iUI8WaMdFEw:I01 | EURUSD | CAD/JPY（E001—E005） | FX | CAD,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `7ffcc572c1e2…` |
| iaJPcxRQoiI:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `ffe86f411a36…` |
| iieiBm4PyyU:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `93dd85055989…` |
| jINlXagXlOk:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `e948064653cf…` |
| jNwl1bhSqO8:I01 | XAUUSD | XAU/USD（Gold 黄金，见 E001—E006） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `5ebc68425296…` |
| k8RDNt8NoTI:I01 | XAUUSD | XAU/USD (Gold)（E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `867afd06fddc…` |
| kA-9j1Dd6r8:I01 | XAUUSD | Gold / XAUUSD（连续演示2个多头实例与1个空头实例，见 E001—E005） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `30590865170d…` |
| klxX91-zBvM:I01 | XAUUSD | XAU/USD（Gold 黄金，见 E001—E006） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `10e1f68ae397…` |
| kuHkTK7hqS8:I01 | EURUSD | EUR/JPY（E001—E005） | FX | EUR,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `de68d99ab62b…` |
| kw72HM406As:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `f8c1d5b95912…` |
| m3k2qMdPkp4:I01 | EURUSD | AUD/CAD（E001—E005） | FX | AUD,CAD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `77b235661018…` |
| mGlM1dHxDns:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `c6c76ca82073…` |
| nQjPX0-mM0Y:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `48d19a0bec56…` |
| nWaST6z2h3w:I01 | EURUSD | EUR/AUD（E001—E005） | FX | AUD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `40b099c2ea09…` |
| ndcFi9OLcbU:I01 | EURUSD | NZD/USD（E001—E005） | FX | NZD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `3ae79959dec8…` |
| nucSVEeB4AA:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `fb5fd593e133…` |
| oB2q4mSp26I:I01 | EURUSD | CAD/CHF（E001—E005） | FX | CAD,CHF (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `e717f647598f…` |
| oh2Co4rymPE:I01 | EURUSD | EUR/USD（E001—E006） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `e3d77be53816…` |
| oh2Co4rymPE:I02 | EURUSD | EUR/USD（E004、E006） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `cd41a02b1884…` |
| os0luw3kOJU:I01 | EURUSD | GBP/JPY（E001—E005） | FX | GBP,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `ccfa05132517…` |
| p8hSY5oIIPE:I01 | EURUSD | AUD/CHF（E001—E005） | FX | AUD,CHF (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `56ab01dcbf23…` |
| pz6dmApFiAc:I01 | EURUSD | EUR/NZD（E001—E005） | FX | EUR,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `54f5a80690f8…` |
| qJfUS5zvtzY:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `5c829a004889…` |
| r0-lcrT_Exw:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `64c6a993336a…` |
| r8geOlqHzN4:I01 | EURUSD | EUR/AUD（E001—E005） | FX | AUD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `e0da1db77bce…` |
| rPxGwPZAMn0:I01 | EURUSD | EUR/GBP（E001—E005） | FX | EUR,GBP (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `9d123dc6c91e…` |
| rkJ91498RfM:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `8cb6d92cb158…` |
| rkJ91498RfM:I02 | EURUSD | USD/CHF（作者前一次已验证成功的分析，见 E001、E002） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `e6c7c9c1ee73…` |
| rm4onboZgVE:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `62850919b1a2…` |
| roEPMK1kbzU:I01 | XAUUSD | Silver (XAG/USD)（E001—E005） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_unmapped_source_leg | blocked_unmapped_source_leg | `8152c666a8a2…` |
| s2vV0CZE7oc:I01 | EURUSD | EUR/AUD（E001—E005） | FX | AUD,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `bff39e309833…` |
| s8mjN2QKu9s:I01 | EURUSD | AUD/CHF（E001—E005） | FX | AUD,CHF (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `de2ca26edfca…` |
| sQlk0wTiuW4:I01 | XAUUSD | XAU/USD（Gold 黄金，见 E001—E005） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `817093f64a49…` |
| sQlk0wTiuW4:I02 | XAUUSD | XAU/USD（Gold 黄金1小时图连续4次回调突破前高演示，见 E004） | FX+Gold | GOLD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | direct_gold_demo_leg_supported | `0f45855be411…` |
| tJt_Lb-N-sA:I01 | XAUUSD | Gold / XAUUSD（E001、E002） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `cd838fe401f9…` |
| tJt_Lb-N-sA:I02 | EURUSD | GBP/USD（E003—E005） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `c4d13049b373…` |
| tUZWV82LQ_s:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `dadbc54d9dfd…` |
| ujwEQ_yNJYY:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `ee8c3a74fe3a…` |
| vPBoCCMP3b4:I01 | EURUSD | GBP/JPY（E001—E005） | FX | GBP,JPY (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `d375c4dfd14b…` |
| vUKximNKyO8:I01 | EURUSD | AUD/USD（E001—E005） | FX | AUD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `bd9636b9542f…` |
| w098MFtI0pk:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `4e5ce0d255e1…` |
| w3XdnIklhM4:I01 | EURUSD | NZD/JPY（E001—E005） | FX | JPY,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `2377dd87c659…` |
| xSTDRrkuP1Y:I01 | EURUSD | EUR/USD（E001—E005） | FX | EUR (single_explicit_COT_market) | direct_demo_market_leg_supported | out_of_author_declared_scope | `73adc043ca92…` |
| xrrx1D81TJo:I01 | EURUSD | USD/JPY（E001—E005） | FX | JPY (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `4f494a6c9165…` |
| xytBZD5NhQI:I01 | EURUSD | USD/CAD（E001—E005） | FX | CAD (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `400c79653d52…` |
| y1C7hIJ_8JQ:I01 | EURUSD | EUR/NZD（E001—E005） | FX | EUR,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `541adc5d29d7…` |
| yTXDg5c1R6A:I01 | EURUSD | NZD/CAD（E001—E005） | FX | CAD,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `1cfc8fbb5f0c…` |
| yqavZ51T3WQ:I01 | EURUSD | USD/CHF（E001—E005） | FX | CHF (single_explicit_COT_market) | blocked_unrelated_demo_leg_substitution | out_of_author_declared_scope | `d21b2be24f70…` |
| z6JhopCTST4:I01 | XAUUSD | Gold / XAUUSD（E001） | FX+Gold | unmapped/none (no_explicit_mapped_COT_market) | blocked_COT_leg_contract_not_specific | blocked_COT_leg_contract_not_specific | `56c24bcafead…` |
| z6JhopCTST4:I02 | EURUSD | EUR/CHF（E002、E003） | FX | CHF,EUR (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `f2217b1c8c44…` |
| z6JhopCTST4:I03 | EURUSD | NZD/JPY（E004） | FX | JPY,NZD (two_explicit_COT_markets) | broad_scope_but_current_pair_requires_missing_USD_leg | out_of_author_declared_scope | `3c3e77d57d49…` |
| z6JhopCTST4:I04 | EURUSD | GBP/USD（E005） | FX | GBP (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `36c158a4d5f4…` |
| zUZlXIw4KiQ:I01 | EURUSD | AUD/USD（E001—E005） | FX | AUD (single_explicit_COT_market) | broad_scope_single_base_currency_leg_transfer_candidate_manual_sign | out_of_author_declared_scope | `15c6e893497e…` |

Report SHA-256: `c10fcd2e016ec5e81c95995eb7217d9092f7ca1580f7caaa1999dc9ffd742dd6`
