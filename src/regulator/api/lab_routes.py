"""Extra routes only installed for a managed lab workspace."""

import asyncio
from typing import Annotated, Literal

from fastapi import Request
from pydantic import Field

from ..contracts import Count, Level, Record
from ..engines.remote import Settings
from ..errors import Refusal
from . import control
from .theater import TheaterAction


class Preview(Record):
    level: Level
    branch_offset: Count = 0


class Preset(Record):
    name: Literal["oscillation", "dispute", "pointer", "expert"]


class Action(Record):
    action: Literal["disconnect", "restore", "jump", "trial", "decline"]
    days: Literal[1, 7, 30] | None = None


class Approval(Record):
    ticket: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32,80}$")]
    approved: bool


def install(app, ws):
    reader = ws.reader
    remote = ws.remote

    @app.get("/v1/lab")
    def lab():
        return ws.snapshot()

    @app.get("/v1/lab/curves")
    def curves():
        return ws.charts()

    @app.post("/v1/lab/theater")
    async def theater(request: Request):
        if not ws.demo or ws.theater is None:
            raise Refusal("demo_only", 403)
        cycle = ws.cycle
        command = await control(request, TheaterAction)
        return await asyncio.to_thread(ws.theater.dispatch, command, cycle)

    @app.post("/v1/lab/preset")
    async def preset(request: Request):
        data = await control(request, Preset)
        if not ws.demo:
            raise Refusal("demo_only", 403)
        await remote.offline()
        await asyncio.to_thread(ws.preset, data.name)
        return ws.snapshot()

    @app.post("/v1/lab/control")
    async def change(request: Request):
        command = await control(request, Action)
        if command.action == "disconnect":
            ws.provider.connected = False
        elif command.action == "restore":
            ws.provider.connected = True
            ws.state["focused"] = False
            ws.provider.set(0.25)
        elif command.action == "jump":
            await asyncio.to_thread(ws.jump, command.days)
        else:
            reader.control.trial(command.action == "trial")
        return await asyncio.to_thread(ws.snapshot)

    @app.post("/v1/lab/preview")
    async def preview(request: Request):
        data = await control(request, Preview)
        return await asyncio.to_thread(
            reader.view, preview_level=data.level, branch_offset=data.branch_offset
        )

    @app.post("/v1/session/engine")
    async def configure(request: Request):
        return await remote.configure(await control(request, Settings))

    @app.post("/v1/session/offline")
    async def offline():
        await remote.offline()
        return remote.status()

    @app.post("/v1/remote/preview")
    async def prepare():
        return await remote.preview()

    @app.post("/v1/remote/approve")
    async def approve(request: Request):
        data = await control(request, Approval)
        return await remote.approve(data.ticket, data.approved)

    @app.post("/v1/remote/discard")
    async def discard():
        remote.pending = None
        return remote.status()
