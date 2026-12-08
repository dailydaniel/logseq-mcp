"""Tests for blacklist taint: children of redacted blocks and raw query values.

A block under a blacklisted block has no blacklisted ref of its own, so before the
taint it came back whole when fetched alone (read_block, a search hit, a pulled
row, a ((ref))). Raw `datascript_query` rows were returned unfiltered. The values
below are fake.
"""

from __future__ import annotations

import asyncio

import pytest

from mcp_server_logseq import server
from mcp_server_logseq.blacklist import EXCLUDED_VALUE, Blacklist, taint_query, text_fragments
from mcp_server_logseq.config import load_config

PARENT = "6a000000-0000-4000-8000-000000000001"
CHILD = "6a000000-0000-4000-8000-000000000002"
CLEAN = "6a000000-0000-4000-8000-000000000003"
LOOKALIKE = "6a000000-0000-4000-8000-000000000004"

PARENT_TEXT = "[[apikey]] [[runpod]] #_work/demo vpn"
CHILD_TEXT = "login: `demo-user-7`\npass: `Zx9-fake-Secret-42`\nid:: " + CHILD
SECRET = "Zx9-fake-Secret-42"

TAINT_ROWS = [
    ["apikey", PARENT, PARENT_TEXT],
    ["apikey", CHILD, CHILD_TEXT],
    ["apikeys", LOOKALIKE, "[[apikeys]] nothing secret written here"],  # not a subpage
]


def _loaded() -> Blacklist:
    return Blacklist(["apikey"]).load_taint(TAINT_ROWS)


# -- pure ----------------------------------------------------------------------


def test_fragments_drop_refs_tags_and_properties() -> None:
    assert text_fragments(PARENT_TEXT) == ["vpn"]
    frags = text_fragments(CHILD_TEXT)
    assert frags == ["login: `demo-user-7`", "pass: `Zx9-fake-Secret-42`"]
    assert all(f in CHILD_TEXT for f in frags)  # exact substrings


def test_taint_query_targets_path_refs_of_the_page() -> None:
    dq = taint_query("ApiKey")
    assert '"apikey"' in dq and ":block/path-refs" in dq
    assert dq.startswith("[:find ?n ?u ?c")


def test_load_taint_keeps_only_excluded_pages() -> None:
    bl = _loaded()
    assert bl.is_tainted(PARENT) and bl.is_tainted(CHILD)
    assert not bl.is_tainted(LOOKALIKE)
    sub = Blacklist(["apikey"]).load_taint([["apikey/openai", CLEAN, "x"]])
    assert sub.is_tainted(CLEAN)  # subpages count


def test_child_fetched_alone_is_redacted() -> None:
    bl = _loaded()
    child = {"uuid": CHILD, "text": "login: ...", "page_refs": [], "tags": [], "children": []}
    out = bl.filter_blocks([child])
    assert out[0]["redacted"] is True and out[0]["text"] == "<excluded block>"


def test_partial_pull_without_uuid_is_matched_by_text() -> None:
    bl = _loaded()
    assert bl.is_block_excluded({"raw_content": CHILD_TEXT, "page_refs": [], "tags": []})
    assert not bl.is_block_excluded({"raw_content": "just a note", "page_refs": [], "tags": []})


def test_clean_blocks_pass() -> None:
    bl = _loaded()
    block = {"uuid": CLEAN, "text": "vpn works again", "page_refs": ["runpod"], "tags": [], "children": []}
    assert bl.filter_blocks([block])[0].get("redacted") is None


def test_leaks_whole_text_pieces_and_concatenations() -> None:
    bl = _loaded()
    assert bl.leaks(CHILD_TEXT)
    assert bl.leaks(SECRET)  # re-find pulled the value out
    assert bl.leaks("Secr")  # a piece of it
    assert bl.leaks("prefix pass: `Zx9-fake-Secret-42` suffix")  # str-concatenated
    assert not bl.leaks("Zx9")  # below the piece length
    assert not bl.leaks("runpod")  # page names live in refs, not in the text
    assert not bl.leaks("vpn")
    assert not bl.leaks("an ordinary block about servers")


def test_scrub_walks_rows() -> None:
    bl = _loaded()
    rows = [[SECRET, 3], ["fine", {"uuid": CHILD, "content": "x"}], [{"uuid": CLEAN, "content": CHILD_TEXT}]]
    assert bl.scrub(rows) == [
        [EXCLUDED_VALUE, 3],
        ["fine", EXCLUDED_VALUE],
        [{"uuid": CLEAN, "content": EXCLUDED_VALUE}],
    ]


