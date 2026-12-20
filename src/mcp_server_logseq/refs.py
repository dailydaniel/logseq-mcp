"""Persisted ids for referenced blocks.

In a file graph a block's uuid survives a re-index only through an `id::` line in
its file. Logseq's editor writes that line when a reference is made by hand; a
write through the plugin API does not, so a `((uuid))` this server writes would
break on the next re-index unless the server writes the `id::` itself — through
`upsertBlockProperty`, the call plugins use for the same purpose.

Always best effort: the reference is already written and works until a
re-index, so a failure here is logged, never raised. A block hidden by the
blacklist is never written to, and neither is one whose check fails.

The `id::` line changes the block's text after the tool that referenced it has
answered, so exact-match edits (`edit_block`) compare without `id::` lines
(`without_id_lines`) — Logseq adds the same line when a human references a block.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable, Iterable, Optional

from .blacklist import Blacklist, taint_query
from .config import AppConfig
from .normalize import normalize_block

log = logging.getLogger(__name__)

Call = Callable[[str, list], Awaitable[Any]]

BLOCK_REF_RE = re.compile(
    r"\(\(([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\)\)"
)
_ID_LINE_RE = re.compile(r"^[ \t]*id::[ \t]*\S", re.IGNORECASE | re.MULTILINE)


# Lines the server itself writes onto blocks: a persisted `id::`, and the
# `agent::` signature of the agent that last wrote the block (memory.py).
_SERVER_LINE_RE = re.compile(r"^[ \t]*(?:id|agent)::[ \t]*\S", re.IGNORECASE)


def without_id_lines(text: str) -> str:
    """`text` without the lines the server adds on its own — `id:: …` and the
    `agent:: …` signature — for comparing a block's content."""
    return "\n".join(line for line in (text or "").split("\n") if not _SERVER_LINE_RE.match(line))


def block_ref_uuids(text: str) -> list[str]:
    """The `((uuid))` references in `text`, lower-cased, each once, in order."""
    return list(dict.fromkeys(u.lower() for u in BLOCK_REF_RE.findall(text or "")))


def needs_id(raw: Any) -> bool:
    """True for a block (a `getBlock` answer) with no persisted `id::` yet. A page's
    properties block is left out, as Logseq's editor leaves it out."""
    if not isinstance(raw, dict) or not isinstance(raw.get("uuid"), str):
        return False
    if raw.get("preBlock?") or raw.get("pre-block?"):
        return False
    props = raw.get("properties")
    if isinstance(props, dict) and props.get("id"):
        return False
    return not _ID_LINE_RE.search(raw.get("content") or "")


async def ensure_id(call: Call, raw: Any) -> bool:
    """Write `id::` on the block `raw` if it needs one; True if it was written.
    Raises what `call` raises, or RuntimeError on an error answer."""
    if not needs_id(raw):
        return False
    answer = await call("logseq.Editor.upsertBlockProperty", [raw["uuid"], "id", raw["uuid"]])
    if isinstance(answer, dict) and "error" in answer:
        raise RuntimeError(f"Logseq refused: {answer.get('error')}")
    return True


async def ensure_ids(call: Call, uuids: Iterable[str], config: Optional[AppConfig] = None) -> None:
    """`ensure_id` for each block by uuid, looked up first; failures are logged.

    For the MCP write paths. With `config`, a block hidden by its blacklist (its
    page, or a tainted block) is left alone; the blacklist is loaded only when a
    block needs an id."""
    bl: Optional[Blacklist] = None
    for uuid in uuids:
        try:
            raw = await call("logseq.Editor.getBlock", [uuid, {"includeChildren": False}])
            if not needs_id(raw):
                continue
            if config is not None and config.blacklist.pages:
                if bl is None:
                    bl = await _loaded_blacklist(call, config)
                if await _hidden(call, bl, raw):
                    continue
            await ensure_id(call, raw)
        except Exception as exc:  # best effort: the reference itself is written
            log.warning("could not persist the id of referenced block %s: %s", uuid, exc)


async def _loaded_blacklist(call: Call, config: AppConfig) -> Blacklist:
    bl = Blacklist(config.blacklist.pages)
    for page in bl.pages:
        rows = await call("logseq.DB.datascriptQuery", [taint_query(page)])
        if isinstance(rows, dict):  # an error answer: fail closed, write nothing
            raise RuntimeError(f"the blacklist could not be loaded: {rows.get('error')}")
        bl.load_taint(rows or [])  # null: nothing references the page
    return bl


async def _hidden(call: Call, bl: Blacklist, raw: dict) -> bool:
    page = raw.get("page")
    page_id = page.get("id") if isinstance(page, dict) else page
    entity = await call("logseq.Editor.getPage", [page_id]) if page_id is not None else None
    name = (entity.get("originalName") or entity.get("name")) if isinstance(entity, dict) else None
    if not name:
        return True  # cannot check it: leave it alone
    return bl.is_page_excluded(name) or bl.is_block_excluded(normalize_block(raw))
