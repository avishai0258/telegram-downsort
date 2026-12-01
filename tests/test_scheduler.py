from downsort.scheduler import Scheduler, Settings, Slot


def slots():
    return [Slot("a", 1), Slot("b", 2), Slot("c", 3)]


def test_parallel_limit_and_order():
    s = Scheduler(Settings(parallel=2, mode="gentle"))
    assert s.plan(slots(), now=0) == {"a": 2, "b": 2}


def test_boost_goes_first_and_faster():
    s = Scheduler(Settings(parallel=1, mode="gentle"))
    sl = slots()
    sl[2].boost = True
    assert s.plan(sl, now=0) == {"c": 8}


def test_only_this_one_stops_the_rest():
    s = Scheduler(Settings(parallel=3, mode="normal"))
    s.only = "b"
    assert s.plan(slots(), now=0) == {"b": 8}


def test_pause_all_and_single_pause():
    s = Scheduler(Settings(parallel=3))
    sl = slots()
    sl[0].paused = True
    assert set(s.plan(sl, now=0)) == {"b", "c"}
    s.paused_all = True
    assert s.plan(sl, now=0) == {}


def test_flood_pauses_everything_then_stays_gentle():
    s = Scheduler(Settings(parallel=2, mode="fast"))
    s.flood(30, now=100)
    assert s.plan(slots(), now=110) == {}
    assert s.plan(slots(), now=133) == {"a": 2, "b": 2}       # back, but at the gentle speed
    assert s.plan(slots(), now=100 + 32 + 31 * 60) == {"a": 6, "b": 6}
