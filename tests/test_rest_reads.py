"""App API reads over a fake Logseq: shapes, blacklist, filters, errors."""

from __future__ import annotations

import datetime

import httpx
import pytest
from starlette.testclient import TestClient

from mcp_server_logseq.client import LogseqError
from mcp_server_logseq.config import CompiledQuery, load_config
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.reads import Reader

from rest_fake import sample_graph, uid

NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
BLOCK_KEYS = {"uuid", "content", "text", "marker", "priority", "scheduled", "deadline",
              "repeats", "refs", "properties", "redacted", "children"}


def _query(name: str, marker: str) -> CompiledQuery:
    return CompiledQuery(
        name=name, description="", kind="datalog",
        query=f"[:find (pull ?b [*]) :where [?b :block/marker ?m] ;fake-marker {marker}]",
        rules=None, inputs=[], register_as_tool=True, resolve_block_refs=None,
    )


@pytest.fixture
def graph():
    return sample_graph()


@pytest.fixture
def config():
    cfg = load_config(None)
    cfg.blacklist.pages = ["secret"]
    cfg.queries = {"now": _query("now", "NOW"), "week_plan": _query("week_plan", "PLAN")}
    return cfg


@pytest.fixture
def api(tmp_path, graph, config):
    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    app = build_app(store, reader_factory=lambda: Reader(Backend(graph), config, now=lambda: NOW))
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def get(api, path: str, **params):
    r = api.get(path, params=params)
    return r.status_code, r.json()


def walk(blocks):
    for b in blocks:
        yield b
        yield from walk(b["children"])


# -- pages ---------------------------------------------------------------------


def test_a_page_comes_as_stable_typed_blocks(api) -> None:
    status, page = get(api, "/app/v1/pages/Projects")
    assert status == 200
    assert set(page) == {"name", "journal_day", "properties", "blocks", "resolved"}
    assert page["name"] == "Projects" and page["journal_day"] is None
    first = page["blocks"][0]
    assert set(first) == BLOCK_KEYS
    assert first == {
        "uuid": uid(1),
        "content": "TODO [#A] Write report\nSCHEDULED: <2026-01-05 Mon .+1w>",
        "text": "Write report",
        "marker": "TODO", "priority": "A",
        "scheduled": "2026-01-05", "deadline": None, "repeats": True,
        "refs": {"pages": [], "tags": [], "blocks": []},
        "properties": {}, "redacted": False, "children": [],
    }


def test_page_properties_come_from_the_pre_block_which_is_not_a_block(api) -> None:
    _, page = get(api, "/app/v1/pages/Notes")
    assert page["properties"] == {"type": "note", "tags": "demo"}
    assert uid(20) not in [b["uuid"] for b in page["blocks"]]
    card = page["blocks"][0]
    assert card["text"] == "What is 2+2? #card"
    assert card["properties"] == {
        "card-repeats": "1", "card-next-schedule": "2025-12-01T00:00:00.000Z",
    }
    assert card["refs"]["tags"] == ["card"]


def test_a_date_reads_that_days_journal(api) -> None:
    status, page = get(api, "/app/v1/pages/2026-01-02")
    assert status == 200
    assert page["name"] == "Jan 2nd, 2026" and page["journal_day"] == "2026-01-02"
    assert get(api, "/app/v1/pages/2026-01-09")[0] == 404
    status, body = get(api, "/app/v1/pages/2026-02-30")
    assert status == 400 and body["error"]["code"] == "bad_request"


def test_namespaced_pages_work_with_a_slash_or_an_encoded_slash(api) -> None:
    assert get(api, "/app/v1/pages/_work/acme")[1]["name"] == "_work/acme"
    assert get(api, "/app/v1/pages/_work%2Facme")[1]["name"] == "_work/acme"


def test_a_block_mentioning_a_hidden_page_is_a_placeholder_with_no_content(api) -> None:
    _, page = get(api, "/app/v1/pages/2026-01-02")
    hidden = next(b for b in page["blocks"] if b["uuid"] == uid(13))
    assert hidden["redacted"] is True
    assert hidden["content"] == "" and hidden["text"] == "<excluded block>"
    assert hidden["children"] == []
    assert set(hidden) == BLOCK_KEYS
    texts = " ".join(b["content"] + b["text"] for b in walk(page["blocks"]))
    assert "secret" not in texts.replace(f"(({uid(30)}))", "") and "hidden" not in texts


