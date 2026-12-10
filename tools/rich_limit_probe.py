#!/usr/bin/env python3
"""Какой у rich-сообщения реальный потолок и что доехало до сервера?

Что уже известно (пробы 13.11.2026, этот же скрипт):

  * `ok:true` ничего не доказывает: сервер **принимает текст и молча обрезает**
    его, без ошибки и без предупреждения. Первый прогон показал «ПРИНЯТО» на
    33007 знаках — на самом деле текст был обрезан.
  * Обрезка идёт по **байтам содержимого**, а не по знакам: абзацы из 20000,
    32768 и 40000 кириллических знаков вернулись одной и той же длины —
    17497 знаков. 17497 x 2 байта = 34994 единицы.
  * Оценка «около 35000 единиц» подтверждается со стороны:
    [trip2g.com/dev/telegram_rich](https://trip2g.com/dev/telegram_rich) —
    «40000 emoji came back as 8749 characters»: 8749 x 4 байта = 34996.
  * Документация обещает ошибку `RICH_MESSAGE_TEXT_TOO_LONG` за лимитом, но
    для длинного текста она не приходит: текст сначала обрезается.

Что этот прогон добавляет: где именно проходит граница обрезки и не срабатывает
ли явная ошибка для латиницы (1 байт на знак) — то есть является ли потолок
32768 «единиц» проверкой, которая отбивает, или порогом, который режет.

Запуск на сервере (файл секретов читается только сервисным пользователем):

    sudo -u chatsum ./venv/bin/python tools/rich_limit_probe.py
    sudo -u chatsum ./venv/bin/python tools/rich_limit_probe.py --keep
    ./venv/bin/python tools/rich_limit_probe.py --dry-run

Каждое сообщение уходит в личку владельца **молча** и удаляется сразу после
замера (`--keep` оставляет его, чтобы вручную посмотреть конец текста).
Токен не печатается никогда. Каждая проба печатает строку до отправки, чтобы
было видно, что прогон идёт.

Как читать вывод:

    ПОЛНОСТЬЮ   — сервер вернул ровно столько текста, сколько отправлено;
    ОБРЕЗАНО    — вернулось меньше: сервер принял, но содержимое потерялось;
    ОТКАЗ       — текст ошибки сервера (лимит сработал явно).
"""

import argparse
import html as _html
import json
import os
import re
import sys
import urllib.error
import urllib.request

ENV_FILE = os.environ.get("CHATSUM_ENV_FILE", "/etc/chatsum/chatsum.env")
TAG_RE = re.compile(r"<[^>]+>")
# Служебные ключи разобранного rich-сообщения: в них нет видимого текста.
RICH_META_KEYS = frozenset({
    "type", "url", "href", "id", "name", "size", "language", "is_open",
    "emoji_id", "user", "date", "unix", "format", "first_name", "last_name"})
BLOCK_RE = re.compile(
    r"<(?:details|p|li|ul|ol|h[1-6]|hr|pre|blockquote|footer|table|tr|aside"
    r"|figure)\b")


def plain_chars(text: str) -> int:
    """Видимые знаки разметки без пробелов — та же мера, что в сервисе.

    Сервис сравнивает ответ с отправленным именно так: переводы строк между
    блоками не принадлежат ни одному блоку, и без этого счёт «плывёт» на число
    блоков (на саммари из 32 абзацев это те самые 20-30 знаков разницы).
    """
    return sum(1 for char in _html.unescape(TAG_RE.sub("", text))
               if not char.isspace())


