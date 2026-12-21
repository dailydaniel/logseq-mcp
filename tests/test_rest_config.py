"""The App API's own config (0.25): what the app takes from `GET /meta`, and week plans,
plan sections and task categories under names other than the defaults."""

from __future__ import annotations

import datetime
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from mcp_server_logseq.config import ConfigError, load_config
from mcp_server_logseq.queries import CompiledQuery
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.plans import plan_title
from mcp_server_logseq.rest.reads import Reader
from mcp_server_logseq.rest.writes import Writer

from rest_fake import FakeLogseq

NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
P, G1, G2, I1, I2 = (f"bbbbbbbb-0000-4000-8000-{n:012d}" for n in range(1, 6))

CUSTOM = """
[app]
tabs = ["today", "tasks", "search"]

[plans]
tag = "plan"
title = "Week of {yyyy}-{mm}-{dd}"
section_prefix = "c-"

[tasks]
category_prefix = "c-"

[write]
agent_write_prefix = "bots"

[worklog]
enabled = true
namespace = "jobs"
agent_namespace = "registry"
archive = ["old", "done"]
exclude = ["old"]

[cards]
deck_root = "decks"
"""


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def make_api(tmp_path: Path, graph: FakeLogseq, cfg) -> TestClient:
    store = DeviceStore(tmp_path / "state")
    _, token = store.add("iPhone")
    backend = Backend(graph)
    app = build_app(
        store,
        reader_factory=lambda: Reader(backend, cfg, now=lambda: NOW),
        writer_factory=lambda: Writer(backend, cfg, now=lambda: NOW, settle=0),
    )
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def week_plan_query(cfg, tag: str) -> None:
    cfg.queries["week_plan"] = CompiledQuery(
        name="week_plan", description="", kind="datalog",
        query=f"[:find (pull ?b [*]) :where ;fake-plan {tag}]",
        rules=None, inputs=[], register_as_tool=True, resolve_block_refs=None,
    )


# -- the config file ------------------------------------------------------------


def test_defaults_are_what_the_server_did_before(tmp_path) -> None:
    cfg = load_config(None)
    assert cfg.plans.tag == "_week_plan"
    assert plan_title(datetime.date(2026, 12, 8), cfg.plans) == "plan for week 8/12/26 #_week_plan"
    assert cfg.plans.section_prefix == "_" and cfg.tasks.category_prefix == "_"
    assert cfg.app.tabs == ["today", "tasks", "cards", "agents", "search"]
    assert cfg.cards.deck_root == ""


@pytest.mark.parametrize("text", [
    '[app]\ntabs = []',
    '[app]\ntabs = ["today", "today"]',
    '[app]\ntabs = ["home"]',
    '[plans]\ntitle = "week {week}"',
    '[plans]\ntitle = "week {d"',
    '[plans]\ntag = "week plan"',
    '[plans]\ntag = "#plan"',
    '[plans]\ntag = "a/"',
    '[plans]\ntitle = "w {d:abc}"',
    '[plans]\ntitle = "w {d:{x}}"',
    '[plans]\ntitle = "   "',
    '[plans]\nsection_prefix = ""',
    '[plans]\nsection_prefix = "a/"',
    '[plans]\nsection_prefix = "@"',
    '[tasks]\ncategory_prefix = "a b"',
])
def test_bad_values_are_refused_at_load(tmp_path, text) -> None:
    with pytest.raises(ConfigError):
        load_config(write_config(tmp_path, text))


def test_title_fields() -> None:
    cfg = load_config(None)
    cfg.plans.title = "{d}.{m}.{yy} | {dd}/{mm}/{yyyy}"
    assert plan_title(datetime.date(2027, 3, 5), cfg.plans) == "5.3.27 | 05/03/2027 #_week_plan"
    cfg.plans.tag = "my plan"  # set past the loader: a tag that needs brackets gets them
    assert plan_title(datetime.date(2027, 3, 5), cfg.plans).endswith(" #[[my plan]]")


# -- GET /meta --------------------------------------------------------------------


def test_meta_tells_the_app_the_configured_names(tmp_path) -> None:
    cfg = load_config(write_config(tmp_path, CUSTOM))
    week_plan_query(cfg, "plan")
    body = make_api(tmp_path, FakeLogseq(), cfg).get("/app/v1/meta").json()
    assert body["config"] == {
        "tabs": ["today", "tasks", "search"],
        "features": {"plans": True, "now": False, "worklog": True, "soon": False},
        "work": {"namespace": "jobs", "archive": ["old", "done"], "exclude": ["old"]},
        "agents": {"namespace": "registry", "write_prefix": "bots"},
        "plans": {"tag": "plan", "section_prefix": "c-", "soon_days": 7},
        "tasks": {"category_prefix": "c-"},
        "cards": {"deck_root": "decks"},
    }


