"""Agents overview in the App API (0.21): the registry and what each agent wrote."""

from __future__ import annotations

import datetime

import pytest
from starlette.testclient import TestClient

from mcp_server_logseq.config import WorklogCfg, load_config
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest.agents import Agents
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.reads import Reader

from rest_fake import sample_graph, uid

# Midday UTC: the same calendar day in (almost) every zone the tests may run in.
NOW = datetime.datetime(2026, 1, 15, 12, 0, tzinfo=datetime.timezone.utc)


def day(n: int) -> int:
    """The journal day `n` days before NOW's day, as Logseq's int."""
    return int((datetime.date(2026, 1, 15) - datetime.timedelta(days=n)).strftime("%Y%m%d"))


def iso(n: int) -> str:
    return (datetime.date(2026, 1, 15) - datetime.timedelta(days=n)).isoformat()


class Journal:
    """Journal days with the worklog shape `add_journal_note` writes."""

    def __init__(self, g) -> None:
        self.g = g
        self.days: dict[int, int] = {}
        self.roots: dict[int, object] = {}

    def page(self, n: int) -> int:
        d = day(n)
        if d not in self.days:
            self.days[d] = self.g.page(f"journal {d}", journal_day=d)
        return self.days[d]

    def note(self, n: int, time: str, agent: str, text: str, work: str = "acme",
             task: str | None = None, uuid: int | None = None):
        page = self.page(n)
        root = self.roots.get(n)
        if root is None:
            root = self.roots[n] = self.g.block(page, "#_worklog")
        group = self.g.block(page, f"#_work/{work}", parent=root.id)
        parent = group
        if task:
            parent = self.g.block(page, f"(({task}))", parent=group.id)
        return self.g.block(page, f"{time} {agent} {text}", parent=parent.id, n=uuid)


@pytest.fixture
def graph():
    g = sample_graph()
    g.page("_work/beta")
    g.page("_agents/claude/bot", properties={"status": "active", "tags": ["_work/acme", "claude/code"]})
    g.page("_agents/claude/helper", properties={"status": "", "tags": ["_work/Beta"]})
    g.page("_agents/codex/quiet", properties={":status": "paused"})
    g.page("_agents/claude/idle")
    g.page("_agents/claude/hush")  # blacklisted below
    g.page("_agents/claude/ghost", file=False)  # only mentioned somewhere: not registered
    g.page("_agents/claude/deep/er")  # three levels: not an agent

    j = Journal(g)
    # bot: six lines over the last days (rhythm), one on a task anchor.
    j.note(0, "09:00", "#_agents/claude/bot", "planned the day", uuid=100)
    j.note(0, "11:00", "#_agents/claude/bot", f"wrote the parser, see (({uid(1)}))", task=uid(11), uuid=101)
    j.note(1, "10:00", "#_agents/claude/bot", "reviewed the PR", uuid=102)
    j.note(2, "10:00", "#_agents/claude/bot", "fixed a test", uuid=103)
    j.note(8, "10:00", "#_agents/claude/bot", "older line", work="beta", uuid=104)
    j.note(10, "10:00", "#_agents/claude/bot", "even older line", uuid=105)
    # helper: two lines, signed with brackets once; one mentions bot (not bot's line).
    j.note(0, "10:30", "#[[_agents/claude/helper]]", "asked [[_agents/claude/bot]] about it", work="beta", uuid=110)
    j.note(3, "08:05", "#_agents/claude/helper", "set up [[Projects]]", work="beta", uuid=111)
    # quiet: last wrote 40 days ago — outside every window, still its last line.
    j.note(40, "07:15", "#_agents/codex/quiet", "the last word", uuid=120)
    # Not lines: a hidden one, one under a hidden task anchor's group stays (task null),
    # an untimed mention, a line by an unregistered page, a three-level page.
    j.note(0, "12:00", "#_agents/claude/bot", "talked about [[secret]]", uuid=130)
    j.note(1, "12:00", "#_agents/claude/bot", "worked on a hidden task", task=uid(30), uuid=131)
    g.block(j.page(0), "met #_agents/claude/bot today", n=132)
    j.note(0, "13:00", "#_agents/claude/ghost", "boo", uuid=133)
    j.note(0, "13:30", "#_agents/claude/deep/er", "too deep", uuid=134)
    j.note(0, "14:00", "#_agents/claude/hush", "hidden agent", uuid=135)
    return g


