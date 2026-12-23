"""App API flashcards: Logseq's SM-5 port, the card-* lines, decks, due order, reviews."""

from __future__ import annotations

import asyncio
import datetime
import time
import zoneinfo

import pytest
from starlette.testclient import TestClient

from mcp_server_logseq.config import load_config
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest import srs
from mcp_server_logseq.rest.backend import Backend
from mcp_server_logseq.rest.cards import Cards
from mcp_server_logseq.rest.reads import Reader
from mcp_server_logseq.writelock import write_lock

from rest_fake import sample_graph, uid

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
TOKYO = zoneinfo.ZoneInfo("Asia/Tokyo")  # UTC+9, no DST
# An invented matrix in the shape of logseq/srs-of-matrix.edn (whole keys as ints).
MATRIX = ("{0 {2.5 0.3}, 1 {2.6 4.2, 2.36 1.1, 2.32 3, 1.3 3.5, 2.14 0.45}, "
          "2 {2.32 2.2, 2.6 2.9, 1.3 1.2, 2.14 2.5}, 3 {2.7 2.5, 2.46 2.1}}")
CARD_KEYS = {"block", "page", "state", "is_new"}


def t(s: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))


def props(**kw) -> dict[str, str]:
    return {k.replace("_", "-"): v for k, v in kw.items()}


# -- SM-5, as Logseq computes it --------------------------------------------------

# (repeats, ease factor, grade) → (interval, repeats, ease factor). The expected
# values come from the reference port that was checked against intervals Logseq
# wrote in a real graph; each can be redone by hand from MATRIX.
SM5 = [
    ((0, None, 5), (4.2, 1, 2.6)),      # new: M[1][2.6]
    ((0, None, 3), (1.1, 1, 2.36)),     # new, hard: M[1][2.36]
    ((0, None, 1), (-1, 1, 2.5)),       # forgotten: start over, ease unchanged
    ((1, 2.6, 1), (-1, 1, 2.6)),
    ((2, 2.22, 5), (6.6, 3, 2.32)),     # M[2][2.32] × M[1][2.32] (rounded-key lookup)
    ((2, 1.3, 3), (4.06, 3, 1.3)),      # the updated M[2][1.3] (1.16) × M[1][1.3]
    ((1, 1.42, 3), (3.5, 2, 1.3)),      # ease clamped at 1.3
    ((5, 2.6, 5), (196.83, 6, 2.7)),    # 2.7 × 2.7 × M[3][2.7] × 2.7 × 4 (fallbacks)
    ((3, 2.6, 3), (20.66, 4, 2.46)),    # M[3][2.46] × 2.46 × 4
    ((4, 2.5, 5), (82.34, 5, 2.6)),     # 2.6 × 2.6 × M[2][2.6] × M[1][2.6]
    ((2, 2.04, 5), (1.13, 3, 2.14)),    # 2.5 × 0.45 = 1.125 → 1.13 (half up)
]


@pytest.mark.parametrize("case,expected", SM5)
def test_sm5_matches_logseq(case, expected):
    assert srs.next_interval(*case, srs.parse_matrix(MATRIX)) == expected


def test_matrix_lookup_uses_the_rounded_ease_factor():
    # 2.22 + 0.1 is 2.3200000000000003 as a float. An exact-key lookup would miss
    # and fall back to 2.32 × 4 = 9.28; Logseq's own intervals match the hit.
    assert 2.22 + 0.1 != 2.32
    assert srs.next_interval(2, 2.22, 5, srs.parse_matrix(MATRIX))[0] == 6.6


def test_interval_comes_from_the_matrix_after_this_review():
    # M[2][1.3] = 1.2 is first updated to 1.16 (learning fraction 0.5): 1.16 × 3.5,
    # not 1.2 × 3.5 = 4.2.
    assert srs.next_interval(2, 1.3, 3, srs.parse_matrix(MATRIX))[0] == 4.06


