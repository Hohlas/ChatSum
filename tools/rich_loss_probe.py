#!/usr/bin/env python3
"""Что именно теряется при отправке rich-саммари?

История разбора (пробы 13.11.2026):

  * настоящий предел сервера — около 35000 байт: абзацы из 20000 и 40000
    кириллических знаков и 10000 эмодзи вернулись обрезанными ровно на этой
    границе, и это единственная обрезка, которую сервер делает молча;
  * «потери» на маленьких саммари оказались ошибкой **счёта**, а не доставки:
    ответ API отдаёт абзац со ссылкой массивом кусков, где часть текста лежит
    голой строкой — `[{"type": "url", "text": "ВИКА", "url": …}, ": «цитата»"]`.
    Счётчик читал только поля `text` и такие строки пропускал;
  * остался один вопрос: переживает ли `<br>` внутри `<p>` разбор. Строки
    сообщений уже переводятся в отдельные абзацы — если `<br>` работает, эту
    правку можно откатить к прежнему плотному виду.

Проба отправляет тот же текст, что уже уходил (он лежит в истории сервиса), и
проверяет `<br>` на минимальном примере. Печатается дерево вернувшихся блоков.

Запуск (файл секретов читает только сервисный пользователь):

    sudo -u chatsum ./venv/bin/python tools/rich_loss_probe.py
    ./venv/bin/python tools/rich_loss_probe.py --dry-run

Каждое сообщение уходит в личку владельца молча и удаляется сразу после замера.
"""

import argparse
import json
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rich_limit_probe import (ENV_FILE, RICH_META_KEYS, call,  # noqa: E402
                              plain_chars, read_env, returned_size)

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       'bot_service.db')


# ── разбор и преобразования текста, который уходил ────────────────────────
def split_wrapper(html: str) -> tuple:
    """(строка-обёртка со спойлером метки, тело, хвост после обёртки)."""
    lines = html.split("\n")
    if not lines or not lines[0].startswith("<details>"):
        return "", html, ""
    tail = ""
    if lines and lines[-1].strip().startswith("<p>"):
        tail = lines.pop()
    closing = len(lines) - 1
    if lines[closing].strip() == "</details>":
        lines.pop()
    return lines[0], "\n".join(lines[1:]), tail


def without_links(html: str) -> str:
    """Ссылки убраны, текст остался."""
    return re.sub(r"<a [^>]*>(.*?)</a>", r"\1", html, flags=re.S)


def relink(html: str, href: str) -> str:
    """Тот же текст, но адрес ссылки другой (проверяем, важен ли адрес)."""
    return re.sub(r'(<a\s+href=")[^"]*(")', rf"\g<1>{href}\g<2>", html)


MINIMAL = (
    '<p>Текст до ссылки. <a href="https://t.me/c/1/2">Ann</a>: текст после '
    'ссылки, который обязан доехать.</p>\n'
    '<p>Второй абзац без ссылок.</p>'
)

# Переживает ли `<br>` внутри `<p>` разбор: если да, строки саммари можно
# вернуть к прежнему плотному виду (сейчас они разведены по абзацам).
BR_TEST = ('<p>строка до разрыва<br>строка после разрыва</p>\n'
           '<p>второй абзац для контроля</p>')


