#!/usr/bin/env python3
"""Can the bot post into the ops group and open topics there?

Why: service messages that are not alerts (the outreach "chats await review"
notice, letters from the admin later) are to be delivered into one group,
split by topics. The Bot API can do that — `sendMessage` takes
`message_thread_id`, `createForumTopic` opens a topic — but only when the bot
is an administrator of a forum group with the right to manage topics. This
script checks exactly that, one step at a time, and prints Telegram's own
error text when a step fails, so the fix is obvious.

What it does, in order:
  1. `getMe`            — which bot the token belongs to;
  2. `getChat`          — the group is reachable, and is it a forum;
  3. `getChatMember`    — the bot's status and its right to manage topics;
  4. `sendMessage`      — a plain post (in a forum it lands in «General»);
  5. `createForumTopic` — opens a test topic;
  6. `sendMessage` with `message_thread_id` — posts inside that topic.

The test message and the test topic are marked as such; `--cleanup` deletes
the topic after the check (Telegram's `deleteForumTopic`).

The group is taken from the argument, or from `BOT_OPS_CHAT_ID` in the
tracked `BOT_CONFIG.txt` (the same place the service reads it from).

Usage:
    sudo ./venv/bin/python tools/check_ops_channel.py
    sudo ./venv/bin/python tools/check_ops_channel.py --chat -1001111111111 --cleanup

The token is read from the secrets file (`BOT_API_TOKEN`), never from the
command line: an argument would stay in the shell history and in `ps`.
"""

import argparse
import asyncio
import os
import sys

from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from service import ops  # noqa: E402

DEFAULT_ENV = "/etc/chatsum/chatsum.env"
TEST_TOPIC = "🧪 Проверка связи"
TEST_TEXT = ("🧪 Проверка связи: бот умеет писать в эту группу.\n"
             "Сообщение можно удалить.")


def line(flag: str, title: str, detail: str = "") -> None:
    print(f"{flag} {title}" + (f" — {detail}" if detail else ""))


def _api_error(exc: Exception) -> str:
    """Telegram's own wording, which names the missing right or the wrong id."""
    message = getattr(exc, "message", None) or str(exc)
    return message


async def check(chat_id, cleanup: bool, env_file: str) -> int:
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
    topic_id = None
    try:
        # ── 1. who is the token ───────────────────────────────────────────
        try:
            me = await bot.get_me()
        except TelegramAPIError as exc:
            line("❌", "getMe", _api_error(exc))
            return 2
        line("✅", "getMe", f"@{me.username} (id={me.id})")

        # ── 2. the group itself ───────────────────────────────────────────
        try:
            chat = await bot.get_chat(chat_id)
        except TelegramAPIError as exc:
            line("❌", "getChat", _api_error(exc))
            line("💡", "Бот должен быть участником группы",
                 "добавьте его и повторите проверку")
            return 2
        line("✅", "getChat",
             f"{chat.title or chat.id}, тип={chat.type}, "
             f"форум={'да' if chat.is_forum else 'нет'}")

        # ── 3. the bot's rights ───────────────────────────────────────────
        try:
            member = await bot.get_chat_member(chat_id, me.id)
        except TelegramAPIError as exc:
            line("❌", "getChatMember", _api_error(exc))
            member = None
        if member is not None:
            status = getattr(member, "status", "?")
            can_topics = bool(getattr(member, "can_manage_topics", False))
            line("✅" if status == "administrator" else "❌",
                 "статус бота", status)
            line("✅" if can_topics else "❌",
                 "право управлять темами",
                 "can_manage_topics=" + str(can_topics).lower())
            if status != "administrator":
                failures += 1
            if chat.is_forum and not can_topics:
                failures += 1

        # ── 4. a plain post (in a forum: «General») ───────────────────────
        try:
            message = await bot.send_message(chat_id, TEST_TEXT)
            line("✅", "отправка в общий поток",
                 f"message_id={message.message_id}")
        except TelegramAPIError as exc:
            failures += 1
            line("❌", "отправка в общий поток", _api_error(exc))

        # ── 5-6. a topic and a post inside it ─────────────────────────────
        if not chat.is_forum:
            line("⚠️", "темы не проверены",
                 "у группы выключены темы (это не ошибка, если они не нужны)")
            return 1 if failures else 0
        try:
            topic = await bot.create_forum_topic(chat_id, name=TEST_TOPIC)
            topic_id = topic.message_thread_id
            line("✅", "создание темы",
                 f"«{topic.name}», message_thread_id={topic_id}")
        except TelegramAPIError as exc:
            failures += 1
            line("❌", "создание темы", _api_error(exc))
            line("💡", "нужно право «Управление темами»",
                 "администратор группы → права → управление темами")
            return 1
        try:
            message = await bot.send_message(chat_id, TEST_TEXT,
                                             message_thread_id=topic_id)
            line("✅", "отправка в тему",
                 f"message_id={message.message_id}")
        except TelegramAPIError as exc:
            failures += 1
            line("❌", "отправка в тему", _api_error(exc))

        if cleanup:
            try:
                await bot.delete_forum_topic(chat_id, message_thread_id=topic_id)
                line("🧹", "тестовая тема удалена")
            except TelegramAPIError as exc:
                line("⚠️", "тестовую тему удалить не удалось", _api_error(exc))
                line("💡", "удалите её вручную", TEST_TOPIC)
    finally:
        await bot.session.close()

    print()
    if failures:
        line("❌", "ИТОГ", f"провалено шагов: {failures}")
        return 1
    line("✅", "ИТОГ", "бот может писать в группу и заводить в ней темы")
    if topic_id is not None and not cleanup:
        line("ℹ️", "тестовая тема осталась в группе",
             "удалите вручную или запустите с --cleanup")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Проверка группы операций: запись и темы.")
    parser.add_argument("chat", nargs="?",
                        help="id группы (-100...) или @username")
    parser.add_argument("--chat", dest="chat_opt",
                        help="то же, именованным аргументом")
    parser.add_argument("--cleanup", action="store_true",
                        help="удалить тестовую тему после проверки")
    parser.add_argument("--env", default=os.environ.get("CHATSUM_ENV_FILE",
                                                        DEFAULT_ENV),
                        help=f"файл секретов (по умолчанию {DEFAULT_ENV})")
    args = parser.parse_args()

    try:
        chat_id = args.chat or args.chat_opt or ops.configured_chat()
    except ValueError as exc:
        print(f"❌ {exc}")
        return 2
    if not chat_id:
        print("Укажите группу: tools/check_ops_channel.py -1001111111111")
        print("или заполните BOT_OPS_CHAT_ID в BOT_CONFIG.txt")
        return 2
    if not os.path.exists(args.env):
        print(f"❌ Нет файла секретов: {args.env}")
        return 2
    return asyncio.run(check(chat_id, args.cleanup, args.env))


if __name__ == "__main__":
    sys.exit(main())