def test_settings_change_the_numbers():
    m = srs.parse_matrix(MATRIX)
    # learning fraction 1: the cell becomes 1.2 × 0.93 = 1.116 → 1.12; × 3.5 = 3.92
    assert srs.next_interval(2, 1.3, 3, m, srs.Settings(learning_fraction=1.0))[0] == 3.92
    # an empty matrix starts from the initial interval
    assert srs.next_interval(0, None, 5, {}) == (4, 1, 2.6)
    assert srs.next_interval(0, None, 5, {}, srs.Settings(initial_interval=3)) == (3, 1, 2.6)


def test_math_round_is_half_up():
    assert srs.js_round(2.5) == 3 and srs.js_round(-2.5) == -2 and srs.js_round(0.49999999999999994) == 0
    assert round(1.125, 2) == 1.12  # Python's rounding would differ here
    assert srs.fix2f(1.125) == 1.13


def test_numbers_are_written_the_javascript_way():
    assert [srs.js_number(v) for v in (4.0, -1, 2.36, 196.83, 3)] == ["4", "-1", "2.36", "196.83", "3"]


@pytest.mark.parametrize("at,days,expected", [
    ("2026-01-02T11:59:00Z", 4.2, "2026-01-06T15:59:00.000Z"),       # 100.8 h → 100 h
    ("2026-03-01T16:01:13.593Z", 42.38, "2026-04-13T01:01:13.593Z"),  # 1017.12 h → 1017 h
    ("2026-03-01T23:30:00Z", 0.98, "2026-03-02T22:30:00.000Z"),       # 23.52 h → 23 h
    ("2026-03-01T10:00:00Z", 4.25, "2026-03-05T16:00:00.000Z"),       # 102 h exactly
    ("2026-03-01T10:00:00.123456Z", 0, "2026-03-01T10:00:00.123Z"),   # milliseconds only
])
def test_next_schedule_adds_whole_hours_like_logseq(at, days, expected):
    assert srs.format_time(srs.plus_interval(t(at), days)) == expected


def test_review_writes_six_properties():
    new = srs.review({}, 5, t("2026-01-02T20:59:00.5+09:00"), srs.parse_matrix(MATRIX))
    assert new == {
        "card-last-interval": "4.2",
        "card-repeats": "1",
        "card-ease-factor": "2.6",
        "card-next-schedule": "2026-01-06T15:59:00.500Z",
        "card-last-reviewed": "2026-01-02T11:59:00.500Z",
        "card-last-score": "5",
    }


@pytest.mark.parametrize("tz,at,expected", [
    (TOKYO, "2026-03-01T13:59:00Z", "2026-03-01T15:00:00.000Z"),     # 22:59 local → 00:00 next day
    (TOKYO, "2026-03-01T16:30:00Z", "2026-03-02T15:00:00.000Z"),     # already 01:30 on the 2nd
    (zoneinfo.ZoneInfo("America/New_York"), "2026-03-07T12:00:00Z", "2026-03-08T05:00:00.000Z"),
    (zoneinfo.ZoneInfo("America/New_York"), "2026-03-08T12:00:00Z", "2026-03-09T04:00:00.000Z"),  # after DST
])
def test_forgotten_is_due_at_midnight_after_the_review(tz, at, expected):
    old = props(card_last_interval="4.2", card_repeats="3", card_ease_factor="2.36",
                card_next_schedule="2026-02-01T00:00:00.000Z",
                card_last_reviewed="2026-01-20T00:00:00.000Z", card_last_score="5")
    new = srs.review(old, 1, t(at), srs.parse_matrix(MATRIX), tz=tz)
    assert new["card-next-schedule"] == expected
    assert (new["card-last-interval"], new["card-repeats"], new["card-ease-factor"],
            new["card-last-score"]) == ("-1", "1", "2.36", "1")


@pytest.fixture
def server_tz(monkeypatch):
    def set_tz(value: str) -> None:
        monkeypatch.setenv("TZ", value)
        time.tzset()

    yield set_tz
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("zone,expected", [
    ("XYZ-9", "2026-01-02T15:00:00.000Z"),  # UTC+9: 21:30Z is 06:30 on the 2nd
    ("XYZ+5", "2026-01-02T05:00:00.000Z"),  # UTC-5: 16:30 on the 1st
])
def test_forgotten_uses_the_server_time_zone_by_default(server_tz, zone, expected):
    server_tz(zone)
    assert srs.tomorrow_midnight(t("2026-01-01T21:30:00Z")) == t(expected)


