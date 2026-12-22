"""App API flashcards (contract §6 "Cards"): decks, due cards, reviews.

Cards are the `#card` blocks of the whole graph; a card's deck is its page.
Their state lives only in Logseq, in the six `card-*` properties (`srs.py`
computes them); the server keeps no card database. Reads go through the same
blacklist as every read (hidden cards are left out of lists, 404 when asked
for directly); a review is a block write like the others: under the global
write lock, with the blacklist checked and the block read back.
"""

from __future__ import annotations

import datetime
from typing import Optional

from ..blacklist import canon_page_name
from ..config import AppConfig
from ..normalize import normalize_block
from ..writelock import write_lock
from ..writes import VERIFY_DELAY
from . import srs
from .blocks import is_uuid, parse_properties, to_block
from .reads import BadRequest, NotFound, Reader, _rows, _utc_now
from .backend import Backend
from .writes import Conflict, Unprocessable, Writer

DUE_LIMIT = 20
DUE_LIMIT_MAX = 100
ALL_LIMIT = 200
ALL_LIMIT_MAX = 500
# A review may come from a phone whose clock runs a little ahead; more than
# this in the future is a bad clock or a bad body.
FUTURE_SLACK = datetime.timedelta(minutes=5)
# Older than any Logseq card; also keeps date arithmetic far from its limits.
EARLIEST = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
_FILES_QUERY = (
    "[:find ?p ?c :where [?f :file/path ?p] "
    f'[(contains? #{{"{srs.MATRIX_PATH}" "{srs.CONFIG_PATH}"}} ?p)] [?f :file/content ?c]]'
)
# Ranks of the study order: forgotten first, then reviews by schedule, new last.
_FORGOTTEN, _REVIEW, _NEW = 0, 1, 2


def _card(block: dict, page: Optional[str]) -> dict:
    """A `Card`: the block (question = text, answer = children), its page, its state."""
    props = block["properties"]
    return {"block": block, "page": page, "state": srs.state(props), "is_new": srs.is_new(props)}


def _in_deck(page: str, deck: Optional[str]) -> bool:
    if not deck:
        return True
    name = canon_page_name(page)
    return name == deck or name.startswith(deck + "/")


def _limit(value: Optional[str], default: int = DUE_LIMIT, maximum: int = DUE_LIMIT_MAX) -> int:
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except ValueError:
        raise BadRequest("limit must be a number") from None
    if not 1 <= n <= maximum:
        raise BadRequest(f"limit must be 1–{maximum}")
    return n


def _offset(value: Optional[str]) -> int:
    if value in (None, ""):
        return 0
    try:
        n = int(value)
    except ValueError:
        raise BadRequest("offset must be a number") from None
    if n < 0:
        raise BadRequest("offset must be 0 or more")
    return n


def _outline(tree: list, out: dict[str, tuple[int, dict]]) -> None:
    """uuid → (position in the page, raw block with children), in outline order."""
    for raw in tree:
        if not isinstance(raw, dict):
            continue
        uuid = str(raw.get("uuid") or "").lower()
        if uuid and uuid not in out:
            out[uuid] = (len(out), raw)
        _outline(raw.get("children") or [], out)


