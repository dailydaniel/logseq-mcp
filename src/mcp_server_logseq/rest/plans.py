"""App API week plans (contract §6 "Week plans", 0.20): the owner builds a plan in the app.

A plan is written the way the owner writes one by hand, and the way
`Reader.plans` reads it: a journal block `plan for week D/MM/YY #_week_plan`,
under it one group per section (`#_work/dynamo`, `#_study`), and under each
group its tasks — a line that is only `((ref))` to a task kept elsewhere, or a
new task `TODO [#P] text`.

The app only adds. `POST /plans` writes a new plan with its groups;
`POST /plans/{uuid}/groups` adds groups, or items at the end of a group the plan
already has. Nothing that exists is edited, moved or removed. Like the other
writes (writes.py):

1. one global write lock around the whole check–write–read-back;
2. everything is checked before anything is written: the sections (an existing,
   visible `_…` page, not a meta tag), each ref (a visible task), each text
   (one line, no marker of its own, no link to a hidden page). A bad request
   writes nothing;
3. idempotent: the app mints the uuid of every new block. On a retry a block
   that already exists under the same parent with the same text is skipped, so
   a plan cut short by a lost connection is finished by resending it;
4. a ref to a task already in the group is skipped (a retry needs that too);
5. read back: every new block must be under its parent, or the answer is a 502
   that asks for a retry;
6. each referenced task gets a persisted `id::`, as for any other write.
"""

from __future__ import annotations

import asyncio
import datetime
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from ..blacklist import canon_page_name
from ..journal import default_journal_title
from ..normalize import parse_marker
from ..writelock import write_lock
from .backend import BackendError
from .blocks import is_uuid
from .edits import comparable
from ..config import PlansCfg
from .reads import BadRequest, NotFound, Reader
from .writes import Conflict, Unprocessable, Writer, _not_persisted

MAX_GROUPS = 30
MAX_ITEMS = 100
TEXT_MAX = 2000

# A plain `#name` only when the whole name is what a tag word may hold (as
# normalize's tag parser reads it) and Logseq would not cut it at the end.
_PLAIN_TAG_RE = re.compile(r"^[\w/_.-]+$")
_PRIORITY_LEAD_RE = re.compile(r"^\[#[A-Za-z]\]")


@dataclass
class Item:
    id: str
    ref: Optional[str] = None
    text: Optional[str] = None
    priority: Optional[str] = None

    @property
    def content(self) -> str:
        if self.ref:
            return f"(({self.ref}))"
        return " ".join(["TODO", *([f"[#{self.priority}]"] if self.priority else []), self.text or ""])


@dataclass
class Group:
    section: str
    id: str
    items: list[Item]
    name: str = ""  # the section page's name as written in the graph, once checked


@dataclass
class _Write:
    id: str
    parent: str
    content: str


@dataclass
class _Done:
    written: list[_Write] = field(default_factory=list)


# -- pure -----------------------------------------------------------------------


def plan_title(day: datetime.date, plans: Optional[PlansCfg] = None) -> str:
    """`[plans].title` for `day`, then the plan tag: `plan for week 8/12/26 #_week_plan` by default."""
    plans = plans or PlansCfg()
    title = plans.title.format(
        d=day.day, dd=f"{day.day:02d}", m=day.month, mm=f"{day.month:02d}",
        yy=f"{day.year % 100:02d}", yyyy=f"{day.year:04d}",
    )
    return f"{title} {section_tag(plans.tag)}"


def section_tag(name: str) -> str:
    """`#name`, or `#[[name]]` when the name would end a plain tag early."""
    if _PLAIN_TAG_RE.match(name) and name[-1] not in ".-":
        return f"#{name}"
    return f"#[[{name}]]"


def _id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not is_uuid(value.strip()):
        raise BadRequest(f"{field} must be a UUID")
    return value.strip().lower()


def _keys(data: dict, required: tuple[str, ...], optional: tuple[str, ...], where: str) -> None:
    unknown = sorted(set(data) - set(required) - set(optional))
    if unknown:
        raise BadRequest(f"{where}: unknown field(s): {', '.join(unknown)}")
    missing = [k for k in required if k not in data]
    if missing:
        raise BadRequest(f"{where}: missing field(s): {', '.join(missing)}")


