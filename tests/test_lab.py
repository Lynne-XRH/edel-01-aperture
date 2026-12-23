"""The production ASGI boundary, with an isolated personal directory."""

import asyncio
import re
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
import pytest

from regulator.engines import remote
from regulator.errors import Refusal
from regulator.lab import ASSETS, Lab
from regulator.storage.blobs import BLOCK

ORIGIN = "http://127.0.0.1:8707"


@asynccontextmanager
async def session(data):
    app = Lab(data)
    async with (
        app.lifespan(None),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as client,
    ):
        yield app, client


def auth(app):
    return {
        "Origin": ORIGIN,
        "X-Session-Token": app.token,
        "X-CSRF-Token": app.csrf,
        "X-Lab-Profile": "demo",
    }


def test_same_origin_and_static_assets(tmp_path):
    async def run():
        async with session(tmp_path) as (app, c):
            for path in ASSETS:
                r = await c.get(path)
                assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
                assert r.headers["X-Content-Type-Options"] == "nosniff"
                csp = r.headers["Content-Security-Policy"]
                for directive in ("script", "style", "connect", "img"):
                    assert f"{directive}-src 'self'" in csp
                assert "unsafe-" not in csp and "frame-ancestors 'none'" in csp
                assert "Access-Control-Allow-Origin" not in r.headers
                if path == "/":
                    assert f'content="{app.token}"' in r.text and f'content="{app.csrf}"' in r.text
                    assert all(u in ASSETS for u in re.findall(r'(?:href|src)="([^"]+)"', r.text))
                else:
                    assert app.token not in r.text and app.csrf not in r.text
                for prohibited in (
                    "localStorage",
                    "sessionStorage",
                    "innerHTML",
                    "eval(",
                    "@import",
                    "unsafe-inline",
                    "sendBeacon",
                    "document.cookie",
                ):
                    assert prohibited not in r.text
            invalid = [
                {"Host": "127.0.0.1"},
                {"Host": "localhost:8707"},
                {"Host": "other.test:8707"},
                {"Origin": "null"},
                {"Origin": "https://127.0.0.1:8707"},
                {"Sec-Fetch-Site": "cross-site"},
                [("Origin", ORIGIN), ("Origin", "http://foreign.invalid")],
            ]
            for headers in invalid:
                assert (await c.get("/", headers=headers)).status_code == 403
            assert (await c.get("/?x=1")).status_code == 403
            for path in ["/v1/state", "/v1/updates", "/v1/lab", "/v1/lab/curves"]:
                assert (await c.get(path)).status_code == 403
            for field in ["Origin", "X-CSRF-Token", "X-Session-Token"]:
                h = auth(app)
                del h[field]
                r = await c.post("/v1/load", json={"load": 0.92}, headers=h)
                assert r.status_code == 403 and r.headers["Cache-Control"] == "no-store"
            assert (await c.delete("/v1/originals")).status_code == 403
            assert (await c.get("/v1/lab", headers=auth(app))).json()["policy"]["level"] == 3
            assert (await c.get("/docs", headers=auth(app))).status_code == 404

    asyncio.run(run())


def test_preview_is_read_only_and_hard_caps_apply(tmp_path):
    async def run():
        async with session(tmp_path) as (app, c):
            c.headers.update(auth(app))
            w = app.workspaces["demo"]
            r = w.reader
            v = r.view()
            before = (dict(r.exposures), dict(r.grants), r.control.level, w.db.conn.total_changes)
            for level, cap in enumerate([1, 2, 3, 4, 5], 1):
                p = (await c.post("/v1/lab/preview", json={"level": level})).json()
                assert p["policy"]["level"] == level
                assert len(p["items"]) <= cap and p["preview"]
                assert not p["sources"][0]["nodes"] and not p["sources"][0]["exposure_id"]
            assert before == (r.exposures, r.grants, r.control.level, w.db.conn.total_changes)
            assert (await c.post("/v1/lab/preview", json={"level": 6})).status_code == 422
            await c.post("/v1/lab/preset", json={"name": "dispute"})
            assert r.control.status == "disputed"
            p = (await c.post("/v1/lab/preview", json={"level": 5})).json()
            assert p["policy"]["level"] <= 2 and p["items"][0]["mark"]["risk"] == "red"
            for offset in [0, 1]:
                s = r.view(branch_offset=offset)["sources"][0]
                page = r.expand(
                    UUID(s["artifact_id"]), UUID(s["nodes"]["1"]), expected_revision=s["revision"]
                )
                assert page["mark"]["risk"] == "red" and not page.get("exposure_id")
                assert all(x["mark"]["status"] == "disputed" for x in page["items"])
            assert (await c.post("/v1/load", json={"load": 0.92})).json()["locked"]
            p = (await c.post("/v1/lab/preview", json={"level": 5})).json()
            assert len(p["items"]) == p["policy"]["level"] == 1
            assert v["state_version"] == p["state_version"]
            await c.post("/v1/lab/control", json={"action": "disconnect"})
            w.run_for(70)
            assert (await c.post("/v1/load", json={"load": 0.2})).status_code == 409
            assert r.control.current.level == 1
            await c.post("/v1/lab/control", json={"action": "restore"})
            w.run_for(16)
            assert not r.control.current.locked and r.control.current.level == 2

    asyncio.run(run())


