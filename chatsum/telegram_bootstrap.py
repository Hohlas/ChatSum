"""Telegram/HTTP runtime bootstrap and small Telegram event helpers.

Clients/session/scheduler are constructed by ChatSumBot.from_env() in the real
entry point; never at import.
"""
import asyncio
import os

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telethon import TelegramClient
from telethon.sessions import StringSession


def is_actions_mode():
    """True if the session comes from the environment (GitHub Actions)."""
    return 'TELEGRAM_SESSION' in os.environ


def ensure_event_loop():
    """Telethon touches the current loop while constructing the client."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.get_event_loop()
        except RuntimeError:
            asyncio.set_event_loop(asyncio.new_event_loop())


async def _safe_delete_event(event):
    """Удалить сообщение-команду, не роняя обработку (best-effort).

    Своё сообщение удаляется всегда; чужое — только если у аккаунта бота есть
    админ-право «Удалять сообщения» в группе. Telegram может отказать без
    исключения (просто не удалит) — поэтому удаление здесь не условие
    выполнения команды, а уборка после неё.
    """
    try:
        await event.delete()
    except Exception as e:
        print(f"⚠️ Не удалось удалить команду: {e}")


def build_session(actions_mode=None):
    """StringSession in Actions mode, file session on VPS."""
    if actions_mode is None:
        actions_mode = is_actions_mode()
    if actions_mode:
        return StringSession(os.environ['TELEGRAM_SESSION'].strip())
    return 'session_name'


def create_telegram_client(api_id, api_hash, actions_mode=None):
    ensure_event_loop()
    return TelegramClient(build_session(actions_mode), api_id, api_hash)


def create_http_client():
    """600s: non-streamed thinking models answer for minutes.

    local_address forces IPv4: IPv6 gets Gemini
    "User location is not supported".
    """
    return httpx.AsyncClient(
        timeout=600.0,
        transport=httpx.AsyncHTTPTransport(
            local_address="0.0.0.0",
            limits=httpx.Limits(
                max_keepalive_connections=5,
                max_connections=10,
            ),
        ),
    )


def create_scheduler():
    return AsyncIOScheduler()