class Cards:
    def __init__(
        self,
        backend: Backend,
        config: AppConfig,
        now=_utc_now,
        settle: float = VERIFY_DELAY,
        tz: Optional[datetime.tzinfo] = None,
    ) -> None:
        self.backend = backend
        self.config = config
        self._now = now
        self.tz = tz  # None: the server's own zone (`TZ`)
        self.writer = Writer(backend, config, now=now, settle=settle)

    def _reader(self) -> Reader:
        return Reader(self.backend, self.config, now=self._now)

    # -- GET /cards/decks -----------------------------------------------------

    async def decks(self) -> dict:
        now = self._now()
        decks: dict[str, dict] = {}
        for norm in await self._reader().visible_cards():
            props = parse_properties(norm["raw_content"])
            deck = decks.setdefault(
                canon_page_name(norm["page"]), {"name": norm["page"], "total": 0, "due": 0, "new": 0}
            )
            deck["total"] += 1
            deck["due"] += srs.is_due(props, now)
            deck["new"] += srs.is_new(props)
        return {"decks": [decks[k] for k in sorted(decks)]}

    # -- GET /cards/due -------------------------------------------------------

    async def due(self, deck: Optional[str], limit: Optional[str]) -> dict:
        n = _limit(limit)
        wanted = canon_page_name(deck or "") or None
        reader = self._reader()
        now = self._now()
        found = []
        for norm in await reader.visible_cards():
            if not _in_deck(norm["page"], wanted):
                continue
            props = parse_properties(norm["raw_content"])
            if not srs.is_due(props, now):
                continue
            rank = _FORGOTTEN if srs.is_forgotten(props) else _NEW if srs.is_new(props) else _REVIEW
            nxt = srs.next_schedule(props)
            found.append((rank, nxt.timestamp() if nxt else float("-inf"),
                          canon_page_name(norm["page"]), norm))
        found.sort(key=lambda c: c[:3])
        # Within a page, cards keep their outline order (new words come in the
        # order they were written). The outline only orders cards that share
        # rank, schedule and page, so only the pages among the first `n` so far
        # need theirs: a card sorted after the n-th cannot move ahead of it.
        trees: dict[str, dict[str, tuple[int, dict]]] = {}
        for _, _, page, norm in found[:n]:
            if page not in trees:
                tree = await self.backend.call("logseq.Editor.getPageBlocksTree", [norm["page"]])
                trees[page] = {}
                _outline(tree if isinstance(tree, list) else [], trees[page])

        def position(c) -> int:
            hit = trees.get(c[2], {}).get(str(c[3].get("uuid") or "").lower())
            return hit[0] if hit else len(found)

        found.sort(key=lambda c: (*c[:3], position(c)))
        cards = await self._cards(reader, [(page, norm) for _, _, page, norm in found[:n]], trees)
        return {"cards": cards, "resolved": await reader.resolved([c["block"] for c in cards])}

    async def _cards(self, reader: Reader, chosen: list, trees: dict) -> list[dict]:
        """`Card`s of `(page, norm)` pairs, each read from its page's tree (with its
        answer) behind the blacklist; a card moved or deleted since the query is left out."""
        bl = await reader.blacklist()
        cards = []
        for page, norm in chosen:
            hit = trees.get(page, {}).get(str(norm.get("uuid") or "").lower())
            if hit is None:
                continue  # moved or deleted since the query: not in this list
            tree_norm = normalize_block(hit[1])
            if reader._hidden(bl, tree_norm, norm["page"]):
                continue
            if bl.active:
                tree_norm = bl.filter_blocks([tree_norm])[0]
            cards.append(_card(to_block(tree_norm), norm["page"]))
        return cards

    # -- GET /cards/all (0.31) ------------------------------------------------

    async def browse(self, deck: Optional[str], limit: Optional[str], offset: Optional[str]) -> dict:
        """Every visible card of `deck` (the page, or its namespace like /cards/due),
        whatever its schedule, in page then outline order: to look through, not to
        study. `limit` per call (default 200, at most 500) from `offset`; `total`
        is the deck's count."""
        wanted = canon_page_name(deck or "")
        if not wanted:
            raise BadRequest("deck is required")
        n = _limit(limit, ALL_LIMIT, ALL_LIMIT_MAX)
        start = _offset(offset)
        reader = self._reader()
        by_page: dict[str, list[dict]] = {}
        for norm in await reader.visible_cards():
            if _in_deck(norm["page"], wanted):
                by_page.setdefault(canon_page_name(norm["page"]), []).append(norm)
        # Pages in name order, cards in outline order: only the pages that overlap
        # [start, start + n) are read (a namespace deck may span many pages).
        trees: dict[str, dict[str, tuple[int, dict]]] = {}
        chosen: list[tuple[str, dict]] = []
        end, seen = start + n, 0
        for page in sorted(by_page):
            items = by_page[page]
            first, seen = seen, seen + len(items)
            if seen <= start or first >= end:
                continue
            tree = await self.backend.call("logseq.Editor.getPageBlocksTree", [items[0]["page"]])
            trees[page] = {}
            _outline(tree if isinstance(tree, list) else [], trees[page])
            outline = trees[page]
            items.sort(key=lambda norm: outline.get(str(norm.get("uuid") or "").lower(), (len(outline),))[0])
            chosen += [(page, norm) for i, norm in enumerate(items, first) if start <= i < end]
        cards = await self._cards(reader, chosen, trees)
        return {"cards": cards, "total": seen,
                "resolved": await reader.resolved([c["block"] for c in cards])}

    # -- POST /cards/{uuid}/review -------------------------------------------

    async def _is_card(self, uuid: str) -> bool:
        dq = (
            '[:find ?b :where [?p :block/name "card"] [?b :block/refs ?p] '
            f'[?b :block/uuid ?u] [(str ?u) ?s] [(= ?s "{uuid}")]]'
        )
        return bool(_rows(await self.backend.call("logseq.DB.datascriptQuery", [dq])))

    async def _settings(self) -> tuple[srs.Matrix, srs.Settings]:
        """The graph's matrix and `:srs/*` settings, read through Logseq (read only)."""
        rows = _rows(await self.backend.call("logseq.DB.datascriptQuery", [_FILES_QUERY]))
        files = {
            r[0]: r[1] for r in rows
            if isinstance(r, list) and len(r) == 2 and all(isinstance(x, str) for x in r)
        }
        return srs.parse_matrix(files.get(srs.MATRIX_PATH)), srs.parse_settings(files.get(srs.CONFIG_PATH))

    async def _answer(self, reader: Reader, uuid: str) -> dict:
        out = await reader.block(uuid)
        return {"card": _card(out["block"], out["page"]), "resolved": out["resolved"]}

    async def review(
        self,
        uuid: str,
        score: int,
        reviewed_at: datetime.datetime,
        seen: Optional[datetime.datetime],
    ) -> tuple[int, dict]:
        if not is_uuid(uuid):
            raise BadRequest("not a block uuid")
        if score not in srs.GRADES:
            raise BadRequest("score must be 1, 3 or 5")
        if reviewed_at > self._now() + FUTURE_SLACK:
            raise BadRequest("reviewed_at is in the future")
        if reviewed_at < EARLIEST:
            raise BadRequest("reviewed_at is before 2000")
        async with write_lock():
            # Settings first: the block is read as late as possible before the write, so a
            # Logseq edit made meanwhile is less likely to be overwritten.
            matrix, settings = await self._settings()
            reader = self._reader()
            raw, _ = await reader.writable_block(uuid)
            if not await self._is_card(uuid):
                raise NotFound()
            content = raw.get("content") or ""
            props = parse_properties(content)
            last = srs.last_reviewed(props)
            # A retry of an applied review first: it would fail the next check.
            if srs.same_instant(last, reviewed_at):
                return 200, await self._answer(reader, uuid)
            if not srs.same_instant(last, seen):
                current = (await self._answer(reader, uuid))["card"]
                raise Conflict(current, "the card was reviewed elsewhere since the app read it")
            try:
                new = srs.review(props, score, reviewed_at, matrix, settings, self.tz)
            except (OverflowError, RecursionError):
                # Hand-made state (dozens of repeats) can make Logseq's own formula blow up.
                # A 5xx would make the app retry forever and hold its queue: refuse instead.
                raise Unprocessable("unsupported", "the card's state is out of range for the schedule formula") from None
            try:
                target = srs.set_card_props(content, new)
            except srs.Unwritable as exc:
                raise Unprocessable("unsupported", str(exc)) from None
            await self.backend.call("logseq.Editor.updateBlock", [uuid, target])
            out = await self.writer._read_back(uuid, target)
            return 200, {"card": _card(out["block"], out["page"]), "resolved": out["resolved"]}
