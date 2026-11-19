# COT 作者數字來源逐鍵核對（2026-11-20）

- 範圍：187 個 key；173 個作者數字證據段；官方 CFTC 2014–2026 六系列、八品種 holdings。
- 證據段：matched 5、ambiguous 80、unmatched 88。
- 正式 eligibility：187 個仍 blocked_unverified；數值吻合不會自行解鎖。完整逐段原文、精度、candidate row tuple、hash 和來源見 [JSON 明細](cot-numeric-source-audit-2026-11-20.json)。

狀態中的 matched 是數值及已知公開日期界線一致，並非精確首次發布時刻或正式 eligibility。發布日期只有日、不含時分時，不用同日報告證明決策可用。2024–2026 只讀 COT holdings，沒有讀行情/策略結果。CSV row tuple hash 定義與完整 ZIP SHA 在 JSON。

## 逐鍵索引

| Key | 類型 | 品種提示 | 發布日 | 作者數字段 | 核對摘要 |
|---|---|---|---|---:|---|
| `-EmyT5j6rbg:I01` | main | CAD,NZD | 2021-01-26 | 1 | matched:1<br>E004 matched: from a COT perspective……if we check the nzd……net positions have increased from 14.7k all the way up to 15.9k……with anoth |
| `08aFw0G70N8:I01` | main | EUR | 2026-09-08 | 1 | unmatched:1<br>E005 unmatched: if we're looking at the data for the euro we're actually already looking at EuroUSD……institutions are aggressively buyin |
| `09mJc3VJeEg:I01` | main | CHF,NZD | 2021-11-25 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……on the NZD……went from having minus 2.1k net positions all the way up to having a positive 13.9k  |
| `0RymrEfOpk4:I01` | main | EUR,GBP | 2020-07-09 | 1 | ambiguous:1<br>E004 ambiguous: there is a thing that the market does very very often if the retracement happens without a green candle what happens ver |
| `0RymrEfOpk4:I02` | variant | EUR,GBP | 2020-07-09 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `0VRXZcfnn9o:I01` | main | CHF,GBP | 2022-04-17 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of traders……for the pound we can see how the pound lately has been losing and decreasing |
| `1nkGovjmtZw:I01` | main | AUD,EUR | 2021-05-22 | 1 | unmatched:1<br>E004 unmatched: from a COT perspective……on the euro what we can see is that lately long positions have been increasing from an instituti |
| `1q2OhsZVCBU:I01` | main | GOLD | 2023-03-29 | 1 | matched:1<br>E004 matched: when it comes to the commitment of Traders……check the data specifically for gold what we can see is that with the last r |
| `2-C4q4z0-u0:I01` | main | AUD | 2024-01-05 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……check the data precisely for the AUD what we can see is that with the last r |
| `2OCDDA3WFS0:I01` | main | AUD,GBP | 2021-01-10 | 1 | unmatched:1<br>E004 unmatched: from a COT perspective……on the pound……we went from having a negative net positioning of minus 19.7k with 47.2k shorts an |
| `2P3Q03iE7xM:I01` | main | JPY,NZD | 2021-11-19 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `2Zwu8S-Iy60:I01` | main | CHF,JPY | 2023-04-01 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……for the CHF we can see how with the last reports the net positions have been |
| `3Q78D4qexCA:I01` | main | EUR | 2026-09-18 | 1 | unmatched:1<br>E005 unmatched: if we move to the commitment of traders and look for the data of EuroUSD……net positions actually with the last report go |
| `3TOFss0zypw:I01` | main | GBP | 2026-09-14 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `3Wh63ytxRYI:I01` | main | CAD,EUR,GOLD | 2020-08-23 | 1 | ambiguous:1<br>E004 ambiguous: check the COT data……from a euro perspective we can see that institutions have been massively longing the euro……went from |
| `3Wh63ytxRYI:I02` | main | CAD,EUR,GOLD | 2020-08-23 | 1 | ambiguous:1<br>E004 ambiguous: check the COT data……from a euro perspective we can see that institutions have been massively longing the euro……went from |
| `3vgJzqvk7XQ:I01` | main | CHF,JPY | 2021-02-11 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……on the chf……with the last report net positions were increased from 10k to 14.6k……with 4.5k longs |
| `4MQXG_muX0I:I01` | main | JPY | 2026-10-20 | 1 | ambiguous:1<br>E003 ambiguous: if we move to the commitment of traders……look at the data for the JPY what we can see is that the JPY at the moment has  |
| `4_zVygQfzj4:I01` | main | EUR | 2023-02-07 | 1 | unmatched:1<br>E003 unmatched: since this was EUR/USD……if we're looking at the net positions and net positions are increasing like for example what was |
| `4aFSbKqCcoY:I01` | main | CHF,GBP | 2021-11-16 | 1 | ambiguous:1<br>E003 ambiguous: from a COT perspective……on the pound……we went from having a negative minus 20k net positions up to having +15k net posit |
| `51DO6wKV7fQ:I01` | main | EUR,GBP | 2023-03-06 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……for the Euro……we went from having a quite low net positioning of minus 47k n |
| `546IB6Yoqxo:I01` | main | CAD,EUR | 2022-09-21 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data specifically for the Euro we can see how with the last report |
| `5MIgX5P5tU4:I01` | main | JPY | 2022-04-04 | 1 | ambiguous:1<br>E004 ambiguous: check the data specifically for the jpy we can see how lately the net positions for the gpui have been dropping massivel |
| `6-XL-TbC15w:I01` | main | CAD,JPY | 2021-04-28 | 1 | ambiguous:1<br>E004 ambiguous: with the last reports on the cad hedge funds have been increasing their long positions from 46k to 53k with 5.7k longs a |
| `6hC-sUx_2fk:I01` | main | GOLD | 2026-07-22 | 1 | unmatched:1<br>E003 unmatched: if we're looking at the data for gold……with the last reports net positions have been increased We went from 154.2K all t |
| `7kpy7Rh3bOI:I01` | main | JPY,NZD | 2021-09-21 | 1 | ambiguous:1<br>E004 ambiguous: from a cot perspective……the net positioning has just shifted from being negative to being positive……we went from having  |
| `7s-xAuc0wac:I01` | main | GBP,JPY | 2021-01-17 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……on the pound……with the last report hedge funds have increased their long positions adding 12.4k  |
| `8_8wWPAA3Bo:I01` | main | CHF | 2024-01-03 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `8i79bRQEEfc:I01` | main | GOLD | 2021-01-07 | 1 | unmatched:1<br>E003 unmatched: from a cot perspective……with the last report hedge funds have decreased quite massively their net positions in fact we w |
| `8wfoKR-6fw0:I01` | main | EUR | 2020-10-29 | 1 | unmatched:1<br>E002 unmatched: in the COT data……we went from having minus 114k net positions……to having 211k net positions with 262k longs and only 50k |
| `8wfoKR-6fw0:I02` | main | EUR | 2020-10-29 | 1 | unmatched:1<br>E002 unmatched: in the COT data……we went from having minus 114k net positions……to having 211k net positions with 262k longs and only 50k |
| `8y8jHXKVXPg:I01` | main | GOLD | 2026-11-02 | 1 | unmatched:1<br>E004 unmatched: longs have been closed net positions therefore have been decreased……we went from essentially 230K net positions all the  |
| `8y8jHXKVXPg:I02` | main | GOLD | 2026-11-02 | 1 | unmatched:1<br>E004 unmatched: longs have been closed net positions therefore have been decreased……we went from essentially 230K net positions all the  |
| `92v8xI9Fuu8:I01` | main | GBP,JPY | 2022-12-22 | 1 | unmatched:1<br>E004 unmatched: check the data for the……pound……we still are definitely in the negative net positioning……with 57,000 shorts and only 32k  |
| `9ax10lXqcHk:I01` | main | CAD,EUR,GOLD | 2022-09-05 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of traders……check the data for the euro we can see how with the last reports net positio |
| `9m-y9_vZT1A:I01` | main | GBP | 2021-03-02 | 1 | unmatched:1<br>E004 unmatched: from a COT perspective……with the last report on the pound hedge funds have now opened 7.9k long positions and closed 800 |
| `9m-y9_vZT1A:I02` | variant | GBP | 2021-03-02 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `9stiYwpVJts:I01` | main | EUR,JPY | 2022-08-09 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……check the data for the JPY we can see how with the last reports we went from |
| `AIZUz7QoSsk:I01` | main | CAD,EUR,GOLD | 2020-08-28 | 1 | unmatched:1<br>E004 unmatched: if we look up the COT data……from a euro perspective we can see that in the long term we had a massive shift from having  |
| `BV6NgbicamE:I01` | main | GBP | 2021-10-03 | 1 | ambiguous:1<br>E004 ambiguous: from a cot perspective……we can see a lot of buying lately in fact we can see how we went from having minus 24k net posit |
| `C4vQJjqm54w:I01` | main | CAD | 2022-06-29 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of traders……check the data for the cad we can see a massive decrease in the strength of  |
| `CCAVV7eoSEI:I01` | main | GBP,JPY | 2020-11-29 | 1 | ambiguous:1<br>E005 ambiguous: from a COT perspective……hedge funds clearly were not adding longs from a pound perspective……47.2k shorts and 27.4k longs |
| `CEm3c28MGFg:I01` | main | GOLD | 2026-09-13 | 1 | unmatched:1<br>E004 unmatched: this is the data for gold USD And what we can see here is that net positions with the last report were increased We went |
| `CGisWRRbfzQ:I01` | main | CAD,EUR | 2022-11-23 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data for the CAD we can see how the CAD has been getting quite neg |
| `CRFgXh-g_2U:I01` | main | CAD | 2022-01-25 | 1 | unmatched:1<br>E004 unmatched: from a COT perspective……check the data for the cad……went from having with the last report a negative net positioning of  |
| `D5ETrJbAhXA:I01` | main | JPY | 2023-01-03 | 1 | unmatched:1<br>E004 unmatched: check the data for the JPY we can see how we're continuing to getting stronger and stronger and stronger we went from mi |
| `D7vM8WHA1So:I01` | main | CHF | 2023-06-08 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data precisely for the CHF what we can see is that with the last r |
| `D_Q-7_6oQ3g:I01` | main | EUR,NZD | 2020-12-21 | 1 | unmatched:1<br>E004 unmatched: from a COT perspective……on the euro……with the last report hedge funds have opened 10.7k short positions and closed 3.8k  |
| `Dy1hk_NXwfs:I01` | main | EUR,GOLD | 2022-12-30 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `ES6H5gn5Zqk:I01` | main | CAD,CHF,GOLD | 2022-08-25 | 1 | matched:1<br>E004 matched: commitment of traders……for the cad……went from having 3.5k to now having 26.8k net positions with 4.9k longs added with t |
| `ES6H5gn5Zqk:I02` | variant | CAD,CHF | 2022-08-25 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `FRs5ePOdeZ8:I01` | main | CHF | 2022-05-20 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of traders……check the data for the chf we can see how lately net positions have been dec |
| `G8JMeGfqlno:I01` | main | AUD,CHF | 2021-09-02 | 1 | ambiguous:1<br>E004 ambiguous: if the market will go and re-test this previous resistance turn support we can expect the market here to create an accum |
| `GManxW_8rA0:I01` | main | CHF,GOLD | 2022-08-14 | 1 | ambiguous:1<br>E003 ambiguous: commitment of traders……check the data specifically for the chf……we went from having a minus 6.8k net positions all the w |
| `Gl1g1iYlVKQ:I01` | main | GBP | 2023-04-21 | 1 | unmatched:1<br>E004 unmatched: looking at the data for the pound what we can see here is that with the last reports net positions have been increased w |
| `H4pl_u5zD24:I01` | main | EUR | 2026-10-28 | 1 | unmatched:1<br>E004 unmatched: if we look at Euro USD is that with the last report they started again to increase their net positions going from -37k u |
| `HNoE6yywi50:I01` | main | EUR | 2021-06-12 | 1 | ambiguous:1<br>E004 ambiguous: from a cot perspective……net positions have been increasing in fact we went from having 66.8k net positions all the way u |
| `HVNaAb7cbEQ:I01` | main | EUR,JPY | 2023-10-09 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data precisely for the JPY……in the long run we went from minus 53k |
| `HZkCVnHaIL0:I01` | main | AUD,GBP | 2020-07-30 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……on the pound……net positions went from -36k all the way up to minus 15k……they added first 4.7k th |
| `Ht74f_6AzQc:I01` | main | EUR,GOLD,NZD | 2020-08-02 | 1 | unmatched:1<br>E004 unmatched: on the euro we can see that institutions have been aggressively buying the euro in fact we went from minus 114k net posi |
| `II-QTxRLTps:I01` | main | JPY | 2021-05-09 | 2 | ambiguous:1; unmatched:1<br>E003 ambiguous: from a COT perspective……check the data for the jpy……since we're checking the data for jpy usd and we want information on<br>E004 unmatched: however if we look at the bigger picture the situation is very clear we went from having a massively positive net positi |
| `Ig215mikdu0:I01` | main | GOLD | 2026-10-27 | 1 | unmatched:1<br>E003 unmatched: if we look here at the smart money and we switch to gold what we can see is that with the last reports we are still not  |
| `Ii-PfiSYh3o:I01` | main | CHF | 2023-10-07 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……we went from having minus 3.8k net positions all the way down to minus 9.1k  |
| `JHYuuePxZ0c:I01` | main | AUD | 2026-06-03 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders and we look at the data for the AUD……net positions with the last report have dro |
| `JIOojHmokVo:I01` | main | AUD,GBP | 2020-12-05 | 1 | ambiguous:1<br>E002 ambiguous: on the pound……net positioning went from having a 12.7 k net positions all the way down to having minus 17k net positions |
| `JIOojHmokVo:I02` | main | EUR,NZD | 2020-12-05 | 1 | unmatched:1<br>E004 unmatched: on the euro……with the last report hedge funds have added 2.8 k long positions bringing the net positions again from 133k |
| `JLkD--GttdE:I01` | main | GBP,JPY | 2022-11-04 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……on the pound we have seen 3.1k Longs added and 200 shorts getting closed fro |
| `KBcirGaLsyg:I01` | main | GOLD | 2026-09-19 | 1 | unmatched:1<br>E004 unmatched: if we look the data for gold……net positions are actually quite high we're currently sitting at 230K net positions we had |
| `KXfnN0LHx1I:I01` | main | GBP | 2021-02-10 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……check the data for the gbp……net positions have now started decreasing we went from having 13.7k  |
| `KXfnN0LHx1I:I02` | variant | GBP | 2021-02-10 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `KuipkIf-8DM:I01` | main | NZD | 2022-12-05 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data for the NZD we can see how with the last reports on the NZD n |
| `LDCi9Mr34U4:I01` | main | JPY | 2026-07-01 | 1 | unmatched:1<br>E004 unmatched: if we look at the data for the JPY when it comes to the commitment of traders……net positions with the last reports have  |
| `Lg6r-6IY0L0:I01` | main | CHF | 2023-12-11 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……precisely on the CHF……with the last reports net positions have been decrease |
| `MH6XTqElh0M:I01` | main | CHF,JPY | 2020-11-20 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……on the chf……we currently have 21.4k long positions and 5.5k shorts from an institutional perspec |
| `McqTlaVGOL4:I01` | main | CAD | 2021-10-15 | 1 | unmatched:1<br>E004 unmatched: from a cot perspective……lately net positions have been dropping we went from having a positive 45k net positioning with  |
| `MfKxfD4hIW4:I01` | main | CHF,JPY | 2020-10-25 | 1 | ambiguous:1<br>E005 ambiguous: from a COT perspective……on the chf……we went from having 1.4k net positions all the way up to having 14k net positions……o |
| `Mh-Carmaa1Q:I01` | main | CHF,JPY | 2020-11-26 | 1 | ambiguous:1<br>E004 ambiguous: starting from the chf we can see that overall at the moment we do have quite high net positioning with a 39.2% long expo |
| `OQATCEYG1gA:I01` | main | GBP,JPY | 2025-10-27 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders analysis……look at the data for the GBP……even though we're missing the very last  |
| `OQzzinOtoxY:I01` | main | EUR | 2026-06-23 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders……we look at the data for the euro……with the last report net positions were incre |
| `OlABykyTGhQ:I01` | main | AUD,NZD | 2022-08-24 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of traders……on the aud we had many shorts added 4.8k shorts added with the last report c |
| `PQe26_IbYjo:I01` | main | GOLD | 2020-11-25 | 1 | ambiguous:1<br>E004 ambiguous: currently we have a 59% long exposure……the short exposure has been increased we went from 12.9 percent to 14.1 percent w |
| `Pom_8BiQU1g:I01` | main | CHF,JPY | 2020-12-15 | 1 | ambiguous:1<br>E004 ambiguous: starting from the chf what we can see is that with the last report hedge funds have opened 1k short positions and closed |
| `PoqJHmdkoK0:I01` | main | CAD | 2021-12-12 | 1 | ambiguous:1<br>E004 ambiguous: from a [COT] perspective……if we check the data for the cad we can see how lately net positions have been dropping we wen |
| `QzqP3DgMhgU:I01` | main | CHF | 2021-03-25 | 1 | ambiguous:1<br>E004 ambiguous: if we go and check out what we have on the chf……with the last report net positions have dropped from 14.3k net positions |
| `R1-vEPq42O8:I01` | main | CAD,JPY | 2023-07-01 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of traders……for the CAD……we went from having minus 48k net positions all the way up to h |
| `R8hzioLvs3s:I01` | main | EUR,JPY | 2023-03-23 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders and we look at the Euro we can see that in the long term the euro is getting  |
| `R8hzioLvs3s:I02` | variant | EUR,JPY | 2023-03-23 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders and we look at the Euro we can see that in the long term the euro is getting  |
| `RH8nlMYqtEo:I01` | main | GBP,NZD | 2022-04-15 | 1 | ambiguous:1<br>E004 ambiguous: check the data specifically for the pound……we went from having 2.2k net positions to having a negative minus 40k net pos |
| `RTGgZwwhx9I:I01` | main | JPY | 2026-09-15 | 1 | unmatched:1<br>E005 unmatched: if we move to the commitment of traders and we look at the data for the JPY……this data for the JPY is actually JPYUSD……n |
| `Rfudiq_mzOw:I01` | main | AUD,CAD | 2023-01-05 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……on the AUD……already with the last report we are starting to see net position |
| `Rz3-M53FYCM:I01` | main | GOLD | 2020-02-10 | 1 | unmatched:1<br>E001 unmatched: the first one is gold……what we were expecting on gold is to see banks start and take their profits……with the last report |
| `Rz3-M53FYCM:I02` | main | CAD,CHF | 2020-02-10 | 1 | ambiguous:1<br>E005 ambiguous: from a COT perspective on the CAD……they added 6k shorts and closed 9k longs……net positions went from 34k down to 18k……on |
| `S0p9d3K468M:I01` | main | AUD | 2023-03-20 | 1 | unmatched:1<br>E004 unmatched: if we check the data for the AUD what we can see is that with the last reports net positions have been increased we went |
| `TNaYVvI3zJo:I01` | main | AUD | 2024-04-22 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……with the last reports net positions once again have started getting slightly |
| `Tgq7bh2tQnw:I01` | main | JPY | 2021-11-08 | 1 | ambiguous:1<br>E004 ambiguous: from a cot perspective……we can see how lately net positions have been dropping massively we just reached minus 102k net  |
| `UBETt3Bc8S4:I01` | main | AUD,CAD | 2022-11-16 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……on the AUD we can see that with the last reports net positions have effectiv |
| `Ub6pX4DF1qw:I01` | main | AUD,CAD | 2020-12-07 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……on the aud……with the last report 6.2k long positions were closed making the net positions drop e |
| `Uee_fswCHqs:I01` | main | CAD,EUR | 2022-10-10 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……for the Euro we can see how with the last reports net positions have been gr |
| `UxRkxjd7X-0:I01` | main | NZD | 2026-07-23 | 1 | unmatched:1<br>E004 unmatched: if we check the commitment of traders……for the NZD……net positions with the last reports have been decreased massively We |
| `VMEyKWv8BDo:I01` | main | AUD | 2026-01-01 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of traders……looking at the data for the AUD we are actually already looking at AUD USD…… |
| `VjG0bAmxc-4:I01` | main | GBP | 2026-11-06 | 1 | unmatched:1<br>E004 unmatched: this is the COT data……net positions are starting to increase so yes we are still bearish we went from a minus 106k net p |
| `Vsss8GRuxJU:I01` | main | CAD | 2022-11-21 | 1 | ambiguous:1<br>E003 ambiguous: when it comes to the commitment of Traders……if we go and see what we have on the CAD we can see that lately with the las |
| `W5ko_zcvYJg:I01` | main | EUR,JPY | 2022-08-16 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of traders……for the euro we can see how with the last reports net positions have been in |
| `WoJ37UiWDRE:I01` | main | CAD | 2022-06-15 | 1 | unmatched:1<br>E004 unmatched: on the cad so to see their positioning on the cad we can see how lately net positions have been increasing we went from  |
| `XX29-ObzZtI:I01` | main | CAD,GBP | 2022-10-17 | 1 | ambiguous:1<br>E003 ambiguous: when it comes to the commitment of Traders……on the pound we can see that with the last report we went from having minus  |
| `Xsh-asU6y0E:I01` | main | CHF,GBP | 2022-05-01 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of traders……on the pound we went from having a positive net positioning of 2.2k net posi |
| `Xt3I9WVFCaQ:I01` | main | EUR,GBP | 2022-09-01 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of traders……check the data for the euro we can see how with the last reports net positio |
| `Xt3I9WVFCaQ:I02` | variant | EUR,GBP | 2022-09-01 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of traders……check the data for the euro we can see how with the last reports net positio |
| `Xz8Wh0nnLsU:I01` | main | GOLD,JPY | 2023-04-28 | 1 | unmatched:1<br>E004 unmatched:  |
| `YPXbibpeUsk:I01` | main | EUR | 2021-11-11 | 1 | unmatched:1<br>E004 unmatched: if we check the data for the euro is that lately with the last report net positions have been slowly increasing we went  |
| `YuRWewO-c_o:I02` | variant | AUD,CAD,EUR,GOLD,JPY,NZD | 2023-09-19 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `Z_YwyAUtYQk:I01` | main | AUD,JPY | 2021-04-27 | 1 | ambiguous:1<br>E005 ambiguous: from a COT perspective……on the aud net positions have been decreasing massively……from having 12.2k net positions all the |
| `ZjxSZHCGkaM:I01` | main | CHF,EUR | 2022-11-02 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……on the Euro we can see how with the last reports we went from having a negat |
| `ZzGWYZIgDmI:I01` | main | EUR,NZD | 2022-04-26 | 1 | ambiguous:1<br>E004 ambiguous: we checked the data for the euro we can see how with the last report we went from 27k to 39k net positions closing 900 s |
| `aCIuXJxE_XM:I01` | main | JPY | 2024-11-29 | 1 | unmatched:1<br>E004 unmatched: look at the data precisely for the gpy what we can see is that with the last reports net positions have been massively d |
| `aHVlLAZi6_Q:I01` | main | EUR,GBP | 2021-04-06 | 1 | ambiguous:1<br>E004 ambiguous: from our COT perspective……on the euro……net positions have been decreasing and decreasing we went from having 140.2k net  |
| `apRZPnktD-E:I01` | main | JPY | 2023-12-25 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……check the data precisely for the JPY we can see how with the last reports ne |
| `aqgegmtpWDE:I01` | main | GOLD | 2021-11-10 | 1 | unmatched:1<br>E004 unmatched: from a cot perspective……on gold is that lately net positions have been increasing we went from having 168.3k net positio |
| `auf1sEcutHg:I01` | main | CHF,JPY | 2023-01-14 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……for the CHF we can see how with the last reports the CHF has been getting st |
| `b4XtsGxQCJg:I01` | main | EUR,JPY | 2025-12-22 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders analysis……for the euro……institutions have been buying the euro aggressively we w |
| `bCtXonliiaI:I01` | main | GOLD | 2026-09-23 | 1 | unmatched:1<br>E004 unmatched: if we look at the data here for gold……net positions even though they slightly decreased with the last reports at the mom |
| `bZl1S3Lu8qc:I01` | main | JPY,NZD | 2022-12-19 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data for the NZD we can see how with the last reports we did see s |
| `bsHeXq0Lm88:I01` | main | CHF,GBP | 2022-03-21 | 1 | ambiguous:1<br>E004 ambiguous: if we check the data for the pound is that lately we have seen a decrease of the net positioning in fact we went from ha |
| `cR-2EMNtJPw:I01` | main | EUR | 2024-02-07 | 1 | unmatched:1<br>E004 unmatched: the thing we have to speak about is the commitment of Traders……this gives you an insight on what the non-commercials so  |
| `cV7jNJ9pOAw:I01` | main | EUR | 2020-06-30 | 1 | matched:1<br>E003 matched: if we check the [COT] data……on the euro/usd……currently we are sitting with 118k net positions so way more longs than sho |
| `ds4mihQ2AGM:I01` | main | CHF,EUR,GOLD | 2020-11-18 | 1 | ambiguous:1<br>E004 ambiguous: on the euro……we went from having minus 114k net positions……all the way to having way more longs than shorts……with 211k n |
| `eaG69IIQ5rU:I01` | main | JPY | 2021-06-26 | 1 | unmatched:1<br>E004 unmatched: from a COT perspective……lately net positions have dropped massively we went from having 50k net positions with 13k short |
| `fVhB5itb3N8:I01` | main | GOLD | 2021-12-22 | 1 | unmatched:1<br>E004 unmatched: if we check out the COT data……net positions have been growing we went from having 168.3k net positions with 293k longs a |
| `fvaLx_OSGJM:I01` | main | CHF | 2021-09-20 | 1 | ambiguous:1<br>E004 ambiguous: from a cot perspective……with the last report we can see 500 shorts getting added and 5.5k longs getting closed which are |
| `gEjV76RQAZI:I01` | main | CAD | 2026-07-14 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders and we look at the data for the CAD……this is CAD USD so if institutions are shor |
| `hHDOFJgdexE:I01` | main | GBP,GOLD | 2021-03-09 | 1 | unmatched:1<br>E004 unmatched:  |
| `hJY5rU1otSI:I01` | main | EUR | 2021-02-14 | 1 | unmatched:1<br>E005 unmatched: from a COT perspective……net positions have increased we went from having 137k net positions to having 140.2k net positio |
| `i0obul0-TtM:I01` | main | GOLD | 2021-11-03 | 1 | matched:1<br>E003 matched: from a COT perspective……lately with the last reports net positions have been increasing we went from having 168.3k net p |
| `iOKisx9xf0c:I01` | main | CAD,GBP,GOLD | 2022-11-27 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……for the pound we can see how with the last reports we have seen an increase  |
| `iUI8WaMdFEw:I01` | main | CAD,JPY | 2026-09-29 | 1 | ambiguous:1<br>E004 ambiguous: if we move to the commitment of traders and we look at the data for the CAD we can see that institutions have been in fa |
| `iaJPcxRQoiI:I01` | main | JPY | 2026-07-20 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders we can see how in the very long term we went from a very positive net positionin |
| `iieiBm4PyyU:I01` | main | JPY | 2026-08-23 | 1 | ambiguous:1<br>E004 ambiguous: if we're looking at the data for the JPY we have to keep in mind that this is already JPYUSD so if institutions are incr |
| `jINlXagXlOk:I01` | main | EUR | 2021-05-13 | 1 | unmatched:1<br>E004 unmatched: from a COT perspective……with the last reports net positions have been increasing if we look at the short term going from |
| `jNwl1bhSqO8:I01` | main | GOLD | 2026-10-30 | 1 | unmatched:1<br>E004 unmatched: if we look at this smart money is that with the last reports net positions have been decreased……from around 230.3k net p |
| `k8RDNt8NoTI:I01` | main | GOLD | 2026-06-11 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders and we look at the data for gold……the net positions with the last report have gr |
| `kA-9j1Dd6r8:I01` | main | GOLD | 2026-09-16 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `klxX91-zBvM:I01` | main | GOLD | 2026-11-05 | 1 | unmatched:1<br>E006 unmatched: if we look at the smart money we are of course in the long term very much to the bullish side we have 223.7k longs compa |
| `kuHkTK7hqS8:I01` | main | EUR,JPY | 2025-12-03 | 1 | unmatched:1<br>E005 unmatched: if we look at the commitment of traders……on the euro institutions have been longing the euro aggressively we went from 1 |
| `kw72HM406As:I01` | main | CAD,GOLD | 2021-03-24 | 1 | unmatched:1<br>E004 unmatched: on the cad lately hedge funds have been decreasing their net positions in fact we went from having 15.3k net positions a |
| `m3k2qMdPkp4:I01` | main | AUD,CAD | 2022-11-28 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data for the AUD……we went from having minus 51k net positions all  |
| `mGlM1dHxDns:I01` | main | EUR | 2026-08-25 | 1 | unmatched:1<br>E004 unmatched: if we are looking at the data for the euro……with the last reports net positions have been growing we went from minus 72K |
| `nQjPX0-mM0Y:I01` | main | CAD | 2022-07-24 | 1 | unmatched:1<br>E004 unmatched: check the data for the cad specifically what we can see is that lately net positions have been declining we went from ha |
| `nWaST6z2h3w:I01` | main | AUD,EUR | 2022-01-23 | 1 | unmatched:1<br>E004 unmatched: take your fibonacci from the low to the high of the impulse and in this case we can see how we have the 0.382 and 50% li |
| `ndcFi9OLcbU:I01` | main | NZD | 2026-09-03 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders and we look at the data for the NZD……net positions with the last reports have be |
| `nucSVEeB4AA:I01` | main | JPY | 2026-06-24 | 1 | unmatched:1<br>E004 unmatched: if we look at the commitment of traders……we are looking at the data for JPYUSD So if institutions are shorting JPYUSD th |
| `oB2q4mSp26I:I01` | main | CAD,CHF | 2023-06-04 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……for the CAD……in the long term they have been massively decreased we went fro |
| `oh2Co4rymPE:I01` | main | EUR | 2020-06-10 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `oh2Co4rymPE:I02` | variant | EUR | 2020-06-10 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `os0luw3kOJU:I01` | main | GBP,JPY | 2022-04-24 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of traders……for the pound we can see how lately indeed net positions got decreased we we |
| `p8hSY5oIIPE:I01` | main | AUD,CHF | 2021-11-05 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……lately net positions have been increasing we went from having minus 89.9k net positions up to ha |
| `pz6dmApFiAc:I01` | main | EUR,NZD | 2022-03-30 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the COT data……for the euro……went from having 64k to having 18.7k net positions……however with the last r |
| `qJfUS5zvtzY:I01` | main | EUR | 2021-11-07 | 1 | unmatched:1<br>E004 unmatched: from a [COT] perspective……net positions have been dropping lately in fact we went from having 26.3 k net positions so fr |
| `r0-lcrT_Exw:I01` | main | EUR | 2026-11-08 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `r8geOlqHzN4:I01` | main | AUD,EUR | 2021-07-06 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……hedge funds have finally started adding once again longs on the euro in fact lately we can see h |
| `rPxGwPZAMn0:I01` | main | EUR,GBP | 2022-06-06 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……check the data for the euro we can see how lately net positions have been growing we went from a |
| `rkJ91498RfM:I01` | main | CHF | 2022-10-08 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data for the CHF……with the last reports net positions have been de |
| `rkJ91498RfM:I02` | variant | CHF | 2022-10-08 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data for the CHF……with the last reports net positions have been de |
| `rm4onboZgVE:I01` | main | CAD | 2022-12-17 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……if we check the data for the CAD what we can see is that with the last repor |
| `roEPMK1kbzU:I01` | main | GOLD | 2026-11-03 | 1 | unmatched:1<br>E004 unmatched: net positions have been massively decreased right we went from having essentially 26k net positions all the way down to  |
| `s2vV0CZE7oc:I01` | main | AUD,EUR | 2023-06-03 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……for the Euro we can see how in the long term net positions have been increas |
| `s8mjN2QKu9s:I01` | main | AUD,CHF | 2020-10-27 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……on the aud……with the last report we haven't seen any proper shorting we actually have seen 5.6k  |
| `sQlk0wTiuW4:I01` | main | GOLD | 2026-09-09 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `sQlk0wTiuW4:I02` | variant | GOLD | 2026-09-09 | 0 | 無可安全標註的縮放數字段<br>未逐數字核對 |
| `tJt_Lb-N-sA:I01` | main | GOLD | 2020-02-06 | 1 | ambiguous:1<br>E001 ambiguous: let's start with gold……overall the market has hit the 0.382 fibonacci retracement and we want to see the market go a lit |
| `tJt_Lb-N-sA:I02` | main | GBP | 2020-02-06 | 1 | unmatched:1<br>E004 unmatched: at the moment everything is bearish on gbp/usd but I don't want to be looking at a short at the moment on gbp/usd……becau |
| `tUZWV82LQ_s:I01` | main | EUR | 2020-05-19 | 1 | unmatched:1<br>E002 unmatched: from a COT perspective……net positions have been greatly increasing we went from minus 114k all the way up to 78k net pos |
| `ujwEQ_yNJYY:I01` | main | CAD | 2026-09-27 | 1 | ambiguous:1<br>E003 ambiguous: if we're looking at the data for the CAD this is CAD against the USD So this means that if institutions are longing the  |
| `vPBoCCMP3b4:I01` | main | GBP,JPY | 2022-12-20 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data for the pound we can see how with the last report we went fro |
| `vUKximNKyO8:I01` | main | AUD | 2023-10-18 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……for the AUD……with the last reports net positions have been increasing we wen |
| `w098MFtI0pk:I01` | main | JPY | 2023-04-07 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data precisely for the JPY what we can see is that with the last r |
| `w3XdnIklhM4:I01` | main | GOLD,JPY,NZD | 2020-05-25 | 1 | ambiguous:1<br>E003 ambiguous: from a COT perspective……on the JPY we can clearly see that with the last report hedge funds have closed a lot of long po |
| `xSTDRrkuP1Y:I01` | main | EUR | 2022-01-10 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……net positions have been increasing lately in fact we can also see how with the last report 2.4k  |
| `xrrx1D81TJo:I01` | main | JPY | 2026-05-13 | 1 | unmatched:1<br>E004 unmatched: if we move to the commitment of traders analysis……the data here is already reported for the JPY……since the data is for J |
| `xytBZD5NhQI:I01` | main | CAD | 2023-04-20 | 1 | ambiguous:1<br>E004 ambiguous: if we're tracking the data for the CAD we are actually already checking CAD USD……reverse everything therefore we are alr |
| `y1C7hIJ_8JQ:I01` | main | EUR,NZD | 2022-04-07 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the COT data……for the euro……in the short term we are seeing an increase of the net positions and in gen |
| `yTXDg5c1R6A:I01` | main | CAD,CHF,EUR,GBP,JPY,NZD | 2021-10-19 | 1 | ambiguous:1<br>E004 ambiguous: from a COT perspective……on the NZD however we are seeing already with two reports in a row that thousands of shorts are  |
| `yqavZ51T3WQ:I01` | main | CHF | 2023-05-29 | 1 | ambiguous:1<br>E004 ambiguous: when it comes to the commitment of Traders……check the data precisely for the CHF……all currencies on the spot are traded  |
| `z6JhopCTST4:I01` | main | GOLD | 2020-02-01 | 1 | ambiguous:1<br>E001 ambiguous: let's start the analysis from gold……from a weekly perspective we are at a very major high……from a COT perspective……we ar |
| `z6JhopCTST4:I02` | main | CHF,EUR | 2020-02-01 | 1 | unmatched:1<br>E002 unmatched: the other pair I want to speak about today is euro CHF……from a weekly perspective……the market has created this overexten |
| `z6JhopCTST4:I03` | main | JPY,NZD | 2020-02-01 | 1 | ambiguous:1<br>E004 ambiguous: another pair that I want to speak about is NZD JPY……from a weekly perspective we have this M formation……expect the marke |
| `z6JhopCTST4:I04` | main | GBP | 2020-02-01 | 1 | unmatched:1<br>E005 unmatched: the last pair I want to speak about is gbp/usd……we were waiting for the fake breakout here and close back above this tre |
| `zUZlXIw4KiQ:I01` | main | AUD | 2023-12-08 | 1 | unmatched:1<br>E004 unmatched: when it comes to the commitment of Traders……check the data for AUD we can see how with the last reports net positions ha |

## 額外來源對照

- `08aFw0G70N8:I01`：作者 EUR 223.4k long / 228k short 加多週變化沒有匹配為單一數列。最近 gross pair 為 217,653/228,488（2022-09-13，Legacy combined，偏差 6,235）；2026-07-07 Legacy futures-only 的 long 為 223,430，但 short 是 239,657，且變化方向不一致。這是 COT holdings 對照，未作任何行情推斷。重現腳本與結果 SHA 見 JSON。
