from feed import Feed


def test_mock(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_MODE", "mock")
    f = Feed()
    f.refresh()
    assert len(f.bars) == 4
    for bars in f.bars.values():
        assert bars[-2].closed and not bars[-1].closed and bars[-2].c == bars[-1].o


def test_broker_clock(monkeypatch):
    from types import SimpleNamespace
    import feed

    monkeypatch.setenv("MARKET_DATA_MODE", "mt5")
    monkeypatch.setenv("MT5_UTC_OFFSET_MINUTES", "120")
    monkeypatch.setattr(feed, "SYMBOLS", {"EURUSD": "EURUSD.m"})
    monkeypatch.setattr(feed.time, "time", lambda: 1800)
    requests = []

    def ticks(symbol, start, end, flags):
        requests.append((start.timestamp(), end.timestamp()))
        return [dict(time_msc=8940123, bid=1, ask=2)]

    f = Feed()
    f.mt = SimpleNamespace(
        terminal_info=lambda: SimpleNamespace(connected=True),
        symbol_select=lambda *args: True,
        symbol_info=lambda s: SimpleNamespace(
            digits=5, trade_tick_size=0.00001, chart_mode=0
        ),
        symbol_info_tick=lambda s: SimpleNamespace(bid=1, ask=2, time=9000),
        TIMEFRAME_M1=1,
        TIMEFRAME_M15=15,
        COPY_TICKS_ALL=0,
        copy_ticks_range=ticks,
        copy_rates_from_pos=lambda *args: [
            dict(time=8940, open=1, high=1, low=1, close=1)
        ],
    )
    f.refresh()
    assert f.quotes["EURUSD"]["status"] == "FRESH"
    b = f.minute_bars["EURUSD"][0]
    assert b.t == 1740 and b.closed
    assert f.ticks["EURUSD"][0][0] == 1740.123
    assert f.history("EURUSD", b, 1800) == f.ticks["EURUSD"]
    assert requests == [(8100, 9001), (8940, 8999.999)]
