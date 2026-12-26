from scheduler import Scheduler


class Dummy:
    current = "coder-v2"
    models = {"coder-v2": {"idle_unload_s": 600}}
    inflight = {"coder-v2": 0}
    last_idle = 1000.0
    want_stop = False


def test_idle_deadline_counts_down():
    d = Dummy()
    assert Scheduler._idle_unload_deadline(d, 1599.0) == 1.0
    assert d.want_stop is False


def test_idle_deadline_stops_at_ttl():
    d = Dummy()
    assert Scheduler._idle_unload_deadline(d, 1600.0) == 0
    assert d.want_stop is True


def test_idle_deadline_waits_for_inflight():
    d = Dummy()
    d.inflight["coder-v2"] = 1
    assert Scheduler._idle_unload_deadline(d, 2000.0) is None
    assert d.want_stop is False


def test_idle_deadline_none_when_disabled():
    d = Dummy()
    d.models["coder-v2"]["idle_unload_s"] = None
    assert Scheduler._idle_unload_deadline(d, 2000.0) is None
