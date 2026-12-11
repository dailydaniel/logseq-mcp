"""A tiny in-memory Logseq for App API read tests.

It answers the handful of HTTP API calls the reads make, in the shapes the
real API uses: getPage/getPageBlocksTree/getBlock return camelCase keys and
`page`/`parent` as `{id}`; datascriptQuery pulls return kebab-case keys. Refs
and path-refs are derived from content, as Logseq does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from mcp_server_logseq.blacklist import canon_page_name
from mcp_server_logseq.normalize import extract_refs, parse_marker


@dataclass
class Page:
    id: int
    name: str
    journal_day: Optional[int] = None


@dataclass
class Block:
    id: int
    uuid: str
    content: str
    page: int
    parent: int  # a block id, or the page id for top-level blocks
    children: list[int] = field(default_factory=list)
    pre_block: bool = False
    # False: Logseq makes no refs from this content (e.g. a [[ref]] inside
    # inline code), while the content regex still sees one.
    logseq_refs: bool = True


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


class FakeLogseq:
    def __init__(self) -> None:
        self.pages: dict[int, Page] = {}
        self.blocks: dict[int, Block] = {}
        self.top: dict[int, list[int]] = {}
        self._next = 1000
        self.calls: list[str] = []
        self.fail_on: Optional[str] = None  # method name → answer {"error": ...}
        self.null_on: Optional[str] = None  # method name → answer null

    # -- building -----------------------------------------------------------

    def page(self, name: str, journal_day: Optional[int] = None) -> int:
        pid = len(self.pages) + 1
        self.pages[pid] = Page(pid, name, journal_day)
        self.top[pid] = []
        return pid

    def block(self, page: int, content: str, parent: Optional[int] = None, n: Optional[int] = None,
              pre_block: bool = False, logseq_refs: bool = True) -> Block:
        self._next += 1
        bid = self._next
        b = Block(bid, uid(n if n is not None else bid), content, page, parent or page,
                  pre_block=pre_block, logseq_refs=logseq_refs)
        self.blocks[bid] = b
        if parent:
            self.blocks[parent].children.append(bid)
        else:
            self.top[page].append(bid)
        return b

    # -- derived ------------------------------------------------------------

    def _page_by_name(self, name: str) -> Optional[Page]:
        c = canon_page_name(name)
        return next((p for p in self.pages.values() if canon_page_name(p.name) == c), None)

    def _refs(self, b: Block) -> set[str]:
        if not b.logseq_refs:
            return set()
        pages, tags, _ = extract_refs(b.content)
        return {canon_page_name(x) for x in pages + tags}

    def _path_refs(self, b: Block) -> set[str]:
        names = set(self._refs(b)) | {canon_page_name(self.pages[b.page].name)}
        parent = b.parent
        while parent in self.blocks:
            names |= self._refs(self.blocks[parent])
            parent = self.blocks[parent].parent
        return names

    def _by_uuid(self, uuid: str) -> Optional[Block]:
        return next((b for b in self.blocks.values() if b.uuid == uuid), None)

    # -- shapes -------------------------------------------------------------

    def _api_page(self, p: Page) -> dict:
        out = {"id": p.id, "name": canon_page_name(p.name), "originalName": p.name,
               "journal?": p.journal_day is not None}
        if p.journal_day:
            out["journalDay"] = p.journal_day
        return out

    def _api_block(self, b: Block, children: bool) -> dict:
        out: dict[str, Any] = {
            "id": b.id, "uuid": b.uuid, "content": b.content,
            "page": {"id": b.page}, "parent": {"id": b.parent},
            "properties": {"camelCasedKey": "not used by the App API"},
        }
        if b.pre_block:
            out["preBlock?"] = True
        if children:
            out["children"] = [self._api_block(self.blocks[c], True) for c in b.children]
        return out

    def _pulled(self, b: Block, path_refs: bool = False, page: bool = True) -> dict:
        p = self.pages[b.page]
        out: dict[str, Any] = {"uuid": b.uuid, "content": b.content}
        if page:
            out["page"] = {"name": canon_page_name(p.name), "original-name": p.name}
            if p.journal_day:
                out["page"]["journal-day"] = p.journal_day
        marker, priority = parse_marker(b.content)
        if marker:
            out["marker"] = marker
        if path_refs:
            out["path-refs"] = [{"name": n} for n in sorted(self._path_refs(b))]
        return out

    # -- the API ------------------------------------------------------------

    async def call(self, method: str, args: Optional[list[Any]] = None) -> Any:
        args = args or []
        self.calls.append(method)
        if self.fail_on == method:
            return {"error": "simulated failure"}
        if self.null_on == method:
            return None
        if method == "logseq.Editor.getPage":
            key = args[0]
            p = self.pages.get(key) if isinstance(key, int) else self._page_by_name(key)
            return self._api_page(p) if p else None
        if method == "logseq.Editor.getPageBlocksTree":
            p = self._page_by_name(args[0])
            return [self._api_block(self.blocks[i], True) for i in self.top[p.id]] if p else None
        if method == "logseq.Editor.getBlock":
            key, opts = args[0], (args[1] if len(args) > 1 else {})
            b = self.blocks.get(key) if isinstance(key, int) else self._by_uuid(key)
            return self._api_block(b, bool(opts.get("includeChildren"))) if b else None
        if method == "logseq.DB.datascriptQuery":
            return self._query(args[0])
        raise AssertionError(f"unexpected call {method}")

    def _query(self, dq: str) -> list:
        m = re.search(r"\[\(str \?u\) \?s\] \[\(contains\? #\{([^}]*)\} \?s\)\]", dq)
        if m:  # blocks by uuid
            wanted = set(re.findall(r'"([^"]+)"', m.group(1)))
            return [[self._pulled(b)] for b in self.blocks.values() if b.uuid in wanted]
        m = re.search(r":block/journal-day (\d{8})\]", dq)
        if m:  # journal_page()
            day = int(m.group(1))
            return [[p.name] for p in self.pages.values() if p.journal_day == day]
        m = re.search(r'\(clojure\.string/starts-with\? \?n "([^"]+)"\)\] \[\?b :block/path-refs', dq)
        if m:  # taint query
            prefix = m.group(1)
            rows = []
            for b in self.blocks.values():
                for n in self._path_refs(b):
                    if n.startswith(prefix):
                        rows.append([n, b.uuid, b.content])
            return rows
        if ':block/name "card"' in dq:
            return [[self._pulled(b)] for b in self.blocks.values() if "card" in self._refs(b)]
        m = re.search(r"\(contains\? #\{([^}]*)\} \?m\)", dq)
        if m and ":block/marker" in dq:
            wanted = set(re.findall(r'"([^"]+)"', m.group(1)))
            return [[self._pulled(b, path_refs=True)] for b in self.blocks.values()
                    if parse_marker(b.content)[0] in wanted]
        m = re.search(r'\(re-pattern "((?:[^"\\]|\\.)*)"\)', dq)
        if m:  # search
            pattern = m.group(1).encode().decode("unicode_escape")
            flags = re.IGNORECASE if pattern.startswith("(?i)") else 0
            rx = re.compile(pattern.removeprefix("(?i)"), flags)
            return [[self._pulled(b)] for b in self.blocks.values() if rx.search(b.content)]
        m = re.search(r";fake-(marker|nopage) (\w+)", dq)
        if m:  # a configured query in tests; `nopage` pulls no :block/page
            return [[self._pulled(b, page=m.group(1) == "marker")] for b in self.blocks.values()
                    if parse_marker(b.content)[0] == m.group(2) or "#plan" in b.content]
        raise AssertionError(f"unexpected query {dq}")


def sample_graph() -> FakeLogseq:
    """A small graph: a project namespace, a journal, cards and a blacklisted page."""
    g = FakeLogseq()
    projects = g.page("Projects")
    g.page("_work")
    g.page("_work/acme")
    journal = g.page("Jan 2nd, 2026", journal_day=20260102)
    notes = g.page("Notes")
    secret = g.page("secret")

    g.block(projects, "TODO [#A] Write report\nSCHEDULED: <2026-01-05 Mon .+1w>", n=1)
    g.block(projects, "DONE Old thing", n=2)

    group = g.block(journal, "#_work/acme", n=10)
    g.block(journal, "TODO Fix the bug\nDEADLINE: <2026-01-03 Sat>", parent=group.id, n=11)
    g.block(journal, "TODO [#B] Buy milk", n=12)
    mention = g.block(journal, "Meeting about [[secret]] plans", n=13)
    g.block(journal, "DOING child of a hidden block", parent=mention.id, n=14)
    g.block(journal, f"See (({uid(1)})) and (({uid(30)})) and (({uid(99)}))", n=15)
    g.block(journal, "NOW Plan the day #plan", n=16)

    g.block(notes, "type:: note\ntags:: demo", n=20, pre_block=True)
    g.block(notes, "What is 2+2? #card\ncard-repeats:: 1\n"
                   "card-next-schedule:: 2025-12-01T00:00:00.000Z", n=21)
    g.block(notes, "Capital of Nowhere? #card\ncard-repeats:: 2\n"
                   "card-next-schedule:: 2027-01-01T00:00:00.000Z", n=22)
    g.block(notes, "A new card #card", n=23)
    g.block(notes, f"Quote: (({uid(21)}))", n=24)
    g.block(notes, f"Chain (({uid(26)})) and a broken ((------------------------------------))", n=25)
    g.block(notes, f"Second hop (({uid(30)}))", n=26)
    coded = g.block(notes, "Talk about `[[secret]]` in code", n=27, logseq_refs=False)
    g.block(notes, "Child of the code block", parent=coded.id, n=28)

    g.block(secret, "TODO secret task", n=30)
    g.block(secret, "secret card #card", n=31)
    g.block(secret, "NOW secret now", n=32)
    return g