def test_the_deck_root_follows_the_write_prefix_when_unset(tmp_path) -> None:
    cfg = load_config(write_config(tmp_path, '[write]\nagent_write_prefix = "bots"'))
    body = make_api(tmp_path, FakeLogseq(), cfg).get("/app/v1/meta").json()
    assert body["config"]["cards"] == {"deck_root": "bots/cards"}
    assert body["config"]["features"] == {"plans": False, "now": False, "worklog": False, "soon": True}


# -- plans and categories under other names ------------------------------------------


@pytest.fixture
def custom(tmp_path):
    cfg = load_config(write_config(tmp_path, CUSTOM))
    week_plan_query(cfg, "plan")
    g = FakeLogseq()
    for name in ("plan", "c-study", "c-home", "c-home/garden", "_study", "jobs", "jobs/acme", "registry"):
        g.page(name)
    tasks = g.page("Tasks")
    g.block(tasks, "TODO read the paper #c-study", n=1)
    g.block(tasks, "TODO fix the fence #c-home/garden", n=2)
    g.block(tasks, "TODO an underscore tag is no category now #_study", n=3)
    g.block(tasks, "TODO acme thing #jobs/acme", n=4)
    jd = g.page("Dec 28th, 2025", journal_day=20251228)
    plan = g.block(jd, "Week of 2025-12-28 #plan", n=10)
    grp = g.block(jd, "#c-study", parent=plan.id, n=11)
    g.block(jd, "TODO plan task", parent=grp.id, n=12)
    g.page("Jan 2nd, 2026", journal_day=20260102)
    return make_api(tmp_path, g, cfg), g


def test_tasks_take_the_configured_category_prefix(custom) -> None:
    api, _ = custom
    tasks = {t["text"]: t for t in api.get("/app/v1/tasks").json()["tasks"]}
    assert tasks["read the paper #c-study"]["category"] == "study"
    assert tasks["fix the fence #c-home/garden"]["category"] == "home"
    assert tasks["an underscore tag is no category now #_study"]["category"] is None
    acme = tasks["acme thing #jobs/acme"]
    assert (acme["area"], acme["project"], acme["category"]) == ("work", "acme", None)


def test_sections_take_the_configured_prefix_and_leave_out_the_plan_tag(custom) -> None:
    api, _ = custom
    names = [s["name"] for s in api.get("/app/v1/plans/sections").json()["sections"]]
    assert sorted(names) == ["c-home", "c-home/garden", "c-study"]
    assert next(s for s in api.get("/app/v1/plans/sections").json()["sections"] if s["name"] == "c-study")["used"] == 1


def test_today_finds_the_plan_by_the_configured_tag(custom) -> None:
    api, _ = custom
    today = api.get("/app/v1/today?date=2026-01-02").json()
    plans = today["plans"]
    assert [p["text"] for p in plans] == ["Week of 2025-12-28 #plan"]
    assert [t["text"] for t in today["week_plan"]] == ["plan task"]  # the configured query's flat list
    assert [i["task"]["text"] for g in plans[0]["groups"] for i in g["items"]] == ["plan task"]


def test_a_new_plan_gets_the_configured_title_and_sections(custom) -> None:
    api, g = custom
    r = api.post("/app/v1/plans", json={"id": P, "date": "2026-01-02", "groups": [
        {"section": "c-home", "id": G1, "items": [{"id": I1, "text": "paint the door"}]}]})
    assert r.status_code == 201, r.text
    assert r.json()["plan"]["text"] == "Week of 2026-01-02 #plan"
    assert any(c[0] == "logseq.Editor.appendBlockInPage" and c[1][1] == "Week of 2026-01-02 #plan" for c in g.writes)
    # an `_…` page is no section here
    r = api.post(f"/app/v1/plans/{P}/groups", json={"groups": [
        {"section": "_study", "id": G2, "items": [{"id": I2, "text": "x"}]}]})
    assert r.status_code == 400 and "`c-…` page" in r.json()["error"]["message"]


def test_adding_to_a_block_without_the_configured_tag_is_refused(custom) -> None:
    api, g = custom
    plain = g.block(g.pages[1].id, "just a note #_week_plan")
    r = api.post(f"/app/v1/plans/{plain.uuid}/groups", json={"groups": [
        {"section": "c-home", "id": G1, "items": [{"id": I1, "text": "x"}]}]})
    assert r.status_code == 400 and "#plan tag" in r.json()["error"]["message"]
