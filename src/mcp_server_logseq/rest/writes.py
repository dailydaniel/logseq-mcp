"""App API writes (contract §4, §6 "Write"): the owner's edits, straight into the graph.

Every write:
1. takes the global write lock (shared with the MCP write tools) for the whole
   check–write–read-back, so nothing else writes in between;
2. checks the blacklist on everything it touches — the target block, its page
   and ancestors, the insertion point — and on the new text itself: a write
   that would reference a hidden page is refused (its block would vanish from
   the app the moment it is written) with 422 `hidden_ref` (0.31). Hidden things
   it touches answer 404, as on reads;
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
import hashlib
import logging
import re
from typing import Any, Awaitable, Callable, Optional

from ..blacklist import canon_page_name
from ..config import AppConfig, _edn_dumps
from ..journal import default_journal_title
from ..normalize import parse_marker
from ..refs import block_ref_uuids, ensure_id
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


class Referenced(Exception):
    """409 `referenced`: other blocks refer to the block (or to one nested in it) by
    `((uuid))`; deleting it would break them. The app asks and resends with refs_ok."""

    def __init__(self, count: int) -> None:
        super().__init__(f"{count} other block(s) refer to this block or to one inside it")
        self.count = count
        self.message = str(self)


class Unprocessable(Exception):
    """422 with a specific code (`client_id_reused`, `unsupported`)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


log = logging.getLogger(__name__)



def _not_persisted() -> BackendError:
    return BackendError(502, "backend_error", "Logseq did not keep the write; retry it")


def _placed_otherwise() -> BackendError:
    # Written or moved, but not where it was asked to go: nothing is lost, the app re-reads.
    return BackendError(502, "backend_error", "Logseq put the block elsewhere; re-read the page")


def _id(raw: Any, key: str) -> Optional[int]:
    """The entity id of a block's `parent` / `page` / `left` as Logseq sends them."""
    ref = raw.get(key) if isinstance(raw, dict) else None
    return ref.get("id") if isinstance(ref, dict) else ref if isinstance(ref, int) else None


def _is_pre_block(raw: dict) -> bool:
    return Reader._is_pre_block(raw)  # the flag, else content that is properties only


def _subtree(raw: dict) -> list[dict]:
    """The block and every block nested in it, as Logseq returned them."""
    out = [raw]
    for child in raw.get("children") or []:
        if isinstance(child, dict):
            out.extend(_subtree(child))
    return out


def _count_nested(block: dict) -> int:
    """The blocks nested in an app `Block`, at any depth (hidden ones shown redacted included)."""
    return sum(1 + _count_nested(c) for c in block.get("children") or [])


def subtree_digest(block: dict) -> str:
    """SHA-256 (hex) of a block and everything nested in it, as the App API shows them:
    for each, in reading order, `depth:uuid:<UTF-8 length of content>:content` and a newline.
    The app computes the same over what it showed, so a delete removes only that."""
    out = hashlib.sha256()

    def walk(b: dict, depth: int) -> None:
        content = b.get("content") or ""
        out.update(f"{depth}:{b.get('uuid') or ''}:{len(content.encode())}:".encode())
        out.update(content.encode())
        out.update(b"\n")
        for c in b.get("children") or []:
            walk(c, depth + 1)

    walk(block, 0)
    return out.hexdigest()


def _snapshot(block: dict) -> dict:
    """What a deleted block held: uuid, content and the same for everything nested in it."""
    return {
        "uuid": block.get("uuid"),
        "content": block.get("content") or "",
        "children": [_snapshot(c) for c in block.get("children") or []],
    }


