"""Генерирует StringSession одного аккаунта-читателя (stage 2: их два).

Одноразовая интерактивная утилита. Runtime сервиса НИКОГДА не логинится по
телефону: на протухшей сессии start(phone=...) ввёл бы код для неверного
номера. Сессия создаётся один раз здесь и вставляется владельцем в файл
секретов /etc/chatsum/chatsum.env:
для админского аккаунта — ADMIN_TELEGRAM_SESSION, для гостевого —
GUEST_TELEGRAM_SESSION.

Запуск:
    ./venv/bin/python tools/gen_reserve_session.py +7918...   # номер явно

Важно: одна живая сессия на аккаунт. Админская учётка — это аккаунт владельца
(бывший юзербот): он логинится ровно один раз, только сервисом. Гостевая —
общий гостевой аккаунт. Никогда не запускайте утилиту и сервис одновременно
на одном и том же аккаунте.
Печатает строку и сохраняет её в reserve_session.txt (gitignored).
"""

import asyncio
import os
import sys

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession

# The secrets file is 600 and belongs to the service user, so a manual run as
# anybody else cannot read it — say so plainly instead of letting dotenv raise
# (same guard as tools/backup_push.py).
SECRETS_FILE = os.environ.get('CHATSUM_ENV_FILE', '/etc/chatsum/chatsum.env')
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    load_dotenv(SECRETS_FILE, override=False)
except OSError as exc:
    print(f"не удалось прочитать файл секретов {SECRETS_FILE}: {exc}\n"
          "Запускать инструмент нужно от имени сервисного пользователя:\n"
          f"  sudo -u chatsum {_ROOT}/venv/bin/python {os.path.abspath(__file__)}",
          file=sys.stderr)
    raise SystemExit(2)

RESERVE_SESSION_FILE = 'reserve_session.txt'


def _phone():
    """The phone MUST be passed explicitly.

    Historical incident (session 31): without an argument the tool used to
    fall back to TELEGRAM_PHONE — the ADMIN account — and a caller expecting
    the reserve/guest account got a second session of the admin account. One
    account must never be logged in twice for the readers; silence here is
    how a slot ends up with the wrong account.
    """
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if not arg:
        return None
    return arg.strip()


async def main():
    api_id = os.getenv('TELEGRAM_API_ID')
    api_hash = os.getenv('TELEGRAM_API_HASH')
    if not api_id or not api_hash:
        print("❌ Нет TELEGRAM_API_ID / TELEGRAM_API_HASH (см. файл секретов).")
        sys.exit(1)
    phone = _phone()
    if not phone:
        print("❌ Укажите номер аккаунта аргументом:")
        print("   • админский аккаунт (владелец):   ./venv/bin/python tools/gen_reserve_session.py +7900...")
        print("   • гостевой (ОТДЕЛЬНЫЙ) аккаунт:   тот же вызов с номером гостевого аккаунта")
        print("Аргумент обязателен: без него логин молча уходит в админский номер —")
        print("это и есть источник ошибки «две сессии одного аккаунта».")
        sys.exit(1)

    client = TelegramClient(StringSession(), int(api_id), api_hash)
    await client.start(phone=phone)
    encoded = client.session.save()

    me = await client.get_me()
    print("=" * 60)
    print(f"⚠️  Сессия принадлежит @{me.username} (id={me.id}).")
    print("⚠️  Убедитесь, что строка уйдёт в СВОЙ слот:")
    print("      • @админский аккаунт (бывший юзербот) -> ADMIN_TELEGRAM_SESSION")
    print("      • @гостевой аккаунт                  -> GUEST_TELEGRAM_SESSION")
    print("    Одна живая сессия на аккаунт: сервис не должен делить")
    print("    ни одну из них ни с каким другим процессом.")
    print("=" * 60)
    print("StringSession (вставьте в файл секретов как ADMIN_/GUEST_TELEGRAM_SESSION):")
    print("=" * 60)
    print(encoded)
    print("=" * 60)
    print("⚠️  НЕ коммитьте эту строку и НЕ публикуйте её.")

    with open(RESERVE_SESSION_FILE, 'w', encoding='utf-8') as f:
        f.write(encoded.strip() + '\n')
    try:
        os.chmod(RESERVE_SESSION_FILE, 0o600)
    except OSError:
        pass
    print(f"✅ Копия также сохранена в {RESERVE_SESSION_FILE} (gitignored).")

    await client.disconnect()


if __name__ == '__main__':
    asyncio.run(main())
