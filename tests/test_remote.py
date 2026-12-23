"""A10. A local TLS responder and a fixed-destination proxy, no third-party service."""

import asyncio
import json
import secrets
import select
import socket
import ssl
import subprocess
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

from regulator.engines import remote
from regulator.errors import Refusal
from regulator.lab import Lab

HOST = "127.0.0.1"
DRAFT = "SENTINEL_draft_871"
KEY = "SENTINEL_key_" + secrets.token_hex(24)


def reply(content, mode):
    cites = [json.loads(row) for row in content.splitlines()]
    quotes = [dict(id=v["id"], text=v["text"]) for v in cites]
    proposal = dict(
        outline=quotes,
        terms=[dict(id=1, text=quotes[0]["text"][:2])],
        dependencies=[[1, 2]],
        branches=[1, 2],
        options=[],
        uncertain=[3],
    )
    if mode == "claim":
        quotes[0]["text"] = "伪造的事实"
    if mode == "drop":
        quotes.pop(2)
    if mode == "edge":
        proposal["dependencies"] = [[2, 1]]
    if mode == "terms":
        proposal["terms"][0]["text"] = DRAFT
    if mode == "reference":
        proposal["branches"] = [99]
    if mode == "echo":
        quotes[0]["text"] = DRAFT
    if mode == "low":
        proposal.update(terms=[], branches=[], uncertain=[], dependencies=[])
    if mode == "rank":
        quotes[-1], quotes[-2] = quotes[-2], quotes[-1]
    message = {"role": "assistant", "content": json.dumps(proposal, ensure_ascii=False)}
    if mode == "tools":
        message["tool_calls"] = [{"type": "function"}]
    if mode == "broken":
        return b"{"
    if mode == "oversize":
        return b"x" * 65537
    return json.dumps({"choices": [{"finish_reason": "stop", "message": message}]}).encode()


