"""App API writes over a fake Logseq: idempotency, conflicts, blacklist, read-back, audit."""

from __future__ import annotations

import asyncio
import datetime

import httpx
import pytest
from starlette.testclient import TestClient

from mcp_server_logseq import server
from mcp_server_logseq.client import LogseqError
from mcp_server_logseq.config import load_config
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.reads import Reader
from mcp_server_logseq.rest.writes import Writer
from mcp_server_logseq.writelock import write_lock

from rest_fake import sample_graph, uid

NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
NEW = "11111111-2222-4333-8444-555555555555"
NEW2 = "11111111-2222-4333-8444-666666666666"
JOURNAL = "Jan 2nd, 2026"


@pytest.fixture
def graph():
    return sample_graph()


@pytest.fixture
def config():
    cfg = load_config(None)
    cfg.blacklist.pages = ["secret"]
    return cfg


@pytest.fixture
def store(tmp_path):
    return DeviceStore(tmp_path)


@pytest.fixture
def api(store, graph, config):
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


def journal(api, **body):
    body = {"client_id": NEW, "date": "2026-01-02", "time": "09:30", "text": "a note", **body}
    return api.post("/app/v1/journal", json=body)


def err(r) -> str:
    return r.json()["error"]["code"]


# -- POST /journal ------------------------------------------------------------


def test_journal_note_lands_with_time_and_id(api, graph):
    r = journal(api)
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {"block", "page", "path", "resolved"}
    assert body["page"] == JOURNAL
    assert body["block"]["uuid"] == NEW
    assert body["block"]["text"] == "09:30 a note"
    assert graph.page_contents(JOURNAL)[-1] == f"09:30 a note\nid:: {NEW}"
    _, _, opts = graph.writes[-1][1]
    assert opts == {"customUUID": NEW, "focus": False}


def test_journal_task_keeps_its_marker_first(api, graph):
    r = journal(api, text="TODO buy bread")
    assert r.status_code == 201
    assert r.json()["block"]["marker"] == "TODO"
    assert graph.page_contents(JOURNAL)[-1].startswith("TODO buy bread\n")


def test_journal_creates_a_missing_day(api, graph):
    r = journal(api, date="2026-02-03")
    assert r.status_code == 201
    assert r.json()["page"] == "Feb 3rd, 2026"
    created = [a for m, a in graph.writes if m == "logseq.Editor.createPage"]
    assert created == [["Feb 3rd, 2026", {}, {"journal": True, "redirect": False, "createFirstBlock": False}]]


def test_journal_page_that_logseq_does_not_create(api, graph):
    graph.drop_writes = True
    r = journal(api, date="2026-02-03")
    assert r.status_code == 502


def test_journal_retry_is_200_and_writes_nothing(api, graph):
    assert journal(api).status_code == 201
    n = len(graph.writes)
    r = journal(api, client_id=NEW.upper())  # Swift's uuidString is upper case
    assert r.status_code == 200
    assert r.json()["block"]["uuid"] == NEW
    assert len(graph.writes) == n


def test_journal_client_id_reused_with_other_text(api):
    assert journal(api).status_code == 201
    r = journal(api, text="something else")
    assert r.status_code == 422 and err(r) == "client_id_reused"


def test_journal_under_a_block_of_that_day(api, graph):
    r = journal(api, under=uid(12))
    assert r.status_code == 201
    assert graph.children_of(uid(12)) == [f"09:30 a note\nid:: {NEW}"]
    assert [p["uuid"] for p in r.json()["path"]] == [uid(12)]


def test_journal_under_a_block_of_another_page(api, graph):
    r = journal(api, under=uid(2))
    assert r.status_code == 400
    assert not [m for m, _ in graph.writes]


@pytest.mark.parametrize("under", [uid(13), uid(14), uid(30), uid(999)])
def test_journal_under_hidden_or_missing(api, graph, under):
    r = journal(api, under=under)
    assert r.status_code == 404 and err(r) == "not_found"
    assert not graph.writes


def test_journal_on_a_blacklisted_journal(api, graph, config):
    config.blacklist.pages = ["secret", JOURNAL]
    r = journal(api)
    assert r.status_code == 404
    assert not graph.writes


