"""The App API v1 Starlette app (contract: docs/app-api-v1.md).

Every request needs `Authorization: Bearer <device token>`; the only exception
is `POST /app/v1/pair`, which exchanges a one-time pairing code for a token.
Checking the token before routing means an unauthenticated caller learns
nothing else, not even which paths exist. Errors are always
`{"error": {"code", "message"}}` (a 409 adds `current`).

Writes (rest/writes.py; card reviews, rest/cards.py) are validated here,
strictly: unknown or missing fields are a 400. Each write is noted in the
technical audit (device, time, call, block uuid, status — never content).
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import threading
import time
import zoneinfo
from collections import deque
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

from . import srs
from .agents import AgentExists, Agents, AgentWriter, parse_new_agent
from .backend import Backend, BackendError
from .blocks import _PROP_RE, is_uuid
from .cards import Cards
from .devices import Device, DeviceStore, StateError, TailnetIpTaken, check_platform
from .plans import PlanWriter, parse_groups
from ..config import AppConfig, CardsCfg, PlansCfg, WorklogCfg
from ..normalize import MARKERS
from .reads import BadRequest, NotFound, Reader, _parse_day
from .tailscale import normalize_ip
from .writes import Conflict, Referenced, Unprocessable, Writer

API_VERSION = 1
PREFIX = "/app/v1"
# Requests that need no device token: (method, path). Any other method on
# these paths still needs one.
PUBLIC: frozenset[tuple[str, str]] = frozenset({("POST", f"{PREFIX}/pair")})
# Failed pairing attempts: after this many within the window, further failed
# attempts answer 429 instead of 410 until the window passes. A valid code is
# looked up first and always works, so a flood of junk codes cannot lock the
# owner out.
PAIR_MAX_FAILURES = 10
PAIR_WINDOW = 600.0
# Writes: a request body, and a block's text, are capped. A pairing body holds
# a code, a platform and an address: far less.
BODY_MAX = 256 * 1024
PAIR_BODY_MAX = 1024
CONTENT_MAX = 64 * 1024
_TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
_DIGEST_RE = re.compile(r"[0-9a-fA-F]{64}")
_ORG_ID_RE = re.compile(r"^\s*:id:\s*(\S*)\s*$", re.IGNORECASE)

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
        if (scope.get("method"), scope.get("path")) in PUBLIC:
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


def app_config(cfg: AppConfig) -> dict:
    """What the app takes from the server's config instead of its own literals (contract §2,
    0.25): the sections that are on, the graph's names and the week plan's rules."""
    worklog = cfg.worklog or WorklogCfg()
    plans = getattr(cfg, "plans", PlansCfg())
    prefix = cfg.write.agent_write_prefix
    return {
        "tabs": list(cfg.app.tabs),
        "features": {
            "plans": cfg.queries.get("week_plan") is not None,
            "now": cfg.queries.get("now") is not None,
            "worklog": bool(cfg.worklog and cfg.worklog.enabled),
            # 0.27: no week plan → /today sends `soon`, the default plan
            "soon": cfg.queries.get("week_plan") is None,
        },
        "work": {"namespace": worklog.namespace, "archive": list(worklog.archive),
                 "exclude": list(worklog.exclude)},
        "agents": {"namespace": worklog.agent_namespace, "write_prefix": prefix},
        "plans": {"tag": plans.tag, "section_prefix": plans.section_prefix, "soon_days": plans.soon_days},
        "tasks": {"category_prefix": cfg.tasks.category_prefix},
        "cards": {"deck_root": getattr(cfg, "cards", CardsCfg()).deck_root or f"{prefix}/cards"},
    }


async def meta(request: Request) -> JSONResponse:
    body = {
        "api": API_VERSION,
        "server": server_version(),
        "timezone": server_timezone(),
        "today": datetime.date.today().isoformat(),
    }
    try:
        cfg = _reader(request).config
    except RuntimeError:  # no config loaded (a bare test app): the app falls back to its defaults
        log.warning("GET /meta without a loaded config: no `config` sent")
    else:
        body["config"] = app_config(cfg)
    return JSONResponse(body)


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


async def pages(request: Request) -> JSONResponse:
    params = request.query_params
    return JSONResponse(await _reader(request).pages(params.get("q", ""), params.get("limit")))


async def search(request: Request) -> JSONResponse:
    params = request.query_params
    return JSONResponse(await _reader(request).search(params.get("q", ""), params.get("limit")))


async def tasks(request: Request) -> JSONResponse:
    p = request.query_params
    return JSONResponse(
        await _reader(request).tasks(p.get("marker"), p.get("priority"), p.get("project"), p.get("area"))
    )


async def plan_sections(request: Request) -> JSONResponse:
    return JSONResponse(await _reader(request).plan_sections())


async def agents(request: Request) -> JSONResponse:
    return JSONResponse(await Agents(_reader(request)).overview())


async def agent(request: Request) -> JSONResponse:
    p = request.path_params
    return JSONResponse(
        await Agents(_reader(request)).agent(p["runtime"], p["name"], request.query_params.get("days"))
    )


# -- pairing ------------------------------------------------------------------


class PairLimiter:
    """The latest failed pairing attempts, in this process's memory.

    Blocked while `max_failures` of them fall within `window` seconds; failures
    answered 429 meanwhile are not counted, so the block ends on time. It only
    changes how failures are answered (429, not 410): the code is checked
    first, so a valid one always works. What keeps codes safe is their 128
    random bits. A restart forgets the count; memory stays bounded.
    """

    def __init__(
        self,
        max_failures: int = PAIR_MAX_FAILURES,
        window: float = PAIR_WINDOW,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window = window
        self._clock = clock
        self._failures: deque[float] = deque(maxlen=max_failures)
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self._failures and self._failures[0] <= now - self.window:
            self._failures.popleft()

    def retry_after(self) -> Optional[int]:
        """Seconds until an attempt is allowed again, or None if it is now."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            if len(self._failures) < self.max_failures:
                return None
            return max(1, int(self._failures[0] + self.window - now + 0.999))

    def failed(self) -> None:
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._failures.append(now)