def test_card_values_read_from_strings_numbers_and_nil():
    s = srs.state(props(card_last_interval="4", card_repeats="2", card_ease_factor="3",
                        card_next_schedule="2026-01-05T00:00:00.000Z",
                        card_last_reviewed="2026-01-01T00:00:00.000Z", card_last_score="5"))
    assert s == {"interval": 4, "repeats": 2, "ease": 3, "next": "2026-01-05T00:00:00.000Z",
                 "last_reviewed": "2026-01-01T00:00:00.000Z", "last_score": 5}
    reset = props(card_last_interval="nil", card_repeats="nil", card_ease_factor="nil",
                  card_next_schedule="nil", card_last_reviewed="nil", card_last_score="nil")
    assert srs.state(reset) == {"interval": None, "repeats": 0, "ease": 2.5, "next": None,
                                "last_reviewed": None, "last_score": None}
    assert srs.is_new(reset) and srs.is_due(reset, NOW)
    assert srs.state({"Card-Ease-Factor": "2.24"})["ease"] == 2.24


def test_matrix_and_settings_files():
    assert srs.parse_matrix(None) == {} and srs.parse_matrix("not edn") == {}
    assert srs.parse_matrix("{2 {2 1.86, 2.32 2.2}}") == {2: {2.0: 1.86, 2.32: 2.2}}
    commented = " ;; :srs/learning-fraction 0.3\n ;; :srs/initial-interval 2\n"
    assert srs.parse_settings(commented) == srs.Settings()
    assert srs.parse_settings(None) == srs.Settings()
    set_ = "{:srs/learning-fraction 0.3\n :srs/initial-interval 2 ; two days\n}"
    assert srs.parse_settings(set_) == srs.Settings(learning_fraction=0.3, initial_interval=2)
    assert srs.parse_settings(":srs/learning-fraction 7 :srs/initial-interval 0") == srs.Settings()


# -- the card-* lines ------------------------------------------------------------------

NEW_PROPS = {k: f"v{i}" for i, k in enumerate(srs.CARD_PROPS)}
NEW_LINES = [f"{k}:: v{i}" for i, k in enumerate(srs.CARD_PROPS)]


def test_new_card_gets_its_lines_under_the_first_line():
    content = "Line one #card\nline two\nline three"
    assert srs.set_card_props(content, NEW_PROPS).split("\n") == (
        ["Line one #card"] + NEW_LINES + ["line two", "line three"])


def test_new_lines_go_after_the_existing_properties():
    content = ("Q #card\nid:: 6a1b2c3d-0000-4000-8000-000000000001\nsource:: book\n"
               "more text\n:LOGBOOK:\nCLOCK: [2026-01-01 Thu 10:00:00]\n:END:")
    lines = content.split("\n")
    assert srs.set_card_props(content, NEW_PROPS).split("\n") == lines[:3] + NEW_LINES + lines[3:]


def test_existing_lines_are_rewritten_in_place():
    content = ("Q #card\ncard-last-interval:: 4\nsource:: book\ncard-repeats:: 1\n"
               "card-ease-factor:: 2.6\ncard-next-schedule:: x\ncard-last-reviewed:: y\n"
               "card-last-score:: 5\nanswer hint")
    out = srs.set_card_props(content, NEW_PROPS).split("\n")
    assert out == ["Q #card", NEW_LINES[0], "source:: book", *NEW_LINES[1:], "answer hint"]


def test_some_lines_missing_and_a_repeated_one():
    content = "Q #card\ncard-repeats:: 1\nCard-Repeats:: 2\nbody"
    out = srs.set_card_props(content, NEW_PROPS).split("\n")
    assert out == ["Q #card", NEW_LINES[1], NEW_LINES[0], *NEW_LINES[2:], "body"]


def test_card_lines_in_code_are_text():
    content = "Q #card\n```\ncard-repeats:: 9\n```"
    out = srs.set_card_props(content, NEW_PROPS).split("\n")
    assert out == ["Q #card", *NEW_LINES, "```", "card-repeats:: 9", "```"]


