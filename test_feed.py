from feed import Feed


def test_mock(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_MODE", "mock")
    f = Feed()
    f.refresh()
    assert len(f.bars) == 4
    for bars in f.bars.values():
        assert bars[-2].closed and not bars[-1].closed and bars[-2].c == bars[-1].o