def test_resolved_renders_refs_but_leaves_out_hidden_and_missing_ones(api) -> None:
    _, page = get(api, "/app/v1/pages/2026-01-02")
    assert page["resolved"] == {
        uid(1): {"text": "Write report", "marker": "TODO", "page": "Projects"},
    }


@pytest.mark.parametrize("name", ["secret", "Secret", "secret/sub", "No such page", " "])
def test_hidden_and_missing_pages_are_404(api, name) -> None:
    status, body = get(api, f"/app/v1/pages/{name}")
    assert status == 404
    assert body == {"error": {"code": "not_found", "message": "no such page or block"}}


# -- blocks --------------------------------------------------------------------


def test_a_block_comes_with_its_page_and_path(api) -> None:
    status, body = get(api, f"/app/v1/blocks/{uid(11)}")
    assert status == 200
    assert body["page"] == "Jan 2nd, 2026"
    assert body["path"] == [{"uuid": uid(10), "text": "#_work/acme"}]
    assert body["block"]["text"] == "Fix the bug" and body["block"]["deadline"] == "2026-01-03"
    assert body["resolved"] == {}


def test_a_top_level_block_has_an_empty_path_and_keeps_its_children(api) -> None:
    _, body = get(api, f"/app/v1/blocks/{uid(10)}")
    assert body["path"] == []
    assert [c["uuid"] for c in body["block"]["children"]] == [uid(11)]


@pytest.mark.parametrize("n", [13, 14, 30, 77])
def test_hidden_tainted_and_missing_blocks_are_404(api, n) -> None:
    assert get(api, f"/app/v1/blocks/{uid(n)}")[0] == 404


def test_a_malformed_uuid_is_400(api) -> None:
    assert get(api, "/app/v1/blocks/not-a-uuid")[0] == 400


# -- search --------------------------------------------------------------------


def test_search_finds_blocks_case_insensitively(api) -> None:
    status, body = get(api, "/app/v1/search", q="MILK")
    assert status == 200
    assert [(h["block"]["uuid"], h["page"], h["journal_day"]) for h in body["hits"]] == [
        (uid(12), "Jan 2nd, 2026", "2026-01-02"),
    ]
    assert body["hits"][0]["block"]["children"] == []


def test_search_never_returns_hidden_blocks(api) -> None:
    assert get(api, "/app/v1/search", q="secret")[1]["hits"] == []
    assert get(api, "/app/v1/search", q="hidden block")[1]["hits"] == []


def test_search_treats_the_query_as_text_not_a_regex(api) -> None:
    assert get(api, "/app/v1/search", q="2+2?")[1]["hits"][0]["block"]["uuid"] == uid(21)


def test_search_puts_newest_journals_first_and_respects_limit(api) -> None:
    hits = get(api, "/app/v1/search", q="TODO")[1]["hits"]
    assert hits[0]["journal_day"] == "2026-01-02"
    assert [h["journal_day"] for h in hits][-1] is None
    assert len(get(api, "/app/v1/search", q="TODO", limit="1")[1]["hits"]) == 1


@pytest.mark.parametrize("params", [{}, {"q": " "}, {"q": "a"}, {"q": "x" * 201},
                                    {"q": "ab", "limit": "0"}, {"q": "ab", "limit": "201"},
                                    {"q": "ab", "limit": "ten"}])
def test_bad_search_parameters_are_400(api, params) -> None:
    assert get(api, "/app/v1/search", **params)[0] == 400


# -- page names ----------------------------------------------------------------


def _names(api, **params) -> list[str]:
    status, body = get(api, "/app/v1/pages", **params)
    assert status == 200
    return [p["name"] for p in body["pages"]]


def test_pages_match_names_case_insensitively(api) -> None:
    status, body = get(api, "/app/v1/pages", q="NOTE")
    assert status == 200
    assert body == {"pages": [{"name": "Notes", "journal_day": None}]}