@pytest.mark.parametrize("body,field", [
    ({"client_id": "nope"}, "client_id"),
    ({"date": "2026-02-30"}, "date"),
    ({"date": 20260102}, "date"),
    ({"time": "9:30"}, "time"),
    ({"time": "24:00"}, "time"),
    ({"time": "10:00\n"}, "time"),
    ({"text": f"see (({NEW}))"}, "text"),
    ({"text": "   "}, "text"),
    ({"under": "x"}, "under"),
    ({"extra": 1}, "unknown"),
])
def test_journal_bad_fields(api, graph, body, field):
    r = journal(api, **body)
    assert r.status_code == 400 and err(r) == "bad_request"
    assert field in r.json()["error"]["message"] or field == "date"
    assert not graph.writes


def test_journal_missing_field(api):
    r = api.post("/app/v1/journal", json={"client_id": NEW, "date": "2026-01-02", "text": "x"})
    assert r.status_code == 400 and "time" in r.json()["error"]["message"]


# -- POST /blocks -------------------------------------------------------------


def test_block_at_the_end_of_a_page(api, graph):
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": "new line", "page": "projects"})
    assert r.status_code == 201
    assert r.json()["page"] == "Projects"
    assert graph.page_contents("Projects")[-1] == f"new line\nid:: {NEW}"


def test_block_as_the_last_child(api, graph):
    for cid, text in ((NEW, "first"), (NEW2, "second")):
        r = api.post("/app/v1/blocks", json={"client_id": cid, "content": text, "parent": uid(10)})
        assert r.status_code == 201
    kids = graph.children_of(uid(10))
    assert kids[0].startswith("TODO Fix the bug") and kids[1].startswith("first") and kids[2].startswith("second")


def test_block_on_a_journal_by_date(api, graph):
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": "x", "page": "2026-01-02"})
    assert r.status_code == 201 and r.json()["page"] == JOURNAL


@pytest.mark.parametrize("target", [
    {"page": "No such page"},
    {"page": "2026-03-01"},  # no journal that day: /journal creates one, /blocks does not
    {"page": "secret"},
    {"page": "Secret/sub"},
    {"parent": uid(30)},  # on a hidden page
    {"parent": uid(13)},  # references a hidden page
    {"parent": uid(14)},  # child of a block that does
    {"parent": uid(28)},  # child of `[[secret]]` in inline code: no Logseq ref, still hidden
    {"parent": uid(999)},
])
def test_block_target_hidden_or_missing(api, graph, target):
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": "x", **target})
    assert r.status_code == 404 and err(r) == "not_found"
    assert not graph.writes


HIDING_TEXTS = [
    "about [[secret]]",
    "about #secret",
    "about #secret.",
    "about #[[Secret/sub]]",
    "[[a [[secret]] b]]",
    "a note\nrelated:: secret",
    "a note\nrelated:: [[x]], [[secret]]",
    "a note\nsecret:: 1",  # a property name is a page ref too
]


@pytest.mark.parametrize("content", HIDING_TEXTS)
def test_block_text_that_would_reference_a_hidden_page(api, graph, content):
    """422 `hidden_ref` (0.31, was 404): the app can say why the owner's text was refused."""
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": content, "page": "Projects"})
    assert r.status_code == 422 and err(r) == "hidden_ref"
    assert not graph.writes


def test_journal_note_that_would_reference_a_hidden_page(api, graph):
    r = api.post("/app/v1/journal", json={"client_id": NEW, "date": "2026-01-02", "time": "10:00",
                                          "text": "my [[secret]] key"})
    assert r.status_code == 422 and err(r) == "hidden_ref"
    assert not graph.writes


def test_a_new_blocks_text_is_checked_before_its_target(api, graph):
    """A new block or note checks its text first: a hidden target and a hidden ref
    answer 422 (an edit checks its block first: 404). Nothing is written either way."""
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": "see [[secret]]", "parent": uid(30)})
    assert r.status_code == 422 and err(r) == "hidden_ref"
    assert not graph.writes
    assert not graph.writes