async def pair(request: Request) -> JSONResponse:
    """Exchange a one-time pairing code (from `kvali pair`) for a device token."""
    data = await _body(request, PAIR_BODY_MAX)
    _fields(data, ("code",), ("platform", "tailnet_ip"))
    code = data["code"]
    if not isinstance(code, str):
        raise BadRequest("code must be a string")
    platform = data.get("platform")
    if platform is not None:
        if not isinstance(platform, str):
            raise BadRequest("platform must be a string")
        try:
            platform = check_platform(platform)
        except StateError as exc:
            raise BadRequest(str(exc)) from None
    tailnet_ip = data.get("tailnet_ip")
    if tailnet_ip is not None:
        ip = normalize_ip(tailnet_ip) if isinstance(tailnet_ip, str) else None
        if ip is None:
            raise BadRequest("tailnet_ip must be an IPv4 or IPv6 address")
        tailnet_ip = ip

    try:
        paired = await run_in_threadpool(
            request.app.state.store.redeem_pairing, code.strip(), platform, tailnet_ip
        )
    except TailnetIpTaken:
        return error(
            400, "tailnet_ip_taken",
            "an active device was paired from this tailnet address; revoke it first",
        )
    if paired is None:
        limiter: PairLimiter = request.app.state.pair_limiter
        wait = limiter.retry_after()
        if wait is not None:  # not counted: the window ends on time
            return error(
                429, "rate_limited", "too many failed pairing attempts; try again later",
                headers={"Retry-After": str(wait)},
            )
        limiter.failed()
        log.warning("App API: a pairing code was refused (unknown, expired or used)")
        return error(410, "pair_code_invalid", "pairing code is invalid, expired or already used")
    device, token = paired
    log.info("App API: paired device %s %r", device.id, device.name)
    return JSONResponse(
        {
            "token": token,
            "device": {
                "id": device.id,
                "name": device.name,
                "role": device.role,
                "platform": device.platform,
            },
        },
        status_code=201,
    )


# -- writes -------------------------------------------------------------------