@pytest.fixture
def config():
    cfg = load_config(None)
    cfg.blacklist.pages = ["secret", "_agents/claude/hush"]
    return cfg


@pytest.fixture
def api(tmp_path, graph, config):
    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    backend = Backend(graph)
    app = build_app(store, reader_factory=lambda: Reader(backend, config, now=lambda: NOW))
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def by_id(answer: dict) -> dict:
    return {a["id"]: a for a in answer["agents"]}


def test_overview_lists_registered_visible_agents_latest_first(api):
    r = api.get("/app/v1/agents")
    assert r.status_code == 200
    ids = [a["id"] for a in r.json()["agents"]]
    # bot wrote last (11:00 today; the 12:00 line is hidden), then helper (10:30),
    # quiet (40 days ago), and idle (never) last.
    assert ids == ["claude/bot", "claude/helper", "codex/quiet", "claude/idle"]


def test_overview_summary_fields(api):
    agents = by_id(api.get("/app/v1/agents").json())
    bot = agents["claude/bot"]
    assert bot["status"] == "active"
    assert bot["projects"] == ["acme", "beta"]  # its tag first, then where it logged
    assert bot["tags"] == ["_work/acme", "claude/code"] and bot["sources"] is None
    assert bot["last_note"] == {"uuid": uid(101), "date": iso(0), "time": "11:00", "work": "acme",
                                "text": f"wrote the parser, see (({uid(1)}))"}
    # Lines at days 0,0,1,1,2,8,10 (the hidden-task line counts; its task is hidden, not
    # the line): gaps 2880, 8640, 1440, 120, 1260, 120 minutes, median (1260+1440)/2.
    assert bot["rhythm_minutes"] == 1350
    assert bot["notes_7d"] == 5
    helper = agents["claude/helper"]
    assert helper["status"] is None  # an empty property is no status
    assert helper["projects"] == ["Beta"]  # as the page names it, once
    assert helper["rhythm_minutes"] is None  # two lines: too few for a rhythm
    assert helper["last_note"]["text"] == "asked [[_agents/claude/bot]] about it"
    quiet = agents["codex/quiet"]
    assert quiet["status"] == "paused"
    assert quiet["last_note"]["date"] == iso(40) and quiet["last_note"]["text"] == "the last word"
    assert quiet["notes_7d"] == 0 and quiet["rhythm_minutes"] is None
    idle = agents["claude/idle"]
    assert idle == {"id": "claude/idle", "status": None, "projects": [], "tags": [], "sources": None,
                    "last_note": None, "rhythm_minutes": None, "notes_7d": 0}


def test_overview_resolves_refs_in_last_notes(api):
    resolved = api.get("/app/v1/agents").json()["resolved"]
    assert uid(1) in resolved and resolved[uid(1)]["text"] == "Write report"


def test_overview_reads_in_bulk(api, graph):
    graph.calls.clear()
    api.get("/app/v1/agents")
    assert not [c for c in graph.calls if c.startswith("logseq.Editor.")]  # no per-agent calls
    # taint (one blacklisted page each), registry, its first blocks, the window's lines,
    # older days, one walk-back read (quiet's last word), resolved refs
    assert graph.calls.count("logseq.DB.datascriptQuery") <= 8


def test_agent_detail_notes_newest_first_with_task(api):
    r = api.get("/app/v1/agents/claude/bot")
    assert r.status_code == 200
    body = r.json()
    assert body["agent"]["id"] == "claude/bot"
    notes = body["notes"]
    assert [n["uuid"] for n in notes] == [uid(101), uid(100), uid(131), uid(102), uid(103)]
    first = notes[0]
    assert first["task"] == {"uuid": uid(11), "text": "Fix the bug"}
    assert first["work"] == "acme" and first["time"] == "11:00" and first["date"] == iso(0)
    assert notes[1]["task"] is None
    assert notes[2]["task"] is None  # the anchor's task is on a hidden page
    assert uid(1) in body["resolved"]


