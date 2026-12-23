"""Disposable browser fixture. No test-only endpoints in this or the real lab."""

import random
import resource
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory

from regulator.lab import HOST, Lab, Server


def accelerate_recovery(ws):
    # Only between spikes. Use all normal controller samples, including 5 s release,
    # four separate 10 s rises, and an exact 0.25 immediately before each spike.
    rng = random.Random(42)
    emit = ws.provider.set

    def recover(value):
        sample = emit(value)
        if value == 0.25:
            for _ in range(46):
                ws.clock.advance(1)
                emit(value + rng.uniform(-0.01, 0.01))
            sample = emit(value)
        return sample

    ws.provider.set = recover


def stream(ws, done):
    def parts():
        block = b"x" * 65536
        while not done.is_set():
            yield block
            time.sleep(0.045)

    ws.submit("load", "background", "writer", parts(), mime="application/octet-stream")


def slow_model(done):
    while not done.wait(0.4):
        pass


def run():
    with TemporaryDirectory() as folder, socket.socket() as sock, ThreadPoolExecutor(2) as pool:
        sock.bind((HOST, 0))

        # Deny all DNS and outgoing network attempts by the offline service.
        def guard(event, args):
            if event in ("socket.getaddrinfo", "socket.connect"):
                print("EXTERNAL_ATTEMPT", flush=True)
                raise RuntimeError("offline fixture")

        sys.addaudithook(guard)
        app = Lab(folder)
        done = threading.Event()
        if "--bench" in sys.argv:
            ws = app.workspaces["demo"]
            accelerate_recovery(ws)
            io = pool.submit(stream, ws, done)
            wait = pool.submit(slow_model, done)

        server = Server(app, sock.getsockname()[1], False)
        before = server.shutdown

        async def shutdown(sockets=None):
            if "--bench" in sys.argv:
                assert not io.done() and not wait.done()
                done.set()
                io.result()
                wait.result()
            await before(sockets)

        server.shutdown = shutdown
        try:
            server.run(sockets=[sock])
        except KeyboardInterrupt:
            pass
        finally:
            done.set()
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            print(
                "service peak MiB",
                round(rss / (2**20 if sys.platform == "darwin" else 1024), 2),
                flush=True,
            )


if __name__ == "__main__":
    run()
