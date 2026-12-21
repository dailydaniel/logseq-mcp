"""App API 0.30: a block next to another (`after`/`before`), delete, move — over a fake Logseq."""

from __future__ import annotations

import datetime

import pytest
from starlette.testclient import TestClient

from mcp_server_logseq.config import load_config
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.reads import Reader
from mcp_server_logseq.rest.writes import Writer

from rest_fake import FakeLogseq

NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=datetime.timezone.utc)
NEW = "11111111-2222-4333-8444-555555555555"


class G:
    """Notes: A[A1, A2], B, C, D[D1 hidden]; Other: O, E (refers to A1); Props: a properties block."""

    def __init__(self) -> None:
        self.fake = FakeLogseq()
        f = self.fake
        notes = f.page("Notes")
        other = f.page("Other")
        props = f.page("Props")
        f.page("secret")
        self.A = f.block(notes, "A")
        self.A1 = f.block(notes, "A1", parent=self.A.id)
        self.A2 = f.block(notes, "A2", parent=self.A.id)
        self.B = f.block(notes, "B")
        self.C = f.block(notes, "C")
        self.D = f.block(notes, "D")
        self.D1 = f.block(notes, "[[secret]] x", parent=self.D.id)
        self.O = f.block(other, "O")
        self.E = f.block(other, f"see (({self.A1.uuid}))")
        self.P = f.block(props, "title:: Props", pre_block=True)
        self.P1 = f.block(props, "first")

    def top(self, page: str = "Notes") -> list[str]:
        return [c.split("\n")[0] for c in self.fake.page_contents(page)]

    def kids(self, block) -> list[str]:
        return [c.split("\n")[0] for c in self.fake.children_of(block.uuid)]


@pytest.fixture
def g():
    return G()


@pytest.fixture
def api(tmp_path, g):
    store = DeviceStore(tmp_path)
    _, token = store.add("iPhone")
    config = load_config(None)
    config.blacklist.pages = ["secret"]
    backend = Backend(g.fake)
    app = build_app(
        store,
        reader_factory=lambda: Reader(backend, config, now=lambda: NOW),
        writer_factory=lambda: Writer(backend, config, now=lambda: NOW, settle=0),
    )
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    client.store = store
    return client


def err(r) -> str:
    return r.json()["error"]["code"]


def post(api, **body):
    return api.post("/app/v1/blocks", json={"client_id": NEW, "content": "new", **body})


# -- POST /blocks next to a block ---------------------------------------------------------


def test_after_puts_it_right_after_on_the_same_level(api, g):
    r = post(api, after=g.A.uuid)
    assert r.status_code == 201, r.text
    assert g.top() == ["A", "new", "B", "C", "D"]
    assert r.json()["block"]["uuid"] == NEW
    assert post(api, after=g.A.uuid).status_code == 200  # a retry finds it
    assert g.top() == ["A", "new", "B", "C", "D"]


def test_before_and_after_nested_blocks(api, g):
    assert post(api, before=g.A1.uuid).status_code == 201
    assert g.kids(g.A) == ["new", "A1", "A2"]
    r = post(api, client_id="11111111-2222-4333-8444-666666666666", after=g.A2.uuid, content="last")
    assert r.status_code == 201 and g.kids(g.A) == ["new", "A1", "A2", "last"]
    assert [p["text"] for p in r.json()["path"]] == ["A"]


def test_time_writes_it_as_a_journal_note(api, g):
    assert post(api, after=g.C.uuid, time="09:30", content="a thought").status_code == 201
    assert "09:30 a thought" in g.top()
    r = post(api, client_id="11111111-2222-4333-8444-777777777777", after=g.C.uuid, time="09:31",
             content="TODO call")
    assert r.status_code == 201 and "TODO call" in g.top()  # a task is written as is


@pytest.mark.parametrize("body", [{}, {"after": "x"}, {"page": "Notes", "after": None, "parent": None,
                                                        "before": None, "time": "9:3"}])
def test_bad_targets_are_400(api, g, body):
    if body.get("after") == "x":
        body = {"after": "not-a-uuid"}
    assert post(api, **body).status_code == 400


def test_two_targets_are_400(api, g):
    assert post(api, after=g.A.uuid, before=g.B.uuid).status_code == 400


def test_next_to_a_hidden_block_is_404(api, g):
    assert post(api, after=g.D1.uuid).status_code == 404


def test_nothing_goes_before_a_properties_block(api, g):
    r = post(api, before=g.P.uuid)
    assert r.status_code == 422 and err(r) == "unsupported"
    assert post(api, after=g.P.uuid).status_code == 201


def test_a_block_logseq_puts_elsewhere_is_502(api, g, monkeypatch):
    real = g.fake._insertBlock
    monkeypatch.setattr(g.fake, "_insertBlock",
                        lambda target, content, opts=None: real(g.O.uuid, content, opts))
    assert post(api, after=g.A1.uuid).status_code == 502


# -- DELETE /blocks/{uuid} ------------------------------------------------------------------


def delete(api, block, base, descendants, **extra):
    return api.request("DELETE", f"/app/v1/blocks/{block.uuid}",
                       json={"base": base, "descendants": descendants, **extra})


