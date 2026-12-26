from monitor import Strict, D, Literal, Field
from feed import feed, dec
from db import SYMBOLS
from fastapi import HTTPException


class Risk(Strict):
    symbol: str
    direction: Literal["BUY", "SELL"]
    mode: Literal["FIXED", "BALANCE", "EQUITY"]
    amount: D = Field(gt=0)
    capital: D | None = Field(None, gt=0)
    entry: D | None = Field(None, gt=0)
    sl: D = Field(gt=0)
    tp: D | None = Field(None, gt=0)


def estimate(r):
    q = feed.quotes.get(r.symbol, {})
    if q.get("status") != "FRESH":
        raise HTTPException(503, "Fresh quote required")
    buy = r.direction == "BUY"
    entry = r.entry or D(q["ask" if buy else "bid"])
    if (
        (entry - r.sl) * (1 if buy else -1) <= 0
        or r.tp
        and (r.tp - entry) * (1 if buy else -1) <= 0
    ):
        raise ValueError("Check entry, SL and TP")
    m = feed.mt
    capital = r.capital
    currency = "USD"
    if m:
        sym = SYMBOLS[r.symbol]
        meta = m.symbol_info(sym)
        account = m.account_info()
        if not meta or not account:
            raise HTTPException(503, "Account unavailable")
        currency = account.currency
        if not capital and r.mode != "FIXED":
            capital = dec(getattr(account, r.mode.lower()))
        step, minimum, maximum = map(
            dec, [meta.volume_step, meta.volume_min, meta.volume_max]
        )

        def profit(p):
            v = m.order_calc_profit(
                m.ORDER_TYPE_BUY if buy else m.ORDER_TYPE_SELL,
                sym,
                1.0,
                float(entry),
                float(p),
            )
            if v is None:
                raise HTTPException(503, "Calculation unavailable")
            return abs(dec(v))
    else:
        step = minimum = D(".01")
        maximum = D(100)

        def profit(p):
            return abs(entry - p) * (100000 if r.symbol.endswith("USD") else 1)

    if r.mode != "FIXED" and (not capital or r.amount > 100):
        raise ValueError("Check capital and percentage")
    budget = r.amount if r.mode == "FIXED" else capital * r.amount / 100
    loss = profit(r.sl)
    if min(loss, step) <= 0:
        raise ValueError("Missing contract metadata")
    lots = (min(maximum, budget / loss) // step) * step
    if lots < minimum:
        raise ValueError("Below minimum volume")
    return dict(
        currency=currency,
        entry=str(entry),
        budget=str(budget),
        lots=str(lots),
        distance=str(abs(entry - r.sl)),
        loss=str(loss * lots),
        reward=str(profit(r.tp) * lots) if r.tp else None,
        rr=str(round(profit(r.tp) / loss, 2)) if r.tp else None,
    )
