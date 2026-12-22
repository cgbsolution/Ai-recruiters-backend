"""
Fractional ranks for board cards.

A card's position in a column is a string; cards sort by plain string
comparison. Moving a card computes a new string strictly between its two
neighbours, so a move touches exactly one row and never renumbers a column.

Alphabet: 0-9 then a-z (one case only, so ordering is the same byte-wise and
under any database collation). A generated rank never ends in "0", which keeps
a gap below every rank.

New cards get a rank from the job's creation time, newest first
(`rank_for_time`): fixed width, so ranks don't grow as jobs arrive.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional

DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
BASE = len(DIGITS)
_INDEX = {c: i for i, c in enumerate(DIGITS)}
_TIME_WIDTH = 9  # 36**9 ms ≈ 3,200 years
# Repeatedly dropping cards at the very top of a column lengthens the new
# rank by about one character every five moves. Past this length the column
# is renumbered with spread() (board.move), well inside the 64-char column.
MAX_LEN = 24


def _digit(s: str, i: int, default: int) -> int:
    return _INDEX[s[i]] if i < len(s) else default


def valid(rank: Optional[str]) -> bool:
    return bool(rank) and all(c in _INDEX for c in rank) and not rank.endswith("0")


def between(low: Optional[str], high: Optional[str]) -> str:
    """A rank strictly greater than `low` and strictly less than `high`.
    None means "no bound" (start or end of the column)."""
    low = low or ""
    if high is not None and not low < high:
        raise ValueError("low must sort before high")
    out = []
    i = 0
    while True:
        lo = _digit(low, i, 0)
        hi = _digit(high, i, BASE) if high is not None else BASE
        if lo == hi:
            out.append(DIGITS[lo])
            i += 1
            continue
        mid = (lo + hi) // 2
        if mid > lo:
            out.append(DIGITS[mid])
            return "".join(out)
        # hi == lo + 1: keep lo here; everything after it is below `high` already.
        out.append(DIGITS[lo])
        i += 1
        high = None


def rank_for_time(when: Optional[datetime]) -> str:
    """Fixed-width rank, later times first."""
    when = when or datetime.utcnow()
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    ms = max(0, int(when.timestamp() * 1000))
    n = max(1, BASE ** _TIME_WIDTH - 1 - ms)
    out = []
    for _ in range(_TIME_WIDTH):
        n, r = divmod(n, BASE)
        out.append(DIGITS[r])
    s = "".join(reversed(out))
    # Keep the "never ends in 0" rule so between() always has room below it.
    return s if not s.endswith("0") else s[:-1] + "1"


def spread(n: int) -> List[str]:
    """n fixed-width ranks, evenly spaced and in order, for renumbering a
    column whose ranks have grown long. The first digit stays below "z", so
    cards renumbered here still sort above newly arrived cards (rank_for_time
    ranks start with "z")."""
    if n <= 0:
        return []
    width = 2
    while 35 * BASE ** (width - 1) < (n + 1) * 4:
        width += 1
    step = (35 * BASE ** (width - 1)) // (n + 1)
    out = []
    for i in range(1, n + 1):
        v = i * step
        digits = []
        for _ in range(width):
            v, r = divmod(v, BASE)
            digits.append(DIGITS[r])
        s = "".join(reversed(digits))
        out.append(s if not s.endswith("0") else s[:-1] + "1")  # step >= 4: no collision
    return out


def place(after_rank: Optional[str], before_rank: Optional[str]) -> str:
    """Rank for a card dropped below `after_rank` and above `before_rank`.

    Neighbours read from the database may have moved since the client drew
    the column; if they are now out of order, the card goes just below
    `after_rank` (or just above `before_rank` when that is all there is)."""
    after_rank = after_rank if valid(after_rank) else None
    before_rank = before_rank if valid(before_rank) else None
    if after_rank is not None and before_rank is not None and after_rank >= before_rank:
        before_rank = None
    return between(after_rank, before_rank)