def test_agent_detail_days(api):
    notes = api.get("/app/v1/agents/claude/bot?days=1").json()["notes"]
    assert [n["uuid"] for n in notes] == [uid(101), uid(100)]
    notes = api.get("/app/v1/agents/claude/bot?days=31").json()["notes"]
    assert [n["uuid"] for n in notes][-2:] == [uid(104), uid(105)]
    assert notes[-2]["work"] == "beta"
    old = api.get("/app/v1/agents/codex/quiet").json()
    assert old["notes"] == [] and old["agent"]["last_note"]["uuid"] == uid(120)


@pytest.mark.parametrize("days", ["0", "32", "x", "-1"])
def test_agent_detail_bad_days(api, days):
    r = api.get(f"/app/v1/agents/claude/bot?days={days}")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


@pytest.mark.parametrize("path", ["claude/nobody", "claude/hush", "claude/ghost", "claude/deep"])
def test_agent_detail_unknown_or_hidden(api, path):
    r = api.get(f"/app/v1/agents/{path}")
    assert r.status_code == 404


def test_agent_detail_is_case_insensitive(api):
    r = api.get("/app/v1/agents/Claude/BOT")
    assert r.status_code == 200 and r.json()["agent"]["id"] == "claude/bot"


def test_mentions_and_hidden_lines_are_not_lines(api):
    helper = api.get("/app/v1/agents/claude/helper").json()["notes"]
    assert [n["uuid"] for n in helper] == [uid(110), uid(111)]
    bot = {n["uuid"] for n in api.get("/app/v1/agents/claude/bot?days=31").json()["notes"]}
    assert uid(110) not in bot  # helper's line that mentions bot
    assert uid(130) not in bot  # it references a blacklisted page
    assert uid(132) not in bot  # untimed mention


def test_agent_exclude_hides_a_runtime(api, config):
    config.worklog = WorklogCfg(enabled=True, agent_exclude=["codex"])
    assert "codex/quiet" not in by_id(api.get("/app/v1/agents").json())
    assert api.get("/app/v1/agents/codex/quiet").status_code == 404


def test_backend_without_graph_is_an_error(api, graph):
    graph.null_on = "logseq.DB.datascriptQuery"
    r = api.get("/app/v1/agents")
    assert r.status_code == 502


def test_rhythm_median():
    lines = [{"date": "2026-01-01", "time": t} for t in ("10:00", "10:10", "10:40", "11:40", "13:40")]
    assert Agents._rhythm(lines) == 45  # gaps 10, 30, 60, 120
    assert Agents._rhythm(lines[:4]) is None


def test_requires_auth(tmp_path, graph, config):
    app = build_app(DeviceStore(tmp_path), reader_factory=lambda: Reader(Backend(graph), config, now=lambda: NOW))
    r = TestClient(app).get("/app/v1/agents")
    assert r.status_code == 401


# -- review fixes ---------------------------------------------------------------


def test_a_mention_inside_the_window_does_not_hide_an_old_last_word(api, graph):
    # helper names quiet in a timed line yesterday: that day holds no line of quiet's.
    Journal(graph).note(1, "15:00", "#_agents/claude/helper", "handed over to [[_agents/codex/quiet]]", uuid=300)
    quiet = by_id(api.get("/app/v1/agents").json())["codex/quiet"]
    assert quiet["last_note"]["date"] == iso(40) and quiet["last_note"]["text"] == "the last word"


def test_a_hidden_line_on_a_newer_old_day_falls_back_to_the_visible_one(api, graph):
    Journal(graph).note(30, "15:00", "#_agents/codex/quiet", "about [[secret]]", uuid=301)
    quiet = by_id(api.get("/app/v1/agents").json())["codex/quiet"]
    assert quiet["last_note"]["text"] == "the last word"


