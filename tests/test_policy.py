import asyncio
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from regulator.clock import VirtualClock
from regulator.engines.entropy import Features, meter
from regulator.providers import BrainFlowAdapter, Calibration, LSLAdapter, Manual, Synthetic
from regulator.regulation.memory import mastery
from regulator.regulation.policy import BUDGET, Controller, pressure


def rig(baseline=5, entropy=0.30, value=0.25):
    c = VirtualClock()
    ctrl = Controller(c)
    p = Manual(c, value)
    p.start(ctrl.sample)
    ctrl.bind(p)
    ctrl.configure("a", baseline, entropy)
    p.tick()
    return c, p, ctrl


def advance(clock, source, seconds):
    for _ in range(seconds * 20):
        clock.advance(0.05)
        source.tick()


@pytest.mark.parametrize(
    "baseline,e,load,peak,q,k,cap,target",
    [
        (1, 0.30, 0.25, False, 0.28, 0, 5, 1),
        (5, 0.30, 0.25, False, 0.28, 0, 5, 5),
        (5, 0.30, 0.55, False, 0.40, 1, 5, 4),
        (5, 0.30, 0.75, False, 0.48, 1, 2, 2),
        (5, 0.80, 0.25, False, 0.58, 2, 2, 2),
        (5, 0.30, 0.25, True, 0.28, 0, 1, 1),
    ],
)
def test_spec_replays(baseline, e, load, peak, q, k, cap, target):
    clock, p, c = rig(baseline, e, load)
    advance(clock, p, 40)
    if peak:
        assert c.current.level == 5
        p.set(0.92)
    d = c.current
    assert d.q == pytest.approx(q)
    assert (d.penalty, d.ceiling, d.target, d.level) == (k, cap, target, target)
    assert BUDGET[target] == (d.lod, d.chunk_cap, d.branch_cap)
    print("5.5", d.e, d.p, d.q, d.penalty, d.ceiling, d.level)


def test_hand_calculations():
    f = Features(terms=["one", "two", "three", "four"], branches=2, options=1)
    e = meter([f], UUID(int=5), 1, VirtualClock().utc(), known=["two", "one"])
    assert (e.novelty, e.nesting, e.parallelism, e.choice_load, e.uncertainty) == (
        0.5,
        0,
        0.25,
        0,
        0.5,
    )
    assert e.score == 0.30
    assert mastery(4, 30, 1, 7) == pytest.approx((0.90, 5))
    assert mastery(None, None, None, 0) == (0, 1)
    for n, level in [(0, 1), (1, 2), (2, 3), (3, 3), (4, 4), (6, 4), (7, 5)]:
        assert mastery(1, 365, 1, n)[1] == level


def test_first_sample_protection_and_recovery():
    clock, p, c = rig()
    advance(clock, p, 40)
    assert c.current.level == 5
    p.set(0.85)
    assert c.current.locked and c.current.level == 1
    p.set(0.25)
    event = c.channel.take(clock.mono(), focused=True)
    assert event[0].level == 1 and event[1]
    t0 = clock.mono()
    previous = 1
    transitions = []
    for _ in range(45 * 20):
        advance_step = 0.05
        clock.advance(advance_step)
        p.tick()
        d = c.current
        t = clock.mono() - t0
        assert d.locked == (t < 5)
        if d.level != previous:
            transitions.append((t, d.level))
            previous = d.level
    assert transitions == [(15, 2), (25, 3), (35, 4), (45, 5)]


def test_spike_dropout_hysteresis_manual_hold():
    clock, p, c = rig()
    advance(clock, p, 40)
    p.set(0.95)
    p.set(0.2)
    advance(clock, p, 4)
    p.set(0.65)
    p.set(0.2)
    advance(clock, p, 4)
    assert c.current.locked
    clock.advance(3)
    assert c.tick().locked and "stale" in c.current.reasons
    c.bind(None)
    assert c.current.locked
    p.start(c.sample)
    c.bind(p)
    p.tick()
    advance(clock, p, 4)
    assert c.current.locked
    c.collapse()
    advance(clock, p, 59)
    assert c.current.locked
    advance(clock, p, 1)
    assert not c.current.locked
    advance(clock, p, 9)
    assert c.current.level == 1
    advance(clock, p, 1)
    assert c.current.level == 2
    p.connected = False
    clock.advance(60)
    assert c.tick().level == 2
    assert "stale" in c.current.reasons


