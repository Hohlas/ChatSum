#!/usr/bin/env python3
"""Where does the guests' «Добавить чат» break? Counts the connect trace.

Why: connecting a chat is the hardest path in the service (a reference has to be
resolved on a shared account, a join may wait in the per-account slot, Telegram
may answer with a request to the chat's admins, an anti-spam bot may mute the
new member). The runtime writes one line per step (`connect start`,
`connect step=…`, `connect done`) and one per join branch (`join via=…`), and
the question «at which step do difficulties cluster?» is answered by counting
them, not by remembering.

Reads the service log (default `/var/log/chatsum-bot-service.log`, world
readable), so no root and no DB. Timestamps in the log are time-of-day only
(`service/log.py`), so `--since` takes a time and counts the file as one run —
rotate or cut the file for a narrower window.

    ./venv/bin/python tools/connect_stats.py
    ./venv/bin/python tools/connect_stats.py --since 09:00:00
    ./venv/bin/python tools/connect_stats.py --log /tmp/sample.log
"""

import argparse
import re
import sys
from collections import Counter, defaultdict

DEFAULT_LOG = "/var/log/chatsum-bot-service.log"

_STAMP = r"^\[\d\d:\d\d:\d\d\] "
_DONE = re.compile(
    _STAMP + r"connect done user_id=(?P<user>\d+) reader=(?P<reader>\S+) "
    r"ref=(?P<ref>\S+) mode=(?P<mode>\S+) step=(?P<step>\S+) "
    r"state=(?P<state>\S+) why=(?P<why>\S+) ms=(?P<ms>\d+)")
_JOIN = re.compile(
    _STAMP + r"join via=(?P<via>\S+) reader=(?P<reader>\S+) chat=(?P<chat>\S+) "
    r"state=(?P<state>\S+) step=(?P<step>\S+) "
    r"(?:wait_ms=(?P<wait>\d+) )?why=(?P<why>\S+) ms=(?P<ms>\d+)")
_RESOLVE = re.compile(
    _STAMP + r"connect step=resolve try=(?P<try>\S+) "
    r"(?:ref=(?P<ref>\S+) )?ok=(?P<ok>[01]) "
    r"(?:why=(?P<why>\S+) )?ms=(?P<ms>\d+)")


def read(path, since=None):
    """(adds, joins, resolves) — parsed records, oldest first."""
    adds, joins, resolves = [], [], []
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stamp = line[1:9] if line.startswith("[") else ""
            if since and stamp and stamp < since:
                continue
            match = _DONE.match(line)
            if match:
                adds.append(match.groupdict())
                continue
            match = _JOIN.match(line)
            if match:
                joins.append(match.groupdict())
                continue
            match = _RESOLVE.match(line)
            if match:
                resolves.append(match.groupdict())
    return adds, joins, resolves


def _avg(values):
    values = [int(value) for value in values if value]
    return int(sum(values) / len(values)) if values else 0


def _table(rows, columns, out):
    """A plain left-aligned table: no dependency, readable in a terminal."""
    widths = [len(name) for name in columns]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(str(cell)))
    out.write("  ".join(str(name).ljust(widths[i])
                        for i, name in enumerate(columns)) + "\n")
    out.write("  ".join("-" * width for width in widths) + "\n")
    for row in rows:
        out.write("  ".join(str(cell).ljust(widths[i])
                            for i, cell in enumerate(row)) + "\n")


def report(adds, joins, resolves, out=sys.stdout):
    """Writes the three answers: where an add ended, how it resolved, how it joined."""
    out.write(f"Подключения гостей: {len(adds)} (по строке «connect done»)\n")
    if adds:
        ends = defaultdict(lambda: {"n": 0, "ms": []})
        for row in adds:
            key = (row["mode"], row["step"], row["state"], row["why"])
            ends[key]["n"] += 1
            ends[key]["ms"].append(row["ms"])
        rows = [[mode, step, state, why, data["n"], _avg(data["ms"])]
                for (mode, step, state, why), data in ends.items()]
        rows.sort(key=lambda row: -row[4])
        _table(rows, ("вид", "шаг", "итог", "причина", "шт", "сред. мс"), out)
        states = Counter(row["state"] for row in adds)
        out.write("\nИтоги: " + ", ".join(
            f"{name}={count}" for name, count in states.most_common()) + "\n")
        hard = Counter(row["step"] for row in adds if row["state"] == "failed")
        if hard:
            step, count = hard.most_common(1)[0]
            out.write(f"Чаще всего отказ приходится на шаг «{step}» — {count}\n")

    out.write(f"\nРазрешение чата: {len(resolves)} попыток\n")
    if resolves:
        # One row per (try, ok, why): a straight list would repeat itself.
        summary = defaultdict(lambda: {"n": 0, "ms": []})
        for row in resolves:
            key = (row["try"], row["ok"], row["why"] or "-")
            summary[key]["n"] += 1
            summary[key]["ms"].append(row["ms"])
        rows = [[try_, "ок" if ok == "1" else "нет", why, data["n"],
                 _avg(data["ms"])]
                for (try_, ok, why), data in summary.items()]
        rows.sort(key=lambda row: (row[0], row[1] != "ок", -row[3]))
        _table(rows, ("попытка", "успех", "причина", "шт", "сред. мс"), out)

    if joins:
        out.write(f"\nВступления: {len(joins)} (по строке «join»)\n")
        summary = defaultdict(lambda: {"n": 0, "ms": [], "wait": []})
        for row in joins:
            key = (row["via"], row["step"], row["state"], row["why"])
            summary[key]["n"] += 1
            summary[key]["ms"].append(row["ms"])
            summary[key]["wait"].append(row["wait"])
        rows = [[via, step, state, why, data["n"], _avg(data["ms"]),
                 _avg(data["wait"])]
                for (via, step, state, why), data in summary.items()]
        rows.sort(key=lambda row: -row[4])
        _table(rows, ("кто", "шаг", "итог", "причина", "шт", "сред. мс",
                      "сред. ожид."), out)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--log", default=DEFAULT_LOG, help="файл журнала службы")
    parser.add_argument("--since", default=None,
                        help="учитывать строки не раньше ЧЧ:ММ:СС")
    args = parser.parse_args(argv)
    try:
        adds, joins, resolves = read(args.log, args.since)
    except OSError as exc:
        print(f"Не читается журнал {args.log}: {exc}", file=sys.stderr)
        return 2
    if not (adds or joins or resolves):
        print("Строк подключения нет: служба ещё не работала с этим кодом "
              "или журнал обрезан.", file=sys.stderr)
        return 1
    report(adds, joins, resolves)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
