"""The App API v1 Starlette app (contract: docs/app-api-v1.md).

Every request needs `Authorization: Bearer <device token>`; the only exception
will be `POST /app/v1/pair` (it arrives with pairing). Checking the token before
routing means an unauthenticated caller learns nothing, not even which paths
exist. Errors are always `{"error": {"code", "message"}}`.
"""

from __future__ import annotations

import datetime
import logging
import os
import time
import zoneinfo
from importlib import metadata
from pathlib import Path
from typing import Callable, Optional

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from .backend import Backend, BackendError
from .devices import Device, DeviceStore
from .reads import BadRequest, NotFound, Reader

API_VERSION = 1
PREFIX = "/app/v1"
# Paths reachable without a device token. Empty until pairing lands.
PUBLIC_PATHS: frozenset[str] = frozenset()

log = logging.getLogger(__name__)


def error(status: int, code: str, message: str, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


def _bearer(scope: Scope) -> Optional[str]:
    for name, value in scope.get("headers") or []:
        if name == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
            return None
    return None


class DeviceAuthMiddleware:
    """Resolve the bearer token to an active device, or answer 401."""

    def __init__(self, app: ASGIApp, store: DeviceStore) -> None:
        self.app = app
        self.store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # No websockets in v1; refuse them here so a future route can't
            # slip past the token check.
            await WebSocketClose(code=1008)(scope, receive, send)
            return
        if scope.get("path") in PUBLIC_PATHS:
            await self.app(scope, receive, send)
            return
        # SQLite is blocking; keep it off the event loop that /mcp shares.
        device = await run_in_threadpool(self.store.authenticate, _bearer(scope))
        if device is None:
            response = error(
                401, "unauthorized", "missing, unknown or revoked device token",
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})["device"] = device
        await self.app(scope, receive, send)


def current_device(request: Request) -> Device:
    return request.state.device


def server_version() -> str:
    try:
        return metadata.version("mcp-server-logseq")
    except metadata.PackageNotFoundError:  # pragma: no cover - running from a bare checkout
        return "unknown"


def _iana(name: str) -> Optional[str]:
    try:
        zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return None
    return name


def server_timezone() -> str:
    """The server's IANA zone (`Europe/Berlin`), else its UTC offset (`UTC+01:00`).

    `today` and card schedules are computed in this zone (contract §4). When
    `TZ` is set, it alone rules the process clock: a POSIX value (`XYZ-9`) is
    reported as an offset, never as the unrelated `/etc/localtime` zone.
    """
    if "TZ" in os.environ:
        name = _iana(os.environ["TZ"].lstrip(":")) if os.environ["TZ"] else None
    else:
        name = None
        try:
            target = str(Path("/etc/localtime").resolve())
            if "zoneinfo/" in target:
                name = _iana(target.split("zoneinfo/", 1)[1])
        except OSError:  # pragma: no cover
            pass
    if name:
        return name
    offset = -(time.altzone if time.daylight and time.localtime().tm_isdst else time.timezone)
    sign = "+" if offset >= 0 else "-"
    hours, minutes = divmod(abs(offset) // 60, 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


async def meta(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "api": API_VERSION,
            "server": server_version(),
            "timezone": server_timezone(),
            "today": datetime.date.today().isoformat(),
        }
    )


def _default_reader() -> Reader:
    """A Reader on the running server's Logseq client and config."""
    from .. import server

    return Reader(Backend(server.get_client()), server._cfg())


def _reader(request: Request) -> Reader:
    return request.app.state.reader_factory()


async def today(request: Request) -> JSONResponse:
    return JSONResponse(await _reader(request).today(request.query_params.get("date")))


async def page(request: Request) -> JSONResponse:
    return JSONResponse(await _reader(request).page(request.path_params["name"]))


async def block(request: Request) -> JSONResponse:
    return JSONResponse(await _reader(request).block(request.path_params["uuid"]))


async def search(request: Request) -> JSONResponse:
    params = request.query_params
    return JSONResponse(await _reader(request).search(params.get("q", ""), params.get("limit")))


async def tasks(request: Request) -> JSONResponse:
    p = request.query_params
    return JSONResponse(
        await _reader(request).tasks(p.get("marker"), p.get("priority"), p.get("project"), p.get("area"))
    )


async def _not_found(request: Request, exc: NotFound) -> JSONResponse:
    return error(404, "not_found", "no such page or block")


async def _bad_request(request: Request, exc: BadRequest) -> JSONResponse:
    return error(400, "bad_request", str(exc) or "bad request")


async def _backend_error(request: Request, exc: BackendError) -> JSONResponse:
    return error(exc.status, exc.code, exc.message)


async def _http_error(request: Request, exc: HTTPException) -> JSONResponse:
    if exc.status_code == 404:
        return error(404, "not_found", "no such endpoint")
    if exc.status_code == 405:
        return error(405, "method_not_allowed", f"{request.method} is not allowed here")
    return error(exc.status_code, "bad_request", str(exc.detail))


async def _server_error(request: Request, exc: Exception) -> JSONResponse:
    log.exception("App API: unhandled error on %s %s", request.method, request.url.path)
    return error(500, "internal_error", "internal server error")


def build_app(
    store: DeviceStore, reader_factory: Optional[Callable[[], Reader]] = None
) -> Starlette:
    app = Starlette(
        routes=[
            Route(f"{PREFIX}/meta", meta, methods=["GET"]),
            Route(f"{PREFIX}/today", today, methods=["GET"]),
            Route(f"{PREFIX}/pages/{{name:path}}", page, methods=["GET"]),
            Route(f"{PREFIX}/blocks/{{uuid}}", block, methods=["GET"]),
            Route(f"{PREFIX}/search", search, methods=["GET"]),
            Route(f"{PREFIX}/tasks", tasks, methods=["GET"]),
        ],
        exception_handlers={
            HTTPException: _http_error,
            NotFound: _not_found,
            BadRequest: _bad_request,
            BackendError: _backend_error,
            Exception: _server_error,
        },
    )
    app.state.reader_factory = reader_factory or _default_reader
    app.add_middleware(DeviceAuthMiddleware, store=store)
    return app