def test_invalid_samples_do_not_latch_or_refresh():
    clock, p, c = rig()
    current = p.latest()
    for fields in [
        {"seq": current.seq},
        {"epoch": uuid4()},
        {"quality": 0.599},
        {"window_end_mono_s": 1.0},
        {"window_end_mono_s": None},
    ]:
        c.sample(current.model_copy(update={"seq": current.seq + 1, "load": 1.0, **fields}))
        assert not c.current.locked
    clock.advance(2.01)
    assert p.latest() is None
    assert "stale" in c.tick().reasons
    with pytest.raises(ValidationError):
        type(current).model_validate({**current.model_dump(), "load": float("nan")})


def test_trials_and_no_forced_growth():
    clock, p, c = rig(2)
    advance(clock, p, 20)
    for j in range(3):
        c.reviewed("COMFORTABLE", 4, str(j))
    assert c.current.offer and c.current.baseline == 2
    assert c.trial().trial
    advance(clock, p, 10)
    assert c.current.level == 3
    c.trial()
    advance(clock, p, 49)
    assert c.current.level == 3
    advance(clock, p, 1)
    assert not c.current.trial and c.current.level == 2
    c.reviewed("EXPANDED", 2, "new")
    p.set(0.71)
    assert not c.current.trial
    c.configure("b", 5, 0.1)
    assert c.current.level == 1


def test_monotone_demand_and_exact_thresholds():
    for b in range(1, 6):
        for p in range(101):
            values = [pressure(b, e / 100, p / 100)[2] for e in range(101)]
            assert values == sorted(values, reverse=True)
    assert [pressure(5, x, x)[1] for x in (0.34999, 0.35, 0.55, 0.75)] == [0, 1, 2, 3]
    assert [pressure(5, x, x, rising=True)[1] for x in (0.29999, 0.3, 0.5, 0.7)] == [0, 1, 2, 3]


def test_devices_and_simulator():
    clock = VirtualClock()
    clock.advance(50)
    adapter = LSLAdapter(clock)
    assert adapter.push(10.0, load=0.45, local_lsl_now=11.0, correction=1.0).window_end_mono_s == 50
    assert (
        adapter.push(
            11.0, load=0.45, local_lsl_now=11.0, correction=1.0, already_corrected=True
        ).window_end_mono_s
        == 50
    )
    assert (
        adapter.push(11.0, theta=2.0, alpha=1.0, window=1000, channels=["F3"], local_lsl_now=11.0)
        is None
    )
    assert (
        adapter.push(
            11.0,
            theta=0.0,
            alpha=0.0,
            window=1000,
            channels=["F3"],
            calibration=Calibration("x", 0.0, 1.0),
            local_lsl_now=11.0,
        )
        is None
    )
    brain = BrainFlowAdapter(clock)
    t = clock.utc().timestamp()
    sample = brain.push(
        t,
        theta=2.0,
        alpha=1.0,
        window=2000,
        channels=["F3"],
        calibration=Calibration("x", 0.0, 1.0),
        filter_delay=0.5,
    )
    assert sample.load == pytest.approx(0.69314718056)
    assert sample.window_end_mono_s == 49.5
    brain.push(t - 9, load=0.95)
    assert brain.latest() == sample
    brain.offset += 4
    assert brain.push(t, load=0.25) is None
    assert len([s for s in brain.history]) == 1
    src = Synthetic(clock)
    src.set(0.95)
    src.ramp(0.15, 4)
    advance(clock, src, 2)
    assert src.latest().load == pytest.approx(0.55)
    src.connected = False
    assert src.tick() is None
    src.stop()
    assert not src.history and src.latest() is None


def test_async_sampling():
    async def capture():
        src = Synthetic(VirtualClock())
        sample = await anext(src.samples())
        assert sample.provider == "synthetic"
        src.stop()

    asyncio.run(capture())
