"""Подключает один аккаунт-читателя: вход, слот, строка в файле секретов.

Почему утилита, а не кнопка в панели. Рабочий сервис намеренно НЕ логинится по
телефону (см. `tools/gen_reserve_session.py`: на протухшей сессии вход уводит
код на чужой номер), файл секретов лежит вне репозитория в каталоге, куда пишет
только root, а пароль 2FA, набранный в чате с ботом, остался бы в облачной
истории Telegram.

Что делает утилита:
 1. выбирает свободный слот `GUEST_TELEGRAM_SESSION2..10` (слот 1 — историческое
    имя, его ключ в базе `guest`; новые аккаунты туда не выдаются);
 2. входит в аккаунт: по QR (по умолчанию — код в приложение приходит не
    всегда, у guestreader он не пришёл вовсе) или по коду из приложения;
 3. отказывается продолжать, если аккаунт уже читатель (id из `READERS.txt` и
    из ключей `g<id>` в базе), и гасит созданную сессию;
 4. пишет строку в `/etc/chatsum/chatsum.env` атомарно, сохраняя права и
    владельца, с комментарием-именем над строкой;
 5. печатает ключ `g<id>`, готовую строку для `READERS.txt` и команду
    перезапуска.

Строка сессии не печатается никогда. Пока файл не записан, она лежит в
`reserve_session.txt` (gitignored, 0600) — это страховка, а не второй источник.

Запуск (файл секретов в root-каталоге, поэтому нужен root для атомарной записи):

    sudo ./venv/bin/python tools/add_reader.py
    sudo ./venv/bin/python tools/add_reader.py --phone +79990000000
    sudo ./venv/bin/python tools/add_reader.py --check      # только посмотреть

Если каталог файла секретов сам writable для сервисного пользователя, хватит
`sudo -u chatsum ./venv/bin/python tools/add_reader.py`.
"""

import argparse
import asyncio
import getpass
import io
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone

from dotenv import dotenv_values, load_dotenv

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from service import config as config_mod  # noqa: E402

DEFAULT_ENV = "/etc/chatsum/chatsum.env"
READERS_FILE = os.path.join(_ROOT, "READERS.txt")
RESERVE_FILE = os.path.join(_ROOT, "reserve_session.txt")

# The historical name has no number and holds slot 1: its DB key is `guest`, the
# key every record made before the pool refers to, so a new account never lands
# there. Numbered slots are the pool.
ACTIVE_SLOT_RE = re.compile(r"^[ \t]*GUEST_TELEGRAM_SESSION(\d*)[ \t]*=")
# A Telegram id in the READERS.txt table: the whole cell, not a slot number and
# not a year mentioned in a role description.
READERS_ID_RE = re.compile(r"\|\s*(\d{6,})\s*\|")
POOL_KEY_RE = re.compile(r"^g(\d+)$")


def slot_name(slot):
    """`GUEST_TELEGRAM_SESSION<N>`; slot 1 is the unnumbered historical name."""
    if slot == 1:
        return "GUEST_TELEGRAM_SESSION"
    if 2 <= slot <= config_mod.GUEST_SLOT_LIMIT:
        return "GUEST_TELEGRAM_SESSION{}".format(slot)
    raise ValueError("слот должен быть 1..{}".format(config_mod.GUEST_SLOT_LIMIT))


def occupied_slots(text):
    """Slots already defined in the secrets file, by the service's own parser.

    A malformed line must fail here, before any login: the file is the source of
    every session, and the tool must not edit a file the service would refuse.
    """
    values = dotenv_values(stream=io.StringIO(text), interpolate=False)
    return dict(config_mod.parse_guest_slots(values))


def free_slot(occupied, requested=None):
    """The slot to fill: `requested` if it is free, else the lowest free one."""
    if requested is not None:
        if requested == 1:
            raise ValueError("слот 1 — историческое имя (ключ `guest`), "
                             "новому аккаунту он не выдаётся")
        slot_name(requested)                      # range check, same error
        if requested in occupied:
            raise ValueError("слот {} уже занят".format(requested))
        return requested
    for slot in range(2, config_mod.GUEST_SLOT_LIMIT + 1):
        if slot not in occupied:
            return slot
    raise ValueError("все слоты 2..{} заняты".format(
        config_mod.GUEST_SLOT_LIMIT))


