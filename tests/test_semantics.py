"""A12/A13. Exercise the real importer, fold, projections and local preflight."""

import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest

from regulator.contracts import Feedback, LodPyramid
from regulator.disclosure import Reader
from regulator.engines import remote
from regulator.errors import Refusal
from regulator.folding import CONFLICT, compare_conditions
from regulator.providers import Manual


def publish(lab, text, source="agent", seq=1):
    branch = replace(lab.b, source=source)
    epoch = lab.epoch if source == lab.b.source else lab.lib.fold.register(branch)
    aid = lab.lib.import_stream(branch, epoch, seq, [text.encode()], confirmed=True)
    return lab.lib.row(branch.scope, aid)


def open_topic(lab):
    signal = Manual(lab.clock, 0.1)
    signal.start(lab.reader.control.sample)
    lab.reader.control.bind(signal)
    signal.tick()
    lab.reader.select(lab.b.domain, lab.b.topic)
    return signal


def projections(reader, offset=0):
    yield reader.view(branch_offset=offset)
    for level in range(1, 6):
        v = reader.view(preview_level=level, branch_offset=offset)
        assert v["policy"]["level"] == min(level, v["policy"]["ceiling"])
        assert len(v["items"]) <= v["policy"]["chunk_cap"]
        assert all(not s["exposure_id"] and not s["nodes"] for s in v["sources"])
        yield v


def pages(reader, source, layer):
    cursor = None
    for _ in range(64):
        result = reader.expand(
            UUID(source["artifact_id"]),
            source["nodes"][layer],
            expected_revision=source["revision"],
            cursor=cursor,
        )
        yield result
        cursor = result["cursor"]
        if not cursor:
            return
    pytest.fail("Expansion did not terminate within the evidence budget")


def visible(page):
    return " ".join([page.get("advisory") or "", *(item["text"] for item in page["items"])])


@pytest.mark.parametrize(
    ("body", "action", "constraint"),
    [
        ("结论：可以上线。前提：必须先通过回滚演练。", "可以上线", "必须先通过回滚演练"),
        ("前提：须先通过验收。结论：可以发布。", "可以发布", "须先通过验收"),
        ("结论：可以发布。须先通过验收。", "可以发布", "须先通过验收"),
        ("结论：可以导出。仅限管理员使用。", "可以导出", "仅限管理员"),
        ("仅限管理员使用。结论：可以导出。", "可以导出", "仅限管理员"),
        ("结论：除非完成复核，否则不得发布。", "不得发布", "除非完成复核"),
        (
            "Conclusion: Deploy. Premise: A rollback drill must pass first.",
            "Deploy",
            "must pass first",
        ),
        (
            "Restricted to administrators. Final: Export allowed.",
            "Export allowed",
            "Restricted to administrators",
        ),
        ("Conclusion: Ship. Only if tests pass.", "Ship", "Only if tests pass"),
        ("Conclusion: Release only if tests pass.", "Release", "only if tests pass"),
    ],
    ids=[
        "premise",
        "front-premise",
        "imperative",
        "scope",
        "front-scope",
        "unless",
        "premise-en",
        "scope-en",
        "only-if",
        "inline-only-if",
    ],
)
def test_short_conditions_are_traceable_at_every_level(lab, body, action, constraint):
    row = publish(lab, body)
    open_topic(lab)
    pyramid = LodPyramid.model_validate_json(row["pyramid"])
    for text, span in zip(pyramid.conditions, pyramid.condition_spans, strict=True):
        assert text == lab.lib.visible_range(row, span)
    landing = pyramid.lod0
    assert len(landing.text.encode()) <= 96
    assert action in landing.text and constraint in landing.text
    assert landing.text == " ".join(lab.lib.visible_range(row, span) for span in landing.spans)
    for page in projections(lab.reader):
        assert action in visible(page) and constraint in visible(page)
    source = lab.reader.view()["sources"][0]
    for layer in ("1", "2"):
        expanded = " ".join(visible(p) for p in pages(lab.reader, source, layer))
        assert action in expanded and constraint in expanded
    content = remote.select(lab.reader, "test").content
    assert action in content and constraint in content


