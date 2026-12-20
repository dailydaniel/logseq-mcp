"""Logseq MCP server — agent-facing tool surface.

Principle: read broadly (everything blacklist-filtered), write narrowly: the agent
namespace, plus three narrow carve-outs — task status, the worklog and approved
journal tasks. Raw low-level Logseq write methods are
not exposed. See assets/logseq-mcp-design-v0.7.md.
"""

from __future__ import annotations

import datetime
import functools
import json
import logging
from typing import Annotated, Any, Callable, Literal, Optional

from mcp.server.fastmcp import FastMCP
from pydantic import Field
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from .blacklist import Blacklist, canon_page_name, taint_query
from .client import LogseqClient
from . import audit
from . import filesearch as fs
from . import journal_tasks as jt
from . import memory as mem
from . import queries as q
from . import refs
from . import resolve as rsv
from . import worklog as wl
from . import writes as w
from .config import AppConfig, CompiledQuery
from .guide import ALL_TOPICS, render_guide
from .journal import ISO_DATE_RE, journal_page
from .normalize import normalize_block
from .writelock import write_lock

# ---------------------------------------------------------------------------
# Runtime state (set by __init__.main before the server runs)
# ---------------------------------------------------------------------------

config: dict[str, Optional[str]] = {"url": "http://localhost:12315", "token": None}
app_config: Optional[AppConfig] = None

_client: Optional[LogseqClient] = None

mcp = FastMCP("logseq")
log = logging.getLogger(__name__)


def apply_instructions() -> None:
    """Server instructions (memory usage), set once the config is loaded. The same
    text for every agent; its first line stands alone (some clients show only it)."""
    if mem.registry_enabled(_cfg()):
        mcp._mcp_server.instructions = mem.instructions(_cfg())


