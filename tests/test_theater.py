"""Theater through the real loopback ASGI boundary and the production reader."""

import asyncio
import re
from uuid import UUID, uuid4

from test_lab import auth, session

from regulator.api.theater import Audit
from regulator.contracts import LodPyramid

URL = "/v1/lab/theater"
CONDITION = "切换前必须先锁定写入接口"


async def request(c, run, action, *, status=200, **extra):
    r = await c.post(URL, json={"action": action, "run": run, **extra})
    assert r.status_code == status, r.text
    assert r.headers["Cache-Control"] == "no-store"
    if status == 200:
        data = r.json()
        if action in ("start", "step", "spike", "recover"):
            assert data["run"] == run
            if action in ("start", "step"):
                assert data["tick"] == extra.get("tick", 0)
            else:
                assert data["raw"] == ""
        return data


def assert_projection(ws, frame):
    # The projection may omit handles, never replace the reader with canned copy.
    view = frame["view"]
    assert "sources" not in view
    actual = ws.reader.view()
    for key in ("items", "revision", "advisory", "branch_count", "entropy", "warnings"):
        assert view[key] == actual[key]
    for key in ("level", "locked", "raw", "lod", "ceiling", "chunk_cap", "p", "e"):
        assert view["policy"][key] == actual["policy"][key]
    assert len(view["items"]) <= actual["policy"]["chunk_cap"]
    return " ".join(i["text"] for i in view["items"])


def bound_conditions(ws):
    conditions = []
    for _, row, _ in ws.lib.heads(ws.reader.branch):
        p = LodPyramid.model_validate_json(row["pyramid"])
        for text, span in zip(p.conditions, p.condition_spans, strict=True):
            assert ws.lib.visible_range(row, span) == text
            conditions.append(text)
    return " ".join(conditions)


def test_leak_counter_counts_only_private_matches(lab):
    audit = Audit()
    private, shared = "蓝色灯塔还没有重启", "请保留值班记录"
    raw = f"<think>暂缓｜{private}，{shared}。</think>结论：{shared}。"
    aid = lab.lib.import_stream(lab.b, lab.epoch, 0, [raw.encode()], confirmed=True)
    view = lab.reader.select(lab.b.domain, lab.b.topic)
    audit.observe(lab, lab.b.source, raw, aid)
    assert audit.stats(view)["leaked"] == 0
    assert audit.leaked(shared) == 0
    # Overlapping 6-grams count each affected character once, including partial excerpts.
    assert audit.leaked(private[:7]) == 7
    modified = {**view, "items": [{"text": private}, {"text": private}]}
    assert audit.stats(modified)["leaked"] == 2 * len(private)


