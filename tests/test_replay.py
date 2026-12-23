from pathlib import Path
from uuid import UUID, uuid4

from regulator.contracts import Feedback
from regulator.replay import Replay, examples


def test_six_replays_and_isolated_database():
    result = examples()
    assert [x["level"] for x in result] == [1, 5, 4, 2, 2, 1]
    assert result[-1]["recovery"][5] == {"level": 1, "locked": False}
    assert result[-1]["recovery"][45] == {"level": 5, "locked": False}
    with Replay() as sim:
        folder = Path(sim.tmp.name)
        view = sim.submit("engineering", "结论：保留版本。")
        first = sim.reader.feedback(
            Feedback(
                feedback_id=uuid4(),
                exposure_id=UUID(view["sources"][0]["exposure_id"]),
                state_version=0,
                rating="COMFORTABLE",
            )
        )
        sim.jump_days(30)
        state = sim.reader.memory.state(sim.reader.profile, "engineering")
        assert state.retrievability < first.retrievability
        assert "4" not in sim.reader.view()["sources"][0]["nodes"]
    assert not folder.exists()
