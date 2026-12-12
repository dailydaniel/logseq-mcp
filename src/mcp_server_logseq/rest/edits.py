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


def _prop_key(line: str) -> str:
    m = _PROP_RE.match(line)
    return m.group(1).lower() if m else ""


def comparable(content: str) -> str:
    """What two block texts must share to count as the same.

    Logseq-managed lines are left out (hidden properties, the LOGBOOK drawer),
    and property and date lines are compared as sets: on save Logseq moves
    them (`id::` up under the title, SCHEDULED below the properties) and may
    change a key's case, none of which changes the block. Every other line —
    text, code, a PROPERTIES drawer — is compared in order."""
    text: list[str] = []
    props: list[str] = []
    dates: list[str] = []
    for line, kind in classify((content or "").split("\n")):
        if kind == "logbook":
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
    """The content without its `:LOGBOOK:` drawer (a closed one, outside code).

    An edit from the app never carries the logbook: Logseq keeps the block's
    current one when the new text has none, and a stale copy from the phone
    would drop the CLOCK lines written since."""
    return "\n".join(
        line for line, kind in classify((content or "").split("\n")) if kind != "logbook"
    )


# Innermost `[[link]]`, and the target of an org-style `[[link][label]]`.
_INNER_LINK_RE = re.compile(r"\[\[([^\[\]]+)\]")
_TRAILING_PUNCT = ".,;:!?)\"'»”’"


def referenced_pages(content: str) -> set[str]:
    """Every page a text might make Logseq reference — on purpose too many.

    Links (also nested ones and `[[target][label]]`), tags (also without
    trailing punctuation: `#x.`), property names (Logseq makes a page of each
    one that is not built in) and property values, comma by comma. A name
    counted that Logseq would not ref only makes the blacklist check stricter;
    one it would ref and this missed would hide the written block from the app."""
    text = content or ""
    pages, tags, _ = extract_refs(text)
    names = set(pages) | set(tags) | set(_INNER_LINK_RE.findall(text))
    for line, kind in classify(text.split("\n")):
        if kind != "property":
            continue
        m = _PROP_RE.match(line)
        key = m.group(1)
        if key.lower() in HIDDEN_PROPERTIES:  # Logseq refs neither their names nor values
            continue
        names.add(key)
        for part in (m.group(2) or "").split(","):
            name = part.strip().lstrip("#").strip()
            if name.startswith("[[") and name.endswith("]]"):
                name = name[2:-2]
            names.add(name)
    out = set()
    for name in names:
        for candidate in (name, name.rstrip(_TRAILING_PUNCT)):
            if candidate.strip():
                out.add(candidate.strip())
    return out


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


class Unsupported(ValueError):
    """The block's shape is one `rewrite_task` will not touch."""


_STAMP_KEY_RE = re.compile(r"(SCHEDULED|DEADLINE):")


def _set_dates(lines: list[str], changes: dict) -> list[str]:
    kinds = classify(lines)
    stamps: dict[str, re.Match] = {}
    date_rows = [i for i, (_, kind) in enumerate(kinds) if kind == "date"]
    for i in date_rows:
        found = list(_DATE_RE.finditer(lines[i]))
        if len(found) != len(_STAMP_KEY_RE.findall(lines[i])):
            # `SCHEDULED: <someday>`: rewriting the line would drop it.
            raise Unsupported("the block has a date line the server cannot read")
        for m in found:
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
    leaves it). Properties, the logbook and every other line stay as they are.
    Raises `Unsupported` for a block that does not start with a text line, or
    whose date lines it cannot read."""
    lines = (content or "").split("\n")
    if classify(lines)[0][1] != "text":
        # A first line that is a property, code, a drawer or a date is no task title.
        raise Unsupported("the block does not start with a line of text")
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
