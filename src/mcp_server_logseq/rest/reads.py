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
import unicodedata
from typing import Optional

from ..blacklist import Blacklist, canon_page_name, taint_query
from ..config import AppConfig, PlansCfg, TasksCfg, WorklogCfg, _edn_dumps
from ..journal import ISO_DATE_RE, journal_page
from ..normalize import MARKERS, normalize_block
from .. import queries as q
from . import srs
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
_REF_ONLY_RE = re.compile(r"^\(\(([0-9a-fA-F-]{36})\)\)$")
_PLAN_DAYS_TRIED = 4
_RANK = {"A": 0, "B": 1, "C": 2}
# The default plan's "soon": at most this many tasks, of which up to _SOON_WRITTEN undated
# ones written lately keep their place however many dated ones there are.
_SOON_MAX = 50
_SOON_WRITTEN = 15
# What the default plan's "now" holds when the `now` query is not configured.
_NOW_MARKERS = ("DOING", "NOW")


def _plan_days_query(tag: str) -> str:
    """Journal days with a block tagged with the plan tag; the newest few are tried for a plan."""
    return (f"[:find ?d :where [?t :block/name {_edn_dumps(tag)}] [?b :block/refs ?t] "
            "[?b :block/page ?p] [?p :block/journal-day ?d]]")


def _section_pages_query(prefix: str) -> str:
    """Pages a plan may group tasks by: every page named `<prefix>…` (meta namespaces left out later)."""
    return (f"[:find ?name :where [?p :block/name ?n] [(clojure.string/starts-with? ?n {_edn_dumps(prefix)})] "
            "[?p :block/original-name ?name]]")


def _section_use_query(tag: str) -> str:
    """How plans have used them: each plan's direct children (groups, as a rule), with their
    text — the sections are read from it, not from `:block/refs`, where Logseq also puts a
    tag's namespace parents (`#_work/dynamo` refs `_work` too)."""
    return (f"[:find ?gu ?gc ?d ?pn :where [?wp :block/name {_edn_dumps(tag)}] [?plan :block/refs ?wp] "
            "[?g :block/parent ?plan] [?g :block/uuid ?gu] [?g :block/content ?gc] "
            "[?plan :block/page ?p] [?p :block/journal-day ?d] [?p :block/name ?pn]]")
SEARCH_LIMIT = 50
SEARCH_LIMIT_MAX = 200
QUERY_MAX = 200
_PATH_MAX = 100  # ancestors walked for a block's path, a guard against cycles

SEARCH_MIN = 2
PAGES_LIMIT = 20
PAGES_LIMIT_MAX = 100
_PAGE = "{:block/page [:block/name :block/journal-day :block/original-name]}"
# Only what the App API reads: a `*` pull would ship every attribute of every hit.
_PULL = f"[:block/uuid :block/content {_PAGE}]"
_TASK_PULL = f"[:block/uuid :block/content {_PAGE} {{:block/path-refs [:block/name]}}]"
CARDS_QUERY = f'[:find (pull ?b {_PULL}) :where [?p :block/name "card"] [?b :block/refs ?p]]'


class NotFound(Exception):
    pass


class BadRequest(Exception):
    """400. `code` names the reason when the app may act on it (`bad_name`,
    `unknown_page`); plain `bad_request` otherwise."""

    def __init__(self, message: str = "", code: str = "bad_request") -> None:
        super().__init__(message)
        self.code = code


def _page_entity_name(entity: dict) -> Optional[str]:
    return entity.get("originalName") or entity.get("original-name") or entity.get("name")


def _page_entity_day(entity: dict) -> Optional[str]:
    return iso_day(entity.get("journalDay") if "journalDay" in entity else entity.get("journal-day"))


