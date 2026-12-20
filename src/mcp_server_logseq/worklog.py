"""Worklog channel: append a timestamped work note to today's journal.

This is the only write channel that lands OUTSIDE the agent namespace, so the
path confinement of `writes.resolve_agent_path` does not protect it. Its safety
rests instead on a deliberately narrow contract:

  * **append-only** — an existing block is never edited or removed (the task an
    anchor references may get a persisted `id::` line, as Logseq's editor adds);
  * **today's journal only** — the page is resolved from `:block/journal-day`
    and can never be named by the caller;
  * **one root** — every block it creates lives under a single dedicated root
    block, so human-authored journal structure is never touched;
  * **closed inputs** — the project must come from a server-built enum, the task
    must be an existing task block, and the caller supplies only free text;
  * **the server stamps the time** — callers cannot pass one, which also keeps a
    resumed agent from writing a remembered (stale) clock value.

The structure maintained in today's journal — reuse-or-create at every level, so
consecutive notes nest under the headers they share instead of piling up duplicates:

    #_worklog                                      <- root_block
      #_work/dynamo                                <- project group
        ((6a9eb940-...))                           <- task anchor (with `task`)
          17:50 #_agents/claude/x told how...      <- the note, signed inline

A header is reused only while it is still the LAST block at its level: the root
among the journal's top-level blocks, a project group inside the root, a task
anchor inside its group. A journal is chronological; a header reused wherever it
stands keeps collecting later notes and renders them above lines that preceded
them. Once anything else lands after a header, the next note opens a fresh one —
so a day reads in the order things happened, at the price of repeated headers
when work interleaves.

Gated by [worklog].enabled, off by default.
"""

from __future__ import annotations

import datetime
import re
from importlib import resources
from typing import Any, Optional

from .blacklist import canon_page_name
from .client import LogseqClient
from .config import AppConfig, WorklogCfg, _edn_dumps
from .journal import today_journal_page
from .normalize import parse_marker
from .refs import ensure_ids


class WorklogError(Exception):
    pass


_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_WHITESPACE_RE = re.compile(r"\s+")


def _enabled_cfg(config: AppConfig) -> WorklogCfg:
    wl = config.worklog
    if not (wl and wl.enabled):
        raise WorklogError("the worklog channel is disabled (set [worklog].enabled=true)")
    return wl


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def first_line(content: str) -> str:
    """A block's first line, stripped — what structural blocks are matched on.

    Logseq appends `id::` (and a `:LOGBOOK:` drawer) on later lines once a block
    is referenced or clocked, so matching whole content would fail to find the
    same group on the next call.
    """
    return (content or "").split("\n", 1)[0].strip()


def tag_ref(page: str) -> str:
    """A page as a Logseq tag: `#a/b/c`, or `#[[a/b c]]` when it contains a space."""
    p = page.strip().strip("/")
    return f"#[[{p}]]" if any(c.isspace() for c in p) else f"#{p}"


def project_tag(namespace: str, project: str) -> str:
    """Render a project group's tag: ('_work', 'dynamo') -> '#_work/dynamo'."""
    return f"#{namespace.strip('/')}/{project.strip('/')}"


def select_projects(rows: list[Any], namespace: str, exclude: list[str]) -> list[str]:
    """Pure: `[name, original-name]` rows -> the closed set of project slugs.

    Only DIRECT children of the namespace qualify (`_work/dynamo` yes,
    `_work/dynamo/sync` no), minus the configured exclusions — a depth filter
    alone would also admit archive roots and retired projects.
    """
    pre = canon_page_name(namespace)
    denied = {canon_page_name(e) for e in exclude if (e or "").strip()}
    out: list[str] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        name, orig = row[0], row[1]
        if not isinstance(name, str) or not isinstance(orig, str):
            continue
        remainder = name[len(pre) + 1:] if pre else name
        segs = [s for s in remainder.split("/") if s]
        if len(segs) != 1:
            continue  # the namespace page itself, or a deeper descendant
        if segs[0] in denied:
            continue
        out.append(orig.split("/")[-1])
    return sorted(set(out), key=str.lower)


