"""Text rules for App API writes (rest/edits.py): pure functions."""

from __future__ import annotations

import pytest

from mcp_server_logseq.rest.blocks import parse_dates, parse_priority, parse_properties
from mcp_server_logseq.normalize import parse_marker
from mcp_server_logseq.rest.edits import (
    comparable,
    date_stamp,
    journal_content,
    referenced_pages,
    remove_logbook,
    rewrite_task,
)

TASK = ("TODO [#A] Write report\nowner:: me\nid:: 00000000-0000-4000-8000-000000000001\n"
        "SCHEDULED: <2026-01-05 Mon 10:00>\n:LOGBOOK:\nCLOCK: [2026-01-01 Thu 10:00:00]\n:END:")


# -- comparable ---------------------------------------------------------------


@pytest.mark.parametrize("a,b", [
    ("text", "text\nid:: 00000000-0000-4000-8000-000000000001"),
    ("text", "text\ncollapsed:: true"),
    ("text", "text\n:LOGBOOK:\nCLOCK: [x]\n:END:"),
    ("text  \n", "\ntext"),
    ("t\nowner:: me\nSCHEDULED: <2026-01-05 Mon>", "t\nSCHEDULED: <2026-01-05 Mon>\nOwner::   me"),
    ("t\na:: 1\nb:: 2", "t\nb:: 2\na:: 1"),
])
def test_comparable_same(a, b):
    assert comparable(a) == comparable(b)


@pytest.mark.parametrize("a,b", [
    ("text", "text!"),
    ("one\ntwo", "two\none"),  # text lines keep their order
    ("t\nowner:: me", "t\nowner:: you"),
    ("t\nowner:: me", "t"),  # a normal property is content
    ("TODO t", "DONE t"),
    ("t\nSCHEDULED: <2026-01-05 Mon>", "t\nSCHEDULED: <2026-01-06 Tue>"),
    ("t\n```\nid:: 1\n```", "t\n```\n```"),  # inside code it is text
])
def test_comparable_different(a, b):
    assert comparable(a) != comparable(b)


# -- logbook, refs, journal ------------------------------------------------------


def test_remove_logbook():
    assert remove_logbook(TASK) == TASK.split("\n:LOGBOOK:")[0]
    fenced = "x\n```\n:LOGBOOK:\n:END:\n```"
    assert remove_logbook(fenced) == fenced
    assert remove_logbook("plain") == "plain"


@pytest.mark.parametrize("text", [
    "Org cheatsheet\n:LOGBOOK:\nline the owner wrote\nanother line",  # never closed
    "x\n:LOGBOOK:\n```\n:END:\n```",  # its :END: is inside code
    "x\n:PROPERTIES:\nmine",
])
def test_an_unclosed_drawer_is_text(text):
    assert remove_logbook(text) == text
    assert comparable(text) != comparable(text + " changed")
    assert comparable(text) != comparable(text.rsplit("\n", 1)[0])


def test_a_properties_drawer_is_compared():
    a = "x\n:PROPERTIES:\n:owner: me\n:END:"
    assert comparable(a) != comparable(a.replace("me", "you"))


def test_referenced_pages():
    text = "Meet [[A b]] #tag #[[c d]] [#A]\ntype:: x, [[Y]], #z\nid:: 1\ncollapsed:: true"
    assert referenced_pages(text) == {"A b", "tag", "c d", "type", "x", "Y", "z"}
    assert referenced_pages("no refs") == set()


@pytest.mark.parametrize("text,hidden", [
    ("note\nsecret:: x", "secret"),  # a property name is a page ref
    ("note\nSecret/sub:: x", "Secret/sub"),
    ("about #secret.", "secret"),  # trailing punctuation is not part of the tag
    ("about #secret, then", "secret"),
    ("[[a [[secret]] b]]", "secret"),  # nested
    ("[[secret][the label]]", "secret"),  # org-style link
    ("x\nrel:: a,[[secret]] , b", "secret"),
])
def test_referenced_pages_finds_what_logseq_refs(text, hidden):
    assert hidden in referenced_pages(text)


@pytest.mark.parametrize("text,want", [
    ("a note", "09:05 a note"),
    ("  padded  ", "09:05 padded"),
    ("TODO buy milk", "TODO buy milk"),
    ("DONE [#A] done", "DONE [#A] done"),
    ("TODOs are fun", "09:05 TODOs are fun"),
])
def test_journal_content(text, want):
    assert journal_content("09:05", text) == want


# -- rewrite_task ------------------------------------------------------------------


