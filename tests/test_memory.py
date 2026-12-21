"""Agent memory (0.24): signatures, pins, the session-start context, instructions."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Optional

import pytest

from mcp_server_logseq import memory as mem
from mcp_server_logseq import server
from mcp_server_logseq import worklog as wl
from mcp_server_logseq.blacklist import Blacklist
from mcp_server_logseq.config import load_config

AGENTS = ["claude/alpha", "claude/beta", "codex/gamma"]


def _cfg(tmp_path: Path, extra: str = ""):
    f = tmp_path / "c.toml"
    f.write_text("[worklog]\nenabled = true\n[audit_log]\nenabled = true\n[tasks]\nallow_status_change = true\n" + extra)
    return load_config(f)


class Graph:
    """Just enough of Logseq for memory: pages of block trees, properties as lines."""

    def __init__(self) -> None:
        self.pages: dict[str, dict] = {}
        self.n = 0
        self.calls: list[tuple[str, list]] = []

    def page(self, name: str, *contents: str, props: Optional[str] = None) -> None:
        blocks = []
        if props:
            blocks.append(self._block(props, pre=True))
        blocks += [self._block(c) for c in contents]
        self.pages[name.lower()] = {"name": name, "blocks": blocks}

    def _block(self, content: str, pre: bool = False) -> dict:
        self.n += 1
        props = {}
        for line in content.split("\n")[0 if pre else 1:]:
            m = re.match(r"^\s*([A-Za-z][\w-]*)::\s*(.*)$", line)
            if m:
                props[m.group(1)] = m.group(2)
        b = {"uuid": f"00000000-0000-4000-8000-{self.n:012d}", "content": content,
             "properties": props, "children": []}
        if pre:
            b["preBlock?"] = True
        return b

    def _find(self, uuid: str) -> tuple[list, dict]:
        for p in self.pages.values():
            for b in p["blocks"]:
                if b["uuid"] == uuid:
                    return p["blocks"], b
        raise KeyError(uuid)

    async def call(self, method: str, args: list) -> Any:
        self.calls.append((method, args))
        if method == "logseq.Editor.getPage":
            p = self.pages.get(args[0].lower())
            return {"name": p["name"].lower(), "originalName": p["name"]} if p else None
        if method == "logseq.Editor.createPage":
            self.pages[args[0].lower()] = {"name": args[0], "blocks": []}
            return {"name": args[0].lower(), "originalName": args[0]}
        if method == "logseq.Editor.getPageBlocksTree":
            p = self.pages.get(args[0].lower())
            return [dict(b) for b in p["blocks"]] if p else []
        if method == "logseq.Editor.appendBlockInPage":
            p = self.pages.setdefault(args[0].lower(), {"name": args[0], "blocks": []})
            b = self._block(args[1])
            p["blocks"].append(b)
            return {"uuid": b["uuid"], "content": b["content"]}
        if method == "logseq.Editor.upsertBlockProperty":
            _, b = self._find(args[0])
            b["properties"][args[1]] = args[2]
            b["content"] += f"\n{args[1]}:: {args[2]}"
            return None
        if method == "logseq.Editor.removeBlock":
            blocks, b = self._find(args[0])
            blocks.remove(b)
            return None
        if method == "logseq.DB.datascriptQuery":
            m = re.search(r'starts-with\? \?n "([^"]+)"', args[0])
            if m:
                pre = m.group(1)
                return [[p["name"]] for k, p in self.pages.items() if k.startswith(pre)]
            return []
        if method == "logseq.Editor.getCurrentPage" or method.startswith("logseq.App"):
            return None
        raise AssertionError(f"unexpected call {method}")


@pytest.fixture
def graph(monkeypatch, tmp_path):
    g = Graph()
    g.page("_agents/claude/alpha", props="page_type:: #_Object\ntags:: [[_work/project]]")
    g.page("_agents/claude/beta", props="page_type:: #_Object")

    async def agents(cfg, client):
        return AGENTS

    monkeypatch.setattr(wl, "list_agents", agents)
    monkeypatch.setattr(server, "app_config", _cfg(tmp_path))
    monkeypatch.setattr(server, "get_client", lambda: g)

    async def no_ids(*a, **k):
        return None

    monkeypatch.setattr(server.refs, "ensure_ids", no_ids)

    async def journal(client, day):
        g.pages.setdefault("dec 21st, 2026", {"name": "Dec 21st, 2026", "blocks": []})
        return "Dec 21st, 2026"

    monkeypatch.setattr(server.audit, "today_journal_page", journal)
    return g


def run(coro):
    return asyncio.run(coro)


def journal_lines(g: Graph) -> list[str]:
    p = g.pages.get("dec 21st, 2026")
    return [b["content"] for b in p["blocks"]] if p else []


# --- signing ---------------------------------------------------------------


def test_a_signed_note_stamps_its_blocks_and_the_audit_line(graph) -> None:
    res = run(server.write_note("dynamo/VAEP", content="VAEP: action values", agent="alpha"))
    assert "note" not in res
    block = graph.pages["byagent/dynamo/vaep"]["blocks"][-1]
    assert block["properties"]["agent"] == "[[_agents/claude/alpha]]"
    assert re.match(r"^\d\d:\d\d \[\[_agents/claude/alpha\]\] wrote \[\[byAgent/dynamo/VAEP\]\]$", journal_lines(graph)[-1])


def test_an_unsigned_write_still_works_and_says_how_to_sign(graph) -> None:
    res = run(server.write_note("x", content="hello"))
    assert res["note"] == mem.UNSIGNED_NOTE
    assert "agent" not in graph.pages["byagent/x"]["blocks"][-1]["properties"]
    assert "[[byAgent]] wrote" in journal_lines(graph)[-1]


def test_an_unknown_signer_is_refused_with_the_names(graph) -> None:
    with pytest.raises(mem.MemoryError, match="claude/alpha"):
        run(server.write_note("x", content="hello", agent="claude/nobody"))


def test_an_audit_line_is_never_a_hash_tag() -> None:
    """A timed `#_agents/…` line counts as a worklog note in the app's overview."""
    assert re.match(r"^\d\d:\d\d #", "09:15 [[_agents/claude/a]] wrote [[x]]") is None