@pytest.fixture
def tls(tmp_path, monkeypatch):
    config = tmp_path / "test.cnf"
    config.write_text("""[req]
prompt=no
distinguished_name=dn
x509_extensions=extensions
[dn]
CN=engine.test
[extensions]
basicConstraints=critical,CA:TRUE
subjectAltName=IP:127.0.0.1,DNS:localhost,DNS:engine.test
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid:always
""")
    cert = tmp_path / "test.crt"
    private = tmp_path / "test.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-config",
            config,
            "-keyout",
            private,
            "-out",
            cert,
        ],
        check=True,
        capture_output=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, private)
    fixture = SimpleNamespace(
        calls=[], tunnels=[], mode="rank", received=threading.Event(), finish=threading.Event()
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            fixture.calls.append(
                (self.path, self.headers["Authorization"] == "Bearer " + KEY, body)
            )
            mode = fixture.mode
            fixture.received.set()
            if mode == "wait":
                fixture.finish.wait(25)
            response = reply(json.loads(body)["messages"][1]["content"], mode)
            with suppress(OSError):
                self.send_response(307 if mode == "redirect" else 200)
                if mode == "redirect":
                    self.send_header("Location", "/unexpected")
                self.send_header("Content-Type", "application/json")
                if mode != "oversize":
                    self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

    class LocalProxy(Handler):
        def do_CONNECT(self):
            fixture.tunnels.append(self.path)
            if self.path != f"engine.test:{service.server_port}":
                return self.send_error(403)
            with socket.create_connection(service.server_address, timeout=3) as target:
                self.send_response(200)
                self.end_headers()
                while True:
                    ready, _, _ = select.select([self.connection, target], [], [], 5)
                    if not ready:
                        return
                    for conn in ready:
                        data = conn.recv(8192)
                        if not data:
                            return
                        (target if conn is self.connection else self.connection).sendall(data)

    with (
        ThreadingHTTPServer((HOST, 0), Handler) as service,
        ThreadingHTTPServer((HOST, 0), LocalProxy) as proxy,
    ):
        service.socket = ctx.wrap_socket(service.socket, server_side=True)
        fixture.local = f"https://127.0.0.1:{service.server_port}/v1"
        fixture.proxied = f"https://engine.test:{service.server_port}/v1"
        for key in ("https_proxy", "http_proxy", "all_proxy", "no_proxy", "SSL_CERT_DIR"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        for key in ("HTTPS_PROXY", "ALL_PROXY", "HTTP_PROXY"):
            monkeypatch.setenv(key, f"http://127.0.0.1:{proxy.server_port}")
        for server in (service, proxy):
            threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        try:
            yield fixture
        finally:
            fixture.finish.set()
            for server in (service, proxy):
                server.shutdown()


def credentials(url):
    return {"base_url": url, "model": "fixture-v1", "api_key": KEY}


def test_https_proxy_consent_local_review(tmp_path, tls, caplog, capsys):
    async def scenario():
        lab = Lab(tmp_path / "personal")
        ws = lab.workspaces["demo"]
        headers = {
            "X-Session-Token": lab.token,
            "X-CSRF-Token": lab.csrf,
            "Origin": "http://127.0.0.1",
            "X-Lab-Profile": "demo",
        }
        async with (
            lab.lifespan(None),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=lab),
                base_url="http://127.0.0.1/v1/",
                trust_env=False,
                headers=headers,
            ) as client,
        ):

            async def post(path, body=None, status=200):
                res = await client.post(path, json=body or {})
                assert KEY not in res.text and DRAFT not in res.text
                assert res.status_code == status, (path, res.status_code, res.text[:100])
                return res.json()

            await post("session/engine", {**credentials(tls.local), "extra": KEY}, 422)
            await post("session/engine", credentials(tls.local))
            res = await client.post(
                "imports",
                json=dict(
                    reasoning_trace=DRAFT,
                    final="结论：保留旧版。前提：需要兼容。反例：资源不足。证据：测试一。证据：测试二。",
                    complete=True,
                ),
                headers={"X-Confirmed": "true", "X-Domain": "systems", "X-Topic": "test"},
            )
            assert res.status_code == 200
            offline = (await client.get("state")).json()
            view = await post("remote/preview")
            assert "保留旧版" in view["text"] and DRAFT not in str(view)
            assert len(view["request"].encode()) == view["bytes"] <= 16384
            assert view["text_bytes"] == len(view["text"].encode())
            assert view["host"] in view["endpoint"] and view["model"] == "fixture-v1"
            assert not tls.calls and not tls.tunnels and ws.remote.client is None
            await post("remote/approve", {"ticket": view["ticket"], "approved": False}, 403)
            await post("remote/approve", {"ticket": view["ticket"], "approved": True}, 403)
            assert not tls.calls
            view = await post("remote/preview")
            args = {"ticket": view["ticket"], "approved": True}
            result = await post("remote/approve", args)
            assert result["state"] == "verified", result
            assert tls.calls == [("/v1/chat/completions", True, view["request"].encode())]
            assert not tls.tunnels
            await post("remote/approve", args, 403)
            assert len(tls.calls) == 1
            active = (await client.get("state")).json()
            assert active["entropy"]["engine"] == "remote"
            assert active["entropy"]["score"] == max(
                offline["entropy"]["score"], ws.reader.assist.report.score
            )
            assert active["items"][0]["mark"] == offline["items"][0]["mark"]
            assert active["state_version"] == offline["state_version"]
            await post("session/engine", credentials(tls.proxied))
            assert ws.reader.assist is None
            view = await post("remote/preview")
            result = await post("remote/approve", {"ticket": view["ticket"], "approved": True})
            assert result["state"] == "verified", result
            assert len(tls.tunnels) == 1 and len(tls.calls) == 2
            assert tls.calls[-1] == tls.calls[0]
            failures = {
                "claim": "unsupported_claim",
                "drop": "unsupported_claim",
                "terms": "unsupported_term",
                "edge": "unsupported_edge",
                "reference": "unsupported_reference",
                "echo": "unsupported_claim",
                "tools": "invalid_response",
                "broken": "invalid_json",
                "oversize": "response_limit",
                "redirect": "remote_status",
            }
            await post("session/engine", credentials(tls.local))
            for mode, code in failures.items():
                tls.mode = mode
                view = await post("remote/preview")
                state = await post("remote/approve", {"ticket": view["ticket"], "approved": True})
                assert state["state"] == code, (mode, state)
                assert ws.reader.assist is None
                assert (await client.get("state")).json()["entropy"]["engine"] == "offline"
            assert len(tls.calls) == len(failures) + 2 and len(tls.tunnels) == 1
            for _, ok, data in tls.calls:
                assert ok and KEY.encode() not in data and DRAFT.encode() not in data
                assert b"systems" not in data and b"stability" not in data
            await post("session/offline")
            assert not ws.remote.settings and not ws.remote.client
            for space in lab.workspaces.values():
                files = list(space.db.root.rglob("*"))
                assert any(f.name.endswith("-wal") for f in files)
                for file in files:
                    if file.is_file():
                        assert KEY.encode() not in file.read_bytes()
            return len(tls.calls), len(tls.tunnels), view["bytes"]

    calls, tunnels, size = asyncio.run(scenario())
    streams = capsys.readouterr()
    assert KEY not in caplog.text + streams.out + streams.err
    print("A10 TLS posts", calls, "proxy tunnels", tunnels, "body", size, "secret hits 0")


@pytest.mark.parametrize(
    "bad",
    [
        "http://localhost/v1",
        "https://a:b@host",
        "https://example.test/?key=",
        "https://host/#part",
        "https://host\\\\abc",
        "https://host/\\n",
        "https:///x",
    ],
)
def test_invalid_endpoint(bad):
    with pytest.raises(Refusal, match="invalid_endpoint"):
        remote._endpoint(bad)


