"""Возвращает в работу чаты, ошибочно закрытые как «заявку не одобрили».

Что случилось. 29.11.2026, первый час работы пула аккаунтов: проверка заявок
(`service/outreach.promote_pending`) смотрела ВСЕ ожидающие цели, а членство
искала у того аккаунта, чей проход её вызвал. Заявка чужого аккаунта выглядела
«исчезнувшей», и цель закрывалась как `pending_gave_up` с живой заявкой. Код
исправлен (заявка принадлежит аккаунту, закреплённому за целью); этот
инструмент возвращает уже испорченные строки.

Правило восстановления — только по улике, не по списку:
  * членство закреплённого аккаунта `joined` → цель в `checking` (проверка
    права писать вернёт её в работу сама);
  * членство `pending` и ждёт меньше `membership.GIVE_UP_HOURS` → цель в
    `pending`, одобрение дождётся обычный обход;
  * живого членства нет (заявку действительно не одобрили) → не трогаем.

Запускать ПОСЛЕ перезапуска сервиса на исправленный код: иначе ближайший проход
закроет восстановленные цели снова.

    sudo -u chatsum ./venv/bin/python tools/restore_pending.py --dry-run
    sudo -u chatsum ./venv/bin/python tools/restore_pending.py
"""

import argparse
import asyncio
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from service import config as config_mod  # noqa: E402
from service import membership as membership_mod  # noqa: E402
from service import outreach as outreach_mod  # noqa: E402
from service.db import Database  # noqa: E402


async def plan_rows(db) -> list:
    """`(target, membership, state)` for every wrongly closed target."""
    found = []
    for target in await db.list_outreach_targets(states=["blocked"]):
        if (target["last_join_error"] or "") != "pending_gave_up":
            continue
        chat_id = target["chat_id"]
        if chat_id is None:
            continue
        members, _ = await db.chat_history(int(chat_id))
        # `chat_history` gives the evidence columns only; the wait itself
        # (`pending_since`) lives on the full row.
        full = []
        for member in members:
            row = await db.get_membership(member["reader"], int(chat_id))
            if row is not None:
                full.append(row)
        joined = [m for m in full if m["join_state"] == "joined"]
        if joined:
            found.append((target, joined[0], "checking"))
            continue
        pending = [m for m in full if m["join_state"] == "pending"]
        for member in pending:
            hours = outreach_mod.hours_since(member["pending_since"])
            if hours is None:
                continue
            if hours >= membership_mod.GIVE_UP_HOURS:
                # The wait really ended: the watcher will drop this row, and the
                # chat belongs on the manual list, not back in the queue.
                continue
            found.append((target, member, "pending"))
            break
    return found


async def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Вернуть в работу чаты, закрытые по чужой заявке.")
    parser.add_argument("--db", help="путь к базе (по умолчанию из BOT_CONFIG.txt)")
    parser.add_argument("--dry-run", action="store_true",
                        help="только показать, ничего не менять")
    args = parser.parse_args(argv)
    path = args.db
    if not path:
        settings = config_mod.load_settings(config_mod.CONFIG_FILE)
        path = settings.get("BOT_DB_PATH") or "bot_service.db"
    db = await Database(path).connect()
    try:
        rows = await plan_rows(db)
        if not rows:
            print("нечего восстанавливать")
            return 0
        for target, member, state in rows:
            print(f"{target['ref']:26} {target['join_state']} -> {state:8} "
                  f"аккаунт {member['reader']:13} "
                  f"членство {member['join_state']}")
        if args.dry_run:
            print(f"(dry-run) восстановил бы {len(rows)} чат(ов)")
            return 0
        for target, member, state in rows:
            if not (target["reader"] or "").strip():
                await db.set_target_reader(target["id"], member["reader"])
            kwargs = {"count": False, "why": "restore"}
            if state == "checking":
                kwargs["joined_at"] = member["joined_at"]
                kwargs["next_run_at"] = outreach_mod.due_stamp(
                    outreach_mod.VERIFY_FIRST_DELAY_SEC / 3600.0)
            await db.mark_outreach_join(target["id"], state, **kwargs)
            await db.log_event(
                int(target["owner_id"]), "outreach_restore",
                f"{target['ref']} -> {state} ({member['reader']})")
        print(f"✅ восстановлено: {len(rows)}")
        return 0
    finally:
        await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
