#!/usr/bin/env python3
"""Prints one line into a topic of the ops group (`BOT_OPS_CHAT_ID`).

Why: the ops channel is where service messages and agent notes for the owner
live, and an agent that has no Telegram credentials still needs a way to put a
line there. This tool is that way: the bot token never leaves the secrets file
(only root and `chatsum` can read it), and the tool writes exactly one message
into one of the known topics — no other bot power is exposed.

The id of the group comes from `BOT_OPS_CHAT_ID` in `BOT_CONFIG.txt`; the topic
id comes from the service DB (created on first use, exactly as the service
itself does it, `service/ops.py`).

Usage:
    sudo ./venv/bin/python tools/post_ops.py "текст сообщения"
    sudo ./venv/bin/python tools/post_ops.py --topic failures "публикация не ушла"
    sudo ./venv/bin/python tools/post_ops.py --html "🔔 <b>итог</b>"
    sudo ./venv/bin/python tools/post_ops.py --chat -100... --topic letters "..."

To let a non-root agent post without a password, grant exactly this command in
/etc/sudoers.d/chatsum-ops (the owner does this, not the tool):

    chatsum ALL=(root) NOPASSWD: /home/chatsum/git/ChatSum/venv/bin/python \
        /home/chatsum/git/ChatSum/tools/post_ops.py *
"""

import argparse
import asyncio
import os
import sqlite3
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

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


class _SettingsDB:
    """The three `settings` calls `OpsChannel` makes, over a bare sqlite3 file.

    A CLI has no running service to borrow a connection from, and importing the
    whole `service.db` would run schema migrations against the live base for a
    single insert. Blocking calls are fine here: one message, then exit.
    """

    def __init__(self, path: str):
        self.path = path

    def _connect(self):
        con = sqlite3.connect(self.path, timeout=SQLITE_BUSY_TIMEOUT_SEC)
        con.execute(f"PRAGMA busy_timeout={int(SQLITE_BUSY_TIMEOUT_MS)}")
        return con

    async def get_setting(self, key, default=None):
        if not os.path.exists(self.path):
            return default
        con = self._connect()
        try:
            row = con.execute("SELECT value FROM settings WHERE key = ?",
                              (key,)).fetchone()
            return row[0] if row else default
        finally:
            con.close()

    async def set_setting(self, key, value):
        if not os.path.exists(self.path):
            return
        stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        con = self._connect()
        try:
            con.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at", (key, value, stamp))
            con.commit()
        finally:
            con.close()

    async def delete_setting(self, key):
        if not os.path.exists(self.path):
            return
        con = self._connect()
        try:
            con.execute("DELETE FROM settings WHERE key = ?", (key,))
            con.commit()
        finally:
            con.close()


async def post(text: str, topic: str, chat: str, env_file: str,
               db_path: str, parse_mode) -> int:
    load_dotenv(env_file, override=False)
    token = (os.getenv("BOT_API_TOKEN") or "").strip()
    if not token:
        print(f"❌ В {env_file} нет BOT_API_TOKEN / no BOT_API_TOKEN in {env_file}")
        return 2
    if topic not in ops.known_slugs():
        print(f"❌ Неизвестная тема: {topic}. Известные: "
              f"{', '.join(ops.known_slugs())}")
        return 2

    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties

    bot = Bot(token, default=DefaultBotProperties(parse_mode=None))
    try:
        channel = ops.OpsChannel(bot, SimpleNamespace(ops_chat_id=chat),
                                 _SettingsDB(db_path))
        if not await channel.send(topic, text, parse_mode=parse_mode):
            print(f"❌ Не отправлено (тема {topic}, группа {chat}); "
                  f"причина — в строке журнала 'ops send failed'")
            return 1
        print(f"✅ Отправлено в «{ops.topic_title(topic)}»")
        return 0
    finally:
        await bot.session.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Одна строка в тему группы операций.")
    parser.add_argument("text", help="текст сообщения")
    parser.add_argument("--topic", default="letters",
                        help="код темы: verify, failures, letters "
                             "(по умолчанию letters)")
    parser.add_argument("--chat", default="",
                        help="группа; по умолчанию BOT_OPS_CHAT_ID")
    parser.add_argument("--env", default=os.environ.get("CHATSUM_ENV_FILE",
                                                        DEFAULT_ENV),
                        help=f"файл секретов (по умолчанию {DEFAULT_ENV})")
    parser.add_argument("--db", default=DEFAULT_DB,
                        help=f"база сервиса (по умолчанию {DEFAULT_DB})")
    parser.add_argument("--html", action="store_true",
                        help="разметка HTML (по умолчанию текст как есть)")
    args = parser.parse_args()

    try:
        chat = args.chat or ops.configured_chat()
    except ValueError as exc:
        print(f"❌ {exc}")
        return 2
    if not chat:
        print("❌ Группа не задана: BOT_OPS_CHAT_ID в BOT_CONFIG.txt "
              "или --chat -100...")
        return 2
    if not os.path.exists(args.env):
        print(f"❌ Нет файла секретов: {args.env}")
        return 2
    return asyncio.run(post(args.text, args.topic, chat, args.env, args.db,
                            "HTML" if args.html else None))


if __name__ == "__main__":
    sys.exit(main())
