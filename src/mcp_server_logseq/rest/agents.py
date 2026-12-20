"""App API agents overview (contract §6 "Agents"): who works, and what they wrote.

Read-only. The registry is the one `list_agents` reads: pages exactly
`<runtime>/<name>` below `[worklog].agent_namespace` that have a file. An
agent's lines are the journal blocks it signed the way `add_journal_note`
writes them — `HH:MM #_agents/<runtime>/<name> text`, under the project group
`#_work/<project>` and, for a task, a `((task))` anchor:

    #_worklog
      #_work/acme
        ((task uuid))
          17:50 #_agents/claude/bot did the thing

A line signed by hand in the same shape counts the same. Hidden pages and
blocks (blacklist) never appear: a hidden registry page is no agent (404),
a hidden line is no line, a hidden task leaves `task` null.

Rhythm is computed, never configured: the median gap between an agent's
consecutive lines over the last 14 days (fewer than 5 lines → null).
"""

from __future__ import annotations

import asyncio
import datetime
import re
import statistics
from dataclasses import dataclass, field
from typing import Any, Optional

from ..blacklist import canon_page_name
from ..config import WorklogCfg, _edn_dumps
from .. import queries as q
from ..worklog import first_line, select_agents
from ..writelock import write_lock
from .backend import BackendError
from .blocks import block_text, to_block
from .edits import referenced_pages
from .reads import BadRequest, NotFound, Reader, _rows

RHYTHM_DAYS = 14
RHYTHM_MIN_LINES = 5
RECENT_DAYS = 7
DAYS_DEFAULT = 7
DAYS_MAX = 31
# An agent with no line in the window: older days with a timed line that mentions it are
# read newest first, this many per round, at most this many rounds (a mention or a hidden
# line on a day is no line, so the newest such day may not hold its last word).
WALK_STEP = 3
WALK_ROUNDS = 4

# `17:50 #_agents/claude/bot text` or `17:50 #[[_agents/claude/a b]] text`.
_LINE_RE = re.compile(r"^(\d{1,2}):(\d{2})\s+#(?:\[\[([^\[\]]+)\]\]|([^\s\[\]#,]+))(?:\s+|$)")
_ANCHOR_RE = re.compile(r"^\(\(([0-9a-fA-F-]{36})\)\)$")
# A project group line: `#_work/acme`, `#[[_work/acme]]`, or `#_work/my proj` as the worklog
# writes a slug with a space (no brackets).
_TAG_LINE_RE = re.compile(r"^#(?:\[\[([^\[\]]+)\]\]|([^\s\[\]#][^\[\]#]*?))\s*$")
_TIMED = _edn_dumps(r"^\d{1,2}:\d{2}\s+#")
_LINE_PULL = (
    "[:db/id :block/uuid :block/content "
    "{:block/page [:block/name :block/journal-day :block/original-name]} "
    "{:block/parent [:block/content {:block/parent [:block/content]}]}]"
)


def _day_int(day: datetime.date) -> int:
    return int(day.strftime("%Y%m%d"))


def _str_list(value: Any) -> list[str]:
    """A property value as strings: Logseq gives a page-ref property as a list
    (or a set), a plain one as a string."""
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    if isinstance(value, (list, tuple, set)):
        return [v.strip() for v in value if isinstance(v, str) and v.strip()]
    return []


_REF_WRAP_RE = re.compile(r"^\[\[(.+)\]\]$")


def _page_names(value: Any) -> list[str]:
    """Page names in a property value: a list or set of names (as Logseq keeps a parsed
    `tags::`, or as the app's createPage passed them) or text like `#a, [[b c]]`. Once each."""
    out: dict[str, str] = {}
    for v in _str_list(value):
        v = v.lstrip("#").strip()
        m = _REF_WRAP_RE.match(v)
        if m:
            v = m.group(1).strip()
        if v:
            out.setdefault(canon_page_name(v), v)
    return list(out.values())