def _default_writer() -> Writer:
    from .. import server

    return Writer(Backend(server.get_client()), server._cfg())


async def _body(request: Request, limit: int = BODY_MAX) -> dict:
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise BadRequest("bad Content-Length") from None
    if declared > limit:
        raise BadRequest(f"body is larger than {limit} bytes")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            raise BadRequest(f"body is larger than {limit} bytes")
    try:
        data = json.loads(raw or b"null")
    except ValueError:
        raise BadRequest("body must be JSON") from None
    if not isinstance(data, dict):
        raise BadRequest("body must be a JSON object")
    return data


def _fields(data: dict, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> None:
    unknown = sorted(set(data) - set(required) - set(optional))
    if unknown:
        raise BadRequest(f"unknown field(s): {', '.join(unknown)}")
    missing = [k for k in required if k not in data]
    if missing:
        raise BadRequest(f"missing field(s): {', '.join(missing)}")


def _uuid(value, field: str) -> str:
    if not isinstance(value, str) or not is_uuid(value.strip()):
        raise BadRequest(f"{field} must be a UUID")
    return value.strip().lower()  # Swift's uuidString is upper case; Logseq's are lower


def _text(value, field: str, ids: str) -> str:
    """A block's text: a non-blank string, capped. An `id::` (or org `:id:`)
    line in it must name the block itself (`ids`): Logseq keys blocks on it.
    And no `((ref))` to itself: Logseq deletes those on save, so the write
    would never read back as sent."""
    if not isinstance(value, str) or not value.strip():
        raise BadRequest(f"{field} must be a non-empty string")
    if len(value) > CONTENT_MAX:
        raise BadRequest(f"{field} is longer than {CONTENT_MAX} characters")
    for line in value.splitlines():
        m = _PROP_RE.match(line)
        named = (m.group(2) or "") if m and m.group(1).lower() == "id" else None
        org = _ORG_ID_RE.match(line)
        if org:
            named = org.group(1)
        if named is not None and named.strip().lower() != ids:
            raise BadRequest(f"{field} has an id line for another block")
    if f"(({ids}))" in value.lower():
        raise BadRequest(f"{field} refers to its own block")
    return value


def _day(value, field: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BadRequest(f"{field} must be YYYY-MM-DD or null")
    return _parse_day(value).isoformat()


def _choice(value, field: str, allowed: tuple[str, ...]) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise BadRequest(f"{field} must be one of {', '.join(allowed)} or null")
    return value


def _writer(request: Request) -> Writer:
    return request.app.state.writer_factory()


def _status_of(exc: BaseException) -> int:
    if isinstance(exc, BackendError):
        return exc.status
    for kind, status in ((NotFound, 404), (BadRequest, 400), (Conflict, 409), (AgentExists, 409),
                         (Referenced, 409), (Unprocessable, 422)):
        if isinstance(exc, kind):
            return status
    return 500


async def _audited(request: Request, endpoint: str, block: Callable[[], object], run) -> JSONResponse:
    """Run a write and note it in the technical audit, however it ends.
    `block()` names the block uuid, once the body is read (None if invalid)."""
    status = 500
    try:
        status, body = await run()
        return JSONResponse(body, status_code=status)
    except Exception as exc:
        status = _status_of(exc)
        raise
    finally:
        named = block()
        uuid = named.strip().lower() if isinstance(named, str) and is_uuid(named.strip()) else None
        try:
            await run_in_threadpool(
                request.app.state.store.record_write,
                current_device(request).id, endpoint, uuid, status,
            )
        except StateError:  # the write itself is done; a lost audit line must not undo that
            log.warning("App API: could not record %s in the audit", endpoint, exc_info=True)


async def post_journal(request: Request) -> JSONResponse:
    data: dict = {}

    async def run():
        data.update(await _body(request))
        _fields(data, ("client_id", "date", "time", "text"), ("under",))
        client_id = _uuid(data["client_id"], "client_id")
        if not isinstance(data["time"], str) or not _TIME_RE.fullmatch(data["time"]):
            raise BadRequest("time must be HH:MM")
        if not isinstance(data["date"], str):
            raise BadRequest("date must be YYYY-MM-DD")
        day = _parse_day(data["date"])
        text = _text(data["text"], "text", client_id)
        under = data.get("under")
        under = None if under is None else _uuid(under, "under")
        return await _writer(request).journal(client_id, day, data["time"], text, under)

    return await _audited(request, "POST /journal", lambda: data.get("client_id"), run)


async def post_block(request: Request) -> JSONResponse:
    data: dict = {}

    async def run():
        data.update(await _body(request))
        _fields(data, ("client_id", "content"), ("parent", "page", "after", "before", "time"))
        client_id = _uuid(data["client_id"], "client_id")
        content = _text(data["content"], "content", client_id)
        where = {k: data.get(k) for k in ("parent", "page", "after", "before") if data.get(k) is not None}
        anchors = [k for k in where if k != "page"]
        if len(anchors) > 1 or not where:
            raise BadRequest("give one of parent, after or before, and/or page")
        for key in ("parent", "after", "before"):
            if key in where:
                where[key] = _uuid(where[key], key)
        if "page" in where and (not isinstance(where["page"], str) or not where["page"].strip()):
            raise BadRequest("page must be a page name")
        time = data.get("time")
        if time is not None and (not isinstance(time, str) or not _TIME_RE.fullmatch(time)):
            raise BadRequest("time must be HH:MM")
        return await _writer(request).create(
            client_id, content, where.get("parent"), where.get("page"),
            after=where.get("after"), before=where.get("before"), time=time,
        )

    return await _audited(request, "POST /blocks", lambda: data.get("client_id"), run)


async def patch_block(request: Request) -> JSONResponse:
    path_uuid = request.path_params["uuid"]

    async def run():
        uuid = _uuid(path_uuid, "the block uuid")
        data = await _body(request)
        _fields(data, ("base", "content"))
        if not isinstance(data["base"], str):
            raise BadRequest("base must be the block's content as last read")
        content = _text(data["content"], "content", uuid)
        return await _writer(request).edit(uuid, data["base"], content)

    return await _audited(request, "PATCH /blocks", lambda: path_uuid, run)


async def delete_block(request: Request) -> JSONResponse:
    path_uuid = request.path_params["uuid"]

    async def run():
        uuid = _uuid(path_uuid, "the block uuid")
        data = await _body(request)
        _fields(data, ("base", "descendants", "digest"), ("refs_ok",))
        if not isinstance(data["base"], str):
            raise BadRequest("base must be the block's content as last read")
        count = data["descendants"]
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise BadRequest("descendants must be the number of blocks nested in it, as shown")
        digest = data["digest"]
        if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
            raise BadRequest("digest must be the subtree's SHA-256, 64 hex digits")
        refs_ok = data.get("refs_ok", False)
        if not isinstance(refs_ok, bool):
            raise BadRequest("refs_ok must be true or false")
        device = current_device(request)

        async def keep(snapshot: dict) -> None:
            await run_in_threadpool(request.app.state.store.keep_deleted, device.id, snapshot)

        return await _writer(request).delete(uuid, data["base"], count, digest.lower(), refs_ok, keep)

    return await _audited(request, "DELETE /blocks", lambda: path_uuid, run)


async def move_block(request: Request) -> JSONResponse:
    path_uuid = request.path_params["uuid"]

    async def run():
        uuid = _uuid(path_uuid, "the block uuid")
        data = await _body(request)
        _fields(data, (), ("parent", "after", "before"))
        where = {k: _uuid(v, k) for k, v in data.items() if v is not None}
        if len(where) != 1:
            raise BadRequest("give exactly one of parent, after or before")
        return await _writer(request).move(
            uuid, where.get("parent"), where.get("after"), where.get("before")
        )

    return await _audited(request, "POST /blocks/move", lambda: path_uuid, run)


async def post_plan(request: Request) -> JSONResponse:
    data: dict = {}

    async def run():
        data.update(await _body(request))
        _fields(data, ("id", "date", "groups"))
        plan_id = _uuid(data["id"], "id")
        if not isinstance(data["date"], str):
            raise BadRequest("date must be YYYY-MM-DD")
        day = _parse_day(data["date"])
        groups = parse_groups(data["groups"], taken=(plan_id,))
        return await PlanWriter(_writer(request)).create(plan_id, day, groups)

    return await _audited(request, "POST /plans", lambda: data.get("id"), run)


async def post_plan_groups(request: Request) -> JSONResponse:
    path_uuid = request.path_params["uuid"]

    async def run():
        plan_id = _uuid(path_uuid, "the plan uuid")
        data = await _body(request)
        _fields(data, ("groups",))
        groups = parse_groups(data["groups"], taken=(plan_id,))
        return await PlanWriter(_writer(request)).add(plan_id, groups)

    return await _audited(request, "POST /plans/groups", lambda: path_uuid, run)


async def post_agent(request: Request) -> JSONResponse:
    async def run():
        new = parse_new_agent(await _body(request))
        return await AgentWriter(_writer(request)).create(new)

    return await _audited(request, "POST /agents", lambda: None, run)


_TASK_FIELDS = ("marker", "priority", "scheduled", "deadline")


async def patch_task(request: Request) -> JSONResponse:
    path_uuid = request.path_params["uuid"]

    async def run():
        uuid = _uuid(path_uuid, "the task uuid")
        data = await _body(request)
        _fields(data, ("expect_marker",), _TASK_FIELDS)
        if not any(k in data for k in _TASK_FIELDS):
            raise BadRequest(f"nothing to change: give one of {', '.join(_TASK_FIELDS)}")
        expect = _choice(data["expect_marker"], "expect_marker", MARKERS)
        changes: dict = {}
        if "marker" in data:
            changes["marker"] = _choice(data["marker"], "marker", MARKERS)
        if "priority" in data:
            changes["priority"] = _choice(data["priority"], "priority", ("A", "B", "C"))
        for key in ("scheduled", "deadline"):
            if key in data:
                changes[key] = _day(data[key], key)
        return await _writer(request).task(uuid, expect, changes)

    return await _audited(request, "PATCH /tasks", lambda: path_uuid, run)


# -- cards --------------------------------------------------------------------


def _default_cards() -> Cards:
    from .. import server

    return Cards(Backend(server.get_client()), server._cfg())


def _cards(request: Request) -> Cards:
    return request.app.state.cards_factory()


async def card_decks(request: Request) -> JSONResponse:
    return JSONResponse(await _cards(request).decks())


async def cards_due(request: Request) -> JSONResponse:
    p = request.query_params
    return JSONResponse(await _cards(request).due(p.get("deck"), p.get("limit")))


async def cards_all(request: Request) -> JSONResponse:
    p = request.query_params
    return JSONResponse(await _cards(request).browse(p.get("deck"), p.get("limit"), p.get("offset")))


def _instant(value, field: str) -> datetime.datetime:
    """An ISO-8601 time with an offset (`Z` or `+09:00`)."""
    if not isinstance(value, str) or len(value) > 64:
        raise BadRequest(f"{field} must be an ISO-8601 time with an offset")
    try:
        t = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise BadRequest(f"{field} must be an ISO-8601 time with an offset") from None
    if t.tzinfo is None:
        raise BadRequest(f"{field} needs an offset (Z or +HH:MM)")
    return t


async def review_card(request: Request) -> JSONResponse:
    path_uuid = request.path_params["uuid"]

    async def run():
        uuid = _uuid(path_uuid, "the card uuid")
        data = await _body(request)
        _fields(data, ("score", "reviewed_at", "seen_last_reviewed"))
        score = data["score"]
        if isinstance(score, bool) or not isinstance(score, int) or score not in srs.GRADES:
            raise BadRequest("score must be 1, 3 or 5")
        reviewed_at = _instant(data["reviewed_at"], "reviewed_at")
        seen = data["seen_last_reviewed"]
        if seen is not None:
            seen = srs.parse_time(seen) if isinstance(seen, str) and len(seen) <= 64 else None
            if seen is None:
                raise BadRequest("seen_last_reviewed must be the card's last_reviewed or null")
        return await _cards(request).review(uuid, score, reviewed_at, seen)

    return await _audited(request, "POST /cards/review", lambda: path_uuid, run)


async def _conflict(request: Request, exc: Conflict) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": "conflict", "message": exc.message, "current": exc.current}},
        status_code=409,
    )


async def _agent_exists(request: Request, exc: AgentExists) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": exc.code, "message": exc.message}, "agent": exc.agent},
        status_code=409,
    )