@pytest.mark.parametrize("content", HIDING_TEXTS)
def test_the_fake_agrees_those_texts_would_hide_the_block(graph, content):
    """The check above refuses what Logseq (here: the fake's own ref parser)
    would really hide — not just what the server's parser thinks."""
    b = graph.block(graph._page_by_name("Projects").id, content)
    assert "secret" in {n.split("/")[0] for n in graph._refs(b)}


@pytest.mark.parametrize("body", [
    {"client_id": NEW, "content": "x"},
    {"client_id": NEW, "content": "x", "parent": uid(10), "after": uid(11)},  # page + parent: 0.30 fallback
    {"client_id": NEW, "content": "x", "page": ""},
    {"client_id": NEW, "content": "x", "parent": "not-a-uuid"},
    {"client_id": NEW, "content": f"x\nid:: {NEW2}", "page": "Projects"},
    {"client_id": NEW, "content": 5, "page": "Projects"},
    {"client_id": NEW, "content": "x" * 70000, "page": "Projects"},
])
def test_block_bad_bodies(api, graph, body):
    r = api.post("/app/v1/blocks", json=body)
    assert r.status_code == 400
    assert not graph.writes


def test_block_own_id_line_is_fine(api, graph):
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": f"x\nid:: {NEW}", "page": "Projects"})
    assert r.status_code == 201


@pytest.mark.parametrize("raw", [b"{", b"[1]", b"null", b""])
def test_block_body_not_an_object(api, raw):
    r = api.post("/app/v1/blocks", content=raw, headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_block_body_too_large(api, graph):
    r = api.post("/app/v1/blocks", content=b"{" + b" " * 300_000 + b"}",
                 headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and "larger" in r.json()["error"]["message"]


def test_block_retry_and_reuse(api, graph):
    body = {"client_id": NEW, "content": "once", "page": "Projects"}
    assert api.post("/app/v1/blocks", json=body).status_code == 201
    assert api.post("/app/v1/blocks", json=body).status_code == 200
    assert graph.page_contents("Projects").count(f"once\nid:: {NEW}") == 1
    r = api.post("/app/v1/blocks", json={**body, "content": "twice"})
    assert r.status_code == 422 and err(r) == "client_id_reused"


def test_block_client_id_of_a_hidden_block(api, graph):
    r = api.post("/app/v1/blocks", json={"client_id": uid(30), "content": "TODO secret task", "page": "Projects"})
    assert r.status_code == 404
    assert not graph.writes


def test_block_that_does_not_persist(api, graph):
    graph.drop_writes = True
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": "lost", "page": "Projects"})
    assert r.status_code == 502 and err(r) == "backend_error"
    assert "did not keep" in r.json()["error"]["message"]
    graph.drop_writes = False  # the app retries the same request: now it lands once
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": "lost", "page": "Projects"})
    assert r.status_code == 201


def test_block_logseq_error_answer(api, graph):
    graph.fail_on = "logseq.Editor.appendBlockInPage"
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": "x", "page": "Projects"})
    assert r.status_code == 502


def test_block_logseq_unreachable(store, config):
    class Down:
        async def call(self, method, args=None):
            raise LogseqError("network error") from httpx.ConnectError("refused")

    _, token = store.add("iPhone")
    backend = Backend(Down())
    app = build_app(store, writer_factory=lambda: Writer(backend, config, settle=0))
    client = TestClient(app, raise_server_exceptions=False)
    r = client.post("/app/v1/blocks", json={"client_id": NEW, "content": "x", "page": "Projects"},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 503 and err(r) == "backend_down"


def test_block_hidden_by_the_time_it_is_read_back(api, graph):
    """Logseq made the new block hidden between write and read-back (here: a
    desktop edit puts `[[secret]]` on its parent). The block stays written, but
    the answer goes through the read filter like any read: 404, and a retry
    answers the same."""
    real = graph._appendBlockInPage

    def and_desktop_edit(*args):
        out = real(*args)
        graph.block_by_uuid(uid(12)).content += " [[secret]]"
        return out

    graph._appendBlockInPage = and_desktop_edit
    body = {"client_id": NEW, "content": "x", "parent": uid(12)}
    assert api.post("/app/v1/blocks", json=body).status_code == 404
    assert graph.block_by_uuid(NEW) is not None
    assert api.post("/app/v1/blocks", json=body).status_code == 404


# -- PATCH /blocks/{uuid} -------------------------------------------------------


def test_edit(api, graph):
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "DONE Old thing", "content": "DONE Old thing, edited"})
    assert r.status_code == 200
    assert r.json()["block"]["content"] == "DONE Old thing, edited"
    assert graph.block_by_uuid(uid(2)).content == "DONE Old thing, edited"


def test_edit_conflict_carries_the_current_block(api, graph):
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "DONE Old", "content": "new"})
    assert r.status_code == 409 and err(r) == "conflict"
    current = r.json()["error"]["current"]
    assert current["uuid"] == uid(2) and current["content"] == "DONE Old thing"
    assert not graph.writes