# -- through the tools ---------------------------------------------------------


class FakeClient:
    def __init__(self, query_rows=None, fail_taint: bool = False) -> None:
        self.query_rows = query_rows or []
        self.fail_taint = fail_taint
        self.taint_calls = 0
        self.blocks = {
            PARENT: {"uuid": PARENT, "content": PARENT_TEXT, "page": {"original-name": "Nov 26th, 2026"},
                     "children": [{"uuid": CHILD, "content": CHILD_TEXT, "children": []}]},
            CHILD: {"uuid": CHILD, "content": CHILD_TEXT, "page": {"original-name": "Nov 26th, 2026"}, "children": []},
            CLEAN: {"uuid": CLEAN, "content": f"access: (({CHILD}))", "page": {"original-name": "notes"}, "children": []},
        }

    async def call(self, method, args=None):
        if method == "logseq.DB.datascriptQuery":
            if args[0].startswith("[:find ?n ?u ?c"):
                self.taint_calls += 1
                if self.fail_taint:
                    raise RuntimeError("query failed")
                return TAINT_ROWS
            return self.query_rows
        if method == "logseq.Editor.getBlock":
            return self.blocks.get(args[0])
        return None


@pytest.fixture
def tools(monkeypatch):
    cfg = load_config(None)
    cfg.blacklist.pages = ["apikey"]
    cfg.search.files_path = None  # datascript search backend
    monkeypatch.setattr(server, "app_config", cfg)

    def install(client):
        monkeypatch.setattr(server, "_client", client)
        return client

    return install


def _call(name, **kw):
    fn = getattr(server, name)
    fn = getattr(fn, "__wrapped__", fn)
    return asyncio.run(fn(**kw))


def test_datascript_raw_rows_are_scrubbed(tools) -> None:
    tools(FakeClient(query_rows=[[CHILD_TEXT], [SECRET], ["a normal note"], [42]]))
    out = _call("datascript_query", query="[:find ?c :where [?b :block/content ?c]]")
    assert out["results"] == [[EXCLUDED_VALUE], [EXCLUDED_VALUE], ["a normal note"], [42]]


def test_datascript_mixed_row_with_pull_is_scrubbed(tools) -> None:
    tools(FakeClient(query_rows=[["x", {"uuid": CHILD, "content": CHILD_TEXT}]]))
    out = _call("datascript_query", query="[:find ?x (pull ?b [*]) :where ...]")
    assert out["results"] == [["x", EXCLUDED_VALUE]]


def test_datascript_pull_of_child_is_redacted(tools) -> None:
    tools(FakeClient(query_rows=[[{"uuid": CHILD, "content": CHILD_TEXT}]]))
    out = _call("datascript_query", query="[:find (pull ?b [*]) :where ...]")
    assert out["results"][0]["redacted"] is True
    assert SECRET not in str(out)


def test_read_block_of_child_is_redacted(tools) -> None:
    tools(FakeClient())
    out = _call("read_block", uuid=CHILD)
    assert out["block"]["redacted"] is True
    assert SECRET not in str(out)


def test_ref_to_child_resolves_to_placeholder(tools) -> None:
    tools(FakeClient())
    out = _call("read_block", uuid=CLEAN)
    assert out["block"].get("redacted") is None
    assert SECRET not in str(out)
    assert "<excluded block>" in out["block"]["text"]


def test_search_hit_on_child_is_dropped(tools) -> None:
    tools(FakeClient(query_rows=[[{"uuid": CHILD, "content": CHILD_TEXT, "page": {"name": "nov 26th, 2026"}}]]))
    out = _call("search", query="pass:")
    assert out["count"] == 0


def test_failing_taint_query_fails_the_call(tools) -> None:
    tools(FakeClient(query_rows=[[CHILD_TEXT]], fail_taint=True))
    with pytest.raises(RuntimeError):
        _call("datascript_query", query="[:find ?c :where [?b :block/content ?c]]")


def test_no_blacklist_no_taint_query(tools, monkeypatch) -> None:
    client = tools(FakeClient(query_rows=[[CHILD_TEXT]]))
    server.app_config.blacklist.pages = []
    out = _call("datascript_query", query="[:find ?c :where [?b :block/content ?c]]")
    assert out["results"] == [[CHILD_TEXT]]
    assert client.taint_calls == 0
