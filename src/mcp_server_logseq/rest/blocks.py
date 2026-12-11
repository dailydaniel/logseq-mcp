"""App API types (contract §5) built from normalized blocks. Pure, no I/O.

The MCP output stays as it is; these are separate, stable shapes for Swift
`Codable`: every field is always present, empty is `null` or `[]`.

- `content` is the raw block as in the file.
- `text` is for display: no marker, priority, property lines, SCHEDULED /
  DEADLINE lines or LOGBOOK. `((uuid))` refs stay in it; the response's
  `resolved` map says how to render them.
- `properties` are read from the content's `key:: value` lines (not from the
  API's properties map, whose keys come camelCased from one endpoint and
  kebab-cased from another). Values are the raw text after `::`.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Optional

from ..normalize import MARKERS, display_text

_PROP_RE = re.compile(r"^\s*([A-Za-z0-9_][\w.\-/]*)::\s?(.*)$")
_DATE_LINE_RE = re.compile(
    r"^\s*(SCHEDULED|DEADLINE):\s*<(\d{4}-\d{2}-\d{2})([^>]*)>\s*$", re.MULTILINE
)
# Org-style repeaters: `+1w`, `++1w`, `.+1w` (h/d/w/m/y).
_REPEATER_RE = re.compile(r"(?:^|\s)(?:\.\+|\+\+|\+)\d+[hdwmy]\b")
_PRIORITY_RE = re.compile(r"\[#([ABCabc])\]")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

PLACEHOLDER = "<excluded block>"


def is_uuid(value: str) -> bool:
    return bool(_UUID_RE.match(value or ""))


def iso_day(journal_day: Any) -> Optional[str]:
    """Logseq's `journal-day` int (20261211) → `2026-12-11`."""
    if isinstance(journal_day, int) and 10000101 <= journal_day <= 99991231:
        s = str(journal_day)
        try:
            return datetime.date(int(s[:4]), int(s[4:6]), int(s[6:])).isoformat()
        except ValueError:
            return None
    return None


def parse_properties(content: str) -> dict[str, str]:
    """`key:: value` lines of a block, without Logseq's `id`."""
    out: dict[str, str] = {}
    for line in (content or "").splitlines():
        m = _PROP_RE.match(line)
        if m and m.group(1).lower() != "id":
            out[m.group(1)] = m.group(2).strip()
    return out


def parse_dates(content: str) -> tuple[Optional[str], Optional[str], bool]:
    """(scheduled, deadline, repeats) from SCHEDULED:/DEADLINE: lines."""
    scheduled = deadline = None
    repeats = False
    for m in _DATE_LINE_RE.finditer(content or ""):
        kind, day, rest = m.group(1), m.group(2), m.group(3)
        if kind == "SCHEDULED" and scheduled is None:
            scheduled = day
        elif kind == "DEADLINE" and deadline is None:
            deadline = day
        if _REPEATER_RE.search(rest):
            repeats = True
    return scheduled, deadline, repeats


def parse_priority(content: str, marker_priority: Optional[str]) -> Optional[str]:
    if marker_priority:
        return marker_priority.upper()
    first_line = (content or "").split("\n", 1)[0]
    m = _PRIORITY_RE.search(first_line)
    return m.group(1).upper() if m else None


def block_text(content: str) -> str:
    """Display text: the MCP display text minus date lines and a priority tag."""
    text = display_text(_DATE_LINE_RE.sub("", content or ""))
    first, sep, rest = text.partition("\n")
    first = re.sub(r"\s{2,}", " ", _PRIORITY_RE.sub("", first, count=1)).strip()
    text = first + sep + rest
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def is_property_only(content: str) -> bool:
    """A block whose every non-empty line is a property (a page's pre-block)."""
    lines = [ln for ln in (content or "").splitlines() if ln.strip()]
    return bool(lines) and all(_PROP_RE.match(ln) for ln in lines)


def redacted_block(uuid: Optional[str]) -> dict:
    return {
        "uuid": uuid,
        "content": "",
        "text": PLACEHOLDER,
        "marker": None,
        "priority": None,
        "scheduled": None,
        "deadline": None,
        "repeats": False,
        "refs": {"pages": [], "tags": [], "blocks": []},
        "properties": {},
        "redacted": True,
        "children": [],
    }


def to_block(norm: dict, *, children: bool = True) -> dict:
    """A normalized block (normalize.py, after the blacklist filter) → `Block`."""
    if norm.get("redacted"):
        return redacted_block(norm.get("uuid"))
    content = norm.get("raw_content") or ""
    scheduled, deadline, repeats = parse_dates(content)
    marker = norm.get("status")
    return {
        "uuid": norm.get("uuid"),
        "content": content,
        "text": block_text(content),
        "marker": marker if marker in MARKERS else None,
        "priority": parse_priority(content, norm.get("priority")),
        "scheduled": scheduled,
        "deadline": deadline,
        "repeats": repeats,
        "refs": {
            "pages": list(norm.get("page_refs") or []),
            "tags": list(norm.get("tags") or []),
            "blocks": list(norm.get("block_refs") or []),
        },
        "properties": parse_properties(content),
        "redacted": False,
        "children": [to_block(c) for c in norm.get("children") or []] if children else [],
    }


def to_task(norm: dict) -> dict:
    """`Task` = `Block` + `{page, journal_day}`; tasks come without children."""
    task = to_block(norm, children=False)
    task["page"] = norm.get("page")
    task["journal_day"] = iso_day(norm.get("journal_day"))
    return task


def block_ref_uuids(blocks: list[dict]) -> list[str]:
    """Every `((uuid))` referenced from these `Block`s (and their children), in order."""
    seen: set[str] = set()
    out: list[str] = []

    def walk(items: list[dict]) -> None:
        for b in items:
            for u in b["refs"]["blocks"]:
                if u not in seen:
                    seen.add(u)
                    out.append(u)
            walk(b["children"])

    walk(blocks)
    return out
