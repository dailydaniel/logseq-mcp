"""The default plan (0.27): without the `week_plan` query `GET /today` sends `soon`, and
without the `now` query its `now` holds the DOING/NOW tasks."""

from __future__ import annotations

import datetime

import pytest
from starlette.testclient import TestClient

from mcp_server_logseq.config import load_config
from mcp_server_logseq.queries import CompiledQuery
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.reads import Reader
from mcp_server_logseq.rest.writes import Writer

from rest_fake import FakeLogseq

TODAY = "2026-01-10"


def _query(name: str, body: str) -> CompiledQuery:
    return CompiledQuery(name=name, description="", kind="datalog", query=f"[:find (pull ?b [*]) :where {body}]",
                         rules=None, inputs=[], register_as_tool=True, resolve_block_refs=None)


@pytest.fixture
def graph():
    g = FakeLogseq()
    g.page("secret")
    tasks = g.page("Backlog")
    g.block(tasks, "DOING write the parser", n=1)
    g.block(tasks, "NOW [#A] call the bank", n=2)
    g.block(tasks, "TODO [#B] ship it\nSCHEDULED: <2026-01-13 Tue>", n=3)            # in 3 days
    g.block(tasks, "TODO [#A] pay the rent\nDEADLINE: <2026-01-08 Thu>", n=4)        # overdue
    g.block(tasks, "TODO far away\nSCHEDULED: <2026-02-01 Sun>", n=5)                # past the window
    g.block(tasks, "LATER some day", n=6)                                            # no date, not in a journal
    g.block(tasks, "DONE finished\nSCHEDULED: <2026-01-11 Sun>", n=7)                # not open
    g.block(tasks, "TODO hidden one [[secret]]\nSCHEDULED: <2026-01-11 Sun>", n=8)   # blacklisted
    g.block(tasks, "TODO on the edge\nSCHEDULED: <2026-01-17 Sat>", n=9)             # exactly 7 days
    recent = g.page("Jan 8th, 2026", journal_day=20260108)
    g.block(recent, "TODO buy milk", n=20)
    g.block(recent, "TODO [#A] book the flight", n=21)
    today = g.page("Jan 10th, 2026", journal_day=20260110)
    g.block(today, "TODO water the plants", n=22)
    old = g.page("Dec 20th, 2025", journal_day=20251220)
    g.block(old, "TODO an old note", n=23)                                           # written too long ago
    future = g.page("Jan 12th, 2026", journal_day=20260112)
    g.block(future, "TODO a page from the future", n=24)                             # after today
    return g


def make_api(tmp_path, graph, cfg) -> TestClient:
    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    backend = Backend(graph)
    app = build_app(store, reader_factory=lambda: Reader(backend, cfg),
                    writer_factory=lambda: Writer(backend, cfg, settle=0))
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def texts(tasks: list[dict]) -> list[str]:
    return [t["text"] for t in tasks]


def test_soon_is_dated_tasks_then_recently_written_ones(tmp_path, graph) -> None:
    cfg = load_config(None)
    cfg.blacklist.pages = ["secret"]
    body = make_api(tmp_path, graph, cfg).get("/app/v1/today", params={"date": TODAY}).json()
    assert texts(body["soon"]) == [
        "pay the rent", "ship it", "on the edge",          # by date: overdue first, then up to 7 days ahead
        "water the plants", "book the flight", "buy milk",  # written lately: newest day first, then priority
    ]
    assert texts(body["now"]) == ["call the bank", "write the parser"]  # DOING/NOW, by priority
    assert body["week_plan"] == [] and body["plans"] == []


def test_the_window_follows_the_config(tmp_path, graph) -> None:
    cfg = load_config(None)
    cfg.blacklist.pages = ["secret"]
    cfg.plans.soon_days = 1
    body = make_api(tmp_path, graph, cfg).get("/app/v1/today", params={"date": TODAY}).json()
    # overdue stays; 3 days ahead and the journal two days back are out of a 1-day window
    assert texts(body["soon"]) == ["pay the rent", "water the plants"]


def test_configured_queries_win(tmp_path, graph) -> None:
    cfg = load_config(None)
    cfg.queries["now"] = _query("now", ";fake-marker DOING")
    cfg.queries["week_plan"] = _query("week_plan", ";fake-plan")
    body = make_api(tmp_path, graph, cfg).get("/app/v1/today", params={"date": TODAY}).json()
    assert "soon" not in body  # a week plan: no default plan, /today as before 0.27
    assert texts(body["now"]) == ["write the parser"]  # the owner's own query, not the default


def test_the_default_now_alone(tmp_path, graph) -> None:
    cfg = load_config(None)
    cfg.queries["week_plan"] = _query("week_plan", ";fake-plan")
    body = make_api(tmp_path, graph, cfg).get("/app/v1/today", params={"date": TODAY}).json()
    assert "soon" not in body and texts(body["now"]) == ["call the bank", "write the parser"]


def test_soon_days_is_checked_at_load(tmp_path) -> None:
    from mcp_server_logseq.config import ConfigError
    for bad in ("0", "61", '"x"'):
        path = tmp_path / "c.toml"
        path.write_text(f"[plans]\nsoon_days = {bad}\n")
        with pytest.raises(ConfigError):
            load_config(path)