def test_walking_back_is_bounded(api, graph):
    from mcp_server_logseq.rest.agents import WALK_ROUNDS, WALK_STEP
    graph.page("_agents/claude/named")
    j = Journal(graph)
    for n in range(20, 20 + WALK_STEP * WALK_ROUNDS + 5):  # only ever mentioned, never signed
        j.note(n, "10:00", "#_agents/claude/helper", "pinged [[_agents/claude/named]]", uuid=600 + n)
    graph.calls.clear()
    named = by_id(api.get("/app/v1/agents").json())["claude/named"]
    assert named["last_note"] is None
    assert graph.calls.count("logseq.DB.datascriptQuery") <= 7 + WALK_ROUNDS


def test_status_naming_a_hidden_page_is_dropped(api, graph):
    graph.page("_agents/claude/leaky", properties={"status": ["secret/plan"], "tags": ["_work/acme"]})
    leaky = by_id(api.get("/app/v1/agents").json())["claude/leaky"]
    assert leaky["status"] is None and leaky["projects"] == ["acme"]


def test_a_burst_in_one_minute_is_every_minute_and_the_later_block_is_last(api, graph):
    graph.page("_agents/claude/fast")
    j = Journal(graph)
    for i in range(5):
        j.note(0, "09:00", "#_agents/claude/fast", f"line {i}", uuid=400 + i)
    fast = by_id(api.get("/app/v1/agents").json())["claude/fast"]
    assert fast["rhythm_minutes"] == 1
    assert fast["last_note"]["text"] == "line 4"
    notes = api.get("/app/v1/agents/claude/fast").json()["notes"]
    assert [n["text"] for n in notes] == [f"line {i}" for i in (4, 3, 2, 1, 0)]


def test_a_project_slug_with_a_space(api, graph):
    Journal(graph).note(0, "16:00", "#_agents/claude/bot", "spaced", work="my proj", uuid=500)
    notes = api.get("/app/v1/agents/claude/bot").json()["notes"]
    assert [(n["text"], n["work"]) for n in notes if n["text"] == "spaced"] == [("spaced", "my proj")]


def test_excluded_projects_are_not_listed_from_lines(tmp_path, graph, config):
    config.worklog = WorklogCfg(exclude=["beta"])
    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    app = build_app(store, reader_factory=lambda: Reader(Backend(graph), config, now=lambda: NOW))
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    bot = by_id(client.get("/app/v1/agents").json())["claude/bot"]
    assert "beta" not in bot["projects"]


# -- POST /agents (0.22) ---------------------------------------------------------------


@pytest.fixture
def wapi(tmp_path, graph, config):
    from mcp_server_logseq.rest.writes import Writer

    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    backend = Backend(graph)
    app = build_app(store, reader_factory=lambda: Reader(backend, config, now=lambda: NOW),
                    writer_factory=lambda: Writer(backend, config, now=lambda: NOW, settle=0))
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    return client, store


def test_create_an_agent_like_the_owners_own_pages(wapi, graph):
    client, store = wapi
    r = client.post("/app/v1/agents", json={"runtime": "claude", "name": "new-bot",
                                            "tags": ["_work/acme", "projects", "PROJECTS"]})
    assert r.status_code == 201, r.text
    agent = r.json()["agent"]
    assert agent == {"id": "claude/new-bot", "status": "active", "projects": ["acme"],
                     "tags": ["_work/acme", "Projects"], "sources": None, "last_note": None,
                     "rhythm_minutes": None, "notes_7d": 0}
    # One createPage: the properties go on the page and into its first block.
    creates = [a for m, a in graph.writes if m == "logseq.Editor.createPage"]
    assert creates == [["_agents/claude/new-bot",
                        {"page_type": "#_Object", "tags": ["_work/acme", "Projects"], "sources": "",
                         "status": "active"},
                        {"redirect": False, "createFirstBlock": False}]]
    assert graph.page_contents("_agents/claude/new-bot") == [
        "page_type:: #_Object\ntags:: [[_work/acme]], [[Projects]]\nsources:: \nstatus:: active"]
    # The registry and the MCP tools see it now.
    assert "claude/new-bot" in by_id(client.get("/app/v1/agents").json())
    assert [(w.endpoint, w.status, w.block_uuid) for w in store.recent_writes()][:1] == [("POST /agents", 201, None)]