# --- pins ------------------------------------------------------------------


def test_write_and_pin_puts_a_signed_link_on_the_own_agent_page(graph) -> None:
    res = run(server.write_note("dynamo/VAEP", content="summary", agent="claude/alpha", pin=True))
    assert res["pin"] == {"pinned": "byAgent/dynamo/VAEP", "already": False}
    pin = graph.pages["_agents/claude/alpha"]["blocks"][-1]
    assert pin["content"].split("\n")[0] == "[[byAgent/dynamo/VAEP]]"
    assert pin["properties"]["agent"] == "[[_agents/claude/alpha]]"
    # pinning again is a no-op
    again = run(server.write_note("dynamo/VAEP", agent="claude/alpha", pin=True))
    assert again["pin"]["already"] is True
    assert sum(1 for b in graph.pages["_agents/claude/alpha"]["blocks"] if "VAEP" in b["content"]) == 1


def test_pin_needs_a_signer_and_an_existing_page(graph) -> None:
    with pytest.raises(ValueError, match="pin needs agent"):
        run(server.write_note("x", content="a", pin=True))
    with pytest.raises(ValueError, match="does not exist"):
        run(server.write_note("missing", agent="alpha", pin=True))


def test_the_cap_counts_only_own_pins_and_lists_them(graph, monkeypatch) -> None:
    monkeypatch.setattr(server.app_config.memory, "max_pins", 2)
    graph.page("byAgent/a", "a")
    graph.page("byAgent/b", "b")
    graph.page("byAgent/c", "c")
    # an owner link on the agent page is a pin too, but not one of the agent's
    graph.pages["_agents/claude/alpha"]["blocks"].append(graph._block("see [[byAgent/owner-page]]"))
    run(server.write_note("a", agent="alpha", pin=True))
    run(server.write_note("b", agent="alpha", pin=True))
    with pytest.raises(mem.MemoryError, match=r"2 pins .*byAgent/a, byAgent/b"):
        run(server.write_note("c", agent="alpha", pin=True))


def test_unpin_removes_only_the_agents_own_pin(graph) -> None:
    graph.page("byAgent/a", "a")
    graph.pages["_agents/claude/alpha"]["blocks"].append(graph._block("[[byAgent/owner-page]]"))
    run(server.write_note("a", agent="alpha", pin=True))
    res = run(server.write_note("a", agent="alpha", pin=False))
    assert res["pin"] == {"unpinned": "byAgent/a", "was_pinned": True}
    assert all("byAgent/a]]" not in b["content"] for b in graph.pages["_agents/claude/alpha"]["blocks"])
    graph.page("byAgent/owner-page", "x")
    with pytest.raises(mem.MemoryError, match="ask the user"):
        run(server.write_note("owner-page", agent="alpha", pin=False))


