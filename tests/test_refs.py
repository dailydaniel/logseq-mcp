"""Persisted ids for referenced blocks (refs.py)."""

from __future__ import annotations

import asyncio

import pytest

from mcp_server_logseq.config import load_config
from mcp_server_logseq.refs import (
    block_ref_uuids, ensure_id, ensure_ids, needs_id, without_id_lines,
)

A = "6a9eb940-758e-4966-a31d-f91e79c35f42"
B = "00000000-0000-4000-8000-000000000002"


class _Client:
    def __init__(self, blocks=None, answer=None, fail=None) -> None:
        self.blocks = blocks or {}
        self.answer = answer
        self.fail = fail
        self.calls: list = []

    async def call(self, method, args=None):
        self.calls.append((method, args))
        if self.fail == method:
            raise RuntimeError("down")
        if method == "logseq.Editor.getBlock":
            return self.blocks.get(args[0])
        return self.answer

    def upserts(self) -> list:
        return [a for m, a in self.calls if m == "logseq.Editor.upsertBlockProperty"]


def test_block_ref_uuids_once_in_order_lower_cased() -> None:
    assert block_ref_uuids(f"x (({A.upper()})) y (({B})) z (({A}))") == [A, B]
    assert block_ref_uuids("((not-a-uuid)) [[page]] (plain)") == []
    assert block_ref_uuids("") == []


@pytest.mark.parametrize("raw, wanted", [
    ({"uuid": A, "content": "TODO task"}, True),
    ({"uuid": A, "content": f"TODO task\nid:: {A}"}, False),
    ({"uuid": A, "content": f"TODO task\nID:: {A}"}, False),
    ({"uuid": A, "content": "task", "properties": {"id": A}}, False),
    ({"uuid": A, "content": "type:: note", "preBlock?": True}, False),
    (None, False),
    ({"content": "no uuid"}, False),
])
def test_needs_id(raw, wanted) -> None:
    assert needs_id(raw) is wanted


def test_ensure_id_writes_the_id_once() -> None:
    client = _Client()
    assert asyncio.run(ensure_id(client.call, {"uuid": A, "content": "x"})) is True
    assert client.upserts() == [[A, "id", A]]
    assert asyncio.run(ensure_id(client.call, {"uuid": A, "content": f"x\nid:: {A}"})) is False
    assert client.upserts() == [[A, "id", A]]


def test_ensure_id_raises_on_an_error_answer() -> None:
    with pytest.raises(RuntimeError):
        asyncio.run(ensure_id(_Client(answer={"error": "no"}).call, {"uuid": A, "content": "x"}))


def test_ensure_ids_looks_blocks_up_and_never_raises() -> None:
    client = _Client(blocks={A: {"uuid": A, "content": "x"}, B: {"uuid": B, "content": f"y\nid:: {B}"}})
    asyncio.run(ensure_ids(client.call, [A, B, "00000000-0000-4000-8000-000000000999"]))
    assert client.upserts() == [[A, "id", A]]
    failing = _Client(blocks={A: {"uuid": A, "content": "x"}}, fail="logseq.Editor.upsertBlockProperty")
    asyncio.run(ensure_ids(failing.call, [A]))  # logged, not raised
    asyncio.run(ensure_ids(_Client(fail="logseq.Editor.getBlock").call, [A]))


def test_without_id_lines() -> None:
    assert without_id_lines(f"TODO x\nid:: {A}\nfoo:: bar") == "TODO x\nfoo:: bar"
    assert without_id_lines(f"TODO x\n  ID:: {A}") == "TODO x"
    assert without_id_lines("see id:: inline stays") == "see id:: inline stays"
    assert without_id_lines("") == ""


class _GraphClient(_Client):
    """Blocks with pages, and the blacklist's taint query."""

    def __init__(self, blocks, pages, taint=()) -> None:
        super().__init__(blocks=blocks)
        self.pages = pages
        self.taint = [] if taint == () else taint

    async def call(self, method, args=None):
        if method == "logseq.Editor.getPage":
            self.calls.append((method, args))
            return self.pages.get(args[0])
        if method == "logseq.DB.datascriptQuery":
            self.calls.append((method, args))
            return self.taint
        return await super().call(method, args)


def _blacklisted(*pages):
    cfg = load_config(None)
    cfg.blacklist.pages = list(pages)
    return cfg