def test_edit_retry_of_an_applied_edit_is_200_without_writing(api, graph):
    body = {"base": "DONE Old thing", "content": "DONE Old thing, edited"}
    assert api.patch(f"/app/v1/blocks/{uid(2)}", json=body).status_code == 200
    n = len(graph.writes)
    assert api.patch(f"/app/v1/blocks/{uid(2)}", json=body).status_code == 200
    assert len(graph.writes) == n


def test_edit_base_ignores_lines_logseq_adds(api, graph):
    # The app read the block before Logseq gave it an `id::` (someone linked it)
    # and before a CLOCK line: the edit still applies, the id and logbook stay.
    b = graph.block_by_uuid(uid(2))
    b.content = f"DONE Old thing\nid:: {uid(2)}\n:LOGBOOK:\nCLOCK: [2026-01-01 Thu 10:00:00]\n:END:"
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "DONE Old thing", "content": "DONE Old thing!"})
    assert r.status_code == 200
    assert b.content.startswith("DONE Old thing!\nid:: ") and ":LOGBOOK:" in b.content


def test_edit_never_sends_a_logbook(api, graph):
    b = graph.block_by_uuid(uid(2))
    b.content = "DONE Old thing\n:LOGBOOK:\nCLOCK: new\n:END:"
    stale = "DONE Old thing!\n:LOGBOOK:\nCLOCK: old\n:END:"
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "DONE Old thing\n:LOGBOOK:\nCLOCK: old\n:END:", "content": stale})
    assert r.status_code == 200
    sent = graph.writes[-1][1][1]
    assert ":LOGBOOK:" not in sent
    assert "CLOCK: new" in b.content


@pytest.mark.parametrize("uuid", [uid(13), uid(14), uid(30), uid(28), uid(999)])
def test_edit_hidden_or_missing(api, graph, uuid):
    r = api.patch(f"/app/v1/blocks/{uuid}", json={"base": "x", "content": "y"})
    assert r.status_code == 404
    assert not graph.writes


def test_edit_keeps_an_unclosed_logbook_line_and_what_follows(api, graph):
    """`:LOGBOOK:` with no `:END:` is the owner's text: an edit of the title
    must not drop the lines under it, and an edit of those lines must land."""
    b = graph.block_by_uuid(uid(2))
    b.content = "Org cheatsheet\n:LOGBOOK:\nline the owner wrote\nanother line"
    new = b.content.replace("cheatsheet", "cheat sheet")
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": b.content, "content": new})
    assert r.status_code == 200 and b.content == new
    tail = new.replace("another line", "another line, edited")
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": new, "content": tail})
    assert r.status_code == 200 and b.content == tail


def test_edit_that_logseq_saves_with_other_text(api, graph):
    real = graph._updateBlock

    def normalising(uuid, content, opts=None):
        return real(uuid, content.replace("  ", " "), opts)

    graph._updateBlock = normalising
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "DONE Old thing", "content": "DONE  Old"})
    assert r.status_code == 502 and "re-read" in r.json()["error"]["message"]


def test_edit_to_reference_a_hidden_page(api, graph):
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "DONE Old thing", "content": "see [[secret]]"})
    assert r.status_code == 422 and err(r) == "hidden_ref"
    assert not graph.writes