def test_another_agents_stamp_is_not_own(graph) -> None:
    """beta's pin on alpha's page (impossible through the tools, possible by hand)
    is not alpha's to remove and does not count against alpha's cap."""
    b = graph._block("[[byAgent/z]]\nagent:: [[_agents/claude/beta]]")
    graph.pages["_agents/claude/alpha"]["blocks"].append(b)
    linked = run(mem.pins(server.app_config, graph, "claude/alpha"))
    assert linked == [{"page": "byAgent/z", "uuid": b["uuid"], "own": False}]


# --- context ---------------------------------------------------------------


def test_the_context_lists_pinned_pages_with_their_first_block_and_subpages(graph) -> None:
    graph.page("byAgent/dynamo/models", "Models of FC Dynamo: VAEP, Total, Player2Vec2", "details", props="tags:: x")
    graph.page("byAgent/dynamo/models/VAEP 25", "v25")
    graph.page("byAgent/dynamo/models/VAEP 26", "v26")
    graph.page("byAgent/dynamo/models/VAEP 26/deep", "not a direct child")
    graph.pages["_agents/claude/alpha"]["blocks"].append(graph._block("[[byAgent/dynamo/models]]"))
    text = run(mem.context(server.app_config, graph, "claude/alpha", Blacklist([])))
    assert text.startswith("Logseq memory — you are claude/alpha")
    assert "- [[byAgent/dynamo/models]]: Models of FC Dynamo: VAEP, Total, Player2Vec2" in text
    assert "subpages: VAEP 25, VAEP 26\n" in text
    assert "details" not in text and "deep" not in text


def test_the_context_after_compaction_asks_to_save_and_precompact_steers_the_summary(graph) -> None:
    after = run(mem.context(server.app_config, graph, "claude/alpha", Blacklist([]), "compact"))
    assert mem.AFTER_COMPACT in after and "Nothing is pinned" in after
    assert run(mem.context(server.app_config, graph, "claude/alpha", Blacklist([]), "precompact")) == mem.PRECOMPACT


def test_the_context_skips_hidden_and_missing_pages_and_keeps_its_budget(graph, monkeypatch) -> None:
    monkeypatch.setattr(server.app_config.memory, "context_chars", 500)
    for i in range(8):
        graph.page(f"byAgent/t{i}", "x" * 200)
        graph.pages["_agents/claude/alpha"]["blocks"].append(graph._block(f"[[byAgent/t{i}]]"))
    graph.pages["_agents/claude/alpha"]["blocks"].append(graph._block("[[secret]] [[gone]]"))
    graph.page("secret", "do not show")
    text = run(mem.context(server.app_config, graph, "claude/alpha", Blacklist(["secret"])))
    assert "do not show" not in text and "[[gone]]" not in text
    assert len(text) <= 500 + 80 and "more pinned: read [[_agents/claude/alpha]]" in text


class _Req:
    def __init__(self, runtime: str, name: str, event: Optional[str] = None) -> None:
        self.path_params = {"runtime": runtime, "name": name}
        self.query_params = {"event": event} if event else {}


def test_the_context_route_answers_known_agents_only(graph, monkeypatch) -> None:
    async def no_bl():
        return Blacklist([])

    monkeypatch.setattr(server, "_loaded_blacklist", no_bl)
    ok = run(server.context_route(_Req("claude", "alpha")))
    assert ok.status_code == 200 and b"you are claude/alpha" in ok.body
    assert run(server.context_route(_Req("claude", "nobody"))).status_code == 404
    assert run(server.context_route(_Req("claude", "alpha", "sometime"))).status_code == 400


# --- journal and tasks -----------------------------------------------------


def test_done_says_to_save_memory(graph, monkeypatch) -> None:
    async def status(cfg, client, uuid, s):
        return {"uuid": uuid, "old_status": "DOING", "new_status": s}

    monkeypatch.setattr(server.w, "set_task_status", status)
    assert run(server.set_task_status("u", "DONE", agent="alpha"))["memory"] == server.DONE_NUDGE
    assert "memory" not in run(server.set_task_status("u", "DOING", agent="alpha"))


@pytest.mark.parametrize("marker", ["DONE", "CANCELED"])
def test_no_worklog_note_under_a_closed_task(marker) -> None:
    class C:
        async def call(self, method, args):
            return {"uuid": args[0], "content": f"{marker} ship it"}

    with pytest.raises(wl.WorklogError, match=f"is {marker} — it is closed"):
        asyncio.run(wl._validate_task(C(), "6a9eb940-758e-4966-a31d-f91e79c35f42"))


# --- instructions ----------------------------------------------------------