def test_real_grade_changes_keep_scope_and_corrected_conclusion(lab):
    for day in range(7):
        lab.clock.advance(86400)
        publish(lab, f"结论：阶段 {day} 已完成。", seq=day + 1)
        v = lab.reader.select(lab.b.domain, lab.b.topic)
        lab.reader.feedback(
            Feedback(
                feedback_id=uuid4(),
                exposure_id=UUID(v["sources"][0]["exposure_id"]),
                state_version=v["state_version"],
                rating="EXPANDED",
            )
        )
    publish(lab, "结论：取消导出。更正：允许导出。仅限管理员使用。", seq=8)
    lab.reader.close()
    lab.reader = Reader(lab.lib, lab.b.profile)
    signal = open_topic(lab)
    # A fresh controller at the domain's earned baseline, without any UI preview.
    for level in range(1, 6):
        if level > 1:
            for _ in range(10):
                lab.clock.advance(1)
                signal.tick()
        page = lab.reader.view()
        assert page["policy"]["level"] == level
        assert "取消导出" not in visible(page)
        assert "允许导出" in visible(page) and "仅限管理员" in visible(page)


def test_condition_too_long_for_landing_requires_drilldown(lab):
    condition = "必须先完成两次独立的回滚演练并由值班负责人和发布负责人共同签字确认后方可执行"
    assert 96 < len(condition.encode()) < 256
    publish(lab, f"结论：可以上线。前提：{condition}。")
    open_topic(lab)
    single = lab.reader.view()
    assert single["items"][0]["role"] == "status"
    assert "可以上线" not in visible(single)
    assert len(single["items"][0]["text"].encode()) <= 96
    assert condition in visible(lab.reader.view(preview_level=3))
    assert condition in remote.select(lab.reader, "test").content


def test_unrepresentable_condition_blocks_remote_candidate(lab):
    condition = "必须先完成" + "独立验收和" * 24 + "回滚演练"
    publish(lab, f"结论：可以上线。前提：{condition}。")
    open_topic(lab)
    for page in projections(lab.reader):
        assert page["items"][0]["role"] == "status"
    with pytest.raises(Refusal, match="^missing_conditions$"):
        remote.select(lab.reader, "test")


@pytest.mark.parametrize(
    ("body", "old", "new"),
    [
        ("结论：可以上线。更正：暂缓上线，等待回滚演练。", "可以上线", "暂缓上线"),
        ("结论：批准上线。改为：暂缓上线。", "批准上线", "暂缓上线"),
        ("决定：推迟发版。修正：同意发版。", "推迟发版", "同意发版"),
        ("Conclusion: Ship now. Correction: Wait for review.", "Ship now", "Wait for review"),
        (
            "Final: Publish immediately. Update: Delay release.",
            "Publish immediately",
            "Delay release",
        ),
        ("Conclusion: Ship now. Wait for review instead.", "Ship now", "Wait for review"),
    ],
    ids=["correction", "changed-to", "revised", "correction-en", "update-en", "instead"],
)
def test_correction_replaces_superseded_spans(lab, body, old, new):
    row = publish(lab, "<think>DRAFT_ONLY</think>" + body)
    open_topic(lab)
    p = LodPyramid.model_validate_json(row["pyramid"])
    assert any(old in lab.lib.visible_range(row, span) for span in p.superseded)
    assert new in p.lod1[0].text
    for page in projections(lab.reader):
        assert page["advisory"] and new in visible(page) and old not in visible(page)
    source = lab.reader.view()["sources"][0]
    for layer in source["nodes"]:
        entries = list(pages(lab.reader, source, layer))
        if layer in ("1", "2"):
            assert any(new in visible(page) for page in entries)
        assert all(old not in visible(page) for page in entries)
    request = remote.select(lab.reader, "test").content
    assert new in request and old not in request and "DRAFT_ONLY" not in request


@pytest.mark.parametrize(
    "body",
    [
        "结论：可以上线。撤回上述决定。",
        "Conclusion: Ship now. Retraction: Previous decision withdrawn.",
    ],
    ids=["withdrawn", "withdrawn-en"],
)
def test_withdrawal_never_republishes_previous_claim(lab, body):
    publish(lab, body)
    open_topic(lab)
    for page in projections(lab.reader):
        assert "可以上线" not in visible(page) and "Ship now" not in visible(page)
        assert not any(s["exposure_id"] for s in page["sources"])
    with pytest.raises(Refusal):
        remote.select(lab.reader, "test")