@pytest.mark.parametrize("body", [
    {"content": "x"},
    {"base": "DONE Old thing"},
    {"base": None, "content": "x"},
    {"base": "DONE Old thing", "content": ""},
    {"base": "DONE Old thing", "content": f"x\nid:: {NEW}"},
    {"base": "DONE Old thing", "content": f"x\n:PROPERTIES:\n:id: {NEW}\n:END:"},
    {"base": "DONE Old thing", "content": f"x\rid:: {NEW}"},
    {"base": "DONE Old thing", "content": f"see (({uid(2)}))"},  # Logseq deletes a self-ref
    {"base": "DONE Old thing", "content": f"see (({uid(2).upper()}))"},
])
def test_edit_bad_bodies(api, graph, body):
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json=body)
    assert r.status_code == 400
    assert not graph.writes


def test_edit_bad_uuid(api):
    assert api.patch("/app/v1/blocks/nope", json={"base": "a", "content": "b"}).status_code == 400


def test_edit_that_does_not_persist(api, graph):
    graph.drop_writes = True
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "DONE Old thing", "content": "new"})
    assert r.status_code == 502


# -- PATCH /tasks/{uuid} --------------------------------------------------------


def task(api, uuid, **body):
    return api.patch(f"/app/v1/tasks/{uuid}", json=body)


def test_task_done(api, graph):
    r = task(api, uid(12), expect_marker="TODO", marker="DONE")
    assert r.status_code == 200
    assert r.json()["block"]["marker"] == "DONE"
    assert graph.block_by_uuid(uid(12)).content == "DONE [#B] Buy milk"


def test_task_retry_is_200_without_writing(api, graph):
    assert task(api, uid(12), expect_marker="TODO", marker="DONE").status_code == 200
    n = len(graph.writes)
    assert task(api, uid(12), expect_marker="TODO", marker="DONE").status_code == 200
    assert len(graph.writes) == n


def test_task_marker_conflict(api, graph):
    r = task(api, uid(12), expect_marker="DOING", marker="DONE")
    assert r.status_code == 409
    assert r.json()["error"]["current"]["marker"] == "TODO"
    assert not graph.writes


def test_task_fields(api, graph):
    r = task(api, uid(11), expect_marker="TODO", priority="A", scheduled="2026-01-04", deadline=None)
    assert r.status_code == 200
    b = r.json()["block"]
    assert (b["priority"], b["scheduled"], b["deadline"]) == ("A", "2026-01-04", None)
    assert graph.block_by_uuid(uid(11)).content == "TODO [#A] Fix the bug\nSCHEDULED: <2026-01-04 Sun>"


def test_task_marker_removed_keeps_the_rest(api, graph):
    r = task(api, uid(12), expect_marker="TODO", marker=None)
    assert r.status_code == 200
    assert graph.block_by_uuid(uid(12)).content == "[#B] Buy milk"
    assert r.json()["block"]["priority"] == "B"


def test_task_repeating_is_unsupported(api, graph):
    r = task(api, uid(1), expect_marker="TODO", marker="DONE")
    assert r.status_code == 422 and err(r) == "unsupported"
    assert not graph.writes


@pytest.mark.parametrize("uuid,content", [
    (uid(20), None),  # the Notes page's properties block (preBlock?)
    (uid(2), "type:: note\nmore"),
    (uid(2), "```py\nprint(1)\n```"),
])
def test_task_on_a_block_without_a_title_line(api, graph, uuid, content):
    if content is not None:
        graph.block_by_uuid(uuid).content = content
    r = task(api, uuid, expect_marker=None, marker="TODO")
    assert r.status_code == 422 and err(r) == "unsupported"
    assert not graph.writes


def test_task_with_an_unreadable_date(api, graph):
    graph.block_by_uuid(uid(12)).content = "TODO x\nSCHEDULED: <someday>"
    r = task(api, uid(12), expect_marker="TODO", deadline="2026-01-09")
    assert r.status_code == 422
    assert not graph.writes


