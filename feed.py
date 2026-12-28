import math, os, time, threading
from datetime import datetime, timezone
from decimal import Decimal as D
from db import SYMBOLS
from strategy import Bar, PERIODS


def utc(t):
    return datetime.fromtimestamp(t, timezone.utc)


def iso(t):
    return utc(t).isoformat().replace("+00:00", "Z")


def dec(v):
    return D(str(v))


def wire(b):
    return dict(
        time=b.t,
        open=str(b.o),
        high=str(b.h),
        low=str(b.l),
        close=str(b.c),
        closed=b.closed,
    )


def synthetic(k, t):
    i = list(SYMBOLS).index(k)
    unit = D([".00001", ".00001", ".1", ".1"][i])
    base = D(["1.084", "1.272", "20980", "6040"][i])

    def price(x):
        n = x / 900 + i * 47
        return base + unit * round(
            270 * math.sin(n * 0.076)
            + 85 * math.sin(n * 0.39)
            + 52 * math.sin(n * 2.12)
            + 27 * math.sin(n * 9)
        )

    return price(t)


def mockbar(k, t, now, seconds=900):
    prices = [synthetic(k, x) for x in range(t, min(now, t + seconds) + 1, 30)] + [
        synthetic(k, min(now, t + seconds))
    ]
    return Bar(
        t, prices[0], max(prices), min(prices), prices[-1], t + seconds <= now, seconds
    )


class Feed:
    def __init__(self):
        self.mode = os.getenv("MARKET_DATA_MODE", "mock")
        if self.mode not in ("mt5", "mock"):
            raise ValueError("Invalid market mode")
        self.offset = (
            int(os.getenv("MT5_UTC_OFFSET_MINUTES", "0")) * 60
            if self.mode == "mt5"
            else 0
        )
        self.bars = {}
        self.minute_bars = {}
        self.quotes = {}
        self.info = {}
        self.ticks = {}
        self.lock = threading.RLock()
        self.mt = None

    def connect(self):
        import MetaTrader5 as m

        path = os.getenv("MT5_TERMINAL_PATH")
        if not m.initialize(*([path] if path else []), timeout=5000):
            raise ConnectionError
        self.mt = m

    def series(self, timeframe):
        return {"M15": self.bars, "M1": self.minute_bars}[timeframe]

    def load_bars(self, k, sym, timeframe, now, stamp):
        seconds = PERIODS[timeframe]
        start = now // seconds * seconds
        old = self.series(timeframe).get(k, [])
        if not self.mt:
            bars = (
                old[:-1]
                if old and old[-1].t == start
                else [
                    mockbar(k, t, now, seconds)
                    for t in range(start - 300 * seconds, start, seconds)
                ]
            )
            return bars + [mockbar(k, start, now, seconds)]
        period = self.mt.TIMEFRAME_M1 if timeframe == "M1" else self.mt.TIMEFRAME_M15
        count = (
            1024
            if not old
            or start - old[-1].t > 2 * seconds
            and stamp > old[-1].t + seconds
            else 3
        )
        rates = self.mt.copy_rates_from_pos(sym, period, 0, count)
        if rates is None or not len(rates):
            raise LookupError
        fresh = [
            Bar(
                int(r["time"]) - self.offset,
                *[dec(r[x]) for x in ("open", "high", "low", "close")],
                int(r["time"]) - self.offset + seconds <= min(stamp, now),
                seconds,
            )
            for r in rates
        ]
        return ([b for b in old if b.t < fresh[0].t] + fresh)[-1024:]

    def refresh(self):
        with self.lock:
            now = int(time.time())
            start = now // 900 * 900
            if self.mode == "mt5":
                if not self.mt or not getattr(
                    self.mt.terminal_info(), "connected", False
                ):
                    self.connect()
                if not getattr(self.mt.terminal_info(), "connected", False):
                    raise ConnectionError
            for k, sym in SYMBOLS.items():
                try:
                    if not self.mt:
                        digits = 5 if k.endswith("USD") else 1
                        bid = synthetic(k, now)
                        ask = bid + D(10) ** -digits * 12
                        stamp = now
                        size = D(10) ** -digits
                    else:
                        m = self.mt
                        if not m.symbol_select(sym, True):
                            raise LookupError
                        meta = m.symbol_info(sym)
                        q = m.symbol_info_tick(sym)
                        now = int(time.time())
                        start = now // 900 * 900
                        digits = meta.digits
                        size = meta.trade_tick_size
                        bid, ask, stamp = dec(q.bid), dec(q.ask), q.time - self.offset
                        if meta.chart_mode != 0:
                            raise LookupError
                        cursor = self.ticks.get(k, [])
                        rows = m.copy_ticks_range(
                            sym,
                            utc(
                                self.offset
                                + max(
                                    start - 900,
                                    cursor[-1][0] - 1 if cursor else start - 900,
                                )
                            ),
                            utc(now + 1 + self.offset),
                            m.COPY_TICKS_ALL,
                        )
                        if rows is not None and len(rows):
                            batch = [
                                (
                                    (int(x["time_msc"]) - self.offset * 1000) / 1000,
                                    dec(x["bid"]),
                                    dec(x["ask"]),
                                )
                                for x in rows
                            ]
                            self.ticks[k] = (
                                [x for x in cursor if start - 900 <= x[0] < batch[0][0]]
                                + batch
                            )[-50000:]
                    self.info[k] = dict(
                        symbol=k, broker_symbol=sym, digits=digits, tick_size=str(size)
                    )
                    for tf in PERIODS:
                        try:
                            self.series(tf)[k] = self.load_bars(k, sym, tf, now, stamp)
                        except (ValueError, LookupError):
                            self.series(tf).pop(k, None)
                    self.quotes[k] = dict(
                        bid=str(bid),
                        ask=str(ask),
                        time=iso(stamp),
                        status="FRESH" if 0 <= now - stamp <= 90 else "STALE",
                    )
                except Exception:
                    self.quotes[k] = {"status": "UNAVAILABLE"}

    def history(self, k, b, until):
        if not self.mt:
            return [
                (
                    t,
                    synthetic(k, t),
                    synthetic(k, t) + D(self.info[k]["tick_size"]) * 12,
                )
                for t in range(b.t, min(int(until) + 1, b.t + b.seconds), 30)
            ]
        cached = self.ticks.get(k, [])
        if cached and cached[0][0] <= b.t and cached[-1][0] >= until - 1:
            rows = [
                r for r in cached if b.t <= r[0] < min(until + 0.001, b.t + b.seconds)
            ]
        else:
            data = self.mt.copy_ticks_range(
                SYMBOLS[k],
                utc(b.t + self.offset),
                utc(self.offset + min(until, b.t + b.seconds - 0.001)),
                self.mt.COPY_TICKS_ALL,
            )
            if data is None:
                return None
            rows = [
                (
                    (int(x["time_msc"]) - self.offset * 1000) / 1000,
                    dec(x["bid"]),
                    dec(x["ask"]),
                )
                for x in data
            ]
        if not rows or any(min(x[1:]) <= 0 for x in rows):
            return None
        if (
            b.closed
            and until >= b.t + b.seconds
            and (min(x[1] for x in rows) != b.l or max(x[1] for x in rows) != b.h)
        ):
            return None
        return rows


feed = Feed()