def read_env(path: str) -> dict:
    """KEY=VALUE из файла секретов (значения не печатаются)."""
    values = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def call(token: str, method: str, payload: dict) -> tuple:
    """Один вызов Bot API: `(True, result)` либо `(False, текст ошибки)`."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (ValueError, OSError):
            return False, f"HTTP {exc.code}"
    except Exception as exc:                      # проба сообщает, не падает
        return False, f"{type(exc).__name__}: {exc}"
    if body.get("ok"):
        return True, body.get("result") or {}
    return False, str(body.get("description") or body)


def visible(value) -> tuple:
    """(длина видимого текста, число кусков) в разобранном rich_message.

    Настоящий ответ приходит блоками, и абзац со ссылкой — это массив кусков:
    `[{"type": "url", "text": "ВИКА", "url": …}, ": «цитата»"]`. Поэтому голая
    строка внутри массива — тоже текст, а служебные ключи (`type`, `url`, id)
    считать нельзя: иначе на каждую ссылку прибавится её адрес.
    """
    if isinstance(value, str):
        # Пробелы не считаем: сервис сравнивает именно так (см. plain_chars).
        return sum(1 for char in value if not char.isspace()), 1
    if isinstance(value, dict):
        length, runs = 0, 0
        for key, item in value.items():
            if key in RICH_META_KEYS:
                continue
            sub_len, sub_runs = visible(item)
            length += sub_len
            runs += sub_runs
        return length, runs
    if isinstance(value, list):
        length, runs = 0, 0
        for item in value:
            sub_len, sub_runs = visible(item)
            length += sub_len
            runs += sub_runs
        return length, runs
    return 0, 0


def returned_size(result: dict) -> tuple:
    """(знаков, блоков, узлов) в том, что сервер вернул как содержимое."""
    rich = result.get("rich_message") or {}
    blocks = rich.get("blocks") or []
    length, runs = visible(blocks)
    return length, len(blocks), runs


def cyrillic(chars: int) -> str:
    """Абзац из кириллицы: 1 знак = 2 байта UTF-8."""
    return "<p>" + "я" * chars + "</p>"


def latin(chars: int) -> str:
    """Абзац из латиницы: 1 знак = 1 байт UTF-8 (контроль к кириллице)."""
    return "<p>" + "a" * chars + "</p>"


def emoji(count: int) -> str:
    """Абзац из эмодзи: 1 знак = 4 байта UTF-8 (контроль к кириллице)."""
    return "<p>" + "🙂" * count + "</p>"


def summary(chars: int) -> str:
    """Саммари в форме ядра: темы под <details>, пока видимый текст не достигнет chars."""
    out, index = [], 0
    while len(TAG_RE.sub("", "\n".join(out))) < chars:
        index += 1
        out.append(f"<details><summary><b>💡 Тема {index}</b></summary>")
        out.append("<p><i>подпись топика</i></p>")
        out.append(f"<p>{'сообщение обсуждения ' * 20}</p>")
        out.append("<ul>" + "".join(f"<li>пункт {n}</li>" for n in range(1, 6)) + "</ul>")
        out.append("</details>")
    return "\n".join(out)


def plan() -> list:
    """Что и зачем отправляем.

    Кириллица (2 байта на знак) — основной случай: она показывает, что обрезка
    идёт по байтам. Латиница (1 байт) должна пройти ту же длину в знаках и
    упереться ровно в 32768, если явная проверка вообще есть. Эмодзи (4 байта)
    повторяет чужой замер: на них порог должен дать ~8750 знаков.
    """
    return [
        ("кириллица 20000 знаков", cyrillic(20000)),
        ("кириллица 32768 знаков", cyrillic(32768)),
        ("кириллица 40000 знаков", cyrillic(40000)),
        ("латиница 32700 знаков", latin(32700)),
        ("латиница 32800 знаков", latin(32800)),
        ("латиница 40000 знаков", latin(40000)),
        ("эмодзи 10000 знаков", emoji(10000)),
        ("саммари ~20000 знаков", summary(20000)),
        ("саммари ~33000 знаков", summary(33000)),
        ("саммари ~40000 знаков", summary(40000)),
    ]


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--chat", type=int, default=None,
                        help="куда отправлять (по умолчанию первый BOT_ADMIN_IDS)")
    parser.add_argument("--env", default=ENV_FILE,
                        help=f"файл с секретами (по умолчанию {ENV_FILE})")
    parser.add_argument("--keep", action="store_true",
                        help="не удалять отправленные сообщения")
    parser.add_argument("--dry-run", action="store_true",
                        help="ничего не отправлять, только показать план")
    args = parser.parse_args()

    token, chat_id = "", args.chat
    if not args.dry_run:
        try:
            values = read_env(args.env)
        except OSError as exc:
            sys.exit(f"не читается файл секретов {args.env}: {exc}\n"
                     f"запустите под тем же пользователем, что и сервис:\n"
                     f"    sudo -u chatsum python3 {sys.argv[0]}")
        token = values.get("BOT_API_TOKEN", "")
        if not token:
            sys.exit(f"в {args.env} нет BOT_API_TOKEN")
        if chat_id is None:
            admins = [part.strip() for part in
                      values.get("BOT_ADMIN_IDS", "").replace(";", ",").split(",")
                      if part.strip()]
            if not admins:
                sys.exit("не задан --chat и пусто BOT_ADMIN_IDS")
            chat_id = int(admins[0])

    print(f"файл секретов: {args.env}")
    print(f"цель: chat_id={chat_id if chat_id is not None else '(первый BOT_ADMIN_IDS)'}")
    print()
    steps = plan()
    results = []
    for number, (label, html) in enumerate(steps, 1):
        sent_chars = plain_chars(html)
        sent_bytes = len(html.encode("utf-8"))
        sent_blocks = len(BLOCK_RE.findall(html))
        head = (f"[{number}/{len(steps)}] {label:<22} "
                f"{sent_chars:>6} зн / {sent_bytes:>6} б")
        if args.dry_run:
            print(f"{head} — только план")
            continue
        print(f"{head} — отправляю…", flush=True)
        ok, result = call(token, "sendRichMessage",
                          {"chat_id": chat_id,
                           "rich_message": {"html": html},
                           "disable_notification": True})
        if not ok:
            print(f"{'':>32} ОТКАЗ: {result}", flush=True)
            results.append((label, sent_chars, None))
            continue
        back_chars, back_blocks, back_runs = returned_size(result)
        if back_chars >= sent_chars:
            verdict = "ПОЛНОСТЬЮ"
        else:
            verdict = f"ОБРЕЗАНО (−{sent_chars - back_chars} зн)"
        print(f"{'':>32} вернулось {back_chars:>6} зн / {back_blocks:>3} бл "
              f"/ узлов {back_runs:<4} — {verdict}", flush=True)
        results.append((label, sent_chars, back_chars))
        message_id = result.get("message_id")
        if not args.keep and message_id:
            call(token, "deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    if not args.dry_run and results:
        cut, refused = [], []
        for label, sent, back in results:
            if back is None:
                refused.append(label)
            elif back < sent:
                cut.append((label, sent, back))
        print()
        print(f"проб: {len(results)}, отказов: {len(refused)}, обрезано: {len(cut)}")
        if cut:
            print("порог обрезки по пробам:",
                  ", ".join(f"{label}: вернулось {back} зн" for label, _, back in cut))
        if args.keep:
            print("\nсообщения оставлены (--keep): посмотрите конец текста в личке")
        else:
            print("\nпринятые сообщения удалены")


if __name__ == "__main__":
    main()
