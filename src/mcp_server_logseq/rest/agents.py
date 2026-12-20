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

import datetime
import re
import statistics
from typing import Any, Optional

from ..blacklist import canon_page_name
from ..config import WorklogCfg, _edn_dumps
from .. import queries as q
from ..worklog import first_line, select_agents
from .blocks import block_text, to_block
from .reads import BadRequest, NotFound, Reader, _rows

RHYTHM_DAYS = 14
RHYTHM_MIN_LINES = 5
RECENT_DAYS = 7
DAYS_DEFAULT = 7
DAYS_MAX = 31

# `17:50 #_agents/claude/bot text` or `17:50 #[[_agents/claude/a b]] text`.
_LINE_RE = re.compile(r"^(\d{1,2}):(\d{2})\s+#(?:\[\[([^\[\]]+)\]\]|([^\s\[\]#,]+))(?:\s+|$)")
_ANCHOR_RE = re.compile(r"^\(\(([0-9a-fA-F-]{36})\)\)$")
_TAG_LINE_RE = re.compile(r"^#(?:\[\[([^\[\]]+)\]\]|(\S+))$")
_TIMED = _edn_dumps(r"^\d{1,2}:\d{2}\s+#")
_LINE_PULL = (
    "[:block/uuid :block/content "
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
        """canonical id → `{id, status, projects}` for every visible registered agent."""
        dq = (
            "[:find ?name ?orig ?props :where [?p :block/name ?name] "
            f"[(clojure.string/starts-with? ?name {_edn_dumps(self.ns + '/')})] [?p :block/file _] "
            '[?p :block/original-name ?orig] [(get-else $ ?p :block/properties "none") ?props]]'
        )
        rows = [r for r in _rows(await self.reader.backend.call("logseq.DB.datascriptQuery", [dq]))
                if isinstance(r, list) and len(r) >= 3 and isinstance(r[0], str) and isinstance(r[1], str)]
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
            status = next(iter(_str_list(_prop(props, "status"))), None)
            out[key] = {"id": agent_id, "status": status, "projects": self._projects(props, bl)}
        return out

    def _projects(self, props: dict, bl) -> list[str]:
        """The worklog projects the agent page is tagged with (`_work/acme` → `acme`)."""
        out: list[str] = []
        excluded = {canon_page_name(e) for e in self.worklog.exclude}
        for tag in _str_list(_prop(props, "tags")):
            slug = self._project_of(tag)
            if slug and canon_page_name(slug) not in excluded and not bl.is_page_excluded(tag):
                out.append(slug)
        return list(dict.fromkeys(out))

    def _project_of(self, page: str) -> Optional[str]:
        """`_work/acme` → `acme` (a direct child of the worklog namespace), else None."""
        name = page.strip().strip("/")
        if not canon_page_name(name).startswith(self.work_ns + "/"):
            return None
        segs = [s for s in name[len(self.work_ns) + 1:].split("/") if s]
        return segs[0] if len(segs) == 1 else None

    # -- lines -------------------------------------------------------------------

    async def _last_days(self) -> dict[str, int]:
        """Agent page (canonical) → the newest journal day with a timed line that
        references it. Only a hint for which older day to read."""
        dq = (
            "[:find ?an (max ?d) :where [?a :block/name ?an] "
            f"[(clojure.string/starts-with? ?an {_edn_dumps(self.ns + '/')})] [?b :block/refs ?a] "
            f"[?b :block/content ?c] [(re-pattern {_TIMED}) ?re] [(re-find ?re ?c)] "
            "[?b :block/page ?p] [?p :block/journal-day ?d]]"
        )
        rows = _rows(await self.reader.backend.call("logseq.DB.datascriptQuery", [dq]))
        return {canon_page_name(r[0]): r[1] for r in rows
                if isinstance(r, list) and len(r) >= 2 and isinstance(r[0], str) and isinstance(r[1], int)}

    async def _lines(self, days: set[int], agents: dict[str, dict]) -> dict[str, list[dict]]:
        """canonical agent id → its visible lines on these journal days, newest first."""
        if not days:
            return {}
        dset = "#{" + " ".join(str(d) for d in sorted(days)) + "}"
        dq = (
            f"[:find (pull ?b {_LINE_PULL}) :where [?a :block/name ?an] "
            f"[(clojure.string/starts-with? ?an {_edn_dumps(self.ns + '/')})] [?b :block/refs ?a] "
            f"[?b :block/page ?p] [?p :block/journal-day ?d] [(contains? {dset} ?d)]]"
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
            lines.sort(key=lambda n: (n["date"], n["time"], n["uuid"]), reverse=True)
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
        start = min(days)
        # An agent quiet for longer than the window: read its newest day too, for `last_note`.
        last = await self._last_days()
        for key in agents:
            d = last.get(canon_page_name(f"{self.ns}/{key}"))
            if d is not None and d < start:
                days.add(d)
        return agents, await self._lines(days, agents), today

    def _summary(self, agent: dict, lines: list[dict], today: datetime.date) -> dict:
        rhythm_from = (today - datetime.timedelta(days=RHYTHM_DAYS - 1)).isoformat()
        recent_from = (today - datetime.timedelta(days=RECENT_DAYS - 1)).isoformat()
        latest = lines[0] if lines else None
        projects = list(agent["projects"])
        known = {canon_page_name(p) for p in projects}
        for line in lines:  # where the agent actually logged, newest first
            if line["work"] and canon_page_name(line["work"]) not in known:
                known.add(canon_page_name(line["work"]))
                projects.append(line["work"])
        return {
            "id": agent["id"],
            "status": agent["status"],
            "projects": projects,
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
        return round(statistics.median(gaps))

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


__all__ = ["Agents"]
