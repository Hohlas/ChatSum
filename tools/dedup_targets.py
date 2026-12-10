#!/usr/bin/env python3
"""One chat, one account: the account that never posted there yields and leaves.

Why: in the database a chat is a row of a CAMPAIGN, and every campaign is served
by the same passes — so a chat that crawled back into a second plan is served
twice. On 2.12.2026 the daily top-up refilled `wave-2` with 68 chats of
`pilot-ru`: two accounts sat in one chat, one of them was banned there for it,
and another chat stood one tick away from two digests.

The owner's rule (2.12.2026): when two accounts are inside one chat, the account
that has NEVER published there yields — the established account keeps the chat.
The tool closes the yielding rows (`blocked`, reason
`duplicate_posted_elsewhere`) and the running service's leave step cancels the
join request / leaves the chat (`service/outreach.py::leave_tick`). This tool
needs no Telegram session and no secrets: only the DB.

What it deliberately does NOT decide — and leaves for the owner:

* nobody has published in the chat yet: no evidence to prefer an account;
* BOTH have published: their work there is real on both sides;
* one account owns both rows: no second account to give back (the row stays,
  it is not a second footprint).

    ./venv/bin/python tools/dedup_targets.py            # show, change nothing
    ./venv/bin/python tools/dedup_targets.py --apply    # close and leave
"""

import argparse
import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from service import config as config_mod  # noqa: E402
from service.db import Database  # noqa: E402

# The states in which a row is still served (or is waiting to be): only these
# are worth closing. `dropped`, `detached`, `rejected`, `blocked`, `left` are
# already off the rotation and keep their own meaning in the report.
LIVE_STATES = ("new", "failed", "pending", "checking", "verify", "gate",
               "joined")
REASON = "duplicate_posted_elsewhere"


def account_of(row, default: str) -> str:
    """The reader key a target row belongs to ('' = the campaign owner)."""
    return (row["reader"] or "").strip() or default


def decide(rows, posted, default: str) -> tuple:
    """One chat's rows -> `(yield_rows, note)`; see the module docstring.

    `posted` is the set of accounts that have ever published in this chat. The
    rule fires only when exactly one account has: then every OTHER account that
    still has a live row yields.
    """
    accounts = {account_of(row, default) for row in rows}
    if len(accounts) < 2:
        return [], "один аккаунт — второй строки нет"
    publishers = accounts & set(posted)
    if not publishers:
        return [], "никто не публиковал — решает владелец"
    if len(publishers) > 1:
        return [], "публиковали оба — решает владелец"
    keeper = next(iter(publishers))
    yielding = [row for row in rows
                if account_of(row, default) != keeper
                and row["join_state"] in LIVE_STATES]
    return yielding, f"остаётся {keeper}"


async def scan(db, default: str) -> list:
    """Every duplicated chat with the tool's verdict: `(rows, yield, note)`."""
    by_chat = {}
    for row in await db.list_outreach_targets():
        if row["chat_id"] is None:
            continue
        by_chat.setdefault(int(row["chat_id"]), []).append(row)
    report = []
    for chat_id, rows in sorted(by_chat.items()):
        if len(rows) < 2:
            continue
        # Who has ever posted here: the row counter, plus the journal behind it.
        posted = set(await db.published_readers(chat_id))
        posted |= {account_of(row, default) for row in rows
                   if int(row["posts_ok"] or 0) > 0}
        yielding, note = decide(rows, posted, default)
        report.append((chat_id, rows, yielding, note))
    return report


async def apply_report(db, report) -> int:
    """Closes the yielding rows; returns how many were closed."""
    closed = 0
    for _chat_id, _rows, yielding, _note in report:
        for row in yielding:
            await db.mark_outreach_join(row["id"], "blocked", error=REASON,
                                        count=False, why="dedup:posted_elsewhere")
            closed += 1
    return closed


async def run(args) -> int:
    path = args.db
    if not path:
        settings = config_mod.load_settings(config_mod.CONFIG_FILE)
        path = settings.get("BOT_DB_PATH") or "bot_service.db"
    db = await Database(path).connect()
    try:
        campaign = [key for key in str(
            await db.get_setting("reader.campaign", "") or "").split(",")
            if key]
        default = campaign[0] if campaign else "guest"
        report = await scan(db, default)
        decided = [(chat_id, rows, yielding, note)
                   for chat_id, rows, yielding, note in report if yielding]
        undecided = [(chat_id, rows, note)
                     for chat_id, rows, yielding, note in report if not yielding]
        print(f"Чатов с двумя строками: {len(report)}; "
              f"по правилу решается: {len(decided)}.")
        for chat_id, rows, yielding, note in decided:
            title = (rows[0]["title"] or str(chat_id))[:46]
            names = sorted({account_of(row, default) for row in rows})
            print(f"\n{title}  ({chat_id})")
            print(f"  аккаунты: {', '.join(names)}; {note}")
            for row in yielding:
                print(f"  уступает: #{row['id']} {row['campaign']} "
                      f"аккаунт {account_of(row, default)}, "
                      f"состояние {row['join_state']}, "
                      f"публикаций {int(row['posts_ok'] or 0)}")
        if undecided:
            print(f"\nНе решается правилом ({len(undecided)}):")
            for chat_id, rows, note in undecided:
                title = (rows[0]["title"] or str(chat_id))[:46]
                print(f"  {title}  ({chat_id}): {note}")
        if args.apply and decided:
            closed = await apply_report(db, decided)
            print(f"\nЗакрыто строк: {closed}. Служба отзовёт заявки и выйдет "
                  f"из чатов на ближайших проходах (`leave_tick`).")
        elif decided:
            print("\nЭто была проверка. Записать: --apply")
        return 0
    finally:
        await db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Дубли чатов: аккаунт, который ни разу не публиковал, "
                    "уступает и выходит")
    parser.add_argument("--db", default="", help="путь к базе (по умолчанию — "
                                                "из настроек)")
    parser.add_argument("--apply", action="store_true",
                        help="закрыть уступающие строки (без него — только "
                             "показать)")
    return parser


def main(argv=None) -> int:
    return asyncio.run(run(build_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())