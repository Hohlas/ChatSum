#!/usr/bin/env python3
"""Sends one message into an ops-channel topic (`service/ops.py`).

Why a separate tool: the ops channel is written by the running service, and the
`letters` class had no sender at all — the topic existed, nothing ever landed in
it. Everything that is not an alert (a list for the owner's letters, a note he
asked for) needs a way in that does not require a service restart.

The topic id is taken from the DB (`settings`, `ops.topic.<slug>`), the same
place the runtime looks: Bot API cannot list a forum's topics, so a stored id is
the only handle. A missing id is created on the spot and stored, exactly as the
service would do.

The token lives in `/etc/chatsum/chatsum.env` (mode 0600, owned by the service
user), so this tool is run with sudo:

    sudo ./venv/bin/python tools/ops_send.py --topic letters --file /tmp/letters.txt
    sudo ./venv/bin/python tools/ops_send.py --topic letters --text "привет"

`--plain` sends without HTML parsing (the text goes as typed). By default the
text is HTML, like every other message of the ops channel.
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
from service.config import load_settings  # noqa: E402
from service.db_common import (SQLITE_BUSY_TIMEOUT_MS,  # noqa: E402
                               SQLITE_BUSY_TIMEOUT_SEC)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ENV = "/etc/chatsum/chatsum.env"
DEFAULT_DB = os.path.join(ROOT, "bot_service.db")
DEFAULT_CONFIG = os.path.join(ROOT, "BOT_CONFIG.txt")


def topic_from_db(db_path: str, slug: str):
    """The stored thread id of a topic, or None (no DB is not an error)."""
    if not os.path.exists(db_path):
        return None
    con = sqlite3.connect(db_path, timeout=SQLITE_BUSY_TIMEOUT_SEC)
    try:
        con.execute(f"PRAGMA busy_timeout={int(SQLITE_BUSY_TIMEOUT_MS)}")
        row = con.execute("SELECT value FROM settings WHERE key = ?",
                          (ops.topic_key(slug),)).fetchone()
    finally:
        con.close()
    try:
        return int(row[0]) if row else None
    except (TypeError, ValueError):
        return None


def store_topic(db_path: str, slug: str, thread: int) -> None:
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    con = sqlite3.connect(db_path, timeout=SQLITE_BUSY_TIMEOUT_SEC)
    try:
        con.execute(f"PRAGMA busy_timeout={int(SQLITE_BUSY_TIMEOUT_MS)}")
        con.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (ops.topic_key(slug), str(thread), stamp))
        con.commit()
    finally:
        con.close()


def ops_chat(config_path: str, override: str) -> str:
    if override:
        return override
    if not os.path.exists(config_path):
        return ""
    return str(load_settings(config_path).get("BOT_OPS_CHAT_ID") or "").strip()


async def send(args) -> int:
    try:
        load_dotenv(args.env, override=False)
    except PermissionError:
        print(f"❌ {args.env} недоступен на чтение: запускать через sudo")
        return 2
    token = (os.getenv("BOT_API_TOKEN") or "").strip()
    if not token:
        print(f"❌ В {args.env} нет BOT_API_TOKEN (запускать через sudo?)")
        return 2
    chat_id = ops_chat(args.config, args.chat)
    if not chat_id:
        print("❌ BOT_OPS_CHAT_ID не задан (BOT_CONFIG.txt или --chat)")
        return 2
    text = args.text or ""
    if args.file:
        with open(args.file, encoding="utf-8") as handle:
            text = handle.read()
    text = text.strip()
    if not text:
        print("❌ пустой текст: нужен --text или --file")
        return 2
    if args.topic not in ops.known_slugs():
        print(f"❌ неизвестная тема {args.topic!r}; есть: "
              f"{', '.join(ops.known_slugs())}")
        return 2

    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.exceptions import TelegramAPIError

    bot = Bot(token, default=DefaultBotProperties(parse_mode=None))
    try:
        thread = topic_from_db(args.db, args.topic)
        if thread is None:
            created = await bot.create_forum_topic(
                chat_id, name=ops.topic_title(args.topic), icon_color=None)
            thread = created.message_thread_id
            store_topic(args.db, args.topic, thread)
            print(f"• тема «{ops.topic_title(args.topic)}» создана: {thread}")
        message = await bot.send_message(
            chat_id, text, message_thread_id=thread,
            parse_mode=None if args.plain else "HTML")
        print(f"✅ отправлено в «{ops.topic_title(args.topic)}», "
              f"message_id={message.message_id}")
        return 0
    except TelegramAPIError as exc:
        print(f"❌ Telegram: {getattr(exc, 'message', None) or exc}")
        return 1
    finally:
        await bot.session.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Отправить сообщение в тему ops-канала")
    parser.add_argument("--topic", default="letters",
                        help="slug темы: letters, verify, failures")
    parser.add_argument("--text", default="", help="текст сообщения")
    parser.add_argument("--file", default="", help="файл с текстом (UTF-8)")
    parser.add_argument("--plain", action="store_true",
                        help="без HTML-разметки")
    parser.add_argument("--env", default=os.environ.get("CHATSUM_ENV_FILE")
                        or DEFAULT_ENV)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--chat", default="",
                        help="id ops-канала (по умолчанию из BOT_CONFIG.txt)")
    return asyncio.run(send(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
