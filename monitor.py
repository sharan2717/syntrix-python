from datetime import datetime, timezone
from decimal import Decimal as D
import time, threading, logging

logger = logging.getLogger("syntrix")
from typing import Literal
from pydantic import model_validator, BaseModel, ConfigDict, AwareDatetime, Field
from fastapi import HTTPException
from sqlalchemy import select
from db import SLUGS, Setup, Session, Event, Config, now
from feed import feed, utc, iso, wire
from strategy import Rules, Bar, REGISTRY, FINAL, PERIODS

lock = threading.RLock()
health = {"mode": feed.mode, "worker": False, "db": False, "last_poll": None}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Settings(Strict):
    manual_sl: D | None = Field(None, gt=0)
    manual_cl: D | None = Field(None, gt=0)
    tp: D | None = Field(None, gt=0)
    spread: D = Field(D(0), ge=0)
    effective_sl: D | None = Field(None, gt=0)
    effective_tp: D | None = Field(None, gt=0)
    expires_at: AwareDatetime | None = None
    price_basis: Literal["CHART", "EXIT"] = "CHART"


class Draft(Settings):
    symbol: str
    direction: Literal["BUY", "SELL"]
    reference_open_at: AwareDatetime
    timeframe: Literal["M15", "M1"] = "M15"
    strategy_key: (
        Literal["candle_confirmation_m15", "candle_confirmation_m1"] | None
    ) = None

    @model_validator(mode="after")
    def strategy_for_period(self):
        expected = "candle_confirmation_" + self.timeframe.lower()
        if self.strategy_key and self.strategy_key != expected:
            raise ValueError("Strategy and timeframe must match")
        self.strategy_key = expected
        return self


class Edit(Settings):
    revision: int


def stamp(dt):
    return (
        dt.replace(tzinfo=timezone.utc).timestamp()
        if dt.tzinfo is None
        else dt.timestamp()
    )


def make(d, ref):
    raw = d.manual_sl or (ref.l if d.direction == "BUY" else ref.h)
    return REGISTRY[d.strategy_key](
        ref,
        Rules(
            d.direction,
            d.manual_sl,
            d.manual_cl,
            d.tp,
            d.spread,
            d.effective_sl - raw if d.effective_sl else None,
            d.effective_tp,
            stamp(d.expires_at) if d.expires_at else None,
            d.price_basis,
        ),
    )


def reference(d):
    b = next(
        (
            x
            for x in feed.series(d.timeframe).get(d.symbol, [])
            if x.t == d.reference_open_at.timestamp()
        ),
        None,
    )
    if not b or not b.closed:
        raise HTTPException(
            422, f"Select a completed {d.timeframe} candle within loaded history"
        )
    tick = D(feed.info[d.symbol]["tick_size"])
    prices = [d.manual_sl, d.manual_cl, d.tp, d.effective_sl, d.effective_tp, d.spread]
    if tick <= 0 or any(v is not None and (v >= D("1e12") or v % tick) for v in prices):
        raise ValueError(f"Use broker price increments of {tick}")
    make(d, b)
    return b


def replay(s, cutoff=None, resume=False):
    d = Draft.model_validate(s.config)
    bars = feed.series(d.timeframe).get(s.symbol, [])
    seconds = PERIODS[d.timeframe]
    r = s.checkpoint["reference"]
    e = make(
        d,
        Bar(
            r["time"],
            *[D(r[x]) for x in ["open", "high", "low", "close"]],
            seconds=seconds,
        ),
    )
    if resume and "next" in s.checkpoint:
        e.next = s.checkpoint["next"]
        e.latch = s.checkpoint.get("latch")
        e.raw, e.cl, e.resets = s.raw_sl, s.cl, s.reset_count
        e.state, e.reason = s.state, s.reason
        e.confirmed = stamp(s.confirmed_at) if s.confirmed_at else None
    now_t = time.time()
    for b in bars:
        if b.t < e.next:
            continue
        if e.stopped or cutoff and b.t >= cutoff:
            break
        boundary = min(cutoff or float("inf"), e.rules.expiry or float("inf"))
        until = min(now_t, b.t + seconds, boundary)
        ticks = None
        need = (
            e.rules.basis != "CHART"
            or boundary < b.t + seconds
            and boundary <= now_t
            or (
                e.confirmed
                and e.tp
                and b.h >= max(e.sl, e.tp)
                and b.l <= min(e.sl, e.tp)
            )
        )
        if need or not b.closed and feed.mt:
            raw = feed.history(s.symbol, b, until)
            if raw:
                ticks = [
                    (t, ask if e.rules.basis == "EXIT" and not e.buy else bid)
                    for t, bid, ask in raw
                ]
        e.step(b, ticks, cutoff, now_t)
    if not e.stopped:
        if not bars or bars[-1].t < e.next and e.next + seconds < (cutoff or now_t):
            e.emit("REQUIRES_REVIEW", e.next, "HISTORY_MISSING")
        else:
            e.clock(cutoff or now_t)
    return e