def test_pages_rank_exact_then_prefix_then_word_then_the_rest(graph, api) -> None:
    for name in ("Acme ideas", "Old acme", "Pacme", "acme"):
        graph.page(name)
    assert _names(api, q="acme") == ["acme", "Acme ideas", "Old acme", "_work/acme", "Pacme"]


def test_pages_put_journals_after_pages_and_carry_their_day(graph, api) -> None:
    graph.page("Jan notes")
    status, body = get(api, "/app/v1/pages", q="jan")
    assert body["pages"] == [
        {"name": "Jan notes", "journal_day": None},
        {"name": "Jan 2nd, 2026", "journal_day": "2026-01-02"},
    ]


def test_pages_match_cyrillic_and_text_not_a_regex(graph, api) -> None:
    graph.page("Проект Альфа")
    graph.page("c++ (notes)")
    assert _names(api, q="альф") == ["Проект Альфа"]
    assert _names(api, q="c++ (") == ["c++ (notes)"]


def test_pages_never_name_hidden_pages(graph, api) -> None:
    graph.page("secret/inner")
    assert _names(api, q="secret") == []
    assert _names(api, q="inner") == []


def test_pages_respect_limit(api) -> None:
    assert len(_names(api, q="o")) > 1
    assert len(_names(api, q="o", limit="1")) == 1


@pytest.mark.parametrize("params", [{}, {"q": " "}, {"q": "x" * 201},
                                    {"q": "a", "limit": "0"}, {"q": "a", "limit": "101"},
                                    {"q": "a", "limit": "ten"}])
def test_bad_pages_parameters_are_400(api, params) -> None:
    assert get(api, "/app/v1/pages", **params)[0] == 400


def test_a_page_still_opens_by_name_next_to_the_name_search(api) -> None:
    assert get(api, "/app/v1/pages/Notes")[0] == 200


# -- tasks ---------------------------------------------------------------------


def ids(body) -> list[str]:
    return [t["uuid"] for t in body["tasks"]]


def test_open_tasks_by_default_sorted_by_priority_then_date(api) -> None:
    status, body = get(api, "/app/v1/tasks")
    assert status == 200
    assert ids(body) == [uid(1), uid(12), uid(11), uid(16)]
    fix = body["tasks"][2]
    assert fix["page"] == "Jan 2nd, 2026" and fix["journal_day"] == "2026-01-02"
    assert fix["children"] == []
    assert set(fix) == BLOCK_KEYS | {"page", "journal_day", "area", "project", "category"}


def test_tasks_filter_by_area_and_project(api) -> None:
    assert ids(get(api, "/app/v1/tasks", area="work")[1]) == [uid(11)]
    assert ids(get(api, "/app/v1/tasks", area="personal")[1]) == [uid(1), uid(12), uid(16)]
    assert ids(get(api, "/app/v1/tasks", project="acme")[1]) == [uid(11)]
    assert ids(get(api, "/app/v1/tasks", project="other")[1]) == []


def test_tasks_carry_their_area_and_project(api) -> None:
    by_id = {t["uuid"]: t for t in get(api, "/app/v1/tasks")[1]["tasks"]}
    assert (by_id[uid(11)]["area"], by_id[uid(11)]["project"]) == ("work", "acme")
    assert {(by_id[u]["area"], by_id[u]["project"]) for u in (uid(1), uid(12), uid(16))} == {("personal", None)}


