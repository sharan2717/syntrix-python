import pytest
from strategy import Bar, Engine, Rules


def engine(side="BUY", **kw):
    return Engine(Bar(0, 105, 110, 100, 105), Rules(side, **kw))


@pytest.mark.parametrize(
    "side,o,h,l,c,state",
    [
        ("BUY", 105, 112, 101, 111, "CONFIRMED"),
        ("BUY", 111, 115, 105, 114, "CONFIRMED"),
        ("BUY", 105, 112, 101, 109, "MONITORING"),
        ("BUY", 112, 114, 105, 111, "MONITORING"),
        ("BUY", 110, 112, 101, 110, "MONITORING"),
        ("SELL", 105, 109, 98, 99, "CONFIRMED"),
        ("SELL", 98, 99, 95, 97, "CONFIRMED"),
        ("BUY", 105, 112, 100, 111, "MONITORING"),
        ("SELL", 105, 110, 98, 99, "MONITORING"),
    ],
)
def test_cases(side, o, h, l, c, state):
    e = engine(side)
    e.step(Bar(900, o, h, l, c))
    assert e.state == state
    if l == 100 or h == 110:
        assert e.resets == 1


def test_latch():
    e = engine(spread=1)
    e.touch(901, 100, 100)
    assert not e.events
    for i in range(5):
        e.touch(902 + i, 99, 99)
    assert len(e.events) == 1 and e.sl == 99
    for i in range(1, 10):
        e.step(Bar(900 * i, 105, 113, 99 - i, 112))
        assert e.sl == 98 - i and e.cl == 113 and e.resets == i


def test_expiry():
    e = engine(expiry=1800)
    e.step(Bar(900, 105, 112, 100, 111))
    assert e.state == "EXPIRED" and not e.resets
    e = engine(expiry=1200)
    e.clock(1200)
    assert e.state == "EXPIRED"
    e = engine(expiry=1200)
    e.step(Bar(900, 105, 112, 100, 111))
    assert e.state == "REQUIRES_REVIEW"


def test_target():
    e = engine(tp=112)
    e.step(Bar(900, 105, 112, 99, 111, False))
    assert e.reason == "TP_BEFORE_CONFIRMATION"


@pytest.mark.parametrize(
    "lo,hi,result",
    [
        (100, 111, "SL_AFTER_CONFIRMATION"),
        (101, 115, "TP_AFTER_CONFIRMATION"),
        (100, 115, "AMBIGUOUS_TOUCH_ORDER"),
    ],
)
def test_after(lo, hi, result):
    e = engine(tp=115)
    e.step(Bar(900, 105, 112, 101, 111))
    e.step(Bar(1800, 110, hi, lo, 110))
    assert e.reason == result
    e.clock(5000)
    assert e.reason == result


def test_missing():
    e = engine("SELL", basis="EXIT")
    e.step(Bar(900, 105, 109, 98, 99))
    assert e.state == "REQUIRES_REVIEW"
    e = engine()
    e.step(Bar(1800, 105, 112, 101, 111))
    assert e.reason == "HISTORY_MISSING"


def test_future_expiry_does_not_end_forming_exit():
    e = engine(expiry=1350, basis="EXIT")
    b = Bar(900, 105, 114, 99, 111, False)
    e.step(b, [(950, 105), (1000, 100)], observed_at=1100)
    assert e.state == "SL_BREACH_DETECTED"
    e.step(b, [(950, 105), (1000, 100)], observed_at=1350)
    assert e.state == "EXPIRED" and e.resets == 0


def test_same_ms_ambiguous_after_confirmation():
    e = engine(tp=115)
    e.step(Bar(900, 105, 112, 101, 111))
    e.step(Bar(1800, 110, 115, 100, 110), [(1830, 100), (1830, 115)])
    assert e.reason == "AMBIGUOUS_TOUCH_ORDER"


def test_expiry_partial_excludes_later_target():
    e = engine(tp=115, expiry=1210)
    e.step(Bar(900, 105, 116, 103, 110), [(905, 105), (1210, 116)])
    assert e.state == "EXPIRED"


def test_manual_offset_and_sell():
    e = engine("SELL", spread=2, offset=1, tp=92)
    e.step(Bar(900, 105, 112, 98, 99))
    assert (e.raw, e.sl, e.cl, e.tp) == (112, 113, 98, 94)


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_asterix_close_reset_and_confirmation(side):
    def bar(t, o, h, l, c, closed=True):
        return Bar(t, o, h, l, c, closed, seconds=60)

    e = Engine(bar(60, 105, 110, 100, 106), Rules(side, expiry=301))
    assert e.next == 120
    e.touch(124, 100, 110)
    assert e.latch == 120 and e.resets == 0
    e.step(bar(120, 105, 112, 98, 111))
    assert e.resets == 1 and e.next == 180 and not e.confirmed
    body = (110, 115, 103, 114) if side == "BUY" else (102, 105, 95, 96)
    e.step(bar(180, *body, False))
    assert not e.confirmed
    e.step(bar(180, *body))
    assert e.confirmed == 240
    e.touch(241, 98, 112)
    assert e.reason == "SL_AFTER_CONFIRMATION"


def test_asterix_expiry_and_target():
    ref = Bar(60, 105, 110, 100, 106, seconds=60)
    e = Engine(ref, Rules("BUY", expiry=180))
    e.step(Bar(120, 105, 112, 102, 111, seconds=60))
    assert e.state == "EXPIRED"
    e = Engine(ref, Rules("BUY", tp=112))
    e.step(Bar(120, 105, 112, 102, 111, False, 60))
    assert e.reason == "TP_BEFORE_CONFIRMATION"
