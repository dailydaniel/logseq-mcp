"""App API writes (contract §4, §6 "Write"): the owner's edits, straight into the graph.

Every write:
1. takes the global write lock (shared with the MCP write tools) for the whole
   check–write–read-back, so nothing else writes in between;
2. checks the blacklist on everything it touches — the target block, its page
   and ancestors, the insertion point — and on the new text itself: a write
   that would reference a hidden page is refused (its block would vanish from
   the app the moment it is written). Hidden things answer 404, as on reads;
3. is idempotent: a new block's `client_id` is its uuid (written as `id::`),
   so a retried create finds the block and answers 200; an edit that is
   already in place answers 200 without writing. Retries are checked before
   conflicts, or a retry of an applied edit would get 409;
4. waits for Logseq to settle, reads the block back through the read filter
   and compares it with what was written — `edits.comparable`, which ignores
   the lines Logseq adds itself. A write that did not land is a 502; the app
   retries it safely;
5. gives each visible block the new text references as `((uuid))` a persisted
   `id::`, as Logseq's editor does when a reference is made by hand. Through
   the plugin API Logseq does not: the block would get a new uuid on a
   re-index and the reference would break. Best effort — the write stands.

The response is the block as `GET /blocks/{uuid}` returns it.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
from typing import Any, Optional

from ..blacklist import canon_page_name
from ..config import AppConfig
from ..journal import default_journal_title
from ..normalize import parse_marker
from ..writelock import write_lock
from ..writes import VERIFY_DELAY
from .backend import Backend, BackendError
from .blocks import parse_dates
from .edits import (
    KEEP, Unsupported, comparable, journal_content, referenced_pages, remove_logbook, rewrite_task,
)
from .reads import BadRequest, NotFound, Reader, _page_entity_name, _utc_now


class Conflict(Exception):
    """409: the block is not what the app based its change on. `current` is the
    block now (a `Block`)."""

    def __init__(self, current: dict, message: str) -> None:
        super().__init__(message)
        self.current = current
        self.message = message


class Unprocessable(Exception):
    """422 with a specific code (`client_id_reused`, `unsupported`)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


log = logging.getLogger(__name__)

_BLOCK_REF_RE = re.compile(r"\(\(([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\)\)")
_ID_LINE_RE = re.compile(r"^[ \t]*id::[ \t]*\S", re.IGNORECASE | re.MULTILINE)


def _not_persisted() -> BackendError:
    return BackendError(502, "backend_error", "Logseq did not keep the write; retry it")


def _saved_otherwise() -> BackendError:
    # Written, but Logseq changed the text on save: a retry would only meet a
    # 422 or a 409, so the app should re-read the block instead.
    return BackendError(502, "backend_error", "Logseq saved the block with other text; re-read it")


