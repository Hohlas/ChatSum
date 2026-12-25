#!/usr/bin/env python3
"""Creates the ops-channel topics: «Проверка чатов», «Сбои запусков», «Письма».

Why a separate script: the Bot API has `createForumTopic` but no method to list
a forum's topics, so a topic id has to be remembered the moment it is created.
The ids are written into the service DB (`settings`, keys `ops.topic.<slug>`),
which is exactly where the runtime will look them up later. Re-running the
script is safe: a class that already has a stored id is skipped, not duplicated.

The catalogue lives in `service/ops.py` — one list for the script and for the
service, so a renamed topic cannot drift between them.

The group is taken from the argument, or from `BOT_OPS_CHAT_ID` in the
tracked `BOT_CONFIG.txt` — the same key the service will read.

Usage:
    sudo ./venv/bin/python tools/create_ops_topics.py
    sudo ./venv/bin/python tools/create_ops_topics.py --force
    sudo ./venv/bin/python tools/create_ops_topics.py -1001111111111 --db bot_service.db

`--force` creates every topic again and overwrites the stored ids: use it only
after deleting the old topics by hand, otherwise the group gets duplicates.
"""

import argparse
import asyncio
import os
import sqlite3
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from service import ops  # noqa: E402
from service.db_common import (SQLITE_BUSY_TIMEOUT_MS,  # noqa: E402
                               SQLITE_BUSY_TIMEOUT_SEC)

DEFAULT_ENV = "/etc/chatsum/chatsum.env"
# Absolute on purpose: the tool is run through sudo from any directory,
# and a relative default would open (or create) the wrong database.
DEFAULT_DB = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "bot_service.db")


def line(flag: str, title: str, detail: str = "") -> None:
    print(f"{flag} {title}" + (f" — {detail}" if detail else ""))


def _api_error(exc: Exception) -> str:
    return getattr(exc, "message", None) or str(exc)


def stored_topics(db_path: str) -> dict:
    """Stored topic ids: {slug: id}. A missing DB is not an error here."""
    if not os.path.exists(db_path):
        line("⚠️", f"база не найдена: {db_path}",
             "ids будут только напечатаны, не сохранены")
        return {}
    con = sqlite3.connect(db_path, timeout=SQLITE_BUSY_TIMEOUT_SEC)
    try:
        con.execute(f"PRAGMA busy_timeout={int(SQLITE_BUSY_TIMEOUT_MS)}")
        rows = con.execute(
            "SELECT key, value FROM settings WHERE key LIKE ?",
            (ops.TOPIC_KEY_PREFIX + "%",)).fetchall()
    finally:
        con.close()
    result = {}
    for key, value in rows:
        slug = key[len(ops.TOPIC_KEY_PREFIX):]
        try:
            result[slug] = int(value)
        except (TypeError, ValueError):
            continue
    return result


def store_topic(db_path: str, slug: str, topic_id: int) -> bool:
    """Writes one id into `settings`. False when the DB cannot be written."""
    if not os.path.exists(db_path):
        return False
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        con = sqlite3.connect(db_path, timeout=SQLITE_BUSY_TIMEOUT_SEC)
        try:
            con.execute(f"PRAGMA busy_timeout={int(SQLITE_BUSY_TIMEOUT_MS)}")
            con.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (ops.topic_key(slug), str(topic_id), stamp))
            con.commit()
        finally:
            con.close()
    except sqlite3.Error as exc:
        line("⚠️", f"id темы {slug} не сохранён в базе", str(exc))
        return False
    return True


async def create_topics(chat_id, env_file: str, db_path: str,
                        force: bool) -> int:
    load_dotenv(env_file, override=False)
    token = (os.getenv("BOT_API_TOKEN") or "").strip()
    if not token:
        line("❌", f"В {env_file} нет BOT_API_TOKEN",
             "проверьте путь: --env или CHATSUM_ENV_FILE")
        return 2

    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.exceptions import TelegramAPIError

    bot = Bot(token, default=DefaultBotProperties(parse_mode=None))
    failures = 0
    try:
        try:
            me = await bot.get_me()
        except TelegramAPIError as exc:
            line("❌", "getMe", _api_error(exc))
            return 2
        line("✅", "бот", f"@{me.username}")

        try:
            chat = await bot.get_chat(chat_id)
        except TelegramAPIError as exc:
            line("❌", "getChat", _api_error(exc))
            line("💡", "бот должен быть участником группы", str(chat_id))
            return 2
        line("✅", "группа", f"{chat.title or chat.id}, форум="
                             f"{'да' if chat.is_forum else 'нет'}")
        if not chat.is_forum:
            line("❌", "у группы выключены темы",
                 "включите «Темы» в настройках группы и повторите")
            return 1

        known = stored_topics(db_path)
        created = 0
        kept = 0
        for slug, title, color in ops.OPS_TOPICS:
            if slug in known and not force:
                line("⏭", title, f"уже создана, id={known[slug]}")
                kept += 1
                continue
            try:
                topic = await bot.create_forum_topic(chat_id, name=title,
                                                     icon_color=color)
            except TelegramAPIError as exc:
                failures += 1
                line("❌", title, _api_error(exc))
                continue
            created += 1
            line("✅", title, f"создана, id={topic.message_thread_id}")
            store_topic(db_path, slug, topic.message_thread_id)
    finally:
        await bot.session.close()

    print()
    line("✅" if not failures else "❌", "ИТОГ",
         f"создано: {created}, уже было: {kept}, ошибок: {failures}")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Создание тем в группе операций (service/ops.py).")
    parser.add_argument("chat", nargs="?",
                        help="id группы (-100...) или @username")
    parser.add_argument("--chat", dest="chat_opt", help="то же, именованным")
    parser.add_argument("--env", default=os.environ.get("CHATSUM_ENV_FILE",
                                                        DEFAULT_ENV),
                        help=f"файл секретов (по умолчанию {DEFAULT_ENV})")
    parser.add_argument("--db", default=DEFAULT_DB,
                        help=f"база сервиса (по умолчанию {DEFAULT_DB})")
    parser.add_argument("--force", action="store_true",
                        help="создать темы заново и перезаписать id")
    args = parser.parse_args()

    try:
        chat_id = args.chat or args.chat_opt or ops.configured_chat()
    except ValueError as exc:
        print(f"❌ {exc}")
        return 2
    if not chat_id:
        print("Укажите группу: tools/create_ops_topics.py -1001111111111")
        print("или заполните BOT_OPS_CHAT_ID в BOT_CONFIG.txt")
        return 2
    if not os.path.exists(args.env):
        print(f"❌ Нет файла секретов: {args.env}")
        return 2
    return asyncio.run(create_topics(chat_id, args.env, args.db, args.force))


if __name__ == "__main__":
    sys.exit(main())