def select_agents(rows: list[Any], namespace: str, exclude: list[str]) -> list[str]:
    """Pure: `[name, original-name]` rows -> the closed set of `<runtime>/<name>`.

    An agent is a page exactly two levels below the namespace. Any runtime counts
    (`claude`, `codex`, a future one) so a new runtime needs no config. The registry
    is meant to hold nothing but agents, so `exclude` is rarely needed — it is for
    retiring a whole runtime without deleting its pages.
    """
    pre = canon_page_name(namespace)
    denied = {canon_page_name(e) for e in exclude if (e or "").strip()}
    out: list[str] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        name, orig = row[0], row[1]
        if not isinstance(name, str) or not isinstance(orig, str):
            continue
        if pre and not name.startswith(pre + "/"):
            continue
        remainder = name[len(pre) + 1:] if pre else name
        segs = [s for s in remainder.split("/") if s]
        if len(segs) != 2 or segs[0] in denied:
            continue
        out.append("/".join(orig.split("/")[-2:]))
    return sorted(set(out), key=str.lower)


def resolve_agent(agents: list[str], wanted: str, namespace: str) -> str:
    """Match a caller's `agent` against the list, forgivingly but never guessing.

    Accepted: `claude/work-scout`, the full page name `_agents/claude/work-scout`,
    or the bare `work-scout` when exactly one runtime has it. A bare name that two
    runtimes share is refused rather than resolved by preference.
    """
    w = canon_page_name(wanted or "")
    pre = canon_page_name(namespace)
    if pre and w.startswith(pre + "/"):
        w = w[len(pre) + 1:]
    for a in agents:
        if canon_page_name(a) == w:
            return a
    bare = [a for a in agents if canon_page_name(a.split("/", 1)[-1]) == w]
    if len(bare) == 1:
        return bare[0]
    if bare:
        raise WorklogError(
            f"agent {wanted!r} is ambiguous ({', '.join(bare)}) — pass it as <runtime>/<name>"
        )
    raise WorklogError(f"unknown agent {wanted!r}; pick one of: {', '.join(agents) or '(none)'}")


def open_last(nodes: list[Any], line: str) -> Optional[dict]:
    """The header to reuse for `line`: the LAST of `nodes`, and only if it matches.

    A journal is chronological, but a header reused wherever it stands keeps
    swallowing every note written after it. A root created at 10:17 renders a
    17:51 entry above the 15:23 line that actually preceded it; with two agents on
    two projects, a 15:49 note joins its project's earlier group, above the other
    project's 15:40 line. Reusing a header only while nothing has landed after it
    keeps a run of consecutive notes grouped and opens a fresh header as soon as
    anything else comes in between (an audit line, another project, another task).
    The same rule at every level: the root, the project group, the task anchor.
    """
    for node in reversed(nodes or []):
        if not isinstance(node, dict):
            continue
        return node if first_line(node.get("content") or "") == line else None
    return None


def clean_text(text: str) -> str:
    """Collapse whitespace so a note is always exactly one journal line."""
    return _WHITESPACE_RE.sub(" ", text or "").strip()


# ---------------------------------------------------------------------------
# Graph access
# ---------------------------------------------------------------------------


async def _rows_under(
    client: LogseqClient, namespace: str, *, materialized: bool = False
) -> list[Any]:
    """[name, original-name] rows for pages below `namespace`.

    `materialized` keeps only pages that have a file. A page Logseq knows about only
    because some block mentions it has none — so for the agent registry this is
    what separates "someone created this agent's page" from "someone typed its
    name", which an agent can do in any note it writes.
    """
    pre = canon_page_name(namespace)
    if not pre:
        raise WorklogError("namespace is empty")
    file_clause = " [?p :block/file _]" if materialized else ""
    dq = (
        "[:find ?name ?orig :where [?p :block/name ?name] [?p :block/original-name ?orig] "
        f"[(clojure.string/starts-with? ?name {_edn_dumps(pre + '/')})]{file_clause}]"
    )
    return await client.call("logseq.DB.datascriptQuery", [dq]) or []


async def list_projects(config: AppConfig, client: LogseqClient) -> list[str]:
    """The closed set of projects a note may be filed under."""
    wl = _enabled_cfg(config)
    return select_projects(await _rows_under(client, wl.namespace), wl.namespace, wl.exclude)