def _text_value(value: Any) -> str:
    """A property value as one line of text (a list joined with `, `)."""
    if isinstance(value, str):
        return value.strip()
    return ", ".join(_str_list(value))


_PROP_LINE_RE = re.compile(r"^\s*([A-Za-z][\w-]*)::[ \t]*(.*?)\s*$")


def _raw_props(content: str) -> dict[str, str]:
    """`key:: value` lines of a properties block, as written (keys lowercased, `_` → `-`).
    Logseq's parsed value of `sources:: see [[X]]` is just `#{"X"}`; the line keeps the text."""
    out: dict[str, str] = {}
    for line in (content or "").splitlines():
        m = _PROP_LINE_RE.match(line)
        if m:
            out.setdefault(m.group(1).lower().replace("_", "-"), m.group(2))
    return out


def _prop(props: dict, key: str) -> Any:
    """A page property by name, whatever shape the keys come in (`status`, `:status`)."""
    for k, v in props.items():
        if isinstance(k, str) and k.lstrip(":").lower() == key:
            return v
    return None


class Agents:
    def __init__(self, reader: Reader) -> None:
        self.reader = reader
        self.config = reader.config
        self.worklog = self.config.worklog or WorklogCfg()
        self.ns = canon_page_name(self.worklog.agent_namespace)
        self.work_ns = canon_page_name(self.worklog.namespace)

    # -- the registry ----------------------------------------------------------

    async def registry(self) -> dict[str, dict]:
        """canonical id → `{id, status, projects, tags, sources}` for every visible registered agent."""
        dq = (
            "[:find ?name ?orig ?props :where [?p :block/name ?name] "
            f"[(clojure.string/starts-with? ?name {_edn_dumps(self.ns + '/')})] [?p :block/file _] "
            '[?p :block/original-name ?orig] [(get-else $ ?p :block/properties "none") ?props]]'
        )
        rows = [r for r in _rows(await self.reader.backend.call("logseq.DB.datascriptQuery", [dq]))
                if isinstance(r, list) and len(r) >= 3 and isinstance(r[0], str) and isinstance(r[1], str)]
        raw = await self._pre_blocks()
        allowed = {canon_page_name(a) for a in select_agents(
            [[r[0], r[1]] for r in rows], self.worklog.agent_namespace, self.worklog.agent_exclude)}
        bl = await self.reader.blacklist()
        out: dict[str, dict] = {}
        for name, orig, props in rows:
            agent_id = "/".join(orig.split("/")[-2:])
            key = canon_page_name(agent_id)
            if key not in allowed or key in out or bl.is_page_excluded(orig):
                continue
            props = props if isinstance(props, dict) else {}
            lines = raw.get(name, {})
            # status and sources as written in the page's first block; the parsed page property
            # if there is no such line (a page whose properties aren't in a first block).
            status_v = lines["status"] if "status" in lines else _prop(props, "status")
            status = _text_value(status_v) if isinstance(status_v, str) else next(iter(_str_list(status_v)), None)
            status = status or None
            if status and (bl.is_page_excluded(status) or bl.leaks(status)
                           or any(bl.is_page_excluded(n) for n in referenced_pages(status))):
                status = None  # `status:: [[hidden page]]` must not name it
            tags = [t for t in _page_names(_prop(props, "tags")) if not bl.is_page_excluded(t)]
            sources_v = lines["sources"] if "sources" in lines else _prop(props, "sources")
            out[key] = {"id": agent_id, "status": status, "projects": self._projects(tags),
                        "tags": tags, "sources": self._sources(sources_v, bl)}
        return out

    async def _pre_blocks(self) -> dict[str, dict[str, str]]:
        """Agent page (canonical name) → the `key:: value` lines of its first, properties block."""
        dq = (
            "[:find ?n ?c :where [?p :block/name ?n] "
            f"[(clojure.string/starts-with? ?n {_edn_dumps(self.ns + '/')})] [?p :block/file _] "
            "[?b :block/page ?p] [?b :block/pre-block? true] [?b :block/content ?c]]"
        )
        out: dict[str, dict[str, str]] = {}
        for r in _rows(await self.reader.backend.call("logseq.DB.datascriptQuery", [dq])):
            if isinstance(r, list) and len(r) >= 2 and isinstance(r[0], str) and isinstance(r[1], str):
                out.setdefault(r[0], _raw_props(r[1]))
        return out

    def _projects(self, tags: list[str]) -> list[str]:
        """The worklog projects among the agent page's (visible) tags (`_work/acme` → `acme`)."""
        out: list[str] = []
        excluded = {canon_page_name(e) for e in self.worklog.exclude}
        for tag in tags:
            slug = self._project_of(tag)
            if slug and canon_page_name(slug) not in excluded:
                out.append(slug)
        return list(dict.fromkeys(out))

    @staticmethod
    def _sources(value: Any, bl) -> Optional[str]:
        """`sources::` as text; None when empty or when it would name a hidden page."""
        text = _text_value(value)
        if not text:
            return None
        names = set(referenced_pages(text)) | set(_page_names(value) if not isinstance(value, str) else [])
        if any(bl.is_page_excluded(n) for n in names) or bl.leaks(text):
            return None
        return text

    def _project_of(self, page: str) -> Optional[str]:
        """`_work/acme` → `acme` (a direct child of the worklog namespace), else None."""
        name = page.strip().strip("/")
        if not canon_page_name(name).startswith(self.work_ns + "/"):
            return None
        segs = [s for s in name[len(self.work_ns) + 1:].split("/") if s]
        return segs[0] if len(segs) == 1 else None

    # -- lines -------------------------------------------------------------------

    async def _older_days(self, before: int) -> dict[str, list[int]]:
        """Agent page (canonical) → the journal days before `before` with a timed line that
        references it, newest first. Candidates only: such a line may be a mention or hidden."""
        dq = (
            "[:find ?an ?d :where [?a :block/name ?an] "
            f"[(clojure.string/starts-with? ?an {_edn_dumps(self.ns + '/')})] [?b :block/refs ?a] "
            f"[?b :block/page ?p] [?p :block/journal-day ?d] [(< ?d {before})] "
            f"[?b :block/content ?c] [(re-pattern {_TIMED}) ?re] [(re-find ?re ?c)]]"
        )
        rows = _rows(await self.reader.backend.call("logseq.DB.datascriptQuery", [dq]))
        out: dict[str, set[int]] = {}
        for r in rows:
            if isinstance(r, list) and len(r) >= 2 and isinstance(r[0], str) and isinstance(r[1], int):
                out.setdefault(canon_page_name(r[0]), set()).add(r[1])
        return {k: sorted(v, reverse=True) for k, v in out.items()}

    async def _lines(self, days: set[int], agents: dict[str, dict]) -> dict[str, list[dict]]:
        """canonical agent id → its visible lines on these journal days, newest first."""
        if not days:
            return {}
        dset = "#{" + " ".join(str(d) for d in sorted(days)) + "}"
        # The days first: a handful of journal pages, then their blocks, then the agent refs —
        # not every block that ever referenced an agent.
        dq = (
            f"[:find (pull ?b {_LINE_PULL}) :where [?p :block/journal-day ?d] [(contains? {dset} ?d)] "
            "[?b :block/page ?p] [?b :block/refs ?a] [?a :block/name ?an] "
            f"[(clojure.string/starts-with? ?an {_edn_dumps(self.ns + '/')})]]"
        )
        raws = q.flatten_pull_rows(_rows(await self.reader.backend.call("logseq.DB.datascriptQuery", [dq])))
        out: dict[str, list[dict]] = {}
        seen: set[str] = set()
        for raw, norm in await self.reader._visible(raws):
            line = self._line(raw, norm)
            if line is None or line["uuid"] in seen:
                continue
            key = canon_page_name(line.pop("agent"))
            if key in agents:
                seen.add(line["uuid"])
                out.setdefault(key, []).append(line)
        for lines in out.values():
            # Same minute: the later block (higher entity id) is the later line.
            lines.sort(key=lambda n: (n["date"], n["time"], n["order"], n["uuid"]), reverse=True)
        return out

    def _line(self, raw: dict, norm: dict) -> Optional[dict]:
        """A worklog line, or None if this block is not one (a mention, not a signature)."""
        date = norm.get("journal_day_iso")
        content = raw.get("content") or ""
        m = _LINE_RE.match(first_line(content))
        if not date or not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            return None
        signer = canon_page_name(m.group(3) or m.group(4) or "")
        if not signer.startswith(self.ns + "/"):
            return None
        text = block_text(content)
        mt = _LINE_RE.match(text)
        parent = raw.get("parent") if isinstance(raw.get("parent"), dict) else {}
        above = first_line(parent.get("content") or "")
        anchor = _ANCHOR_RE.match(above)
        group = parent.get("parent") if anchor and isinstance(parent.get("parent"), dict) else parent
        return {
            "agent": signer[len(self.ns) + 1:],
            "uuid": raw.get("uuid"),
            "order": raw.get("id") if isinstance(raw.get("id"), int) else 0,
            "date": date,
            "time": f"{int(m.group(1)):02d}:{m.group(2)}",
            "work": self._group_project(first_line(group.get("content") or "")),
            "task": anchor.group(1).lower() if anchor else None,
            "text": text[mt.end():].strip() if mt else text,
            "block": to_block(norm, children=False),
        }

    def _group_project(self, line: str) -> Optional[str]:
        m = _TAG_LINE_RE.match(line)
        return self._project_of(m.group(1) or m.group(2)) if m else None

    # -- answers -------------------------------------------------------------------

    def _today(self) -> datetime.date:
        return self.reader._now().astimezone().date()

    async def _read(self, window: int, only: Optional[str] = None) -> tuple[dict, dict, datetime.date]:
        agents = await self.registry()
        if only is not None:
            if only not in agents:
                raise NotFound()
            agents = {only: agents[only]}
        today = self._today()
        days = {_day_int(today - datetime.timedelta(days=i)) for i in range(window)}
        lines = await self._lines(days, agents)
        # An agent quiet for longer than the window still shows its last word: walk back
        # over older days that mention it until one holds a visible line it signed.
        quiet = [key for key in agents if not lines.get(key)]
        if quiet:
            older = await self._older_days(min(days))
            todo = {key: older.get(canon_page_name(f"{self.ns}/{key}"), []) for key in quiet}
            for _ in range(WALK_ROUNDS):
                todo = {key: ds for key, ds in todo.items() if ds and not lines.get(key)}
                if not todo:
                    break
                batch = {d for ds in todo.values() for d in ds[:WALK_STEP]}
                todo = {key: ds[WALK_STEP:] for key, ds in todo.items()}
                found = await self._lines(batch, {key: agents[key] for key in todo})
                for key, found_lines in found.items():
                    lines.setdefault(key, []).extend(found_lines)
        return agents, lines, today

    def _summary(self, agent: dict, lines: list[dict], today: datetime.date) -> dict:
        rhythm_from = (today - datetime.timedelta(days=RHYTHM_DAYS - 1)).isoformat()
        recent_from = (today - datetime.timedelta(days=RECENT_DAYS - 1)).isoformat()
        latest = lines[0] if lines else None
        projects = list(agent["projects"])
        known = {canon_page_name(p) for p in projects} | {canon_page_name(e) for e in self.worklog.exclude}
        for line in lines:  # where the agent actually logged, newest first (not excluded projects)
            if line["work"] and canon_page_name(line["work"]) not in known:
                known.add(canon_page_name(line["work"]))
                projects.append(line["work"])
        return {
            "id": agent["id"],
            "status": agent["status"],
            "projects": projects,
            "tags": agent["tags"],
            "sources": agent["sources"],
            "last_note": None if latest is None else {
                k: latest[k] for k in ("uuid", "date", "time", "work", "text")},
            "rhythm_minutes": self._rhythm([n for n in lines if n["date"] >= rhythm_from]),
            "notes_7d": sum(1 for n in lines if n["date"] >= recent_from),
        }

    @staticmethod
    def _rhythm(lines: list[dict]) -> Optional[int]:
        if len(lines) < RHYTHM_MIN_LINES:
            return None
        stamps = sorted(datetime.datetime.fromisoformat(f"{n['date']}T{n['time']}") for n in lines)
        gaps = [(b - a).total_seconds() / 60 for a, b in zip(stamps, stamps[1:])]
        return max(1, round(statistics.median(gaps)))  # a burst in one minute is "every minute", not unknown

    async def overview(self) -> dict:
        """`{agents, resolved}`: every agent, the latest writer first, the silent ones last."""
        agents, lines, today = await self._read(RHYTHM_DAYS)
        out = [self._summary(a, lines.get(key, []), today) for key, a in agents.items()]
        out.sort(key=lambda a: a["id"].lower())
        out.sort(key=lambda a: (a["last_note"] is not None,
                                (a["last_note"] or {}).get("date", ""),
                                (a["last_note"] or {}).get("time", "")), reverse=True)
        latest = [lines[key][0]["block"] for key in agents if lines.get(key)]
        return {"agents": out, "resolved": await self.reader.resolved(latest)}

    async def agent(self, runtime: str, name: str, days: Optional[str]) -> dict:
        """`{agent, notes, resolved}`: one agent and its lines of the last `days` days."""
        n = self._days(days)
        key = canon_page_name(f"{runtime}/{name}")
        agents, lines, today = await self._read(max(n, RHYTHM_DAYS), only=key)
        mine = lines.get(key, [])
        since = (today - datetime.timedelta(days=n - 1)).isoformat()
        notes = [line for line in mine if line["date"] >= since]
        tasks = await self._tasks([line["task"] for line in notes if line["task"]])
        return {
            "agent": self._summary(agents[key], mine, today),
            "notes": [{"uuid": line["uuid"], "date": line["date"], "time": line["time"],
                       "work": line["work"], "task": tasks.get(line["task"]) if line["task"] else None,
                       "text": line["text"]} for line in notes],
            "resolved": await self.reader.resolved([line["block"] for line in notes]),
        }

    async def one(self, key: str) -> dict:
        """One registered agent's summary (`key` canonical `<runtime>/<name>`); NotFound if
        the registry does not hold it (yet)."""
        agents, lines, today = await self._read(RHYTHM_DAYS, only=key)
        return self._summary(agents[key], lines.get(key, []), today)

    async def _tasks(self, uuids: list[str]) -> dict[str, dict]:
        """uuid → `{uuid, text}` for the visible blocks among these (one query)."""
        if not uuids:
            return {}
        found = await self.reader._pull_by_uuids(uuids)
        return {
            str(raw.get("uuid")).lower(): {"uuid": raw.get("uuid"), "text": block_text(raw.get("content") or "")}
            for raw, _ in await self.reader._visible(list(found.values()))
        }

    @staticmethod
    def _days(value: Optional[str]) -> int:
        if value in (None, ""):
            return DAYS_DEFAULT
        try:
            n = int(value)
        except ValueError:
            raise BadRequest("days must be a number") from None
        if not 1 <= n <= DAYS_MAX:
            raise BadRequest(f"days must be 1–{DAYS_MAX}")
        return n