def test_ensure_ids_leaves_hidden_blocks_alone() -> None:
    client = _GraphClient(
        blocks={A: {"uuid": A, "content": "TODO secret", "page": {"id": 1}},
                B: {"uuid": B, "content": "TODO open", "page": {"id": 2}}},
        pages={1: {"originalName": "secret/plans"}, 2: {"originalName": "Projects"}},
    )
    asyncio.run(ensure_ids(client.call, [A, B], _blacklisted("secret")))
    assert client.upserts() == [[B, "id", B]]


def test_ensure_ids_leaves_a_tainted_block_alone() -> None:
    client = _GraphClient(
        blocks={A: {"uuid": A, "content": "about [[secret]]", "page": {"id": 2}}},
        pages={2: {"originalName": "Projects"}},
        taint=[["secret", A, "about [[secret]]"]],
    )
    asyncio.run(ensure_ids(client.call, [A], _blacklisted("secret")))
    assert client.upserts() == []


def test_ensure_ids_does_not_write_when_the_page_is_unknown() -> None:
    client = _GraphClient(blocks={A: {"uuid": A, "content": "x", "page": {"id": 9}}}, pages={})
    asyncio.run(ensure_ids(client.call, [A], _blacklisted("secret")))
    assert client.upserts() == []


def test_ensure_ids_skips_the_blacklist_when_none_is_needed() -> None:
    client = _GraphClient(blocks={A: {"uuid": A, "content": f"x\nid:: {A}", "page": {"id": 2}}},
                          pages={2: {"originalName": "Projects"}})
    asyncio.run(ensure_ids(client.call, [A], _blacklisted("secret")))
    assert not any(m == "logseq.DB.datascriptQuery" for m, _ in client.calls)


def test_block_texts_walks_write_note_trees() -> None:
    from mcp_server_logseq.server import _block_texts
    trees = ["a", {"content": "b", "children": ["c", {"content": "d", "children": []}]}, 3, {"x": 1}]
    assert _block_texts(trees) == ["a", "b", "c", "d"]
    assert _block_texts(None) == []


def test_a_null_taint_answer_is_no_taint() -> None:
    client = _GraphClient(blocks={A: {"uuid": A, "content": "x", "page": {"id": 2}}},
                          pages={2: {"originalName": "Projects"}}, taint=None)
    asyncio.run(ensure_ids(client.call, [A], _blacklisted("secret")))
    assert client.upserts() == [[A, "id", A]]


def test_an_error_taint_answer_writes_nothing() -> None:
    client = _GraphClient(blocks={A: {"uuid": A, "content": "x", "page": {"id": 2}}},
                          pages={2: {"originalName": "Projects"}}, taint={"error": "boom"})
    asyncio.run(ensure_ids(client.call, [A], _blacklisted("secret")))
    assert client.upserts() == []


def test_edit_blocks_answers_even_with_an_odd_item_and_persists_refs_once(monkeypatch) -> None:
    """An item with an unhashable uuid must not fail the call after the edits landed;
    refs in all applied edits are persisted in one pass, never the edited blocks."""
    from mcp_server_logseq import server

    async def fake_edit_blocks(cfg, client, edits, stamp=None):
        return {"applied": [{"uuid": A, "page": "byAgent/x"}],
                "rejected": [{"uuid": ["bad"], "reason": "each edit needs a uuid"}]}

    async def no_audit(*a, **k):
        return None

    seen: list = []

    async def record(call, uuids, config=None):
        seen.append(list(uuids))

    monkeypatch.setattr(server.w, "edit_blocks", fake_edit_blocks)
    monkeypatch.setattr(server.audit, "log_write", no_audit)
    monkeypatch.setattr(server.refs, "ensure_ids", record)
    monkeypatch.setattr(server, "app_config", load_config(None))
    monkeypatch.setattr(server, "get_client", lambda: _Client())
    res = asyncio.run(server.edit_blocks([
        {"uuid": A, "old_content": "x", "new_content": f"see (({B})) and (({A}))"},
        {"uuid": ["bad"], "old_content": "x", "new_content": "y"},
        "not a dict",
    ]))
    assert res["applied"] == [{"uuid": A, "page": "byAgent/x"}]
    assert seen == [[B]]


def test_the_match_ignores_the_agent_signature_too() -> None:
    """0.24: the server re-signs a block (`agent::`) on every write, so an edit
    made from content read before the signature changed must still match."""
    from mcp_server_logseq.refs import without_id_lines

    current = "VAEP 26: new labels\nid:: 6a9eb940-758e-4966-a31d-f91e79c35f42\nagent:: [[_agents/claude/b]]"
    assert without_id_lines(current) == without_id_lines("VAEP 26: new labels\nagent:: [[_agents/claude/a]]")
    assert without_id_lines("x\nstatus:: unread") == "x\nstatus:: unread"
