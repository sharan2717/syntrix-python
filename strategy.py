"""Pure M1/M15 reducer. All timestamps are UTC seconds, all prices Decimal."""

from itertools import groupby
from dataclasses import dataclass, field
from decimal import Decimal as D

PERIODS = {"M15": 900, "M1": 60}
FINAL = {"INVALIDATED", "EXPIRED", "CANCELLED", "MANUALLY_ENTERED", "DELETED"}


@dataclass(frozen=True)
class Bar:
    t: int
    o: D
    h: D
    l: D
    c: D
    closed: bool = True
    seconds: int = 900

    def __post_init__(self):
        if (
            self.seconds not in PERIODS.values()
            or self.t % self.seconds
            or not 0 < self.l <= min(self.o, self.c) <= max(self.o, self.c) <= self.h
        ):
            raise ValueError("Invalid candle or timeframe")


@dataclass(frozen=True)
class Rules:
    side: str
    sl: D | None = None
    cl: D | None = None
    tp: D | None = None
    spread: D = D(0)
    offset: D | None = None
    target: D | None = None
    expiry: int | None = None
    basis: str = "CHART"
    adjust_buy: int = -1
    adjust_sell: int = 1


@dataclass
class Engine:
    ref: Bar
    rules: Rules
    state: str = "MONITORING"
    events: list = field(default_factory=list)
    latch: int | None = None
    resets: int = 0
    confirmed: int | None = None
    reason: str | None = None

    def __post_init__(self):
        r = self.rules
        if not self.ref.closed or r.side not in ("BUY", "SELL") or r.spread < 0:
            raise ValueError("Invalid reference or direction")
        self.buy = r.side == "BUY"
        self.sign = 1 if self.buy else -1
        self.raw = (
            r.sl if r.sl is not None else (self.ref.l if self.buy else self.ref.h)
        )
        self.cl = r.cl if r.cl is not None else (self.ref.h if self.buy else self.ref.l)
        adj = r.spread * (r.adjust_buy if self.buy else r.adjust_sell)
        self.offset = r.offset if r.offset is not None else adj
        self.tp = (
            r.target
            if r.target is not None
            else (r.tp + adj if r.tp is not None else None)
        )
        self.next = self.ref.t + self.ref.seconds
        if (
            min(self.raw, self.sl, self.cl) <= 0
            or (self.cl - self.sl) * self.sign <= 0
            or (self.cl - self.raw) * self.sign <= 0
            or (
                self.tp is not None
                and (self.tp <= 0 or (self.tp - self.cl) * self.sign <= 0)
            )
        ):
            raise ValueError("Check SL, CL and target direction")
        if r.expiry is not None and r.expiry <= self.next:
            raise ValueError("Expiry must follow reference close")

    @property
    def sl(self):
        return self.raw + self.offset

    def levels(self):
        return dict(
            raw_sl=str(self.raw),
            effective_sl=str(self.sl),
            cl=str(self.cl),
            effective_tp=str(self.tp) if self.tp is not None else None,
            reset_count=self.resets,
        )

    def emit(self, state, when, reason, bar=None):
        prior = self.state
        self.state = state
        self.reason = reason
        self.events.append(
            dict(
                state=state,
                prior=prior,
                at=when,
                reason=reason,
                candle=bar,
                **self.levels(),
            )
        )

    @property
    def stopped(self):
        return self.state in FINAL or self.state == "REQUIRES_REVIEW"

    def clock(self, t):
        if not self.stopped and self.rules.expiry and t >= self.rules.expiry:
            self.emit("EXPIRED", self.rules.expiry, "EXPIRED")

    def touch(self, t, low, high, bar=None):
        self.clock(t)
        if self.stopped or t < self.next:
            return
        stop = low <= self.sl if self.buy else high >= self.sl
        target = self.tp is not None and (
            high >= self.tp if self.buy else low <= self.tp
        )
        if self.confirmed and stop and target:
            self.emit("REQUIRES_REVIEW", t, "AMBIGUOUS_TOUCH_ORDER", bar)
        elif target:
            self.emit(
                "INVALIDATED",
                t,
                "TP_AFTER_CONFIRMATION" if self.confirmed else "TP_BEFORE_CONFIRMATION",
                bar,
            )
        elif stop and self.confirmed:
            self.emit("INVALIDATED", t, "SL_AFTER_CONFIRMATION", bar)
        elif stop and self.latch is None:
            self.latch = int(t // self.ref.seconds) * self.ref.seconds
            self.emit("SL_BREACH_DETECTED", t, "BREACH_OBSERVED", bar)

    def step(self, b, ticks=None, cutoff=None, observed_at=None):
        """ticks is a complete ordered list of (time, basis price) or None."""
        if self.stopped or b.t < self.next:
            return
        if b.seconds != self.ref.seconds:
            raise ValueError("Mismatched candle timeframe")
        if b.t != self.next:
            self.emit("REQUIRES_REVIEW", self.next, "HISTORY_MISSING")
            return
        end = b.t + b.seconds
        limit = min(end, self.rules.expiry or end, cutoff or end)
        partial = not b.closed and observed_at is not None and observed_at < limit
        if ticks is None and (
            self.rules.basis != "CHART" or (limit < end and not partial)
        ):
            self.emit("REQUIRES_REVIEW", b.t, "TICK_HISTORY_REQUIRED")
            return
        if ticks is not None:
            for t, group in groupby(ticks, key=lambda x: x[0]):
                if t >= limit:
                    break
                prices = [p for _, p in group]
                self.touch(t, min(prices), max(prices))
                if self.stopped:
                    return
        if limit < end and not partial:
            self.clock(limit)
            return
        if self.rules.basis == "CHART":
            self.touch(end - 0.001 if b.closed else (observed_at or b.t), b.l, b.h, b)
        if self.stopped or not b.closed:
            return
        self.clock(end)
        if self.stopped:
            return
        self.next = end
        if self.confirmed:
            return
        if self.latch is not None:
            self.raw, self.cl = (b.l, b.h) if self.buy else (b.h, b.l)
            self.latch = None
            self.resets += 1
            self.emit("MONITORING", end, "LEVELS_RESET", b)
        elif (b.c - b.o) * self.sign > 0 and (b.c - self.cl) * self.sign > 0:
            self.confirmed = end
            self.emit("CONFIRMED", end, "CONFIRMED", b)


REGISTRY = {f"candle_confirmation_{tf.lower()}": Engine for tf in PERIODS}
