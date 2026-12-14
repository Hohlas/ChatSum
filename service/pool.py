"""How much untried material the campaign still has.

The daily report has to answer ONE question about supply: is the pile of chats
worth pitching empty yet, or is it time to look for new catalogues? The plan
itself cannot answer it — every target in it has already been tried at least
once, so «сколько непроверенных в плане» is always zero once the campaign has
run for a week.

The answer lives in the files the finder writes: `tools/find_chats.py` stores
every group it ever found, and most of those rows were never imported into a
plan. Counting them honestly means applying the SAME rules the plan was built
with (`tools/make_plan.py`), not a second opinion: a report that promises a
thousand «free» chats and a planner that then picks twelve is worse than no
number at all. So the selection itself is not reimplemented here — `pick()` is
called with the planner's defaults, and a missing tool or file yields None
(«не удалось посчитать») instead of a guess.
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set

# The files `tools/find_chats.py` leaves behind, in the order they are read.
# The shortlist is a subset of the harvest, so duplicates are expected and are
# dropped by name.
DEFAULT_POOL_FILES = ("chats_found.csv", "chats_shortlist.csv")


def ref_key(value: Optional[str]) -> str:
    """`@name`, `t.me/name`, `https://t.me/name` -> `name` (lower case)."""
    text = (value or "").strip().lower()
    for prefix in ("https://", "http://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    if text.startswith("t.me/"):
        text = text[len("t.me/"):]
    return text.lstrip("@").strip("/")


def read_rows(paths: Iterable[str]) -> List[Dict[str, str]]:
    """Every distinct chat from the pool files, by username.

    A row without a public username is skipped: the plan addresses chats as
    `@name` (`service/refs.py`), so such a row cannot be imported without a
    human decision about an invite link.
    """
    seen: Set[str] = set()
    rows: List[Dict[str, str]] = []
    import csv

    for path in paths:
        try:
            handle = open(path, newline="", encoding="utf-8-sig")
        except OSError:
            continue
        with handle:
            try:
                for row in csv.DictReader(handle):
                    name = ref_key(row.get("username"))
                    if not name or name in seen:
                        continue
                    seen.add(name)
                    rows.append(row)
            except Exception:
                # A half-written file must not break the report: the number is
                # decoration next to the campaign, not its fuel gauge.
                continue
    return rows


def candidates(paths: Iterable[str], tried: Set[str],
               min_online_abs: int = 100) -> Optional[dict]:
    """`{"total": n, "unknown_language": m}` — chats the plan has not taken yet.

    None means «could not count» (no planner available), which the report says
    out loud instead of printing a zero.
    """
    try:
        import argparse

        from tools import make_plan
    except Exception:
        return None
    rows = [row for row in read_rows(paths)
            if ref_key(row.get("username")) not in tried]
    args = argparse.Namespace(
        language="", cluster="", exclude_title="", exclude_ref="",
        keep_boards=False, keep_dev=False, keep_ua=False,
        min_members=1000, max_members=50000,
        min_online_abs=int(min_online_abs), min_online=5.0,
        limit=10 ** 6, per_cluster=10 ** 6)
    chosen, _skipped_ua = make_plan.pick(rows, args)
    unknown = sum(1 for row in chosen if not (row.get("language") or "").strip())
    return {"total": len(chosen), "unknown_language": unknown}


async def count(cfg, db, min_online_abs: int = 100) -> Optional[dict]:
    """The pool for the current campaign owner, or None when unknown."""
    import asyncio
    import os

    raw = str(getattr(cfg, "outreach_pool", "") or "")
    paths = [part.strip() for part in raw.split(",")
             if part.strip() and os.path.exists(part.strip())]
    if not paths:
        # No file at all is not «zero chats left»: it is «the number is
        # unknown», and the report says so instead of scaring the owner with a
        # warning about an empty pool.
        return None
    # Every chat the service already has: all campaigns (a chat refused by one
    # is not a discovery of the next) AND the chats the owner serves himself
    # (a schedule, a chat claimed by hand) — the same set the top-up excludes,
    # so the number read here and the number the campaign takes cannot differ.
    rows = await db.list_outreach_refs()
    rows += await db.personal_chat_refs(
        int(getattr(cfg, "outreach_owner_id", 0) or 0) or None)
    tried = {ref_key(row["username"]) or ref_key(row["ref"]) for row in rows}
    tried.discard("")
    # ~2.5 s of regular expressions over eighteen thousand rows: in a thread,
    # so the loop keeps answering Telegram while the number is counted. It runs
    # once a day, and a stalled polling connection is a worse price than a
    # slower number.
    return await asyncio.to_thread(candidates, paths, tried, min_online_abs)
