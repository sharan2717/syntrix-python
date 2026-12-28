import pytest, sqlalchemy as sa, time
from fastapi.testclient import TestClient
import main, db, monitor
from feed import Feed, iso
from strategy import Bar


@pytest.fixture
def client(tmp_path, monkeypatch):
    engine = sa.create_engine("sqlite:///" + str(tmp_path / "api.db"))
    factory = sa.orm.sessionmaker(engine, expire_on_commit=False)
    for mod in [db, main, monitor]:
        monkeypatch.setattr(mod, "Session", factory)
    monkeypatch.setattr(main.feed, "mode", "mock")
    monkeypatch.setattr(main.feed, "mt", None)
    db.Base.metadata.create_all(engine)
    db.seed()
    with TestClient(main.app) as c:
        yield c


w = "/api/v1/workspaces/owner"


def test_ping():
    response = TestClient(main.app).get("/ping")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.content == b"pong"


def test_flow(client):
    c = client
    b = c.get("/api/v1/market/EURUSD/candles").json()[-2]
    d = dict(symbol="EURUSD", direction="BUY", reference_open_at=iso(b["time"]))

    def create():
        return c.post(w + "/setups", json=d, headers={"Idempotency-Key": "1"}).json()

    x = create()
    assert x == create()
    path = w + "/setups/" + x["id"]
    assert c.get(path.replace("owner", "friend1")).status_code == 404
    assert c.get(w.replace("owner", "friend2") + "/journal").json() == []
    y = c.post(path + "/start").json()
    assert y == c.post(path + "/start").json()
    assert c.patch(path + "/settings", json={"revision": 1}).status_code == 409
    assert (
        c.patch(
            path + "/settings", json={"revision": y["revision"], "spread": "0.00001"}
        ).status_code
        == 200
    )
    monitor.poll()
    n = len(c.get(path + "/events").json())
    monitor.poll()
    assert len(c.get(path + "/events").json()) == n
    assert c.post(path + "/cancel").json()["state"] == "CANCELLED"
    assert c.get(w + "/snapshot").json()["cursor"] > 0
    assert c.get(w.replace("owner", "other") + "/snapshot").status_code == 404


def test_journal(client):
    c = client
    p = dict(
        symbol="EURUSD",
        direction="BUY",
        entry_at=iso(time.time() - 120),
        price="1",
        volume=".1",
        currency="USD",
    )
    x = c.post(w + "/journal", json=p).json()
    assert (
        c.patch(
            w + "/journal/" + x["id"],
            json={
                "revision": 1,
                "exit_at": iso(time.time() - 10),
                "exit_price": "2",
                "net": "12",
            },
        ).status_code
        == 200
    )
    assert float(c.get(w + "/journal/analytics").json()["USD"]["net"]) == 12
    assert "EURUSD" in c.get(w + "/journal/export").text
    for mode in ["FIXED", "BALANCE", "EQUITY"]:
        r = c.post(
            w + "/risk-preview",
            json=dict(
                symbol="EURUSD",
                direction="BUY",
                entry="1.1",
                sl="1.099",
                amount=1 if mode != "FIXED" else 100,
                capital=10000,
                mode=mode,
            ),
        )
        assert float(r.json()["lots"]) == 1


def test_socket(client):
    with client.websocket_connect(
        "/ws/v1/workspaces/friend1", headers={"origin": "http://localhost:5173"}
    ) as ws:
        assert len(ws.receive_json()["bars"]) == 4