@pytest.mark.parametrize(
    ("body", "decision"),
    [
        ("结论：保持现状。双方没有分歧。", "保持现状"),
        ("无冲突。结论：保留旧版。", "保留旧版"),
        ("No disagreement. Conclusion: Keep the current plan.", "Keep the current plan"),
        ("Final: Proceed. There is no conflict.", "Proceed"),
        ("背景：我们讨论了三个方案。最终大家选了方案乙。", "方案乙"),
        ("我们最终选择了方案丙。背景：昨天开始讨论。", "方案丙"),
        ("Background: We discussed three options. We ultimately chose option B.", "option B"),
    ],
    ids=[
        "no-disagreement",
        "no-conflict",
        "no-disagreement-en",
        "no-conflict-en",
        "narrative",
        "front-narrative",
        "narrative-en",
    ],
)
def test_negated_disputes_and_narrative_choices(lab, body, decision):
    publish(lab, body)
    open_topic(lab)
    for page in projections(lab.reader):
        assert decision in page["items"][0]["text"]
        assert page["items"][0]["mark"]["status"] != "disputed"
        assert "conflict" not in page["entropy"]["flags"]
    assert decision in remote.select(lab.reader, "test").content


@pytest.mark.parametrize(
    "body",
    ["背景：我们讨论了三个方案。", "Background: Three options were discussed."],
    ids=["zh", "en"],
)
def test_background_alone_is_not_a_decision(lab, body):
    publish(lab, body)
    open_topic(lab)
    assert all(page["items"][0]["role"] == "status" for page in projections(lab.reader))
    with pytest.raises(Refusal):
        remote.select(lab.reader, "test")


def test_withdrawn_and_intermediate_decisions_stay_out_of_remote_selection(lab):
    row = publish(lab, "结论：批准全部上线。更正：暂停发布。修正：只读试点。仅限管理员。")
    open_topic(lab)
    pyramid = LodPyramid.model_validate_json(row["pyramid"])
    withdrawn = " ".join(lab.lib.visible_range(row, s) for s in pyramid.superseded)
    assert "批准全部上线" in withdrawn and "暂停发布" in withdrawn
    snapshots = [visible(page) for page in projections(lab.reader)]
    snapshots.append(remote.select(lab.reader, "test").content)
    for body in snapshots:
        assert "批准全部上线" not in body and "暂停发布" not in body
        assert "只读试点" in body and "仅限管理员" in body


def test_remote_outline_cannot_drop_scope_even_with_exact_quote(lab):
    publish(lab, "结论：可以导出。仅限管理员使用。")
    open_topic(lab)
    selection = remote.select(lab.reader, "test")
    proposal = {
        "outline": [{"id": 1, "text": "可以导出。"}],
        "terms": [],
        "dependencies": [],
        "branches": [],
        "options": [],
        "uncertain": [],
    }
    assert "仅限管理员" in selection.content and "可以导出。" in selection.citations[0].text
    raw = json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": json.dumps(proposal)}}]}
    ).encode()
    with pytest.raises(Refusal):
        remote.review(raw, selection, lab.reader)


@pytest.fixture(params=[False, True], ids=["A-first", "B-first"])
def pair(lab, request):
    def prepare(lead, left, right):
        entries = [("alpha", left), ("beta", right)]
        if request.param:
            entries.reverse()
        for source, condition in entries:
            publish(lab, lead + condition, source)
        open_topic(lab)
        return lab.reader

    return prepare


def test_identical_conditions_preserve_sources_at_all_levels(pair):
    premise = "前提：只允许在工作日发布。"
    reader = pair("结论：可以上线。", premise, premise)
    for page in projections(reader):
        lead = page["items"][0]
        assert "工作日" in visible(page)
        assert lead["mark"]["status"] == "converged"
        assert set(lead["mark"]["source_ids"]) == {"alpha", "beta"}
        assert sum(item["role"] == "conclusion" for item in page["items"]) == 1


