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

from ..normalize import _MARKER_RE, MARKERS

# A property line: `key:: value` or `key::`. Logseq needs whitespace (or the end
# of the line) after `::`, so `std::vector` is text. Keys may be non-ASCII.
_PROP_RE = re.compile(r"^\s*([^\s:][^\s:]*)::(?:\s+(.*))?$")
# A line holding only SCHEDULED/DEADLINE stamps (one or both).
_DATE_LINE_RE = re.compile(r"^\s*(?:(?:SCHEDULED|DEADLINE):\s*<[^>]*>\s*)+$")
_DATE_RE = re.compile(r"(SCHEDULED|DEADLINE):\s*<(\d{4}-\d{2}-\d{2})([^>]*)>")
# Org-style repeaters: `+1w`, `++1w`, `.+1w` (h/d/w/m/y).
_REPEATER_RE = re.compile(r"(?:^|\s)(?:\.\+|\+\+|\+)\d+[hdwmy]\b")
# A priority with no marker before it: `[#A] text` (Logseq reads it only here
# or right after the marker, never mid-sentence).
_LEAD_PRIORITY_RE = re.compile(r"^(\s*#+\s+)?\[#([ABCabc])\]\s*")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_DRAWER_RE = re.compile(r"^\s*:(LOGBOOK|PROPERTIES):\s*$", re.IGNORECASE)
_END_RE = re.compile(r"^\s*:END:\s*$", re.IGNORECASE)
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


def _lines(content: str) -> list[tuple[str, str]]:
    """Each line of a block with its kind: text, code (inside a fence, kept
    verbatim), logbook (the LOGBOOK drawer), drawer (a PROPERTIES drawer),
    property or date."""
    return classify((content or "").splitlines())


def _closes(lines: list[str], start: int) -> bool:
    """A drawer opened at `start` has its `:END:` before any code fence."""
    for line in lines[start + 1:]:
        if _END_RE.match(line):
            return True
        if _FENCE_RE.match(line):
            return False
    return False


def classify(lines: list[str]) -> list[tuple[str, str]]:
    """`_lines` for lines already split (the writes split on "\n" only).

    A `:LOGBOOK:` or `:PROPERTIES:` line opens a drawer only when an `:END:`
    closes it: an unclosed one is the owner's text, and treating the rest of
    the block as a drawer would hide it — or drop it on a write."""
    out: list[tuple[str, str]] = []
    in_fence = False
    drawer: Optional[str] = None
    for i, line in enumerate(lines):
        if drawer:
            out.append((line, drawer))
            if _END_RE.match(line):
                drawer = None
            continue
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append((line, "code"))
            continue
        if in_fence:
            out.append((line, "code"))
            continue
        m = _DRAWER_RE.match(line)
        if m and _closes(lines, i):
            drawer = "logbook" if m.group(1).upper() == "LOGBOOK" else "drawer"
            out.append((line, drawer))
        elif _DATE_LINE_RE.match(line):
            out.append((line, "date"))
        elif _PROP_RE.match(line):
            out.append((line, "property"))
        else:
            out.append((line, "text"))
    return out


def parse_properties(content: str) -> dict[str, str]:
    """`key:: value` lines of a block (outside code), without Logseq's `id`."""
    out: dict[str, str] = {}
    for line, kind in _lines(content):
        if kind == "property":
            m = _PROP_RE.match(line)
            if m.group(1).lower() != "id":
                out[m.group(1)] = (m.group(2) or "").strip()
    return out


def parse_dates(content: str) -> tuple[Optional[str], Optional[str], bool]:
    """(scheduled, deadline, repeats) from SCHEDULED:/DEADLINE: lines."""
    scheduled = deadline = None
    repeats = False
    for line, kind in _lines(content):
        if kind != "date":
            continue
        for m in _DATE_RE.finditer(line):
            kind_, day, rest = m.group(1), m.group(2), m.group(3)
            if kind_ == "SCHEDULED" and scheduled is None:
                scheduled = day
            elif kind_ == "DEADLINE" and deadline is None:
                deadline = day
            if _REPEATER_RE.search(rest):
                repeats = True
    return scheduled, deadline, repeats


def parse_priority(content: str, marker_priority: Optional[str]) -> Optional[str]:
    """The priority right after the marker, else one leading the block."""
    if marker_priority:
        return marker_priority.upper()
    m = _LEAD_PRIORITY_RE.match(content or "")
    return m.group(2).upper() if m else None


def block_text(content: str) -> str:
    """Display text: no marker, priority, drawers, property or date lines."""
    text = "\n".join(line for line, kind in _lines(content) if kind in ("text", "code"))
    stripped = _MARKER_RE.sub("", text, count=1)
    if stripped == text:
        stripped = _LEAD_PRIORITY_RE.sub(lambda m: m.group(1) or "", text, count=1)
    return re.sub(r"\n{3,}", "\n\n", stripped).strip()


def is_property_only(content: str) -> bool:
    """A block whose every non-empty line is a property (a page's pre-block)."""
    kinds = [kind for line, kind in _lines(content) if line.strip()]
    return bool(kinds) and all(k == "property" for k in kinds)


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
            "blocks": [u for u in norm.get("block_refs") or [] if is_uuid(u)],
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