def test_block_that_starts_with_properties():
    out = srs.set_card_props("tags:: card\nsource:: book", NEW_PROPS).split("\n")
    assert out == ["tags:: card", "source:: book", *NEW_LINES]


def test_block_that_starts_with_code():
    with pytest.raises(srs.Unwritable):
        srs.set_card_props("```\ncode\n```\n#card", NEW_PROPS)
    full = "```\ncode\n```\n#card\n" + "\n".join(f"{k}:: old" for k in srs.CARD_PROPS)
    assert srs.set_card_props(full, NEW_PROPS) == "```\ncode\n```\n#card\n" + "\n".join(NEW_LINES)


# -- the API --------------------------------------------------------------------------


def card_graph():
    g = sample_graph()
    lang = g.page("cards/lang")
    words = g.page("cards/lang/words")
    math = g.page("cards/math")
    g.block(lang, "hola #card", n=130)
    basics = g.block(words, "Basics", n=100)
    uno = g.block(words, "uno #card", n=101)
    g.block(words, "one", parent=uno.id, n=111)
    g.block(words, "dos #card\ncard-last-interval:: -1\ncard-repeats:: 1\ncard-ease-factor:: 2.5\n"
                   "card-next-schedule:: 2026-01-02T00:00:00.000Z\n"
                   "card-last-reviewed:: 2026-01-01T10:00:00.000Z\ncard-last-score:: 1", n=102)
    g.block(words, "tres #card\ncard-last-interval:: 1.1\ncard-repeats:: 2\ncard-ease-factor:: 2.36\n"
                   "card-next-schedule:: 2026-01-01T08:00:00.000Z\n"
                   "card-last-reviewed:: 2025-12-31T06:00:00.000Z\ncard-last-score:: 3", n=103)
    g.block(words, "cuatro #card\ncard-repeats:: 3\ncard-next-schedule:: 2026-02-01T00:00:00.000Z\n"
                   "card-last-reviewed:: 2026-01-01T00:00:00.000Z\ncard-last-score:: 5", n=104)
    g.block(words, "seis #card\ncard-repeats:: 4\ncard-ease-factor:: 3\n"
                   "card-next-schedule:: 2025-12-30T00:00:00.000Z\n"
                   "card-last-reviewed:: 2025-12-01T00:00:00.000Z\ncard-last-score:: 5", n=106)
    g.block(words, "siete #card about [[secret]]", n=107)
    g.block(words, "cero #card", parent=basics.id, n=108)  # created last, but first in the outline
    sum_ = g.block(math, "2+3? #card\ncard-repeats:: 1\ncard-next-schedule:: 2026-01-01T00:00:00.000Z\n"
                         "card-last-reviewed:: 2025-12-28T00:00:00.000Z\ncard-last-score:: 5", n=120)
    g.block(math, "5", parent=sum_.id, n=121)
    g.block(math, "hint from [[secret]]", parent=sum_.id, n=122)
    g.block(math, "```\ncode\n```\n#card", n=123)
    g.files["logseq/srs-of-matrix.edn"] = MATRIX
    return g


@pytest.fixture
def graph():
    return card_graph()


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
        cards_factory=lambda: Cards(backend, config, now=lambda: NOW, settle=0, tz=TOKYO),
    )
    client = TestClient(app, raise_server_exceptions=False)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def review(api, n: int, score=5, reviewed_at="2026-01-02T20:59:00+09:00", seen=None, **extra):
    body = {"score": score, "reviewed_at": reviewed_at, "seen_last_reviewed": seen, **extra}
    return api.post(f"/app/v1/cards/{uid(n)}/review", json=body)


def err(r) -> str:
    return r.json()["error"]["code"]


def due_uuids(api, **params) -> list[str]:
    r = api.get("/app/v1/cards/due", params=params)
    assert r.status_code == 200, r.text
    return [c["block"]["uuid"] for c in r.json()["cards"]]


