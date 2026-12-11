"""Text rules for App API writes (contract §4, §6 "Write"). Pure, no I/O.

- `comparable` is what "the same content" means for idempotency, `base` and
  the read-back: the text without the lines Logseq manages on its own — hidden
  properties such as `id::` and `collapsed::` (kept by `updateBlock` even when
  the new text leaves them out) and the `:LOGBOOK:` drawer (time tracking adds
  CLOCK lines when a marker changes) — with property and date lines compared
  as sets, since Logseq reorders them on save.
- `rewrite_task` changes a task's marker, priority and dates the way Logseq's
  own editor does, leaving every other line as it was.
- `referenced_pages` lists the pages a text would reference, so a write that
  would hide its own block behind the blacklist is refused before it happens.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Optional

from ..normalize import _MARKER_RE, _PRIORITY_RE, extract_refs
from .blocks import _DATE_RE, _LEAD_PRIORITY_RE, _PROP_RE, classify

# Logseq's hidden built-in block properties (`gp-property/hidden-built-in-properties`
# in 0.10.x) plus `done`. `updateBlock` keeps them whatever the new text says.
HIDDEN_PROPERTIES = frozenset({
    "id", "custom-id", "background-color", "background_color", "heading", "collapsed",
    "created-at", "updated-at", "last-modified-at", "created_at", "last_modified_at",
    "query-table", "query-properties", "query-sort-by", "query-sort-desc",
    "ls-type", "hl-type", "hl-page", "hl-stamp", "hl-color",
    "logseq.macro-name", "logseq.macro-arguments", "logseq.order-list-type",
    "logseq.tldraw.page", "logseq.tldraw.shape", "done",
})

KEEP: Any = object()  # "leave this field as it is" in `rewrite_task`

_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")  # Logseq writes English
_HEADING_RE = re.compile(r"^(\s*#+\s+)")
_TIME_RE = re.compile(r"\s(\d{1,2}:\d{2}(?:-\d{1,2}:\d{2})?)")
_LOGBOOK_START_RE = re.compile(r"^\s*:LOGBOOK:\s*$", re.IGNORECASE)
_DRAWER_END_RE = re.compile(r"^\s*:END:\s*$", re.IGNORECASE)


def _prop_key(line: str) -> str:
    m = _PROP_RE.match(line)
    return m.group(1).lower() if m else ""


def comparable(content: str) -> str:
    """What two block texts must share to count as the same.

    Logseq-managed lines are left out (hidden properties, drawers), and
    property and date lines are compared as sets: on save Logseq moves them
    (`id::` up under the title, SCHEDULED below the properties) and may change
    a key's case, none of which changes the block. Text lines keep their order."""
    text: list[str] = []
    props: list[str] = []
    dates: list[str] = []
    for line, kind in classify((content or "").split("\n")):
        if kind == "drawer":
            continue
        if kind == "property":
            m = _PROP_RE.match(line)
            key = m.group(1).lower()
            if key not in HIDDEN_PROPERTIES:
                props.append(f"{key}:: {(m.group(2) or '').strip()}")
        elif kind == "date":
            dates.append(" ".join(line.split()))
        else:
            text.append(line.rstrip())
    return "\n".join(["\n".join(text).strip(), *sorted(props), *sorted(dates)])


def remove_logbook(content: str) -> str:
    """The content without its `:LOGBOOK:` drawer (outside code fences).

    An edit from the app never carries the logbook: Logseq keeps the block's
    current one when the new text has none, and a stale copy from the phone
    would drop the CLOCK lines written since."""
    out: list[str] = []
    in_logbook = False
    for line, kind in classify((content or "").split("\n")):
        if in_logbook:
            in_logbook = not _DRAWER_END_RE.match(line)
            continue
        if kind == "drawer" and _LOGBOOK_START_RE.match(line):
            in_logbook = True
            continue
        out.append(line)
    return "\n".join(out)