# ── диагностика ответа ────────────────────────────────────────────────────
def walk_text(value) -> str:
    """Текст ответа так, как его читает сервис.

    Абзац со ссылкой приходит массивом кусков, где часть текста — голая строка
    (`[{"type": "url", "text": "ВИКА", "url": …}, ": «цитата»"]`), а служебные
    строки (`type`, `url`) текстом не являются.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "".join(walk_text(item) for key, item in value.items()
                       if key not in RICH_META_KEYS)
    if isinstance(value, list):
        return "".join(walk_text(item) for item in value)
    return ""


def all_strings(value) -> int:
    """Длина вообще всех строк в блоке — на случай текста под другим ключом."""
    if isinstance(value, dict):
        return sum(all_strings(item) for item in value.values())
    if isinstance(value, list):
        return sum(all_strings(item) for item in value)
    return len(value) if isinstance(value, str) else 0


def dump_blocks(result: dict, limit: int = 34) -> None:
    blocks = ((result.get('rich_message') or {}).get('blocks')) or []
    print(f"    блоков {len(blocks)}")
    for index, block in enumerate(blocks, 1):
        text = walk_text(block)
        other = all_strings(block) - len(text)
        kind = block.get('type') if isinstance(block, dict) else '?'
        mark = f"  +{other} зн прочих строк" if other > 4 else ""
        preview = " ".join(text.split())[:limit]
        print(f"      {index:2} {str(kind):<12} {len(text):5} зн  {preview!r}{mark}")


def last_part(path: str) -> tuple:
    connection = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        row = connection.execute(
            "SELECT id, pub_payload FROM summaries "
            "WHERE pub_payload LIKE '%rich_parts%' ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        connection.close()
    if not row:
        sys.exit('в истории нет rich-саммари: нечего повторять')
    parts = (json.loads(row[1] or '{}').get('rich_parts')) or []
    if not parts:
        sys.exit(f'у саммари #{row[0]} нет rich-частей')
    return row[0], parts[0]


def variants(html: str) -> list:
    wrapper, body, tail = split_wrapper(html)
    def rebuild(part):
        return "\n".join(x for x in (wrapper, part, "</details>", tail) if x)
    return [
        ('как отправлялось', html, True),
        ('строки через <br>', BR_TEST, False),
        ('без ссылок (текст остаётся)', rebuild(without_links(body)), False),
    ]


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--chat', type=int, default=None,
                        help='куда отправлять (по умолчанию первый BOT_ADMIN_IDS)')
    parser.add_argument('--env', default=ENV_FILE, help='файл с секретами')
    parser.add_argument('--db', default=DB_PATH, help='база сервиса (только чтение)')
    parser.add_argument('--keep', action='store_true', help='не удалять сообщения')
    parser.add_argument('--dry-run', action='store_true',
                        help='ничего не отправлять, только показать план')
    args = parser.parse_args()

    number, html = last_part(args.db)
    print(f'беру саммари #{number} из истории: {len(html.encode("utf-8"))} байт')
    titles = re.findall(r"<summary><b>(.*?)</b></summary>", html)
    print(f'структура: спойлеров {len(titles)} (обёртка метки + {len(titles) - 1} тем), '
          f'абзацев {len(re.findall(r"<p[ >]", html))}, ссылок '
          f'{len(re.findall(r"<a ", html))}')
    steps = variants(html)

    if args.dry_run:
        for label, text, _ in steps:
            print(f"  {label:<30} {len(text.encode('utf-8')):6} байт — только план")
        return

    values = read_env(args.env)
    token = values.get('BOT_API_TOKEN', '')
    if not token:
        sys.exit(f'в {args.env} нет BOT_API_TOKEN')
    chat_id = args.chat
    if chat_id is None:
        admins = [part.strip() for part in
                  values.get('BOT_ADMIN_IDS', '').replace(';', ',').split(',')
                  if part.strip()]
        if not admins:
            sys.exit('не задан --chat и пусто BOT_ADMIN_IDS')
        chat_id = int(admins[0])

    print(f'цель: chat_id={chat_id}\n')
    for label, text, raw in steps:
        sent = plain_chars(text)
        print(f"[{label}] отправлено {sent} знаков / {len(text.encode('utf-8'))} байт")
        ok, result = call(token, 'sendRichMessage',
                          {'chat_id': chat_id, 'rich_message': {'html': text},
                           'disable_notification': True})
        if not ok:
            print(f"    ОТКАЗ: {result}\n")
            continue
        back, blocks, runs = returned_size(result)
        verdict = 'ПОЛНОСТЬЮ' if back >= sent else f'ОБРЕЗАНО (−{sent - back} зн)'
        print(f"    вернулось {back} знаков, блоков {blocks}, узлов {runs} — {verdict}")
        dump_blocks(result)
        if raw:
            payload = json.dumps(result.get('rich_message'), ensure_ascii=False)
            print(f"    сырой ответ (первые 4000 знаков):\n{payload[:4000]}")
        print()
        if not args.keep and result.get('message_id'):
            call(token, 'deleteMessage',
                 {'chat_id': chat_id, 'message_id': result['message_id']})


if __name__ == '__main__':
    main()