def test_decks_count_total_due_and_new(api):
    r = api.get("/app/v1/cards/decks")
    assert r.status_code == 200
    assert r.json() == {"decks": [
        {"name": "cards/lang", "total": 1, "due": 1, "new": 1},
        # siete is hidden by the blacklist; cuatro is not due yet
        {"name": "cards/lang/words", "total": 6, "due": 5, "new": 2},
        {"name": "cards/math", "total": 2, "due": 2, "new": 1},
        # 21: past schedule, 22: due in 2027, 23: new. The `secret` page is not a deck.
        {"name": "Notes", "total": 3, "due": 2, "new": 1},
    ]}


def test_due_order_forgotten_then_reviews_by_schedule_then_new(api):
    # dos (forgotten), seis (due 2025-12-30), tres (due 2026-01-01 08:00), then new
    # cards by page and outline: hola (cards/lang), cero (nested, but first in its
    # page), uno.
    assert due_uuids(api, deck="cards/lang") == [uid(n) for n in (102, 106, 103, 130, 108, 101)]


def test_due_limit_and_only_the_pages_it_needs(api, graph):
    graph.calls.clear()
    assert due_uuids(api, deck="cards/lang", limit=3) == [uid(n) for n in (102, 106, 103)]
    assert graph.calls.count("logseq.Editor.getPageBlocksTree") == 1
    assert due_uuids(api, deck="cards/lang", limit=5) == [uid(n) for n in (102, 106, 103, 130, 108)]


def test_due_deck_takes_a_name_or_a_prefix(api):
    assert due_uuids(api, deck="Cards/Lang/Words/") == [uid(n) for n in (102, 106, 103, 108, 101)]
    assert due_uuids(api, deck="cards/la") == []
    everything = due_uuids(api, limit=100)
    assert set(everything) == {uid(n) for n in (21, 23, 101, 102, 103, 106, 108, 120, 123, 130)}
    assert len(due_uuids(api)) == 10  # the default limit is 20


def test_due_card_shape(api):
    r = api.get("/app/v1/cards/due", params={"deck": "cards/math"})
    body = r.json()
    assert set(body) == {"cards", "resolved"}
    card = next(c for c in body["cards"] if c["block"]["uuid"] == uid(120))
    assert set(card) == CARD_KEYS
    assert card["page"] == "cards/math"
    assert card["is_new"] is False
    assert card["state"] == {"interval": None, "repeats": 1, "ease": 2.5,
                             "next": "2026-01-01T00:00:00.000Z",
                             "last_reviewed": "2025-12-28T00:00:00.000Z", "last_score": 5}
    assert card["block"]["text"] == "2+3? #card"
    answer = card["block"]["children"]
    assert [c["text"] for c in answer] == ["5", "<excluded block>"]
    assert answer[1]["redacted"] is True


@pytest.mark.parametrize("limit", ["0", "101", "x"])
def test_due_bad_limit(api, limit):
    r = api.get("/app/v1/cards/due", params={"limit": limit})
    assert r.status_code == 400 and err(r) == "bad_request"


# -- GET /cards/all (0.31) --------------------------------------------------------------


