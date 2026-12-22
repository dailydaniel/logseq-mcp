"""Week plans in the App API (0.20): sections, a new plan, adding to a plan."""

from __future__ import annotations

import datetime

import pytest
from starlette.testclient import TestClient

from mcp_server_logseq.config import load_config
from mcp_server_logseq.queries import CompiledQuery
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.plans import parse_groups, plan_title, section_tag
from mcp_server_logseq.rest.reads import BadRequest, Reader
from mcp_server_logseq.rest.writes import Writer

from rest_fake import sample_graph, uid

NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
JOURNAL = "Jan 2nd, 2026"
P, G1, G2, I1, I2, I3, I4 = (f"aaaaaaaa-0000-4000-8000-{n:012d}" for n in range(1, 8))


@pytest.fixture
def graph():
    g = sample_graph()
    g.page("_study")
    g.page("_week_plan")
    g.page("_agents/claude/bot")
    g.page("_worklog")
    g.page("_secret stuff")
    g.page("_life/my things")
    tasks = g.page("Tasks")
    g.block(tasks, "TODO [#B] Read the paper", n=40)
    g.block(tasks, "LATER learn RL #_study", n=41)
    g.block(tasks, "a plain note", n=42)
    return g


@pytest.fixture
def config():
    cfg = load_config(None)
    cfg.blacklist.pages = ["secret", "_secret stuff"]
    cfg.queries["week_plan"] = CompiledQuery(
        name="week_plan", description="", kind="datalog",
        query="[:find (pull ?b [*]) :where ;fake-plan]",
        rules=None, inputs=[], register_as_tool=True, resolve_block_refs=None,
    )
    return cfg


@pytest.fixture
def api(tmp_path, graph, config):
    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    backend = Backend(graph)
    app = build_app(
        store,
        reader_factory=lambda: Reader(backend, config, now=lambda: NOW),
        writer_factory=lambda: Writer(backend, config, now=lambda: NOW, settle=0),
    )
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def new_plan(api, groups=None, **body):
    groups = groups if groups is not None else [
        {"section": "_work/acme", "id": G1, "items": [
            {"id": I1, "ref": uid(1)},
            {"id": I2, "text": "write the [[Projects]] summary", "priority": "A"},
        ]},
        {"section": "_study", "id": G2, "items": [{"id": I3, "ref": uid(41)}]},
    ]
    return api.post("/app/v1/plans", json={"id": P, "date": "2026-01-02", "groups": groups, **body})


def err(r) -> tuple[int, str]:
    return r.status_code, r.json()["error"]["code"]


def subtree(graph, uuid: str) -> list:
    b = graph.block_by_uuid(uuid)
    return [b.content.split("\nid:: ")[0], [subtree(graph, graph.blocks[c].uuid) for c in b.children]]


# -- pure ---------------------------------------------------------------------


def test_title_and_tags_are_written_as_the_owner_writes_them() -> None:
    assert plan_title(datetime.date(2026, 12, 8)) == "plan for week 8/12/26 #_week_plan"
    assert plan_title(datetime.date(2027, 1, 15)) == "plan for week 15/01/27 #_week_plan"
    assert section_tag("_work/dynamo") == "#_work/dynamo"
    assert section_tag("_life/my things") == "#[[_life/my things]]"
    assert section_tag("_study.") == "#[[_study.]]"
    for odd in ("_it's", "_x:y", "_C++", "_a,b", "_x-"):
        assert section_tag(odd) == f"#[[{odd}]]"


@pytest.mark.parametrize("groups, message", [
    ([], "non-empty"),
    ([{"section": "_a", "id": G1, "items": []}], "non-empty"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1}]}], "exactly one"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "ref": uid(1), "text": "x"}]}], "exactly one"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "ref": uid(1), "priority": "A"}]}], "text only"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "text": "TODO twice"}]}], "marker"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "text": "two\nlines"}]}], "one line"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "text": "x", "priority": "D"}]}], "priority"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "text": f"see (({I1}))"}]}], "own block"),
    ([{"section": "_a", "id": G1, "items": [{"id": G1, "text": "x"}]}], "own id"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "text": "x"}]},
      {"section": "_A", "id": G2, "items": [{"id": I2, "text": "y"}]}], "twice"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "text": "x"}], "extra": 1}], "unknown"),
    ([{"section": "_a", "id": G1, "items": [{"id": I1, "text": "[#A] x"}]}], "priority"),
    ([{"section": "_x/", "id": G1, "items": [{"id": I1, "text": "x"}]}], "page name"),
])
def test_bad_groups_are_refused_whole(groups, message) -> None:
    with pytest.raises(BadRequest, match=message):
        parse_groups(groups, taken=(P,))


