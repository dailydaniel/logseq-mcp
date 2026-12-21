"""App API 0.30: a block next to another (`after`/`before`), delete, move — over a fake Logseq."""

from __future__ import annotations

import datetime

import pytest
from starlette.testclient import TestClient

from mcp_server_logseq.config import load_config
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.reads import Reader
from mcp_server_logseq.rest.writes import Writer, subtree_digest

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


def test_a_gone_anchor_falls_back_to_the_page(api, g):
    gone = "22222222-2222-4222-8222-222222222222"
    r = post(api, after=gone, page="Notes", content="late note")
    assert r.status_code == 201, r.text
    assert g.top()[-1] == "late note"
    assert post(api, client_id="33333333-3333-4333-8333-333333333333", after=gone).status_code == 404  # no page: nowhere


def test_a_retry_after_the_anchor_is_gone_still_answers(api, g):
    assert post(api, after=g.C.uuid).status_code == 201
    g.fake._removeBlock(g.C.uuid)
    assert post(api, after=g.C.uuid).status_code == 200  # found by its client_id


def test_time_and_after_together(api, g):
    r = post(api, after=g.A.uuid, time="07:05", content="early")
    assert r.status_code == 201 and g.top()[1] == "07:05 early"


def test_no_children_under_a_properties_block(api, g):
    assert err(post(api, parent=g.P.uuid)) == "unsupported"


def test_a_block_logseq_puts_on_the_wrong_side_is_502(api, g, monkeypatch):
    real = g.fake._insertBlock
    monkeypatch.setattr(g.fake, "_insertBlock",
                        lambda target, content, opts=None: real(target, content, {**(opts or {}), "before": True}))
    assert post(api, after=g.A.uuid).status_code == 502


def test_a_block_logseq_puts_elsewhere_is_502(api, g, monkeypatch):
    real = g.fake._insertBlock
    monkeypatch.setattr(g.fake, "_insertBlock",
                        lambda target, content, opts=None: real(g.O.uuid, content, opts))
    assert post(api, after=g.A1.uuid).status_code == 502


# -- DELETE /blocks/{uuid} ------------------------------------------------------------------


def shown(api, block) -> dict:
    return api.get(f"/app/v1/blocks/{block.uuid}").json()["block"]


def delete(api, block, base, descendants, digest=None, **extra):
    if digest is None:
        r = api.get(f"/app/v1/blocks/{block.uuid}")
        digest = subtree_digest(r.json()["block"]) if r.status_code == 200 else "0" * 64
    return api.request("DELETE", f"/app/v1/blocks/{block.uuid}",
                       json={"base": base, "descendants": descendants, "digest": digest, **extra})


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


def test_a_changed_nested_block_with_the_same_count_is_a_conflict(api, g):
    digest = subtree_digest(shown(api, g.A))
    g.fake.block_by_uuid(g.A2.uuid).content = "A2 rewritten on the desktop"
    r = delete(api, g.A, "A", 2, digest=digest, refs_ok=True)
    assert r.status_code == 409 and err(r) == "conflict"
    assert g.kids(g.A) == ["A1", "A2 rewritten on the desktop"]


def test_a_hidden_block_deeper_down_stops_a_delete(api, g):
    g.fake.block(g.A.page, "[[secret]] deep", parent=g.A1.id)
    r = delete(api, g.A, "A", 3, refs_ok=True)
    assert r.status_code == 422 and err(r) == "hidden_blocks"


def test_a_failing_reference_check_deletes_nothing(api, g, monkeypatch):
    async def broken(self, uuids):
        from mcp_server_logseq.rest.backend import BackendError
        raise BackendError(503, "backend_down", "Logseq does not answer")

    monkeypatch.setattr(Writer, "_references", broken)
    assert delete(api, g.C, "C", 0).status_code == 503
    assert "C" in g.top()


@pytest.mark.parametrize("ref", ["see (({u}))", "{{{{embed (({u}))}}}}", "UP (({U}))"])
def test_references_in_any_form_count(api, g, ref):
    g.fake.block(g.O.page, ref.format(u=g.C.uuid, U=g.C.uuid.upper()))
    r = delete(api, g.C, "C", 0)
    assert r.status_code == 409 and err(r) == "referenced"


def test_a_deleted_subtree_goes_to_the_trash(api, g):
    assert delete(api, g.A, "A", 2, refs_ok=True).status_code == 200
    kept = api.store.deleted()
    assert len(kept) == 1 and kept[0].block_uuid == g.A.uuid and kept[0].page == "Notes"
    tree = kept[0].snapshot["tree"]
    assert tree["content"] == "A" and [c["content"] for c in tree["children"]] == ["A1", "A2"]
    assert kept[0].snapshot["parent"] is None


def test_a_trash_that_cannot_keep_stops_the_delete(api, g, monkeypatch):
    from mcp_server_logseq.rest.devices import StateError

    def full(*a, **k):
        raise StateError("disk full")

    monkeypatch.setattr(api.store, "keep_deleted", full)
    assert delete(api, g.C, "C", 0).status_code == 500
    assert "C" in g.top()


def test_delete_body_is_checked(api, g):
    assert api.request("DELETE", f"/app/v1/blocks/{g.C.uuid}", json={"base": "C"}).status_code == 400
    assert delete(api, g.C, "C", 0, digest="nothex").status_code == 400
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


def test_a_move_logseq_does_otherwise_is_502(api, g, monkeypatch):
    real = g.fake._moveBlock
    monkeypatch.setattr(g.fake, "_moveBlock", lambda src, target, opts=None: real(src, target, {"children": True}))
    assert move(api, g.C, after=g.A.uuid).status_code == 502
    assert move(api, g.D, before=g.B.uuid).status_code == 502


def test_top_level_moves(api, g):
    assert move(api, g.D, before=g.A.uuid).status_code == 200
    assert g.top() == ["D", "A", "B", "C"]
    assert move(api, g.D, after=g.C.uuid).status_code == 200
    assert g.top() == ["A", "B", "C", "D"]
    assert move(api, g.A1, after=g.D.uuid).status_code == 200  # out of A, to the top
    assert g.top() == ["A", "B", "C", "D", "A1"] and g.kids(g.A) == ["A2"]


def test_move_under_a_properties_block_is_refused(api, g):
    assert err(move(api, g.P1, parent=g.P.uuid)) == "unsupported"