def all_cards(api, **params) -> dict:
    r = api.get("/app/v1/cards/all", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_all_cards_of_a_deck_whatever_their_schedule_in_page_and_outline_order(api):
    body = all_cards(api, deck="cards/lang")
    # hola (cards/lang), then cards/lang/words in the outline: cero (nested under
    # Basics, first), uno, dos, tres, cuatro (not due till February), seis.
    # siete links to a hidden page: not there, not counted.
    assert [c["block"]["uuid"] for c in body["cards"]] == [uid(n) for n in (130, 108, 101, 102, 103, 104, 106)]
    assert body["total"] == 7
    uno = next(c for c in body["cards"] if c["block"]["uuid"] == uid(101))
    assert set(uno) == CARD_KEYS and uno["page"] == "cards/lang/words"
    assert [c["text"] for c in uno["block"]["children"]] == ["one"]
    assert set(body) == {"cards", "total", "resolved"}


def test_all_cards_page_through_with_limit_and_offset(api, graph):
    body = all_cards(api, deck="Cards/Lang/", limit=3, offset=2)
    assert [c["block"]["uuid"] for c in body["cards"]] == [uid(n) for n in (101, 102, 103)]
    assert body["total"] == 7
    assert all_cards(api, deck="cards/lang", offset=7)["cards"] == []
    # Only the pages a window overlaps are read.
    graph.calls.clear()
    assert [c["block"]["uuid"] for c in all_cards(api, deck="cards/lang", limit=1)["cards"]] == [uid(130)]
    assert graph.calls.count("logseq.Editor.getPageBlocksTree") == 1
    graph.calls.clear()
    assert [c["block"]["uuid"] for c in all_cards(api, deck="cards/lang", offset=1, limit=2)["cards"]] == [uid(108), uid(101)]
    assert graph.calls.count("logseq.Editor.getPageBlocksTree") == 1


def test_all_cards_without_a_deck_are_every_decks_cards(api):
    decks = api.get("/app/v1/cards/decks").json()["decks"]
    body = all_cards(api)
    assert body["total"] == sum(d["total"] for d in decks) == len(body["cards"])
    assert {c["page"] for c in body["cards"]} == {d["name"] for d in decks}
    assert all_cards(api, deck="  ")["cards"] == body["cards"]
    # Page by page: the same cards in the same order.
    paged = [c for i in range(0, body["total"], 3) for c in all_cards(api, limit=3, offset=i)["cards"]]
    assert paged == body["cards"]
    # A hidden answer stays hidden here too.
    texts = [c["text"] for card in body["cards"] for c in card["block"]["children"]]
    assert "<excluded block>" in texts


def test_all_cards_answers_go_behind_the_blacklist(api):
    cards = all_cards(api, deck="cards/math")["cards"]
    assert [c["block"]["uuid"] for c in cards] == [uid(120), uid(123)]
    assert [c["text"] for c in cards[0]["block"]["children"]] == ["5", "<excluded block>"]


@pytest.mark.parametrize("params", [
    {"limit": "0"},
    {"deck": "cards/lang", "limit": "0"},
    {"deck": "cards/lang", "limit": "501"},
    {"deck": "cards/lang", "limit": "x"},
    {"deck": "cards/lang", "offset": "-1"},
    {"deck": "cards/lang", "offset": "x"},
])
def test_all_cards_bad_params(api, params):
    r = api.get("/app/v1/cards/all", params=params)
    assert r.status_code == 400 and err(r) == "bad_request"


def test_all_cards_of_an_unknown_deck_is_empty(api):
    assert all_cards(api, deck="nothing here") == {"cards": [], "total": 0, "resolved": {}}


def test_review_with_state_out_of_range_is_422_not_500(api, graph):
    words = graph.page("cards/lang/words")
    graph.block(words, "ocho #card\ncard-last-interval:: 4000\ncard-repeats:: 30\ncard-ease-factor:: 2.6\n"
                       "card-next-schedule:: 2025-12-01T00:00:00.000Z\n"
                       "card-last-reviewed:: 2025-11-01T00:00:00.000Z\ncard-last-score:: 5", n=140)
    before = graph.block_by_uuid(uid(140)).content
    r = review(api, 140, score=5, seen="2025-11-01T00:00:00.000Z")
    assert r.status_code == 422 and err(r) == "unsupported", r.text
    assert graph.block_by_uuid(uid(140)).content == before


def test_review_a_new_card(api, graph):
    r = review(api, 101, score=5)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"card", "resolved"}
    assert graph.block_by_uuid(uid(101)).content == (
        "uno #card\ncard-last-interval:: 4.2\ncard-repeats:: 1\ncard-ease-factor:: 2.6\n"
        "card-next-schedule:: 2026-01-06T15:59:00.000Z\n"
        "card-last-reviewed:: 2026-01-02T11:59:00.000Z\ncard-last-score:: 5"
    )
    card = body["card"]
    assert card["is_new"] is False
    assert card["state"] == {"interval": 4.2, "repeats": 1, "ease": 2.6,
                             "next": "2026-01-06T15:59:00.000Z",
                             "last_reviewed": "2026-01-02T11:59:00.000Z", "last_score": 5}
    assert [c["text"] for c in card["block"]["children"]] == ["one"]
    assert graph.children_of(uid(101)) == ["one"]