def referenced_pages(content: str) -> set[str]:
    """Pages a text would reference: `[[links]]`, `#tags` and property values.

    Property values count because Logseq turns them into page refs too (`type::
    x` refs page `x`); reading every comma-separated value as a page name may
    over-count, which only makes the blacklist check stricter."""
    pages, tags, _ = extract_refs(content or "")
    names = set(pages) | set(tags)
    for line, kind in classify((content or "").split("\n")):
        if kind != "property" or _prop_key(line) in HIDDEN_PROPERTIES:
            continue
        value = _PROP_RE.match(line).group(2) or ""
        for part in value.split(","):
            name = part.strip().removeprefix("#").strip()
            if name.startswith("[[") and name.endswith("]]"):
                name = name[2:-2]
            if name.strip():
                names.add(name.strip())
    return names


def journal_content(time: str, text: str) -> str:
    """A journal note as the owner writes them: `HH:MM text`.

    A task keeps its marker first (`TODO buy milk`, no time): Logseq reads a
    marker only at the very start of a block."""
    text = text.strip()
    if _MARKER_RE.match(text + " "):
        return text
    return f"{time} {text}"


# -- tasks ------------------------------------------------------------------


def _split_head(first: str) -> tuple[str, Optional[str], Optional[str], str]:
    """(heading, marker, priority, rest) of a block's first line, read the way
    `parse_marker` and `parse_priority` read them."""
    m = _MARKER_RE.match(first)
    if m:
        p = _PRIORITY_RE.search(m.group(3) or "")
        return m.group(1) or "", m.group(2), p.group(1).upper() if p else None, first[m.end():]
    m = _LEAD_PRIORITY_RE.match(first)
    if m:
        return m.group(1) or "", None, m.group(2).upper(), first[m.end():]
    h = _HEADING_RE.match(first)
    heading = h.group(1) if h else ""
    return heading, None, None, first[len(heading):]


def _join_head(heading: str, marker: Optional[str], priority: Optional[str], rest: str) -> str:
    head = " ".join(x for x in (marker, f"[#{priority}]" if priority else None) if x)
    if head and rest:
        head += " "
    return heading + head + rest


def date_stamp(kind: str, day: str, time: str = "") -> str:
    """`SCHEDULED: <2026-12-11 Fri>` (with ` 10:00` kept when the old stamp had a time)."""
    d = datetime.date.fromisoformat(day)
    return f"{kind}: <{day} {_WEEKDAYS[d.weekday()]}{time}>"


def _set_dates(lines: list[str], changes: dict) -> list[str]:
    kinds = classify(lines)
    stamps: dict[str, re.Match] = {}
    date_rows = [i for i, (_, kind) in enumerate(kinds) if kind == "date"]
    for i in date_rows:
        for m in _DATE_RE.finditer(lines[i]):
            stamps.setdefault(m.group(1), m)
    new: list[str] = []
    for kind in ("SCHEDULED", "DEADLINE"):
        key = kind.lower()
        old = stamps.get(kind)
        if key not in changes:
            if old:
                new.append(old.group(0))
            continue
        if changes[key] is None:
            continue
        t = _TIME_RE.search(old.group(3)) if old else None
        new.append(date_stamp(kind, changes[key], f" {t.group(1)}" if t else ""))
    # Under the title and the properties that follow it: Logseq's date picker
    # puts the line right under the title, and saving moves the properties
    # above it. Writing it there at once leaves Logseq nothing to move.
    dropped = set(date_rows)
    kept = [line for i, line in enumerate(lines) if i not in dropped]
    kept_kinds = [kind for i, (_, kind) in enumerate(kinds) if i not in dropped]
    at = 1
    while at < len(kept) and kept_kinds[at] == "property":
        at += 1
    return kept[:at] + new + kept[at:]


def rewrite_task(
    content: str,
    *,
    marker: Any = KEEP,
    priority: Any = KEEP,
    scheduled: Any = KEEP,
    deadline: Any = KEEP,
) -> str:
    """The content with the given fields changed (`None` removes one, `KEEP`
    leaves it). Properties, the logbook and every other line stay as they are."""
    lines = (content or "").split("\n")
    heading, old_marker, old_priority, rest = _split_head(lines[0])
    if marker is not KEEP or priority is not KEEP:
        lines[0] = _join_head(
            heading,
            old_marker if marker is KEEP else marker,
            old_priority if priority is KEEP else priority,
            rest,
        )
    changes = {k: v for k, v in (("scheduled", scheduled), ("deadline", deadline)) if v is not KEEP}
    if changes:
        lines = _set_dates(lines, changes)
    return "\n".join(lines)
