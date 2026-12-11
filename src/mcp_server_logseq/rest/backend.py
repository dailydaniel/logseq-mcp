"""Logseq calls for the App API, every answer checked (contract §1).

Logseq reports many failures as HTTP 200 with `{"error": "..."}`. Taken at face
value, such an answer reads as "no rows" — for the blacklist's taint query that
would mean "nothing to hide". So every call goes through `Backend.call`, which
turns those, and transport failures, into a `BackendError` the API maps to
502 `backend_error` / 503 `backend_down`.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from ..client import LogseqError

log = logging.getLogger(__name__)


class BackendError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _is_error_answer(result: Any) -> bool:
    return isinstance(result, dict) and "error" in result and "uuid" not in result


class Backend:
    """Wraps a `LogseqClient` (anything with `async call(method, args)`)."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def call(self, method: str, args: Optional[list[Any]] = None) -> Any:
        try:
            result = await self._client.call(method, args or [])
        except LogseqError as exc:
            if isinstance(exc.__cause__, httpx.RequestError):
                log.warning("App API: Logseq unreachable on %s: %s", method, exc)
                raise BackendError(503, "backend_down", "Logseq is unreachable") from exc
            log.warning("App API: Logseq failed on %s: %s", method, exc)
            raise BackendError(502, "backend_error", "Logseq returned an error") from exc
        if _is_error_answer(result):
            log.warning("App API: Logseq error answer on %s: %s", method, result.get("error"))
            raise BackendError(502, "backend_error", "Logseq returned an error")
        return result
