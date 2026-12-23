"""Bounded service boundary, usable alone or hosted by the local lab."""

import asyncio
import contextlib
import json
import secrets
from dataclasses import asdict
from uuid import UUID

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

from ..contracts import Count, Feedback, Key, Record, Unit
from ..contracts.wire import LIMIT, decode
from ..errors import Refusal
from ..folding import Branch
from ..providers import Adapter, Synthetic


class Location(Record):
    domain: Key
    topic: Key


class Expand(Record):
    artifact_id: UUID
    node_id: UUID
    expected_revision: Count
    cursor: str | None = None


class Slice(Record):
    artifact_id: UUID
    node_id: UUID
    expected_revision: Count
    start: Count
    end: Count

    def arguments(self):
        return self.artifact_id, self.node_id, self.expected_revision, self.start, self.end


class Grant(Slice):
    confirmed: bool


class Load(Record):
    load: Unit


class Ack(Record):
    revision: Count


class Position(Ack):
    branch_offset: Count


class Focus(Record):
    focused: bool


async def control(request, model):
    buf = bytearray()
    async for part in request.stream():
        if len(buf) + len(part) > LIMIT:
            raise Refusal("body_too_large", 413)
        buf.extend(part)
    return decode(model, bytes(buf))


def _error(code, status):
    return JSONResponse(
        {"error": code, "request_id": secrets.token_hex(8)},
        status,
        headers={"Cache-Control": "no-store"},
    )


def _stream_to_worker(request, reader, b, confirmed, mime):
    stream = request.stream().__aiter__()

    async def pull():
        return await anext(stream, None)

    def parts():
        while (chunk := anyio.from_thread.run(pull)) is not None:
            yield chunk

    lib = reader.lib
    epoch = lib.fold.register(b)
    with lib.db.lock:
        seq = (
            lib.db.conn.execute(
                "SELECT seq FROM branches WHERE scope=? AND name=?", (b.scope, b.name)
            ).fetchone()[0]
            + 1
        )
    aid = lib.import_stream(b, epoch, seq, parts(), mime=mime, confirmed=confirmed)
    reader.select(b.domain, b.topic)
    return {"artifact_id": str(aid), "revision": lib.fold.diff(b).revision}