@pytest.mark.parametrize(
    ("left", "right", "terms"),
    [
        ("前提：必须先通过测试。", "前提：必须先完成备份。", ("测试", "备份")),
        ("前提：仅限 09:00–12:00。", "前提：仅限 10:00–14:00。", ("09:00", "14:00")),
    ],
    ids=["independent", "overlap"],
)
def test_different_but_compatible_conditions_need_notice(pair, left, right, terms):
    reader = pair("结论：可以上线。", left, right)
    assert reader.control.status != "disputed"
    for page in projections(reader):
        assert not page["warnings"] & CONFLICT
        assert any(label in visible(page) for label in ("差异", "不同", "不一致", "有别", "需核对"))
        assert not any(
            i["mark"]["status"] == "converged" and len(i["mark"]["source_ids"]) > 1
            for i in page["items"]
        )
    expanded = {}
    for index in (0, 1):
        s = reader.view(branch_offset=index)["sources"][0]
        summary = list(pages(reader, s, "1"))
        assert all(p["advisory"] for p in summary)
        expanded[summary[0]["mark"]["source_ids"][0]] = " ".join(visible(p) for p in summary)
    assert terms[0] in expanded["alpha"] and terms[1] in expanded["beta"]


@pytest.mark.parametrize(
    ("lead", "left", "right", "terms"),
    [
        (
            "结论：可以上线。",
            "前提：只允许在工作日发布。",
            "前提：只允许在周末发布。",
            ("工作日", "周末"),
        ),
        ("结论：可以导出。", "前提：仅限管理员。", "前提：全部用户。", ("管理员", "全部用户")),
        (
            "结论：可以上线。",
            "前提：仅限 09:00–11:00。",
            "前提：仅限 14:00–16:00。",
            ("09:00", "14:00"),
        ),
        (
            "结论：可以上线。",
            "前提：延迟必须低于 100 ms。",
            "前提：延迟必须高于 200 ms。",
            ("100", "200"),
        ),
        ("结论：可以导出。", "前提：允许访客导出。", "前提：禁止访客导出。", ("允许", "禁止")),
        (
            "Conclusion: Deploy. ",
            "Premise: Weekdays only.",
            "Premise: Weekends only.",
            ("weekdays", "weekends"),
        ),
    ],
    ids=["weekdays", "scope", "time", "threshold", "permission", "weekdays-en"],
)
def test_mutually_exclusive_conditions_never_form_consensus(lab, pair, lead, left, right, terms):
    reader = pair(lead, left, right)
    assert lab.lib.fold.disputed(lab.b)
    assert lab.lib.fold.diff(lab.b).warnings & CONFLICT
    reader.lib.fold.ack(lab.b, reader.version)
    # Acknowledging the notification cannot resolve a live disagreement.
    assert reader.lib.fold.disputed(lab.b)
    for index in (0, 1):
        for page in projections(reader, index):
            assert page["policy"]["ceiling"] <= 2
            assert "conflict" in page["entropy"]["flags"]
            assert all(
                i["mark"]["status"] == "disputed" and i["mark"]["risk"] == "red"
                for i in page["items"]
            )
            assert not any(s["exposure_id"] for s in page["sources"])
            assert any(label in visible(page) for label in ("互斥", "冲突", "分歧", "未形成"))
            if page["policy"]["level"] == 2:
                assert all(term in visible(page).casefold() for term in terms)
        s = reader.view(branch_offset=index)["sources"][0]
        for layer in s["nodes"]:
            for expanded in pages(reader, s, layer):
                assert expanded["mark"]["status"] == "disputed"
                assert expanded["mark"]["risk"] == "red"
                assert expanded["advisory"] and not expanded.get("exposure_id")
                assert all(i["mark"]["status"] == "disputed" for i in expanded["items"])
    with pytest.raises(Refusal):
        remote.select(reader, "test")


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("延迟 < 100ms", "延迟 > 0.2 秒", "conflict"),
        ("延迟小于100ms", "延迟高于0.02秒", "different"),
        ("延迟小于100ms", "CPU 高于90%", "different"),
        ("22:00–02:00", "01:00–03:00", "different"),
        ("延迟 <= 100ms", "延迟 >= 100ms", "different"),
        ("前提：只允许在工作日发布。", "条件：只允许在工作日发布。", "same"),
        ("延迟 < 100ms", "延迟 >= 100ms", "conflict"),
        ("延迟 < 100ms", "延迟 ≥ 0.1s", "conflict"),
        ("权限：允许。", "权限：禁止。", "conflict"),
        ("条件：允许访客查看。", "条件：禁止访客删除。", "different"),
    ],
    ids=[
        "cross-unit",
        "cross-unit-overlap",
        "different-metrics",
        "overnight",
        "inclusive",
        "same-reordered",
        "exclusive",
        "unicode",
        "opposite-permissions",
        "distinct-actions",
    ],
)
def test_symmetric_condition_boundaries(left, right, expected):
    a = ("前提：必须先通过测试。", left)
    b = (right, "前提：必须先通过测试。")
    assert compare_conditions(a, b) == compare_conditions(b, a) == expected