def test_personal_tasks_carry_the_owners_category_tag(api, graph) -> None:
    tasks = graph.page("Tasks")
    health = graph.block(tasks, "#_life/health", n=70)
    graph.block(tasks, "TODO walk", parent=health.id, n=71)
    plan = graph.block(tasks, "plan #_week_plan", n=72)
    study = graph.block(tasks, "#_study", parent=plan.id, n=73)
    graph.block(tasks, "TODO learn rust", parent=study.id, n=74)
    both = graph.block(tasks, "#_study #_life", n=77)
    graph.block(tasks, "TODO two tags", parent=both.id, n=78)
    agents = graph.block(tasks, "#_agents/claude/x #_worklog", n=75)
    graph.block(tasks, "TODO agent chore", parent=agents.id, n=76)
    by_id = {t["uuid"]: t for t in get(api, "/app/v1/tasks")[1]["tasks"]}
    assert by_id[uid(71)]["category"] == "life"
    assert by_id[uid(74)]["category"] == "study"  # the week plan tag is not a category
    assert by_id[uid(76)]["category"] is None  # nor are the agents' and worklog tags
    assert by_id[uid(78)]["category"] == "life"  # several: the first alphabetically
    assert by_id[uid(12)]["category"] is None
    assert by_id[uid(11)]["category"] is None  # work tasks have a project instead


def test_tasks_filter_by_marker_and_priority(api) -> None:
    assert ids(get(api, "/app/v1/tasks", marker="DONE")[1]) == [uid(2)]
    assert ids(get(api, "/app/v1/tasks", marker="todo,now")[1]) == [uid(1), uid(12), uid(11), uid(16)]
    assert ids(get(api, "/app/v1/tasks", priority="b")[1]) == [uid(12)]


def test_tasks_on_hidden_pages_or_under_hidden_blocks_are_left_out(api) -> None:
    every = ids(get(api, "/app/v1/tasks", marker="TODO,DOING,NOW,DONE")[1])
    assert uid(14) not in every and uid(30) not in every


@pytest.mark.parametrize("params", [{"marker": "FOO"}, {"priority": "Z"}, {"area": "home"}])
def test_bad_task_filters_are_400(api, params) -> None:
    assert get(api, "/app/v1/tasks", **params)[0] == 400


# -- today ---------------------------------------------------------------------


def test_today_gathers_journal_queries_and_due_cards(api) -> None:
    status, body = get(api, "/app/v1/today", date="2026-01-02")
    assert status == 200
    assert set(body) == {"date", "journal", "week_plan", "plans", "now", "cards_due", "resolved"}
    assert body["date"] == "2026-01-02"
    assert body["journal"]["name"] == "Jan 2nd, 2026"
    assert [t["uuid"] for t in body["now"]] == [uid(16)]
    assert [t["uuid"] for t in body["week_plan"]] == [uid(16)]
    # 21: past schedule; 23: never reviewed. 22 is due in 2027; 31 is on a hidden page.
    assert body["cards_due"] == 2


def _plan_graph(g) -> None:
    """A week plan on Jan 1st: groups of inline tasks and ((refs)) to tasks elsewhere."""
    journal = g.page("Jan 1st, 2026", journal_day=20260101)
    tasks = g.page("Tasks")
    g.block(tasks, "TODO [#A] Ship the thing", n=40)
    g.block(tasks, "LATER read paper", n=41)
    g.block(tasks, "just a note", n=42)
    root = g.block(journal, "plan for week #_week_plan", n=50)
    work = g.block(journal, "#_work/acme", parent=root.id, n=51)
    g.block(journal, f"(({uid(40)}))", parent=work.id, n=52)
    g.block(journal, "TODO [#B] inline plan task", parent=work.id, n=53)
    g.block(journal, "a plain note in the plan", parent=work.id, n=54)
    study = g.block(journal, "#_study", parent=root.id, n=55)
    g.block(journal, f"(({uid(41)}))", parent=study.id, n=56)
    g.block(journal, f"(({uid(42)}))", parent=study.id, n=57)  # not a task
    g.block(journal, f"(({uid(30)}))", parent=study.id, n=58)  # a task on a hidden page
    life = g.block(journal, "#_life", parent=root.id, n=59)
    g.block(journal, f"(({uid(30)}))", parent=life.id, n=60)  # only hidden: no group
    g.block(journal, "DOING loose task", parent=root.id, n=61)
    g.block(journal, f"(({uid(40).upper()}))\nid:: {uid(63)}", parent=study.id, n=63)  # upper case, with id::
    hidden = g.block(journal, "#_work/acme about [[secret]]", parent=root.id, n=64)  # tainted group
    g.block(journal, "TODO under a hidden group", parent=hidden.id, n=65)


