from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from regulator.errors import Refusal
from regulator.folding import CONFLICT, RED, WITHDRAWN, Latest, Snapshot, digest


def test_net_zero_and_hazards(lab):
    f, b, e = lab.lib.fold, lab.b, lab.epoch
    a = Snapshot(digest("A"))
    other = Snapshot(digest("B"))
    rev = f.apply(b, e, 0, a)
    f.ack(b, rev)
    assert f.apply(b, e, 1, other) == 2
    assert f.apply(b, e, 1, other) == 2
    with pytest.raises(Refusal, match="conflict"):
        f.apply(b, e, 1, a)
    with pytest.raises(Refusal, match="stale"):
        f.apply(b, e, 0, a)
    assert f.diff(b).changed == (b.name,)
    f.apply(b, e, 2, a)
    assert f.diff(b).empty
    f.apply(b, e, 3, Snapshot(digest("B"), risk="red"))
    f.apply(b, e, 4, a)
    assert f.diff(b).warnings == RED
    with pytest.raises(Refusal, match="stale_ack"):
        f.ack(b, 3)
    f.apply(b, e, 5, Snapshot(digest("C"), status="withdrawn", risk="red"))
    assert f.diff(b).removed == (b.name,)
    f.apply(b, e, 6, a)
    assert f.diff(b).warnings == RED | WITHDRAWN
    f.ack(b, 7)
    assert f.diff(b).empty
    e2 = f.register(b, rotate=True)
    with pytest.raises(Refusal, match="epoch"):
        f.apply(b, e, 7, a)
    assert f.apply(b, e2, 0, a) == 8


def test_two_sources_and_conflict(lab):
    b = lab.b
    other = replace(b, source="other")
    e = lab.lib.fold.register(other)
    lab.lib.import_stream(b, lab.epoch, 1, [b"Decision: Deploy now."], confirmed=True)
    lab.lib.import_stream(other, e, 1, [b"Conclusion: Do not deploy."], confirmed=True)
    view = lab.reader.select(b.domain, b.topic)
    assert "分歧" in view["items"][0]["text"]
    assert view["items"][0]["mark"]["risk"] == "red"
    assert view["warnings"] & CONFLICT
    assert view["entropy"]["parallelism"] == 0.25
    lab.lib.withdraw(other, e, 2)
    view = lab.reader.view()
    assert view["warnings"] & WITHDRAWN
    assert "Deploy now" in view["items"][0]["text"]


def test_bounded_branches_and_topics(lab):
    for i in range(7):
        lab.lib.fold.register(replace(lab.b, source=f"s{i}"))
    with pytest.raises(Refusal, match="branch_limit"):
        lab.lib.fold.register(replace(lab.b, source="excess"))
    for i in range(63):
        lab.lib.fold.register(replace(lab.b, topic=f"topic{i}"))
    with pytest.raises(Refusal, match="topic_limit"):
        lab.lib.fold.register(replace(lab.b, topic="excess"))


def test_superseded_import_and_backpressure(lab):
    started = Event()
    release = Event()

    def wait():
        started.set()
        assert release.wait(5)
        yield b"Final: superseded."

    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(lab.lib.import_stream, lab.b, lab.epoch, 1, wait())
        assert started.wait(2)
        try:
            with pytest.raises(Refusal, match="busy"):
                lab.lib.import_stream(lab.b, lab.epoch, 2, [b"new"])
            lab.lib.fold.register(lab.b, rotate=True)
        finally:
            release.set()
        with pytest.raises(Refusal, match="epoch"):
            result.result()
    assert not lab.lib.heads(lab.b)
    assert lab.db.pending == 0


def test_slow_consumer_and_priority():
    out = Latest()
    out.push(1)
    assert out.take(0) == (1, False)
    for n in range(2, 101):
        out.push(n)
    assert out.take(0.24) is None
    assert out.take(0.25) == (100, False)
    out.push(101, urgent=True)
    out.push(102)
    assert out.take(0.26, focused=True) == (102, True)
    assert out.take(0.9) is None


def test_replaced_versions_cleaned(lab):
    for seq in range(40):
        lab.lib.import_stream(
            lab.b, lab.epoch, seq, [f"<think>raw{seq}</think>Final: answer {seq}.".encode()]
        )
    for table, count in [("artifacts", 1), ("blobs", 2), ("branches", 1)]:
        assert lab.db.conn.execute("SELECT count(*) FROM " + table).fetchone()[0] == count
    assert len(list((lab.db.root / "vault").iterdir())) == 2
    assert lab.db.pending == 0


def test_neutral_edits_are_not_net_changes(lab):
    lib, b = lab.lib, lab.b
    for i, greeting in enumerate(("hello", "editorial note", "welcome")):
        lib.import_stream(
            b, lab.epoch, i, [f"{greeting}. Final: stay. Evidence: run 1.".encode()], confirmed=True
        )
        if not i:
            lib.fold.ack(b, 1)
        assert lib.fold.diff(b).empty
    lib.import_stream(b, lab.epoch, 3, [b"Final: stay. Evidence: run 2."], confirmed=True)
    assert lib.fold.diff(b).changed == (b.name,)
    lib.withdraw(b, lab.epoch, 4)
    page = lab.reader.select(b.domain, b.topic)
    assert page["items"][0]["mark"]["status"] == "withdrawn"
    assert not page["sources"]