async def list_agents(config: AppConfig, client: LogseqClient) -> list[str]:
    """The closed set of agents that may sign a note, as `<runtime>/<name>`.

    Two tests, position and existence. Position: exactly `<runtime>/<name>` under
    the registry. Existence: the page must have a file — mentioning
    `[[_agents/claude/x]]` in a note makes Logseq create a reference-only page, and
    counting those would let any agent register itself just by writing a name.
    Properties are deliberately not tested: the agent pages carry two conventions
    (`type:: agent`, a `page_type::` template) and neither is worth making
    load-bearing. Registering an agent therefore means creating its page.
    """
    wl = _enabled_cfg(config)
    rows = await _rows_under(client, wl.agent_namespace, materialized=True)
    return select_agents(rows, wl.agent_namespace, wl.agent_exclude)


# A note under a closed task reads as more work on something already finished.
CLOSED_MARKERS = frozenset({"DONE", "CANCELED", "CANCELLED"})


async def _validate_task(client: LogseqClient, task: str) -> str:
    """Return the task's uuid, raising unless it is an existing task block.

    Existence keeps `((uuid))` from rendering as a broken ref; the marker check
    keeps a note from being pinned to an arbitrary paragraph, or to a closed task. Which project the
    task belongs to is deliberately NOT checked — that relation is defined by a
    hand-written dashboard query whose marker filter excludes DOING, i.e. the
    exact tasks work is logged against.
    """
    uid = (task or "").strip().strip("()")
    if not _UUID_RE.match(uid):
        raise WorklogError(f"task {task!r} is not a block uuid")
    raw = await client.call("logseq.Editor.getBlock", [uid, {"includeChildren": False}])
    if not isinstance(raw, dict):
        raise WorklogError(f"task block {uid} not found")
    marker, _ = parse_marker(raw.get("content") or "")
    if marker is None:
        raise WorklogError(
            f"block {uid} is not a task (no TODO/DOING/... marker) — a worklog "
            "note may only be attached to a task block"
        )
    if marker in CLOSED_MARKERS:
        raise WorklogError(
            f"task {uid} is {marker} — it is closed, so work is no longer logged under it. "
            "Ask the user which task this work belongs to; don't reopen it yourself"
        )
    return uid


async def _append_child(
    client: LogseqClient, parent_uuid: str, children: list[Any], content: str
) -> str:
    """Append `content` as the LAST child of `parent_uuid`.

    Inserting with `sibling: false` reliably makes a child, but its position
    among existing children is not pinned across Logseq versions — and this log
    must stay chronological. So when the parent already has children we anchor
    on the last one and insert as *its* sibling, which is unambiguous; only an
    empty parent takes the child path, where position cannot be wrong.
    """
    last_uuid: Optional[str] = None
    for node in children or []:
        if isinstance(node, dict) and isinstance(node.get("uuid"), str):
            last_uuid = node["uuid"]

    if last_uuid is not None:
        target, opts = last_uuid, {"sibling": True, "before": False}
    else:
        target, opts = parent_uuid, {"sibling": False}

    block = await client.call("logseq.Editor.insertBlock", [target, content, opts])
    uuid = block.get("uuid") if isinstance(block, dict) else None
    if not isinstance(uuid, str):
        raise WorklogError(f"could not create the worklog block {content!r}")
    return uuid


# ---------------------------------------------------------------------------
# The channel
# ---------------------------------------------------------------------------