def test_restart_latch(client, monkeypatch):
    # Reload the persisted setup in separate transactions with the original
    # reference no longer in the feed. The close must commit one reset.
    with monitor.lock:
        t = int(time.time() // 900) * 900
        k = "EURUSD"
        ref = Bar(t - 2700, 105, 110, 100, 105)
        live = Bar(t - 1800, 105, 111, 100, 110, False)
        monkeypatch.setitem(main.feed.bars, k, [ref, live])
        with db.Session.begin() as session:
            row = db.Setup(
                workspace="friend2",
                symbol=k,
                direction="BUY",
                strategy_version="m15-v1",
                state="CREATED",
                reference_open_at=main.utc(ref.t),
            )
            session.add(row)
            monitor.configure(
                session,
                row,
                monitor.Draft(
                    symbol=k, direction="BUY", reference_open_at=main.utc(ref.t)
                ),
            )
            monitor.update(session, row, "REPLAY")
            assert row.state == "SL_BREACH_DETECTED"
            key = row.id
        monkeypatch.setitem(
            main.feed.bars,
            k,
            [
                Bar(t - 1800, 105, 112, 99, 111),
                Bar(t - 900, 110, 114, 105, 113),
                Bar(t, 113, 114, 106, 111, False),
            ],
        )
        for _ in range(2):
            with db.Session.begin() as session:
                row = session.get(db.Setup, key)
                monitor.update(session, row, "RECOVERY")
                assert (
                    row.state == "CONFIRMED"
                    and row.reset_count == 1
                    and row.effective_sl == 99
                )
        changes = main.frame("friend2", 0)["changes"]
        assert [v["reason"] for v in changes].count("LEVELS_RESET") == 1
        assert all(v["source"] != "LIVE" for v in changes)
        assert not main.frame("friend1", 0)["changes"]


def test_three_workspaces(client):
    assert db.SLUGS == ["owner", "friend1", "friend2"]
    assert client.get("/api/v1/workspaces/friend3/snapshot").status_code == 404
    t = client.get("/api/v1/market/GBPUSD/candles").json()[-2]["time"]
    for slug in db.SLUGS:
        base = w.replace("owner", slug) + "/setups"
        for direction in ["BUY", "SELL"]:
            rec = client.post(
                base,
                json=dict(
                    symbol="GBPUSD", direction=direction, reference_open_at=iso(t)
                ),
            ).json()
            assert client.post(base + "/" + rec["id"] + "/start").status_code == 200
        assert len(client.get(base).json()) == 2
    assert client.get(w + "/monitoring-export").text.count("GBPUSD") == 2
    assert not any(
        word in path
        for path in main.app.openapi()["paths"]
        for word in ["order", "position"]
    )


def test_stale_and_below_minimum(client, monkeypatch):
    payload = dict(
        symbol="EURUSD",
        direction="BUY",
        mode="FIXED",
        entry="1.1",
        sl="1.09",
        amount=".1",
    )
    assert client.post(w + "/risk-preview", json=payload).status_code == 422
    with monitor.lock:
        monkeypatch.setitem(main.feed.quotes, "EURUSD", {"status": "STALE"})
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as caught:
            main.estimate(main.Risk(**payload))
        assert caught.value.status_code == 503


def test_journal_images_scoped(client):
    import base64, io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (250, 150), "green").save(buf, "JPEG")
    shot = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    p = dict(
        symbol="EURUSD",
        direction="BUY",
        entry_at=iso(time.time() - 120),
        price="1",
        volume=".1",
        currency="USD",
        screenshot=shot,
    )
    for slug in db.SLUGS:
        path = w.replace("owner", slug) + "/journal"
        assert client.post(path, json={**p, "screenshot": "bad"}).status_code == 422
        assert client.get(path).json() == []
        x = client.post(path, json=p).json()
        assert shot not in str(x)
        assert x["data"]["has_screenshot"]
        url = path + "/" + x["id"] + "/screenshot"
        res = client.get(url)
        assert res.headers["content-type"] == "image/jpeg" and Image.open(
            io.BytesIO(res.content)
        ).size == (250, 150)
        for other in db.SLUGS:
            if other == slug:
                continue
            assert client.get(url.replace(slug, other)).status_code == 404
            assert (
                client.patch(
                    path.replace(slug, other) + "/" + x["id"],
                    json={"revision": 1, "void": True},
                ).status_code
                == 404
            )
        assert len(client.get(path).json()) == 1
        if slug != "owner":
            assert (
                client.post(
                    w.replace("owner", slug) + "/risk-preview",
                    json=dict(
                        symbol="EURUSD", direction="BUY", mode="FIXED", amount=10, sl=1
                    ),
                ).status_code
                == 404
            )