def test_offline_timeout_and_single_flight(tmp_path, tls, monkeypatch):
    async def scenario():
        lab = Lab(tmp_path / "personal")
        ws = lab.workspaces["demo"]
        engine = ws.remote
        async with lab.lifespan(None):
            assert remote.TIMEOUT == 15 and remote.IDLE == 900 and remote.MAX_RESPONSE == 65536
            settings = remote.Settings(**credentials(tls.local))
            await engine.configure(settings)
            tls.mode = "wait"
            preview = await engine.preview()
            start = time.monotonic()
            task = asyncio.create_task(engine.approve(preview["ticket"], True))
            assert await asyncio.to_thread(tls.received.wait, 3)
            with pytest.raises(Refusal, match="remote_busy"):
                await engine.preview()
            result = await task
            elapsed = time.monotonic() - start
            assert result["state"] == "timeout" and 14.9 <= elapsed < 18
            assert len(tls.calls) == 1 and not engine.client
            print("A10 measured timeout", round(elapsed, 3), "s, attempts", len(tls.calls))
            tls.received.clear()
            preview = await engine.preview()
            task = asyncio.create_task(engine.approve(preview["ticket"], True))
            assert await asyncio.to_thread(tls.received.wait, 3)
            await engine.offline()
            tls.finish.set()
            assert (await task)["state"] == "offline"
            assert engine.settings is engine.client is engine.task is ws.reader.assist is None
            monkeypatch.setattr(remote, "IDLE", 0.08)
            await engine.configure(settings)
            await asyncio.sleep(0.2)
            assert engine.result == "expired" and engine.settings is None

    asyncio.run(scenario())


def test_late_generation_and_preview_binding(tmp_path, monkeypatch):
    async def scenario():
        lab = Lab(tmp_path)
        async with lab.lifespan(None):
            ws = lab.workspaces["demo"]
            engine = ws.remote
            started = asyncio.Event()

            async def late(selection):
                started.set()
                try:
                    await asyncio.sleep(3)
                except asyncio.CancelledError:
                    pass
                return remote.review(reply(selection.content, "rank"), selection, ws.reader)

            monkeypatch.setattr(engine, "_call", late)
            settings = remote.Settings(**credentials("https://localhost/v1"))
            await engine.configure(settings)
            view = await engine.preview()
            t = asyncio.create_task(engine.approve(view["ticket"], True))
            await started.wait()
            await engine.offline()
            await engine.configure(settings)
            await t
            assert engine.result == "ready" and ws.reader.assist is None
            view = await engine.preview()
            ws.provider.set(0.92)
            with pytest.raises(Refusal, match="stale_preview"):
                await engine.approve(view["ticket"], True)
            with pytest.raises(Refusal, match="confirmed_view_required"):
                await engine.preview()

    asyncio.run(scenario())


def test_verified_evidence_order_and_entropy_floor(tmp_path):
    async def scenario():
        app = Lab(tmp_path)
        async with app.lifespan(None):
            ws = app.workspaces["demo"]
            r = ws.reader
            selected = remote.select(r, "test")
            result = remote.review(reply(selected.content, "rank"), selected, r)
            initial = r.view()
            source = initial["sources"][0]

            def expand():
                return r.expand(
                    UUID(source["artifact_id"]),
                    UUID(source["nodes"]["3"]),
                    expected_revision=source["revision"],
                )

            def pages():
                page = expand()
                rows = list(page["items"])
                while page["cursor"]:
                    page = r.expand(
                        UUID(source["artifact_id"]),
                        UUID(source["nodes"]["3"]),
                        expected_revision=source["revision"],
                        cursor=page["cursor"],
                    )
                    rows.extend(page["items"])
                return [row["node_id"] for row in rows]

            before = pages()
            cursor = expand()["cursor"]
            r.assist = result
            assert pages() == [*before[:-2], before[-1], before[-2]]
            with pytest.raises(Refusal, match="invalid_cursor"):
                r.expand(
                    UUID(source["artifact_id"]),
                    UUID(source["nodes"]["3"]),
                    expected_revision=source["revision"],
                    cursor=cursor,
                )
            assert r.view()["entropy"]["score"] >= initial["entropy"]["score"]
            r.assist = remote.Overlay(
                result.binding, (), result.report.model_copy(update={"score": 0.0})
            )
            assert r.view()["entropy"]["score"] == initial["entropy"]["score"]
            await ws.remote.offline()
            assert pages() == before

    asyncio.run(scenario())


def test_preview_ttl_and_explicit_discard(tmp_path, monkeypatch):
    async def scenario():
        app = Lab(tmp_path)
        async with app.lifespan(None):
            ws = app.workspaces["demo"]
            clock = [5000.0]
            monkeypatch.setattr(remote, "monotonic", lambda: clock[0])
            e = ws.remote
            await e.configure(remote.Settings(**credentials("https://localhost/v1")))
            v = await e.preview()
            clock[0] += 120
            with pytest.raises(Refusal, match="approval_required"):
                await e.approve(v["ticket"], True)
            v = await e.preview()
            # Preparing another request invalidates the previous approval.
            await e.preview()
            with pytest.raises(Refusal, match="approval_required"):
                await e.approve(v["ticket"], True)
            assert not e.pending and not e.client

    asyncio.run(scenario())
