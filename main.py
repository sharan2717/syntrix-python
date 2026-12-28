import asyncio, os, threading, time, csv, io, logging
from logging.handlers import RotatingFileHandler
from collections import Counter
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from fastapi import (
    FastAPI,
    WebSocket,
    WebSocketDisconnect,
    HTTPException,
    Header,
    Depends,
    Query,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from sqlalchemy import select, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session as DB
from sqlalchemy.orm.exc import StaleDataError
from db import (
    JournalImage,
    Session,
    Setup,
    Journal,
    Audit,
    Event,
    Workspace,
    Pref,
    SYMBOLS,
    SLUGS,
)
from feed import feed, iso, wire, utc
from monitor import (
    Draft,
    Edit,
    Strict,
    Field,
    Literal,
    D,
    AwareDatetime,
    health,
    lock,
    poll,
    configure,
    record,
    replay,
    update,
    FINAL,
    stamp,
)
from risk import Risk, estimate
from strategy import PERIODS


def worker(stop):
    while not stop.wait(1 if health["worker"] else 5):
        poll()


@asynccontextmanager
async def lifespan(app):
    logger = logging.getLogger("syntrix")
    handler = RotatingFileHandler(
        "syntrix.log", maxBytes=1000000, backupCount=3, delay=True
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    await asyncio.to_thread(poll)
    stop = threading.Event()
    th = threading.Thread(target=worker, args=(stop,), daemon=True)
    th.start()
    yield
    stop.set()
    await asyncio.to_thread(th.join, 10)
    logger.removeHandler(handler)
    handler.close()
    if feed.mt:
        feed.mt.shutdown()


app = FastAPI(title="Syntrix", version="1.0", lifespan=lifespan)
origins = os.getenv(
    "FRONTEND_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
).split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Idempotency-Key", "ngrok-skip-browser-warning"],
)
A = "/api/v1"
W = A + "/workspaces/{slug}"
S = W + "/setups"
J = W + "/journal"


@app.exception_handler(ValueError)
async def invalid(req, exc):
    return JSONResponse({"detail": str(exc)}, 422)


@app.exception_handler(StaleDataError)
async def conflict(req, exc):
    return JSONResponse({"detail": "Concurrent edit. Refresh and retry."}, 409)


@app.exception_handler(SQLAlchemyError)
async def unavailable(req, exc):
    health["db"] = False
    return JSONResponse({"detail": "Persistence unavailable"}, 503)


def scoped(slug: str):
    with Session.begin() as db:
        if slug not in SLUGS or not db.get(Workspace, slug):
            raise HTTPException(404, "Unknown workspace")
        yield db


dep = Depends(scoped, scope="function")


def owner(slug):
    if slug != "owner":
        raise HTTPException(404, "Unavailable")


def find(db, slug, id, cls=Setup):
    row = db.get(cls, id)
    if (
        not row
        or row.workspace != slug
        or (cls is Setup and row.state == "DELETED")
        or (cls is Journal and row.status == "DELETED")
    ):
        raise HTTPException(404, "Unknown record")
    return row


def out(row):
    def val(v):
        if isinstance(v, D):
            return format(v.normalize(), "f")
        if hasattr(v, "tzinfo"):
            return iso(stamp(v))
        return v

    return {
        k.name: val(getattr(row, k.name))
        for k in row.__table__.columns
        if k.name != "dedup_key"
    }


def cursor(db, slug):
    return (
        db.scalar(select(func.max(Event.sequence)).where(Event.workspace == slug)) or 0
    )


def status():
    return {**health, "quotes": feed.quotes.copy(), "server_time": iso(time.time())}


@app.get("/ping", response_class=PlainTextResponse)
def ping() -> str:
    return "pong"


@app.get("/health")
def alive():
    return {"alive": True}


@app.get("/ready")
def ready():
    return JSONResponse(
        status(),
        200
        if health["db"]
        and health["worker"]
        and all(feed.quotes.get(k, {}).get("status") == "FRESH" for k in SYMBOLS)
        else 503,
    )


@app.get(A + "/instruments")
def instruments():
    return [
        feed.info.get(k, {"symbol": k, "broker_symbol": v, "status": "UNAVAILABLE"})
        for k, v in SYMBOLS.items()
    ]


@app.get(A + "/market/{symbol}/quote")
def quote(symbol: str):
    if symbol not in SYMBOLS:
        raise HTTPException(404)
    if symbol not in feed.quotes:
        raise HTTPException(503)
    return feed.quotes[symbol]


@app.get(A + "/market/{symbol}/candles")
def candles(
    symbol: str,
    timeframe: Literal["M1", "M15"] = "M15",
    start: AwareDatetime | None = Query(None, alias="from"),
    to: AwareDatetime | None = None,
    limit: int = Query(300, ge=1, le=1024),
):
    quote(symbol)
    bars = feed.series(timeframe).get(symbol)
    if not bars:
        raise HTTPException(503)
    return [
        wire(b)
        for b in bars
        if (not start or b.t >= start.timestamp()) and (not to or b.t < to.timestamp())
    ][-limit:]


@app.get(W + "/preferences")
def prefs(slug: str, db: DB = dep):
    return db.get(Pref, slug).data


class Preferences(Strict):
    timezone: str
    default_spread: D = Field(D(0), ge=0)


@app.post(W + "/preferences")
@app.patch(W + "/preferences")
def saveprefs(slug: str, p: Preferences, db: DB = dep):
    try:
        ZoneInfo(p.timezone)
    except ZoneInfoNotFoundError:
        raise ValueError("Unknown timezone")
    db.get(Pref, slug).data = p.model_dump(mode="json")
    return prefs(slug, db)


def visible_setups(slug):
    return select(Setup).where(Setup.workspace == slug, Setup.state != "DELETED")


@app.get(S)
def setups(
    slug: str,
    db: DB = dep,
    symbol: str | None = None,
    state: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    q = visible_setups(slug)
    if symbol:
        q = q.where(Setup.symbol == symbol)
    if state:
        q = q.where(Setup.state == state)
    return [
        out(x)
        for x in db.scalars(
            q.order_by(Setup.created_at.desc()).offset(offset).limit(limit)
        )
    ]


@app.get(W + "/snapshot")
def snapshot(slug: str, db: DB = dep):
    return dict(
        cursor=cursor(db, slug),
        setups=setups(slug, db, limit=500, offset=0),
        preferences=prefs(slug, db),
        health=status(),
    )


def retry(db, slug, key, action, model):
    if key:
        old = db.scalar(select(Audit).where(Audit.key == f"{slug}:{action}:{key}"))
        if old:
            return out(find(db, slug, old.entity_id, model))


def audit(db, row, action, key=None):
    db.flush()
    db.add(
        Audit(
            workspace=row.workspace,
            action=action,
            entity_id=row.id,
            data=out(row),
            key=f"{row.workspace}:{action}:{key}" if key else None,
        )
    )
    return out(row)


idkey = Header(None, alias="Idempotency-Key", max_length=128)


@app.post(S)
def create(slug: str, d: Draft, db: DB = dep, key: str | None = idkey):
    with lock:
        prev = retry(db, slug, key, "CREATE", Setup)
        if prev:
            return prev
        x = Setup(
            workspace=slug,
            symbol=d.symbol,
            direction=d.direction,
            state="CREATED",
            reference_open_at=d.reference_open_at,
            strategy_version=d.timeframe.lower() + "-v1",
        )
        db.add(x)
        configure(db, x, d)
        return audit(db, x, "CREATE", key)


@app.get(S + "/{id}")
def detail(slug: str, id: str, db: DB = dep):
    return out(find(db, slug, id))


@app.post(S + "/{id}/start")
def start(slug: str, id: str, db: DB = dep):
    with lock:
        x = find(db, slug, id)
        if x.state == "CREATED":
            if not feed.series(x.config.get("timeframe", "M15")).get(x.symbol):
                raise HTTPException(503)
            update(db, x, "REPLAY")
        db.flush()
        return out(x)


@app.patch(S + "/{id}/settings")
def change(slug: str, id: str, p: Edit, db: DB = dep):
    with lock:
        x = find(db, slug, id)
        if (
            x.revision != p.revision
            or x.state in FINAL
            or x.checkpoint.get("mode", "mock") != feed.mode
        ):
            raise HTTPException(409, "Revision conflict or terminal setup")
        d = Draft.model_validate(
            {**x.config, **p.model_dump(exclude_unset=True, exclude={"revision"})}
        )
        x.config_version += 1
        configure(db, x, d)
        if x.state != "CREATED":
            update(db, x, "REPLAY")
        else:
            x.revision += 1
        return audit(db, x, "SETTINGS")


@app.delete(S + "/{id}")
def delete_setup(slug: str, id: str, db: DB = dep):
    with lock:
        row = find(db, slug, id)
        row.state = "DELETED"
        row.revision += 1
        record(db, row, "DELETED")
        audit(db, row, "DELETE_SETUP")
        return {"deleted": id}


@app.post(S + "/{id}/cancel")
def cancel(slug: str, id: str, db: DB = dep):
    with lock:
        x = find(db, slug, id)
        if x.state not in FINAL:
            x.state = "CANCELLED"
            x.reason = "USER_CANCELLED"
            x.revision += 1
            record(db, x, x.reason)
        db.flush()
        return out(x)


@app.get(S + "/{id}/events")
def events(
    slug: str,
    id: str,
    db: DB = dep,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    find(db, slug, id)
    return [
        out(x)
        for x in db.scalars(
            select(Event)
            .where(Event.workspace == slug, Event.setup_id == id)
            .order_by(Event.sequence.desc())
            .offset(offset)
            .limit(limit)
        )
    ]


@app.get(W + "/analytics")
def analytics(slug: str, db: DB = dep):
    rows = list(db.scalars(visible_setups(slug)))
    durations = [
        stamp(x.confirmed_at)
        - stamp(x.reference_open_at)
        - PERIODS[x.config.get("timeframe", "M15")]
        for x in rows
        if x.confirmed_at
    ]
    return dict(
        total=len(rows),
        confirmed=len(durations),
        rate=round(100 * len(durations) / len(rows), 1) if rows else None,
        mean_seconds=sum(durations) / len(durations) if durations else None,
        resets=sum(x.reset_count for x in rows),
        outcomes=Counter(x.reason or x.state for x in rows),
    )


@app.post(W + "/risk-preview")
def preview(slug: str, r: Risk, db: DB = dep):
    owner(slug)
    with lock:
        return estimate(r)


@app.get(W + "/monitoring-export")
def monitoring_csv(slug: str, db: DB = dep):
    f = io.StringIO()
    cols = "id symbol timeframe direction state reason reference_open_at effective_sl cl effective_tp expires_at confirmed_at reset_count".split()
    w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for row in db.scalars(visible_setups(slug).order_by(Setup.created_at.desc())):
        w.writerow({**out(row), "timeframe": row.config.get("timeframe", "M15")})
    return Response(
        f.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=setups.csv"},
    )


from screenshot import save_image


class ImageInput(Strict):
    screenshot: str | None = Field(None, max_length=1400000, repr=False)


class Entry(ImageInput):
    timeframe: Literal["M1", "M15"] = "M15"
    symbol: str
    direction: Literal["BUY", "SELL"]
    price: D = Field(gt=0)
    volume: D = Field(gt=0)
    sl: D | None = Field(None, gt=0)
    tp: D | None = Field(None, gt=0)
    risk: D | None = Field(None, gt=0)
    currency: str = Field(pattern="^[A-Z]{3}$")
    notes: str = Field("", max_length=4000)
    entry_at: AwareDatetime
    setup_id: str | None = None


class Correction(ImageInput):
    revision: int
    exit_price: D | None = Field(None, gt=0)
    exit_at: AwareDatetime | None = None
    net: D | None = None
    commission: D | None = None
    swap: D | None = None
    reason: Literal["SL", "TP", "MANUAL", "OTHER"] | None = None
    notes: str | None = Field(None, max_length=4000)
    void: bool = False
    price: D | None = Field(None, gt=0)
    volume: D | None = Field(None, gt=0)
    risk: D | None = Field(None, gt=0)
    sl: D | None = Field(None, gt=0)
    tp: D | None = Field(None, gt=0)


@app.post(J)
def entry(slug: str, p: Entry, db: DB = dep, key: str | None = idkey):
    with lock:
        old = retry(db, slug, key, "ENTRY", Journal)
        if old:
            return old
        if p.symbol not in SYMBOLS or stamp(p.entry_at) > time.time():
            raise ValueError("Invalid instrument or entry time")
        data = p.model_dump(mode="json", exclude={"screenshot"})
        data["verification"] = "STANDALONE"
        x = Journal(
            workspace=slug,
            status="OPEN",
            entry_at=p.entry_at,
            symbol=p.symbol,
            direction=p.direction,
            price=p.price,
            volume=p.volume,
            data=data,
        )
        if p.setup_id:
            s = find(db, slug, p.setup_id)
            data["timeframe"] = s.config.get("timeframe", "M15")
            data["verification"] = "UNVERIFIED"
            if (
                s.state == "CONFIRMED"
                and s.direction == p.direction
                and s.symbol == p.symbol
                and stamp(s.confirmed_at) <= stamp(p.entry_at)
                and feed.quotes.get(s.symbol, {}).get("status") == "FRESH"
                and replay(s, stamp(p.entry_at)).state == "CONFIRMED"
            ):
                x.setup_id = s.id
                data["verification"] = "LINKED"
                data["snapshot"] = out(s)
                s.state = "MANUALLY_ENTERED"
                s.revision += 1
                record(db, s, s.state, at=stamp(p.entry_at))
        db.add(x)
        save_image(db, x, p.screenshot)
        return audit(db, x, "ENTRY", key)


@app.delete(J + "/{id}")
def delete_journal(slug: str, id: str, db: DB = dep):
    with lock:
        row = find(db, slug, id, Journal)
        row.status = "DELETED"
        row.revision += 1
        audit(db, row, "DELETE_JOURNAL")
        return {"deleted": id}


@app.patch(J + "/{id}")
def correction(slug: str, id: str, p: Correction, db: DB = dep):
    x = find(db, slug, id, Journal)
    if p.revision != x.revision or x.status == "VOID":
        raise HTTPException(409, "Journal conflict")
    if p.exit_at:
        if (
            not stamp(x.entry_at) <= stamp(p.exit_at) <= time.time()
            or p.net is None
            or p.exit_price is None
        ):
            raise ValueError("Check exit time, net P&L and price")
        x.exit_at = p.exit_at
        x.exit_price = p.exit_price
        x.net = p.net
        x.status = "CLOSED"
    elif p.exit_price is not None or p.net is not None:
        raise ValueError("Exit time required")
    if p.price is not None:
        x.price = p.price
    if p.volume is not None:
        x.volume = p.volume
    if p.void:
        x.status = "VOID"
    x.data = {
        **x.data,
        **p.model_dump(mode="json", exclude_none=True, exclude={"screenshot"}),
    }
    x.revision += 1
    save_image(db, x, p.screenshot)
    return audit(db, x, "CORRECTION")


@app.get(
    J + "/{id}/screenshot",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}},
)
def screenshot(slug: str, id: str, db: DB = dep):
    find(db, slug, id, Journal)
    image = db.get(JournalImage, id)
    if not image:
        raise HTTPException(404, "No screenshot")
    return Response(
        image.jpeg,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def records(db, slug):
    return (
        select(Journal)
        .where(Journal.workspace == slug, Journal.status != "DELETED")
        .order_by(Journal.entry_at.desc())
    )


@app.get(J)
def journal(
    slug: str,
    db: DB = dep,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    return [out(x) for x in db.scalars(records(db, slug).offset(offset).limit(limit))]


@app.get(J + "/analytics")
def performance(slug: str, db: DB = dep):
    groups = {}
    for x in db.scalars(records(db, slug).where(Journal.status == "CLOSED")):
        groups.setdefault(x.data["currency"], []).append(x)

    def stats(rows):
        wins = [x.net for x in rows if x.net > 0]
        loss = -sum(x.net for x in rows if x.net < 0)
        rs = [x.net / D(x.data["risk"]) for x in rows if x.data.get("risk")]
        return dict(
            net=str(sum(x.net for x in rows)),
            closed=len(rows),
            win_rate=round(100 * len(wins) / len(rows), 2),
            profit_factor=str(round(sum(wins) / loss, 2)) if loss else None,
            realized_r=str(round(sum(rs), 2)) if rs else None,
        )

    return {k: stats(v) for k, v in groups.items()}


@app.get(J + "/export")
def export(slug: str, db: DB = dep):
    f = io.StringIO()
    w = csv.writer(f)
    cols = "id symbol timeframe direction entry_at price volume sl tp risk currency exit_at exit_price net commission swap reason status verification notes".split()
    w.writerow(cols)
    for x in db.scalars(records(db, slug)):
        data = {**x.data, **out(x)}
        w.writerow(
            [
                (
                    "'" + v
                    if isinstance(v, str)
                    and k == "notes"
                    and v.lstrip().startswith(("=", "+", "-", "@"))
                    else v
                )
                for k in cols
                for v in [data.get(k)]
            ]
        )
    return Response(
        f.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=journal.csv"},
    )


def frame(slug, after=None):
    with Session() as db:
        head = cursor(db, slug)
        changes = []
        if after is not None and after != head:
            rows = db.execute(
                select(Event, Setup.symbol, Setup.strategy_version)
                .join(Setup, Setup.id == Event.setup_id)
                .where(
                    Event.workspace == slug,
                    Event.sequence > after,
                    Event.sequence <= head,
                )
                .order_by(Event.sequence)
                .limit(101)
            )
            changes = [
                dict(
                    type="setup." + e.reason.lower(),
                    sequence=e.sequence,
                    event_id=e.id,
                    setup_id=e.setup_id,
                    symbol=symbol,
                    timeframe="M1" if version == "m1-v1" else "M15",
                    source=e.source,
                    occurred_at=iso(stamp(e.occurred_at)),
                    reason=e.reason,
                )
                for e, symbol, version in rows
            ]
        return dict(
            changes=changes if len(changes) <= 100 else [],
            resync=len(changes) > 100,
            type="heartbeat",
            workspace=slug,
            cursor=head,
            health=status(),
            minute_bars={
                k: wire(b[-1]) for k, b in feed.minute_bars.copy().items() if b
            },
            bars={k: wire(b[-1]) for k, b in feed.bars.copy().items() if b},
        )


@app.websocket("/ws/v1/workspaces/{slug}")
async def stream(ws: WebSocket, slug: str):
    if slug not in SLUGS or ws.headers.get("origin") not in origins:
        await ws.close(1008)
        return
    await ws.accept()
    after = None
    try:
        while True:
            packet = await asyncio.to_thread(frame, slug, after)
            await asyncio.wait_for(ws.send_json(packet), 5)
            after = packet["cursor"]
            await asyncio.sleep(1)
    except (WebSocketDisconnect, TimeoutError, RuntimeError):
        pass
    except SQLAlchemyError:
        await ws.close(1013)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app, host="127.0.0.1", port=int(os.getenv("API_PORT", "5001")), workers=1
    )