def test_the_instructions_lead_with_a_line_that_stands_alone(tmp_path) -> None:
    text = mem.instructions(_cfg(tmp_path))
    first = text.split("\n", 1)[0]
    assert first.startswith("Logseq memory:") and "journal" in first and len(first) < 300
    assert len(text) < 2000


def test_the_instructions_carry_the_deployment_notes(tmp_path) -> None:
    cfg = _cfg(tmp_path, '[memory]\nshared_page = "byAgent/shared"\nnotes = ["Never write about client X."]\n')
    text = mem.instructions(cfg)
    assert text.endswith("- Never write about client X.")
    assert "[[byAgent/shared]] holds notes for every agent: add to it only after the user says yes." in text


def test_instructions_are_set_only_with_a_registry(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server, "app_config", load_config(None))
    monkeypatch.setattr(server.mcp._mcp_server, "instructions", None)
    server.apply_instructions()
    assert server.mcp._mcp_server.instructions is None
    monkeypatch.setattr(server, "app_config", _cfg(tmp_path))
    server.apply_instructions()
    assert server.mcp._mcp_server.instructions.startswith("Logseq memory:")


# --- review fixes (0.24) ---------------------------------------------------


def test_write_and_pin_at_the_cap_writes_nothing(graph, monkeypatch) -> None:
    monkeypatch.setattr(server.app_config.memory, "max_pins", 1)
    graph.page("byAgent/a", "a")
    run(server.write_note("a", agent="alpha", pin=True))
    with pytest.raises(mem.MemoryError, match="1 pins"):
        run(server.write_note("b", content="a decision", agent="alpha", pin=True))
    assert "byagent/b" not in graph.pages


def test_a_user_link_does_not_hide_the_agents_own_pin(graph, monkeypatch) -> None:
    monkeypatch.setattr(server.app_config.memory, "max_pins", 1)
    graph.page("byAgent/x", "x")
    graph.page("byAgent/y", "y")
    run(server.write_note("x", agent="alpha", pin=True))
    blocks = graph.pages["_agents/claude/alpha"]["blocks"]
    blocks.insert(1, graph._block("the user also links [[byAgent/x]] here"))
    # still counted against the cap ...
    with pytest.raises(mem.MemoryError, match="byAgent/x"):
        run(server.write_note("y", agent="alpha", pin=True))
    # ... and still the agent's to remove; the user's link stays
    assert run(server.write_note("x", agent="alpha", pin=False))["pin"]["was_pinned"] is True
    assert [b["content"] for b in blocks if "byAgent/x" in b["content"]] == ["the user also links [[byAgent/x]] here"]
    text = run(mem.context(server.app_config, graph, "claude/alpha", Blacklist([])))
    assert text.count("[[byAgent/x]]") == 1


def test_without_a_registry_signing_is_ignored_and_pins_are_refused(graph, monkeypatch) -> None:
    monkeypatch.setattr(server, "app_config", load_config(None))
    res = run(server.write_note("n", content="x", agent="claude/alpha"))
    assert "note" not in res and "agent" not in graph.pages["byagent/n"]["blocks"][-1]["properties"]
    with pytest.raises(ValueError, match="registry"):
        run(server.write_note("n", agent="claude/alpha", pin=True))


# --- setup topic (0.26): the hook install travels with the server ---------


def test_the_setup_topic_carries_the_memory_hook(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server, "app_config", _cfg(tmp_path))
    res = run(server.get_logseq_guide("setup"))
    assert "## Logseq worklog" in res["template"] and "memory.how_to" in res["how_to"]
    mem_part = res["memory"]
    assert mem_part["hook_script"].startswith("#!/bin/sh") and "/context/$agent?event=$event" in mem_part["hook_script"]
    how = mem_part["how_to"]
    for needle in ("~/.config/logseq-memory/agents", "only after their yes", "Never print it",
                   '"PreCompact"', "[[hooks.SessionStart]]", "Logseq memory — you are",
                   "start codex", "compact claude", "one line per folder and runtime"):
        assert needle in how, needle


def test_the_packaged_hook_is_valid_sh() -> None:
    import shutil
    import subprocess

    script = mem.setup()["hook_script"]
    sh = shutil.which("sh")
    assert sh and subprocess.run([sh, "-n"], input=script.encode(), check=False).returncode == 0


