"""Converts an existing Telethon file session (SQLite) into a StringSession.

One-off utility for the stage-2 per-user reader accounts: the service builds
every reader from a StringSession kept in the secrets file, so an account that
already has an authorized `.session` file has to be converted once.

The conversion is offline and read-only: the source database is opened with
`mode=ro`, nothing is written to it, no network connection is made and the
account is NOT logged in. The result is written as a ready-to-paste line
`USER_READERS=<string>` (file mode 600); the session string itself is never
printed to the terminal.

Usage (from the repo root):
    ./venv/bin/python tools/gen_session_from_file.py /path/session_name.session [out.env]

Without `out.env` the line is written to `user_reader.env` in the repo root
(gitignored).
"""

import os
import sqlite3
import sys

from telethon.crypto import AuthKey
from telethon.sessions import StringSession

DEFAULT_OUT = 'user_reader.env'


class _SessionShell:
    """The four attributes `StringSession.save()` reads from a session."""

    dc_id = 0
    server_address = ''
    port = 443
    auth_key = None


def read_auth_row(path):
    """(dc_id, server_address, port, auth_key) from the file session, read-only."""
    if not os.path.isfile(path):
        raise SystemExit(f'нет файла сессии: {path}')
    uri = 'file:' + os.path.abspath(path) + '?mode=ro'
    try:
        con = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise SystemExit(f'не удалось открыть {path}: {exc}') from exc
    try:
        row = con.execute(
            'SELECT dc_id, server_address, port, auth_key FROM sessions').fetchone()
    except sqlite3.Error as exc:
        raise SystemExit(f'это не файловая сессия Telethon: {exc}') from exc
    finally:
        con.close()
    if not row or not row[3]:
        raise SystemExit('в файле сессии нет авторизации (auth_key пуст)')
    return row


def to_string_session(row):
    """Offline conversion; returns the StringSession string or raises."""
    dc_id, server_address, port, auth_key = row
    shell = _SessionShell()
    shell.dc_id = int(dc_id)
    shell.server_address = str(server_address)
    shell.port = int(port)
    shell.auth_key = AuthKey(bytes(auth_key))
    # `save()` is a plain function over a session-like object: it reads only
    # dc_id / server_address / port / auth_key, so no connection is needed.
    value = StringSession.save(shell)
    if not value:
        raise SystemExit('конвертация дала пустую строку — сессия без auth_key')
    # Round-trip through the real parser: the file is written only if valid.
    parsed = StringSession(value)
    if not parsed.auth_key or parsed.dc_id != int(dc_id):
        raise SystemExit('строка сессии не прошла обратную проверку')
    return value


def main(argv):
    if len(argv) < 2:
        raise SystemExit(
            'usage: ./venv/bin/python tools/gen_session_from_file.py '
            '/path/session_name.session [out.env]')
    source = argv[1]
    target = argv[2] if len(argv) > 2 else DEFAULT_OUT
    value = to_string_session(read_auth_row(source))
    line = 'USER_READERS=' + value + '\n'
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        fh.write(line)
    print(f'✅ StringSession записана в {target} (600, {len(value)} символов)')
    print('   Перенесите строку в /etc/chatsum/chatsum.env и удалите файл-выгрузку.')


if __name__ == '__main__':
    main(sys.argv)