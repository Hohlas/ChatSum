#!/usr/bin/env python3
"""Запускает разовый пересмотр тем форумов по действующим правилам.

Зачем. Темы выбирает служба — у неё живая сессия рассылочного аккаунта и
единственное разрешённое подключение к нему. Поэтому «пройти по всем чатам и
выбрать тему заново» — это работа СЛУЖБЫ, а инструмент только ставит метку:

    ./venv/bin/python tools/rescan_topics.py --start

Дальше цикл кампании берёт по одному вступившему чату за такт (60 с), читает
выборки тем, применяет стоп-слова, считает коэффициент обсуждения и записывает
выбранную тему в базу. Ни сводок, ни постов, ни токенов: шаг только читает.
Итог — `outreach/topics_rescan.csv` (или сколько чатов успели), он же служит
прогрессом: чат, названный в файле, больше не проверяется.

    ./venv/bin/python tools/rescan_topics.py --status   # что уже сделано
    ./venv/bin/python tools/rescan_topics.py --stop     # отменить

Сеть не нужна, MTProto не открывается, база только читается/пишется через
`service.db`. Перезапуск службы нужен лишь чтобы она подхватила сам код шага.
"""

import argparse
import asyncio
import csv
import os
import sys
from datetime import datetime, timezone

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from service import config as config_mod  # noqa: E402
from service import outreach  # noqa: E402
from service.db import Database  # noqa: E402


def db_path(override: str) -> str:
    if override:
        return override
    settings = config_mod.load_settings(config_mod.CONFIG_FILE)
    return settings.get("BOT_DB_PATH") or "bot_service.db"


def rows(path: str) -> list:
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


async def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Разовый пересмотр тем форумов (через цикл службы).")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--start", action="store_true",
                       help="начать пересмотр: стереть прошлый файл и поставить метку")
    group.add_argument("--status", action="store_true",
                       help="показать метку и уже проверенные чаты")
    group.add_argument("--stop", action="store_true",
                       help="снять метку (служба перестанет проверять)")
    parser.add_argument("--db", help="путь к базе (по умолчанию из BOT_CONFIG.txt)")
    args = parser.parse_args(argv)

    path = outreach.TOPICS_RESCAN_FILE
    db = await Database(db_path(args.db)).connect()
    try:
        if args.start:
            if os.path.isfile(path):
                os.remove(path)
            stamp = datetime.now(timezone.utc).replace(
                microsecond=0).isoformat()
            await db.set_setting(outreach.TOPICS_RESCAN_KEY, stamp)
            print(f"✅ пересмотр запущен ({stamp}); служба проверяет по одному "
                  f"чату за такт, итог — {path}")
            return 0
        if args.stop:
            await db.set_setting(outreach.TOPICS_RESCAN_KEY, "")
            print("✅ метка снята, пересмотр остановлен")
            return 0
        marker = await db.get_setting(outreach.TOPICS_RESCAN_KEY) or ""
        done = rows(path)
        print(f"метка: {marker or '—'}")
        print(f"проверено чатов: {len(done)}")
        for row in done:
            print(f"  {row.get('ref', '-'):<28} {row.get('topic_title') or '-'}")
        return 0
    finally:
        await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