def test_the_hook_picks_the_agent_by_folder(tmp_path) -> None:
    """The real script, with a fake curl that prints the URL it was given."""
    import os
    import subprocess

    script = tmp_path / "memory-hook"
    script.write_text(mem.setup()["hook_script"])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text('#!/bin/sh\nfor a; do last="$a"; done\necho "$last"\n')
    (bin_dir / "curl").chmod(0o755)
    spaced = tmp_path / "My Projects" / "foo"
    spaced.mkdir(parents=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    real = lambda p: os.path.realpath(p)  # what `pwd -P` prints (macOS: /private/var/...)
    (tmp_path / "agents").write_text(
        f"# map\n{real(proj)} claude/old\n{real(proj)} claude/new\n{real(tmp_path / 'My Projects')} claude/spaced\n"
    )
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "LOGSEQ_MEMORY_URL": "http://h:8000/",
           "LOGSEQ_MCP_HTTP_TOKEN": "t", "LOGSEQ_MEMORY_MAP": str(tmp_path / "agents"), "HOME": str(tmp_path)}

    def hook(cwd, *args):
        return subprocess.run(["sh", str(script), *args], cwd=cwd, env=env, capture_output=True, text=True)

    assert hook(proj).stdout.strip() == "http://h:8000/context/claude/new?event=start"
    assert hook(spaced, "compact").stdout.strip() == "http://h:8000/context/claude/spaced?event=compact"
    out = hook(tmp_path)
    assert out.stdout == "" and out.returncode == 0


def test_the_hook_picks_the_line_of_its_runtime(tmp_path) -> None:
    """One folder, a Claude Code agent and a Codex agent: each harness passes its runtime."""
    import os
    import subprocess

    script = tmp_path / "memory-hook"
    script.write_text(mem.setup()["hook_script"])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text('#!/bin/sh\nfor a; do last="$a"; done\necho "$last"\n')
    (bin_dir / "curl").chmod(0o755)
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    real = os.path.realpath
    (tmp_path / "agents").write_text(
        f"{real(tmp_path)} codex/root\n{real(proj)} claude/models\n{real(proj)} codex/trainer\n"
    )
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "LOGSEQ_MEMORY_URL": "http://h:8000",
           "LOGSEQ_MCP_HTTP_TOKEN": "t", "LOGSEQ_MEMORY_MAP": str(tmp_path / "agents"), "HOME": str(tmp_path)}

    def hook(cwd, *args, **extra):
        return subprocess.run(["sh", str(script), *args], cwd=cwd, env={**env, **extra},
                              capture_output=True, text=True).stdout.strip()

    assert hook(proj / "sub", "start", "claude") == "http://h:8000/context/claude/models?event=start"
    assert hook(proj / "sub", "start", "codex") == "http://h:8000/context/codex/trainer?event=start"
    assert hook(proj, "compact", LOGSEQ_RUNTIME="codex") == "http://h:8000/context/codex/trainer?event=compact"
    assert hook(tmp_path, "start", "claude") == "", "no claude line above this folder"
    assert hook(tmp_path, "start", "codex") == "http://h:8000/context/codex/root?event=start"
    assert hook(proj, "start", "pi") == ""
    assert hook(proj) == "http://h:8000/context/codex/trainer?event=start", "no runtime: any line, the last of equals"


# --- the shared page reaches every agent without a pin (0.26) ------------


def _with_shared(graph, monkeypatch):
    monkeypatch.setattr(server.app_config.memory, "shared_page", "byAgent/shared")
    graph.page("byAgent/shared", "Notes for every agent: answer in Russian.", "details")


def test_the_shared_page_comes_first_without_a_pin(graph, monkeypatch) -> None:
    _with_shared(graph, monkeypatch)
    text = run(mem.context(server.app_config, graph, "claude/beta", Blacklist([])))
    assert "- [[byAgent/shared]]: Notes for every agent: answer in Russian." in text
    assert "Nothing is pinned for you yet" in text and "details" not in text


def test_a_pinned_shared_page_shows_once_and_first(graph, monkeypatch) -> None:
    _with_shared(graph, monkeypatch)
    graph.page("byAgent/topic", "a topic")
    graph.pages["_agents/claude/alpha"]["blocks"].append(graph._block("[[byAgent/topic]]"))
    graph.pages["_agents/claude/alpha"]["blocks"].append(graph._block("[[byAgent/shared]]"))
    text = run(mem.context(server.app_config, graph, "claude/alpha", Blacklist([])))
    assert text.count("[[byAgent/shared]]") == 1
    assert text.index("[[byAgent/shared]]") < text.index("[[byAgent/topic]]")
    assert "Nothing is pinned" not in text


def test_a_hidden_or_missing_shared_page_is_left_out(graph, monkeypatch) -> None:
    monkeypatch.setattr(server.app_config.memory, "shared_page", "byAgent/nowhere")
    text = run(mem.context(server.app_config, graph, "claude/beta", Blacklist([])))
    assert "nowhere" not in text and "Nothing is pinned" in text