def _has_redacted(block: dict) -> bool:
    return any(c.get("redacted") or _has_redacted(c) for c in block.get("children") or [])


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
        """A text that links to a hidden page is not written: its block would vanish
        from the app at once. 422 `hidden_ref` (0.31; was 404) — the owner's own
        device learns only that something it typed is hidden, so the app can say why."""
        bl = await reader.blacklist()
        if any(bl.is_page_excluded(name) for name in referenced_pages(content)):
            raise Unprocessable("hidden_ref", "the text links to a page hidden from the app; write it in Logseq")

    async def _persist_ref_ids(self, content: str, own: str) -> None:
        """`id::` for each block `content` references that the app may see and that
        has none yet (a page's properties block excepted, as in Logseq)."""
        wanted = [u for u in block_ref_uuids(content) if u != own.lower()]
        if not wanted:
            return
        reader = self._reader()
        for uuid in wanted:
            try:
                raw, _ = await reader.writable_block(uuid)
                await ensure_id(self.backend.call, raw)
            except (NotFound, BadRequest):
                continue  # hidden or missing: left alone
            except Exception as exc:  # best effort: the write stands
                log.warning("App API: could not persist the id of referenced block %s: %s", uuid, exc)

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
        self, client_id: str, content: str, parent: Optional[str], page: Optional[str],
        after: Optional[str] = None, before: Optional[str] = None, time: Optional[str] = None,
    ) -> tuple[int, dict]:
        """A new block: the last child of `parent`, at the end of `page`, or right
        `after` / `before` a block, on its level (0.30). With `time` the text is
        written as a journal note is (`HH:MM text`). `page` with one of the others
        (0.30) is where it goes when that block is gone or hidden by now: a note
        queued offline next to a block deleted meanwhile still lands."""
        if time is not None:
            content = journal_content(time, content)
        async with write_lock():
            reader = self._reader()
            await self._refuse_hidden_refs(reader, content)
            replay = await self._replay(reader, client_id, content)
            if replay is not None:
                await self._persist_ref_ids(content, client_id)
                return 200, replay
            anchor = parent or after or before
            if anchor is not None and page is not None:
                try:
                    await reader.writable_block(anchor)
                except NotFound:
                    parent = after = before = anchor = None  # gone or hidden: the page's end
            if anchor is not None and parent is None:
                raw, at_page = await reader.writable_block(anchor)
                if before is not None and _is_pre_block(raw):
                    raise Unprocessable("unsupported", "nothing goes before a page's properties block")
                await self.backend.call(
                    "logseq.Editor.insertBlock",
                    [anchor, content, {"sibling": True, "before": before is not None,
                                       "customUUID": client_id, "focus": False}],
                )
                out = await self._read_back(client_id, content)
                if not await self._placed(client_id, at_page, None, after, before):
                    raise _placed_otherwise()
            else:
                if parent is not None:
                    raw, _ = await reader.writable_block(parent)
                    if _is_pre_block(raw):
                        raise Unprocessable("unsupported", "a page's properties block has no children")
                    target = parent
                else:
                    entity = await reader.page_entity(page or "")
                    target = _page_entity_name(entity) or (page or "").strip()
                await self._append(target, content, client_id)
                out = await self._read_back(client_id, content)
            await self._persist_ref_ids(content, client_id)
            return 201, out

    # -- DELETE /blocks/{uuid} ----------------------------------------------

    async def _references(self, uuids: list[str]) -> int:
        """Blocks outside `uuids` whose text refers to one of them as `((uuid))`."""
        if not uuids:
            return 0
        pattern = _edn_dumps("(?i)\\(\\((?:" + "|".join(re.escape(u) for u in uuids) + ")\\)\\)")
        dq = (
            "[:find (pull ?b [:block/uuid]) :where [?b :block/content ?c] "
            f"[(re-pattern {pattern}) ?re] [(re-find ?re ?c)]]"
        )
        rows = await self.backend.call("logseq.DB.datascriptQuery", [dq])
        inside = {u.lower() for u in uuids}
        found = set()
        for row in rows if isinstance(rows, list) else []:
            item = row[0] if isinstance(row, list) and row else row
            u = item.get("uuid") if isinstance(item, dict) else None
            if isinstance(u, str) and u.lower() not in inside:
                found.add(u.lower())
        return len(found)

    async def delete(
        self, uuid: str, base: str, descendants: int, digest: str, refs_ok: bool,
        keep: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> tuple[int, dict]:
        """Remove a block with everything nested in it (0.30). Only what the app showed:
        `base` is its text, `descendants` the number of blocks nested in it and `digest`
        `subtree_digest` of it all, as last read (else 409 conflict). Refused when a
        nested block is hidden from the app (422), and — unless `refs_ok` — when other
        blocks refer to it (409 referenced). `keep` gets what is about to go (the
        server's trash) and must succeed first. A block already gone answers 404: the
        app takes that as done."""
        async with write_lock():
            reader = self._reader()
            raw, page = await reader.writable_block(uuid)
            if _is_pre_block(raw):
                raise Unprocessable("unsupported", "a page's properties block is not deleted from the app")
            tree = await self.backend.call("logseq.Editor.getBlock", [uuid, {"includeChildren": True}])
            if not isinstance(tree, dict) or not tree.get("uuid"):
                raise NotFound()
            everything = [b["uuid"] for b in _subtree(tree) if isinstance(b.get("uuid"), str)]
            shown = await reader.block(uuid)
            nested = _count_nested(shown["block"])
            if _has_redacted(shown["block"]) or nested != len(everything) - 1:
                raise Unprocessable(
                    "hidden_blocks", "blocks nested in it are hidden from the app; delete it in Logseq"
                )
            if (comparable(tree.get("content") or "") != comparable(base) or nested != descendants
                    or subtree_digest(shown["block"]) != digest):
                raise Conflict(shown["block"], "the block changed since the app read it")
            if not refs_ok:
                count = await self._references(everything)
                if count:
                    raise Referenced(count)
            if keep is not None:
                await keep({
                    "uuid": uuid, "page": page,
                    "parent": shown["path"][-1]["uuid"] if shown["path"] else None,
                    "tree": _snapshot(shown["block"]),
                })
            await self.backend.call("logseq.Editor.removeBlock", [uuid])
            if self.settle:
                await asyncio.sleep(self.settle)
            left = await self.backend.call("logseq.Editor.getBlock", [uuid, {"includeChildren": False}])
            if isinstance(left, dict) and left.get("uuid"):
                raise _not_persisted()
            return 200, {"deleted": uuid, "descendants": nested}

    # -- POST /blocks/{uuid}/move -------------------------------------------

    async def _children(self, parent_uuid: str) -> list[dict]:
        raw = await self.backend.call("logseq.Editor.getBlock", [parent_uuid, {"includeChildren": True}])
        return [c for c in (raw or {}).get("children") or [] if isinstance(c, dict)]

    async def _siblings(self, raw: dict, page: str) -> list[dict]:
        """The blocks on `raw`'s level, in order (its parent's children, or the page's top)."""
        if _id(raw, "parent") == _id(raw, "page"):
            tree = await self.backend.call("logseq.Editor.getPageBlocksTree", [page])
            return [b for b in tree or [] if isinstance(b, dict)]
        up = await self.backend.call("logseq.Editor.getBlock", [_id(raw, "parent"), {"includeChildren": True}])
        return [c for c in (up or {}).get("children") or [] if isinstance(c, dict)]

    async def _placed(self, uuid: str, page: str, parent: Optional[str], after: Optional[str],
                      before: Optional[str]) -> bool:
        """Is the block where the move asks for?"""
        raw = await self.backend.call("logseq.Editor.getBlock", [uuid, {"includeChildren": False}])
        if not isinstance(raw, dict):
            return False
        if parent is not None:
            kids = await self._children(parent)
            return bool(kids) and kids[-1].get("uuid") == uuid
        anchor = after or before
        order = [b.get("uuid") for b in await self._siblings(raw, page)]
        if uuid not in order or anchor not in order:
            return False
        return order.index(uuid) == order.index(anchor) + (1 if after else -1)

    async def move(self, uuid: str, parent: Optional[str], after: Optional[str],
                   before: Optional[str]) -> tuple[int, dict]:
        """Move a block, with everything nested in it, within its page (0.30): to be the
        last child of `parent`, or right `after` / `before` a block on that block's
        level. Already there: 200 without a write (a retry). Logseq's own move keeps
        the uuids, so references stay intact; where it put the block is read back."""
        target = parent or after or before
        async with write_lock():
            reader = self._reader()
            raw, page = await reader.writable_block(uuid)
            traw, tpage = await reader.writable_block(target)
            if _is_pre_block(raw):
                raise Unprocessable("unsupported", "a page's properties block does not move")
            if before is not None and _is_pre_block(traw):
                raise Unprocessable("unsupported", "nothing goes before a page's properties block")
            if parent is not None and _is_pre_block(traw):
                raise Unprocessable("unsupported", "a page's properties block has no children")
            if canon_page_name(page) != canon_page_name(tpage):
                raise BadRequest("a block moves within its page only")
            tree = await self.backend.call("logseq.Editor.getBlock", [uuid, {"includeChildren": True}])
            inside = {b.get("uuid") for b in _subtree(tree or {})}
            if target in inside:
                raise BadRequest("a block cannot move into itself")
            if await self._placed(uuid, page, parent, after, before):
                return 200, await reader.block(uuid)
            if parent is not None:
                kids = await self._children(parent)
                if kids:
                    await self.backend.call("logseq.Editor.moveBlock", [uuid, kids[-1]["uuid"], {}])
                else:
                    await self.backend.call("logseq.Editor.moveBlock", [uuid, parent, {"children": True}])
            elif after is not None:
                await self.backend.call("logseq.Editor.moveBlock", [uuid, after, {}])
            else:
                await self.backend.call("logseq.Editor.moveBlock", [uuid, before, {"before": True}])
            if self.settle:
                await asyncio.sleep(self.settle)
            if not await self._placed(uuid, page, parent, after, before):
                raise _placed_otherwise()
            return 200, await self._reader().block(uuid)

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