# -- sections -------------------------------------------------------------------


def test_sections_are_the_underscore_pages_without_meta_tags_or_hidden_ones(api, graph) -> None:
    day = graph.page("Dec 29th, 2025", journal_day=20251229)
    root = graph.block(day, "plan for week 29/12/25 #_week_plan")
    graph.block(day, "#_study", parent=root.id)
    graph.block(day, "#[[_secret stuff]]", parent=root.id)
    graph.block(day, "#_work/acme about [[secret]]", parent=root.id)  # hidden: counts for nothing
    old = graph.page("Dec 1st, 2025", journal_day=20251201)
    root = graph.block(old, "plan for week 1/12/25 #_week_plan")
    graph.block(old, "#_work/acme", parent=root.id)
    graph.block(old, "#_study", parent=root.id)

    r = api.get("/app/v1/plans/sections")
    assert r.status_code == 200
    sections = r.json()["sections"]
    assert [s["name"] for s in sections] == ["_study", "_work/acme", "_life/my things", "_work"]
    assert sections[0] == {"name": "_study", "used": 2, "last_used": "2025-12-29"}
    assert sections[1] == {"name": "_work/acme", "used": 1, "last_used": "2025-12-01"}
    assert sections[2] == {"name": "_life/my things", "used": 0, "last_used": None}


# -- a new plan -----------------------------------------------------------------


def test_a_new_plan_lands_at_the_end_of_the_day_with_its_groups(api, graph) -> None:
    r = new_plan(api)
    assert r.status_code == 201, r.text
    assert graph.page_contents(JOURNAL)[-1] == f"plan for week 2/01/26 #_week_plan\nid:: {P}"
    assert subtree(graph, P) == ["plan for week 2/01/26 #_week_plan", [
        ["#_work/acme", [[f"(({uid(1)}))", []], ["TODO [#A] write the [[Projects]] summary", []]]],
        ["#_study", [[f"(({uid(41)}))", []]]],
    ]]
    plan = r.json()["plan"]
    assert plan["uuid"] == P and plan["page"] == JOURNAL and plan["journal_day"] == "2026-01-02"
    assert [g["tags"] for g in plan["groups"]] == [["_work/acme"], ["_study"]]
    assert [i["task"]["uuid"] for i in plan["groups"][0]["items"]] == [uid(1), I2]
    assert [i["uuid"] for i in plan["groups"][0]["items"]] == [I1, I2]
    # the referenced tasks keep their uuid across a re-index
    upserts = [a for m, a in graph.writes if m == "logseq.Editor.upsertBlockProperty"]
    assert upserts == [[uid(1), "id", uid(1)], [uid(41), "id", uid(41)]]


def test_the_new_plan_is_the_one_today_shows(api) -> None:
    assert new_plan(api).status_code == 201
    plans = api.get("/app/v1/today", params={"date": "2026-01-02"}).json()["plans"]
    assert [p["uuid"] for p in plans] == [P]


def test_a_new_plan_on_a_day_without_a_journal_creates_it(api, graph) -> None:
    r = new_plan(api, date="2026-02-03")
    assert r.status_code == 201, r.text
    assert graph.page_contents("Feb 3rd, 2026") == [f"plan for week 3/02/26 #_week_plan\nid:: {P}"]


def test_a_retried_plan_is_200_and_writes_nothing(api, graph) -> None:
    assert new_plan(api).status_code == 201
    n = len([w for w in graph.writes if w[0] == "logseq.Editor.appendBlockInPage"])
    r = new_plan(api)
    assert r.status_code == 200
    assert len([w for w in graph.writes if w[0] == "logseq.Editor.appendBlockInPage"]) == n
    assert [i["uuid"] for i in r.json()["plan"]["groups"][0]["items"]] == [I1, I2]