def insert_guest_session(text, name, value, comment=""):
    """Returns the file text with one guest-slot line added.

    The line goes right after the last ACTIVE `GUEST_TELEGRAM_SESSION*` line so
    the pool stays one block; a commented-out template line in the file is not a
    definition and is neither counted nor treated as a duplicate. The final
    newline and the file's own line ending are kept.
    """
    if not re.match(r"^GUEST_TELEGRAM_SESSION(\d*)$", name or ""):
        raise ValueError("плохое имя переменной: {!r}".format(name))
    if not value or "\n" in value or "\r" in value:
        raise ValueError("плохое значение сессии")
    for line in text.splitlines():
        if re.match(r"^[ \t]*" + name + r"[ \t]*=", line):
            raise ValueError("{} уже есть в файле".format(name))
    block = ([comment] if comment else []) + ["{}={}".format(name, value)]
    lines = text.splitlines()
    last = None
    for index, line in enumerate(lines):
        if ACTIVE_SLOT_RE.match(line):
            last = index
    if last is None:
        lines.extend(block)
    else:
        lines[last + 1:last + 1] = block
    newline = "\r\n" if "\r\n" in text else "\n"
    return newline.join(lines) + newline


def write_env_text(path, text):
    """Writes the secrets file atomically, keeping its mode and owner.

    A crash during a plain rewrite would truncate the file that holds every
    session, so the new text goes to a temporary file in the same directory and
    is renamed over the original. The directory must be writable: when it is
    not, the call fails with the original file untouched.
    """
    directory = os.path.dirname(os.path.abspath(path))
    info = os.stat(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".chatsum.env.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, stat.S_IMODE(info.st_mode))
        try:
            os.chown(tmp, info.st_uid, info.st_gid)
        except (OSError, AttributeError):
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(directory, os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def readers_ids(text):
    """Telegram ids of the accounts already in the registry (`READERS.txt`)."""
    return {int(match) for match in READERS_ID_RE.findall(text or "")}


def ids_from_keys(values):
    """`g<telegram id>` keys -> ids. The historical `guest` key carries none."""
    found = set()
    for value in values:
        for part in str(value or "").replace(" ", "").split(","):
            match = POOL_KEY_RE.match(part)
            if match:
                found.add(int(match.group(1)))
    return found


def db_ids(path):
    """Ids of every reader key the DB knows, read-only and best effort.

    READERS.txt is a human registry and can lag behind the base; the keys are
    written by the service at startup, so they are the second witness. A missing
    or locked DB is not an error: the post-login check still runs.
    """
    if not path or not os.path.exists(path):
        return set()
    found = set()
    queries = (
        "SELECT value FROM settings WHERE key IN "
        "('reader.campaign','reader.guest_reader')",
        "SELECT DISTINCT reader FROM memberships",
        "SELECT DISTINCT reader FROM publications",
        "SELECT DISTINCT reader FROM account_state",
        "SELECT DISTINCT reader FROM outreach_targets",
    )
    try:
        conn = sqlite3.connect("file:{}?mode=ro".format(path), uri=True,
                               timeout=5)
    except sqlite3.Error:
        return found
    try:
        for query in queries:
            try:
                rows = conn.execute(query).fetchall()
            except sqlite3.Error:
                continue
            found |= ids_from_keys(row[0] for row in rows)
    finally:
        conn.close()
    return found


def known_ids(env_path, db_path):
    """Every account that must not be logged in again by this tool."""
    found = set()
    try:
        with open(READERS_FILE, encoding="utf-8") as handle:
            found |= readers_ids(handle.read())
    except OSError:
        pass
    found |= db_ids(db_path)
    return found


def render_qr(url, invert=True):
    """Prints `url` as a QR in the terminal (needs the `qrcode` package).

    `invert=True` fits a dark terminal (light modules are the drawn blocks); a
    light-background terminal needs `--no-invert`, or the code comes out
    inverted and a scanner may not read it.
    """
    try:
        import qrcode
    except ImportError:
        print("нужен пакет qrcode: ./venv/bin/pip install qrcode",
              file=sys.stderr)
        raise SystemExit(2)
    code = qrcode.QRCode(border=2,
                         error_correction=qrcode.constants.ERROR_CORRECT_L)
    code.add_data(url)
    code.make(fit=True)
    code.print_ascii(invert=invert)


async def ask_password(client):
    """2FA password, typed into the terminal and never echoed or logged."""
    password = getpass.getpass("Пароль 2FA (ввод не отображается): ")
    return await client.sign_in(password=password)


def clear_screen():
    """Replaces the previous QR frame when the output is a terminal.

    Each QR token lives ~30 s, so a login can redraw the code several times.
    Without a redraw-in-place every frame pushes another ~35 lines into the
    scrollback and the instruction above it is gone in a minute — the owner then
    sees only a wall of QR codes and does not know what to do with it.
    """
    if sys.stdout.isatty():
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.flush()


async def login_qr(client, ids, timeout, invert=True):
    """Login by QR: the owner scans it in the app of the RIGHT account."""
    from telethon import errors

    print("Вход по QR: номер телефона вводить не нужно, код в приложение не "
          "придёт.", flush=True)
    print("Запрашиваю код входа у Telegram…", flush=True)
    qr = await client.qr_login(ignored_ids=sorted(ids) or None)
    deadline = time.monotonic() + float(timeout)
    while True:
        clear_screen()
        print("Сканируйте код в приложении АККАУНТА, КОТОРЫЙ ДОБАВЛЯЕТЕ:\n"
              "  Настройки → Устройства → Подключить устройство.\n", flush=True)
        render_qr(qr.url, invert=invert)
        print("Жду сканирования… QR обновляется сам каждые ~30 с, "
              "Ctrl+C — отмена.\n"
              "Светлый фон терминала и код не читается? Перезапустите "
              "с --no-invert.", flush=True)
        left = (qr.expires - datetime.now(timezone.utc)).total_seconds()
        try:
            await qr.wait(timeout=max(5.0, left))
        except asyncio.TimeoutError:
            if time.monotonic() > deadline:
                print("\nвремя на вход истекло — файл не изменён")
                return None
            try:
                await qr.recreate()
            except errors.FloodWaitError as exc:
                print("Telegram просит подождать {} с".format(exc.seconds))
                await asyncio.sleep(exc.seconds)
                await qr.recreate()
            if not sys.stdout.isatty():
                print("QR истёк — выдаю новый.")
            continue
        except errors.SessionPasswordNeededError:
            return await ask_password(client)
        return await client.get_me()


async def login_phone(client, phone):
    """Login by a code from the account's own Telegram app (not SMS by default)."""
    from telethon import errors

    print("Код придёт в приложение Telegram на этом аккаунте (если приложение "
          "не установлено и код не приходит — используйте вход по QR).")
    sent = await client.send_code_request(phone)
    for _ in range(3):
        code = input("Код из Telegram: ").strip()
        try:
            return await client.sign_in(phone=phone, code=code,
                                        phone_code_hash=sent.phone_code_hash)
        except errors.SessionPasswordNeededError:
            return await ask_password(client)
        except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError):
            print("код неверный — попробуйте ещё раз")
        except errors.PhoneCodeExpiredError:
            print("код истёк — отправляю новый")
            sent = await client.send_code_request(phone)
    print("три попытки не удались — файл не изменён")
    return None


def describe(me, slot):
    """The summary printed after a successful write."""
    name = "@{}".format(me.username) if me.username else "id{}".format(me.id)
    key = "g{}".format(me.id)
    phone = str(me.phone or "")
    tail = "…{}".format(phone[-4:]) if len(phone) >= 4 else "-"
    return (
        "\n✅ аккаунт {} (id={}, номер {}) подключён слотом {}\n"
        "   ключ в базе: {}\n"
        "   строка в READERS.txt: | {} | `{}` | {} | {} | рассылка |\n"
        "   перезапуск: sudo systemctl restart chatsum-bot-service\n"
        "   после перезапуска аккаунт станет рассылочным (все слоты, кроме\n"
        "   BOT_GUEST_READER_SLOT, — рассылочные); чаты ему назначаются вручную:\n"
        "   ./venv/bin/python tools/handover.py --ref @чат --to {} --why \"…\""
    ).format(name, me.id, tail, slot, key, slot, key, name, me.id, key)


async def run(args):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    env_path = os.path.abspath(args.env)
    try:
        with open(env_path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        print("не удалось прочитать файл секретов {}: {}\n"
              "Запускать нужно от root или от сервисного пользователя:\n"
              "  sudo {} {}".format(env_path, exc, sys.executable,
                                    os.path.abspath(__file__)),
              file=sys.stderr)
        return 2
    try:
        occupied = occupied_slots(text)
    except ValueError as exc:
        print("файл секретов не проходит проверку: {}".format(exc),
              file=sys.stderr)
        return 2

    if args.check:
        ids = known_ids(env_path, args.db)
        print("файл: {}".format(env_path))
        print("занятые слоты: {}".format(sorted(occupied) or "нет"))
        try:
            print("свободный слот: {}".format(free_slot(occupied, args.slot)))
        except ValueError as exc:
            print("слот: {}".format(exc))
        print("известные аккаунты: {}".format(len(ids)))
        return 0

    try:
        slot = free_slot(occupied, args.slot)
    except ValueError as exc:
        print("слот: {}".format(exc), file=sys.stderr)
        return 2
    name = slot_name(slot)
    directory = os.path.dirname(env_path)
    if os.geteuid() != 0 and not os.access(directory, os.W_OK):
        print("каталог {} не даёт записи. Запустите через sudo:\n"
              "  sudo {} {}".format(directory, sys.executable,
                                    os.path.abspath(__file__)),
              file=sys.stderr)
        return 3

    load_dotenv(env_path, override=False)
    api_id = os.getenv("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        print("нет TELEGRAM_API_ID / TELEGRAM_API_HASH в файле секретов",
              file=sys.stderr)
        return 2

    ids = known_ids(env_path, args.db)
    client = TelegramClient(StringSession(), int(api_id), api_hash)
    try:
        await client.connect()
        if args.phone:
            me = await login_phone(client, args.phone)
        else:
            me = await login_qr(client, ids, args.timeout,
                                invert=not args.no_invert)
        if me is None:
            return 1
        if int(me.id) in ids:
            print("\n❌ этот аккаунт уже подключён как читатель — файл не "
                  "изменён. Гашу лишнюю сессию.", file=sys.stderr)
            try:
                await client.log_out()
            except Exception:                 # noqa: BLE001 — best effort
                pass
            return 1
        session = client.session.save()
        # The safety net first: if the file write fails, the session is not lost.
        try:
            with open(RESERVE_FILE, "w", encoding="utf-8") as handle:
                handle.write(session + "\n")
            os.chmod(RESERVE_FILE, 0o600)
        except OSError as exc:
            print("не удалось сохранить страховочную копию: {}".format(exc),
                  file=sys.stderr)
            return 2
        label = "@{}".format(me.username) if me.username else "id{}".format(me.id)
        comment = "# {} — аккаунт рассылки (tools/add_reader.py, {})".format(
            label, datetime.now().strftime("%Y-%m-%d"))
        try:
            updated = insert_guest_session(text, name, session, comment)
            write_env_text(env_path, updated)
        except (OSError, ValueError) as exc:
            print("❌ строку записать не удалось: {}\n"
                  "   сессия сохранена в {} — впишите её в {} вручную".format(
                      exc, RESERVE_FILE, env_path), file=sys.stderr)
            return 2
        try:
            os.unlink(RESERVE_FILE)
        except OSError:
            pass
        print(describe(me, slot))
        return 0
    finally:
        try:
            await client.disconnect()
        except Exception:                     # noqa: BLE001 — already gone
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Подключить новый аккаунт-читателя одной командой.")
    parser.add_argument("--env", default=os.environ.get("CHATSUM_ENV_FILE",
                                                        DEFAULT_ENV),
                        help="файл секретов (по умолчанию {})".format(DEFAULT_ENV))
    parser.add_argument("--slot", type=int,
                        help="номер слота 2..10 (по умолчанию первый свободный)")
    parser.add_argument("--phone", help="вход по коду вместо QR: номер аккаунта")
    parser.add_argument("--timeout", type=float, default=300,
                        help="сколько секунд ждать сканирования QR (300)")
    parser.add_argument("--no-invert", action="store_true",
                        help="QR для светлого фона терминала (по умолчанию для тёмного)")
    parser.add_argument("--db",
                        help="путь к базе (по умолчанию из BOT_CONFIG.txt)")
    parser.add_argument("--check", action="store_true",
                        help="только показать слоты и известные аккаунты")
    args = parser.parse_args(argv)
    if not args.db:
        settings = config_mod.load_settings(config_mod.CONFIG_FILE)
        args.db = settings.get("BOT_DB_PATH") or "bot_service.db"
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nотменено — файл не изменён")
        return 130


if __name__ == "__main__":
    sys.exit(main())