def test_untouched_fields_keep_every_byte():
    assert rewrite_task(TASK) == TASK
    weird = "  TODO   spaced  \n\tkeep:: tabs"
    assert rewrite_task(weird, scheduled=None) == weird  # no date to remove: same lines


@pytest.mark.parametrize("kwargs,first", [
    ({"marker": "DONE"}, "DONE [#A] Write report"),
    ({"marker": None}, "[#A] Write report"),
    ({"priority": "C"}, "TODO [#C] Write report"),
    ({"priority": None}, "TODO Write report"),
    ({"marker": None, "priority": None}, "Write report"),
])
def test_marker_and_priority(kwargs, first):
    out = rewrite_task(TASK, **kwargs)
    assert out.split("\n")[0] == first
    assert out.split("\n")[1:] == TASK.split("\n")[1:]


@pytest.mark.parametrize("content,kwargs,want", [
    ("Buy milk", {"marker": "TODO"}, "TODO Buy milk"),
    ("Buy milk", {"priority": "B"}, "[#B] Buy milk"),
    ("[#B] Buy milk", {"marker": "LATER"}, "LATER [#B] Buy milk"),
    ("## Heading", {"marker": "TODO"}, "## TODO Heading"),
    ("## TODO Heading", {"marker": None}, "## Heading"),
    ("NOW [#c] x", {"marker": "DONE"}, "DONE [#C] x"),
])
def test_marker_and_priority_shapes(content, kwargs, want):
    out = rewrite_task(content, **kwargs)
    assert out == want
    assert parse_marker(out + " ")[0] == kwargs.get("marker", parse_marker(content + " ")[0])


def test_dates_go_under_the_title_and_its_properties():
    out = rewrite_task("TODO x\nowner:: me\nmore text", deadline="2026-12-24")
    assert out == "TODO x\nowner:: me\nDEADLINE: <2026-12-24 Thu>\nmore text"
    out = rewrite_task("TODO x", scheduled="2026-12-12", deadline="2026-12-13")
    assert out == "TODO x\nSCHEDULED: <2026-12-12 Sat>\nDEADLINE: <2026-12-13 Sun>"


def test_dates_replace_keep_time_and_the_other_stamp():
    out = rewrite_task(TASK, scheduled="2026-01-07", deadline="2026-01-09")
    assert parse_dates(out) == ("2026-01-07", "2026-01-09", False)
    assert "SCHEDULED: <2026-01-07 Wed 10:00>" in out
    assert parse_properties(out)["owner"] == "me"
    assert out.endswith(":LOGBOOK:\nCLOCK: [2026-01-01 Thu 10:00:00]\n:END:")
    both = "TODO x\nSCHEDULED: <2026-01-05 Mon> DEADLINE: <2026-01-06 Tue>"
    assert parse_dates(rewrite_task(both, scheduled=None)) == (None, "2026-01-06", False)


def test_dates_removed():
    out = rewrite_task(TASK, scheduled=None)
    assert "SCHEDULED" not in out
    assert parse_dates(out) == (None, None, False)
    assert parse_priority(out, parse_marker(out)[1]) == "A"


def test_dates_inside_code_are_not_touched():
    code = "TODO x\n```\nSCHEDULED: <2026-01-05 Mon>\n```"
    out = rewrite_task(code, scheduled="2026-02-01")
    assert out.count("SCHEDULED") == 2 and out.endswith("```\nSCHEDULED: <2026-01-05 Mon>\n```")


@pytest.mark.parametrize("content", [
    "type:: note\ntags:: demo",
    "```py\nprint(1)\n```",
    "SCHEDULED: <2026-01-05 Mon>",
])
def test_a_block_without_a_title_line_is_not_rewritten(content):
    from mcp_server_logseq.rest.edits import Unsupported

    with pytest.raises(Unsupported):
        rewrite_task(content, marker="TODO")


def test_an_unreadable_date_line_is_not_dropped():
    from mcp_server_logseq.rest.edits import Unsupported

    with pytest.raises(Unsupported):
        rewrite_task("TODO x\nSCHEDULED: <someday>\nbody", deadline="2026-01-09")
    # left alone when the dates are not touched
    assert rewrite_task("TODO x\nSCHEDULED: <someday>", marker="DONE") == "DONE x\nSCHEDULED: <someday>"


@pytest.mark.parametrize("day,want", [
    ("2026-12-11", "SCHEDULED: <2026-12-11 Fri>"),
    ("2026-01-04", "SCHEDULED: <2026-01-04 Sun>"),
])
def test_date_stamp(day, want):
    assert date_stamp("SCHEDULED", day) == want