async def _referenced(request: Request, exc: Referenced) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": "referenced", "message": exc.message, "count": exc.count}},
        status_code=409,
    )


async def _unprocessable(request: Request, exc: Unprocessable) -> JSONResponse:
    return error(422, exc.code, exc.message)


async def _not_found(request: Request, exc: NotFound) -> JSONResponse:
    return error(404, "not_found", "no such page or block")


async def _bad_request(request: Request, exc: BadRequest) -> JSONResponse:
    return error(400, getattr(exc, "code", "bad_request"), str(exc) or "bad request")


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
    store: DeviceStore,
    reader_factory: Optional[Callable[[], Reader]] = None,
    writer_factory: Optional[Callable[[], Writer]] = None,
    pair_limiter: Optional[PairLimiter] = None,
    cards_factory: Optional[Callable[[], Cards]] = None,
) -> Starlette:
    app = Starlette(
        routes=[
            Route(f"{PREFIX}/meta", meta, methods=["GET"]),
            Route(f"{PREFIX}/pair", pair, methods=["POST"]),
            Route(f"{PREFIX}/today", today, methods=["GET"]),
            Route(f"{PREFIX}/pages", pages, methods=["GET"]),
            Route(f"{PREFIX}/pages/{{name:path}}", page, methods=["GET"]),
            Route(f"{PREFIX}/blocks/{{uuid}}", block, methods=["GET"]),
            Route(f"{PREFIX}/blocks/{{uuid}}", patch_block, methods=["PATCH"]),
            Route(f"{PREFIX}/blocks/{{uuid}}", delete_block, methods=["DELETE"]),
            Route(f"{PREFIX}/blocks/{{uuid}}/move", move_block, methods=["POST"]),
            Route(f"{PREFIX}/blocks", post_block, methods=["POST"]),
            Route(f"{PREFIX}/journal", post_journal, methods=["POST"]),
            Route(f"{PREFIX}/search", search, methods=["GET"]),
            Route(f"{PREFIX}/tasks", tasks, methods=["GET"]),
            Route(f"{PREFIX}/tasks/{{uuid}}", patch_task, methods=["PATCH"]),
            Route(f"{PREFIX}/plans/sections", plan_sections, methods=["GET"]),
            Route(f"{PREFIX}/plans", post_plan, methods=["POST"]),
            Route(f"{PREFIX}/plans/{{uuid}}/groups", post_plan_groups, methods=["POST"]),
            Route(f"{PREFIX}/agents", agents, methods=["GET"]),
            Route(f"{PREFIX}/agents", post_agent, methods=["POST"]),
            Route(f"{PREFIX}/agents/{{runtime}}/{{name}}", agent, methods=["GET"]),
            Route(f"{PREFIX}/cards/decks", card_decks, methods=["GET"]),
            Route(f"{PREFIX}/cards/due", cards_due, methods=["GET"]),
            Route(f"{PREFIX}/cards/all", cards_all, methods=["GET"]),
            Route(f"{PREFIX}/cards/{{uuid}}/review", review_card, methods=["POST"]),
        ],
        exception_handlers={
            HTTPException: _http_error,
            Conflict: _conflict,
            AgentExists: _agent_exists,
            Unprocessable: _unprocessable,
            Referenced: _referenced,
            NotFound: _not_found,
            BadRequest: _bad_request,
            BackendError: _backend_error,
            Exception: _server_error,
        },
    )
    app.state.reader_factory = reader_factory or _default_reader
    app.state.writer_factory = writer_factory or _default_writer
    app.state.cards_factory = cards_factory or _default_cards
    app.state.store = store
    app.state.pair_limiter = pair_limiter or PairLimiter()
    app.add_middleware(DeviceAuthMiddleware, store=store)
    return app
