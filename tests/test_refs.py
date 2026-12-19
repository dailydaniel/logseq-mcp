"""Persisted ids for referenced blocks (refs.py)."""

from __future__ import annotations

import asyncio

import pytest

from mcp_server_logseq.refs import block_ref_uuids, ensure_id, ensure_ids, needs_id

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