def test_task_hidden(api, graph):
    assert task(api, uid(30), expect_marker="TODO", marker="DONE").status_code == 404
    assert task(api, uid(14), expect_marker="DOING", marker="DONE").status_code == 404
    assert not graph.writes


@pytest.mark.parametrize("body", [
    {"expect_marker": "TODO"},  # nothing to change
    {"marker": "DONE"},  # no expect_marker
    {"expect_marker": "TODO", "marker": "done"},
    {"expect_marker": "TODO", "marker": "FINISHED"},
    {"expect_marker": "TODO", "priority": "D"},
    {"expect_marker": "TODO", "scheduled": "tomorrow"},
    {"expect_marker": "TODO", "deadline": "2026-02-30"},
    {"expect_marker": "TODO", "text": "x"},
])
def test_task_bad_bodies(api, graph, body):
    r = api.patch(f"/app/v1/tasks/{uid(12)}", json=body)
    assert r.status_code == 400
    assert not graph.writes


def test_task_expect_no_marker(api, graph):
    r = task(api, uid(2), expect_marker=None, marker="TODO")
    assert r.status_code == 409  # it has one: DONE
    r = task(api, uid(24), expect_marker=None, marker="TODO")
    assert r.status_code == 200
    assert graph.block_by_uuid(uid(24)).content == f"TODO Quote: (({uid(21)}))"


# -- referenced blocks get a persisted id ----------------------------------------

UPSERT = "logseq.Editor.upsertBlockProperty"
MISSING = "00000000-0000-4000-8000-000000000999"


def upserts(graph) -> list:
    return [args for method, args in graph.writes if method == UPSERT]


def test_a_reference_gives_the_block_a_persisted_id(api, graph):
    assert journal(api, text=f"see (({uid(1)}))").status_code == 201
    assert upserts(graph) == [[uid(1), "id", uid(1)]]
    assert graph.block_by_uuid(uid(1)).content.endswith(f"\nid:: {uid(1)}")


def test_a_block_that_has_an_id_is_left_as_it_is(api, graph):
    graph.block_by_uuid(uid(12)).content += f"\nid:: {uid(12)}"
    before = graph.block_by_uuid(uid(12)).content
    assert journal(api, text=f"see (({uid(12)})) and (({uid(12).upper()}))").status_code == 201
    assert upserts(graph) == []
    assert graph.block_by_uuid(uid(12)).content == before


def test_missing_and_properties_blocks_are_not_touched(api, graph):
    assert journal(api, text=f"(({MISSING})) and (({uid(20)}))").status_code == 201
    assert upserts(graph) == []


def test_a_hidden_block_is_not_touched(api, graph):
    before = graph.block_by_uuid(uid(30)).content
    journal(api, text=f"see (({uid(30)}))")
    assert upserts(graph) == []
    assert graph.block_by_uuid(uid(30)).content == before


def test_a_new_block_and_an_edit_persist_their_references_too(api, graph):
    r = api.post("/app/v1/blocks", json={"client_id": NEW, "content": f"under (({uid(1)}))", "page": "Notes"})
    assert r.status_code == 201
    r = api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "DONE Old thing", "content": f"DONE Old thing (({uid(12)}))"})
    assert r.status_code == 200
    assert upserts(graph) == [[uid(1), "id", uid(1)], [uid(12), "id", uid(12)]]


def test_a_failed_id_write_does_not_fail_the_note_and_a_retry_mends_it(api, graph):
    graph.fail_on = UPSERT
    assert journal(api, text=f"see (({uid(1)}))").status_code == 201
    assert "id::" not in graph.block_by_uuid(uid(1)).content
    graph.fail_on = None
    assert journal(api, text=f"see (({uid(1)}))").status_code == 200
    assert f"id:: {uid(1)}" in graph.block_by_uuid(uid(1)).content


# -- audit, auth, lock ------------------------------------------------------------