def test_four_acts_are_live_projections(tmp_path):
    async def play():
        async with session(tmp_path) as (app, c):
            c.headers.update(auth(app))
            run = str(uuid4())
            theater = app.workspaces["demo"].theater
            intro = await request(c, run, "start")
            ws = theater.current.ws
            drafts, acts, directions = [], [], {}
            chars = noise = flips = 0
            for tick in range(56):
                frame = intro if not tick else await request(c, run, "step", tick=tick)
                view, stats = frame["view"], frame["stats"]
                policy = view["policy"]
                if not acts or frame["act"] != acts[-1]:
                    acts.append(frame["act"])
                text = assert_projection(ws, frame)
                raw = frame["raw"]
                draft = re.search(r"<think>(.+?)</think>", raw, re.S)
                assert draft
                if tick not in (0, 12, 26, 44):
                    assert raw.strip() == draft[0]
                drafts.append(draft[1])
                assert "<think>" not in text and all(d not in text for d in drafts)

                # Recompute all counters independently from the transmitted script.
                chars += len(raw)
                noise += len(draft[0])
                source = frame["source"]
                direction, sep, _ = draft[1].partition("｜")
                assert direction and sep
                if source in directions and directions[source] != direction:
                    flips += 1
                directions[source] = direction
                assert stats["chars"] == chars and stats["noise_chars"] == noise
                assert stats["flips"] == flips and stats["leaked"] == 0
                assert stats["branches"] == view["branch_count"] == len(directions)
                assert stats["units"] == len(view["items"])
                assert stats["conflicts"] == int(tick >= 26)
                if tick < 12:
                    assert stats["condition"] is None
                else:
                    assert stats["condition"] is True
                    assert stats["condition_visible"] is (CONDITION in text)
                if tick == 12:
                    assert CONDITION in raw and "工作日" in raw
                    assert CONDITION in text and "工作日" in text
                    assert CONDITION in bound_conditions(ws)
                    assert frame["has_evidence"]
                if 26 <= tick < 44:
                    assert view["branch_count"] == 2
                    assert policy["ceiling"] <= 2
                    assert view["items"][0]["mark"]["status"] == "disputed"
                    assert "互斥" in view["advisory"]
                if tick == 26:
                    assert "周末" in raw and "工作日" in text and "周末" in text
                if tick == 40:
                    assert policy["raw"] == 0.92
                    assert policy["locked"] and policy["level"] == len(view["items"]) == 1
                if tick == 42:
                    assert policy["raw"] == 0.25 and policy["locked"]
                if tick == 44:
                    assert "更正" in raw and "工作日" in raw
                    assert "更正" in view["advisory"]
                    assert "周末" not in bound_conditions(ws)
                    assert ws.reader.control.status == "converged"
            assert acts == [1, 2, 3, 4]
            assert not policy["locked"] and policy["level"] == 5
            assert frame["recovery"]["levels"] == [5, 2, 1, 2, 3, 4, 5]
            assert CONDITION in text and "工作日" in text and "周末" not in text
            assert stats["chars"] > stats["noise_chars"] > 0 and stats["flips"] > 0
            assert len(directions) == 2

    asyncio.run(play())


def test_pause_manual_spike_evidence_and_isolation(tmp_path):
    async def play():
        async with session(tmp_path) as (app, c):
            c.headers.update(auth(app))
            demo, local = app.workspaces.values()

            def snapshot(w):
                with w.db.lock:
                    return (
                        w.reader.branch,
                        w.reader.version,
                        w.db.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0],
                        w.db.conn.execute("SELECT COUNT(*) FROM feedback").fetchone()[0],
                    )

            before = snapshot(demo), snapshot(local), demo.clock.offset
            tasks = asyncio.all_tasks()
            run = str(uuid4())
            await request(c, run, "start")
            ws = demo.theater.current.ws
            assert ws.db.root.resolve() not in (demo.db.root.resolve(), local.db.root.resolve())
            assert ws.clock is not demo.clock and ws.reader is not demo.reader
            for tick in range(1, 13):
                await request(c, run, "step", tick=tick)
            paused = (ws.clock.mono(), ws.provider.seq, ws.reader.version)
            # Yield through at least one normal provider interval. No play task is needed.
            await asyncio.sleep(0.08)
            assert asyncio.all_tasks() <= tasks
            assert paused == (ws.clock.mono(), ws.provider.seq, ws.reader.version)

            page = await request(c, run, "evidence")
            source = ws.reader.view()["sources"][0]
            actual = ws.reader.expand(
                UUID(source["artifact_id"]),
                UUID(source["nodes"]["3"]),
                expected_revision=source["revision"],
            )
            assert page["layer"] == 3 and page["items"] == actual["items"]
            assert page["items"] and all(i["role"] == "evidence" for i in page["items"])
            assert any("十二号座位" in i["text"] for i in page["items"])
            assert page["stats"]["units"] == len(page["items"]) and page["stats"]["leaked"] == 0
            assert not {"nodes", "exposure_id", "token"} & page.keys()

            spike = await request(c, run, "spike")
            assert_projection(ws, spike)
            policy = spike["view"]["policy"]
            assert spike["tick"] == 12 and policy["level"] == 1 and policy["locked"]
            assert policy["raw"] == 0.92 and not spike["has_evidence"]
            denied = await c.post(URL, json={"action": "evidence", "run": run})
            assert denied.status_code in (403, 409) and "items" not in denied.json()
            recovered = await request(c, run, "recover")
            assert_projection(ws, recovered)
            assert recovered["tick"] == 12 and not recovered["view"]["policy"]["locked"]
            assert ws.clock.mono() - paused[0] >= 5
            assert (await request(c, run, "evidence"))["items"]
            assert before == (snapshot(demo), snapshot(local), demo.clock.offset)
            await request(c, run, "stop")
            assert demo.theater.current is None
            assert ws.reader.closed and not ws.db.root.exists()

    asyncio.run(play())