def _item(value: Any, where: str) -> Item:
    if not isinstance(value, dict):
        raise BadRequest(f"{where} must be an object")
    _keys(value, ("id",), ("ref", "text", "priority"), where)
    item = Item(id=_id(value["id"], f"{where}.id"))
    has_ref, has_text = value.get("ref") is not None, value.get("text") is not None
    if has_ref == has_text:
        raise BadRequest(f"{where} needs exactly one of ref and text")
    if has_ref:
        if value.get("priority") is not None:
            raise BadRequest(f"{where}: priority goes with text only")
        item.ref = _id(value["ref"], f"{where}.ref")
        return item
    text = value["text"]
    if not isinstance(text, str) or not text.strip():
        raise BadRequest(f"{where}.text must be a non-empty string")
    if "\n" in text or "\r" in text:
        raise BadRequest(f"{where}.text must be one line")
    text = " ".join(text.split())
    if len(text) > TEXT_MAX:
        raise BadRequest(f"{where}.text is longer than {TEXT_MAX} characters")
    if parse_marker(text + " ")[0] is not None:
        raise BadRequest(f"{where}.text starts with a task marker: send the bare text, the server writes TODO")
    if _PRIORITY_LEAD_RE.match(text):
        raise BadRequest(f"{where}.text starts with a priority: send it as priority")
    if f"(({item.id}))" in text.lower():
        raise BadRequest(f"{where}.text refers to its own block")
    priority = value.get("priority")
    if priority is not None and priority not in ("A", "B", "C"):
        raise BadRequest(f"{where}.priority must be A, B, C or null")
    item.text, item.priority = text, priority
    return item


def parse_groups(value: Any, taken: tuple[str, ...] = ()) -> list[Group]:
    """The `groups` of a request, checked whole. `taken`: ids already used (the plan's)."""
    if not isinstance(value, list) or not value:
        raise BadRequest("groups must be a non-empty list")
    if len(value) > MAX_GROUPS:
        raise BadRequest(f"at most {MAX_GROUPS} groups per request")
    groups: list[Group] = []
    for gi, raw in enumerate(value):
        where = f"groups[{gi}]"
        if not isinstance(raw, dict):
            raise BadRequest(f"{where} must be an object")
        _keys(raw, ("section", "id", "items"), (), where)
        section = raw["section"]
        if not isinstance(section, str) or not section.strip():
            raise BadRequest(f"{where}.section must be a page name")
        section = section.strip().removeprefix("#").removeprefix("[[").removesuffix("]]").strip()
        if (not section or "\n" in section or "[" in section or "]" in section
                or section.startswith("/") or section.endswith("/") or "//" in section):
            raise BadRequest(f"{where}.section must be a page name")
        items = raw["items"]
        if not isinstance(items, list) or not items:
            raise BadRequest(f"{where}.items must be a non-empty list")
        if len(items) > MAX_ITEMS:
            raise BadRequest(f"{where}: at most {MAX_ITEMS} items per group")
        groups.append(Group(section=section, id=_id(raw["id"], f"{where}.id"),
                            items=[_item(it, f"{where}.items[{ii}]") for ii, it in enumerate(items)]))
    seen_sections: set[str] = set()
    for g in groups:
        c = canon_page_name(g.section)
        if c in seen_sections:
            raise BadRequest(f"section {g.section!r} is given twice")
        seen_sections.add(c)
    ids = [*taken, *(g.id for g in groups), *(i.id for g in groups for i in g.items)]
    if len(ids) != len(set(ids)):
        raise BadRequest("every new block needs its own id")
    return groups


# -- writes -----------------------------------------------------------------------


