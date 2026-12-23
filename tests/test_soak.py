"""A04. Full wall-clock run: REGULATOR_SOAK=1 pytest -s tests/test_soak.py"""

import os
import time
from uuid import UUID

import pytest

from regulator.errors import Refusal
from regulator.folding import RED, WITHDRAWN, Branch, Fold, Latest, Snapshot, digest
from regulator.storage.database import Database


def disk(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


@pytest.mark.soak
@pytest.mark.skipif(os.getenv("REGULATOR_SOAK") != "1", reason="explicit wall-clock endurance run")
def test_endurance(tmp_path):
    with Database(tmp_path) as db:
        fold = Fold(db)
        branches = [Branch(UUID(int=1), "core", "review", "source", str(j)) for j in range(8)]
        epochs = [fold.register(b) for b in branches]
        original = Snapshot(digest("A"))
        for b, e in zip(branches, epochs, strict=True):
            rev = fold.apply(b, e, 0, original)
        fold.ack(b, rev)
        reader = Latest()
        sizes = []
        start = time.monotonic()
        late = 0
        for i in range(180_000):
            target = start + i / 100
            wait = target - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            elif wait < -0.1:
                late += 1
            j = i % 8
            b, e, seq = branches[j], epochs[j], 1 + i // 8
            snap = original if seq % 2 == 0 else Snapshot(digest(str(i)))
            if i in (124, 99001):
                snap = Snapshot(digest("withdrawn"), "withdrawn", "red")
            rev = fold.apply(b, e, seq, snap)
            reader.push(rev)
            if i % 3000 == 0:
                assert fold.apply(b, e, seq, snap) == rev
                for n in (seq - 1, seq):
                    with pytest.raises(Refusal, match="sequence_conflict|stale_sequence"):
                        fold.apply(b, e, n, Snapshot(digest("conflict")))
                assert reader.take(time.monotonic(), focused=True) is None
                sizes.append(disk(tmp_path))
                print(i, round(time.monotonic() - start, 2), sizes[-1], flush=True)
        time.sleep(max(0, start + 1800 - time.monotonic()))
        sizes.append(disk(tmp_path))
        delta = fold.diff(b)
        assert delta.warnings == RED | WITHDRAWN
        assert not (delta.added or delta.removed or delta.changed)
        assert reader.take(time.monotonic()) == (rev, False)
        assert reader.take(time.monotonic()) is None
        fold.ack(b, rev)
        assert fold.diff(b).empty
        second = sizes[30:]
        print(
            "A04",
            time.monotonic() - start,
            "rev",
            rev,
            "mid,end,max_growth",
            second[0],
            second[-1],
            max(second) - second[0],
            "late_over_100ms",
            late,
        )
        assert max(second) - second[0] <= 32 * 1024**2
        assert db.conn.execute("SELECT COUNT(*) FROM branches").fetchone()[0] == 8
