"""App API block types: parsing dates, priority, properties and display text."""

from __future__ import annotations

import pytest

from mcp_server_logseq.normalize import normalize_block
from mcp_server_logseq.rest.blocks import (
    block_text,
    iso_day,
    parse_dates,
    parse_priority,
    parse_properties,
    redacted_block,
    to_block,
    to_task,
)


@pytest.mark.parametrize(
    "content, expected",
    [
        ("TODO a\nSCHEDULED: <2026-01-05 Mon>", ("2026-01-05", None, False)),
        ("TODO a\nDEADLINE: <2026-01-05 Mon 10:00>", (None, "2026-01-05", False)),
        ("TODO a\nSCHEDULED: <2026-01-05 Mon .+1w>", ("2026-01-05", None, True)),
        ("TODO a\nSCHEDULED: <2026-01-05 Mon ++2d>", ("2026-01-05", None, True)),
        ("TODO a\nDEADLINE: <2026-01-05 Mon 09:00 +1m>", (None, "2026-01-05", True)),
        ("TODO a\nSCHEDULED: <2026-01-05 Mon>\nDEADLINE: <2026-01-09 Fri>", ("2026-01-05", "2026-01-09", False)),
        ("TODO mentions SCHEDULED: <2026-01-05 Mon> inline", (None, None, False)),
        ("TODO a\nDEADLINE: <2026-01-09 Fri> SCHEDULED: <2026-01-05 Mon .+1d>", ("2026-01-05", "2026-01-09", True)),
        ("TODO a\n```\nSCHEDULED: <2026-01-05 Mon>\n```", (None, None, False)),
        ("no dates", (None, None, False)),
    ],
)
def test_dates_and_repeaters(content, expected) -> None:
    assert parse_dates(content) == expected


def test_priority_only_after_the_marker_or_leading_the_block() -> None:
    assert parse_priority("TODO [#a] x", "a") == "A"
    assert parse_priority("[#C] plain note", None) == "C"
    assert parse_priority("Compare [#A] and [#B]", None) is None
    assert block_text("Compare [#A] and [#B]") == "Compare [#A] and [#B]"
    assert parse_priority("plain\n[#A] on line two", None) is None
    assert parse_priority("no priority", None) is None


def test_display_text_drops_marker_priority_dates_properties_and_logbook() -> None:
    content = (
        "DOING [#B] Ship it\n:LOGBOOK:\nCLOCK: [2026-01-01 Thu 10:00]\n:END:\n"
        "SCHEDULED: <2026-01-05 Mon>\nowner:: me\nid:: 00000000-0000-4000-8000-000000000001"
    )
    assert block_text(content) == "Ship it"
    assert block_text("[#A] Plain  note with ((00000000-0000-4000-8000-000000000001))") == (
        "Plain  note with ((00000000-0000-4000-8000-000000000001))"
    )
    assert block_text("Line one\nline two") == "Line one\nline two"


def test_properties_are_raw_strings_without_id() -> None:
    assert parse_properties("q\ncard-repeats:: 2\nid:: x\ntags:: [[a]], b\nempty::") == {
        "card-repeats": "2", "tags": "[[a]], b", "empty": "",
    }


def test_non_ascii_keys_are_properties_but_cpp_and_code_are_not() -> None:
    content = "Notes\nстатус:: готово\nstd::vector<int> v;\n```\nk:: in code\n```"
    assert parse_properties(content) == {"статус": "готово"}
    assert block_text(content) == "Notes\nstd::vector<int> v;\n```\nk:: in code\n```"


@pytest.mark.parametrize("value, expected", [(20260102, "2026-01-02"), (20260230, None),
                                             (None, None), ("20260102", None), (1, None)])
def test_iso_day(value, expected) -> None:
    assert iso_day(value) == expected


def test_a_redacted_block_has_every_field_and_nothing_inside() -> None:
    norm = normalize_block({"uuid": "u", "content": "TODO secret [[x]]"})
    norm["redacted"] = True
    assert to_block(norm) == redacted_block("u")
    assert redacted_block("u")["content"] == "" and redacted_block("u")["refs"]["pages"] == []


def test_a_task_carries_its_page_and_iso_journal_day_but_no_children() -> None:
    norm = normalize_block({
        "uuid": "u", "content": "TODO a",
        "page": {"original-name": "Jan 2nd, 2026", "journal-day": 20260102},
        "children": [{"uuid": "c", "content": "child"}],
    })
    task = to_task(norm)
    assert task["page"] == "Jan 2nd, 2026" and task["journal_day"] == "2026-01-02"
    assert task["children"] == []
    assert to_block(norm)["children"][0]["uuid"] == "c"


def test_an_unknown_marker_like_word_is_not_a_marker() -> None:
    assert to_block(normalize_block({"uuid": "u", "content": "TODOS later"}))["marker"] is None