def test_asterix_api(client):
    path = "/api/v1/market/EURUSD/candles"
    m1 = client.get(path + "?timeframe=M1").json()
    m15 = client.get(path).json()
    assert m1[-1]["time"] - m1[-2]["time"] == 60
    assert m15[-1]["time"] - m15[-2]["time"] == 900
    assert client.get(path + "?timeframe=M5").status_code == 422
    ref = next(
        b for b in reversed(m1[:-1]) if b["time"] % 900 and b["low"] != b["high"]
    )
    d = dict(
        symbol="EURUSD",
        direction="BUY",
        timeframe="M1",
        reference_open_at=iso(ref["time"]),
    )
    assert client.post(w + "/setups", json={**d, "timeframe": "M15"}).status_code == 422
    row = client.post(w + "/setups", json=d).json()
    assert row["strategy_version"] == "m1-v1"
    url = w + "/setups/" + row["id"]
    saved = client.post(url + "/start").json()
    assert saved["config"]["timeframe"] == "M1"
    assert saved["checkpoint"]["next"] == m1[-1]["time"]
    changes = main.frame("owner", 0)
    assert len(changes["minute_bars"]) == 4
    assert all(x["timeframe"] == "M1" for x in changes["changes"])
    edited = client.patch(
        url + "/settings", json={"revision": saved["revision"], "spread": "0.00001"}
    ).json()
    assert edited["config"]["timeframe"] == "M1"
    assert (
        client.patch(
            url + "/settings", json={"revision": edited["revision"], "timeframe": "M15"}
        ).status_code
        == 422
    )


@pytest.mark.parametrize("slug", ["owner", "friend1", "friend2"])
def test_delete(client, slug):
    base = "/api/v1/workspaces/" + slug
    other = "/api/v1/workspaces/" + ("friend1" if slug == "owner" else "owner")
    bar = client.get("/api/v1/market/EURUSD/candles").json()[-2]
    for history in (True, False):
        setup = client.post(
            base + "/setups",
            json=dict(
                symbol="EURUSD", direction="BUY", reference_open_at=iso(bar["time"])
            ),
        ).json()
        path = "/setups/" + setup["id"]
        if history:
            assert client.post(base + path + "/cancel").status_code == 200
        else:
            assert client.post(base + path + "/start").status_code == 200
        assert client.delete(other + path).status_code == 404
        assert client.delete(base + path).status_code == 200
        monitor.poll()
        assert client.get(base + path).status_code == 404
        assert client.get(base + path + "/events").status_code == 404
        assert client.get(base + "/snapshot").json()["setups"] == []
        assert client.get(base + "/analytics").json()["total"] == 0
        assert setup["id"] not in client.get(base + "/monitoring-export").text
    trade = client.post(
        base + "/journal",
        json=dict(
            symbol="EURUSD",
            direction="BUY",
            entry_at=iso(time.time() - 120),
            price="1",
            volume=".1",
            currency="USD",
        ),
    ).json()
    path = "/journal/" + trade["id"]
    assert client.delete(other + path).status_code == 404
    assert client.delete(base + path).status_code == 200
    assert client.delete(base + path).status_code == 404
    assert client.get(base + "/journal").json() == []
    assert "EURUSD" not in client.get(base + "/journal/export").text


def test_preferences_fallback(client):
    path = w + "/preferences"
    for method, zone in (("POST", "Etc/GMT+5"), ("PATCH", "Asia/Kolkata")):
        values = {"timezone": zone, "default_spread": "0.01"}
        response = client.request(method, path, json=values)
        assert response.status_code == 200
        assert client.get(path).json() == values
        assert client.get(w + "/snapshot").json()["preferences"] == values
    assert client.post(path, json={"timezone": "Invalid/Zone"}).status_code == 422
    assert client.get(path).json() == values
