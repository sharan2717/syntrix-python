# Charts (M15) and Asterix (M1) decision table

| Stage | BUY | SELL |
|---|---|---|
| Completed reference | SL low, CL high | SL high, CL low |
| Spread in price units | subtract from raw SL and TP | add to raw SL and TP |
| SL breach | price at or below effective SL | price at or above effective SL |
| Reset on verified breached close | SL low, CL high | SL high, CL low |
| Confirm at verified close | close above open and CL | close below open and CL |
| TP touch | at or above effective TP | at or below effective TP |

Evaluate from reference close. Expiry is exclusive. A pre-confirmation TP terminates even during a pending reset. Latch SL once, reset only at close and never confirm that bar. Preserve signed manual offset or reapply configured spread once per reset. After confirmation freeze levels. First reliable SL or TP touch invalidates. Unknown order requires review. A linked manual entry ends monitoring. Terminal setups cannot restart.

CHART uses bid-chart OHLC for these instruments. EXIT uses historical BUY bid or SELL ask for touches. Candle color and CL remain chart-based. Default timezone is Asia/Kolkata. Storage and decisions use UTC. Monitoring confirmation rate divides currently recorded confirmations by all setups, including drafts. Time to confirm starts at reference close. Journal wins divide positive closed trades by all closed trades in the same currency. Profit factor divides gross gains by absolute losses. Realized R sums net divided by positive planned risk where supplied. No capital curve is inferred from an incomplete journal.

Each setup uses its own fixed candle interval. M1 closes 60 seconds after the reference open and M15 closes 900 seconds after it. The same confirmation, touch, expiry and replay logic applies.
