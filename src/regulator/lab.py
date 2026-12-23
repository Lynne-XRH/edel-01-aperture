"""Loopback lab and browser bootstrap. No secret is passed on a command line or in a URL."""

import argparse
import asyncio
import contextlib
import secrets
import socket
import tempfile
import webbrowser
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response
from starlette.datastructures import Headers

from .api import _error, control, create_app
from .api.workspace import Workspace
from .contracts import Record
from .errors import Refusal
from .storage.database import HOME

WEB = Path(__file__).with_name("web")
HOST = "127.0.0.1"
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; "
    "object-src 'none'; worker-src 'none'"
)
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": CSP,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/theater.js": ("theater.js", "text/javascript"),
    "/lab.css": ("lab.css", "text/css"),
    "/mark.svg": ("mark.svg", "image/svg+xml"),
}


class Profile(Record):
    profile: Literal["demo", "local"]


class Lab:
    """One active profile per app process. Inactive stores cannot consume user actions."""

    def __init__(self, root=HOME):
        self.token = secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self._tmp = tempfile.TemporaryDirectory(prefix="regulator-demo-")
        self.workspaces = {}
        self.apps = {}
        self.active = "demo"
        self.epoch = 0
        try:
            for name, path in (("demo", self._tmp.name), ("local", root)):
                ws = Workspace(path, demo=name == "demo")
                self.workspaces[name] = ws
                self.apps[name] = create_app(
                    ws.reader, self.token, provider=ws.provider, workspace=ws
                )
                ws.seed()
        except BaseException:
            self.cleanup()
            raise
        self.portal = FastAPI(
            lifespan=self.lifespan, docs_url=None, redoc_url=None, openapi_url=None
        )

    def cleanup(self):
        for ws in self.workspaces.values():
            if ws.theater:
                ws.theater.close()
            ws.db.close()
        self._tmp.cleanup()

    @contextlib.asynccontextmanager
    async def lifespan(self, app):
        try:
            async with contextlib.AsyncExitStack() as stack:
                for service in self.apps.values():
                    await stack.enter_async_context(service.router.lifespan_context(service))
                yield
        finally:
            self.cleanup()

    def page(self, path):
        name, mime = ASSETS[path]
        content = (WEB / name).read_bytes()
        if path == "/":
            content = (
                content.replace(b"__SESSION__", self.token.encode())
                .replace(b"__CSRF__", self.csrf.encode())
                .replace(b"__PROFILE__", self.active.encode())
            )
        return Response(content, media_type=mime, headers=HEADERS)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.portal(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        h = Headers(scope=scope)
        port = scope["server"][1] if scope.get("server") else 80
        host = HOST if port in (None, 80) else f"{HOST}:{port}"
        path = scope["path"]
        write = scope["method"] != "GET"
        origin = h.get("origin")

        def valid(header, expected):
            candidate = h.get(header, "")
            return candidate.isascii() and secrets.compare_digest(candidate, expected)

        if (
            h.getlist("host") != [host]
            or any(
                len(h.getlist(k)) > 1
                for k in (
                    "origin",
                    "sec-fetch-site",
                    "x-session-token",
                    "x-csrf-token",
                    "x-lab-profile",
                    "x-reveal-token",
                )
            )
            or origin not in (None, "http://" + host)
            or h.get("sec-fetch-site") not in (None, "none", "same-origin")
            or scope.get("query_string")
        ):
            response = _error("forbidden", 403)
        elif not write and path in ASSETS:
            response = self.page(path)
        elif not valid("x-session-token", self.token) or (
            write and (origin != "http://" + host or not valid("x-csrf-token", self.csrf))
        ):
            response = _error("forbidden", 403)
        elif h.get("x-lab-profile") != self.active:
            response = _error("profile_changed", 409)
        elif path == "/v1/lab/profile" and scope["method"] == "POST":
            try:
                epoch = self.epoch
                selection = await control(Request(scope, receive), Profile)
                if self.epoch != epoch:
                    raise Refusal("profile_changed", 409)
                previous = self.workspaces[self.active]
                self.epoch += 1
                previous.cycle += 1
                self.active = selection.profile
                previous.reader.grants.clear()
                previous.reader.cursors.clear()
                previous.reader.exposures.clear()
                if previous.theater:
                    await asyncio.to_thread(previous.theater.close)
                await previous.remote.offline()
                response = Response(b'{"ok":true}', media_type="application/json", headers=HEADERS)
            except Refusal as exc:
                response = _error(exc.code, exc.status)
        elif path.startswith("/v1/"):
            current = self.epoch

            async def read():
                data = await receive()
                if self.epoch != current and data["type"] == "http.request":
                    raise Refusal("profile_changed", 409)
                return data

            async def secure_send(data):
                if data["type"] == "http.response.start" and self.epoch != current:
                    raise Refusal("profile_changed", 409)
                await send(data)

            try:
                return await self.apps[self.active](scope, read, secure_send)
            except Refusal as exc:
                response = _error(exc.code, exc.status)
        else:
            response = _error("not_found", 404)
        await response(scope, receive, send)


class Server(uvicorn.Server):
    def __init__(self, app, port, launch):
        self.url = f"http://{HOST}:{port}/"
        self.launch = launch
        super().__init__(
            uvicorn.Config(
                app,
                host=HOST,
                port=port,
                access_log=False,
                log_level="warning",
                proxy_headers=False,
                server_header=False,
                ws="none",
                lifespan="on",
                timeout_graceful_shutdown=2,
            )
        )

    async def shutdown(self, sockets=None):
        for ws in self.config.app.workspaces.values():
            ws.cycle += 1
            await ws.remote.offline()
        await super().shutdown(sockets)

    async def startup(self, sockets=None):
        await super().startup(sockets)
        if self.started:
            print(f"Cognitive Regulator  {self.url}", flush=True)
            if self.launch:
                webbrowser.open(self.url)


def main():
    parser = argparse.ArgumentParser(description="Open the local Cognitive Regulator lab.")
    parser.add_argument("--port", type=int, default=0, help="Local port, 0 chooses a free port")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, args.port))
        try:
            app = Lab()
        except Refusal as exc:
            parser.error(
                "The local workspace is already open." if exc.code == "in_use" else exc.code
            )
        with contextlib.suppress(KeyboardInterrupt):
            Server(app, sock.getsockname()[1], not args.no_browser).run(sockets=[sock])


if __name__ == "__main__":
    main()
