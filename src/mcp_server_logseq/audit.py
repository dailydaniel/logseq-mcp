"""Optional audit log: append a provenance line to today's journal on writes.

Gated by [audit_log].enabled. Each successful write through the agent-namespace
and task-status channels appends a new root-level block to today's journal page,
e.g. `09:15 [[byAgent]] wrote [[byAgent/research/x]]`. Time is rendered by the
server (not Logseq slash commands). Reads/searches are never logged, and neither
is the worklog channel — it already writes a visible, timestamped journal entry,
so auditing it would only duplicate that line. Best-effort: a logging failure
must not fail the underlying operation.

A line that references a block (`edited block ((uuid))`) also gives that block a
persisted `id::` (see refs.py): without it the reference would break on the next
re-index. Blocks hidden by the blacklist are left alone.
"""

from __future__ import annotations

import datetime
from typing import Optional

from .client import LogseqClient
from .config import AppConfig
from .refs import block_ref_uuids, ensure_ids

# Re-exported: the journal primitives used to live here, and callers (including
# tests) still import `default_journal_title` from this module.
from .journal import default_journal_title, today_journal_page  # noqa: F401

__all__ = ["default_journal_title", "log_write"]


async def log_write(
    config: AppConfig,
    client: LogseqClient,
    action: str,
    ref: str,
    today: Optional[datetime.date] = None,
    signer: Optional[str] = None,
) -> None:
    """`signer` (`<runtime>/<name>`, already checked against the registry) names
    the agent: `HH:MM [[_agents/<runtime>/<name>]] …`. Never `#…` — a timed
    `#_agents/…` line is a worklog note to the app's agents overview."""
    if not (config.audit_log and config.audit_log.enabled):
        return
    try:
        now = datetime.datetime.now()
        page = await today_journal_page(client, today or now.date())
        agent = config.write.agent_write_prefix
        if signer and config.worklog:
            agent = f"{config.worklog.agent_namespace.strip('/')}/{signer}"
        line = f"{now:%H:%M} [[{agent}]] {action} {ref}"
        await client.call("logseq.Editor.appendBlockInPage", [page, line])
        await ensure_ids(client.call, block_ref_uuids(ref), config)
    except Exception:  # pragma: no cover - best-effort, never raises
        pass
