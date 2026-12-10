"""Передаёт чат кампании другому аккаунту — ВРУЧНУЮ, с записью в журнал.

Зачем это отдельный шаг. Автоматической цепочки «этот аккаунт отказал — пробуй
следующий» нет и не будет: после прогонов рассылки владелец разбирает причины
блокировок. Старое попадание аккаунта в чёрные списки чата — можно передать
другому аккаунту. Жёсткая причина (чат банит всякого, кто в него пишет) —
нельзя: новый аккаунт повторит судьбу старого, и мы потеряем два.

Что делает инструмент:

1. находит цель по @имени или id чата В БАЗЕ (сеть не нужна);
2. отказывается работать, если целевой аккаунт не рассылочный (читатель
   гостей, личный или админский): чистота читателя гостей — его защита;
3. печатает улики для решения: на каком аккаунте и чем закончилось, сколько
   наших аккаунтов этот чат уже отказался принимать, есть ли в нём наш живой
   аккаунт (живой = дело в аккаунте; все отказали = дело в чате);
4. ставит `outreach_targets.reader`, возвращает цель в очередь ВСТУПЛЕНИЯ
   (новый аккаунт в чате ещё не состоит) и закрепляет аккаунт за строкой чата;
5. пишет в журнал событие `outreach_handover` с причиной — через месяц видно,
   почему чат обслуживает другой аккаунт.

Запуск (БД открывается на запись; путь берётся из BOT_CONFIG.txt):

    ./venv/bin/python tools/handover.py --ref @chat --to g2000000002 \
        --why "старое попадание в чёрный список"

Проверить без изменений: добавьте `--dry-run`.
"""

import argparse
import asyncio
import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from service import config as config_mod  # noqa: E402
from service.db import Database  # noqa: E402

POOL_KEY = re.compile(r"^(guest|g\d+)$")


def ref_variants(ref: str) -> list:
    """`@Name`, `Name`, `t.me/Name`, `https://t.me/Name` -> stored `@name` forms."""
    value = (ref or "").strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    value = value.strip("/")
    if not value:
        return []
    name = value[1:] if value.startswith("@") else value
    return [f"@{name.lower()}", name.lower()]


async def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Передать чат кампании другому аккаунту (вручную).")
    parser.add_argument("--ref", help="@имя чата как в плане")
    parser.add_argument("--chat-id", type=int, help="id чата (-100…)")
    parser.add_argument("--to", required=True, help="ключ аккаунта: g<id> или guest")
    parser.add_argument("--why", required=True, help="причина передачи (в журнал)")
    parser.add_argument("--db", help="путь к базе (по умолчанию из BOT_CONFIG.txt)")
    parser.add_argument("--dry-run", action="store_true",
                        help="только показать, ничего не менять")
    args = parser.parse_args(argv)
    if not args.ref and not args.chat_id:
        print("❌ Укажите --ref @имя или --chat-id")
        return 2
    to_key = (args.to or "").strip()
    if not POOL_KEY.match(to_key):
        print(f"❌ --to {to_key!r}: аккаунт задаётся ключом `g<id>` или `guest` "
              "(см. READERS.txt); личный и админский аккаунты сюда не годятся")
        return 2

    path = args.db
    if not path:
        # Only the DB path is read here: the tracked settings file, no secrets.
        settings = config_mod.load_settings(config_mod.CONFIG_FILE)
        path = settings.get("BOT_DB_PATH") or "bot_service.db"

    db = await Database(path).connect()
    try:
        target = await db.find_outreach_target(
            refs=ref_variants(args.ref or ""), chat_id=args.chat_id or None)
        if target is None:
            print(f"❌ Цель не найдена в базе: {args.ref or args.chat_id}")
            return 1

        guest_reader = await db.get_setting("reader.guest_reader", "") or ""
        campaign = [key for key in str(
            await db.get_setting("reader.campaign", "") or "").split(",") if key]
        if campaign and to_key not in campaign:
            print(f"❌ {to_key} — не аккаунт рассылки. Рассылочные: "
                  f"{', '.join(campaign)}")
            if guest_reader:
                print(f"   Читатель гостей ({guest_reader}) не публикует и в "
                      "чаты рассылки не вступает — его чистота и есть защита.")
            return 1
        if not campaign:
            print("⚠️  Список рассылочных аккаунтов ещё не записан (нужен один "
                  "запуск новой версии сервиса). Проверяю только формат ключа.")

        current = (target["reader"] or "").strip() or "guest"
        memberships, publications = await db.chat_history(target["chat_id"])
        print(f"цель: {target['ref']} «{target['title'] or '-'}» "
              f"chat_id={target['chat_id']} кампания={target['campaign']}")
        print(f"сейчас обслуживает: {current}, состояние {target['join_state']}, "
              f"попыток {target['join_attempts']}")
        for row in memberships:
            print(f"  членство: {row['reader']} = {row['join_state']}")
        for row in publications[:3]:
            print(f"  публикация: {row['ts']} ok={row['ok']} "
                  f"class={row['error_class'] or '-'}")
        if target["last_join_error"]:
            print(f"  последняя ошибка вступления: {target['last_join_error']}")
        if target["gate_bot"]:
            print(f"  антиспам-бот в чате: {target['gate_bot']}")
        healthy = [row for row in memberships if row["join_state"] == "joined"]
        refused = [row for row in memberships
                   if row["join_state"] in ("failed", "left")]
        if healthy:
            print("  признак: в чате есть наш ЖИВОЙ аккаунт — блокировка похожа "
                  "на точечную (дело в аккаунте, не в чате)")
        if refused:
            print(f"  осторожно: чат уже отказал {len(refused)} нашим аккаунтам "
                  f"({', '.join(row['reader'] for row in refused)}) — передача "
                  "ещё одному может стоить и его")
        if current == to_key:
            print("✅ Чат уже обслуживается этим аккаунтом — менять нечего")
            return 0
        if args.dry_run:
            print(f"(dry-run) передал бы {current} -> {to_key}")
            return 0

        await db.hand_over_target(int(target["id"]), to_key)
        if target["chat_id"] is not None:
            # The run path and the publisher read the account from the CHAT row.
            await db.pin_chat_reader(int(target["owner_id"]),
                                     int(target["chat_id"]), to_key)
        await db.log_event(
            int(target["owner_id"]), "outreach_handover",
            f"{target['ref']} {current} -> {to_key}: {args.why}"[:400])
        print(f"✅ передано: {current} -> {to_key}; цель вернулась в очередь "
              "вступления, причина записана в журнал")
        return 0
    finally:
        await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
