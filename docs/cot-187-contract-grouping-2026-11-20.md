# COT 187 鍵來源／合約分組

此報告是逐鍵合約審閱輸入，不會更動 eligibility 或授權生成。

- 鍵數：187（main 177、variant 10）
- COT 合約資料候選：179；仍需來源/合約複核：8
- 合約腿與 native symbol 完全一致 34；部分重疊 37；無重疊 108
- Report SHA-256：`d0e96ef485f2f66af0102c9baedf6caebde94d411b81e9191f16a336fef494ef`

## 互斥市場提示分桶

- 0 個 distinct market hints：7
- 1 個 distinct market hints：85
- 2 個 distinct market hints：77
- 3 個 distinct market hints：17
- 6 個 distinct market hints：1

## 逐鍵結果

| Key | Type | Native symbol | Source COT market | Current symbol COT leg | Fields | Min rows | Data contract | Match | Note |
|---|---|---|---|---|---|---:|---|---|---|
| `-EmyT5j6rbg:I01` | main | EURUSD | CAD, NZD | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `08aFw0G70N8:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 5 | needs_source_or_contract_review | exact_current_symbol_cot_legs | author's EUR gross-position sequence has no unique exact cross-source match; four-week sequence also conflicts |
| `09mJc3VJeEg:I01` | main | EURUSD | CHF, NZD | EUR | long, short, net, change_long, change_short, change_net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `0RymrEfOpk4:I01` | main | EURUSD | EUR, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `0RymrEfOpk4:I02` | variant | EURUSD | EUR, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints; parent lineage exists: I01 |
| `0VRXZcfnn9o:I01` | main | EURUSD | CHF, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `1nkGovjmtZw:I01` | main | EURUSD | EUR, AUD | EUR | long, short, net | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `1q2OhsZVCBU:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `2-C4q4z0-u0:I01` | main | EURUSD | AUD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `2OCDDA3WFS0:I01` | main | EURUSD | AUD, GBP | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `2P3Q03iE7xM:I01` | main | EURUSD | JPY, NZD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `2Zwu8S-Iy60:I01` | main | EURUSD | CHF, JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `3Q78D4qexCA:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `3TOFss0zypw:I01` | main | EURUSD | GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `3Wh63ytxRYI:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `3Wh63ytxRYI:I02` | main | EURUSD | EUR, GOLD | EUR | long, short, net, pct_long, pct_short | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `3vgJzqvk7XQ:I01` | main | EURUSD | CHF, JPY | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `4MQXG_muX0I:I01` | main | EURUSD | GOLD, JPY | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `4_zVygQfzj4:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `4aFSbKqCcoY:I01` | main | EURUSD | CHF, GBP | EUR | long, short, net, change_long, change_short, change_net | 4 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `51DO6wKV7fQ:I01` | main | EURUSD | EUR, GBP | EUR | long, short, net | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `546IB6Yoqxo:I01` | main | EURUSD | CAD, EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `5MIgX5P5tU4:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `6-XL-TbC15w:I01` | main | EURUSD | CAD, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `6hC-sUx_2fk:I01` | main | XAUUSD | GOLD | GOLD | long, short, net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `7kpy7Rh3bOI:I01` | main | EURUSD | JPY, NZD | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `7s-xAuc0wac:I01` | main | EURUSD | GBP, JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `8_8wWPAA3Bo:I01` | main | EURUSD | CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `8i79bRQEEfc:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `8wfoKR-6fw0:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | currencies named in source COT excerpts |
| `8wfoKR-6fw0:I02` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 6 | candidate_cot_contract | exact_current_symbol_cot_legs | currencies named in source COT excerpts |
| `8y8jHXKVXPg:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | needs_source_or_contract_review | exact_current_symbol_cot_legs | 52-week median/range/percentile formula is not evidenced by the author tool contract; 52-week median/50% formula remains undefined |
| `8y8jHXKVXPg:I02` | main | XAUUSD | GOLD | GOLD | long, short, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `92v8xI9Fuu8:I01` | main | EURUSD | GBP, JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `9ax10lXqcHk:I01` | main | EURUSD | EUR, CAD | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `9m-y9_vZT1A:I01` | main | EURUSD | GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `9m-y9_vZT1A:I02` | variant | EURUSD | GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints; parent lineage exists: I01 |
| `9stiYwpVJts:I01` | main | EURUSD | EUR, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `AIZUz7QoSsk:I01` | main | EURUSD | EUR, CAD | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `BV6NgbicamE:I01` | main | EURUSD | GBP | EUR | long, short, net, change_long, change_short, change_net | 4 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `C4vQJjqm54w:I01` | main | EURUSD | CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `CCAVV7eoSEI:I01` | main | EURUSD | GBP, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `CEm3c28MGFg:I01` | main | XAUUSD | GOLD | GOLD | long, short, net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `CGisWRRbfzQ:I01` | main | EURUSD | CAD, EUR | EUR | long, short, net | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `CRFgXh-g_2U:I01` | main | EURUSD | CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `D5ETrJbAhXA:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `D7vM8WHA1So:I01` | main | EURUSD | CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `D_Q-7_6oQ3g:I01` | main | EURUSD | EUR, NZD | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `Dy1hk_NXwfs:I01` | main | XAUUSD | EUR, GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `ES6H5gn5Zqk:I01` | main | EURUSD | CAD, CHF | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `ES6H5gn5Zqk:I02` | variant | EURUSD | CAD, CHF | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s); parent lineage exists: I01 |
| `FRs5ePOdeZ8:I01` | main | EURUSD | CHF | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `G8JMeGfqlno:I01` | main | EURUSD | AUD, CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | currencies named in source COT excerpts |
| `GManxW_8rA0:I01` | main | EURUSD | CHF | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Gl1g1iYlVKQ:I01` | main | EURUSD | GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `H4pl_u5zD24:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 53 | needs_source_or_contract_review | exact_current_symbol_cot_legs | 52-week median/range/percentile formula is not evidenced by the author tool contract; 52-week range phrase has no defined threshold/comparison formula |
| `HNoE6yywi50:I01` | main | EURUSD | EUR, GOLD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `HVNaAb7cbEQ:I01` | main | EURUSD | EUR, JPY | EUR | long, short, net | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `HZkCVnHaIL0:I01` | main | EURUSD | AUD, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Ht74f_6AzQc:I01` | main | EURUSD | EUR, NZD | EUR | long, short, net | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `II-QTxRLTps:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Ig215mikdu0:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `Ii-PfiSYh3o:I01` | main | EURUSD | CHF, GOLD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `JHYuuePxZ0c:I01` | main | EURUSD | AUD | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `JIOojHmokVo:I01` | main | EURUSD | AUD, GBP | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `JIOojHmokVo:I02` | main | EURUSD | EUR, NZD | EUR | long, short, net, change_long, change_short, change_net | 8 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `JLkD--GttdE:I01` | main | EURUSD | GBP, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `KBcirGaLsyg:I01` | main | XAUUSD | GOLD | GOLD | long, short, net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `KXfnN0LHx1I:I01` | main | EURUSD | GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | currencies named in source COT excerpts |
| `KXfnN0LHx1I:I02` | variant | EURUSD | GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | currencies named in source COT excerpts; parent lineage exists: I01 |
| `KuipkIf-8DM:I01` | main | EURUSD | NZD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `LDCi9Mr34U4:I01` | main | EURUSD | JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Lg6r-6IY0L0:I01` | main | EURUSD | CHF | EUR | long, short, net, pct_long, pct_short | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `MH6XTqElh0M:I01` | main | EURUSD | CHF, JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `McqTlaVGOL4:I01` | main | EURUSD | CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `MfKxfD4hIW4:I01` | main | EURUSD | CHF, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Mh-Carmaa1Q:I01` | main | EURUSD | CHF, JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `OQATCEYG1gA:I01` | main | EURUSD | GBP, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `OQzzinOtoxY:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `OlABykyTGhQ:I01` | main | EURUSD | AUD, NZD | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `PQe26_IbYjo:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `Pom_8BiQU1g:I01` | main | EURUSD | CHF, JPY | EUR | long, short, net, change_long, change_short, change_net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `PoqJHmdkoK0:I01` | main | EURUSD | CAD | EUR | long, short, net, change_long, change_short, change_net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `QzqP3DgMhgU:I01` | main | EURUSD | CHF, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit source COT instrument-pair references |
| `R1-vEPq42O8:I01` | main | EURUSD | CAD, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `R8hzioLvs3s:I01` | main | EURUSD | EUR, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `R8hzioLvs3s:I02` | variant | EURUSD | EUR, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints; parent lineage exists: I01 |
| `RH8nlMYqtEo:I01` | main | EURUSD | GBP, NZD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `RTGgZwwhx9I:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Rfudiq_mzOw:I01` | main | EURUSD | AUD, CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Rz3-M53FYCM:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `Rz3-M53FYCM:I02` | main | EURUSD | CAD, CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `S0p9d3K468M:I01` | main | EURUSD | AUD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `TNaYVvI3zJo:I01` | main | EURUSD | AUD | EUR | long, short, net, change_long, change_short, change_net | 53 | candidate_cot_contract | different_from_current_symbol_cot_legs | AUD 232741 is explicit; net-low history is current plus prior 52 reports |
| `Tgq7bh2tQnw:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `UBETt3Bc8S4:I01` | main | EURUSD | AUD, CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Ub6pX4DF1qw:I01` | main | EURUSD | AUD, CAD | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Uee_fswCHqs:I01` | main | EURUSD | CAD, EUR | EUR | long, short, net | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `UxRkxjd7X-0:I01` | main | EURUSD | NZD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `VMEyKWv8BDo:I01` | main | EURUSD | AUD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `VjG0bAmxc-4:I01` | main | EURUSD | GBP | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 53 | needs_source_or_contract_review | different_from_current_symbol_cot_legs | 52-week median/range/percentile formula is not evidenced by the author tool contract; non-OI percentile formula requires source-specific definition; 80th percentile formula/source is not defined |
| `Vsss8GRuxJU:I01` | main | EURUSD | CAD | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `W5ko_zcvYJg:I01` | main | EURUSD | EUR, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `WoJ37UiWDRE:I01` | main | EURUSD | CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit source COT instrument-pair references |
| `XX29-ObzZtI:I01` | main | EURUSD | CAD, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Xsh-asU6y0E:I01` | main | EURUSD | CHF, GBP | EUR | long, short, net, change_long, change_short, change_net | 3 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `Xt3I9WVFCaQ:I01` | main | EURUSD | EUR, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `Xt3I9WVFCaQ:I02` | variant | EURUSD | EUR, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints; parent lineage exists: I01 |
| `Xz8Wh0nnLsU:I01` | main | EURUSD | GOLD, JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `YPXbibpeUsk:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `YuRWewO-c_o:I02` | variant | XAUUSD | NZD | GOLD | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | needs_source_or_contract_review | different_from_current_symbol_cot_legs | source COT condition names S&P 500; it is outside the eight reviewed currency/Gold contract mappings |
| `Z_YwyAUtYQk:I01` | main | EURUSD | AUD, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `ZjxSZHCGkaM:I01` | main | EURUSD | CHF, EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `ZzGWYZIgDmI:I01` | main | EURUSD | EUR, NZD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `aCIuXJxE_XM:I01` | main | EURUSD | JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `aHVlLAZi6_Q:I01` | main | EURUSD | EUR, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `apRZPnktD-E:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `aqgegmtpWDE:I01` | main | XAUUSD | GOLD | GOLD | long, short, net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `auf1sEcutHg:I01` | main | EURUSD | CHF, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `b4XtsGxQCJg:I01` | main | EURUSD | EUR, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `bCtXonliiaI:I01` | main | XAUUSD | GOLD | GOLD | long, short, net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `bZl1S3Lu8qc:I01` | main | EURUSD | JPY, NZD | EUR | long, short, net, change_long, change_short, change_net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `bsHeXq0Lm88:I01` | main | EURUSD | GBP, CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `cR-2EMNtJPw:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `cV7jNJ9pOAw:I01` | main | EURUSD | EUR, GOLD | EUR | long, short, net | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `ds4mihQ2AGM:I01` | main | EURUSD | EUR, CHF | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 9 | candidate_cot_contract | partial_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `eaG69IIQ5rU:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `fVhB5itb3N8:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `fvaLx_OSGJM:I01` | main | EURUSD | CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `gEjV76RQAZI:I01` | main | EURUSD | CAD | EUR | long, short, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `hHDOFJgdexE:I01` | main | EURUSD | GBP, GOLD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `hJY5rU1otSI:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | currencies named in source COT excerpts |
| `i0obul0-TtM:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 5 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `iOKisx9xf0c:I01` | main | EURUSD | CAD, GBP | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `iUI8WaMdFEw:I01` | main | EURUSD | CAD, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `iaJPcxRQoiI:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `iieiBm4PyyU:I01` | main | EURUSD | JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `jINlXagXlOk:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `jNwl1bhSqO8:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 53 | needs_source_or_contract_review | exact_current_symbol_cot_legs | 52-week median/range/percentile formula is not evidenced by the author tool contract; 52-week range phrase has no defined threshold/comparison formula |
| `k8RDNt8NoTI:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `kA-9j1Dd6r8:I01` | main | XAUUSD | GOLD | GOLD | long, short, net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `klxX91-zBvM:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `kuHkTK7hqS8:I01` | main | EURUSD | EUR, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `kw72HM406As:I01` | main | EURUSD | CAD, GOLD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `m3k2qMdPkp4:I01` | main | EURUSD | AUD, CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `mGlM1dHxDns:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `nQjPX0-mM0Y:I01` | main | EURUSD | CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `nWaST6z2h3w:I01` | main | EURUSD | AUD, EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `ndcFi9OLcbU:I01` | main | EURUSD | NZD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `nucSVEeB4AA:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 4 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `oB2q4mSp26I:I01` | main | EURUSD | CAD, CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `oh2Co4rymPE:I01` | main | EURUSD | GOLD | EUR | long, short | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `oh2Co4rymPE:I02` | variant | EURUSD | GOLD | EUR | long, short | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints; parent lineage exists: I01 |
| `os0luw3kOJU:I01` | main | EURUSD | GBP, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `p8hSY5oIIPE:I01` | main | EURUSD | AUD, CHF | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `pz6dmApFiAc:I01` | main | EURUSD | EUR, NZD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `qJfUS5zvtzY:I01` | main | EURUSD | EUR | EUR | long, short, net, pct_long, pct_short | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `r0-lcrT_Exw:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, pct_short | 53 | candidate_cot_contract | exact_current_symbol_cot_legs | exact EUR 099741 row plus author 52-week short/OI high proof; retail sentiment remains a separate non-COT dependency |
| `r8geOlqHzN4:I01` | main | EURUSD | AUD, EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `rPxGwPZAMn0:I01` | main | EURUSD | EUR, GBP | EUR | long, short, net, change_long, change_short, change_net | 1 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `rkJ91498RfM:I01` | main | EURUSD | CHF, GOLD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `rkJ91498RfM:I02` | variant | EURUSD | CHF, GOLD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints; parent lineage exists: I01 |
| `rm4onboZgVE:I01` | main | EURUSD | CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `roEPMK1kbzU:I01` | main | XAUUSD | EUR, GOLD | GOLD | long, short, net, change_long, change_short, change_net, pct_long, pct_short, open_interest | 53 | needs_source_or_contract_review | partial_current_symbol_cot_legs | source COT condition names Silver; no reviewed Silver contract mapping is configured; author's cited Silver COT leg has no configured/runtime contract mapping |
| `s2vV0CZE7oc:I01` | main | EURUSD | AUD, EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `s8mjN2QKu9s:I01` | main | EURUSD | AUD, CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `sQlk0wTiuW4:I01` | main | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `sQlk0wTiuW4:I02` | variant | XAUUSD | GOLD | GOLD | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints; parent lineage exists: I01 |
| `tJt_Lb-N-sA:I01` | main | XAUUSD | GOLD | GOLD | long, short, net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `tJt_Lb-N-sA:I02` | main | EURUSD | GBP | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `tUZWV82LQ_s:I01` | main | EURUSD | EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `ujwEQ_yNJYY:I01` | main | EURUSD | CAD | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `vPBoCCMP3b4:I01` | main | EURUSD | GBP, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `vUKximNKyO8:I01` | main | EURUSD | AUD | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 3 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `w098MFtI0pk:I01` | main | EURUSD | JPY | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `w3XdnIklhM4:I01` | main | EURUSD | NZD, JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | explicit method-applicability/demo pair; COT leg is the CFTC-supported currency side(s) |
| `xSTDRrkuP1Y:I01` | main | EURUSD | — | EUR | — | 0 | needs_source_or_contract_review | different_from_current_symbol_cot_legs | no unique currency/commodity COT market can be bound from the key or its declared parent; source COT row contains no currency or declared instrument pair in the available source evidence |
| `xrrx1D81TJo:I01` | main | EURUSD | JPY | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `xytBZD5NhQI:I01` | main | EURUSD | CAD | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `y1C7hIJ_8JQ:I01` | main | EURUSD | EUR, NZD | EUR | long, short, net, change_long, change_short, change_net, pct_long, pct_short | 4 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `yTXDg5c1R6A:I01` | main | EURUSD | CAD, CHF, EUR, GBP, JPY, NZD | EUR | long, short, net, change_long, change_short, change_net | 3 | candidate_cot_contract | partial_current_symbol_cot_legs | source explicitly generalizes the method to its named CFTC currency universe |
| `yqavZ51T3WQ:I01` | main | EURUSD | CHF | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `z6JhopCTST4:I01` | main | XAUUSD | GOLD | GOLD | long, short, net | 1 | candidate_cot_contract | exact_current_symbol_cot_legs | semantic-review market hints |
| `z6JhopCTST4:I02` | main | EURUSD | CHF, EUR | EUR | long, short, net, change_long, change_short, change_net | 2 | candidate_cot_contract | partial_current_symbol_cot_legs | semantic-review market hints |
| `z6JhopCTST4:I03` | main | EURUSD | JPY, NZD | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `z6JhopCTST4:I04` | main | EURUSD | GBP | EUR | long, short | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
| `zUZlXIw4KiQ:I01` | main | EURUSD | AUD | EUR | long, short, net | 1 | candidate_cot_contract | different_from_current_symbol_cot_legs | semantic-review market hints |
