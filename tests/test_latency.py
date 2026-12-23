"""A07: wall-clock receipt-to-publish timings, virtual inter-trial recovery."""

import math
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from regulator.providers import Manual
from regulator.regulation.policy import Controller


def test_priority_latency(lab):
    clock = lab.clock
    ctrl = Controller(clock)
    src = Manual(clock)
    times = []
    received = 0

    def on_sample(s):
        nonlocal received
        received = time.perf_counter_ns()
        d = ctrl.sample(s)
        if s.load > 0.85:
            elapsed = (time.perf_counter_ns() - received) / 1e6
            event = ctrl.channel.take(clock.mono(), focused=True)
            assert d.level == 1 and d.locked and event == (d, True)
            times.append(elapsed)

    src.start(on_sample)
    ctrl.bind(src)
    ctrl.configure("work", 5, 0.30)
    src.tick()
    done = threading.Event()
    loading = threading.Event()
    slow = threading.Event()

    def mock_slow_model():
        slow.set()
        done.wait(90)

    def heavy_import():
        # A real streaming CAS writer runs on a separate worker throughout the experiment.
        b = replace(lab.b, branch="load")
        e = lab.lib.fold.register(b)

        def blocks():
            block = b"x" * 65536
            while not done.is_set():
                loading.set()
                yield block
                time.sleep(0.002)

        return lab.lib.import_stream(b, e, 0, blocks(), mime="application/octet-stream")

    rng = random.Random(42)
    with ThreadPoolExecutor(2) as workers:
        load = workers.submit(heavy_import)
        model = workers.submit(mock_slow_model)
        try:
            assert loading.wait(3) and slow.wait(3)
            for _ in range(1020):
                src.set(0.25)
                for _ in range(46):
                    clock.advance(1)
                    src.set(0.25 + rng.uniform(-0.01, 0.01))
                assert ctrl.current.level == 5
                src.set(0.92)
            assert not load.done() and not model.done()
        finally:
            done.set()
        aid = load.result()
        assert aid is not None
    results = sorted(times[20:])
    assert len(results) == 1000
    p50, p95, p99 = [results[math.ceil(1000 * f) - 1] for f in (0.5, 0.95, 0.99)]
    print(f"A07 service ms n=1000 p50={p50:.6f} p95={p95:.6f} p99={p99:.6f} max={max(results):.6f}")
    assert p95 <= 10 and p99 <= 30


def test_in_process_api_roundtrip(lab):
    """Supplementary timing includes the ASGI middleware, input contract and JSON response."""
    import asyncio

    import httpx

    from regulator.api import create_app

    async def measure():
        secret = "loopback-test-token" * 2
        src = Manual(lab.clock)
        app = create_app(lab.reader, secret, provider=src)
        ctrl = lab.reader.control
        ctrl.configure("work", 5, 0.3)
        trials = []
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"X-Session-Token": secret},
        ) as client:
            for _ in range(1020):
                src.set(0.25)
                for _ in range(46):
                    lab.clock.advance(1)
                    src.tick()
                assert ctrl.current.level == 5
                start = time.perf_counter_ns()
                res = await client.post("/v1/load", json={"load": 0.92})
                elapsed = (time.perf_counter_ns() - start) / 1e6
                assert res.status_code == 200 and res.json()["level"] == 1 and res.json()["locked"]
                trials.append(elapsed)
        times = sorted(trials[20:])
        p50, p95, p99 = [times[i] for i in (499, 949, 989)]
        print(
            f"ASGI roundtrip ms n=1000 p50={p50:.6f} p95={p95:.6f} p99={p99:.6f} max={max(times):.6f}"
        )

    asyncio.run(measure())