# -- creating an agent (POST /agents, 0.22) -------------------------------------------

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
STATUS_RE = re.compile(r"^[\w-]*$")
TAGS_MAX = 30
STATUS_MAX = 40
SOURCES_MAX = 500
TAG_MAX = 200
# After the createPage settle, the registry is asked this many more times, this far apart:
# Logseq writes a new page's file in batches about a second apart, and the registry only
# holds pages with a file.
REGISTER_POLLS = 5
REGISTER_WAIT = 1.0


class AgentExists(Exception):
    """409: the page is taken by another agent (`agent_exists`), or the name is only
    referenced somewhere — a page entity with no file, which `createPage` leaves untouched
    (`page_referenced`). `agent` is that agent's summary, or None."""

    def __init__(self, agent: Optional[dict], message: str, code: str = "agent_exists") -> None:
        super().__init__(message)
        self.agent = agent
        self.message = message
        self.code = code


@dataclass
class NewAgent:
    runtime: str
    name: str
    tags: list[str] = field(default_factory=list)
    status: str = "active"
    sources: str = ""

    @property
    def key(self) -> str:
        return f"{self.runtime}/{self.name}"


def parse_new_agent(data: dict) -> NewAgent:
    """The body of POST /agents, checked for shape (pages are checked by the writer)."""
    unknown = sorted(set(data) - {"runtime", "name", "tags", "status", "sources"})
    if unknown:
        raise BadRequest(f"unknown field(s): {', '.join(unknown)}")
    for f in ("runtime", "name"):
        v = data.get(f)
        if not isinstance(v, str) or not SLUG_RE.match(v):
            raise BadRequest(f"{f} must be 1–64 of a-z, 0-9, '.', '_', '-' (starting with a letter or digit)",
                             code="bad_name")
    tags = data.get("tags", [])
    if not isinstance(tags, list) or len(tags) > TAGS_MAX:
        raise BadRequest(f"tags must be a list of at most {TAGS_MAX} page names")
    clean: dict[str, str] = {}
    for t in tags:
        if not isinstance(t, str) or not t.strip() or len(t) > TAG_MAX or any(c in t for c in "[],\n\r"):
            raise BadRequest("each tag must be a page name without [ ] , or line breaks")
        t = t.strip()
        clean.setdefault(canon_page_name(t), t)
    status = data.get("status", "active")
    if status is None:
        status = "active"
    if not isinstance(status, str) or len(status) > STATUS_MAX or not STATUS_RE.match(status.strip()):
        raise BadRequest(f"status must be one word (letters, digits, _ or -), at most {STATUS_MAX} characters")
    sources = data.get("sources", "") or ""
    if not isinstance(sources, str) or len(sources) > SOURCES_MAX or "\n" in sources or "\r" in sources:
        raise BadRequest(f"sources must be one line of at most {SOURCES_MAX} characters")
    return NewAgent(data["runtime"], data["name"], list(clean.values()), status.strip(), sources.strip())


