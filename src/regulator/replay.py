"""Deterministic, isolated virtual-clock replay. Run with python -m regulator.replay."""

import json
from tempfile import TemporaryDirectory
from uuid import UUID

from .clock import VirtualClock
from .disclosure import Reader
from .folding import Branch
from .library import Library
from .providers import Synthetic
from .storage.database import Database


class Replay:
    """Always owns a temporary directory, never takes a production DB path."""

    def __init__(self, seed=42):
        self.tmp = TemporaryDirectory(prefix="regulator-replay-")
        self.clock = VirtualClock()
        self.db = Database(self.tmp.name)
        self.library = Library(self.db, self.clock)
        self.reader = Reader(self.library, UUID(int=1))
        self.control = self.reader.control
        self.source = Synthetic(self.clock, seed=seed)
        self.source.start(self.control.sample)
        self.control.bind(self.source)
        self.source.tick()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.source.stop()
        self.reader.close()
        self.db.close()
        self.tmp.cleanup()

    def advance(self, seconds):
        """Clock advances in 20 Hz steps, with maintenance once per virtual second."""
        steps = round(seconds * 20)
        if steps < 0 or abs(steps / 20 - seconds) > 1e-7:
            raise ValueError("expected whole 50ms intervals")
        for _ in range(steps):
            self.clock.advance(0.05)
            if self.source.tick() is None:
                self.control.tick()
            if self.clock.us % 1_000_000 == 0:
                self.reader.maintain()
        return self.control.current

    def jump_days(self, days):
        if type(days) is not int or days < 1:
            raise ValueError("positive calendar interval required")
        self.clock.advance(days * 86400)
        self.control.tick()
        self.reader.maintain()
        self.source.tick()

    def submit(self, domain, text, topic="replay"):
        b = Branch(self.reader.profile, domain, topic, "replay", "primary")
        epoch = self.library.fold.register(b)
        seq = (
            self.db.conn.execute(
                "SELECT seq FROM branches WHERE scope=? AND name=?", (b.scope, b.name)
            ).fetchone()[0]
            + 1
        )
        self.library.import_stream(b, epoch, seq, [text.encode()], confirmed=True)
        return self.reader.select(domain, topic)


def examples():
    results = []
    for base, e, load, peak in [
        (1, 0.30, 0.25, False),
        (5, 0.30, 0.25, False),
        (5, 0.30, 0.55, False),
        (5, 0.30, 0.75, False),
        (5, 0.80, 0.25, False),
        (5, 0.30, 0.25, True),
    ]:
        with Replay() as lab:
            lab.source.set(load)
            # Fresh sample initializes smoothing at the selected steady load.
            lab.source.start(lab.control.sample)
            lab.control.bind(lab.source)
            lab.source.tick()
            lab.control.configure("sample", base, e)
            lab.advance(40)
            if peak:
                lab.source.set(0.92)
            d = lab.control.current
            results.append(
                dict(
                    B=d.baseline,
                    E=d.e,
                    P=d.p,
                    raw=d.raw,
                    Q=d.q,
                    K=d.penalty,
                    C=d.ceiling,
                    level=d.level,
                    lod=d.lod,
                )
            )
            if peak:
                lab.source.set(0.25)
                timeline = {}
                for t in range(1, 46):
                    curr = lab.advance(1)
                    if t in (5, 15, 25, 35, 45):
                        timeline[t] = {"level": curr.level, "locked": curr.locked}
                results[-1]["recovery"] = timeline
    return results


if __name__ == "__main__":
    print(json.dumps(examples(), ensure_ascii=False, indent=2))