@pytest.fixture
def plan_api(api, graph, config):
    _plan_graph(graph)
    config.queries["week_plan"] = CompiledQuery(
        name="week_plan", description="", kind="datalog",
        query="[:find (pull ?b [*]) :where ;fake-plan]",
        rules=None, inputs=[], register_as_tool=True, resolve_block_refs=None,
    )
    return api


def test_today_has_the_week_plan_in_groups_with_ref_tasks_resolved(plan_api) -> None:
    body = get(plan_api, "/app/v1/today", date="2026-01-02")[1]
    [plan] = body["plans"]
    assert (plan["uuid"], plan["page"], plan["journal_day"]) == (uid(50), "Jan 1st, 2026", "2026-01-01")
    assert [(i["uuid"], i["task"]["uuid"]) for i in plan["items"]] == [(uid(61), uid(61))]
    assert [g["text"] for g in plan["groups"]] == ["#_work/acme", "#_study"]
    work, study = plan["groups"]
    assert work["tags"] == ["_work/acme"]
    assert [(i["uuid"], i["task"]["uuid"]) for i in work["items"]] == [(uid(52), uid(40)), (uid(53), uid(53))]
    ref = work["items"][0]["task"]
    assert (ref["marker"], ref["priority"], ref["text"], ref["page"]) == ("TODO", "A", "Ship the thing", "Tasks")
    inline = work["items"][1]["task"]
    assert set(inline) == BLOCK_KEYS | {"page", "journal_day"}
    assert (inline["page"], inline["journal_day"]) == ("Jan 1st, 2026", "2026-01-01")
    assert [(i["uuid"], i["task"]["uuid"]) for i in study["items"]] == [(uid(56), uid(41)), (uid(63), uid(40))]
    assert uid(65) not in str(body["plans"])
    # The old flat list stays as it was: only the plan's own tasks.
    assert {t["uuid"] for t in body["week_plan"]} == {uid(53), uid(61)}


def test_a_later_mention_of_the_tag_does_not_hide_the_plan(plan_api, graph) -> None:
    jan2 = next(p.id for p in graph.pages.values() if p.name == "Jan 2nd, 2026")
    graph.block(jan2, "remember to update [[_week_plan]]", n=80)
    [plan] = get(plan_api, "/app/v1/today", date="2026-01-02")[1]["plans"]
    assert plan["uuid"] == uid(50)


def test_a_plan_line_that_is_a_task_is_its_own_item(plan_api, graph) -> None:
    day = graph.page("Jan 5th, 2026", journal_day=20260105)
    root = graph.block(day, "TODO [#A] the one thing this week #_week_plan", n=81)
    graph.block(day, "TODO a step of it", parent=root.id, n=82)
    [plan] = get(plan_api, "/app/v1/today", date="2026-01-05")[1]["plans"]
    assert [i["task"]["uuid"] for i in plan["items"]] == [uid(81), uid(82)] and plan["groups"] == []


def test_a_hidden_plan_day_or_no_query_means_no_plans(plan_api, config) -> None:
    config.blacklist.pages = ["secret", "Jan 1st, 2026"]
    assert get(plan_api, "/app/v1/today", date="2026-01-02")[1]["plans"] == []
    config.blacklist.pages = ["secret"]
    del config.queries["week_plan"]
    assert get(plan_api, "/app/v1/today", date="2026-01-02")[1]["plans"] == []


def test_today_without_a_journal_or_queries(api, config) -> None:
    config.queries = {}
    _, body = get(api, "/app/v1/today", date="2026-01-03")
    assert body["journal"] is None and body["week_plan"] == [] and body["plans"] == []
    # 0.27: the default plan — DOING/NOW tasks, and what is coming up soon
    assert [t["text"] for t in body["now"]] == ["Plan the day #plan"]
    assert "soon" in body


def test_today_defaults_to_the_server_date(api) -> None:
    assert get(api, "/app/v1/today")[1]["date"] == datetime.date.today().isoformat()


# -- errors --------------------------------------------------------------------


