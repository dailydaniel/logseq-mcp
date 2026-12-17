"""App API v1: a REST layer for a native phone app, next to the MCP endpoint.

The contract is `docs/app-api-v1.md`. It runs as a second listener in the same
process as `/mcp` (both share one write lock, `writelock.py`), on its own port,
with its own per-device tokens: an agent's MCP token is not valid here, and a
device token is not valid on `/mcp`.

- `devices.py` — device tokens, roles, pairing codes and the write audit in a SQLite state file.
- `api.py`     — the Starlette app: token check, JSON errors, routes, write validation.
- `reads.py`   — the read endpoints, behind the blacklist.
- `writes.py`  — the write endpoints: lock, blacklist, idempotency, read-back.
- `cards.py`   — flashcards: decks, due cards, reviews (a review is a block write).
- `srs.py`     — Logseq's SM-5 card scheduling and the card-* properties (pure).
- `edits.py`   — text rules for writes: comparing, task rewrites (pure).
- `blocks.py`  — the contract's Block/Page/Task shapes (pure).
- `backend.py` — Logseq calls with every answer checked.
- `tailscale.py` — the Tailscale API calls `kvali` makes (auth keys, node removal).
- `cli.py`     — the `kvali` command (`kvali pair`, `kvali devices ...`, `kvali audit`).
"""

from .api import build_app
from .devices import Device, DeviceStore, StateError, default_state_dir

__all__ = ["Device", "DeviceStore", "StateError", "build_app", "default_state_dir"]
