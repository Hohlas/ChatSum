#!/usr/bin/env python3
"""Export / restore the bot service state as CSV (the git-tracked backup).

The SQLite DB itself is never committed (binary state + personal data); this
tool writes a readable text copy under `backup/` and can rebuild the DB from it
on a fresh server.

Usage (from the repo root):

    ./venv/bin/python tools/backup_state.py export
    ./venv/bin/python tools/backup_state.py restore --force

Defaults come from BOT_CONFIG.txt / the environment (BOT_DB_PATH,
BOT_BACKUP_DIR), the same knobs the service uses.
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from service import backup  # noqa: E402
from service.config import Config  # noqa: E402


def _config() -> Config:
    return Config.from_env()


def _cmd_export(args) -> int:
    cfg = _config()
    db_path = args.db or cfg.db_path
    out_dir = args.out or cfg.backup_dir
    if not out_dir:
        print("BOT_BACKUP_DIR пуст: резервное копирование выключено.", file=sys.stderr)
        return 2
    stats = backup.export(db_path, out_dir)
    print(f"экспорт: {db_path} -> {out_dir}/")
    print(f"  изменено файлов состояния: {len(stats['state_changed'])}"
          + (f" ({', '.join(stats['state_changed'])})"
             if stats['state_changed'] else ""))
    print(f"  новых событий в архив: {stats['events_added']}")
    return 0


def _cmd_restore(args) -> int:
    cfg = _config()
    db_path = args.db or cfg.db_path
    backup_dir = args.source or cfg.backup_dir or "backup"
    counts = backup.restore(backup_dir, db_path, force=args.force)
    print(f"восстановление: {backup_dir}/ -> {db_path}")
    for table, rows in counts.items():
        print(f"  {table:20} {rows}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="CSV backup/restore of the ChatSum service DB")
    sub = parser.add_subparsers(dest="command", required=True)

    export_parser = sub.add_parser("export", help="write backup/ from the DB")
    export_parser.add_argument("--db", help="SQLite path (default BOT_DB_PATH)")
    export_parser.add_argument("--out", help="backup dir (default BOT_BACKUP_DIR)")
    export_parser.set_defaults(handler=_cmd_export)

    restore_parser = sub.add_parser("restore", help="rebuild the DB from backup/")
    restore_parser.add_argument("--from", dest="source", help="backup dir")
    restore_parser.add_argument("--db", help="SQLite path (default BOT_DB_PATH)")
    restore_parser.add_argument("--force", action="store_true",
                                help="replace a DB that already holds state")
    restore_parser.set_defaults(handler=_cmd_restore)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except backup.BackupError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())