from pathlib import Path

import pytest

from regulator.contracts import DagNode, Evidence, LodPyramid
from regulator.engines.entropy import Features, meter
from regulator.engines.offline import Reading, distill
from regulator.errors import Refusal

CASES = (Path(__file__).parent / "fixtures/reading.tsv").read_text().splitlines()


def test_labeled_readings(lab):
    assert len(CASES) == len(set(CASES)) == 60
    hits = 0
    supported = 0
    for i, record in enumerate(CASES):
        label, answer, premise, limit, proof = record.split("\t")
        zh = i < 30
        filler = (
            "会议记录保存在资料库中，各次观测按照时间顺序独立整理。\n"
            if zh
            else "The notes for this meeting are ordered by date and stored in the archive.\n"
        ) * 120
        options = (
            "方案A：分批。\n方案B：一次完成。\n"
            if zh
            else "Option A: use a batch.\nOption B: use a single step.\n"
        )
        lead = (label if label != "-" else "") + answer + "\n"
        context = (
            ("前提：" if zh else "Premise: ")
            + premise
            + "\n"
            + ("证据：" if zh else "Evidence: ")
            + proof
            + "\n"
        )
        raw = (
            lead + filler + options + context + limit
            if label == "-" or i % 2 == 0
            else filler + context + options + limit + "\n" + lead
        )
        aid = lab.lib.import_stream(lab.b, lab.epoch, i, [raw.encode()], confirmed=True)
        row = lab.lib.row(lab.b.scope, aid)
        p = LodPyramid.model_validate_json(row["pyramid"])
        hits += int(p.lod1[0].text == answer)
        assert limit in [x.text for x in p.lod1], i
        assert premise in "".join(c.text for c in p.lod1), i
        assert p.lod0.role == "status" or limit in p.lod0.text
        assert len(p.lod0.text.encode()) <= 96
        assert lab.lib.report(lab.b).options == 2
        dag = []
        proofs = []
        for node in lab.db.conn.execute(
            "SELECT * FROM nodes WHERE artifact=? ORDER BY layer,pos", (str(aid),)
        ):
            if node["layer"] == 2:
                dag.append(DagNode.model_validate_json(node["data"]))
            else:
                proofs.append(Evidence.model_validate_json(node["data"]))
        assert any(lab.lib.visible_range(row, e.span).endswith(proof) for e in proofs)
        assert any(e.relation in ("limits", "counterexample") for e in proofs)
        assert dag[-1].depends_on
        Reading(p, dag, proofs, Features(), 0).verify(len(raw.encode()))
        for claim in [p.lod0, *p.lod1, *[n.claim for n in dag]]:
            if claim.role != "status":
                supported += 1
                assert claim.text == " ".join(lab.lib.visible_range(row, s) for s in claim.spans)
        assert len(p.lod1) <= 3
    print("A06", hits, "/60, checked claim occurrences", supported)
    assert hits >= 54


def test_determinism_and_invalid_dag(lab):
    text = "结论：采用分批发布。前提：准备完成。反例：窄屏失败。"
    aid = lab.lib.import_stream(lab.b, lab.epoch, 1, [text.encode()], confirmed=True)
    p = LodPyramid.model_validate_json(lab.lib.row(lab.b.scope, aid)["pyramid"])

    def repeat():
        return distill([(0, text)], 1.0, aid, p.lod4.ref, "agent", confirmed=True)

    r = repeat()
    assert r == repeat()
    r.dag[0] = r.dag[0].model_copy(update={"depends_on": [r.dag[-1].claim.node_id]})
    with pytest.raises(Refusal, match="dag"):
        r.verify(len(text.encode()))
    r = repeat()
    r.proofs[0] = r.proofs[0].model_copy(
        update={"span": r.proofs[0].span.model_copy(update={"end": 9999})}
    )
    with pytest.raises(Refusal, match="span"):
        r.verify(len(text.encode()))


def test_pressure_features(lab):
    text = "API CPU JSON LLM\n分支A\n分支B\n选项A：使用。\n选项B：停止。\n若成功，如果有效。结论：保留。"
    aid = lab.lib.import_stream(lab.b, lab.epoch, 1, [text.encode()], confirmed=True)
    lab.lib.glossary(lab.b.domain, ["api", "cpu"])
    e = lab.lib.report(lab.b)
    assert (e.novelty, e.nesting, e.parallelism, e.choice_load, e.uncertainty) == (
        0.5,
        0.5,
        0.25,
        0.25,
        0.5,
    )
    assert e.score == pytest.approx(0.4125)
    assert e.glossary_version == 1
    assert meter([Features()], aid, 1, lab.clock.utc(), flips=4).score >= 0.8


def test_split_negation_and_partial_coverage(lab):
    text = "记录。" * 100000 + "结论：不应上线。"
    aid = lab.lib.import_stream(lab.b, lab.epoch, 1, [text.encode()], confirmed=True)
    r = lab.lib.report(lab.b)
    assert r.coverage < 1 and r.score >= 0.6
    p = LodPyramid.model_validate_json(lab.lib.row(lab.b.scope, aid)["pyramid"])
    assert p.lod0.role == "status"
    aid = lab.lib.import_stream(
        lab.b, lab.epoch, 2, [("结论：" + "发布" * 60 + "不能执行。").encode()], confirmed=True
    )
    p = LodPyramid.model_validate_json(lab.lib.row(lab.b.scope, aid)["pyramid"])
    assert p.lod0.role == "status" and p.lod1[0].role == "status"


def test_conflicting_conclusions_never_collapsed_into_fact(lab):
    seq = 1
    for text in ["Final: Deploy today. Final: Do not deploy.", "结论：同意。结论：反对。"]:
        aid = lab.lib.import_stream(lab.b, lab.epoch, seq, [text.encode()], confirmed=True)
        p = LodPyramid.model_validate_json(lab.lib.row(lab.b.scope, aid)["pyramid"])
        assert p.mark.status == "disputed" and p.mark.risk == "red"
        assert p.lod0.role == "status"
        assert [x.role for x in p.lod1] == ["status", "uncertainty", "uncertainty"]
        assert all(x.text in text for x in p.lod1[1:])
        seq += 1