def _prune(value: Any) -> Any:
    """Drop what a block says by saying nothing: empty fields and a duplicate text.

    A normalized block carries a dozen keys, most of them null or empty on any given
    block, and `raw_content` repeats `text` unless the block has a marker, user
    properties or a logbook. On a busy journal that was two thirds of the payload. Only block-shaped
    dicts (those with a `uuid`) are pruned — a top-level `"blocks": []` still says
    "no blocks" out loud.
    """
    if isinstance(value, list):
        return [_prune(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: _prune(v) for k, v in value.items()}
    if "uuid" in out:
        out = {k: v for k, v in out.items() if v is not None and v != [] and v != {}}
        # The lines the server adds on its own (`id::`, the `agent::` signature)
        # are ignored by edits, so a raw_content that differs only by them is noise.
        if "raw_content" in out and refs.without_id_lines(out["raw_content"]) == out.get("text"):
            del out["raw_content"]
    return out


def _wire(result: Any) -> Any:
    """A tool result as compact JSON.

    The SDK renders a dict with `indent=2`; on a nested block tree the indentation
    alone is a third of the text. A 99-block journal came to 72k characters, over
    the client's limit for one tool result, and the agent could not read it at all.
    """
    if isinstance(result, (dict, list)):
        return json.dumps(_prune(result), ensure_ascii=False, separators=(",", ":"), default=str)
    return result


def tool(*args: Any, **kwargs: Any) -> Callable:
    """`mcp.tool`, with the result sent through `_wire`.

    The function itself is returned unchanged, so code and tests that call a tool
    directly still get its dict.
    """
    register = mcp.tool(*args, **kwargs)

    def decorate(fn: Callable) -> Callable:
        @functools.wraps(fn)
        async def wired(*a: Any, **kw: Any) -> Any:
            return _wire(await fn(*a, **kw))

        register(wired)
        return fn

    return decorate


def locked(fn: Callable) -> Callable:
    """Run a write tool under the global write lock (shared with the App API),
    so an agent's write and a phone's write never overlap. Signature unchanged."""

    @functools.wraps(fn)
    async def run(*a: Any, **kw: Any) -> Any:
        async with write_lock():
            return await fn(*a, **kw)

    return run


def get_client() -> LogseqClient:
    global _client
    if _client is None:
        _client = LogseqClient(config["url"] or "http://localhost:12315", config["token"] or "")
    return _client


def _cfg() -> AppConfig:
    if app_config is None:  # pragma: no cover - always set at startup
        raise RuntimeError("config not loaded")
    return app_config


def _blacklist() -> Blacklist:
    """The configured blacklist, page names only (enough for page exclusion)."""
    return Blacklist(_cfg().blacklist.pages)


def _block_texts(blocks: Any) -> list[str]:
    """Every block text in `write_note`'s block trees (strings or {content, children})."""
    out: list[str] = []
    for b in blocks or []:
        if isinstance(b, str):
            out.append(b)
        elif isinstance(b, dict):
            if isinstance(b.get("content"), str):
                out.append(b["content"])
            out.extend(_block_texts(b.get("children")))
    return out


async def _persist_refs(*texts: Any, own: Any = None) -> None:
    """Blocks referenced as ((uuid)) in what a tool wrote get a persisted `id::`
    (refs.py), so the references survive a re-index. Best effort, after the write.
    `own`: the written block's uuid (or a set of them), never its own ref target."""
    skip = {own} if isinstance(own, str) else set(own or ())
    skip = {u.lower() for u in skip if isinstance(u, str)}
    uuids = [u for u in refs.block_ref_uuids(" ".join(t for t in texts if isinstance(t, str)))
             if u not in skip]
    if uuids:
        await refs.ensure_ids(get_client().call, uuids, _cfg())


async def _loaded_blacklist() -> Blacklist:
    """The blacklist with its tainted blocks loaded — needed before returning blocks.

    One query per blacklisted page; a failing query fails the tool call rather
    than returning unfiltered text.
    """
    bl = _blacklist()
    for page in bl.pages:
        rows = await get_client().call("logseq.DB.datascriptQuery", [taint_query(page)])
        bl.load_taint(rows or [])
    return bl


def _read_depth(override: Optional[int]) -> int:
    return _cfg().read.resolve_depth if override is None else max(0, override)


async def _finalize(blocks: list[dict], depth: int, bl: Optional[Blacklist] = None) -> list[dict]:
    """Resolve refs (if depth>0), then drop/redact via blacklist."""
    client = get_client()
    if bl is None:
        bl = await _loaded_blacklist()
    if depth > 0:
        await rsv.resolve_refs(client, blocks, depth, bl)
    if bl.active:
        blocks = [b for b in blocks if not (b.get("page") and bl.is_page_excluded(b["page"]))]
        blocks = bl.filter_blocks(blocks)
    return blocks


# ---------------------------------------------------------------------------
# Find / query tools
# ---------------------------------------------------------------------------

_PULL = "[* {:block/page [:block/name :block/journal-day :block/original-name]}]"


def _flatten(blocks: list[dict]):
    for b in blocks:
        yield b
        yield from _flatten(b.get("children") or [])


async def _search_datascript(query: str, regex: bool, case_sensitive: bool, exclude_journals: bool) -> list[dict]:
    import re as _re

    from .config import _edn_dumps

    # Logseq's datascript sandbox allows includes?/re-find/re-pattern but NOT
    # lower-case; case-insensitive uses a (?i) regex. No nested calls per clause.
    if case_sensitive and not regex:
        match = f"[(clojure.string/includes? ?c {_edn_dumps(query)})]"
    else:
        body = query if regex else _re.escape(query)
        pat = _edn_dumps(("" if case_sensitive else "(?i)") + body)
        match = f"[(re-pattern {pat}) ?re] [(re-find ?re ?c)]"
    clauses = f"[?b :block/content ?c] {match}"
    if exclude_journals:
        clauses += " [?b :block/page ?pg] (not-join [?pg] [?pg :block/journal-day ?jd])"
    dq = f"[:find (pull ?b {_PULL}) :where {clauses}]"
    rows = await get_client().call("logseq.DB.datascriptQuery", [dq])
    blocks = [normalize_block(b) for b in q.flatten_pull_rows(rows or [])]
    return await _finalize(blocks, 0)


async def _resolve_journal_pages(days: list[int]) -> list[str]:
    if not days:
        return []
    dset = "#{" + " ".join(str(d) for d in days) + "}"
    dq = (
        "[:find ?name :where [?p :block/journal-day ?d] "
        f"[(contains? {dset} ?d)] [?p :block/original-name ?name]]"
    )
    rows = await get_client().call("logseq.DB.datascriptQuery", [dq])
    return [r[0] for r in (rows or []) if r]


async def _search_files(query: str, regex: bool, case_sensitive: bool, exclude_journals: bool, top_k: int = 50) -> list[dict]:
    files_path = _cfg().search.files_path
    bl = await _loaded_blacklist()
    candidate_files = fs.find_candidate_files(files_path, query, regex, case_sensitive)

    pages: list[str] = []
    journal_days: list[int] = []
    for f in candidate_files:
        decoded = fs.decode_candidate(f, files_path)
        if not decoded:
            continue
        kind, value = decoded
        if kind == "journal":
            if not exclude_journals:
                journal_days.append(int(value))  # type: ignore[arg-type]
        elif not bl.is_page_excluded(str(value)):
            pages.append(str(value))

    pages += await _resolve_journal_pages(journal_days)
    seen: set[str] = set()
    ordered = [p for p in pages if not (p in seen or seen.add(p))][:top_k]

    matcher = fs.build_matcher(query, regex, case_sensitive)
    results: list[dict] = []
    for page in ordered:
        tree = await get_client().call("logseq.Editor.getPageBlocksTree", [page]) or []
        blocks = await _finalize([normalize_block(b) for b in tree], 0, bl)
        for b in _flatten(blocks):
            if not b.get("redacted") and matcher(b.get("text") or ""):
                results.append({"uuid": b["uuid"], "page": page, "status": b["status"], "text": b["text"]})
    return results


@tool()
async def search(
    query: Annotated[str, Field(description="Text or regex to search block content for")],
    regex: Annotated[bool, Field(description="Treat query as a regex")] = False,
    limit: Annotated[Optional[int], Field(description="Max results")] = None,
    case_sensitive: Annotated[bool, Field(description="Case-sensitive match")] = False,
    exclude_journals: Annotated[bool, Field(description="Omit journal/daily pages from results")] = False,
) -> dict:
    """Full-text search across block content in the graph."""
    use_files = bool(_cfg().search.files_path) and fs.ripgrep_path() is not None
    if use_files:
        blocks_or_results = await _search_files(query, regex, case_sensitive, exclude_journals)
        results = blocks_or_results
    else:
        blocks = await _search_datascript(query, regex, case_sensitive, exclude_journals)
        results = [
            {"uuid": b["uuid"], "page": b["page"], "status": b["status"], "text": b["text"]}
            for b in blocks
            if not b.get("redacted")
        ]
    backend = "files" if use_files else "datascript"
    return {"backend": backend, "count": len(results), "results": results[: (limit or 50)]}


@tool()
async def find_tasks(
    markers: Annotated[Optional[list[str]], Field(description="Task markers (default TODO/DOING/NOW/LATER)")] = None,
    tag: Annotated[Optional[str], Field(description="Task directly references this page/tag")] = None,
    under_tag: Annotated[Optional[str], Field(description="Task is a descendant of a block referencing a page whose name starts with this")] = None,
    page: Annotated[Optional[str], Field(description="Restrict to this page")] = None,
    priority: Annotated[Optional[str], Field(description="Priority A/B/C")] = None,
    limit: Annotated[Optional[int], Field(description="Max results")] = None,
    scope: Annotated[str, Field(description="all | agent | human — agent tasks reference the agent namespace; 'human' excludes them")] = "all",
    agent: Annotated[Optional[str], Field(description="With scope=agent, narrow to this agent (tasks referencing [[<prefix>/<agent>]])")] = None,
) -> dict:
    """Find task blocks by marker, tag, priority, page or agent-ownership scope."""
    from .config import _edn_dumps

    if scope not in ("all", "agent", "human"):
        raise ValueError("scope must be 'all', 'agent' or 'human'")

    mk = markers or ["TODO", "DOING", "NOW", "LATER"]
    mset = "#{" + " ".join(_edn_dumps(m.upper()) for m in mk) + "}"
    clauses = [f"[?b :block/marker ?m] [(contains? {mset} ?m)]"]
    rules = None

    if under_tag:
        rules = (
            "[[(descendant ?b ?a) [?b :block/parent ?a]]"
            " [(descendant ?b ?a) [?b :block/parent ?p] (descendant ?p ?a)]]"
        )
        clauses.append(
            f"[?a :block/refs ?rp] [?rp :block/name ?n] "
            f"[(clojure.string/starts-with? ?n {_edn_dumps(under_tag.lower())})] (descendant ?b ?a)"
        )
    if tag:
        clauses.append(f"[?b :block/refs ?tp] [?tp :block/name {_edn_dumps(tag.lower())}]")
    if page:
        clauses.append(f"[?b :block/page ?pg] [?pg :block/name {_edn_dumps(page.lower())}]")
    if priority:
        clauses.append(f"[?b :block/priority {_edn_dumps(priority.upper())}]")

    if scope != "all":
        pre = canon_page_name(_cfg().write.agent_write_prefix)
        if scope == "agent" and agent:
            target = _edn_dumps(f"{pre}/{canon_page_name(agent)}")
            clauses.append(f"[?b :block/refs ?arp] [?arp :block/name {target}]")
        elif scope == "agent":
            clauses.append(
                f"[?b :block/refs ?arp] [?arp :block/name ?arn] "
                f"[(clojure.string/starts-with? ?arn {_edn_dumps(pre + '/')})]"
            )
        else:  # human — exclude agent-owned tasks
            clauses.append(
                f"(not-join [?b] [?b :block/refs ?arp] [?arp :block/name ?arn] "
                f"[(clojure.string/starts-with? ?arn {_edn_dumps(pre + '/')})])"
            )

    head = "[:find (pull ?b " + _PULL + ") :in $ %" if rules else "[:find (pull ?b " + _PULL + ")"
    dq = f"{head} :where " + " ".join(clauses) + "]"
    args = [dq, rules] if rules else [dq]
    rows = await get_client().call("logseq.DB.datascriptQuery", args)
    blocks = [normalize_block(b) for b in q.flatten_pull_rows(rows or [])]
    blocks = await _finalize(blocks, _read_depth(None))
    blocks = [b for b in blocks if not b.get("redacted")]
    return {"count": len(blocks), "tasks": blocks[: (limit or 100)]}


def _filter_page_rows(rows: list[Any], pre: str, depth: Optional[int], bl: Blacklist) -> list[dict]:
    """Pure: turn raw [name, orig] rows into blacklist/depth-filtered page entries."""
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        name, orig = row[0], row[1]
        if not isinstance(name, str) or not isinstance(orig, str):
            continue
        if bl.is_page_excluded(orig):
            continue
        remainder = name[len(pre) + 1:] if pre else name
        segs = [s for s in remainder.split("/") if s]
        if pre and not segs:
            continue  # the bare prefix page itself is not one of its descendants
        if depth is not None and len(segs) > max(0, depth):
            continue
        out.append({"name": orig})
    out.sort(key=lambda e: e["name"].lower())
    return out


@tool()
async def list_pages(
    prefix: Annotated[str, Field(description="Namespace prefix; returns its descendant pages. Empty = all pages.")] = "",
    depth: Annotated[Optional[int], Field(description="Limit namespace levels below the prefix (1 = direct children). Default: unlimited.")] = None,
) -> dict:
    """List page names under a namespace prefix (structure, not block content).

    Namespace children are separate pages, so read_page on a parent shows none of
    them; use this to discover them. Matches the full lowercased ``:block/name``.
    """
    from .config import _edn_dumps

    pre = canon_page_name(prefix)
    where = ["[?p :block/name ?name]", "[?p :block/original-name ?orig]"]
    if pre:
        where.append(f"[(clojure.string/starts-with? ?name {_edn_dumps(pre + '/')})]")
    dq = "[:find ?name ?orig :where " + " ".join(where) + "]"
    rows = await q.run_datascript(get_client(), dq)
    pages = _filter_page_rows(rows, pre, depth, _blacklist())
    return {"prefix": pre, "count": len(pages), "pages": pages}


@tool()
async def get_logseq_guide(
    topic: Annotated[Optional[Literal["core", "memory", "queries", "tasks", "worklog", "setup"]], Field(description="Omit (or core) for the core guide")] = None,
) -> dict:
    """Return the authoritative guide for querying and writing this Logseq graph.

    Read the core once before using the other tools; it names the other topics.
    `setup` sets this agent up (a worklog section for CLAUDE.md / AGENTS.md and
    the memory hook) — fetch it only when the user asks for that."""
    if topic == "setup":
        return {"topic": "setup", **wl.setup_template(_cfg()), "memory": mem.setup()}
    part = None if topic in (None, "", "core") else topic
    text = render_guide(_cfg().write.agent_write_prefix, part)
    return {"topic": part or "core", "guide": text,
            **({"topics": list(ALL_TOPICS)} if part is None else {})}


async def _run_named_query(cq: CompiledQuery, inputs: Optional[list[Any]]) -> dict:
    rows = await q.run_compiled(get_client(), cq, override_inputs=inputs)
    blocks = [normalize_block(b) for b in q.flatten_pull_rows(rows)]
    depth = _cfg().read.resolve_depth if cq.resolve_block_refs is None else (
        _cfg().read.resolve_depth if cq.resolve_block_refs else 0
    )
    blocks = await _finalize(blocks, depth)
    return {"name": cq.name, "count": len(blocks), "results": blocks}


def _query_catalogue() -> dict:
    return {
        "queries": [
            {"name": cq.name, "description": cq.description}
            for cq in _cfg().queries.values()
        ]
    }


@tool()
async def custom_query(
    name: Annotated[Optional[str], Field(description="Name of a configured query; omit to list them")] = None,
    inputs: Annotated[Optional[list[Any]], Field(description="Override the query's inputs")] = None,
) -> dict:
    """Run a named custom query from the server config; with no name, list them."""
    if not name:
        return _query_catalogue()
    cq = _cfg().queries.get(name)
    if cq is None:
        raise ValueError(f"no custom query named {name!r}; call custom_query() to list them")
    return await _run_named_query(cq, inputs)


@tool()
async def datascript_query(
    query: Annotated[str, Field(description="Raw Datalog query vector, e.g. [:find (pull ?b [*]) :where ...]")],
    inputs: Annotated[Optional[list[Any]], Field(description="Query inputs (after $ and rules)")] = None,
    rules: Annotated[Optional[str], Field(description="Datalog rules as an EDN string, bound to %")] = None,
) -> dict:
    """Run a raw Datalog query against the graph (advanced)."""
    rows = await q.run_datascript(get_client(), query, inputs, rules)
    bl = await _loaded_blacklist()
    blocks = [normalize_block(b) for b in q.flatten_pull_rows(rows)]
    if blocks:
        blocks = await _finalize(blocks, _read_depth(None), bl)
        return {"count": len(blocks), "results": blocks}
    # non-pull shape: raw rows, with tainted text replaced
    return {"count": len(rows), "results": bl.scrub(rows) if bl.active else rows}


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------


async def _resolve_page(page: str) -> str:
    """The page `read_page` should read, or a ValueError saying why there is none.

    A date `YYYY-MM-DD` names that day's journal, found by journal-day — journal
    titles (`Sep 23rd, 2026`) are easy to get wrong, and a wrong one used to read as
    an empty page. Anything else must be an existing page: Logseq answers a missing
    page with no blocks at all, which a caller cannot tell from an empty one.
    """
    client = get_client()
    p = page.strip()
    if ISO_DATE_RE.match(p):
        try:
            day = datetime.date.fromisoformat(p)
        except ValueError:
            raise ValueError(f"{page!r} is not a valid date") from None
        name = await journal_page(client, day)
        if name is None:
            raise ValueError(f"there is no journal for {p}")
        return name
    if not await client.call("logseq.Editor.getPage", [p]):
        raise ValueError(
            f"page {page!r} not found — for a journal, pass its date as YYYY-MM-DD"
        )
    return p


@tool()
async def read_page(
    page: Annotated[str, Field(description="Page name or UUID; a date YYYY-MM-DD reads that day's journal")],
    depth: Annotated[Optional[int], Field(description="Block-ref resolution depth (default from config)")] = None,
) -> dict:
    """Read a page as a normalized block tree with references resolved.

    A page that does not exist is an error, not an empty result."""
    bl = _blacklist()
    if bl.is_page_excluded(page):
        raise ValueError(f"page {page!r} is blacklisted")
    name = await _resolve_page(page)
    if bl.is_page_excluded(name):
        raise ValueError(f"page {name!r} is blacklisted")
    tree = await get_client().call("logseq.Editor.getPageBlocksTree", [name]) or []
    blocks = [normalize_block(b) for b in tree]
    blocks = await _finalize(blocks, _read_depth(depth))
    return {"page": name, "blocks": blocks}


@tool()
async def read_block(
    uuid: Annotated[str, Field(description="Block UUID")],
    depth: Annotated[Optional[int], Field(description="Block-ref resolution depth (default from config)")] = None,
) -> dict:
    """Read a single block (and its children) with references resolved."""
    raw = await get_client().call("logseq.Editor.getBlock", [uuid, {"includeChildren": True}])
    if not isinstance(raw, dict):
        raise ValueError(f"block {uuid!r} not found")
    blocks = await _finalize([normalize_block(raw)], _read_depth(depth))
    return {"block": blocks[0] if blocks else None}


# ---------------------------------------------------------------------------
# Write tools
# ---------------------------------------------------------------------------


DONE_NUDGE = (
    "Task done. Was there a decision, a correction from the user or a fact worth "
    "keeping? Write it to its topic page (memory), not to the journal."
)


async def _signer(agent: Optional[str]) -> Optional[str]:
    """The caller's checked `<runtime>/<name>`, None when unsigned — and always
    None without a registry (`[worklog]` off), where there is no one to sign as."""
    if not mem.registry_enabled(_cfg()):
        return None
    return await mem.resolve_signer(_cfg(), get_client(), agent)


def _unsigned(res: dict, signer: Optional[str]) -> dict:
    """While signing is optional, an unsigned write says how to sign."""
    if signer is None and mem.registry_enabled(_cfg()):
        res["note"] = mem.UNSIGNED_NOTE
    return res


@tool()
@locked
async def write_note(
    subpath: Annotated[str, Field(description="Page path within the agent namespace")],
    content: Annotated[Optional[str], Field(description="Block content to add (markdown)")] = None,
    mode: Annotated[str, Field(description="append | replace (swaps page content, keeps page properties; remove a property via set_page_properties null)")] = "append",
    properties: Annotated[Optional[dict], Field(description="Page properties (set on creation)")] = None,
    blocks: Annotated[Optional[list], Field(description="Block trees to append after `content`: each a string or {content, children: [...]}. Every top-level block gets a persisted id:: and its uuid comes back in block_uuids")] = None,
    agent: Annotated[Optional[str], Field(description="You, as <runtime>/<name>: signs the write")] = None,
    pin: Annotated[Optional[bool], Field(description="Memory: true pins this page into your session-start context, false unpins. Needs agent")] = None,
) -> dict:
    """Create or update a page in the agent's namespace; pin memory pages.

    `blocks` appends whole block trees (a block with its nested children) in one
    call — e.g. a flashcard: the question with the answer as its children."""
    cfg, client = _cfg(), get_client()
    if pin is not None and not mem.registry_enabled(cfg):
        raise ValueError("pins need the agent registry ([worklog] is off on this server)")
    signer = await _signer(agent)
    if pin is not None and signer is None:
        raise ValueError("pin needs agent=<runtime>/<name> — a pin goes on your own agent page")
    if pin is True:  # refuse before writing anything: a write then an error invites a twin
        await mem.check_pin(cfg, client, signer, w.resolve_agent_path(cfg, subpath))
    if pin is not None and content is None and blocks is None:
        name = w.resolve_agent_path(cfg, subpath)
        if not await client.call("logseq.Editor.getPage", [name]):
            raise ValueError(f"page {name!r} does not exist — write it first, then pin it")
        res: dict = {"page": name}
        action = "pinned" if pin else "unpinned"
    else:
        res = await w.write_note(cfg, client, subpath, content, mode, properties, blocks,
                                 mem.stamp(cfg, signer) if signer else None)
        action = "wrote"
    if pin is True:
        res["pin"] = await mem.pin(cfg, client, signer, res["page"])
    elif pin is False:
        res["pin"] = await mem.unpin(cfg, client, signer, res["page"])
    suffix = {"wrote": "", "pinned": "", "unpinned": ""}[action]
    if action == "wrote" and pin is not None:
        suffix = ", pinned" if pin else ", unpinned"
    await audit.log_write(cfg, client, action, f"[[{res['page']}]]{suffix}", signer=signer)
    await _persist_refs(content, *_block_texts(blocks))
    return _unsigned(res, signer)


@tool()
@locked
async def create_task(
    title: Annotated[str, Field(description="Task text")],
    agent: Annotated[str, Field(description="Executor agent name, e.g. 'hermes' -> link [[<prefix>/hermes]]")],
    project: Annotated[Optional[str], Field(description="Project page the task belongs to, e.g. 'Frisbee/Tech Support Bot'")] = None,
    marker: Annotated[str, Field(description="Task marker (TODO/DOING/NOW/LATER/WAITING/...)")] = "TODO",
    priority: Annotated[Optional[str], Field(description="Priority A/B/C")] = None,
    tags: Annotated[Optional[list[str]], Field(description="Extra category tags, e.g. ['plan']")] = None,
    plan_page: Annotated[Optional[str], Field(description="Detailed plan page, e.g. 'byAgent/hermes/proj/plan'")] = None,
    blocks_on: Annotated[Optional[str], Field(description="UUID of a blocking/parent task block -> ((uuid))")] = None,
    on_page: Annotated[Optional[str], Field(description="Agent-namespace page to hold the task (default <agent>/tasks)")] = None,
    author: Annotated[Optional[str], Field(description="You, as <runtime>/<name>: signs the task (`agent` is the executor)")] = None,
) -> dict:
    """Create a structured task. This is the ONLY way to make a task — write_note
    rejects task-marker content. The block lives in the agent namespace, carries a
    `#task` tag and a link to the executor agent, and optionally links a project,
    a detail page, and a blocking block."""
    signer = await _signer(author)
    res = await w.create_task(
        _cfg(), get_client(), title, agent, project, marker, priority, tags,
        plan_page, blocks_on, on_page, mem.stamp(_cfg(), signer) if signer else None,
    )
    await audit.log_write(_cfg(), get_client(), "created task", f"(({res['uuid']})) on [[{res['page']}]]",
                          signer=signer)
    await _persist_refs(title, f"(({blocks_on.strip('()')}))" if blocks_on else None, own=res.get("uuid"))
    return _unsigned(res, signer)


@tool()
@locked
async def set_page_properties(
    subpath: Annotated[str, Field(description="Page path within the agent namespace")],
    properties: Annotated[dict, Field(description="Properties to set; value null removes one")],
    agent: Annotated[Optional[str], Field(description="You, as <runtime>/<name>: signs the write")] = None,
) -> dict:
    """Set or remove properties on an agent-namespace page."""
    signer = await _signer(agent)
    res = await w.set_page_properties(_cfg(), get_client(), subpath, properties)
    await audit.log_write(_cfg(), get_client(), "set properties on", f"[[{res['page']}]]", signer=signer)
    return _unsigned(res, signer)


@tool()
@locked
async def edit_blocks(
    edits: Annotated[list[dict], Field(description="List of {uuid, old_content, new_content}: old_content is the block's EXACT current raw_content (read it first; id:: and agent:: lines are ignored), new_content replaces it whole. One edit = a one-item list")],
    agent: Annotated[Optional[str], Field(description="You, as <runtime>/<name>: signs the write")] = None,
) -> dict:
    """Replace the content of existing blocks in the agent namespace.

    Read-before-write: an edit applies only if `old_content` matches the block as it
    is now. A block that changed since you read it (or lies outside the agent
    namespace) lands in `rejected` with the reason, and the others still apply —
    re-read and retry those. If none applies, the call fails with every reason.
    Task status: set_task_status."""
    signer = await _signer(agent)
    res = await w.edit_blocks(_cfg(), get_client(), edits, mem.stamp(_cfg(), signer) if signer else None)
    if not res["applied"]:
        reasons = "; ".join(f"{r.get('uuid')}: {r.get('reason')}" for r in res["rejected"])
        raise ValueError(f"no edit applied — {reasons}")
    if res["applied"]:
        n = len(res["applied"])
        pages = sorted({a["page"] for a in res["applied"]})
        links = ", ".join(f"[[{p}]]" for p in pages)
        await audit.log_write(_cfg(), get_client(), f"edited {n} block{'s' if n > 1 else ''} on", links,
                              signer=signer)
        applied = {a["uuid"] for a in res["applied"]}
        texts = [e.get("new_content") for e in edits
                 if isinstance(e, dict) and isinstance(e.get("uuid"), str) and e["uuid"] in applied]
        await _persist_refs(*texts, own=applied)
    return _unsigned(res, signer)


@tool()
@locked
async def set_task_status(
    uuid: Annotated[str, Field(description="Task block UUID")],
    status: Annotated[str, Field(description="New marker, e.g. TODO/DOING/DONE")],
    agent: Annotated[Optional[str], Field(description="You, as <runtime>/<name>: signs the write")] = None,
) -> dict:
    """Change only a task block's status marker (text untouched)."""
    signer = await _signer(agent)
    res = await w.set_task_status(_cfg(), get_client(), uuid, status)
    await audit.log_write(_cfg(), get_client(), "moved task", f"(({uuid})) to {res['new_status']}", signer=signer)
    if res["new_status"] == "DONE":
        res["memory"] = DONE_NUDGE
    return _unsigned(res, signer)


@tool()
@locked
async def add_journal_tasks(
    parent: Annotated[str, Field(description="UUID of the journal block to add under: a category header (#_study, #_work/dynamo) or a ((ref)) to a bigger task in the weekly plan")],
    tasks: Annotated[list, Field(description="Tasks in order: each a title string or {title, priority?: A|B|C, page?: page name} -> `TODO [#P] [[page]] title`")],
    agent: Annotated[Optional[str], Field(description="You, as <runtime>/<name>: signs the write")] = None,
) -> dict:
    """Add new TODO tasks to the user's journal, under an existing block.

    Only a list the user approved in this conversation, word for word. Append-only;
    an exact duplicate under the same tag comes back in `duplicates`; `added` holds
    the new uuids. Agent tasks: create_task (guide topic `tasks`)."""
    signer = await _signer(agent)
    res = await jt.add_journal_tasks(_cfg(), get_client(), parent, tasks)
    if res["added"]:
        n = len(res["added"])
        await audit.log_write(
            _cfg(), get_client(), f"added {n} task{'s' if n > 1 else ''} under",
            f"(({res['parent']})) on [[{res['page']}]]", signer=signer,
        )
        await _persist_refs(*(t if isinstance(t, str) else (t.get("title") if isinstance(t, dict) else None)
                              for t in tasks))
    return _unsigned(res, signer)


# ---------------------------------------------------------------------------
# Worklog channel (today's journal — outside the agent namespace)
# ---------------------------------------------------------------------------


@tool()
async def list_agents() -> dict:
    """List the registered agents (`<runtime>/<name>`) and the worklog projects.

    The closed sets `add_journal_note` accepts for `agent` and `work`. Sign with
    your own name: the server cannot tell who is calling."""
    agents = await wl.list_agents(_cfg(), get_client())
    projects = await wl.list_projects(_cfg(), get_client())
    return {"count": len(agents), "agents": agents, "projects": projects}


@tool()
@locked
async def add_journal_note(
    text: Annotated[str, Field(description="What you did, one line, no task marker — the server prefixes the time")],
    work: Annotated[str, Field(description="Project to file the note under; one of the projects from list_agents")],
    agent: Annotated[str, Field(description="Your own agent name from list_agents, as <runtime>/<name> (a bare name is accepted when only one runtime has it) — written into the note as a tag")],
    task: Annotated[Optional[str], Field(description="UUID of the task block this note belongs to; the note nests under a ((ref)) to it")] = None,
) -> dict:
    """Log a unit of work to today's journal, under its project (and task).

    Lands as `HH:MM #<agent page> <text>` under the project group and the task
    ref. The server stamps the time; sign with your OWN name. Append-only, today's
    journal only (guide topic `worklog`)."""
    res = await wl.add_journal_note(_cfg(), get_client(), text, work, agent, task)
    await _persist_refs(text)
    return res


# ---------------------------------------------------------------------------
# Memory context for session-start hooks (HTTP, same bearer token as /mcp)
# ---------------------------------------------------------------------------

_EVENTS = (None, "start", "compact", "precompact")


@mcp.custom_route("/context/{runtime}/{name}", methods=["GET"])
async def context_route(request: Request) -> PlainTextResponse:
    """What a hook injects into an agent's context: `?event=` start (default),
    compact (after compaction) or precompact (an instruction for the summary).
    404 for an agent that is not registered; a hook prints nothing on an error."""
    event = request.query_params.get("event")
    if event not in _EVENTS:
        return PlainTextResponse(f"event must be one of start, compact, precompact\n", status_code=400)
    cfg = _cfg()
    if not mem.registry_enabled(cfg):
        return PlainTextResponse("memory needs [worklog]\n", status_code=404)
    who = f"{request.path_params['runtime']}/{request.path_params['name']}"
    try:
        signer = await mem.resolve_signer(cfg, get_client(), who)
    except mem.MemoryError:
        return PlainTextResponse("unknown agent\n", status_code=404)
    try:
        text = await mem.context(cfg, get_client(), signer, await _loaded_blacklist(), event)
    except Exception:  # Logseq down, a bad answer: the hook stays silent
        log.exception("memory context for %s failed", who)
        return PlainTextResponse("", status_code=503)
    return PlainTextResponse(text)


# ---------------------------------------------------------------------------
# Dynamic per-query tools (register_as_tool)
# ---------------------------------------------------------------------------


def register_dynamic_tools() -> None:
    """Register a query_<name> tool for each config query with register_as_tool."""
    for cq in _cfg().queries.values():
        if not cq.register_as_tool:
            continue

        def make(query_obj: CompiledQuery):
            async def run(
                inputs: Annotated[Optional[list[Any]], Field(description="Override inputs")] = None,
            ) -> dict:
                return await _run_named_query(query_obj, inputs)

            return run

        tool(name=f"query_{cq.name}", description=cq.description or f"Run the '{cq.name}' query")(
            make(cq)
        )
