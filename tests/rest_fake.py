"""A tiny in-memory Logseq for App API tests.

It answers the handful of HTTP API calls the App API makes, in the shapes the
real API uses: getPage/getPageBlocksTree/getBlock return camelCase keys and
`page`/`parent` as `{id}`; datascriptQuery pulls return kebab-case keys. Refs
and path-refs are derived from content, as Logseq does.

Writes follow Logseq where the App API depends on it: `customUUID` becomes an
`id::` line, a taken uuid is an error answer, `updateBlock` keeps the `id::`
line and the LOGBOOK when the new text leaves them out. `drop_writes` makes
writes vanish, like the lost writes seen on a live graph.
"""

from __future__ import annotations

import datetime
import re
import uuid as uuidlib
from dataclasses import dataclass, field
from typing import Any, Optional

import edn_format

from mcp_server_logseq.blacklist import canon_page_name
from mcp_server_logseq.normalize import parse_marker


@dataclass
class Page:
    id: int
    name: str
    journal_day: Optional[int] = None
    file: bool = True  # False: a page Logseq knows only because something mentions it
    properties: dict = field(default_factory=dict)  # `:block/properties` of the page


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


_LINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
_TAG_RE = re.compile(r"(?<![\w\[\]])#(?:\[\[([^\[\]]+)\]\]|([^\s#\[\],]+))")
_FAKE_PROP_RE = re.compile(r"^\s*([^\s:]+)::(?:\s+(.*))?$")
_HIDDEN = {"id", "collapsed", "heading", "created-at", "updated-at"}
_EDITABLE = {"tags", "alias", "title", "icon", "template", "public"}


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
        self.drop_writes = False  # writes answer as usual but change nothing
        self.misplace_moves = False  # moveBlock answers but leaves the block where it was
        self.writes: list[tuple[str, list]] = []  # every write call, with its args
        self.files: dict[str, str] = {}  # graph files with `:file/content` (path → text)
        # createPage with properties: Logseq writes the page's file about a second later.
        # This many registry reads see the new page without a file first.
        self.file_lag = 0
        self._file_due: dict[int, int] = {}

    # -- building -----------------------------------------------------------

    def page(self, name: str, journal_day: Optional[int] = None, *, file: bool = True,
             properties: Optional[dict] = None) -> int:
        pid = len(self.pages) + 1
        self.pages[pid] = Page(pid, name, journal_day, file, dict(properties or {}))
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
        """Page refs the way Logseq makes them — written apart from the server's
        own parsing (normalize.extract_refs, edits.referenced_pages), so a test
        of the server's blacklist check cannot pass by sharing its blind spots:
        innermost links, tags without trailing punctuation, property names
        (unless built in) and property values."""
        if not b.logseq_refs:
            return set()
        names = set(_LINK_RE.findall(b.content))
        for bracketed, word in _TAG_RE.findall(b.content):
            names.add(bracketed or word.rstrip(".,;:!?"))
        for line in b.content.split("\n"):
            m = _FAKE_PROP_RE.match(line)
            if not m or m.group(1).lower() in _HIDDEN:
                continue
            if m.group(1).lower() not in _EDITABLE:
                names.add(m.group(1))
            for value in (m.group(2) or "").split(","):
                names.add(value.strip().lstrip("#").strip("[]").strip())
        return {canon_page_name(x) for x in names if x.strip()}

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
        out: dict[str, Any] = {"id": p.id, "name": canon_page_name(p.name), "originalName": p.name,
                               "journal?": p.journal_day is not None}
        if p.journal_day:
            out["journalDay"] = p.journal_day
        if p.file:
            out["file"] = {"id": 50_000 + p.id}
        if p.properties:  # getPage camelCases keys, properties' too
            out["properties"] = {re.sub(r"_(\w)", lambda m: m.group(1).upper(), k): v
                                 for k, v in p.properties.items()}
        return out

    @staticmethod
    def insert_properties(props: dict) -> str:
        """The first block Logseq's createPage writes for these properties
        (frontend.util.property/insert-properties: a list as `[[a]], [[b]]`)."""
        lines = []
        for k, v in props.items():
            if isinstance(v, (list, tuple)):
                v = ", ".join(f"[[{x}]]" for x in dict.fromkeys(v))
            lines.append(f"{k.lower()}:: {str(v).strip()}")
        return "\n".join(lines).rstrip()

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
        if method in ("logseq.Editor.appendBlockInPage", "logseq.Editor.updateBlock",
                      "logseq.Editor.createPage", "logseq.Editor.upsertBlockProperty",
                      "logseq.Editor.insertBlock", "logseq.Editor.removeBlock",
                      "logseq.Editor.moveBlock"):
            self.writes.append((method, args))
            return getattr(self, "_" + method.rsplit(".", 1)[1])(*args)
        raise AssertionError(f"unexpected call {method}")

    # -- writes ---------------------------------------------------------------

    def _appendBlockInPage(self, target: str, content: str, opts: Optional[dict] = None) -> Any:
        opts = opts or {}
        custom = opts.get("customUUID")
        if custom and self._by_uuid(custom):
            return {"error": f"Custom block UUID already exists ({custom})."}
        parent_block = self._by_uuid(target)
        if parent_block is None:
            page = self._page_by_name(target)
            if page is None:  # Logseq creates the page (with an empty first block)
                page = self.pages[self.page(target)]
                self.block(page.id, "")
        new_uuid = custom or str(uuidlib.uuid4())
        text = f"{content}\nid:: {new_uuid}" if custom else content
        if self.drop_writes:
            return {"uuid": new_uuid, "content": text}
        self._next += 1
        bid = self._next
        if parent_block is not None:
            b = Block(bid, new_uuid, text, parent_block.page, parent_block.id)
            parent_block.children.append(bid)
        else:
            b = Block(bid, new_uuid, text, page.id, page.id)
            self.top[page.id].append(bid)
        self.blocks[bid] = b
        return self._api_block(b, False)

    def _level(self, b: Block) -> list[int]:
        """The list `b` sits in: its parent's children, or its page's top blocks."""
        return self.top[b.page] if b.parent == b.page and b.parent not in self.blocks else \
            self.blocks[b.parent].children

    def _insertBlock(self, target: str, content: str, opts: Optional[dict] = None) -> Any:
        """As Logseq: `sibling` → next to the target (`before` it, else after it);
        otherwise its first child."""
        opts = opts or {}
        anchor = self._by_uuid(target)
        if anchor is None:
            return None
        custom = opts.get("customUUID")
        if custom and self._by_uuid(custom):
            return {"error": f"Custom block UUID already exists ({custom})."}
        new_uuid = custom or str(uuidlib.uuid4())
        text = f"{content}\nid:: {new_uuid}" if custom else content
        if self.drop_writes:
            return {"uuid": new_uuid, "content": text}
        self._next += 1
        bid = self._next
        if opts.get("sibling"):
            b = Block(bid, new_uuid, text, anchor.page, anchor.parent)
            level = self._level(anchor)
            at = level.index(anchor.id) + (0 if opts.get("before") else 1)
            level.insert(at, bid)
        else:
            b = Block(bid, new_uuid, text, anchor.page, anchor.id)
            anchor.children.insert(0, bid)
        self.blocks[bid] = b
        return self._api_block(b, False)

    def _removeBlock(self, uuid: str) -> Any:
        b = self._by_uuid(uuid)
        if b is None:
            return None  # Logseq says nothing
        if self.drop_writes:
            return None
        self._level(b).remove(b.id)

        def drop(x: Block) -> None:
            for c in x.children:
                drop(self.blocks[c])
            del self.blocks[x.id]

        drop(b)
        return None

    def _moveBlock(self, src: str, target: str, opts: Optional[dict] = None) -> Any:
        """As Logseq's moveBlock: `children` → the target's first child; `before` → right
        before it; else right after it, on its level."""
        opts = opts or {}
        b, t = self._by_uuid(src), self._by_uuid(target)
        if b is None or t is None:
            return None
        if self.drop_writes or self.misplace_moves:
            return None
        self._level(b).remove(b.id)
        if opts.get("children"):
            b.parent = t.id
            t.children.insert(0, b.id)
        else:
            b.parent = t.parent
            level = self._level(t)
            level.insert(level.index(t.id) + (0 if opts.get("before") else 1), b.id)
        return None

    def _updateBlock(self, uuid: str, content: str, opts: Optional[dict] = None) -> Any:
        b = self._by_uuid(uuid)
        if b is None:
            return {"error": f"block {uuid} does not exist"}
        old_id = re.search(r"^id:: .*$", b.content, re.M)
        if old_id and not re.search(r"^id:: ", content, re.M):
            content = f"{content}\n{old_id.group(0)}"
        old_log = re.search(r"^:LOGBOOK:\n(?:.*\n)*?:END:$", b.content, re.M)
        if old_log and ":LOGBOOK:" not in content:
            content = f"{content}\n{old_log.group(0)}"
        if not self.drop_writes:
            b.content = content
        return None

    def _upsertBlockProperty(self, uuid: str, key: str, value: Any) -> Any:
        b = self._by_uuid(uuid)
        if b is None:
            return {"error": f"block {uuid} does not exist"}
        line = re.compile(rf"^{re.escape(key)}:: .*$", re.M | re.I)
        if not self.drop_writes:
            b.content = line.sub(f"{key}:: {value}", b.content) if line.search(b.content) \
                else f"{b.content}\n{key}:: {value}"
        return None

    def _createPage(self, name: str, properties: Optional[dict] = None,
                    opts: Optional[dict] = None) -> Any:
        existing = self._page_by_name(name)
        if existing:
            return self._api_page(existing)
        day = None
        if (opts or {}).get("journal"):
            plain = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", name)
            day = int(datetime.datetime.strptime(plain, "%b %d, %Y").strftime("%Y%m%d"))
        if self.drop_writes:
            return None
        props = dict(properties or {})
        pid = self.page(name, journal_day=day, properties=props, file=not (props and self.file_lag))
        if props:
            self.block(pid, self.insert_properties(props), pre_block=True)
            if self.file_lag:
                self._file_due[pid] = self.file_lag
        return self._api_page(self.pages[pid])

    def block_by_uuid(self, uuid: str) -> Optional[Block]:
        return self._by_uuid(uuid)

    def children_of(self, uuid: str) -> list[str]:
        b = self._by_uuid(uuid)
        return [self.blocks[c].content for c in b.children] if b else []

    def page_contents(self, name: str) -> list[str]:
        p = self._page_by_name(name)
        return [self.blocks[i].content for i in self.top[p.id]] if p else []

    def _query(self, dq: str) -> list:
        m = re.search(r'\(clojure\.string/starts-with\? \?n "([^"]+)"\)\] \[\?p :block/file _\]', dq)
        if m and ":block/pre-block? true" in dq:  # agent pages' first, properties blocks
            return [[canon_page_name(self.pages[b.page].name), b.content] for b in self.blocks.values()
                    if b.pre_block and self.pages[b.page].file
                    and canon_page_name(self.pages[b.page].name).startswith(m.group(1))]
        m = re.search(r'\(clojure\.string/starts-with\? \?name "([^"]+)"\)\] \[\?p :block/file _\]', dq)
        if m and ":block/properties" in dq:  # the agents' registry, with page properties
            for pid in list(self._file_due):  # Logseq's file writes catch up
                self._file_due[pid] -= 1
                if self._file_due[pid] <= 0:
                    self.pages[pid].file = True
                    del self._file_due[pid]
            return [[canon_page_name(p.name), p.name, p.properties or "none"] for p in self.pages.values()
                    if p.file and canon_page_name(p.name).startswith(m.group(1))]
        m = re.search(r'\(clojure\.string/starts-with\? \?an "([^"]+)"\)\]', dq)
        if m and "[:find ?an ?d :where" in dq:  # older days with a timed line, per agent page
            before = int(re.search(r"\(< \?d (\d+)\)", dq).group(1))
            pairs: set[tuple[str, int]] = set()
            for b in self.blocks.values():
                day = self.pages[b.page].journal_day
                if not day or day >= before or not re.match(r"^\d{1,2}:\d{2}\s+#", b.content):
                    continue
                for n in self._refs(b):
                    if n.startswith(m.group(1)):
                        pairs.add((n, day))
            return [[n, d] for n, d in sorted(pairs)]
        if m and ":block/parent [:block/content" in dq:  # agents' lines on some days
            days = {int(d) for d in re.findall(r"\d{8}", dq.split("contains? #{", 1)[1].split("}", 1)[0])}
            rows = []
            for b in self.blocks.values():
                if self.pages[b.page].journal_day not in days:
                    continue
                if not any(n.startswith(m.group(1)) for n in self._refs(b)):
                    continue
                pulled = self._pulled(b)
                pulled.pop("marker", None)
                pulled["id"] = b.id  # :db/id — later blocks have higher ids
                parent = self.blocks.get(b.parent)
                if parent is not None:
                    pulled["parent"] = {"content": parent.content}
                    grand = self.blocks.get(parent.parent)
                    if grand is not None:
                        pulled["parent"]["parent"] = {"content": grand.content}
                else:
                    pulled["parent"] = {}  # a top-level block: its parent is the page
                rows.append([pulled])
            return rows
        m = re.search(r'^\[:find \?name :where \[\?p :block/name \?n\] \[\(clojure\.string/starts-with\? \?n "([^"]+)"\)\]', dq)
        if m:  # plan sections: the pages named `<prefix>…`
            return [[p.name] for p in self.pages.values() if canon_page_name(p.name).startswith(m.group(1))]
        if ":block/parent ?plan" in dq:  # plan sections: plans' direct children, with their text
            tag = re.search(r'\[\?wp :block/name "([^"]+)"\]', dq).group(1)
            rows = []
            for b in self.blocks.values():
                page = self.pages[b.page]
                if tag not in self._refs(b) or not page.journal_day:
                    continue
                for c in b.children:
                    child = self.blocks[c]
                    rows.append([child.uuid, child.content, page.journal_day, canon_page_name(page.name)])
            return rows
        m = re.search(r'^\[:find \?d :where \[\?t :block/name "([^"]+)"\]', dq)
        if m:  # days with a block tagged with the week plan tag
            return [[d] for d in sorted({self.pages[b.page].journal_day for b in self.blocks.values()
                                         if m.group(1) in self._refs(b) and self.pages[b.page].journal_day})]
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
        m = re.search(r'\[\(= \?s "([^"]+)"\)\]', dq)
        if m and ':block/name "card"' in dq:  # is this block a card?
            b = self._by_uuid(m.group(1))
            return [[b.id]] if b and "card" in self._refs(b) else []
        if ":file/path" in dq:  # files by path, with their content
            wanted = set(re.findall(r'"([^"]+)"', dq.split("contains?", 1)[1].split("?p", 1)[0]))
            return [[path, text] for path, text in self.files.items() if path in wanted]
        if ':block/name "card"' in dq:
            return [[self._pulled(b)] for b in self.blocks.values() if "card" in self._refs(b)]
        m = re.search(r"\(contains\? #\{([^}]*)\} \?m\)", dq)
        if m and ":block/marker" in dq:
            wanted = set(re.findall(r'"([^"]+)"', m.group(1)))
            return [[self._pulled(b, path_refs=True)] for b in self.blocks.values()
                    if parse_marker(b.content)[0] in wanted]
        m = re.search(r'\(re-pattern "((?:[^"\\]|\\.)*)"\)', dq)
        if m and ":find ?name ?day" in dq:  # page names
            pattern = edn_format.loads(f'"{m.group(1)}"')
            rx = re.compile(pattern.removeprefix("(?i)"), re.IGNORECASE if pattern.startswith("(?i)") else 0)
            return [[p.name, p.journal_day or 0] for p in self.pages.values()
                    if rx.search(canon_page_name(p.name))]
        if m:  # search
            pattern = m.group(1).encode().decode("unicode_escape")
            flags = re.IGNORECASE if pattern.startswith("(?i)") else 0
            rx = re.compile(pattern.removeprefix("(?i)"), flags)
            return [[self._pulled(b)] for b in self.blocks.values() if rx.search(b.content)]
        if ";fake-plan" in dq:  # the week_plan query: plan blocks and their descendants
            def descendants(b: Block):
                yield b
                for c in b.children:
                    yield from descendants(self.blocks[c])
            m = re.search(r";fake-plan ([^\s\]]+)", dq)
            tag = m.group(1) if m else "_week_plan"
            roots = [b for b in self.blocks.values() if tag in self._refs(b)]
            return [[self._pulled(d)] for r in roots for d in descendants(r)]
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