def test_isolation_reopen_and_revocation(tmp_path):
    async def run():
        async with session(tmp_path) as (app, c):
            c.headers.update(auth(app))
            demo, local = app.workspaces.values()
            assert demo.db.root.resolve() != local.db.root.resolve()
            assert (
                demo.db.root.joinpath("core.sqlite").stat().st_ino
                != local.db.root.joinpath("core.sqlite").stat().st_ino
            )
            assert (await c.post("/v1/lab/preset", json={"name": "expert"})).json()["policy"][
                "level"
            ] == 5
            view = demo.reader.view()
            s = view["sources"][0]
            original = dict(
                artifact_id=s["artifact_id"],
                node_id=s["nodes"]["4"],
                expected_revision=s["revision"],
                start=0,
                end=10,
            )
            bearer = (
                await c.post("/v1/reveal-grants", json={**original, "confirmed": True})
            ).json()["token"]
            await c.post(
                "/v1/session/engine",
                json={
                    "base_url": "https://local.test/v1",
                    "model": "test",
                    "api_key": "fixture-only",
                },
            )
            assert demo.remote.settings is not None
            assert (await c.post("/v1/lab/profile", json={"profile": "local"})).status_code == 200
            assert not demo.reader.exposures and not demo.reader.grants and not demo.remote.settings
            assert (await c.post("/v1/imports", content=b"old")).status_code == 409
            c.headers["X-Lab-Profile"] = "local"
            assert (await c.get("/v1/lab")).json()["domain"] is None
            assert (await c.post("/v1/lab/preset", json={"name": "expert"})).status_code == 403
            assert (
                await c.post("/v1/lab/control", json={"action": "jump", "days": 7})
            ).status_code == 403
            await c.post(
                "/v1/imports", content="结论：个人档案。".encode(), headers={"X-Confirmed": "true"}
            )
            local_before = local.reader.view()
            assert local_before["state_version"] == 0
            await c.post("/v1/lab/profile", json={"profile": "demo"})
            c.headers["X-Lab-Profile"] = "demo"
            r = await c.post("/v1/slices", json=original, headers={"X-Reveal-Token": bearer})
            assert r.status_code == 403
            for days in (1, 7, 30):
                await c.post("/v1/lab/control", json={"action": "jump", "days": days})
            assert "4" not in demo.reader.view()["sources"][0]["nodes"]
            assert local.reader.view()["items"] == local_before["items"]
            assert "4" in local.reader.view()["sources"][0]["nodes"]
            assert local.db.conn.execute("SELECT count(*) FROM feedback").fetchone()[0] == 0
        assert not demo.db.root.exists()
        async with session(tmp_path) as (app, _):
            assert "个人档案" in str(app.workspaces["local"].reader.view()["items"])
            assert (
                app.active == "demo" and app.workspaces["demo"].reader.view()["state_version"] == 2
            )

    asyncio.run(run())


def test_one_tib_counts_reuse(tmp_path):
    async def run():
        async with session(tmp_path) as (app, c):
            c.headers.update(auth(app))
            w = app.workspaces["demo"]
            inodes = set()
            for _ in range(2):
                m = (await c.post("/v1/lab/preset", json={"name": "pointer"})).json()["metrics"]
                assert m["logical"] == 2**40 and m["physical"] == 64 * BLOCK
                assert m["references"] == m["folded"] + 1 == 16384
                assert m["index"] == m["expected_index"] == 4064
                assert m["read"] == 2 * BLOCK and m["proof"] == 480 and m["slice"] == 65536
                path, _ = w.lib.blobs.paths("vault", m["sha256"])
                inodes.add(path.stat().st_ino)
                assert path.stat().st_size == 64 * BLOCK
                assert (
                    w.db.conn.execute(
                        "SELECT count(*) FROM blobs WHERE hash=?", (m["sha256"],)
                    ).fetchone()[0]
                    == 1
                )
            assert len(inodes) == 1
            print("A11 pointer", m)
            await c.delete("/v1/originals")
            assert not path.exists() and w.snapshot()["metrics"] is None

    asyncio.run(run())


def test_preview_bound_excludes_hidden_and_unconfirmed(lab):
    reader = lab.reader

    def submit(seq, body, ok):
        lab.lib.import_stream(lab.b, lab.epoch, seq, [body.encode()], confirmed=ok)
        reader.select(lab.b.domain, lab.b.topic)

    submit(0, "<think>HIDDEN</think>结论：未核对。", False)
    with pytest.raises(Refusal, match="confirmed_view_required"):
        remote.select(reader, "test")
    body = "<think>HIDDEN</think>结论：已核对。前提：必须通过。" + "".join(
        "证据：" + str(i) + "甲" * 180 + "。" for i in range(60)
    )
    submit(1, body, True)
    selection = remote.select(reader, "test")
    assert b"HIDDEN" not in selection.body
    assert 15000 <= len(selection.body) <= 16384 and len(selection.citations) < 60
    lab.lib.clear_originals(reader.profile)
    assert not reader.matches(selection.binding)
    with pytest.raises(Refusal):
        remote.select(reader, "test")


def test_inactive_session_cannot_finish_configuring(tmp_path):
    async def run():
        async with session(tmp_path) as (app, c):
            c.headers.update(auth(app))
            started, finish = asyncio.Event(), asyncio.Event()

            async def chunks():
                yield b'{"model":"fixture",'
                started.set()
                await finish.wait()
                yield b'"api_key":"secret-value","base_url":"https://localhost"}'

            blocked = asyncio.create_task(c.post("/v1/session/engine", content=chunks()))
            await asyncio.wait_for(started.wait(), 3)
            await c.post("/v1/lab/profile", json={"profile": "local"})
            finish.set()
            assert (await asyncio.wait_for(blocked, 3)).status_code == 409
            assert all(not w.remote.settings for w in app.workspaces.values())

    asyncio.run(run())
