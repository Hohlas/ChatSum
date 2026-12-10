#!/usr/bin/env python3
"""Запускает разовую перепроверку уже вступивших чатов новыми правилами.

Зачем. С 29.11.2026 проверка содержимого обязательна для каждого чата: модель
получает 100 сообщений и отвечает JSON с темами и числом ответов. Чаты,
вступившие ДО этого дня, так не проверялись — и 13 из 134 принятых оказались
досками услуг (грузоперевозки, аренда, оптовый рынок), которые уже публикуют.

Проходить по ним может только СЛУЖБА: у неё живые сессии аккаунтов, и одно
подключение на аккаунт. Поэтому инструмент лишь ставит метку:

    ./venv/bin/python tools/reprobe.py --start

Дальше цикл кампании берёт по одному вступившему чату за такт (60 с), читает
выборку, спрашивает модель и записывает вердикт. Доска помечается отказом и
выходит из чата сама (`leave_tick`); прошедший чат остаётся как был. Итог —
`outreach/reprobe.csv`, он же прогресс: чат, названный в файле, больше не
проверяется. Когда список исчерпан, в «Проверку чатов» уходит сводка.

    ./venv/bin/python tools/reprobe.py --status   # что уже сделано
    ./venv/bin/python tools/reprobe.py --stop     # отменить

Сеть не нужна, MTProto не открывается, база только читается/пишется через
`service.db`.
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
        description="Разовая перепроверка вступивших чатов (через цикл службы).")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--start", action="store_true",
                       help="начать: стереть прошлый файл и поставить метку")
    group.add_argument("--status", action="store_true",
                       help="показать метку и уже проверенные чаты")
    group.add_argument("--stop", action="store_true",
                       help="снять метку (служба перестанет проверять)")
    parser.add_argument("--db", help="путь к базе (по умолчанию из BOT_CONFIG.txt)")
    args = parser.parse_args(argv)

    path = outreach.PROBE_RESCAN_FILE
    db = await Database(db_path(args.db)).connect()
    try:
        if args.start:
            if os.path.isfile(path):
                os.remove(path)
            stamp = datetime.now(timezone.utc).replace(
                microsecond=0).isoformat()
            await db.set_setting(outreach.PROBE_RESCAN_KEY, stamp)
            print(f"✅ перепроверка запущена ({stamp}); служба проверяет по "
                  f"одному чату за такт, итог — {path}")
            return 0
        if args.stop:
            await db.set_setting(outreach.PROBE_RESCAN_KEY, "")
            print("✅ метка снята, перепроверка остановлена")
            return 0
        marker = await db.get_setting(outreach.PROBE_RESCAN_KEY) or ""
        done = rows(path)
        print(f"метка: {marker or '—'}")
        print(f"проверено чатов: {len(done)}")
        for row in done:
            print(f"  {row.get('ref', '-'):<28} {row.get('verdict') or '-'}")
        return 0
    finally:
        await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