def create_app(reader, session_secret: str, *, provider=None, workspace=None):
    if len(session_secret) < 32 or not session_secret.isascii():
        raise ValueError("supply a random in-memory session token")
    provider = provider or Synthetic(reader.clock)
    provider.start(workspace.sample if workspace else reader.control.sample)
    reader.control.bind(provider)
    if not isinstance(provider, Adapter):
        provider.tick()
    state = workspace.state if workspace else {"focused": False}

    async def pulse():
        async for _ in provider.samples():
            pass

    async def expire():
        while True:
            try:
                await anyio.to_thread.run_sync(reader.maintain)
            except Refusal:
                # A quarantined selection must not stop expiry of unrelated originals.
                pass
            reader.control.tick()
            await asyncio.sleep(1)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        tasks = [asyncio.create_task(pulse()), asyncio.create_task(expire())]
        try:
            yield
        finally:
            provider.stop()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if workspace:
                await workspace.remote.offline()
            reader.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request, call_next):
        host = request.headers.get("host", "")
        origin = request.headers.get("origin")
        token = request.headers.get("x-session-token", "")
        if (
            host.split(":")[0] != "127.0.0.1"
            or origin not in (None, "http://" + host)
            or not token.isascii()
            or not secrets.compare_digest(token, session_secret)
        ):
            return _error("forbidden", 403)
        try:
            result = await call_next(request)
        except Exception:
            return _error("internal_error", 500)
        result.headers["Cache-Control"] = "no-store"
        result.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
        result.headers["X-Content-Type-Options"] = "nosniff"
        return result

    @app.exception_handler(Refusal)
    async def rejected(request, exc):
        return _error(exc.code, exc.status)

    @app.exception_handler(ValidationError)
    async def invalid(request, exc):
        return _error("invalid_input", 422)

    @app.post("/v1/imports")
    async def ingest(request: Request):
        # The browser cannot choose identity or submit precomputed marks or hash references.
        h = request.headers
        b = Branch(
            reader.profile,
            h.get("x-domain", "default"),
            h.get("x-topic", "default"),
            "paste",
            h.get("x-branch", "main"),
        )
        mime = h.get("content-type", "text/plain").split(";")[0].lower()
        if workspace:
            workspace.remote.pending = None
        return await anyio.to_thread.run_sync(
            _stream_to_worker, request, reader, b, h.get("x-confirmed") == "true", mime
        )

    @app.post("/v1/select")
    async def select(request: Request):
        loc = await control(request, Location)
        return await anyio.to_thread.run_sync(reader.select, loc.domain, loc.topic)

    @app.get("/v1/state")
    def view():
        return reader.view()

    @app.post("/v1/branch")
    async def branch(request: Request):
        position = await control(request, Position)

        def project():
            with reader.db.lock:
                page = reader.view(branch_offset=position.branch_offset)
                if page["revision"] != position.revision:
                    raise Refusal("wrong_version", 409)
                return page

        return await anyio.to_thread.run_sync(project)

    @app.get("/v1/diff")
    def diff():
        if reader.branch is None:
            raise Refusal("no_selection", 409)
        return asdict(reader.lib.fold.diff(reader.branch))

    @app.post("/v1/expand")
    async def expand(request: Request):
        r = await control(request, Expand)
        return await anyio.to_thread.run_sync(
            lambda: reader.expand(
                r.artifact_id, r.node_id, expected_revision=r.expected_revision, cursor=r.cursor
            )
        )

    @app.post("/v1/reveal-grants")
    async def grant(request: Request):
        r = await control(request, Grant)
        return {
            "token": await anyio.to_thread.run_sync(
                lambda: reader.grant(*r.arguments(), confirmed=r.confirmed)
            )
        }

    @app.post("/v1/slices")
    async def fetch(request: Request):
        r = await control(request, Slice)
        token = request.headers.get("x-reveal-token", "")
        data, mark = await anyio.to_thread.run_sync(reader.slice, token, *r.arguments())
        return Response(
            data,
            media_type="application/octet-stream",
            headers={"X-Watermark": mark.model_dump_json(), "Content-Disposition": "attachment"},
        )

    @app.delete("/v1/originals")
    async def clear():
        if workspace:
            await workspace.remote.offline()
        reader.grants.clear()
        return {
            "cleared": await anyio.to_thread.run_sync(reader.lib.clear_originals, reader.profile)
        }

    @app.post("/v1/load")
    async def load(request: Request):
        sample = await control(request, Load)
        if not provider.connected:
            raise Refusal("disconnected", 409)
        provider.set(sample.load)
        return asdict(reader.control.current)

    @app.post("/v1/collapse")
    async def collapse():
        return asdict(reader.control.collapse())

    @app.post("/v1/feedback")
    async def feedback(request: Request):
        r = await control(request, Feedback)
        return await anyio.to_thread.run_sync(reader.feedback, r)

    @app.post("/v1/curve")
    async def curve(request: Request):
        loc = await control(request, Location)
        return await anyio.to_thread.run_sync(reader.memory.curve, reader.profile, loc.domain)

    @app.post("/v1/ack")
    async def ack(request: Request):
        r = await control(request, Ack)
        if reader.branch is None:
            raise Refusal("no_selection", 409)
        await anyio.to_thread.run_sync(reader.lib.fold.ack, reader.branch, r.revision)
        await anyio.to_thread.run_sync(reader.maintain)
        return {"ok": True}

    @app.post("/v1/focus")
    async def focus(request: Request):
        state["focused"] = (await control(request, Focus)).focused
        return state.copy()

    @app.get("/v1/updates")
    async def updates():
        async def events():
            previous = None
            last = -float("inf")
            cycle = workspace.cycle if workspace else None
            while not reader.closed and (workspace is None or workspace.cycle == cycle):
                d = reader.control.current
                delta = reader.delta
                revision = delta.revision if delta else None
                warnings = delta.warnings if delta else 0
                key = (revision, d.level, d.locked, warnings)
                now = reader.clock.mono()
                if key != previous:
                    urgent = (
                        (previous is None and (d.locked or bool(warnings)))
                        or previous is not None
                        and (
                            (d.locked and not previous[2])
                            or d.level < previous[1]
                            or bool(warnings & ~previous[3])
                        )
                    )
                    net_zero = (
                        previous is not None and delta and delta.empty and previous[1:] == key[1:]
                    )
                    if net_zero:
                        previous = key
                    elif urgent or not state["focused"] and now - last >= 0.25:
                        previous = key
                        last = now
                        data = {
                            "revision": revision,
                            "policy_seq": d.policy_seq,
                            "level": d.level,
                            "locked": d.locked,
                            "warnings": warnings,
                            "added": len(delta.added) if delta else 0,
                            "changed": len(delta.changed) if delta else 0,
                            "removed": len(delta.removed) if delta else 0,
                        }
                        yield "data: " + json.dumps(data) + "\n\n"
                await asyncio.sleep(0.01)

        return StreamingResponse(events(), media_type="text/event-stream")

    if workspace:
        from .lab_routes import install

        install(app, workspace)
    return app
