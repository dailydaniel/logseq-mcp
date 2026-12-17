"""Flashcard scheduling as Logseq does it (contract §6 "Cards"). Pure, no I/O.

A card is a block tagged `#card`; its whole state is six block properties
(`CARD_PROPS`), the ones Logseq's own review writes. The next state is
computed with SM-5 ported one to one from Logseq 0.10.x
`frontend/extensions/srs.cljs`, with the graph's optimal-factor matrix
(`logseq/srs-of-matrix.edn`, read only) and the `:srs/*` settings from
`config.edn`. The ported details that differ from a naive port, each pinned
by a test:

- the interval comes from the matrix *after* this review's update (made in
  memory only: the file is Logseq's);
- the matrix is looked up with the ease factor rounded to two decimals, the
  way the stored keys are: Logseq's own intervals in real graphs match those
  hits (`M[2][2.32] × M[1][2.32]` after 2.22 + 0.1), not the fallback an exact
  float key would give;
- rounding is JavaScript's `Math.round` (half up), not Python's `round`;
- the next schedule is the review time plus `24 × interval` *whole* hours:
  Logseq adds the hours with `setUTCHours`, which truncates the fraction;
- numbers are written the JavaScript way (`4`, not `4.0`; `-1` when
  forgotten); times as UTC ISO-8601 with milliseconds;
- the string `nil` (Logseq's card reset) reads as empty; whole numbers may be
  stored as numbers and fractions as strings — both read the same.

After a "forgotten" (1) the card is due at 00:00 of the day after the review,
in the server's time zone, as Logseq's button sets it — not at once.
"""

from __future__ import annotations

import datetime
import math
import re
from dataclasses import dataclass
from typing import Any, Optional

from .blocks import _PROP_RE, classify

CARD_PROPS = (
    "card-last-interval",
    "card-repeats",
    "card-ease-factor",
    "card-next-schedule",
    "card-last-reviewed",
    "card-last-score",
)
GRADES = (1, 3, 5)  # Logseq's buttons: forgotten, hard (took a while), remembered
DEFAULT_EASE = 2.5
MIN_EASE = 1.3
MATRIX_PATH = "logseq/srs-of-matrix.edn"
CONFIG_PATH = "logseq/config.edn"

Matrix = dict[int, dict[float, float]]


@dataclass(frozen=True)
class Settings:
    """`:srs/learning-fraction` and `:srs/initial-interval` (Logseq's defaults)."""

    learning_fraction: float = 0.5
    initial_interval: float = 4


# -- JavaScript numbers ---------------------------------------------------------

_JS_FLOAT_RE = re.compile(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)")
_JS_INT_RE = re.compile(r"^\s*([+-]?\d+)")


def js_round(x: float) -> int:
    """`Math.round`: the nearest integer, halves toward +∞."""
    f = math.floor(x)
    return f + 1 if x - f >= 0.5 else f


def fix2f(n: float) -> float:
    """Logseq's `fix-2f`: `(/ (Math/round (* 100 n)) 100)`."""
    return js_round(100 * n) / 100


def js_number(v: float) -> str:
    """A number as JavaScript prints it: `4`, `-1`, `2.36`."""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return repr(v) if isinstance(v, float) else str(v)


def _plain(v: float):
    """A JSON number: whole values as ints, the rest as floats."""
    return int(v) if float(v).is_integer() else float(v)


def parse_float(value: Any) -> Optional[float]:
    """`parseFloat`, with NaN (and `nil`, empty) as None."""
    m = _JS_FLOAT_RE.match(str(value)) if value is not None else None
    if not m:
        return None
    v = float(m.group(1))
    return v if math.isfinite(v) else None


def parse_int(value: Any) -> Optional[int]:
    """`parseInt`, with NaN (and `nil`, empty) as None."""
    m = _JS_INT_RE.match(str(value)) if value is not None else None
    return int(m.group(1)) if m else None


# -- times ----------------------------------------------------------------------


def parse_time(value: Any) -> Optional[datetime.datetime]:
    """A card time (`2026-01-02T03:04:05.678Z`) → an aware datetime, else None.
    A time without an offset is UTC, as Logseq writes them."""
    if not isinstance(value, str) or not value.strip() or value.strip() == "nil":
        return None
    try:
        t = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else t.replace(tzinfo=datetime.timezone.utc)


