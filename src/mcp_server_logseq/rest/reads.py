"""App API read endpoints (contract §6 "Read"), behind the same blacklist as MCP.

One `Reader` per request: it loads the blacklist's taint once and caches page
names and resolved refs for the request's lifetime.

Blacklist rules for reads:
- a blacklisted page, or a block that is tainted (it, an ancestor or its page
  references a blacklisted page), answers 404 when asked for directly;
- inside a page, such blocks become placeholders (`redacted: true`, no content);
- in lists (tasks, search hits, query results) they are left out;
- `resolved` leaves hidden refs out.
"""

from __future__ import annotations

import datetime
import re
from typing import Optional

from ..blacklist import Blacklist, canon_page_name, taint_query
from ..config import AppConfig, WorklogCfg, _edn_dumps
from ..journal import ISO_DATE_RE, journal_page
from ..normalize import MARKERS, normalize_block
from .. import queries as q
from .backend import Backend, BackendError
from .blocks import (
    block_ref_uuids,
    block_text,
    is_property_only,
    is_uuid,
    iso_day,
    parse_properties,
    to_block,
    to_task,
)

OPEN_MARKERS = ("TODO", "DOING", "NOW", "LATER", "WAITING")
SEARCH_LIMIT = 50
SEARCH_LIMIT_MAX = 200
QUERY_MAX = 200
_PATH_MAX = 100  # ancestors walked for a block's path, a guard against cycles

SEARCH_MIN = 2
_PAGE = "{:block/page [:block/name :block/journal-day :block/original-name]}"
# Only what the App API reads: a `*` pull would ship every attribute of every hit.
_PULL = f"[:block/uuid :block/content {_PAGE}]"
_TASK_PULL = f"[:block/uuid :block/content {_PAGE} {{:block/path-refs [:block/name]}}]"


class NotFound(Exception):
    pass


class BadRequest(Exception):
    pass


def _page_entity_name(entity: dict) -> Optional[str]:
    return entity.get("originalName") or entity.get("original-name") or entity.get("name")


def _page_entity_day(entity: dict) -> Optional[str]:
    return iso_day(entity.get("journalDay") if "journalDay" in entity else entity.get("journal-day"))


def _parse_day(value: str) -> datetime.date:
    if not ISO_DATE_RE.match(value or ""):
        raise BadRequest("date must be YYYY-MM-DD")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise BadRequest(f"{value!r} is not a valid date") from None


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _rows(answer) -> list:
    """A datascriptQuery answer must be a list. Logseq answers nil when no graph
    is loaded (switching, re-indexing): reading that as "no rows" would turn the
    blacklist's taint query into "nothing to hide"."""
    if not isinstance(answer, list):
        raise BackendError(502, "backend_error", "Logseq returned no query result")
    return answer