def test_a_retry_finishes_what_the_first_try_left_out(api, graph) -> None:
    first = [{"section": "_work/acme", "id": G1, "items": [{"id": I1, "ref": uid(1)}]}]
    assert new_plan(api, groups=first).status_code == 201
    r = new_plan(api)  # the whole plan, as the app resends it
    assert r.status_code == 200
    assert subtree(graph, P)[1] == [
        ["#_work/acme", [[f"(({uid(1)}))", []], ["TODO [#A] write the [[Projects]] summary", []]]],
        ["#_study", [[f"(({uid(41)}))", []]]],
    ]


def test_a_day_with_a_plan_gets_no_second_one(api, graph) -> None:
    other = graph.block(graph._page_by_name(JOURNAL).id, "plan for week #_week_plan", n=70)
    r = new_plan(api)
    assert err(r) == (409, "conflict")
    assert r.json()["error"]["current"]["uuid"] == other.uuid
    assert graph.block_by_uuid(P) is None


def test_an_id_taken_by_another_block_is_422(api, graph) -> None:
    r = api.post("/app/v1/plans", json={"id": uid(12), "date": "2026-01-02", "groups": [
        {"section": "_study", "id": G1, "items": [{"id": I1, "text": "x"}]}]})
    assert err(r) == (422, "client_id_reused")


def test_an_item_id_taken_elsewhere_is_422_and_nothing_is_written(api, graph) -> None:
    before = len(graph.writes)
    r = new_plan(api, groups=[
        {"section": "_work/acme", "id": G1, "items": [{"id": I1, "text": "fine"}]},
        {"section": "_study", "id": G2, "items": [{"id": uid(12), "text": "x"}]},
    ])
    assert err(r) == (422, "client_id_reused")
    assert graph.writes[before:] == []
    assert graph.block_by_uuid(P) is None


def test_adding_with_an_id_taken_elsewhere_writes_nothing(api, graph, plan) -> None:
    before = len(graph.writes)
    r = add(api, plan, [
        {"section": "_study", "id": G1, "items": [{"id": I1, "text": "fine"}]},
        {"section": "_work/acme", "id": G2, "items": [{"id": uid(12), "text": "x"}]},
    ])
    assert err(r) == (422, "client_id_reused")
    assert graph.writes[before:] == []


def test_a_task_line_plan_does_not_block_a_new_plan(api, graph) -> None:
    graph.block(graph._page_by_name(JOURNAL).id, "TODO the one thing #_week_plan", n=71)
    assert new_plan(api).status_code == 201


@pytest.mark.parametrize("section, code", [
    ("work", 400),             # not a `_…` page
    ("_week_plan", 400),       # meta tags
    ("_agents/claude/bot", 400),
    ("_worklog", 400),
    ("_nowhere", 400),         # no such page
    ("_secret stuff", 404),    # hidden
])
def test_sections_are_checked_before_anything_is_written(api, graph, section, code) -> None:
    r = new_plan(api, groups=[{"section": section, "id": G1, "items": [{"id": I1, "text": "x"}]}])
    assert r.status_code == code, r.text
    assert graph.block_by_uuid(P) is None


@pytest.mark.parametrize("item, code", [
    ({"ref": uid(42)}, 400),                 # not a task
    ({"ref": uid(30)}, 404),                 # a task on a hidden page
    ({"ref": "bbbbbbbb-0000-4000-8000-000000000001"}, 404),  # missing
    ({"text": "plan for [[secret]] things"}, 422),          # would hide its own block: hidden_ref
])
def test_items_are_checked_before_anything_is_written(api, graph, item, code) -> None:
    r = new_plan(api, groups=[{"section": "_study", "id": G1, "items": [{"id": I1, **item}]}])
    assert r.status_code == code, r.text
    assert graph.block_by_uuid(P) is None


def test_a_ref_sent_twice_lands_once(api, graph) -> None:
    r = new_plan(api, groups=[{"section": "_study", "id": G1, "items": [
        {"id": I1, "ref": uid(41)}, {"id": I2, "ref": uid(41).upper()}]}])
    assert r.status_code == 201
    assert subtree(graph, G1) == ["#_study", [[f"(({uid(41)}))", []]]]