def test_a_resend_answers_200_and_writes_nothing(wapi, graph):
    client, _ = wapi
    body = {"runtime": "claude", "name": "new-bot", "tags": ["Projects"], "status": "paused", "sources": "the wiki"}
    first = client.post("/app/v1/agents", json=body)
    assert first.status_code == 201
    assert first.json()["agent"]["status"] == "paused" and first.json()["agent"]["sources"] == "the wiki"
    writes = len(graph.writes)
    again = client.post("/app/v1/agents", json=body)
    assert again.status_code == 200 and again.json() == first.json()
    assert len(graph.writes) == writes


def test_a_taken_name_is_409_with_the_agent_there(wapi):
    client, _ = wapi
    r = client.post("/app/v1/agents", json={"runtime": "claude", "name": "bot", "tags": ["Projects"]})
    assert r.status_code == 409
    body = r.json()
    assert body["error"]["code"] == "agent_exists"
    assert body["agent"]["id"] == "claude/bot" and body["agent"]["tags"] == ["_work/acme", "claude/code"]


def test_a_page_that_is_no_agent_is_409_without_one(wapi):
    client, _ = wapi
    # Mentioned somewhere, so Logseq has the page; createPage would leave it as it is.
    r = client.post("/app/v1/agents", json={"runtime": "claude", "name": "ghost"})
    assert r.status_code == 409 and r.json()["agent"] is None
    assert r.json()["error"]["code"] == "page_referenced"
    # Whatever is asked for (empty status, no tags): never taken for "ours, not written yet".
    r = client.post("/app/v1/agents", json={"runtime": "claude", "name": "ghost", "status": ""})
    assert r.status_code == 409 and r.json()["error"]["code"] == "page_referenced"


