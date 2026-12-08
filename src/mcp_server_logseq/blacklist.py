"""Cross-cutting blacklist: exclude pages and redact blocks that reference them.

Applied to the output of every read tool:
  (A) page exclusion — a blacklisted page and its subpages are never returned.
  (B) block redaction — a block whose page-refs/tags point at a blacklisted page
      (or subpage) collapses, with its whole subtree, into a placeholder; this
      prevents leaks via mentions or block embeds.
  (C) taint — (B) only sees a block's own refs, so a child of a redacted block
      fetched on its own (read_block, a search hit, a pulled query row, a ((ref)))
      would come back whole. The server therefore loads, per call, every block whose
      `:block/path-refs` (its own refs, its ancestors' and its page) reach a
      blacklisted page — the *tainted* blocks — and redacts them by uuid.
  (D) raw values — a `datascript_query` that does not pull blocks returns bare
      values (`[:find ?content ...]`). Any string there that is a piece of a
      tainted block's text, or contains one, is replaced by a placeholder.

(C) and (D) close the direct reads. They do not stop a caller that probes the
content one predicate at a time (`[(clojure.string/starts-with? ?c "...")]` and a
count): the blacklist hides text, it is not a vault. Keep secrets out of the graph.

Pure functions over normalized blocks (see normalize.py); the server runs the
taint query (`taint_query`) and hands the rows to `Blacklist.load_taint`.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

DEFAULT_PLACEHOLDER = "<excluded block>"
EXCLUDED_VALUE = "<excluded value>"

# A raw string at least this long that is part of a tainted block's text is
# redacted (stops `re-find`/`subs` pulling the secret out in pieces).
MIN_PIECE = 4
# A raw string that contains a whole fragment of a tainted block's text is
# redacted when the fragment is at least this long (shorter ones are too generic).
MIN_FRAGMENT = 8

# Everything in a block's text that is a reference rather than its own words.
_REF_SPLIT_RE = re.compile(
    r"#\[\[[^\]]+\]\]|\[\[[^\]]+\]\]|\(\([0-9a-fA-F-]{36}\)\)|#[\w/_.-]+"
)
_PROP_LINE_RE = re.compile(r"^\s*[\w][\w.-]*::\s?.*$")


def canon_page_name(name: str) -> str:
    """Match Logseq's page-name identity: NFC, lowercased, slashes trimmed."""
    s = unicodedata.normalize("NFC", name or "").strip().lower()
    return s.strip("/")


def text_fragments(content: str) -> list[str]:
    """The block's own words: its text split at refs and tags, property lines dropped.

    Each fragment is an exact substring of `content`, so a raw value carrying the
    block's text is found with a plain `in`.
    """
    out: list[str] = []
    for line in (content or "").splitlines():
        if _PROP_LINE_RE.match(line):
            continue
        for piece in _REF_SPLIT_RE.split(line):
            piece = piece.strip()
            if piece:
                out.append(piece)
    return out


def taint_query(page: str) -> str:
    """Datalog for [name uuid content] of blocks whose path-refs reach `page` or a
    page whose name starts with it (subpages, and look-alikes the caller drops)."""
    prefix = json.dumps(canon_page_name(page), ensure_ascii=False)
    return (
        "[:find ?n ?u ?c :where [?p :block/name ?n] "
        f"[(clojure.string/starts-with? ?n {prefix})] "
        "[?b :block/path-refs ?p] [?b :block/uuid ?u] [?b :block/content ?c]]"
    )


class Blacklist:
    def __init__(self, pages: list[str], placeholder: str = DEFAULT_PLACEHOLDER) -> None:
        self._pages = [canon_page_name(p) for p in pages if p.strip()]
        self.placeholder = placeholder
        self._tainted: set[str] = set()
        self._fragments: list[str] = []

    @property
    def active(self) -> bool:
        return bool(self._pages)

    @property
    def pages(self) -> list[str]:
        """Canonical blacklisted page names (each also covers its subpages)."""
        return list(self._pages)

    def is_page_excluded(self, name: str) -> bool:
        """True if `name` equals or is a subpage of a blacklisted page."""
        c = canon_page_name(name)
        if not c:
            return False
        return any(c == p or c.startswith(p + "/") for p in self._pages)

    # -- taint -------------------------------------------------------------

    def load_taint(self, rows: list[Any]) -> "Blacklist":
        """Take `taint_query` rows [name, uuid, content]; keep those on excluded pages."""
        for row in rows or []:
            if not isinstance(row, list) or len(row) < 3:
                continue
            name, uuid, content = row[0], row[1], row[2]
            if not isinstance(name, str) or not self.is_page_excluded(name):
                continue
            if isinstance(uuid, str) and uuid:
                self._tainted.add(uuid)
            if isinstance(content, str):
                self._fragments.extend(text_fragments(content))
        # longest first: the containment check below finds a match sooner
        self._fragments = sorted(set(self._fragments), key=len, reverse=True)
        return self

    def is_tainted(self, uuid: Any) -> bool:
        return isinstance(uuid, str) and uuid in self._tainted

    def leaks(self, value: str) -> bool:
        """True if a raw string is a piece of a tainted block's text or contains one."""
        if not self._fragments or not isinstance(value, str):
            return False
        t = value.strip()
        if not t:
            return False
        for f in self._fragments:
            if len(t) >= MIN_PIECE and t in f:
                return True
            if len(f) >= MIN_FRAGMENT and f in value:
                return True
        return False

    def scrub(self, value: Any) -> Any:
        """Redact raw query values: tainted entities and strings that carry their text."""
        if isinstance(value, str):
            return EXCLUDED_VALUE if self.leaks(value) else value
        if isinstance(value, list):
            return [self.scrub(v) for v in value]
        if isinstance(value, dict):
            if self.is_tainted(value.get("uuid")):
                return EXCLUDED_VALUE
            return {k: self.scrub(v) for k, v in value.items()}
        return value

    # -- blocks ------------------------------------------------------------

    def _block_references_excluded(self, block: dict) -> bool:
        refs = list(block.get("page_refs") or []) + list(block.get("tags") or [])
        return any(self.is_page_excluded(r) for r in refs)

    def is_block_excluded(self, block: dict) -> bool:
        """Own refs hit the blacklist, or the block is tainted.

        A block pulled without its uuid (a partial pull pattern) cannot be matched
        by uuid, so its text is checked against the tainted blocks' text instead.
        """
        if self._block_references_excluded(block):
            return True
        uuid = block.get("uuid")
        if uuid:
            return self.is_tainted(uuid)
        raw = block.get("raw_content") or block.get("text") or ""
        return any(len(f) >= MIN_FRAGMENT and f in raw for f in self._fragments)

    def redact_block(self, block: dict) -> dict:
        """Return a collapsed placeholder for a redacted block (subtree dropped)."""
        return {
            "uuid": block.get("uuid"),
            "text": self.placeholder,
            "redacted": True,
            "status": None,
            "priority": None,
            "page_refs": [],
            "tags": [],
            "block_refs": [],
            "is_block_ref": False,
            "resolved_refs": [],
            "children": [],
        }

    def filter_blocks(self, blocks: list[dict]) -> list[dict]:
        """Recursively redact blocks that reference blacklisted pages or are tainted."""
        if not self.active:
            return blocks
        out: list[dict] = []
        for b in blocks:
            if self.is_block_excluded(b):
                out.append(self.redact_block(b))
            else:
                b = dict(b)
                b["children"] = self.filter_blocks(b.get("children") or [])
                out.append(b)
        return out
