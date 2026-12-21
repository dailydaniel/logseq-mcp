"""Shared test setup."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def no_kvali_env_file(monkeypatch, tmp_path) -> None:
    # `kvali` reads the env file `kvali init` writes; a developer's own must not
    # point the tests at a real server's state or secrets.
    monkeypatch.setattr(
        "mcp_server_logseq.rest.cli.default_env_file", lambda: tmp_path / "no-kvali-env"
    )