class Writer:
    def __init__(
        self, backend: Backend, config: AppConfig, now=_utc_now, settle: float = VERIFY_DELAY
    ) -> None:
        self.backend = backend
        self.config = config
        self._now = now
        self.settle = settle

    def _reader(self) -> Reader:
        # A fresh Reader per phase: the blacklist taint is loaded anew after a
        # write, so the answer is filtered against the graph as it is now.
        return Reader(self.backend, self.config, now=self._now)

    async def _refuse_hidden_refs(self, reader: Reader, content: str) -> None:
        bl = await reader.blacklist()
        if any(bl.is_page_excluded(name) for name in referenced_pages(content)):
            raise NotFound()

    async def _persist_ref_ids(self, content: str, own: str) -> None:
        """`id::` for each block `content` references that the app may see and that
        has none yet (a page's properties block excepted, as in Logseq)."""
        wanted = dict.fromkeys(u.lower() for u in _BLOCK_REF_RE.findall(content or ""))
        wanted.pop(own.lower(), None)
        if not wanted:
            return
        reader = self._reader()
        for uuid in wanted:
            try:
                raw, _ = await reader.writable_block(uuid)
                if raw.get("preBlock?") or raw.get("pre-block?") or _ID_LINE_RE.search(raw.get("content") or ""):
                    continue
                await self.backend.call("logseq.Editor.upsertBlockProperty", [raw["uuid"], "id", raw["uuid"]])
            except (NotFound, BadRequest):
                continue  # hidden or missing: left alone
            except BackendError as exc:
                log.warning("App API: could not persist the id of referenced block %s: %s", uuid, exc.message)

    async def _read_back(self, uuid: str, written: str) -> dict:
        if self.settle:
            await asyncio.sleep(self.settle)
        reader = self._reader()
        try:
            out = await reader.block(uuid)
        except NotFound:
            raw = await self.backend.call("logseq.Editor.getBlock", [uuid, {"includeChildren": False}])
            if isinstance(raw, dict) and raw.get("uuid"):
                raise  # written, but the blacklist hides it now
            raise _not_persisted() from None
        if comparable(out["block"]["content"]) != comparable(written):
            log.warning("App API: block %s reads back with other text than was written", uuid)
            raise _saved_otherwise()
        return out

    async def _replay(self, reader: Reader, client_id: str, content: str) -> Optional[dict]:
        """The answer for a create whose `client_id` already names a block, or None."""
        raw = await self.backend.call("logseq.Editor.getBlock", [client_id, {"includeChildren": False}])
        if not isinstance(raw, dict) or not raw.get("uuid"):
            return None
        await reader.writable_block(client_id)
        if comparable(raw.get("content") or "") != comparable(content):
            raise Unprocessable(
                "client_id_reused", "a block with this client_id exists with other content"
            )
        return await reader.block(client_id)

    async def _append(self, target: str, content: str, client_id: str) -> None:
        # `focus: false`: by default Logseq opens the new block in its editor, and
        # an `updateBlock` on a block being edited only changes the editor's text.
        await self.backend.call(
            "logseq.Editor.appendBlockInPage",
            [target, content, {"customUUID": client_id, "focus": False}],
        )

    # -- POST /journal ------------------------------------------------------

    async def journal(
        self, client_id: str, day: datetime.date, time: str, text: str, under: Optional[str]
    ) -> tuple[int, dict]:
        content = journal_content(time, text)
        async with write_lock():
            reader = self._reader()
            await self._refuse_hidden_refs(reader, content)
            replay = await self._replay(reader, client_id, content)
            if replay is not None:
                await self._persist_ref_ids(content, client_id)  # the first try may have stopped short
                return 200, replay
            bl = await reader.blacklist()
            if under:
                _, under_page = await reader.writable_block(under)
                name = await reader.journal_name(day)
                if name is None or canon_page_name(name) != canon_page_name(under_page):
                    raise BadRequest("under must be a block in that day's journal")
                target = under
            else:
                name = await reader.journal_name(day)
                if name is None:
                    await self.backend.call(
                        "logseq.Editor.createPage",
                        [default_journal_title(day), {},
                         {"journal": True, "redirect": False, "createFirstBlock": False}],
                    )
                    name = await reader.journal_name(day)
                    if name is None:
                        raise BackendError(502, "backend_error", "Logseq did not create the journal page")
                target = name
            if bl.is_page_excluded(name):
                raise NotFound()
            await self._append(target, content, client_id)
            out = await self._read_back(client_id, content)
            await self._persist_ref_ids(content, client_id)
            return 201, out

    # -- POST /blocks -------------------------------------------------------

    async def create(
        self, client_id: str, content: str, parent: Optional[str], page: Optional[str]
    ) -> tuple[int, dict]:
        async with write_lock():
            reader = self._reader()
            await self._refuse_hidden_refs(reader, content)
            replay = await self._replay(reader, client_id, content)
            if replay is not None:
                await self._persist_ref_ids(content, client_id)
                return 200, replay
            if parent is not None:
                await reader.writable_block(parent)
                target = parent
            else:
                entity = await reader.page_entity(page or "")
                target = _page_entity_name(entity) or (page or "").strip()
            await self._append(target, content, client_id)
            out = await self._read_back(client_id, content)
            await self._persist_ref_ids(content, client_id)
            return 201, out

    # -- PATCH /blocks/{uuid} -----------------------------------------------

    async def edit(self, uuid: str, base: str, content: str) -> tuple[int, dict]:
        async with write_lock():
            reader = self._reader()
            raw, _ = await reader.writable_block(uuid)
            await self._refuse_hidden_refs(reader, content)
            current = raw.get("content") or ""
            if comparable(current) == comparable(content):
                await self._persist_ref_ids(content, uuid)
                return 200, await reader.block(uuid)
            if comparable(current) != comparable(base):
                current_block = (await reader.block(uuid))["block"]
                raise Conflict(current_block, "the block changed since the app read it")
            await self.backend.call("logseq.Editor.updateBlock", [uuid, remove_logbook(content)])
            out = await self._read_back(uuid, content)
            await self._persist_ref_ids(content, uuid)
            return 200, out

    # -- PATCH /tasks/{uuid} ------------------------------------------------

    async def task(self, uuid: str, expect_marker: Optional[str], changes: dict[str, Any]) -> tuple[int, dict]:
        async with write_lock():
            reader = self._reader()
            raw, _ = await reader.writable_block(uuid)
            current = raw.get("content") or ""
            if raw.get("preBlock?") or raw.get("pre-block?"):
                raise Unprocessable("unsupported", "a page's properties block is not a task")
            try:
                target = rewrite_task(current, **{k: changes.get(k, KEEP) for k in
                                                  ("marker", "priority", "scheduled", "deadline")})
            except Unsupported as exc:
                raise Unprocessable("unsupported", str(exc)) from None
            if comparable(target) == comparable(current):
                return 200, await reader.block(uuid)
            if parse_marker(current)[0] != expect_marker:
                current_block = (await reader.block(uuid))["block"]
                raise Conflict(current_block, "the task's marker is not the expected one")
            if parse_dates(current)[2]:
                raise Unprocessable(
                    "unsupported", "repeating tasks cannot be changed through the App API in v1"
                )
            await self.backend.call("logseq.Editor.updateBlock", [uuid, target])
            return 200, await self._read_back(uuid, target)