def test_review_retry_is_200_without_writing(api, graph):
    assert review(api, 101).status_code == 200
    n, content = len(graph.writes), graph.block_by_uuid(uid(101)).content
    for at in ("2026-01-02T20:59:00+09:00", "2026-01-02T11:59:00Z", "2026-01-02T11:59:00.000+00:00"):
        r = review(api, 101, reviewed_at=at)
        assert r.status_code == 200
        assert r.json()["card"]["state"]["repeats"] == 1
    assert len(graph.writes) == n
    assert graph.block_by_uuid(uid(101)).content == content


def test_review_elsewhere_meanwhile_is_a_conflict(api, graph):
    r = review(api, 102, score=5, seen=None)  # dos was reviewed on 2026-01-01
    assert r.status_code == 409 and err(r) == "conflict"
    current = r.json()["error"]["current"]
    assert set(current) == CARD_KEYS
    assert current["state"]["last_reviewed"] == "2026-01-01T10:00:00.000Z"
    assert not graph.writes
    # seen as an instant, whatever its notation
    assert review(api, 102, score=5, seen="2026-01-01T19:00:00+09:00").status_code == 200


def test_review_changes_only_the_card_lines(api, graph):
    words = graph._page_by_name("cards/lang/words").id
    before = ("Long question #card\nsecond line of it\nid:: " + uid(140) + "\nsource:: book\n"
              "card-repeats:: 2\ncard-ease-factor:: 2.22\ncard-last-reviewed:: 2025-12-20T00:00:00.000Z\n"
              "card-next-schedule:: 2025-12-25T00:00:00.000Z\ncard-last-score:: 5\n"
              "card-last-interval:: 3.3\n:LOGBOOK:\nCLOCK: [2025-12-20 Sat 10:00:00]\n:END:\ntail text")
    card = graph.block(words, before, n=140)
    graph.block(words, "the answer", parent=card.id, n=141)
    r = review(api, 140, score=5, seen="2025-12-20T00:00:00.000Z")
    assert r.status_code == 200, r.text
    after = graph.block_by_uuid(uid(140)).content
    assert after == (
        "Long question #card\nsecond line of it\nid:: " + uid(140) + "\nsource:: book\n"
        "card-repeats:: 3\ncard-ease-factor:: 2.32\ncard-last-reviewed:: 2026-01-02T11:59:00.000Z\n"
        "card-next-schedule:: 2026-01-09T01:59:00.000Z\ncard-last-score:: 5\n"
        "card-last-interval:: 6.6\n:LOGBOOK:\nCLOCK: [2025-12-20 Sat 10:00:00]\n:END:\ntail text"
    )
    kept = [line for line in before.split("\n") if not line.startswith("card-")]
    assert [line for line in after.split("\n") if not line.startswith("card-")] == kept
    assert graph.children_of(uid(140)) == ["the answer"]


def test_review_forgotten_is_due_tomorrow_at_midnight(api, graph):
    r = review(api, 103, score=1, reviewed_at="2026-01-01T21:30:00Z", seen="2025-12-31T06:00:00.000Z")
    assert r.status_code == 200
    assert r.json()["card"]["state"] == {
        "interval": -1, "repeats": 1, "ease": 2.36, "next": "2026-01-02T15:00:00.000Z",
        "last_reviewed": "2026-01-01T21:30:00.000Z", "last_score": 1,
    }


def test_review_in_the_server_time_zone(server_tz, graph, config):
    server_tz("XYZ+5")  # UTC-5: 21:30Z is 16:30 on the 1st
    cards = Cards(Backend(graph), config, now=lambda: NOW, settle=0)
    status, body = asyncio.run(cards.review(uid(103), 1, t("2026-01-01T21:30:00Z"),
                                            t("2025-12-31T06:00:00.000Z")))
    assert status == 200
    assert body["card"]["state"]["next"] == "2026-01-02T05:00:00.000Z"


def test_review_without_a_matrix_file(api, graph):
    graph.files.clear()
    assert review(api, 101, score=5).json()["card"]["state"]["interval"] == 4


def test_review_time_in_the_future(api, graph):
    r = review(api, 101, reviewed_at="2026-01-02T12:06:00Z")
    assert r.status_code == 400 and not graph.writes
    assert review(api, 101, reviewed_at="2026-01-02T12:04:00Z").status_code == 200


