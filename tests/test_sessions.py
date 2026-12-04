"""会话表、在途互斥、resume 幂等台账(纯单元测试,不碰 HTTP)。"""

from did_ai_agent.protocol import Event
from did_ai_agent.sessions import InFlight, ResumeLedger, SessionStatus, SessionStore


class FakeClock:
    """可控时钟:测试 TTL 不用真的等。"""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_new_session_then_active():
    store = SessionStore(ttl_seconds=60, max_count=10, clock=FakeClock())
    assert store.begin("s1") is SessionStatus.NEW
    assert store.begin("s1") is SessionStatus.ACTIVE
    assert len(store) == 1


def test_expired_session_is_reported_once_then_starts_over():
    clock = FakeClock()
    store = SessionStore(ttl_seconds=60, max_count=10, clock=clock)
    store.begin("s1")
    clock.advance(61)
    assert store.begin("s1") is SessionStatus.EXPIRED
    assert store.begin("s1") is SessionStatus.ACTIVE


def test_sweep_drops_expired_and_oldest_over_capacity():
    clock = FakeClock()
    store = SessionStore(ttl_seconds=60, max_count=2, clock=clock)
    store.begin("old")
    clock.advance(1)
    store.begin("a")
    clock.advance(1)
    store.begin("b")
    assert store.sweep() == ["old"]  # 超额:淘汰最久没动的

    clock.advance(61)
    assert set(store.sweep()) == {"a", "b"}  # 过期:全清
    assert len(store) == 0


def test_sweep_leaves_in_flight_sessions_alone():
    clock = FakeClock()
    store = SessionStore(ttl_seconds=10, max_count=10, clock=clock)
    store.begin("busy")
    clock.advance(100)
    assert store.sweep(protect={"busy"}) == []
    assert len(store) == 1


def test_inflight_is_exclusive_per_session():
    inflight = InFlight()
    assert inflight.enter("s1")
    assert not inflight.enter("s1")
    assert inflight.enter("s2")
    assert inflight.active() == frozenset({"s1", "s2"})
    inflight.leave("s1")
    assert inflight.enter("s1")
    inflight.leave("s2")
    assert inflight.active() == frozenset({"s1"})


def _events(text: str) -> list[Event]:
    return [Event(type="text", text=text), Event(type="done")]


def test_ledger_replays_the_same_events():
    ledger = ResumeLedger(size=2)
    ledger.record("r1", _events("one"))
    replay = ledger.get("r1")
    assert replay is not None
    assert [event.type for event in replay] == ["text", "done"]
    assert ledger.get("missing") is None


def test_ledger_ignores_partial_streams():
    ledger = ResumeLedger()
    ledger.record("r1", [Event(type="text", text="half")])  # 没有 done:半截流不回放
    assert ledger.get("r1") is None


def test_ledger_evicts_the_oldest_entry():
    ledger = ResumeLedger(size=2)
    for index in range(3):
        ledger.record(f"r{index}", _events(str(index)))
    assert ledger.get("r0") is None
    assert len(ledger) == 2