def to_millis(t: datetime.datetime) -> datetime.datetime:
    """The instant in UTC, cut to whole milliseconds (a JavaScript Date)."""
    t = t.astimezone(datetime.timezone.utc)
    return t.replace(microsecond=t.microsecond // 1000 * 1000)


def format_time(t: datetime.datetime) -> str:
    """Logseq's `(tc/to-string ...)`: UTC, milliseconds, `Z`."""
    t = to_millis(t)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def same_instant(a: Optional[datetime.datetime], b: Optional[datetime.datetime]) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return to_millis(a) == to_millis(b)


def tomorrow_midnight(at: datetime.datetime, tz: Optional[datetime.tzinfo] = None) -> datetime.datetime:
    """00:00 of the day after `at`, in `tz` (None: the server's local zone, `TZ`)."""
    if tz is None:
        day = at.astimezone().date() + datetime.timedelta(days=1)
        return datetime.datetime.combine(day, datetime.time()).astimezone()
    day = at.astimezone(tz).date() + datetime.timedelta(days=1)
    return datetime.datetime.combine(day, datetime.time(), tzinfo=tz)


def plus_interval(at: datetime.datetime, days: float) -> datetime.datetime:
    """`(t/plus at (t/hours (* 24 days)))`: cljs-time sets `getUTCHours() + 24 × days`
    with `setUTCHours`, which drops the fraction — whole hours only."""
    at = to_millis(at)
    hour = at.hour
    return at + datetime.timedelta(hours=int(hour + 24 * days) - hour)


# -- the matrix and settings ------------------------------------------------------


def _ef_key(ef: float) -> float:
    return round(float(ef), 2)


def parse_matrix(text: Optional[str]) -> Matrix:
    """`srs-of-matrix.edn` (`{n {ef of, …}, …}`) → `{n: {ef: of}}`; empty if absent
    or unreadable, which is what Logseq starts from."""
    matrix: Matrix = {}
    for n, body in re.findall(r"(\d+)\s*\{([^{}]*)\}", text or ""):
        nums = re.findall(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", body)
        matrix[int(n)] = {_ef_key(float(k)): float(v) for k, v in zip(nums[0::2], nums[1::2])}
    return matrix


def _edn_number(text: str, key: str) -> Optional[float]:
    for line in text.splitlines():
        code = line.split(";", 1)[0]  # an EDN comment runs to the end of the line
        m = re.search(re.escape(key) + r"\s+(-?\d+(?:\.\d+)?)(?![\w.])", code)
        if m:
            return float(m.group(1))
    return None


def parse_settings(config_text: Optional[str]) -> Settings:
    """The `:srs/*` numbers from `config.edn` (commented-out ones ignored);
    Logseq's defaults where they are missing or out of range."""
    text = config_text or ""
    fraction = _edn_number(text, ":srs/learning-fraction")
    initial = _edn_number(text, ":srs/initial-interval")
    default = Settings()
    return Settings(
        learning_fraction=fraction if fraction is not None and 0 < fraction <= 1 else default.learning_fraction,
        initial_interval=initial if initial is not None and initial > 0 else default.initial_interval,
    )


# -- SM-5 ------------------------------------------------------------------------


def _get_of(matrix: Matrix, n: int, ef: float, settings: Settings) -> float:
    v = matrix.get(n, {}).get(_ef_key(ef))
    if v is not None:
        return v
    return settings.initial_interval if n <= 1 else ef


def _interval(n: int, ef: float, matrix: Matrix, settings: Settings) -> float:
    if n <= 1:
        return _get_of(matrix, 1, ef, settings)
    return _get_of(matrix, n, ef, settings) * _interval(n - 1, ef, matrix, settings)


def next_interval(
    repeats: int, ef: Optional[float], quality: int, matrix: Matrix, settings: Settings = Settings()
) -> tuple[float, int, float]:
    """`next-interval` → (interval in days, repeats, ease factor)."""
    ef = DEFAULT_EASE if ef is None else ef
    next_ef = ef + (0.1 - (5 - quality) * (0.08 + 0.02 * (5 - quality)))
    next_ef = MIN_EASE if next_ef < MIN_EASE else next_ef
    of = _get_of(matrix, repeats, ef, settings)
    of_new = of * (0.72 + quality * 0.07)
    lf = settings.learning_fraction
    updated = {k: dict(v) for k, v in matrix.items()}
    updated.setdefault(repeats, {})[_ef_key(ef)] = fix2f((1 - lf) * of + lf * of_new)
    if quality < 3:
        return -1, 1, ef  # start over, ease factor unchanged
    return fix2f(_interval(repeats, next_ef, updated, settings)), repeats + 1, fix2f(next_ef)


def review(
    props: dict[str, str],
    score: int,
    at: datetime.datetime,
    matrix: Matrix,
    settings: Settings = Settings(),
    tz: Optional[datetime.tzinfo] = None,
) -> dict[str, str]:
    """A card's properties + a grade given at `at` → the six new property values."""
    state = card_props(props)
    repeats = parse_int(state.get("card-repeats")) or 0
    ef = parse_float(state.get("card-ease-factor"))
    interval, next_repeats, next_ef = next_interval(repeats, ef, score, matrix, settings)
    if score == 1:
        nxt = tomorrow_midnight(at, tz)
    else:
        nxt = plus_interval(at, max(interval, 0))
    return {
        "card-last-interval": js_number(interval),
        "card-repeats": str(next_repeats),
        "card-ease-factor": js_number(next_ef),
        "card-next-schedule": format_time(nxt),
        "card-last-reviewed": format_time(at),
        "card-last-score": str(score),
    }


# -- reading a card ---------------------------------------------------------------


def card_props(props: dict[str, str]) -> dict[str, str]:
    """The `card-*` properties, keys lowercased. Of keys that differ only in case the first
    wins; a key repeated on several lines arrives here already last-wins (`parse_properties`).
    Either way a review rewrites all six, so the duplicates go."""
    out: dict[str, str] = {}
    for k, v in props.items():
        key = k.lower()
        if key in CARD_PROPS and key not in out:
            out[key] = v
    return out


def _repeats(props: dict[str, str]) -> Optional[int]:
    return parse_int(card_props(props).get("card-repeats"))


def is_new(props: dict[str, str]) -> bool:
    """Never reviewed: no repeats yet."""
    return (_repeats(props) or 0) < 1


def is_forgotten(props: dict[str, str]) -> bool:
    return parse_int(card_props(props).get("card-last-score")) == 1


def next_schedule(props: dict[str, str]) -> Optional[datetime.datetime]:
    return parse_time(card_props(props).get("card-next-schedule"))


def last_reviewed(props: dict[str, str]) -> Optional[datetime.datetime]:
    return parse_time(card_props(props).get("card-last-reviewed"))


def is_due(props: dict[str, str], now: datetime.datetime) -> bool:
    """Logseq's `query-scheduled`: never repeated, no readable schedule, or a
    schedule already past."""
    repeats = _repeats(props)
    if repeats is None or repeats < 1:
        return True
    nxt = next_schedule(props)
    return nxt is None or nxt < now


def state(props: dict[str, str]) -> dict:
    """The `state` of a `Card`: the card-* properties, parsed."""
    p = card_props(props)
    interval = parse_float(p.get("card-last-interval"))
    ease = parse_float(p.get("card-ease-factor"))
    nxt, last = p.get("card-next-schedule"), p.get("card-last-reviewed")
    return {
        "interval": None if interval is None else _plain(interval),
        "repeats": parse_int(p.get("card-repeats")) or 0,
        "ease": _plain(DEFAULT_EASE if ease is None else ease),
        "next": nxt.strip() if parse_time(nxt) else None,
        "last_reviewed": last.strip() if parse_time(last) else None,
        "last_score": parse_int(p.get("card-last-score")),
    }


# -- writing a card -----------------------------------------------------------------


class Unwritable(ValueError):
    """The block has no place for new property lines (its first line is code,
    a drawer or a date)."""


def set_card_props(content: str, new: dict[str, str]) -> str:
    """The content with the six card-* lines set to `new`; nothing else changes.

    An existing card-* line is rewritten where it stands (a repeated one is
    dropped). Missing ones go where Logseq's `insert-property` puts them: after
    the property lines that follow the block's first line, or right under that
    line when it has none — also in a block of several lines of text."""
    out: list[str] = []
    seen: set[str] = set()
    for line, kind in classify((content or "").split("\n")):
        m = _PROP_RE.match(line) if kind == "property" else None
        key = m.group(1).lower() if m else ""
        if key in CARD_PROPS:
            if key not in seen:
                seen.add(key)
                out.append(f"{key}:: {new[key]}")
            continue
        out.append(line)
    missing = [f"{k}:: {new[k]}" for k in CARD_PROPS if k not in seen]
    if not missing:
        return "\n".join(out)
    out_kinds = classify(out)
    if out_kinds[0][1] == "text":
        at = 1
    elif out_kinds[0][1] == "property":
        at = 0
    else:
        raise Unwritable("the card does not start with a line of text")
    while at < len(out) and out_kinds[at][1] == "property":
        at += 1
    return "\n".join(out[:at] + missing + out[at:])