def test_a_section_with_spaces_is_a_bracketed_tag(api, graph) -> None:
    r = new_plan(api, groups=[{"section": "_life/my things", "id": G1, "items": [{"id": I1, "text": "x"}]}])
    assert r.status_code == 201, r.text
    assert subtree(graph, G1)[0] == "#[[_life/my things]]"


def test_a_lost_write_is_a_502_to_retry(api, graph) -> None:
    graph.drop_writes = True
    r = new_plan(api)
    assert r.status_code == 502


# -- adding to a plan -------------------------------------------------------------


@pytest.fixture
def plan(graph):
    day = graph.page("Dec 29th, 2025", journal_day=20251229)
    root = graph.block(day, "plan for week 29/12/25 #_week_plan", n=80)
    acme = graph.block(day, "#_work/acme", parent=root.id, n=81)
    graph.block(day, f"(({uid(1)}))", parent=acme.id, n=82)
    graph.block(day, "TODO [#C] inline task", parent=acme.id, n=83)
    return root.uuid


def add(api, plan, groups):
    return api.post(f"/app/v1/plans/{plan}/groups", json={"groups": groups})


def test_items_join_the_group_the_plan_has_and_new_sections_go_last(api, graph, plan) -> None:
    r = add(api, plan, [
        {"section": "_WORK/acme", "id": G1, "items": [
            {"id": I1, "ref": uid(1)},          # already there: skipped
            {"id": I2, "ref": uid(83)},         # the inline task itself: skipped
            {"id": I3, "text": "one more"},
        ]},
        {"section": "_study", "id": G2, "items": [{"id": I4, "ref": uid(41)}]},
    ])
    assert r.status_code == 200, r.text
    assert subtree(graph, plan) == ["plan for week 29/12/25 #_week_plan", [
        ["#_work/acme", [[f"(({uid(1)}))", []], ["TODO [#C] inline task", []], ["TODO one more", []]]],
        ["#_study", [[f"(({uid(41)}))", []]]],
    ]]
    assert graph.block_by_uuid(G1) is None  # the plan had that section already
    groups = r.json()["plan"]["groups"]
    assert [len(g["items"]) for g in groups] == [3, 1]


def test_adding_twice_is_harmless(api, graph, plan) -> None:
    body = [{"section": "_study", "id": G2, "items": [{"id": I4, "ref": uid(41)}, {"id": I3, "text": "x"}]}]
    assert add(api, plan, body).status_code == 200
    n = len(graph.writes)
    assert add(api, plan, body).status_code == 200
    assert len([w for w in graph.writes[n:] if w[0] == "logseq.Editor.appendBlockInPage"]) == 0


def test_only_a_plan_takes_groups(api, graph) -> None:
    r = add(api, uid(12), [{"section": "_study", "id": G1, "items": [{"id": I1, "text": "x"}]}])
    assert err(r) == (400, "bad_request")


def test_a_hidden_plan_is_404(api, graph) -> None:
    secret = graph._page_by_name("secret")
    root = graph.block(secret.id, "plan #_week_plan", n=90)
    r = add(api, root.uuid, [{"section": "_study", "id": G1, "items": [{"id": I1, "text": "x"}]}])
    assert r.status_code == 404


def test_plan_writes_are_audited(api, tmp_path, graph, plan) -> None:
    assert new_plan(api).status_code == 201
    g, i = "cccccccc-0000-4000-8000-000000000001", "cccccccc-0000-4000-8000-000000000002"
    assert add(api, plan, [{"section": "_study", "id": g, "items": [{"id": i, "text": "x"}]}]).status_code == 200
    rows = DeviceStore(tmp_path).recent_writes()
    assert [(w.endpoint, w.block_uuid, w.status) for w in rows] == [
        ("POST /plans/groups", plan, 200),
        ("POST /plans", P, 201),
    ]


def test_a_section_with_odd_characters_is_found_again_when_adding(api, graph) -> None:
    graph.page("_x:y")
    r = new_plan(api, groups=[{"section": "_x:y", "id": G1, "items": [{"id": I1, "text": "a"}]}])
    assert r.status_code == 201, r.text
    r = add(api, P, [{"section": "_x:y", "id": G2, "items": [{"id": I2, "text": "b"}]}])
    assert r.status_code == 200, r.text
    assert subtree(graph, P)[1] == [["#[[_x:y]]", [["TODO a", []], ["TODO b", []]]]]