def test_sequence_replay_and_stale_actions(tmp_path):
    async def play():
        async with session(tmp_path) as (app, c):
            c.headers.update(auth(app))
            theater = app.workspaces["demo"].theater
            first, second = str(uuid4()), str(uuid4())
            await request(c, first, "start")
            old = theater.current.ws
            await request(c, first, "step", tick=2, status=409)
            await request(c, first, "step", status=409)
            await request(c, first, "start", status=409)
            one = await request(c, first, "step", tick=1)
            await request(c, first, "step", tick=1, status=409)
            await request(c, second, "start")
            assert old.reader.closed and not old.db.root.exists()
            ws = theater.current.ws
            assert ws is not old
            paused = ws.clock.mono()
            for action in ("stop", "spike", "evidence", "recover"):
                await request(c, first, action, status=409)
            await request(c, first, "step", tick=2, status=409)
            assert ws.clock.mono() == paused and not ws.reader.control.current.locked
            replay = await request(c, second, "step", tick=1)
            for key in ("source", "raw", "act", "stats"):
                assert one[key] == replay[key]
            # A double click cannot count the same cue twice.
            command = {"action": "step", "run": second, "tick": 2}
            replies = await asyncio.gather(*(c.post(URL, json=command) for _ in range(2)))
            assert sorted(r.status_code for r in replies) == [200, 409]
            await request(c, second, "step", tick=3)
            await request(c, second, "stop")
            await request(c, second, "step", tick=4, status=409)
            await request(c, second, "start", status=409)

    asyncio.run(play())


def test_demo_only_origin_schema_and_cleanup(tmp_path):
    async def play():
        async with session(tmp_path) as (app, c):
            demo = app.workspaces["demo"]
            run = str(uuid4())
            for field in ("Origin", "X-Session-Token", "X-CSRF-Token", "X-Lab-Profile"):
                headers = auth(app)
                del headers[field]
                r = await c.post(URL, headers=headers, json={"run": run, "action": "start"})
                assert r.status_code == (409 if field == "X-Lab-Profile" else 403)
            c.headers.update(auth(app))
            await request(c, "not-a-uuid", "start", status=422)
            await request(c, run, "start", raw="arbitrary input", status=422)
            await request(c, run, "step", tick=56, status=422)
            assert demo.theater.current is None
            await request(c, run, "start")
            old = demo.theater.current.ws
            assert (await c.post("/v1/lab/profile", json={"profile": "local"})).status_code == 200
            assert demo.theater.current is None and old.reader.closed and not old.db.root.exists()
            await request(c, run, "step", tick=1, status=409)
            c.headers["X-Lab-Profile"] = "local"
            for action in ("start", "spike", "recover", "evidence", "stop"):
                await request(c, run, action, status=403)
            await request(c, run, "step", tick=1, status=403)
            assert (await c.post("/v1/lab/profile", json={"profile": "demo"})).status_code == 200
            c.headers["X-Lab-Profile"] = "demo"
            await request(c, run, "step", tick=1, status=409)
            await request(c, str(uuid4()), "start")
            last = demo.theater.current.ws
        assert last.reader.closed and not last.db.root.exists()

    asyncio.run(play())
