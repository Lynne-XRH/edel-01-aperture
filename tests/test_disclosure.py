from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest

from regulator.contracts import Feedback
from regulator.disclosure import Reader
from regulator.errors import Refusal
from regulator.providers import Manual

RAW = b"<think>secret</think>Conclusion: retain the draft. Premise: permission was given. Evidence: consent form. Risk: renewal needed. Counterexample: expired form."


def prepare(lab, body=RAW):
    aid = lab.lib.import_stream(lab.b, lab.epoch, 1, [body], confirmed=True)
    source = lab.reader.select(lab.b.domain, lab.b.topic)["sources"][0]
    return aid, source["nodes"]


def test_no_implicit_original_and_one_use(lab):
    aid, nodes = prepare(lab)
    r = lab.reader
    info = r.expand(aid, nodes["4"], expected_revision=1)
    assert info["requires_grant"] and info["size_bytes"] == len(RAW)
    assert "secret" not in str(info) and "sha256" not in str(info)
    args = (aid, nodes["4"], 1, 0, len(RAW))
    with pytest.raises(Refusal, match="consent"):
        r.grant(*args)
    with pytest.raises(Refusal, match="invalid_grant"):
        r.slice("guessed", *args)
    for _ in range(2):
        token = r.grant(*args, confirmed=True)
        content, mark = r.slice(token, *args)
        assert content == RAW and mark.status == "draft" and mark.risk == "red"
        with pytest.raises(Refusal, match="invalid_grant"):
            r.slice(token, *args)
    token = r.grant(*args, confirmed=True)
    lab.clock.advance(30)
    with pytest.raises(Refusal, match="invalid_grant"):
        r.slice(token, *args)
    token = r.grant(*args, confirmed=True)
    with pytest.raises(Refusal):
        r.slice(token, aid, nodes["4"], 1, 0, 2)
    with pytest.raises(Refusal):
        r.slice(token, *args)
    with pytest.raises(Refusal):
        r.grant(aid, nodes["1"], 1, 0, 1, confirmed=True)
    with pytest.raises(Refusal, match="invalid_range"):
        r.grant(aid, nodes["4"], 1, 0, len(RAW) + 1, confirmed=True)


def test_concurrent_replay(lab):
    aid, nodes = prepare(lab)
    args = aid, nodes["4"], 1, 0, 1
    token = lab.reader.grant(*args, confirmed=True)

    def consume(_):
        try:
            return lab.reader.slice(token, *args)[0]
        except Refusal:
            return None

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(consume, range(10))).count(b"<") == 1


def test_session_and_revocation(lab):
    aid, nodes = prepare(lab)
    args = (aid, nodes["4"], 1, 0, 5)
    r = lab.reader
    other = Reader(lab.lib, lab.b.profile)
    other.select(lab.b.domain, lab.b.topic)
    token = r.grant(*args, confirmed=True)
    with pytest.raises(Refusal):
        other.slice(token, *args)
    r.control.collapse()
    with pytest.raises(Refusal):
        r.slice(token, *args)
    with pytest.raises(Refusal):
        r.grant(*args, confirmed=True)
    lab.clock.advance(61)
    assert lab.lib.clear_originals(uuid4()) == 0
    tok = r.grant(*args, confirmed=True)
    assert lab.lib.clear_originals(r.profile) == 1
    with pytest.raises(Refusal):
        r.slice(tok, *args)
    assert not list((lab.db.root / "vault").iterdir())
    assert "4" not in r.view()["sources"][0]["nodes"]
    assert r.expand(aid, nodes["3"], expected_revision=1)["items"]
    r.close()
    with pytest.raises(Refusal):
        r.view()


def test_expiration_and_dedup(lab):
    aid, nodes = prepare(lab)
    lab.clock.advance(86399)
    assert lab.reader.expand(aid, nodes["4"], expected_revision=1)["requires_grant"]
    lab.clock.advance(1)
    assert "4" not in lab.reader.view()["sources"][0]["nodes"]
    assert not list((lab.db.root / "vault").iterdir())