def page_rank(page: dict, query: str) -> tuple:
    """Sort key for a page-name match: the name itself, then one that starts with
    the query, then one with a word (or namespace part) that does, then the rest;
    within each, pages before journals, shorter names first."""
    name = canon_page_name(page["name"])
    q = canon_page_name(query)
    if name == q:
        kind = 0
    elif name.startswith(q):
        kind = 1
    elif any(word.startswith(q) for word in re.split(r"[\s/._-]+", name)):
        kind = 2
    else:
        kind = 3
    return (kind, page["journal_day"] is not None, len(name), name)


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
        self._pages: dict[str, dict] = {}  # page() answers by the name asked for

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
        if name in self._pages:  # /today reads the plan's day, often today's journal too
            return self._pages[name]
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
        self._pages[name] = {
            "name": page_name,
            "journal_day": _page_entity_day(entity),
            "properties": properties,
            "blocks": blocks,
            "resolved": await self.resolved(blocks),
        }
        return self._pages[name]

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
    def _limit(value: Optional[str], default: int = SEARCH_LIMIT, most: int = SEARCH_LIMIT_MAX) -> int:
        if value in (None, ""):
            return default
        try:
            n = int(value)
        except ValueError:
            raise BadRequest("limit must be a number") from None
        if not 1 <= n <= most:
            raise BadRequest(f"limit must be 1–{most}")
        return n

    # -- page names -----------------------------------------------------------

    async def pages(self, query: str, limit: Optional[str]) -> dict:
        """Pages whose name contains `query`, for completing a `[[link]]`."""
        text = unicodedata.normalize("NFC", query or "").strip()
        if not text:
            raise BadRequest("q is required")
        if len(text) > QUERY_MAX:
            raise BadRequest(f"q is longer than {QUERY_MAX} characters")
        n = self._limit(limit, PAGES_LIMIT, PAGES_LIMIT_MAX)
        pattern = _edn_dumps("(?i)" + re.escape(text))
        dq = (
            f"[:find ?name ?day :where [?p :block/name ?n] [(re-pattern {pattern}) ?re] "
            "[(re-find ?re ?n)] [?p :block/original-name ?name] "
            "[(get-else $ ?p :block/journal-day 0) ?day]]"
        )
        rows = _rows(await self.backend.call("logseq.DB.datascriptQuery", [dq]))
        bl = await self.blacklist()
        found = {}
        for row in rows:
            if not (isinstance(row, list) and row and isinstance(row[0], str) and row[0].strip()):
                continue
            name = row[0]
            if bl.is_page_excluded(name):
                continue
            found[canon_page_name(name)] = {"name": name, "journal_day": iso_day(row[1] if len(row) > 1 else None)}
        ranked = sorted(found.values(), key=lambda page: page_rank(page, text))
        return {"pages": ranked[:n]}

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
        tasks = await self._task_list(markers, prio, project, area)
        return {"tasks": tasks, "resolved": await self.resolved(tasks)}

    async def _task_list(
        self, markers: list[str], prio: Optional[str], project: Optional[str], area: Optional[str],
    ) -> list[dict]:
        """`GET /tasks`' list: visible tasks with these markers, with area, project and
        category, by priority, then date, page and uuid."""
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

        meta = {ns} | self.meta_tags()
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
            # Outside work: the owner's own `_<category>` tags (`#_study`, `#_life/health`
            # → study, life), meta tags (worklog, agents, week plan) left out.
            task["category"] = None if task["area"] == "work" else self._category(names, meta, self.category_prefix)
            tasks.append(task)

        tasks.sort(key=lambda t: (
            _RANK.get(t["priority"] or "", 3),
            min(d for d in (t["scheduled"], t["deadline"], "9999-12-31") if d),
            (t["page"] or "").lower(),
            t["uuid"] or "",
        ))
        return tasks

    @property
    def plan_tag(self) -> str:
        """The week plan tag, canonical (`[plans].tag`, `_week_plan` by default)."""
        return canon_page_name(getattr(self.config, "plans", PlansCfg()).tag)

    @property
    def section_prefix(self) -> str:
        """What a plan section's page name starts with (`[plans].section_prefix`, `_`)."""
        return canon_page_name(getattr(self.config, "plans", PlansCfg()).section_prefix)

    @property
    def category_prefix(self) -> str:
        """What a personal category tag starts with (`[tasks].category_prefix`, `_`)."""
        return canon_page_name(getattr(self.config, "tasks", TasksCfg()).category_prefix)

    def meta_tags(self) -> set[str]:
        """Tags that structure the graph rather than name a topic: the agents'
        registry, the worklog root tag and the week plan tag (canonical names)."""
        worklog = self.config.worklog or WorklogCfg()
        return {canon_page_name(worklog.agent_namespace), self.plan_tag,
                canon_page_name(worklog.root_block.lstrip("#").strip("[]"))}

    @staticmethod
    def _category(names: set[str], meta: set[str], prefix: str = "_") -> Optional[str]:
        """`<name>` of the alphabetically first `<prefix><name>[/…]` path ref (a tag on the
        task, an ancestor or its page) outside the meta namespaces."""
        cands = sorted(
            n for n in names
            if n.startswith(prefix) and len(n) > len(prefix)
            and not any(n == m or n.startswith(m + "/") for m in meta)
        )
        return cands[0][len(prefix):].split("/")[0] if cands else None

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
        plans = await self.plans()
        plan_tasks = [i["task"] for p in plans for i in p["items"] + [j for g in p["groups"] for j in g["items"]]]
        # The default plan (0.27): without the `now` query, DOING/NOW tasks; without the
        # `week_plan` query, the tasks coming up soon.
        has_now = self.config.queries.get("now") is not None
        has_plan = self.config.queries.get("week_plan") is not None
        open_tasks = [] if has_now and has_plan else await self._task_list(list(OPEN_MARKERS), None, None, None)
        now = await self._query_tasks("now") if has_now else [t for t in open_tasks if t["marker"] in _NOW_MARKERS]
        out = {
            "date": day.isoformat(),
            "journal": journal,
            "week_plan": week_plan,
            "plans": plans,
            "now": now,
        }
        soon: list[dict] = []
        if not has_plan:
            soon = self._soon(open_tasks, day, {t["uuid"] for t in now})
            out["soon"] = soon
        out["cards_due"] = await self.cards_due()
        out["resolved"] = await self.resolved(week_plan + now + plan_tasks + soon)
        return out

    def _soon(self, tasks: list[dict], day: datetime.date, now: set) -> list[dict]:
        """Open tasks coming up, other than those in `now`: dated within `[plans].soon_days`
        of `day` or overdue, earliest first; then undated ones written on a journal page of
        the last `soon_days` days, newest day first. At most _SOON_MAX: past that, the
        oldest overdue ones go first, and up to _SOON_WRITTEN written ones always stay."""
        days = getattr(self.config, "plans", PlansCfg()).soon_days
        today = day.isoformat()
        until = (day + datetime.timedelta(days=days)).isoformat()
        since = (day - datetime.timedelta(days=days)).isoformat()
        overdue, upcoming, written = [], [], []
        for t in tasks:
            if t["uuid"] in now:
                continue
            when = min((d for d in (t["scheduled"], t["deadline"]) if d), default=None)
            if when is not None and when < today:
                overdue.append((when, t))
            elif when is not None and when <= until:
                upcoming.append((when, t))
            elif when is None and t["journal_day"] and since <= t["journal_day"] <= today:
                written.append(t)
        by_date = lambda p: (p[0], _RANK.get(p[1]["priority"] or "", 3))  # noqa: E731
        overdue.sort(key=by_date)
        upcoming.sort(key=by_date)
        written.sort(key=lambda t: _RANK.get(t["priority"] or "", 3))
        written.sort(key=lambda t: t["journal_day"], reverse=True)  # stable: newest day, then priority
        room = _SOON_MAX - min(len(written), _SOON_WRITTEN)
        upcoming = upcoming[:room]
        overdue = overdue[len(overdue) - min(len(overdue), room - len(upcoming)):]  # the most recent ones
        dated = [t for _, t in overdue + upcoming]
        return dated + written[:_SOON_MAX - len(dated)]

    # -- week plan --------------------------------------------------------------

    async def plans(self) -> list[dict]:
        """The latest week plan as it is written: groups of tasks, in page order.

        On only when the `week_plan` query is configured. The newest journal days with a
        block tagged `#_week_plan` are tried in turn, and the first that holds a plan with
        tasks in it wins (a mere mention of the tag on a later day does not hide the plan).
        The day is read like any page, behind the blacklist. A block tagged `#_week_plan`
        (not inside another one) is a plan. Its children are groups (`#_work/dynamo`,
        `#_study`) or tasks; a plan line that is itself a task is its own item. A group's
        items are its descendants that are tasks, or that are only a `((ref))` to a task
        elsewhere — shown as that task. Hidden tasks, plain notes, empty groups and empty
        plans are left out.
        """
        if self.config.queries.get("week_plan") is None:
            return []
        rows = _rows(await self.backend.call("logseq.DB.datascriptQuery", [_plan_days_query(self.plan_tag)]))
        days = sorted({r[0] for r in rows if isinstance(r, list) and r and isinstance(r[0], int)}, reverse=True)
        for jd in days[:_PLAN_DAYS_TRIED]:
            try:
                day = datetime.date(jd // 10000, jd // 100 % 100, jd % 100)
            except ValueError:
                continue
            name = await journal_page(self.backend, day)
            if name is None:
                continue
            try:
                page = await self.page(name)
            except NotFound:
                continue
            plans = await self._plans_on(page)
            if plans:
                return plans
        return []

    async def plan_sections(self) -> dict:
        """The pages a week plan may group tasks by (`#_work/dynamo`, `#_study`).

        Every visible page named `_…`, except the meta tags and what is under them
        (`_week_plan`, the agents' registry, the worklog root tag). `used` counts the
        plan lines that reference it (groups, as a rule), `last_used` is the newest
        such plan's day. Most recently used first, then most used, then by name."""
        bl = await self.blacklist()
        meta = self.meta_tags()
        names: dict[str, str] = {}
        prefix = self.section_prefix
        rows = _rows(await self.backend.call("logseq.DB.datascriptQuery", [_section_pages_query(prefix)]))
        for row in rows:
            name = row[0] if isinstance(row, list) and row else None
            if not isinstance(name, str) or not name.strip():
                continue
            c = canon_page_name(name)
            if len(c) <= len(prefix) or not c.startswith(prefix) or self.is_meta(c, meta) or bl.is_page_excluded(name):
                continue
            names.setdefault(c, name)
        used: dict[str, list[int]] = {}
        rows = _rows(await self.backend.call("logseq.DB.datascriptQuery", [_section_use_query(self.plan_tag)]))
        for row in rows:
            if not (isinstance(row, list) and len(row) >= 4 and isinstance(row[1], str)
                    and isinstance(row[2], int) and isinstance(row[3], str)):
                continue
            norm = normalize_block({"uuid": str(row[0]), "content": row[1]})
            if bl.is_page_excluded(row[3]) or bl.is_block_excluded(norm):
                continue  # a hidden group counts for nothing
            for c in {canon_page_name(n) for n in norm["tags"] + norm["page_refs"]}:
                if c in names:
                    used.setdefault(c, []).append(row[2])
        sections = [
            {"name": name, "used": len(used.get(c, [])),
             "last_used": iso_day(max(used[c])) if used.get(c) else None}
            for c, name in names.items()
        ]
        sections.sort(key=lambda s: (s["name"].lower(),))
        sections.sort(key=lambda s: (s["last_used"] or "", s["used"]), reverse=True)
        return {"sections": sections}

    @staticmethod
    def is_meta(name: str, meta: set[str]) -> bool:
        return any(name == m or name.startswith(m + "/") for m in meta)

    async def plan(self, uuid: str) -> dict:
        """`{plan, resolved}` for one plan block, read as `plans` reads it."""
        out = await self.block(uuid)
        root = out["block"]
        page = await self.page(out["page"])
        for plan in await self._plans_on(page):
            if plan["uuid"].lower() == root["uuid"].lower():
                tasks = [i["task"] for i in plan["items"]] + [
                    i["task"] for g in plan["groups"] for i in g["items"]]
                return {"plan": plan, "resolved": await self.resolved(tasks)}
        # Nothing in it the app may see (yet): the plan line alone.
        return {"plan": {"uuid": root["uuid"], "text": root["text"], "page": page["name"],
                         "journal_day": page["journal_day"], "items": [], "groups": []},
                "resolved": {}}

    async def _plans_on(self, page: dict) -> list[dict]:
        roots: list[dict] = []

        def find(blocks: list[dict]) -> None:
            for b in blocks:
                if b["redacted"]:
                    continue
                if self.tags_plan(b["refs"]["tags"], b["refs"]["pages"]):
                    roots.append(b)
                else:
                    find(b["children"])

        find(page["blocks"])
        targets = await self._ref_targets([
            u for r in roots for b in self._descendants([r])
            for u in [self._ref_only(b)] if u
        ])

        def item(b: dict) -> Optional[dict]:
            if b["marker"]:
                task = {**b, "children": [], "page": page["name"], "journal_day": page["journal_day"]}
                return {"uuid": b["uuid"], "task": task}
            target = self._ref_only(b)
            if target and target.lower() in targets:
                return {"uuid": b["uuid"], "task": targets[target.lower()]}
            return None

        def items(blocks: list[dict]) -> list[dict]:
            return [i for b in self._descendants(blocks) for i in [item(b)] if i]

        plans = []
        for root in roots:
            loose: list[dict] = []
            groups: list[dict] = []
            if item(root):  # `TODO … #_week_plan`: the plan line is a task, with its subtasks
                loose = items([root])
            else:
                for child in root["children"]:
                    if child["redacted"]:
                        continue
                    if item(child):
                        loose.extend(items([child]))
                        continue
                    found = items(child["children"])
                    if found:
                        groups.append({"uuid": child["uuid"], "text": child["text"],
                                       "tags": child["refs"]["tags"], "items": found})
            if loose or groups:
                plans.append({"uuid": root["uuid"], "text": root["text"], "page": page["name"],
                              "journal_day": page["journal_day"], "items": loose, "groups": groups})
        return plans

    def tags_plan(self, tags, pages) -> bool:
        tag = self.plan_tag
        return any(canon_page_name(n) == tag for n in list(tags or []) + list(pages or []))

    @staticmethod
    def _descendants(blocks: list[dict]):
        """Blocks and their children, in page order; placeholders and what is under them skipped."""
        for b in blocks:
            if b["redacted"]:
                continue
            yield b
            yield from Reader._descendants(b["children"])

    @staticmethod
    def _ref_only(block: dict) -> Optional[str]:
        """The uuid if this block (with no marker) is only a `((ref))`, else None."""
        if block["marker"]:
            return None
        m = _REF_ONLY_RE.match(block["text"].strip())
        return m.group(1) if m else None

    async def _ref_targets(self, uuids: list[str]) -> dict[str, dict]:
        """uuid (lowercase) → Task, for the visible tasks among these blocks."""
        found = await self._pull_by_uuids(uuids)
        return {
            str(norm.get("uuid")).lower(): self._as_task(norm)
            for _, norm in await self._visible(list(found.values())) if norm.get("status")
        }

    async def _query_tasks(self, name: str) -> list[dict]:
        """Task blocks from a configured query; [] if it is not configured."""
        cq = self.config.queries.get(name)
        if cq is None:
            return []
        rows = await q.run_compiled(self.backend, cq)
        raws = q.flatten_pull_rows(rows if isinstance(rows, list) else [])
        return [self._as_task(norm) for _, norm in await self._visible(raws) if norm.get("status")]

    async def visible_cards(self) -> list[dict]:
        """Every `#card` block the app may see, normalized, with `page` and
        `journal_day_iso` set. A card is a block that references the `card`
        page (`#card`, `[[card]]`, `tags:: card`), as Logseq's own query has it."""
        raws = q.flatten_pull_rows(_rows(await self.backend.call("logseq.DB.datascriptQuery", [CARDS_QUERY])))
        return [norm for _, norm in await self._visible(raws)]

    async def cards_due(self) -> int:
        """`#card` blocks due now, by Logseq's own rule (srs.cljs `query-scheduled`):
        never reviewed, unparseable schedule, or next schedule already past."""
        now = self._now()
        return sum(
            1 for norm in await self.visible_cards()
            if srs.is_due(parse_properties(norm["raw_content"]), now)
        )


__all__ = ["BadRequest", "NotFound", "Reader"]
