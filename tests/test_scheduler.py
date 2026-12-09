from agentrt.runtime.scheduler import Scheduler, compute_priority


def test_priority_order():
    scheduler = Scheduler()
    scheduler.push("low", compute_priority(explicit=1))
    scheduler.push("high", compute_priority(explicit=5))
    scheduler.push("pinned", compute_priority(pinned=True, explicit=0))
    assert [scheduler.pop()[0] for _ in range(3)] == ["pinned", "high", "low"]
    assert scheduler.pop() is None


def test_tier_beats_explicit_priority():
    scheduler = Scheduler()
    scheduler.push("normal", compute_priority(tier_rank=0, explicit=100))
    scheduler.push("vip", compute_priority(tier_rank=1, explicit=0))
    assert scheduler.pop()[0] == "vip"


def test_repush_invalidates_old_entry():
    scheduler = Scheduler()
    scheduler.push("a", compute_priority(explicit=1))
    scheduler.push("b", compute_priority(explicit=2))
    scheduler.push("a", compute_priority(explicit=9))
    assert scheduler.pop()[0] == "a"
    assert scheduler.pop()[0] == "b"
    assert scheduler.pop() is None


def test_remove():
    scheduler = Scheduler()
    scheduler.push("a", compute_priority())
    scheduler.remove("a")
    assert scheduler.pop() is None
    assert len(scheduler) == 0