def test_refs_resolve_two_hops_deep_but_never_into_hidden_or_broken_ones(api) -> None:
    _, page = get(api, "/app/v1/pages/Notes")
    assert set(page["resolved"]) == {uid(21), uid(26)}
    chain = next(b for b in page["blocks"] if b["uuid"] == uid(25))
    assert chain["refs"]["blocks"] == [uid(26)]  # the malformed ((---…)) is not a ref


def test_a_block_under_an_ancestor_that_hides_text_is_404(api) -> None:
    """Logseq made no ref from `[[secret]]` in inline code, so the child is not
    tainted; the ancestor check still refuses to show it with its breadcrumb."""
    _, page = get(api, "/app/v1/pages/Notes")
    coded = next(b for b in page["blocks"] if b["uuid"] == uid(27))
    assert coded["redacted"] is True
    assert get(api, f"/app/v1/blocks/{uid(28)}")[0] == 404


def test_a_query_that_pulls_no_page_still_gets_page_checked(api, config) -> None:
    config.queries["now"] = CompiledQuery(
        name="now", description="", kind="datalog",
        query="[:find (pull ?b [:block/uuid :block/content]) :where ;fake-nopage NOW]",
        rules=None, inputs=[], register_as_tool=True, resolve_block_refs=None,
    )
    now = get(api, "/app/v1/today", date="2026-01-02")[1]["now"]
    assert [(t["uuid"], t["page"]) for t in now] == [(uid(16), "Jan 2nd, 2026")]


def test_a_blacklisted_journal_is_null_in_today(api, config) -> None:
    config.blacklist.pages = ["secret", "Jan 2nd, 2026"]
    body = get(api, "/app/v1/today", date="2026-01-02")[1]
    assert body["journal"] is None
    assert body["now"] == [] and body["week_plan"] == []


def test_a_null_answer_to_the_blacklist_query_is_502(api, graph) -> None:
    graph.null_on = "logseq.DB.datascriptQuery"
    for path in ("/app/v1/pages/Projects", "/app/v1/tasks", "/app/v1/search?q=milk"):
        assert api.get(path).status_code == 502


def test_a_malformed_blacklist_answer_is_502(api, graph) -> None:
    real = graph._query
    graph._query = lambda dq: ["junk"] if "path-refs ?p] [?b :block/uuid" in dq else real(dq)
    assert get(api, "/app/v1/pages/Projects")[0] == 502


def test_reads_need_a_token(api) -> None:
    del api.headers["Authorization"]
    for path in ("/app/v1/today", "/app/v1/pages/Projects", f"/app/v1/blocks/{uid(1)}",
                 "/app/v1/search?q=a", "/app/v1/tasks"):
        assert api.get(path).status_code == 401


def test_an_error_answer_from_logseq_is_502_not_an_empty_result(api, graph) -> None:
    graph.fail_on = "logseq.Editor.getPageBlocksTree"
    status, body = get(api, "/app/v1/pages/Projects")
    assert status == 502 and body["error"]["code"] == "backend_error"


def test_a_failing_blacklist_query_fails_the_read_instead_of_leaking(api, graph) -> None:
    graph.fail_on = "logseq.DB.datascriptQuery"
    assert get(api, "/app/v1/pages/Projects")[0] == 502


def test_logseq_down_is_503(tmp_path, config) -> None:
    class Down:
        async def call(self, method, args=None):
            try:
                raise httpx.ConnectError("refused")
            except httpx.ConnectError as exc:
                raise LogseqError(f"network error calling {method}: {exc}") from exc

    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    app = build_app(store, reader_factory=lambda: Reader(Backend(Down()), config))
    r = TestClient(app).get("/app/v1/tasks", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "backend_down"


def test_the_default_reader_uses_the_running_servers_client_and_config(tmp_path, graph, config, monkeypatch) -> None:
    """Without a factory the app reads through the MCP server's own client and config."""
    from mcp_server_logseq import server

    monkeypatch.setattr(server, "app_config", config)
    monkeypatch.setattr(server, "_client", graph)
    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    r = TestClient(build_app(store)).get("/app/v1/tasks", params={"area": "work"},
                                          headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert [t["uuid"] for t in r.json()["tasks"]] == [uid(11)]
