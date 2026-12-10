"""Список активных авторизаций аккаунта (read-only diagnostics).

Shows what Telegram returns via account.getAuthorizations: one row per login
(authorization), with the creation date, last-active date, IP/country and the
`current` flag. Terminates/mutates nothing.

Usage:
    ./venv/bin/python tools/list_authorizations.py                    # session_name.session
    ./venv/bin/python tools/list_authorizations.py /path/to/session   # another file session
    ./venv/bin/python tools/list_authorizations.py --string-file reserve_session.txt

`--string-file` loads a StringSession from a gitignored text file (never
from a command-line argument: the argv is visible in `ps`). Values printed:
only username/id/dates/IP/app names — no keys, no phone numbers.
"""

import asyncio
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from telethon import TelegramClient, functions
from telethon.sessions import StringSession

MSK = timezone(timedelta(hours=3))


def _fmt(value):
    """Принимает datetime (Telethon конвертирует даты сам) или unix-время."""
    if not value:
        return "—"
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(MSK).strftime("%Y-%m-%d %H:%M MSK")
    return datetime.fromtimestamp(int(value), MSK).strftime("%Y-%m-%d %H:%M MSK")


def _sort_key(authorization):
    value = getattr(authorization, "date_active", None)
    if isinstance(value, datetime):
        return value.timestamp()
    return float(value or 0)


async def main():
    load_dotenv(os.environ.get('CHATSUM_ENV_FILE', '/etc/chatsum/chatsum.env'), override=False)
    api_id = int(os.getenv("TELEGRAM_API_ID"))
    api_hash = os.getenv("TELEGRAM_API_HASH")

    src = sys.argv[1] if len(sys.argv) > 1 else "session_name.session"
    tmp_dir = tempfile.mkdtemp(prefix="authcheck_")
    dst = os.path.join(tmp_dir, "probe.session")
    copied = []
    if src == "--string-file":
        string_path = sys.argv[2] if len(sys.argv) > 2 else ""
        if not string_path or not os.path.exists(string_path):
            print(f"❌ Файл со StringSession не найден: {string_path!r}")
            return
        with open(string_path, encoding="utf-8") as fh:
            session_string = fh.read().strip()
        if not session_string:
            print(f"❌ Файл пуст: {string_path}")
            return
        dst = None  # no file session; StringSession is in-memory
        display_source = f"{string_path} (StringSession)"
    elif os.path.exists(src):
        for suffix in ("", "-journal", "-wal", "-shm"):
            part = src + suffix
            if os.path.exists(part):
                target = dst + suffix
                shutil.copy2(part, target)
                os.chmod(target, 0o600)
                copied.append(target)
        display_source = src
    else:
        print(f"❌ Файл сессии не найден: {src}")
        return

    if dst is None:
        client = TelegramClient(StringSession(session_string), api_id, api_hash)
    else:
        client = TelegramClient(dst, api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            print("❌ Сессия не авторизована")
            return
        me = await client.get_me()
        print(f"Аккаунт: @{me.username} (id={me.id})")
        print(f"Проверяемая сессия: {display_source}")
        print()

        result = await client(functions.account.GetAuthorizationsRequest())
        rows = sorted(result.authorizations, key=_sort_key, reverse=True)
        print(f"{'#':>2}  {'current':<7} {'created':<17} {'last active':<17} "
              f"{'ip':<16} {'country':<14} {'app':<22} hash")
        print("-" * 120)
        for i, a in enumerate(rows, 1):
            cur = "ДА" if getattr(a, "current", False) else ""
            app = f"{getattr(a, 'app_name', '')} {getattr(a, 'app_version', '')}".strip()
            print(f"{i:>2}  {cur:<7} {_fmt(getattr(a, 'date_created', 0)):<17} "
                  f"{_fmt(getattr(a, 'date_active', 0)):<17} "
                  f"{str(getattr(a, 'ip', '') or '—'):<16} "
                  f"{str(getattr(a, 'country', '') or '—'):<14} "
                  f"{app:<22} {str(getattr(a, 'hash', ''))[:8]}…")
        print()
        print(f"Всего авторизаций: {len(rows)}")
        print("Строка с current=ДА — та, что использована этим запросом "
              "(то есть ключ указанной сессии).")
        print("Завершить конкретную авторизацию: приложение Telegram → "
              "Настройки → Устройства.")
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        for path in copied:
            try:
                os.remove(path)
            except OSError:
                pass
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass


if __name__ == "__main__":
    asyncio.run(main())