def test_delete_a_leaf(api, g):
    r = delete(api, g.C, "C", 0)
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted": g.C.uuid, "descendants": 0}
    assert g.top() == ["A", "B", "D"]
    assert api.get(f"/app/v1/blocks/{g.C.uuid}").status_code == 404
    assert delete(api, g.C, "C", 0).status_code == 404  # gone: the app takes 404 as done


def test_a_referenced_subtree_asks_first_then_goes_with_everything_in_it(api, g):
    r = delete(api, g.A, "A", 2)
    assert r.status_code == 409 and err(r) == "referenced" and r.json()["error"]["count"] == 1
    assert g.top() == ["A", "B", "C", "D"]
    r = delete(api, g.A, "A", 2, refs_ok=True)
    assert r.status_code == 200 and r.json()["descendants"] == 2
    assert g.top() == ["B", "C", "D"]
    assert g.fake.block_by_uuid(g.A1.uuid) is None and g.fake.block_by_uuid(g.A2.uuid) is None


def test_references_from_inside_the_subtree_do_not_count(api, g):
    g.fake.block(g.A.page, f"inner (({g.A1.uuid}))", parent=g.A2.id)
    r = delete(api, g.A2, "A2", 1)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(("base", "count"), [("A changed", 2), ("A", 1), ("A", 3)])
def test_delete_of_a_changed_block_is_a_conflict(api, g, base, count):
    r = delete(api, g.A, base, count, refs_ok=True)
    assert r.status_code == 409 and err(r) == "conflict"
    assert r.json()["error"]["current"]["uuid"] == g.A.uuid
    assert "A" in g.top()


def test_hidden_nested_blocks_stop_a_delete(api, g):
    r = delete(api, g.D, "D", 0, refs_ok=True)
    assert r.status_code == 422 and err(r) == "hidden_blocks"
    assert "D" in g.top()


def test_properties_block_and_hidden_blocks_are_not_deleted(api, g):
    assert err(delete(api, g.P, "title:: Props", 0)) == "unsupported"
    assert delete(api, g.D1, "[[secret]] x", 0).status_code == 404


def test_delete_body_is_checked(api, g):
    assert api.request("DELETE", f"/app/v1/blocks/{g.C.uuid}", json={"base": "C"}).status_code == 400
    assert delete(api, g.C, "C", -1).status_code == 400
    assert delete(api, g.C, "C", True).status_code == 400
    assert delete(api, g.C, "C", 0, refs_ok="yes").status_code == 400


def test_a_delete_is_in_the_audit(api, g):
    delete(api, g.C, "C", 0)
    writes = api.store.recent_writes(5)
    assert (writes[0].endpoint, writes[0].block_uuid, writes[0].status) == ("DELETE /blocks", g.C.uuid, 200)


# -- POST /blocks/{uuid}/move -----------------------------------------------------------------


def move(api, block, **target):
    return api.post(f"/app/v1/blocks/{block.uuid}/move", json=target)


def test_move_after_a_block(api, g):
    r = move(api, g.C, after=g.A.uuid)
    assert r.status_code == 200, r.text
    assert g.top() == ["A", "C", "B", "D"]
    assert r.json()["block"]["uuid"] == g.C.uuid


def test_move_to_be_the_last_child(api, g):
    assert move(api, g.C, parent=g.A.uuid).status_code == 200
    assert g.kids(g.A) == ["A1", "A2", "C"] and g.top() == ["A", "B", "D"]


def test_move_under_a_block_without_children(api, g):
    assert move(api, g.A1, parent=g.B.uuid).status_code == 200
    assert g.kids(g.B) == ["A1"] and g.kids(g.A) == ["A2"]


def test_move_before_a_nested_block(api, g):
    assert move(api, g.C, before=g.A1.uuid).status_code == 200
    assert g.kids(g.A) == ["C", "A1", "A2"]


def test_a_moved_block_keeps_its_uuid_and_children(api, g):
    assert move(api, g.A, after=g.C.uuid).status_code == 200
    assert g.top() == ["B", "C", "A", "D"] and g.kids(g.A) == ["A1", "A2"]
    assert g.fake.block_by_uuid(g.A.uuid) is not None


def test_a_retried_move_writes_nothing(api, g):
    assert move(api, g.C, after=g.A.uuid).status_code == 200
    calls = len([c for c in g.fake.calls if c == "logseq.Editor.moveBlock"])
    assert move(api, g.C, after=g.A.uuid).status_code == 200
    assert len([c for c in g.fake.calls if c == "logseq.Editor.moveBlock"]) == calls


def test_a_block_cannot_move_into_itself_or_to_another_page(api, g):
    assert move(api, g.A, parent=g.A1.uuid).status_code == 400
    assert move(api, g.A, after=g.A.uuid).status_code == 400
    assert move(api, g.C, after=g.O.uuid).status_code == 400
    assert g.top() == ["A", "B", "C", "D"]


def test_move_targets_are_checked(api, g):
    assert move(api, g.C).status_code == 400
    assert move(api, g.C, after=g.A.uuid, before=g.B.uuid).status_code == 400
    assert move(api, g.C, after=g.D1.uuid).status_code == 404
    assert move(api, g.P1, before=g.P.uuid).status_code == 422
    assert move(api, g.P, after=g.P1.uuid).status_code == 422


def test_a_move_logseq_does_not_do_is_502(api, g):
    g.fake.misplace_moves = True
    assert move(api, g.C, after=g.A.uuid).status_code == 502