@pytest.mark.parametrize(
    ("body", "action", "scope"),
    [
        ("结论：可以上线，但须先完成演练。", "可以上线", "须先完成演练"),
        ("结论：可以导出，仅限管理员。", "可以导出", "仅限管理员"),
        ("结论：可以上线。测试必须全部通过。", "可以上线", "测试必须全部通过"),
        (
            "Conclusion: Export, restricted to administrators.",
            "Export",
            "restricted to administrators",
        ),
        ("Conclusion: Release. Tests must pass.", "Release", "Tests must pass"),
        ("结论：可以上线。Only if tests pass.", "可以上线", "Only if tests pass"),
        ("结论：允许发布。适用范围：内部成员。", "允许发布", "内部成员"),
        (
            "Conclusion: Deploy. Unless the rollback drill fails.",
            "Deploy",
            "Unless the rollback drill fails",
        ),
    ],
)
def test_qualifiers_cannot_be_lost_on_direct_dag_lookup(lab, body, action, scope):
    row = publish(lab, body)
    open_topic(lab)
    p = LodPyramid.model_validate_json(row["pyramid"])
    direct = lab.reader.expand(p.artifact_id, p.lod1[0].node_id, expected_revision=p.revision)
    for text in [
        visible(direct),
        *(visible(page) for page in projections(lab.reader)),
        remote.select(lab.reader, "test").content,
    ]:
        assert action in text and scope in text


def test_remote_reserves_every_required_condition_before_evidence(lab):
    body = "结论：可以上线。前提：测试通过。须先备份。仅限工作日。"
    row = publish(lab, body + "证据：样本数。" * 100)
    open_topic(lab)
    p = LodPyramid.model_validate_json(row["pyramid"])
    assert len(p.conditions) == 3
    assert len(p.lod1) == 3
    selection = remote.select(lab.reader, "test")
    assert len(selection.body) <= 16384
    for condition in p.conditions:
        assert any(
            c.text == condition and c.role in {"premise", "uncertainty"}
            for c in selection.citations
        )
        assert all(condition in visible(page) for page in projections(lab.reader))


@pytest.mark.parametrize(
    "body",
    [
        "结论：可以发布。前提：待定。",
        "Final: Release. Only if TBD.",
        "结论：可以导出。权限：未提供。",
    ],
)
def test_incomplete_conditions_conservatively_abstain(lab, body):
    publish(lab, body)
    open_topic(lab)
    for v in projections(lab.reader):
        assert v["items"][0]["role"] == "status"
        assert not any(s["exposure_id"] for s in v["sources"])
    with pytest.raises(Refusal, match="^missing_conditions$"):
        remote.select(lab.reader, "test")


def test_old_summary_requires_reimport_and_old_node_is_inaccessible(lab):
    row = publish(lab, "结论：可以上线。")
    data = json.loads(row["pyramid"])
    data["ruleset"] = "offline.1"
    for name in (
        "stance",
        "advisory",
        "conditions",
        "condition_spans",
        "conditions_complete",
        "superseded",
    ):
        data.pop(name)
    with lab.db.write() as c:
        c.execute("UPDATE artifacts SET pyramid=? WHERE id=?", (json.dumps(data), row["id"]))
    open_topic(lab)
    for page in projections(lab.reader):
        assert "可以上线" not in visible(page)
        assert "重新导入" in visible(page)
    assert "4" in lab.reader.view()["sources"][0]["nodes"]
    with pytest.raises(Refusal, match="unreachable"):
        lab.reader.expand(
            UUID(row["id"]), UUID(data["lod1"][0]["node_id"]), expected_revision=data["revision"]
        )
    with pytest.raises(Refusal, match="^missing_conditions$"):
        remote.select(lab.reader, "test")