@pytest.mark.parametrize("field,value", [
    ("runtime", "Claude"), ("name", "two words"), ("name", "a/b"), ("name", ""), ("name", "-x"),
    ("name", "x" * 65), ("runtime", None),
])
def test_bad_names(wapi, field, value):
    client, _ = wapi
    body = {"runtime": "claude", "name": "ok"}
    body[field] = value
    r = client.post("/app/v1/agents", json=body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_name"


@pytest.mark.parametrize("body", [
    {"tags": "Projects"}, {"tags": ["a, b"]}, {"tags": ["[[Projects]]"]}, {"tags": [""]},
    {"tags": ["p"] * 31}, {"status": "two words"}, {"status": "x" * 41}, {"sources": "a\nb"},
    {"sources": "x" * 501}, {"extra": 1},
])
def test_bad_fields(wapi, body):
    client, _ = wapi
    r = client.post("/app/v1/agents", json={"runtime": "claude", "name": "ok", **body})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


def test_tags_must_be_existing_visible_pages(wapi, graph):
    client, _ = wapi
    r = client.post("/app/v1/agents", json={"runtime": "claude", "name": "ok", "tags": ["No such page"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "unknown_page"
    assert client.post("/app/v1/agents", json={"runtime": "claude", "name": "ok",
                                               "tags": ["secret"]}).status_code == 404
    r = client.post("/app/v1/agents", json={"runtime": "claude", "name": "ok", "sources": "see [[secret]]"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "hidden_ref"
    assert not [m for m, _ in graph.writes if m == "logseq.Editor.createPage"]


def test_a_hidden_or_excluded_name_is_refused(wapi, config):
    client, _ = wapi
    assert client.post("/app/v1/agents", json={"runtime": "claude", "name": "hush"}).status_code == 404
    config.worklog = WorklogCfg(agent_exclude=["retired"])
    r = client.post("/app/v1/agents", json={"runtime": "retired", "name": "x"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_name"


def test_the_registry_catching_up_after_the_file_write(wapi, graph):
    client, _ = wapi
    graph.file_lag = 2  # two registry reads before Logseq has written the page's file
    r = client.post("/app/v1/agents", json={"runtime": "codex", "name": "late"})
    assert r.status_code == 201 and r.json()["agent"]["id"] == "codex/late"


def test_a_page_never_registered_is_a_502_and_the_resend_finishes(wapi, graph):
    client, _ = wapi
    graph.file_lag = 100
    r = client.post("/app/v1/agents", json={"runtime": "codex", "name": "slow"})
    assert r.status_code == 502
    graph.file_lag = 0
    for pid in list(graph._file_due):  # the file is written meanwhile
        graph.pages[pid].file = True
    graph._file_due.clear()
    again = client.post("/app/v1/agents", json={"runtime": "codex", "name": "slow"})
    assert again.status_code == 200 and again.json()["agent"]["id"] == "codex/slow"


def test_a_dropped_write_is_a_502(wapi, graph):
    client, _ = wapi
    graph.drop_writes = True
    assert client.post("/app/v1/agents", json={"runtime": "codex", "name": "lost"}).status_code == 502


def test_sources_naming_a_hidden_page_is_not_shown(api, graph):
    graph.page("_agents/claude/src", properties={"tags": ["Projects"], "sources": ["secret", "Notes"]})
    graph.page("_agents/claude/src2", properties={"sources": "the wiki, [[Notes]]"})
    agents = by_id(api.get("/app/v1/agents").json())
    assert agents["claude/src"]["sources"] is None
    assert agents["claude/src2"]["sources"] == "the wiki, [[Notes]]"
    assert agents["claude/src"]["tags"] == ["Projects"]


def test_tags_written_as_text_are_read_as_page_names(api, graph):
    graph.page("_agents/claude/text", properties={"tags": "#_work/acme, [[Notes]], #[[Big Page]], [[secret]]"})
    agent = by_id(api.get("/app/v1/agents").json())["claude/text"]
    assert agent["tags"] == ["_work/acme", "Notes", "Big Page"] and agent["projects"] == ["acme"]


# -- creating: review fixes ---------------------------------------------------------


def test_status_and_sources_are_read_as_written(api, graph):
    # Logseq's parsed value of `sources:: see [[Projects]] and notes` is just the ref; the
    # first block keeps the text — that is what an app copies.
    pid = graph.page("_agents/claude/wordy", properties={"tags": ["_work/acme"], "sources": ["Projects"],
                                                         "status": ["on hold"]})
    graph.block(pid, "page_type:: #_Object\ntags:: #_work/acme\nsources:: see [[Projects]] and notes\n"
                     "status:: on hold", pre_block=True)
    wordy = by_id(api.get("/app/v1/agents").json())["claude/wordy"]
    assert wordy["sources"] == "see [[Projects]] and notes" and wordy["status"] == "on hold"
    assert wordy["tags"] == ["_work/acme"] and wordy["projects"] == ["acme"]


def test_a_resend_after_a_reindex_is_still_200(wapi, graph):
    client, _ = wapi
    body = {"runtime": "claude", "name": "linked", "tags": ["Projects"], "sources": "[[Projects]]"}
    assert client.post("/app/v1/agents", json=body).status_code == 201
    # A re-index turns the page property into the parsed refs; the first block keeps the text.
    page = next(p for p in graph.pages.values() if p.name == "_agents/claude/linked")
    page.properties = {**page.properties, "sources": ["Projects"]}
    again = client.post("/app/v1/agents", json=body)
    assert again.status_code == 200 and again.json()["agent"]["sources"] == "[[Projects]]"


def test_sources_that_leak_hidden_text_are_refused_before_writing(wapi, graph, config):
    client, _ = wapi
    hidden = graph.page("secret")
    graph.block(hidden, "the launch code is swordfish-42")
    r = client.post("/app/v1/agents", json={"runtime": "claude", "name": "leaky",
                                            "sources": "the launch code is swordfish-42"})
    assert r.status_code == 404
    assert not [m for m, _ in graph.writes if m == "logseq.Editor.createPage"]