def test_writes_are_audited_without_content(api, store, graph):
    journal(api, text="very private words")
    api.patch(f"/app/v1/blocks/{uid(2)}", json={"base": "nope", "content": "secret plan"})
    api.post("/app/v1/blocks", json={"client_id": "bad"})
    rows = store.recent_writes()
    assert [(w.endpoint, w.block_uuid, w.status) for w in rows] == [
        ("POST /blocks", None, 400),
        ("PATCH /blocks", uid(2), 409),
        ("POST /journal", NEW, 201),
    ]
    assert len({w.device_id for w in rows}) == 1
    raw = store.path.read_bytes()
    assert b"private" not in raw and b"plan" not in raw


def test_audit_failure_does_not_fail_the_write(api, store, graph, monkeypatch):
    from mcp_server_logseq.rest.devices import StateError

    def broken(*a, **k):
        raise StateError("disk full")

    monkeypatch.setattr(store, "record_write", broken)
    assert journal(api).status_code == 201


@pytest.mark.parametrize("method,path", [
    ("POST", "/app/v1/journal"), ("POST", "/app/v1/blocks"),
    ("PATCH", f"/app/v1/blocks/{uid(2)}"), ("PATCH", f"/app/v1/tasks/{uid(12)}"),
])
def test_writes_need_a_token(api, graph, method, path):
    r = api.request(method, path, json={}, headers={"Authorization": ""})
    assert r.status_code == 401
    assert not graph.writes


def test_wrong_method_on_a_write_path(api):
    assert api.get("/app/v1/journal").status_code == 405
    assert api.put(f"/app/v1/blocks/{uid(2)}").status_code == 405  # DELETE is a write since 0.30


def test_rest_writes_do_not_overlap(graph, config):
    """With a settle delay between write and read-back, two writes still run one
    after the other: the second append comes after the first read-back."""
    backend = Backend(graph)
    writer = Writer(backend, config, now=lambda: NOW, settle=0.01)

    async def both():
        await asyncio.gather(
            writer.create(NEW, "one", None, "Projects"),
            writer.create(NEW2, "two", None, "Projects"),
        )

    graph.calls.clear()
    asyncio.run(both())
    seq = [c for c in graph.calls if c in ("logseq.Editor.appendBlockInPage", "logseq.Editor.getBlock")]
    first, second = [i for i, c in enumerate(seq) if c == "logseq.Editor.appendBlockInPage"]
    assert "logseq.Editor.getBlock" in seq[first + 1:second]


# Every MCP tool is locked unless it is known to only read: a new write tool
# fails this test until it takes the lock (or is listed here as read-only).
READ_ONLY_TOOLS = {
    "search", "find_tasks", "list_pages", "get_logseq_guide", "custom_query",
    "datascript_query", "read_page", "read_block", "query_now", "query_week_plan",
    "list_agents",
}


def test_every_mcp_tool_that_can_write_takes_the_lock():
    import asyncio as aio

    locked_code = server.locked(lambda: None).__code__
    names = {t.name for t in aio.run(server.mcp.list_tools())}
    dynamic = {n for n in names if n.startswith("query_")}
    for name in sorted(names - READ_ONLY_TOOLS - dynamic):
        assert getattr(server, name).__code__ is locked_code, f"{name} writes without the lock"
    for name in sorted((READ_ONLY_TOOLS - dynamic) & names):
        assert getattr(server, name).__code__ is not locked_code, name
    assert "write_note" in names and "add_journal_note" in names


def test_an_mcp_write_waits_for_a_rest_write(monkeypatch):
    ran: list[str] = []

    async def fake_edit_blocks(cfg, client, edits, stamp=None):
        ran.append("mcp")
        return {"applied": [{"uuid": edits[0]["uuid"], "page": "byAgent/x"}], "rejected": []}

    async def no_audit(*a, **k):
        return None

    monkeypatch.setattr(server.w, "edit_blocks", fake_edit_blocks)
    monkeypatch.setattr(server.audit, "log_write", no_audit)
    monkeypatch.setattr(server, "app_config", load_config(None))

    async def scenario():
        async with write_lock():  # a REST write in progress
            t = asyncio.create_task(server.edit_blocks([{"uuid": uid(1), "old_content": "a", "new_content": "b"}]))
            await asyncio.sleep(0.02)
            assert ran == []
            ran.append("rest done")
        await t

    asyncio.run(scenario())
    assert ran == ["rest done", "mcp"]