async def add_journal_note(
    config: AppConfig,
    client: LogseqClient,
    text: str,
    work: str,
    agent: str,
    task: Optional[str] = None,
    now: Optional[datetime.datetime] = None,
) -> dict:
    """Append a timestamped note to today's journal under work (and task)."""
    wl = _enabled_cfg(config)

    body = clean_text(text)
    if not body:
        raise WorklogError("text is required")
    if parse_marker(body)[0] is not None:
        raise WorklogError(
            "a worklog note may not start with a task marker — it would become a "
            "task in the journal; use create_task for that"
        )

    projects = await list_projects(config, client)
    wanted = canon_page_name(work or "")
    chosen = next((p for p in projects if canon_page_name(p) == wanted), None)
    if chosen is None:
        raise WorklogError(
            f"unknown project {work!r}; pick one of: {', '.join(projects) or '(none)'}"
        )

    signer = resolve_agent(await list_agents(config, client), agent, wl.agent_namespace)

    task_uuid = await _validate_task(client, task) if task else None

    stamp = now or datetime.datetime.now()
    page = await today_journal_page(client, stamp.date())
    tree = await client.call("logseq.Editor.getPageBlocksTree", [page]) or []

    # Level 1: the worklog root. Created at the journal's root level (the only
    # place this channel ever appends outside its own subtree).
    root_line = wl.root_block.strip()
    if not root_line:
        raise WorklogError("[worklog].root_block is empty")
    root = open_last(tree, root_line)
    if root is not None:
        root_uuid = root.get("uuid")
        root_children = root.get("children") or []
        if not isinstance(root_uuid, str):
            raise WorklogError("the worklog root block has no uuid")
    else:
        created = await client.call("logseq.Editor.appendBlockInPage", [page, root_line])
        root_uuid = created.get("uuid") if isinstance(created, dict) else None
        if not isinstance(root_uuid, str):
            raise WorklogError("could not create the worklog root block")
        root_children = []

    # Level 2: the project group.
    group_line = project_tag(wl.namespace, chosen)
    group = open_last(root_children, group_line)
    if group is not None:
        group_uuid = group.get("uuid")
        group_children = group.get("children") or []
        if not isinstance(group_uuid, str):
            raise WorklogError(f"the {group_line} group has no uuid")
    else:
        group_uuid = await _append_child(client, root_uuid, root_children, group_line)
        group_children = []

    # Level 3 (optional): the task anchor. Without a task the note hangs
    # directly off the project group.
    parent_uuid, parent_children = group_uuid, group_children
    if task_uuid:
        anchor_line = f"(({task_uuid}))"
        anchor = open_last(group_children, anchor_line)
        anchor_uuid = anchor.get("uuid") if isinstance(anchor, dict) else None
        if isinstance(anchor_uuid, str):
            parent_children = anchor.get("children") or []
        else:
            anchor_uuid = await _append_child(client, group_uuid, group_children, anchor_line)
            parent_children = []
        parent_uuid = anchor_uuid

    # Level 4: the note itself. The signature goes inline, right after the time —
    # the same shape the audit log already uses (`09:01 [[byAgent]] wrote …`). It is
    # deliberately NOT a grouping level: two agents working the same project in one
    # afternoon would otherwise split into parallel subtrees, each with its own
    # chronology, which is exactly what the single ordered stream avoids.
    signature = tag_ref(f"{wl.agent_namespace.strip('/')}/{signer}")
    note_line = f"{stamp:%H:%M} {signature} {body}"
    note_uuid = await _append_child(client, parent_uuid, parent_children, note_line)
    if task_uuid:
        # The anchor is a ((ref)): the task needs a persisted id to survive a re-index
        # (also for anchors written before the server did this). After the note, so a
        # slow or failing id write never holds the note back.
        await ensure_ids(client.call, [task_uuid], config)

    return {
        "page": page,
        "project": chosen,
        "agent": signer,
        "task": task_uuid,
        "uuid": note_uuid,
        "content": note_line,
    }


# ---------------------------------------------------------------------------
# Setup template — the worklog section of an agent's instructions file
# ---------------------------------------------------------------------------

_SETUP_HOW_TO = """\
Write `template` into the instructions file the user named (CLAUDE.md, AGENTS.md)
as a section of it, keeping what is already there, with every <placeholder> filled:

- `<runtime>/<name>`: your own name from `list_agents`. If it is not there, stop and
  ask the user to create the page `{agents}/<runtime>/<name>` in Logseq — you cannot
  register yourself.
- `<project>`: one of the `projects` from `list_agents`; ask the user if it is not obvious.
- Read the agent page: step 1 of the template relies on its `tags` naming the
  project page. If they don't, ask the user to add it.

Show the user the filled section before writing it.

`memory.how_to` installs the memory hook. Do it only when the user asked to set
this agent up (or to set up memory), not for the worklog section alone; if that
is unclear, ask."""


def setup_template(config: AppConfig) -> dict:
    """The worklog section for an agent's instructions file, with this deployment's
    namespaces filled in, and how to install it."""
    wl = _enabled_cfg(config)
    text = resources.files(__package__).joinpath("worklog_setup.md").read_text(encoding="utf-8")
    agents, work = wl.agent_namespace.strip("/"), wl.namespace.strip("/")

    def fill(s: str) -> str:
        return s.replace("{agents}", agents).replace("{work}", work)

    return {"how_to": fill(_SETUP_HOW_TO), "template": fill(text)}