class Reader:
    def __init__(self, backend: Backend, config: AppConfig, now=_utc_now) -> None:
        self.backend = backend
        self.config = config
        self._now = now
        self._bl: Optional[Blacklist] = None
        self._page_names: dict[int, tuple[Optional[str], Optional[str]]] = {}
        self._resolved: dict[str, Optional[dict]] = {}

    # -- shared -------------------------------------------------------------

    async def blacklist(self) -> Blacklist:
        if self._bl is None:
            bl = Blacklist(self.config.blacklist.pages)
            for page in bl.pages:
                rows = _rows(await self.backend.call("logseq.DB.datascriptQuery", [taint_query(page)]))
                if any(not isinstance(r, list) or len(r) < 3 for r in rows):
                    raise BackendError(502, "backend_error", "Logseq returned a malformed result")
                bl.load_taint(rows)
            self._bl = bl
        return self._bl

    async def _page_of(self, raw: dict) -> tuple[Optional[str], Optional[str]]:
        """(page name, journal day) of a raw block, whatever shape its `page` has."""
        page = raw.get("page")
        if isinstance(page, dict):
            name = _page_entity_name(page)
            if name:
                return name, _page_entity_day(page)
            page = page.get("id")
        if not isinstance(page, int):
            return None, None
        if page not in self._page_names:
            entity = await self.backend.call("logseq.Editor.getPage", [page])
            self._page_names[page] = (
                (_page_entity_name(entity), _page_entity_day(entity))
                if isinstance(entity, dict) else (None, None)
            )
        return self._page_names[page]

    def _hidden(self, bl: Blacklist, norm: dict, page: Optional[str]) -> bool:
        return bool(page and bl.is_page_excluded(page)) or bl.is_block_excluded(norm)

    async def _pull_by_uuids(self, uuids: list[str]) -> dict[str, dict]:
        """One query for many blocks: uuid → raw pull (uuid, content, page)."""
        wanted = sorted({u.lower() for u in uuids if is_uuid(u)})
        if not wanted:
            return {}
        uset = "#{" + " ".join(_edn_dumps(u) for u in wanted) + "}"
        dq = (
            f"[:find (pull ?b {_PULL}) :where [?b :block/uuid ?u] "
            f"[(str ?u) ?s] [(contains? {uset} ?s)]]"
        )
        rows = _rows(await self.backend.call("logseq.DB.datascriptQuery", [dq]))
        return {
            str(raw.get("uuid")).lower(): raw
            for raw in q.flatten_pull_rows(rows) if raw.get("uuid")
        }

    async def _visible(self, raws: list[dict]) -> list[tuple[dict, dict]]:
        """(raw, normalized) pairs a list may show: hidden blocks left out.

        A block whose page is unknown (a configured query that does not pull
        `:block/page`) gets it looked up, so a page check never silently skips.
        """
        bl = await self.blacklist()
        pages: list[tuple[Optional[str], Optional[str]]] = [await self._page_of(r) for r in raws]
        unknown = [r.get("uuid") for r, (name, _) in zip(raws, pages) if name is None]
        found = await self._pull_by_uuids([u for u in unknown if isinstance(u, str)]) if unknown else {}
        out = []
        for raw, (name, day) in zip(raws, pages):
            if name is None:
                hit = found.get(str(raw.get("uuid")).lower())
                if hit is None:
                    continue  # no page, no way to check it: leave it out
                name, day = await self._page_of(hit)
                if name is None:
                    continue
            norm = normalize_block(raw)
            norm["page"], norm["journal_day_iso"] = name, day
            if not self._hidden(bl, norm, name):
                out.append((raw, norm))
        return out

    def _as_task(self, norm: dict) -> dict:
        task = to_task(norm)
        task["journal_day"] = norm.get("journal_day_iso") or task["journal_day"]
        return task

    async def resolved(self, blocks: list[dict]) -> dict:
        """`{uuid: {text, marker, page}}` for the `((refs))` in these `Block`s,
        followed `read.resolve_depth` levels deep; hidden ones left out."""
        bl = await self.blacklist()
        out: dict[str, dict] = {}
        frontier = block_ref_uuids(blocks)
        for _ in range(max(0, self.config.read.resolve_depth)):
            todo = [u for u in frontier if u not in self._resolved]
            if todo:  # one query per level, not one call per ref
                found = await self._pull_by_uuids(todo)
                for uuid in todo:
                    self._resolved[uuid] = await self._resolve_entry(bl, found.get(uuid.lower()))
            nxt: list[str] = []
            for uuid in frontier:
                entry = self._resolved.get(uuid)
                if entry is not None and uuid not in out:
                    out[uuid] = {k: entry[k] for k in ("text", "marker", "page")}
                    nxt.extend(u for u in entry["refs"] if u not in out)
            if not nxt:
                break
            frontier = nxt
        return out

    async def _resolve_entry(self, bl: Blacklist, raw: Optional[dict]) -> Optional[dict]:
        if raw is None:
            return None
        norm = normalize_block(raw)
        page, _ = await self._page_of(raw)
        if page is None or self._hidden(bl, norm, page):
            return None
        block = to_block(norm, children=False)
        return {"text": block["text"], "marker": block["marker"], "page": page,
                "refs": block["refs"]["blocks"]}

    # -- pages ----------------------------------------------------------------

    async def page(self, name: str) -> dict:
        bl = await self.blacklist()
        wanted = (name or "").strip()
        if not wanted or bl.is_page_excluded(wanted):
            raise NotFound()
        if ISO_DATE_RE.match(wanted):
            journal = await journal_page(self.backend, _parse_day(wanted))
            if journal is None:
                raise NotFound()
            wanted = journal
        entity = await self.backend.call("logseq.Editor.getPage", [wanted])
        if not isinstance(entity, dict):
            raise NotFound()
        page_name = _page_entity_name(entity) or wanted
        if bl.is_page_excluded(page_name):
            raise NotFound()
        tree = await self.backend.call("logseq.Editor.getPageBlocksTree", [page_name])
        tree = [b for b in (tree if isinstance(tree, list) else []) if isinstance(b, dict)]

        properties: dict[str, str] = {}
        if tree and self._is_pre_block(tree[0]):
            pre, tree = tree[0], tree[1:]
            pre_norm = normalize_block(pre)
            if not bl.is_block_excluded(pre_norm):
                properties = parse_properties(pre_norm["raw_content"])

        norms = [normalize_block(b) for b in tree]
        if bl.active:
            norms = bl.filter_blocks(norms)
        blocks = [to_block(n) for n in norms]
        return {
            "name": page_name,
            "journal_day": _page_entity_day(entity),
            "properties": properties,
            "blocks": blocks,
            "resolved": await self.resolved(blocks),
        }

    @staticmethod
    def _is_pre_block(raw: dict) -> bool:
        flag = raw.get("preBlock?", raw.get("pre-block?"))
        if flag is not None:
            return bool(flag)
        return is_property_only(raw.get("content") or "")

    # -- blocks ---------------------------------------------------------------

    async def block(self, uuid: str) -> dict:
        if not is_uuid(uuid):
            raise BadRequest("not a block uuid")
        bl = await self.blacklist()
        raw = await self.backend.call("logseq.Editor.getBlock", [uuid, {"includeChildren": True}])
        if not isinstance(raw, dict) or not raw.get("uuid"):
            raise NotFound()
        page, _ = await self._page_of(raw)
        norm = normalize_block(raw)
        if page is None or self._hidden(bl, norm, page):
            raise NotFound()
        if bl.active:
            norm = bl.filter_blocks([norm])[0]

        path: list[dict] = []
        page_id = raw.get("page", {}).get("id") if isinstance(raw.get("page"), dict) else None
        parent = raw.get("parent", {}).get("id") if isinstance(raw.get("parent"), dict) else None
        while isinstance(parent, int) and parent != page_id and len(path) < _PATH_MAX:
            try:
                up = await self.backend.call(
                    "logseq.Editor.getBlock", [parent, {"includeChildren": False}]
                )
            except BackendError:
                break  # the path is a breadcrumb: a shorter one beats no block at all
            if not isinstance(up, dict) or not up.get("uuid"):
                break
            # Taint should already cover ancestors, but Logseq's refs and ours
            # can disagree (a [[ref]] in inline code): check each one anyway.
            if bl.is_block_excluded(normalize_block(up)):
                raise NotFound()
            path.append({"uuid": up["uuid"], "text": block_text(up.get("content") or "")})
            parent = up.get("parent", {}).get("id") if isinstance(up.get("parent"), dict) else None
        path.reverse()

        block = to_block(norm)
        return {"block": block, "page": page, "path": path, "resolved": await self.resolved([block])}

    async def writable_block(self, uuid: str) -> tuple[dict, str]:
        """(raw block, page name) if the app may see this block, else NotFound.

        For writes: the block, its page and every ancestor are checked, as for
        `block`, but strictly — an ancestor that cannot be read fails the call
        instead of cutting the check short."""
        if not is_uuid(uuid):
            raise BadRequest("not a block uuid")
        bl = await self.blacklist()
        raw = await self.backend.call("logseq.Editor.getBlock", [uuid, {"includeChildren": False}])
        if not isinstance(raw, dict) or not raw.get("uuid"):
            raise NotFound()
        page, _ = await self._page_of(raw)
        if page is None or self._hidden(bl, normalize_block(raw), page):
            raise NotFound()
        page_id = raw.get("page", {}).get("id") if isinstance(raw.get("page"), dict) else None
        parent = raw.get("parent", {}).get("id") if isinstance(raw.get("parent"), dict) else None
        for _ in range(_PATH_MAX):
            if not isinstance(parent, int) or parent == page_id:
                return raw, page
            up = await self.backend.call("logseq.Editor.getBlock", [parent, {"includeChildren": False}])
            if not isinstance(up, dict) or not up.get("uuid"):
                raise BackendError(502, "backend_error", "Logseq returned an incomplete block path")
            if bl.is_block_excluded(normalize_block(up)):
                raise NotFound()
            parent = up.get("parent", {}).get("id") if isinstance(up.get("parent"), dict) else None
        raise BackendError(502, "backend_error", "the block is nested too deep to check")

    async def journal_name(self, day: datetime.date) -> Optional[str]:
        """The journal page of `day`, or None; a failing lookup fails the call
        (unlike `journal.journal_page`, a nil answer is not "no journal")."""
        jd = int(day.strftime("%Y%m%d"))
        dq = f"[:find ?name :where [?p :block/journal-day {jd}] [?p :block/original-name ?name]]"
        rows = _rows(await self.backend.call("logseq.DB.datascriptQuery", [dq]))
        names = sorted(r[0] for r in rows if isinstance(r, list) and r and isinstance(r[0], str))
        return names[0] if names else None

    async def page_entity(self, name: str) -> dict:
        """A visible page by name, or `YYYY-MM-DD` for that day's journal; else NotFound."""
        bl = await self.blacklist()
        wanted = (name or "").strip()
        if not wanted or bl.is_page_excluded(wanted):
            raise NotFound()
        if ISO_DATE_RE.match(wanted):
            journal = await self.journal_name(_parse_day(wanted))
            if journal is None:
                raise NotFound()
            wanted = journal
        entity = await self.backend.call("logseq.Editor.getPage", [wanted])
        if not isinstance(entity, dict) or bl.is_page_excluded(_page_entity_name(entity) or wanted):
            raise NotFound()
        return entity

    # -- search ---------------------------------------------------------------

    async def search(self, query: str, limit: Optional[str]) -> dict:
        text = (query or "").strip()
        if len(text) < SEARCH_MIN:
            raise BadRequest(f"q needs at least {SEARCH_MIN} characters")
        if len(text) > QUERY_MAX:
            raise BadRequest(f"q is longer than {QUERY_MAX} characters")
        n = self._limit(limit)
        pattern = _edn_dumps("(?i)" + re.escape(text))
        dq = (
            f"[:find (pull ?b {_PULL}) :where [?b :block/content ?c] "
            f"[(re-pattern {pattern}) ?re] [(re-find ?re ?c)]]"
        )
        raws = q.flatten_pull_rows(_rows(await self.backend.call("logseq.DB.datascriptQuery", [dq])))
        hits = []
        for _, norm in await self._visible(raws):
            hits.append({
                "block": to_block(norm, children=False),
                "page": norm["page"],
                "journal_day": norm["journal_day_iso"],
            })
        # Newest journals first, then pages by name: a stable order for the app.
        hits.sort(key=lambda h: ((h["page"] or "").lower(), h["block"]["uuid"] or ""))
        hits.sort(key=lambda h: h["journal_day"] or "", reverse=True)
        hits = hits[:n]
        return {"hits": hits, "resolved": await self.resolved([h["block"] for h in hits])}

    @staticmethod
    def _limit(value: Optional[str]) -> int:
        if value in (None, ""):
            return SEARCH_LIMIT
        try:
            n = int(value)
        except ValueError:
            raise BadRequest("limit must be a number") from None
        if not 1 <= n <= SEARCH_LIMIT_MAX:
            raise BadRequest(f"limit must be 1–{SEARCH_LIMIT_MAX}")
        return n

    # -- tasks ----------------------------------------------------------------

    async def tasks(
        self,
        marker: Optional[str],
        priority: Optional[str],
        project: Optional[str],
        area: Optional[str],
    ) -> dict:
        markers = self._markers(marker)
        prio = (priority or "").strip().upper() or None
        if prio is not None and prio not in ("A", "B", "C"):
            raise BadRequest("priority must be A, B or C")
        if area not in (None, "", "work", "personal"):
            raise BadRequest("area must be work or personal")
        worklog = self.config.worklog or WorklogCfg()
        ns = canon_page_name(worklog.namespace)
        target = f"{ns}/{canon_page_name(project)}" if project and project.strip() else None

        mset = "#{" + " ".join(_edn_dumps(m) for m in markers) + "}"
        dq = (
            f"[:find (pull ?b {_TASK_PULL}) :where [?b :block/marker ?m] "
            f"[(contains? {mset} ?m)]]"
        )
        raws = q.flatten_pull_rows(_rows(await self.backend.call("logseq.DB.datascriptQuery", [dq])))

        def under(names: set[str], root: str) -> bool:
            return any(n == root or n.startswith(root + "/") for n in names)

        tasks = []
        for raw, norm in await self._visible(raws):
            names = {
                r.get("name") for r in raw.get("path-refs") or raw.get("pathRefs") or []
                if isinstance(r, dict) and isinstance(r.get("name"), str)
            }
            if target and not under(names, target):
                continue
            if area == "work" and not under(names, ns):
                continue
            if area == "personal" and under(names, ns):
                continue
            task = self._as_task(norm)
            if prio and task["priority"] != prio:
                continue
            # For grouping in the app: work or personal, and the worklog project
            # (`<namespace>/<slug>/…` → slug; the first one if several).
            projects = sorted(n[len(ns) + 1:].split("/")[0] for n in names if n.startswith(ns + "/"))
            task["area"] = "work" if under(names, ns) else "personal"
            task["project"] = projects[0] if projects else None
            tasks.append(task)

        rank = {"A": 0, "B": 1, "C": 2}
        tasks.sort(key=lambda t: (
            rank.get(t["priority"] or "", 3),
            min(d for d in (t["scheduled"], t["deadline"], "9999-12-31") if d),
            (t["page"] or "").lower(),
            t["uuid"] or "",
        ))
        return {"tasks": tasks, "resolved": await self.resolved(tasks)}

    @staticmethod
    def _markers(value: Optional[str]) -> list[str]:
        if not value or not value.strip():
            return list(OPEN_MARKERS)
        markers = [m.strip().upper() for m in value.split(",") if m.strip()]
        bad = [m for m in markers if m not in MARKERS]
        if bad:
            raise BadRequest(f"unknown marker(s): {', '.join(bad)}")
        return markers

    # -- today ----------------------------------------------------------------

    async def today(self, date: Optional[str]) -> dict:
        day = _parse_day(date) if date else datetime.date.today()
        journal = None
        name = await journal_page(self.backend, day)
        if name is not None:
            try:
                journal = await self.page(name)
            except NotFound:
                journal = None
        week_plan = await self._query_tasks("week_plan")
        now = await self._query_tasks("now")
        return {
            "date": day.isoformat(),
            "journal": journal,
            "week_plan": week_plan,
            "now": now,
            "cards_due": await self.cards_due(),
            "resolved": await self.resolved(week_plan + now),
        }

    async def _query_tasks(self, name: str) -> list[dict]:
        """Task blocks from a configured query; [] if it is not configured."""
        cq = self.config.queries.get(name)
        if cq is None:
            return []
        rows = await q.run_compiled(self.backend, cq)
        raws = q.flatten_pull_rows(rows if isinstance(rows, list) else [])
        return [self._as_task(norm) for _, norm in await self._visible(raws) if norm.get("status")]

    async def cards_due(self) -> int:
        """`#card` blocks due now, by Logseq's own rule (srs.cljs `query-scheduled`):
        never reviewed, unparseable schedule, or next schedule already past."""
        dq = (
            f"[:find (pull ?b {_PULL}) :where [?p :block/name \"card\"] "
            "[?b :block/refs ?p]]"
        )
        raws = q.flatten_pull_rows(_rows(await self.backend.call("logseq.DB.datascriptQuery", [dq])))
        now = self._now()
        due = 0
        for _, norm in await self._visible(raws):
            props = parse_properties(norm["raw_content"])
            if _card_due(props, now):
                due += 1
        return due


def _card_due(props: dict[str, str], now: datetime.datetime) -> bool:
    try:
        repeats = int(float(props.get("card-repeats", "")))
    except ValueError:
        return True
    if repeats < 1:
        return True
    raw = props.get("card-next-schedule", "")
    try:
        nxt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    if nxt.tzinfo is None:
        nxt = nxt.replace(tzinfo=datetime.timezone.utc)
    return nxt < now


__all__ = ["BadRequest", "NotFound", "Reader"]