def record(db, s, reason, source="USER", at=None, payload=None, key=None):
    db.add(
        Event(
            workspace=s.workspace,
            setup_id=s.id,
            config_version=s.config_version,
            reason=reason,
            source=source,
            occurred_at=utc(at) if at else now(),
            dedup_key=f"{s.id}:{s.config_version}:{key or reason}",
            payload=payload or {},
        )
    )


def configure(db, s, d):
    ref = reference(d)
    e = make(d, ref)
    s.config = d.model_dump(mode="json")
    s.checkpoint = {"reference": wire(ref), "count": 0, "mode": feed.mode}
    s.expires_at = d.expires_at
    for k, v in e.levels().items():
        setattr(s, k, D(v) if isinstance(v, str) else v)
    db.flush()
    db.add(Config(setup_id=s.id, version=s.config_version, data=s.config))
    record(
        db,
        s,
        "CREATED" if s.config_version == 1 else "SETTINGS_CHANGED",
        payload=s.checkpoint,
    )


def update(db, s, source="LIVE"):
    if s.checkpoint.get("mode", "mock") != feed.mode:
        s.state = "REQUIRES_REVIEW"
        s.reason = "FEED_CHANGED"
        s.revision += 1
        record(db, s, s.reason, "REPLAY")
        return
    e = replay(s, resume=source != "REPLAY")
    n = s.checkpoint.get("count", 0)
    if source == "LIVE" and s.state == "REQUIRES_REVIEW":
        return
    if source != "REPLAY" and not e.events:
        if e.next != s.checkpoint.get("next"):
            s.checkpoint = {**s.checkpoint, "next": e.next}
        return
    if source == "REPLAY":
        record(db, s, "REPLAYING_HISTORY", source)
    for i, x in enumerate(e.events, n):
        payload = {**x, "candle": wire(x["candle"]) if x["candle"] else None}
        origin = (
            "REPLAY" if source == "RECOVERY" or x["at"] < time.time() - 10 else source
        )
        record(db, s, x["reason"], origin, x["at"], payload, str(i) + "-" + x["reason"])
    s.state = e.state
    s.reason = e.reason
    s.confirmed_at = utc(e.confirmed) if e.confirmed else None
    s.checkpoint = {
        **s.checkpoint,
        "count": n + len(e.events),
        "next": e.next,
        "latch": e.latch,
    }
    for k, v in e.levels().items():
        setattr(s, k, D(v) if isinstance(v, str) else v)
    s.revision += 1
    if source == "REPLAY":
        record(db, s, "REPLAY_COMPLETE", source, payload={"state": s.state})


healthy_symbols = set()


def poll():
    with lock:
        try:
            feed.refresh()
            health["last_poll"] = iso(time.time())
            health["worker"] = True
        except Exception as exc:
            logger.warning("Feed unavailable (%s)", type(exc).__name__)
            health["worker"] = False
            for q in feed.quotes.values():
                q["status"] = "DISCONNECTED"
        fresh = {k for k, q in feed.quotes.items() if q.get("status") == "FRESH"}
        try:
            with Session.begin() as db:
                for s in db.scalars(
                    select(Setup).where(
                        Setup.workspace.in_(SLUGS),
                        ~Setup.state.in_(FINAL | {"CREATED", "REQUIRES_REVIEW"}),
                    )
                ):
                    if feed.quotes.get(s.symbol, {}).get(
                        "status"
                    ) == "FRESH" and feed.series(s.config.get("timeframe", "M15")).get(
                        s.symbol
                    ):
                        update(
                            db, s, "LIVE" if s.symbol in healthy_symbols else "RECOVERY"
                        )
                    elif s.expires_at and stamp(s.expires_at) <= time.time():
                        s.state = "REQUIRES_REVIEW"
                        s.reason = "EXPIRY_DURING_OUTAGE"
                        s.revision += 1
                        record(db, s, s.reason, "LIVE")
            healthy_symbols.clear()
            healthy_symbols.update(fresh)
            health["db"] = True
        except Exception as exc:
            logger.error("Monitoring transaction failed (%s)", type(exc).__name__)
            healthy_symbols.clear()
            health["db"] = False
