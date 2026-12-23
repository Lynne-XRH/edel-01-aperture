from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from importlib.metadata import version
from uuid import UUID, uuid4

import pytest
from fsrs import Card, Rating, Scheduler

from regulator.contracts import Feedback
from regulator.disclosure import Reader
from regulator.errors import Refusal
from regulator.library import Library
from regulator.regulation.memory import Memory
from regulator.storage.database import Database


def request(view, rating):
    return Feedback(
        feedback_id=uuid4(),
        exposure_id=UUID(view["sources"][0]["exposure_id"]),
        state_version=view["state_version"],
        rating=rating,
    )


def expose(lab, i, body=None):
    lab.lib.import_stream(
        lab.b, lab.epoch, i, [body or f"Conclusion: use plan {i}.".encode()], confirmed=True
    )
    return lab.reader.select(lab.b.domain, lab.b.topic)


def test_compare_against_pinned_library(lab):
    assert version("fsrs") == "6.3.4"
    memory = lab.reader.memory
    b = lab.b
    cold = memory.state(b.profile, b.domain)
    assert cold.card.last_review is None and cold.retrievability is None
    scheduler = Scheduler(enable_fuzzing=False)
    card = Card.from_json(cold.card.model_dump_json())
    ratings = {"EXPANDED": Rating.Easy, "COMFORTABLE": Rating.Good, "OVERLOADED": Rating.Again}
    for i, (days, rating) in enumerate(
        [
            (0, "COMFORTABLE"),
            (0, "COMFORTABLE"),
            (1, "EXPANDED"),
            (2, "OVERLOADED"),
            (3, "COMFORTABLE"),
            (7, "EXPANDED"),
            (14, "EXPANDED"),
            (30, "COMFORTABLE"),
        ]
    ):
        lab.clock.advance(days * 86400 + 605)
        view = expose(lab, i)
        r = request(view, rating)
        card, _ = scheduler.review_card(card, ratings[rating], review_datetime=lab.clock.utc())
        state = lab.reader.feedback(r)
        assert state.card.card_id == card.card_id
        assert state.card.due == card.due
        assert state.card.last_review == card.last_review
        assert state.card.step == card.step and state.card.state == int(card.state)
        assert state.card.difficulty == pytest.approx(card.difficulty, abs=1e-8)
        assert state.card.stability == pytest.approx(card.stability, abs=1e-8)
        assert state.state_version == i + 1
        assert state.reviewed_days == max(1, i)
        if rating == "OVERLOADED":
            assert lab.reader.control.current.locked
        assert state == lab.reader.feedback(r)
        assert lab.db.conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == i + 1
    old = memory.state(b.profile, b.domain)
    lab.reader.control.collapse()
    assert memory.state(b.profile, b.domain) == old
    curve = memory.curve(b.profile, b.domain)
    for x, day in zip(curve, [0, 1, 7, 30], strict=True):
        want = scheduler.get_card_retrievability(
            card, current_datetime=lab.clock.utc() + timedelta(days=day)
        )
        assert abs(want - x.retrievability) < 1e-8
    assert [s.retrievability for s in curve] == sorted(
        [s.retrievability for s in curve], reverse=True
    )
    lab.clock.advance(30 * 86400)
    assert memory.state(b.profile, b.domain) == curve[-1]
    assert memory.state(b.profile, "math").review_count == 0
    assert memory.state(uuid4(), b.domain).review_count == 0


def test_idempotency_and_stale_tabs(lab):
    v = expose(lab, 1)
    other = Reader(lab.lib, lab.b.profile)
    duplicate = request(other.select(lab.b.domain, lab.b.topic), "EXPANDED")
    r = request(v, "COMFORTABLE")
    with ThreadPoolExecutor(6) as pool:
        states = list(pool.map(lab.reader.feedback, [r] * 12))
    assert all(s == states[0] and s.review_count == 1 for s in states)
    with pytest.raises(Refusal, match="stale_card"):
        other.feedback(duplicate)
    with pytest.raises(Refusal, match="feedback_conflict"):
        lab.reader.feedback(r.model_copy(update={"rating": "EXPANDED"}))
    with pytest.raises(Refusal, match="invalid_exposure"):
        lab.reader.feedback(r.model_copy(update={"feedback_id": uuid4()}))
    new = request(lab.reader.view(), "COMFORTABLE")
    with pytest.raises(Refusal, match="duplicate_review"):
        lab.reader.feedback(new)
    lab.clock.advance(600)
    assert lab.reader.feedback(new).review_count == 2


def test_withdrawal_and_ineligible_views(lab):
    v = expose(lab, 1)
    r = request(v, "EXPANDED")
    lab.lib.withdraw(lab.b, lab.epoch, 2)
    with pytest.raises(Refusal):
        lab.reader.feedback(r)
    lab.lib.import_stream(lab.b, lab.epoch, 3, [b"plain text"])
    assert lab.reader.view()["sources"][0]["exposure_id"] is None
    other = replace(lab.b, domain="science")
    e = lab.lib.fold.register(other)
    lab.lib.import_stream(other, e, 0, [b"Conclusion: test."], confirmed=True)
    lab.reader.select(other.domain, other.topic)
    assert lab.reader.control.current.level == 1
    assert lab.reader.memory.state(lab.b.profile, lab.b.domain).review_count == 0


def test_restart_demo_separation_and_maintenance(lab, tmp_path):
    b = lab.b
    r = request(expose(lab, 1), "COMFORTABLE")
    real = lab.reader.feedback(r)
    root = tmp_path / "separate-demo"
    with Database(root) as demo_db:
        demo = Library(demo_db, lab.clock)
        demo_reader = Reader(demo, b.profile)
        epoch = demo.fold.register(b)
        demo.import_stream(b, epoch, 0, [b"Conclusion: second setting."], confirmed=True)
        demo_reader.feedback(request(demo_reader.select(b.domain, b.topic), "EXPANDED"))
        assert demo_reader.memory.state(b.profile, b.domain).card.difficulty != real.card.difficulty
    assert lab.reader.memory.state(b.profile, b.domain) == real
    with Database(root) as restarted:
        memory = Memory(restarted, lab.clock)
        assert memory.state(b.profile, b.domain).review_count == 1
    lab.clock.advance(91 * 86400)
    lab.reader.feedback(request(expose(lab, 2), "EXPANDED"))
    assert lab.db.conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 1
    assert lab.db.conn.execute("SELECT SUM(reviews) FROM history").fetchone()[0] == 2


def test_card_restart_is_exact_and_configuration_pinned(lab, tmp_path):
    b = lab.b
    path = tmp_path / "restart"
    with Database(path) as db:
        lib = Library(db, lab.clock)
        epoch = lib.fold.register(b)
        lib.import_stream(b, epoch, 1, [b"Conclusion: first."], confirmed=True)
        reader = Reader(lib, b.profile)
        f = request(reader.select(b.domain, b.topic), "EXPANDED")
        original = reader.feedback(f)
        curve = reader.memory.curve(b.profile, b.domain)
    with Database(path) as db:
        lib = Library(db, lab.clock)
        reader = Reader(lib, b.profile)
        assert reader.memory.state(b.profile, b.domain) == original
        assert reader.memory.curve(b.profile, b.domain) == curve
        assert reader.feedback(f) == original
        assert db.conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 1
        with db.write() as conn:
            conn.execute("INSERT INTO configs VALUES('unknown','{}')")
            conn.execute("UPDATE cards SET config='unknown'")
        with pytest.raises(Refusal, match="config_migration"):
            reader.memory.state(b.profile, b.domain)