class AgentWriter:
    """Creates an agent's registry page the way the owner's own agent pages look:

        page_type:: #_Object
        tags:: [[_work/acme]], [[Acme/api]]
        sources::
        status:: active

    through `createPage` with properties, which puts them on the page itself (no
    re-index needed for the registry to read them) and writes them as its first block.
    Idempotent by name: a resend of the same request answers 200."""

    def __init__(self, writer) -> None:
        self.w = writer
        self.backend = writer.backend
        self.config = writer.config
        self.worklog = self.config.worklog or WorklogCfg()

    async def create(self, new: NewAgent) -> tuple[int, dict]:
        ns = self.worklog.agent_namespace.strip().strip("/")
        page = f"{ns}/{new.runtime}/{new.name}"
        if not select_agents([[canon_page_name(page), page]], self.worklog.agent_namespace,
                             self.worklog.agent_exclude):
            raise BadRequest(f"{new.key} is excluded from the agents' registry", code="bad_name")
        key = canon_page_name(new.key)
        async with write_lock():
            reader = self.w._reader()
            bl = await reader.blacklist()
            if bl.is_page_excluded(page):
                raise NotFound()
            if bl.leaks(new.sources) or bl.leaks(new.status):
                raise NotFound()  # it would be written, then read back as hidden
            if new.sources:
                await self.w._refuse_hidden_refs(reader, new.sources)
            tags = await self._check_tags(new.tags, bl)
            existing = await self.backend.call("logseq.Editor.getPage", [canon_page_name(page)])
            if isinstance(existing, dict):
                return await self._existing(existing, key, tags, new)
            props = {"page_type": "#_Object", "tags": tags, "sources": new.sources, "status": new.status}
            await self.backend.call("logseq.Editor.createPage",
                                    [page, props, {"redirect": False, "createFirstBlock": False}])
        # Waiting for Logseq to write the page's file needs no lock: other writes go on meanwhile.
        agent = await self._registered(key)
        if agent is None:
            raise BackendError(502, "backend_error", "Logseq has not registered the agent page yet; retry it")
        if not self._matches(agent, tags, new):
            raise BackendError(502, "backend_error", "Logseq saved the agent page otherwise; re-read it")
        return 201, {"agent": agent}

    async def _check_tags(self, tags: list[str], bl) -> list[str]:
        """Each tag an existing visible page: its name as Logseq keeps it."""
        out: list[str] = []
        for t in tags:
            if bl.is_page_excluded(t):
                raise NotFound()
            entity = await self.backend.call("logseq.Editor.getPage", [canon_page_name(t)])
            if not isinstance(entity, dict):
                raise BadRequest(f"no page named {t!r}", code="unknown_page")
            name = entity.get("originalName") or entity.get("original-name") or t
            if bl.is_page_excluded(name):
                raise NotFound()
            out.append(name)
        return out

    async def _existing(self, entity: dict, key: str, tags: list[str], new: NewAgent) -> tuple[int, dict]:
        """The page is there already: a resend of this request (200), or taken (409)."""
        agent = await self._summary(key)
        if agent is not None:  # a registered agent: the same one (a resend), or another
            if self._matches(agent, tags, new):
                return 200, {"agent": agent}
            raise AgentExists(agent, f"there is an agent {new.key} already")
        props = entity.get("properties") if isinstance(entity.get("properties"), dict) else {}
        if _prop(props, "page-type") is None and _prop(props, "page_type") is None:
            # Only referenced (a link, a signed line) — or a page that is no agent page:
            # createPage would leave it as it is.
            raise AgentExists(None, f"a page {new.key} is already referenced in the graph",
                              code="page_referenced")
        same = (
            {canon_page_name(t) for t in _page_names(_prop(props, "tags"))} == {canon_page_name(t) for t in tags}
            and (_text_value(_prop(props, "status")) or "") == new.status
            and _text_value(_prop(props, "sources")) == new.sources
        )
        if not same:
            raise AgentExists(None, f"there is a page for {new.key} already")
        # Ours, from a request just before: its file isn't written yet. The app tries again.
        raise BackendError(502, "backend_error", "Logseq has not registered the agent page yet; retry it")

    async def _summary(self, key: str) -> Optional[dict]:
        try:
            return await Agents(self.w._reader()).one(key)
        except NotFound:
            return None

    async def _registered(self, key: str) -> Optional[dict]:
        """The new agent's summary once the registry holds it, or None after the polls."""
        for attempt in range(REGISTER_POLLS + 1):
            if self.w.settle:
                await asyncio.sleep(self.w.settle if attempt == 0 else REGISTER_WAIT)
            agent = await self._summary(key)
            if agent is not None:
                return agent
        return None

    @staticmethod
    def _matches(agent: dict, tags: list[str], new: NewAgent) -> bool:
        return ({canon_page_name(t) for t in agent["tags"]} == {canon_page_name(t) for t in tags}
                and (agent["status"] or "") == new.status
                and (agent["sources"] or "") == new.sources)


__all__ = ["Agents", "AgentWriter", "AgentExists", "NewAgent", "parse_new_agent"]
