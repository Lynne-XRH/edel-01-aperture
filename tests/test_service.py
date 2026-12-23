import asyncio
import json
from uuid import UUID

import httpx
import pytest

from regulator.api import create_app

TOKEN = "test-session-" + ("x" * 32)
SECRET = "SECRET_DRAFT_3eed0"


def test_authenticated_end_to_end(lab):
    async def run():
        app = create_app(lab.reader, TOKEN)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        ) as client:
            assert (await client.get("/v1/state")).status_code == 403
            client.headers["X-Session-Token"] = TOKEN
            assert (
                await client.post("/v1/collapse", headers={"Origin": "https://example.invalid"})
            ).status_code == 403
            assert (
                await client.get("/v1/state", headers={"Host": "evil.invalid"})
            ).status_code == 403
            for invalid in [
                b'{"load":1.1}',
                b'{"load":NaN}',
                b'{"load":1,"load":0}',
                json.dumps({"draft": SECRET}).encode(),
            ]:
                r = await client.post("/v1/load", content=invalid)
                assert r.status_code == 422 and SECRET not in r.text

            async def oversized():
                for _ in range(5):
                    yield b" " * 1024

            assert (await client.post("/v1/load", content=oversized())).status_code == 413
            raw = f"<think>{SECRET}</think>结论：先灰度。前提：审批通过。证据：测试完成。".encode()

            async def parts():
                for byte in raw:
                    yield bytes([byte])

            r = await client.post("/v1/imports", content=parts(), headers={"X-Confirmed": "true"})
            assert r.status_code == 200 and SECRET not in r.text
            aid = r.json()["artifact_id"]
            assert UUID(aid)
            state = await client.get("/v1/state")
            assert state.headers["Cache-Control"] == "no-store"
            assert SECRET not in state.text and "先灰度" in state.text
            data = state.json()
            nodes = data["sources"][0]["nodes"]
            for layer in ["1", "2", "3", "4"]:
                req = dict(artifact_id=aid, node_id=nodes[layer], expected_revision=1)
                page = await client.post("/v1/expand", json=req)
                assert page.status_code == 200 and SECRET not in page.text
            bad = await client.post("/v1/imports", content=f"bad<think>{SECRET}")
            assert bad.status_code == 422 and SECRET not in bad.text
            grant_request = {**req, "start": 0, "end": len(raw)}
            denied = await client.post("/v1/slices", json=grant_request)
            assert denied.status_code == 403
            g = await client.post("/v1/reveal-grants", json={**grant_request, "confirmed": True})
            headers = {"X-Reveal-Token": g.json()["token"]}
            content = await client.post("/v1/slices", json=grant_request, headers=headers)
            assert content.content == raw
            assert json.loads(content.headers["X-Watermark"])["risk"] == "red"
            assert (
                await client.post("/v1/slices", json=grant_request, headers=headers)
            ).status_code == 403
            assert (await client.delete("/v1/originals")).json() == {"cleared": 1}
            assert "4" not in (await client.get("/v1/state")).json()["sources"][0]["nodes"]
            assert (await client.post("/v1/load", json={"load": 0.92})).json()["locked"]
            assert (await client.post("/v1/expand", json=req)).status_code == 403

    asyncio.run(run())


@pytest.mark.parametrize(
    "field", ["reasoning_trace", "draft", "agents", "model_output", "tool_calls"]
)
def test_untrusted_echo_and_opaque(lab, field):
    async def run():
        app = create_app(lab.reader, TOKEN)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"X-Session-Token": TOKEN},
        ) as client:
            resp = await client.post(
                "/v1/imports",
                json={field: SECRET, "final": "<think>" + SECRET + "</think>Final: keep."},
            )
            assert resp.status_code == 200
            s = await client.get("/v1/state")
            assert "keep" in s.text and SECRET not in s.text
            result = await client.post(
                "/v1/imports",
                content=SECRET.encode(),
                headers={"Content-Type": "application/octet-stream"},
            )
            assert result.status_code == 200
            s = await client.get("/v1/state")
            assert SECRET not in s.text and "二进制对象" in s.text

    asyncio.run(run())


def test_slow_sse_during_focus_and_reconnect(lab):
    """Exercise the real stream iterator with a stalled consumer and no socket buffering."""

    async def run():
        app = create_app(lab.reader, TOKEN)
        endpoint = next(route.endpoint for route in app.routes if route.path == "/v1/updates")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"X-Session-Token": TOKEN},
        ) as client:

            async def send(text):
                res = await client.post(
                    "/v1/imports", content=text, headers={"X-Confirmed": "true"}
                )
                assert res.status_code == 200

            async def next_event(iterator):
                message = await asyncio.wait_for(anext(iterator), 1)
                assert len(message.encode()) <= 4096
                assert "SECRET" not in message
                return json.loads(message.removeprefix("data: "))

            await send("Final: A.")
            stream = (await endpoint()).body_iterator
            assert (await next_event(stream))["revision"] == 1
            assert (await client.post("/v1/ack", json={"revision": 1})).status_code == 200
            await client.post("/v1/focus", json={"focused": True})
            await send("Final: B.")
            await send("Final: A.")
            delta = (await client.get("/v1/diff")).json()
            assert not any(delta[x] for x in ("added", "changed", "removed", "warnings"))
            lab.clock.advance(0.3)
            pending = asyncio.create_task(next_event(stream))
            await asyncio.sleep(0.025)
            assert not pending.done()
            await client.post("/v1/load", json={"load": 0.92})
            assert (await pending)["locked"]
            for i in range(6):
                await send(f"Final: last {i}.")
            lab.clock.advance(0.3)
            await client.post("/v1/focus", json={"focused": False})
            assert (await next_event(stream))["revision"] == 9
            await stream.aclose()
            reconnected = (await endpoint()).body_iterator
            assert (await next_event(reconnected))["revision"] == 9
            await reconnected.aclose()

    asyncio.run(run())


def test_exact_private_echo_rejected_on_server(lab):
    async def run():
        app = create_app(lab.reader, TOKEN)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"X-Session-Token": TOKEN},
        ) as client:
            res = await client.post(
                "/v1/imports", json={"reasoning_trace": SECRET, "final": "quoted: " + SECRET}
            )
            assert (
                res.status_code == 422
                and res.json()["error"] == "private_echo"
                and SECRET not in res.text
            )

    asyncio.run(run())