def test_bound_cursor_and_pages(lab):
    aid, nodes = prepare(lab)
    r = lab.reader
    for level in ("1", "2", "3"):
        items = []
        cursor = None
        while True:
            page = r.expand(aid, nodes[level], expected_revision=1, cursor=cursor)
            assert len(page["items"]) == 1
            items.extend(page["items"])
            cursor = page["cursor"]
            if not cursor:
                break
        assert len(items) >= 2 and len({item["node_id"] for item in items}) == len(items)
        assert "secret" not in str(items)
        assert all("mark" in item for item in items)
    cursor = r.expand(aid, nodes["1"], expected_revision=1)["cursor"]
    with pytest.raises(Refusal, match="cursor"):
        r.expand(aid, nodes["2"], expected_revision=1, cursor=cursor)
    cursor = r.expand(aid, nodes["3"], expected_revision=1)["cursor"]
    lab.clock.advance(60)
    with pytest.raises(Refusal, match="cursor"):
        r.expand(aid, nodes["3"], expected_revision=1, cursor=cursor)
    with pytest.raises(Refusal, match="wrong_version"):
        r.expand(aid, nodes["1"], expected_revision=3)
    with pytest.raises(Refusal, match="unreachable"):
        r.expand(aid, uuid4(), expected_revision=1)
    cursor = r.expand(aid, nodes["1"], expected_revision=1)["cursor"]
    lab.lib.import_stream(lab.b, lab.epoch, 2, [b"Final: new."], confirmed=True)
    with pytest.raises(Refusal, match="gone"):
        r.expand(aid, nodes["1"], expected_revision=1, cursor=cursor)


def test_lod_budgets_at_all_levels(lab):
    r = lab.reader
    for i in range(7):
        lab.clock.advance(86400)
        lab.lib.import_stream(lab.b, lab.epoch, i, [f"Final: pass {i}.".encode()], confirmed=True)
        v = r.select(lab.b.domain, lab.b.topic)
        feedback = Feedback(
            feedback_id=uuid4(),
            exposure_id=UUID(v["sources"][0]["exposure_id"]),
            state_version=v["state_version"],
            rating="EXPANDED",
        )
        card = r.feedback(feedback)
    assert card.baseline_level == 5
    r = Reader(lab.lib, lab.b.profile)
    provider = Manual(lab.clock, 0.1)
    provider.start(r.control.sample)
    r.control.bind(provider)
    provider.tick()
    lab.lib.import_stream(lab.b, lab.epoch, 8, [RAW], confirmed=True)
    r.select(lab.b.domain, lab.b.topic)
    for level in range(1, 6):
        if level > 1:
            for _ in range(10):
                lab.clock.advance(1)
                provider.tick()
        view = r.view()
        assert view["policy"]["level"] == level
        assert 1 <= len(view["items"]) <= level
        assert len(view["sources"]) <= view["policy"]["branch_cap"]
        assert view["policy"]["lod"] == [0, 1, 1, 2, 3][level - 1]
        assert "secret" not in str(view)
        if level >= 4:
            assert any(x.get("depends_on") for x in view["items"])
        if level == 5:
            assert any(x.get("role") == "evidence" for x in view["items"])
    provider.set(0.92)
    assert len(r.view()["items"]) == 1


def test_detection_blocks_future_projections(lab):
    aid, nodes = prepare(lab)
    row = lab.lib.row(lab.b.scope, aid)
    path = lab.lib.blobs.paths("visible", row["visible_hash"])[0]
    with path.open("r+b") as f:
        f.write(b"X")
    with pytest.raises(Refusal, match="corrupt_object"):
        lab.reader.expand(aid, nodes["3"], expected_revision=1)
    with pytest.raises(Refusal, match="corrupt_object"):
        lab.reader.view()
    assert lab.reader.control.current.level == 1