class PlanWriter:
    """`POST /plans` and `POST /plans/{uuid}/groups`, on top of a `Writer`."""

    def __init__(self, writer: Writer) -> None:
        self.w = writer
        self.backend = writer.backend

    async def create(self, plan_id: str, day: datetime.date, groups: list[Group]) -> tuple[int, dict]:
        title = plan_title(day, getattr(self.w.config, "plans", PlansCfg()))
        async with write_lock():
            reader = self.w._reader()
            name = await reader.journal_name(day)
            existing = await self.backend.call("logseq.Editor.getBlock", [plan_id, {"includeChildren": False}])
            if isinstance(existing, dict) and existing.get("uuid"):
                # A retry: the plan line is there; finish what the first try left out.
                raw, page = await reader.writable_block(plan_id)
                if (name is None or canon_page_name(page) != canon_page_name(name)
                        or comparable(raw.get("content") or "") != comparable(title)):
                    raise Unprocessable("client_id_reused", "a block with this id exists elsewhere or with other text")
                await self._check(reader, groups)
                children = (await reader.block(plan_id))["block"]["children"]
                await self._write_groups(reader, plan_id, children, groups)
                return 200, await self._answer(plan_id)

            if name is not None:
                bl = await reader.blacklist()
                if bl.is_page_excluded(name):
                    raise NotFound()
                other = self._plan_on(reader, await reader.page(name))
                if other is not None:
                    raise Conflict(other, "this day already has a week plan; add to it instead")
            await self._check(reader, groups)
            writes = self._plan_writes(plan_id, [], groups)
            await self._skippable(writes)  # any id already taken: 422 before anything is written
            if name is None:
                await self.backend.call(
                    "logseq.Editor.createPage",
                    [default_journal_title(day), {},
                     {"journal": True, "redirect": False, "createFirstBlock": False}],
                )
                name = await reader.journal_name(day)
                if name is None:
                    raise BackendError(502, "backend_error", "Logseq did not create the journal page")
                if (await reader.blacklist()).is_page_excluded(name):
                    raise NotFound()
            await self.w._append(name, title, plan_id)
            await self._write(plan_id, writes, set())
            return 201, await self._answer(plan_id)

    async def add(self, plan_id: str, groups: list[Group]) -> tuple[int, dict]:
        async with write_lock():
            reader = self.w._reader()
            out = await reader.block(plan_id)
            root = out["block"]
            if not reader.tags_plan(root["refs"]["tags"], root["refs"]["pages"]):
                raise BadRequest(f"not a week plan: the block has no #{reader.plan_tag} tag")
            if root["marker"]:
                raise BadRequest("this plan is a task line, it has no groups")
            await reader.writable_block(plan_id)  # strict: every ancestor too
            await self._check(reader, groups)
            await self._write_groups(reader, plan_id, root["children"], groups)
            return 200, await self._answer(plan_id)

    # -- checks ---------------------------------------------------------------

    async def _check(self, reader: Reader, groups: list[Group]) -> None:
        """Everything a request touches, before anything is written."""
        bl = await reader.blacklist()
        meta = reader.meta_tags()
        prefix = reader.section_prefix
        for g in groups:
            c = canon_page_name(g.section)
            if not c.startswith(prefix) or len(c) <= len(prefix) or Reader.is_meta(c, meta):
                raise BadRequest(f"{g.section!r} is not a plan section (a `{prefix}…` page, not a meta tag)")
            if bl.is_page_excluded(g.section):
                raise NotFound()
            entity = await self.backend.call("logseq.Editor.getPage", [c])
            if not isinstance(entity, dict):
                raise BadRequest(f"section {g.section!r} is not a page")
            g.name = entity.get("originalName") or entity.get("original-name") or g.section
            if bl.is_page_excluded(g.name):
                raise NotFound()
            for item in g.items:
                if item.ref:
                    raw, _ = await reader.writable_block(item.ref)
                    if parse_marker(raw.get("content") or "")[0] is None:
                        raise BadRequest(f"block {item.ref} is not a task")
                else:
                    await self.w._refuse_hidden_refs(reader, item.content)

    # -- writing ------------------------------------------------------------------

    @staticmethod
    def _plan_on(reader: Reader, page: dict) -> Optional[dict]:
        """The first block on a page tagged as a week plan (and not a task), if any."""
        def find(blocks: list[dict]) -> Optional[dict]:
            for b in blocks:
                if b["redacted"]:
                    continue
                if reader.tags_plan(b["refs"]["tags"], b["refs"]["pages"]) and not b["marker"]:
                    return b  # a task line tagged as a plan takes no groups: not in the way
                hit = find(b["children"])
                if hit is not None:
                    return hit
            return None
        return find(page["blocks"])

    @staticmethod
    def _groups_in(children: list[dict]) -> dict[str, tuple[str, set[str]]]:
        """section (canonical) → (group uuid, tasks already in it) for a plan's children."""
        found: dict[str, tuple[str, set[str]]] = {}
        for child in children:
            if child["redacted"] or child["marker"] or Reader._ref_only(child):
                continue
            tasks: set[str] = set()
            for b in Reader._descendants(child["children"]):
                target = Reader._ref_only(b)
                if target:
                    tasks.add(target.lower())
                elif b["marker"]:
                    tasks.add(b["uuid"].lower())
            for name in [*child["refs"]["tags"], *child["refs"]["pages"]]:
                found.setdefault(canon_page_name(name), (child["uuid"].lower(), tasks))
        return found

    def _plan_writes(self, plan_id: str, children: list[dict], groups: list[Group]) -> list[_Write]:
        """The blocks to write, in order: new groups, and items not already in their group."""
        existing = self._groups_in(children)
        plan: list[_Write] = []
        for g in groups:
            c = canon_page_name(g.name or g.section)
            if c in existing:
                parent, tasks = existing[c]
            else:
                plan.append(_Write(g.id, plan_id, section_tag(g.name or g.section)))
                parent, tasks = g.id, set()
                existing[c] = (parent, tasks)
            for item in g.items:
                if item.ref:
                    if item.ref in tasks:
                        continue  # already in this group (or sent twice)
                    tasks.add(item.ref)
                plan.append(_Write(item.id, parent, item.content))
        return plan

    async def _skippable(self, writes: list[_Write]) -> set[str]:
        """Ids already written by an earlier try (same parent, same text). An id taken
        by any other block is a 422 — raised before anything of this request is written."""
        done: set[str] = set()
        db_ids: dict[str, int] = {}
        for write in writes:
            raw = await self.backend.call("logseq.Editor.getBlock", [write.id, {"includeChildren": False}])
            if not (isinstance(raw, dict) and raw.get("uuid")):
                continue
            parent = await self._db_id(write.parent, db_ids)
            if (parent is None or parent != _parent_id(raw)
                    or comparable(raw.get("content") or "") != comparable(write.content)):
                raise Unprocessable("client_id_reused", f"block {write.id} exists elsewhere or with other text")
            done.add(write.id)
        return done

    async def _write_groups(self, reader: Reader, plan_id: str, children: list[dict],
                            groups: list[Group]) -> _Done:
        writes = self._plan_writes(plan_id, children, groups)
        return await self._write(plan_id, writes, await self._skippable(writes))

    async def _write(self, plan_id: str, writes: list[_Write], skip: set[str]) -> _Done:
        done = _Done()
        for write in writes:
            if write.id in skip:
                continue
            await self.w._append(write.parent, write.content, write.id)
            done.written.append(write)
        if done.written:
            if self.w.settle:
                await asyncio.sleep(self.w.settle)
            await self._verify(plan_id, done.written)
            for write in done.written:
                await self.w._persist_ref_ids(write.content, write.id)
        return done

    async def _db_id(self, uuid: str, cache: dict[str, int]) -> Optional[int]:
        if uuid not in cache:
            raw = await self.backend.call("logseq.Editor.getBlock", [uuid, {"includeChildren": False}])
            if isinstance(raw, dict) and isinstance(raw.get("id"), int):
                cache[uuid] = raw["id"]
        return cache.get(uuid)

    async def _verify(self, plan_id: str, written: list[_Write]) -> None:
        """Each new block is under its parent, or Logseq lost it: a 502 asking for a retry."""
        raw = await self.backend.call("logseq.Editor.getBlock", [plan_id, {"includeChildren": True}])
        if not isinstance(raw, dict) or not raw.get("uuid"):
            raise _not_persisted()
        parents: dict[str, str] = {}

        def walk(block: dict) -> None:
            for child in block.get("children") or []:
                if isinstance(child, dict) and isinstance(child.get("uuid"), str):
                    parents[child["uuid"].lower()] = str(block.get("uuid")).lower()
                    walk(child)

        walk(raw)
        for write in written:
            if parents.get(write.id) != write.parent:
                raise _not_persisted()

    async def _answer(self, plan_id: str) -> dict:
        return await self.w._reader().plan(plan_id)


def _parent_id(raw: dict) -> Optional[int]:
    parent = raw.get("parent")
    return parent.get("id") if isinstance(parent, dict) else None


__all__ = ["Group", "Item", "PlanWriter", "parse_groups", "plan_title", "section_tag"]
