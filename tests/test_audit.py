"""Tests for the audit log (pure parts + disabled no-op)."""

from __future__ import annotations

import asyncio
import datetime

from mcp_server_logseq.audit import default_journal_title, log_write
from mcp_server_logseq.config import AuditLogCfg, load_config


def test_default_journal_title() -> None:
    assert default_journal_title(datetime.date(2026, 6, 9)) == "Jun 9th, 2026"
    assert default_journal_title(datetime.date(2026, 6, 1)) == "Jun 1st, 2026"
    assert default_journal_title(datetime.date(2026, 6, 2)) == "Jun 2nd, 2026"
    assert default_journal_title(datetime.date(2026, 6, 3)) == "Jun 3rd, 2026"
    assert default_journal_title(datetime.date(2026, 6, 11)) == "Jun 11th, 2026"  # teens -> th


class _RecordingClient:
    def __init__(self) -> None:
        self.calls: list = []

    async def call(self, method, args=None):
        self.calls.append((method, args))
        return None


def test_log_write_noop_when_disabled() -> None:
    cfg = load_config(None)  # audit_log is None by default
    client = _RecordingClient()
    asyncio.run(log_write(cfg, client, "wrote", "[[byAgent/x]]"))
    assert client.calls == []  # nothing written when audit is off


UUID = "6a9eb940-758e-4966-a31d-f91e79c35f42"


class _GraphClient:
    """Answers what log_write asks: the journal page, appends, the referenced block."""

    def __init__(self, content: str, fail: str = "") -> None:
        self.content = content
        self.fail = fail
        self.calls: list = []

    async def call(self, method, args=None):
        self.calls.append((method, args))
        if method == self.fail:
            raise RuntimeError("Logseq is down")
        if method == "logseq.DB.datascriptQuery":
            return [["Jun 9th, 2026"]]
        if method == "logseq.Editor.getBlock":
            return {"uuid": args[0], "content": self.content}
        return None

    def upserts(self) -> list:
        return [a for m, a in self.calls if m == "logseq.Editor.upsertBlockProperty"]


def _enabled():
    cfg = load_config(None)
    cfg.audit_log = AuditLogCfg(enabled=True)
    return cfg


def test_an_audit_line_gives_the_block_it_references_an_id() -> None:
    client = _GraphClient("TODO a task")
    asyncio.run(log_write(_enabled(), client, "edited block", f"(({UUID})) on [[byAgent/x]]",
                          today=datetime.date(2026, 6, 9)))
    assert client.calls[1][0] == "logseq.Editor.appendBlockInPage"  # the line first
    assert client.upserts() == [[UUID, "id", UUID]]


def test_a_block_with_an_id_and_a_line_without_refs_write_nothing_more() -> None:
    with_id = _GraphClient(f"TODO a task\nid:: {UUID}")
    asyncio.run(log_write(_enabled(), with_id, "moved task", f"(({UUID})) to DONE"))
    plain = _GraphClient("x")
    asyncio.run(log_write(_enabled(), plain, "wrote", "[[byAgent/x]]"))
    assert with_id.upserts() == [] and plain.upserts() == []
    assert not any(m == "logseq.Editor.getBlock" for m, _ in plain.calls)


def test_a_failing_id_write_never_fails_the_audit() -> None:
    client = _GraphClient("x", fail="logseq.Editor.upsertBlockProperty")
    asyncio.run(log_write(_enabled(), client, "edited block", f"(({UUID}))"))
    assert any(m == "logseq.Editor.appendBlockInPage" for m, _ in client.calls)