@pytest.mark.parametrize(
    ("lead", "left", "right"),
    [
        ("结论：可以上线，", "仅限工作日。", "仅限周末。"),
        ("结论：可以上线。", "延迟 < 100ms。", "延迟 >= 100ms。"),
        ("Conclusion: Export, ", "restricted to administrators.", "restricted to all users."),
        ("Conclusion: Deploy ", "only if latency < 100ms.", "only if latency >= 100ms."),
    ],
)
def test_conflict_with_inline_and_unlabelled_conditions(pair, lead, left, right):
    reader = pair(lead, left, right)
    for page in projections(reader):
        assert page["warnings"] & CONFLICT
        assert page["policy"]["ceiling"] <= 2
        assert "互斥" in visible(page)


@pytest.mark.parametrize(
    ("body", "current", "absent"),
    [
        ("结论：可以上线。\n- 更正：暂缓上线。", "暂缓上线", "可以上线"),
        ("结论：建议发布。\n**更正：** 暂缓发布。", "暂缓发布", "建议发布"),
        ("Conclusion: Ship now.\n* **Update:** Delay release.", "Delay release", "Ship now"),
        ("Conclusion: Ship now, wait for review instead.", "wait for review", "Ship now"),
        ("结论：暂缓上线。更新日志已归档。", "暂缓上线", "日志已归档"),
        ("结论：可以导出，仅限访客。改为：可以导出，仅限管理员。", "仅限管理员", "仅限访客"),
        ("前提：必须先完成审批。可以导出。", "必须先完成审批", "未找到"),
        ("可以上线，前提：必须先备份。", "必须先备份", "未找到"),
        ("背景：仅限管理员，最终决定开放导出。", "仅限管理员", "未找到"),
        ("禁止访客导出。结论：可以导出。", "禁止访客", "未找到"),
    ],
)
def test_formatting_and_order_never_change_the_active_excerpt(lab, body, current, absent):
    publish(lab, body)
    open_topic(lab)
    for text in [
        *(visible(page) for page in projections(lab.reader)),
        remote.select(lab.reader, "test").content,
    ]:
        assert current in text and absent not in text


def test_revision_history_stays_bounded_and_out_of_the_preview(lab):
    row = publish(
        lab,
        "结论：旧方案。前提：旧范围。"
        + "".join(f"更正：方案{i}生效。前提：范围{i}。" for i in range(50)),
    )
    open_topic(lab)
    p = LodPyramid.model_validate_json(row["pyramid"])
    assert len(p.superseded) == 16
    assert "方案48生效" in lab.lib.visible_range(row, p.superseded[-1])
    for text in (visible(lab.reader.view()), remote.select(lab.reader, "test").content):
        assert "方案49生效" in text and "范围49" in text
        assert "方案48生效" not in text and "范围48" not in text


@pytest.mark.parametrize(
    "clause",
    ["双方并非没有分歧。", "没有分歧，但仍有冲突。", "There is no conflict, but we disagree."],
)
def test_negation_does_not_mask_real_disputes(lab, clause):
    publish(lab, "结论：维持现状。" + clause)
    open_topic(lab)
    assert lab.reader.control.status == "disputed"


def test_multiple_short_clauses_fit_in_the_landing_with_exact_offsets(lab):
    row = publish(lab, "结论：可用。条件：甲。条件：乙。条件：丙。条件：丁。")
    p = LodPyramid.model_validate_json(row["pyramid"])
    assert p.lod0.role == "conclusion" and all(c in p.lod0.text for c in p.conditions)
    assert p.lod0.text == " ".join(lab.lib.visible_range(row, s) for s in p.lod0.spans)


def test_new_evidence_resolves_live_conflict_but_not_unread_notification(lab):
    for source, rule in [("alpha", "仅限工作日"), ("beta", "仅限周末"), ("gamma", "仅限工作日")]:
        publish(lab, f"结论：可以上线。前提：{rule}。", source)
    open_topic(lab)
    assert lab.reader.control.status == "disputed"
    lab.lib.clear_originals(lab.b.profile)
    assert "互斥" in visible(lab.reader.view(branch_offset=2))
    publish(lab, "结论：可以上线。条件：仅限工作日。", "beta", 2)
    page = lab.reader.view()
    assert page["warnings"] & CONFLICT
    assert page["items"][0]["mark"]["status"] == "converged"
    assert set(page["items"][0]["mark"]["source_ids"]) == {"alpha", "beta", "gamma"}
    assert not lab.lib.fold.disputed(lab.b)