def test_direct_node_ids_and_foreign_ids(lab):
    from dataclasses import replace

    aid, nodes = prepare(lab)
    r = lab.reader
    cursor = None
    while True:
        part = r.expand(aid, nodes["2"], expected_revision=1, cursor=cursor)
        item = part["items"][0]
        if item["role"] == "conclusion":
            break
        cursor = part["cursor"]
        assert cursor
    dependency = item["depends_on"][0]
    target = item["evidence_ids"][-1]
    assert r.expand(aid, target, expected_revision=1)["items"][0]["node_id"] == target
    assert r.expand(aid, dependency, expected_revision=1)["items"][0]["role"] == "premise"
    other = replace(lab.b, source="second")
    e = lab.lib.fold.register(other)
    a2 = lab.lib.import_stream(
        other, e, 0, [b"Final: other. Evidence: small study."], confirmed=True
    )
    with pytest.raises(Refusal, match="unreachable"):
        r.expand(a2, target, expected_revision=2)
    assert r.view(branch_offset=1)["sources"][0]["artifact_id"] == str(a2)


def test_original_dedup_does_not_grant_cross_profile_access(lab):
    from dataclasses import replace

    aid, nodes = prepare(lab)
    second = replace(lab.b, profile=uuid4())
    e = lab.lib.fold.register(second)
    a2 = lab.lib.import_stream(second, e, 0, [RAW], confirmed=True)
    assert len(list((lab.db.root / "vault").iterdir())) == 2
    other = Reader(lab.lib, second.profile)
    v = other.select(second.domain, second.topic)
    with pytest.raises(Refusal):
        other.grant(aid, nodes["4"], 1, 0, 3, confirmed=True)
    assert lab.lib.clear_originals(lab.b.profile) == 1
    assert len(list((lab.db.root / "vault").iterdir())) == 2
    args = a2, v["sources"][0]["nodes"]["4"], 1, 0, 7
    assert other.slice(other.grant(*args, confirmed=True), *args)[0] == b"<think>"
    lab.lib.clear_originals(second.profile)
    assert not list((lab.db.root / "vault").iterdir())


def test_exposure_created_when_expanding_a_long_conclusion(lab):
    aid, nodes = prepare(lab, ("结论：" + "需要确认" * 10 + "。").encode())
    assert lab.reader.view()["sources"][0]["exposure_id"] is None
    page = lab.reader.expand(aid, nodes["1"], expected_revision=1)
    assert page["exposure_id"]
    assert (
        lab.reader.feedback(
            Feedback(
                feedback_id=uuid4(),
                exposure_id=UUID(page["exposure_id"]),
                state_version=page["state_version"],
                rating="COMFORTABLE",
            )
        ).review_count
        == 1
    )


def test_grant_invalid_after_spike_and_full_recovery(lab):
    aid, nodes = prepare(lab)
    r = lab.reader
    src = Manual(lab.clock)
    src.start(r.control.sample)
    r.control.bind(src)
    src.tick()
    args = (aid, nodes["4"], 1, 0, 7)
    tok = r.grant(*args, confirmed=True)
    src.set(0.9)
    src.set(0.2)
    for _ in range(6):
        lab.clock.advance(1)
        src.tick()
    assert not r.control.current.locked
    with pytest.raises(Refusal, match="grant"):
        r.slice(tok, *args)


def test_clear_removes_identical_visible_copy_but_keeps_selected_evidence(lab):
    marker = "personal introduction unrelated to the decision"
    body = (marker + ". Conclusion: pause. Evidence: backlog increased.").encode()
    aid, nodes = prepare(lab, body)
    row = lab.lib.row(lab.b.scope, aid)
    assert row["visible_hash"] == row["raw_hash"]
    assert lab.lib.clear_originals(lab.b.profile) == 1
    assert not list((lab.db.root / "visible").iterdir())
    assert not list((lab.db.root / "vault").iterdir())
    row = lab.lib.row(lab.b.scope, aid)
    assert marker not in str(dict(row))
    page = lab.reader.expand(aid, nodes["3"], expected_revision=1)
    assert "backlog increased" in page["items"][0]["text"]
    assert "checksum" not in page["items"][0]


def test_bad_visible_copy_does_not_block_clearing(lab):
    aid, _ = prepare(lab)
    row = lab.lib.row(lab.b.scope, aid)
    lab.lib.blobs.paths("visible", row["visible_hash"])[0].unlink()
    assert lab.lib.clear_originals(lab.b.profile) == 1
    assert not list((lab.db.root / "vault").iterdir())