@pytest.mark.parametrize("n", [107, 31, 122, 2, 999])
def test_review_hidden_missing_or_not_a_card(api, graph, n):
    # 107: references a hidden page; 31: on a hidden page; 122: a child of a card
    # that references a hidden page; 2: no card; 999: no such block.
    r = review(api, n)
    assert r.status_code == 404 and err(r) == "not_found"
    assert not graph.writes


def test_review_a_card_with_no_title_line(api, graph):
    r = review(api, 123)
    assert r.status_code == 422 and err(r) == "unsupported"
    assert not graph.writes


@pytest.mark.parametrize("body", [
    {"score": 2, "reviewed_at": "2026-01-02T10:00:00Z", "seen_last_reviewed": None},
    {"score": "5", "reviewed_at": "2026-01-02T10:00:00Z", "seen_last_reviewed": None},
    {"score": True, "reviewed_at": "2026-01-02T10:00:00Z", "seen_last_reviewed": None},
    {"score": 5.0, "reviewed_at": "2026-01-02T10:00:00Z", "seen_last_reviewed": None},
    {"score": 5, "reviewed_at": "2026-01-02T10:00:00", "seen_last_reviewed": None},
    {"score": 5, "reviewed_at": "yesterday", "seen_last_reviewed": None},
    {"score": 5, "reviewed_at": "0001-01-01T00:00:00Z", "seen_last_reviewed": None},
    {"score": 5, "reviewed_at": 1767348000, "seen_last_reviewed": None},
    {"score": 5, "reviewed_at": "2026-01-02T10:00:00Z", "seen_last_reviewed": 5},
    {"score": 5, "reviewed_at": "2026-01-02T10:00:00Z", "seen_last_reviewed": "garbage"},
    {"score": 5, "reviewed_at": "2026-01-02T10:00:00Z"},
    {"score": 5, "reviewed_at": "2026-01-02T10:00:00Z", "seen_last_reviewed": None, "extra": 1},
])
def test_review_bad_bodies(api, graph, body):
    r = api.post(f"/app/v1/cards/{uid(101)}/review", json=body)
    assert r.status_code == 400 and err(r) == "bad_request"
    assert not graph.writes


def test_review_bad_uuid(api, graph):
    r = api.post("/app/v1/cards/not-a-uuid/review",
                 json={"score": 5, "reviewed_at": "2026-01-02T10:00:00Z", "seen_last_reviewed": None})
    assert r.status_code == 400 and not graph.writes


def test_review_that_does_not_persist(api, graph):
    graph.drop_writes = True
    r = review(api, 101)
    assert r.status_code == 502 and err(r) == "backend_error"


def test_reviews_are_audited(api, store):
    review(api, 101)
    review(api, 102)
    review(api, 999)
    rows = store.recent_writes()
    assert [(w.endpoint, w.block_uuid, w.status) for w in rows] == [
        ("POST /cards/review", uid(999), 404),
        ("POST /cards/review", uid(102), 409),
        ("POST /cards/review", uid(101), 200),
    ]


@pytest.mark.parametrize("method,path", [
    ("GET", "/app/v1/cards/decks"), ("GET", "/app/v1/cards/due"),
    ("POST", f"/app/v1/cards/{uid(101)}/review"),
])
def test_cards_need_a_token(api, graph, method, path):
    r = api.request(method, path, json={}, headers={"Authorization": ""})
    assert r.status_code == 401
    assert not graph.writes


def test_wrong_method_on_card_paths(api):
    assert api.get(f"/app/v1/cards/{uid(101)}/review").status_code == 405
    assert api.post("/app/v1/cards/decks").status_code == 405


def test_a_review_waits_for_the_write_lock(graph, config):
    cards = Cards(Backend(graph), config, now=lambda: NOW, settle=0, tz=TOKYO)

    async def scenario():
        async with write_lock():  # another write in progress
            task = asyncio.create_task(cards.review(uid(101), 5, t("2026-01-02T11:59:00Z"), None))
            await asyncio.sleep(0.02)
            assert not graph.writes
        await task

    asyncio.run(scenario())
    assert [m for m, _ in graph.writes] == ["logseq.Editor.updateBlock"]
