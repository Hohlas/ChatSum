#!/usr/bin/env python3
"""Turns a found-chats CSV into a campaign plan file (docs/chat_select.md).

The counterpart of `tools/find_chats.py`: that one finds chats, this one writes
the file the service reads. The selection is deliberately dumb and reproducible
— filters, then the liveliest chats per audience — because the interesting
judgement (which audiences are worth pitching) is a decision, not a metric.

    # a pilot: 30 liveliest chats of any language, no more than 4 per audience
    ./venv/bin/python tools/make_plan.py --input chats_shortlist_buyers.csv \
        --campaign pilot-ru --limit 30 --per-cluster 4 --out outreach/plan.json

The file is validated with the service's own parser before it is written: a plan
the bot would refuse must not reach the bot (it would be an `outreach plan
refused` line and nothing else).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from service import plan as plan_mod  # noqa: E402
from service import probe as probe_mod  # noqa: E402

# Audiences whose pain is "I cannot keep up", worst case in crypto: those chats
# are usually run as ad space, so a free digest competes with their business.
# `tech` is out for a different reason — it is the competitor pool (docs/chat_select.md).
# `chat` is the general-conversation label («общий чат города», «болталка»): it
# is literally what a digest is for, and leaving it out quietly dropped the most
# on-target chats of a hand-curated list. `other` stays out — it means "nothing
# matched", which is too vague to pick from.
DEFAULT_CLUSTERS = ("chat", "city", "jobs", "business", "auto", "parents",
                    "hobby", "logistics", "health", "study")

# Ad and earning markers that get mislabelled into a normal audience by the
# keyword clusterer (a chat called «заработок на YouTube» landed in `auto`).
# The audience label is a heuristic; this is the cheap safety net for it, not a
# second classifier. Overridable with --exclude-title.
# The service's own topic blacklist is Russian («казино», «букмекер»,
# «ставки»), so its English twins walk straight through: «Gambling Affiliates
# SEO Chat» was picked as an audience. Matched against title AND username.
DEFAULT_TITLE_BLOCK = ("заработ", "инфобизнес", "продажа каналов", "накрутк",
                       "биржа ссылок", "обмен подписчик", "реклама канала",
                       "gambling", "casino", "betting", "1xbet", "букмекер",
                       "ставк", "казіно", "escort", "porn", "adult", "18+")

# Boards, not conversations. A digest is useful where many threads interleave
# and things get lost; a LISTING loses its meaning when compressed — its
# contacts, price and terms ARE the message («РОБОТА ЛЬВІВ | ВАКАНСІЇ»,
# «Народна Барахолка»). The point of the product is «I cannot keep up with the
# discussion», and a board is already structured, so nothing here is a target.
#
# Matched against the TITLE and the USERNAME, never the description: a car club
# mentions spare parts, a student chat mentions work, and neither is a board.
# This is a first cut, not a classifier: the final say is the owner's, who sees
# the picked names before a plan is written (--exclude-ref blacklists one for
# good).
DEFAULT_BOARD_MARKERS = ("барахолк", "объявлен", "оголошен", "ваканс", "вакансі",
                         "подработ", "розборк", "разборк", "запчаст", "запчастин",
                         "куплю", "купить", "продам", "продать", "продаж",
                         "автобазар", "авторынок", "автоплощадк",
                         "справочник", "услуг", "price", "прайс", "раздач",
                         "оренда", "аренда",
                         "нерухом", "недвижим", "билет", "tickets", "торгов",
                         "маркет", "market", "доска", "staff hunter", "робота")

# The competitor audience. The keyword clusterer puts a developer chat into
# `jobs` or `business` as soon as its ABOUT mentions vacancies, so the label
# cannot be trusted for this: a chat called «WordPress DEV&SEO» or «Dart &
# Flutter» was picked as an audience to pitch. These people write such a bot
# themselves (docs/chat_select.md, the `tech` label), so they are filtered by name.
DEFAULT_DEV_MARKERS = ("python", "django", "flask", "javascript", "typescript",
                       "nodejs", "php", "laravel", "wordpress", "woocommerce",
                       "devops", "docker", "kubernetes", "linux", "sql",
                       "frontend", "backend", "react", "vue", "angular",
                       "dart", "flutter", "kotlin", "swift", "golang", "rust",
                       "java", "c++", "c#", ".net", "программист", "разработ",
                       "нейросет", "chatgpt", "айти", "верстк", "тестировщ",
                       "developer", "devops", "программ")


def number(value: Any, default: float = 0.0) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def read_excludes(path: str) -> List[str]:
    """Chat names from an `--exclude-file`, one per line (commas also split).

    Why a file: the service's own «already touched» list happens to be
    `db.list_outreach_refs()` — every chat in any campaign, because every
    campaign is served by the same passes, so a chat of a previous plan is not
    a discovery. That list grows with every campaign, and one argv string has a
    hard limit (`MAX_ARG_STRLEN`, 128 KB) it would eventually reach.

    Blank lines and `#` comments are skipped; a missing file is an error, not
    «exclude nothing» — a silent empty list would refill the plan with chats
    the owner already has.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = handle.readlines()
    except OSError as exc:
        raise SystemExit(f"файл исключений не читается: {exc}")
    names: List[str] = []
    for line in raw:
        if line.lstrip().startswith("#"):
            continue
        for part in line.split(","):
            name = part.strip().lstrip("@")
            if name:
                names.append(name)
    return names


def pick(rows: List[Dict[str, str]], args, exclude=None):
    """`(chosen, skipped_ukrainian)` — the chats to write, and who was screened
    out for language. The second list goes into the plan's `tool` block: a
    skipped chat is a decision, and the owner has to be able to see it.

    `exclude` is a set of refs (no `@`) that must not be chosen. A MERGE passes
    the refs already in the plan: without it `--limit` picks the same liveliest
    rows every time and the merge has nothing to append — the top-up would scan
    the pool and report «добавлять нечего» while thousands of chats were never
    looked at (found 1.12.2026).
    """
    """Filters the rows and picks the liveliest ones per audience.

    Diversity is imposed, not hoped for: without a per-audience cap the top of
    the list is one audience, and a pilot that tests one audience teaches
    nothing about the others.
    """
    wanted_languages = {part.strip().upper() for part in args.language.split(",")
                        if part.strip()}
    wanted_clusters = ([part.strip() for part in args.cluster.split(",")
                        if part.strip()] if args.cluster else list(DEFAULT_CLUSTERS))
    blocked = (args.exclude_title.split(",") if args.exclude_title
               else list(DEFAULT_TITLE_BLOCK))
    excluded_refs = {part.strip().lstrip("@").lower()
                     for part in args.exclude_ref.split(",") if part.strip()}
    excluded_refs.update(exclude or ())
    # Markers are matched with ASCII word boundaries: «ai» must not fire inside
    # «maia», «it» inside «kitob», while Cyrillic around them is fine («IT чат»).
    def marked(blob: str, markers) -> bool:
        for marker in markers:
            if re.search(rf"(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])", blob):
                return True
        return False
    chosen: List[Dict[str, str]] = []
    skipped_ua: List[Dict[str, str]] = []
    per_cluster: Dict[str, int] = {}
    for row in rows:
        if (row.get("cluster") or "") not in wanted_clusters:
            continue
        title = (row.get("title") or "").lower()
        blob_early = f"{title} {row.get('username') or ''}".lower()
        if any(word.strip() and word.strip().lower() in blob_early
               for word in blocked):
            continue
        # The username carries the purpose just as often as the title:
        # «@example_jobs» says "job board" where its title does not.
        blob = f"{title} {row.get('username') or ''}".lower()
        if not args.keep_boards and marked(blob, DEFAULT_BOARD_MARKERS):
            continue
        if not args.keep_dev and marked(blob, DEFAULT_DEV_MARKERS):
            continue
        if (row.get("username") or "").strip().lower() in excluded_refs:
            continue
        # An UNKNOWN language is not a foreign one. The language mark comes from
        # the directory (Combot); a chat found through `t.me` — and every list a
        # human collected by hand — carries none, so a strict match would drop
        # exactly the best-screened material. The content probe decides language
        # after the join (service/probe.py), on the messages themselves.
        language = (row.get("language") or "").upper()
        if wanted_languages and language and language not in wanted_languages:
            continue
        # Ukrainian is the one language the campaign does not serve (owner's
        # rule, 21.11.2026): the directory's mark is enough to drop the row
        # here, and the description screen below catches the chats Combot
        # mislabels. Everything else — English, Turkish, Chinese, unknown — is
        # kept: the digest is written in the chat's own language.
        if not args.keep_ua and language in ("UK", "UA"):
            skipped_ua.append(row)
            continue
        # The label above is where the directory's mark is trusted, and it lies:
        # Combot marks the Ukrainian «VAG Family Ukraine» (`RU`) as Russian while
        # its own description is Ukrainian («Спільнота любителів авто VAG
        # групи»). So the description and the title are read as well — by the
        # same word list the runtime probe uses (service/probe.py), which counts
        # serving words and needs no account. This is a screen BEFORE the join:
        # it costs nothing and keeps a chat we would have to leave later out of
        # the subscription limit (500 per account).
        # An unknown answer is not a refusal: too short a description proves
        # nothing, and the runtime probe judges the messages themselves.
        if not args.keep_ua:
            uk, ru = probe_mod.by_words([f"{title} {row.get('about') or ''}"])
            if uk + ru >= probe_mod.MIN_LANG_WORDS and uk / (uk + ru) > probe_mod.LANG_SHARE:
                skipped_ua.append(row)
                continue
        if str(row.get("score_topic") or "") == "0":
            continue
        members = number(row.get("participants"))
        if not (args.min_members <= members <= args.max_members):
            continue
        # Alive = enough people online, or a lively share of a small chat.
        if (number(row.get("online_now")) < args.min_online_abs
                and number(row.get("online_ratio")) < args.min_online):
            continue
        cluster = row.get("cluster") or ""
        if per_cluster.get(cluster, 0) >= args.per_cluster:
            continue
        per_cluster[cluster] = per_cluster.get(cluster, 0) + 1
        chosen.append(row)
    chosen.sort(key=lambda row: -number(row.get("online_now")))
    return chosen[: args.limit], skipped_ua


def chat_entry(row: Dict[str, str], args, rng: random.Random) -> Dict[str, Any]:
    """One `chats[]` entry of the plan (docs/chat_select.md)."""
    interval = args.interval
    if args.jitter:
        interval = max(1.0, interval + rng.uniform(-args.jitter, args.jitter))
    interval = round(interval, 2)
    username = (row.get("username") or "").strip().lower()
    entry: Dict[str, Any] = {
        "ref": "@" + username if username else (row.get("ref") or "").strip(),
        "title": (row.get("title") or "").strip(),
        "language": (row.get("language") or "").strip().upper(),
        "cluster": row.get("cluster") or "",
        "interval_hours": interval,
        "period": args.period,
        "first_period": args.first_period,
        "max_messages": args.max_messages,
        "publish": True,
        "publish_format": args.publish_format,
        "join": "auto",
        "topics": args.topics,
    }
    chat_id = number(row.get("chat_id"), 0)
    if chat_id:
        entry["chat_id"] = int(chat_id)
    # The hash covers behaviour only, so a refreshed member count never looks
    # like a plan change. Computed with the service's own function: a second
    # implementation here would drift, and the bot verifies this value.
    entry["spec_hash"] = plan_mod.chat_spec_hash({
        "ref": entry["ref"], "chat_id": entry.get("chat_id"),
        "interval_hours": interval, "period": args.period,
        "first_period": args.first_period, "max_messages": args.max_messages,
        "publish": True, "publish_format": args.publish_format, "join": "auto",
        "topics": args.topics})
    return entry


def merge_into(old: Dict[str, Any], fresh: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Adds chats to an existing plan, keeping every entry already in it.

    The point is a list found BY HAND — the description of a community chat, a
    directory channel — that has to join a running campaign. Rebuilding the plan
    from the shortlist would risk `replace` dropping chats that are already
    joined and posting, so the file is extended instead: existing entries stay
    byte for byte, and only refs that are not in it yet are appended.
    """
    have = {str(chat.get("ref", "")).lstrip("@").lower()
            for chat in old.get("chats", [])}
    added = [chat for chat in fresh
             if str(chat.get("ref", "")).lstrip("@").lower() not in have]
    old["chats"] = list(old.get("chats", [])) + added
    return added


def build(rows: List[Dict[str, str]], args, exclude=None) -> Dict[str, Any]:
    rng = random.Random(args.seed)
    chosen, skipped_ua = pick(rows, args, exclude=exclude)
    return {
        "version": plan_mod.PLAN_VERSION,
        "campaign": args.campaign,
        "created_at": _now(),
        # The command line is recorded, not just the source file: the plan is
        # the only evidence of WHY a chat was picked, and without the flags a
        # file cannot be reproduced — which filters ran, which refs were
        # excluded, what window was set. The service ignores `tool` entirely
        # (it is display data), so an extra key is safe.
        "tool": {"name": "make_plan.py", "source": os.path.basename(args.input),
                 "command": " ".join(["make_plan.py"] + sys.argv[1:]),
                 # Who was screened out for language, and why the file says so:
                 # the directory's own mark cannot be trusted (docs/chat_select.md),
                 # so the decision is recorded instead of being invisible.
                 "skipped_ukrainian": [row.get("username") or row.get("ref")
                                       for row in skipped_ua]},
        "account": args.account,
        "replace": args.replace,
        "defaults": {
            "period": args.period,
            "first_period": args.first_period,
            "interval_hours": args.interval,
            "max_messages": args.max_messages,
            "publish": True,
            "publish_format": args.publish_format,
            "join": "auto",
            "topics": args.topics,
        },
        "chats": [chat_entry(row, args, rng) for row in chosen],
    }


def _now() -> str:
    """MSK, the clock the whole service uses (see outreach.now_stamp)."""
    from datetime import datetime
    import main
    return datetime.now(main.MSK).replace(microsecond=0).isoformat()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", required=True, help="CSV from tools/find_chats.py")
    parser.add_argument("--out", required=True,
                        help="plan file to write (or the one to extend with "
                             "--merge)")
    parser.add_argument("--merge", action="store_true",
                        help="extend the EXISTING --out plan instead of "
                             "rewriting it: a hand-found list joins a running "
                             "campaign without risking its joined chats")
    parser.add_argument("--campaign", required=True, help="campaign name (import key)")
    parser.add_argument("--limit", type=int, default=30, help="how many chats")
    parser.add_argument("--per-cluster", type=int, default=4,
                        help="cap per audience (keeps the pilot diverse)")
    parser.add_argument("--cluster", default="",
                        help=f"comma list; default: {','.join(DEFAULT_CLUSTERS)}")
    parser.add_argument("--language", default="",
                        help="comma list of languages; empty (the default) = "
                             "any. The digest is written in the CHAT's language "
                             "(PROMPT.txt), so every language is served — "
                             "Ukrainian is the one exception and is dropped "
                             "unless --keep-ua. A row whose language is UNKNOWN "
                             "is kept — a hand-made list has none, and the "
                             "content probe settles it after the join")
    parser.add_argument("--min-members", type=int, default=1000,
                        help="нижняя граница размера: 1000, а не 2000 — чат "
                             "малого города часто меньше двух тысяч, а "
                             "болтовни в нём ровно столько, сколько нужно "
                             "сводке (решение владельца 17.11.2026)")
    parser.add_argument("--max-members", type=int, default=50000)
    parser.add_argument("--exclude-title", default="",
                        help="comma list of title markers to skip; empty = the "
                             "built-in ad/earning block list")
    parser.add_argument("--exclude-ref", default="",
                        help="comma list of chat names/@refs never to pick again")
    parser.add_argument("--exclude-file", default="",
                        help="file with chat names/@refs, one per line (or "
                             "comma separated); never picked. The service passes "
                             "the chats it ALREADY has here: every campaign is "
                             "served by the same passes, so a chat in another "
                             "campaign is not a new discovery")
    parser.add_argument("--keep-ua", action="store_true",
                        help="keep Ukrainian chats; dropped by default — the "
                             "one language the campaign does not serve. The "
                             "digest is written in the chat's own language, and "
                             "the audience, the pitch and the support are not "
                             "Ukrainian")
    parser.add_argument("--keep-boards", action="store_true",
                        help="keep announcement boards (job ads, classifieds); "
                             "off by default — a digest destroys a listing")
    parser.add_argument("--keep-dev", action="store_true",
                        help="keep developer chats (the competitor audience)")
    # The activity filter is mostly ABSOLUTE, not a share of the members. A
    # percentage measures the size of the chat, not its life: 5 % of 1 000 is 50
    # people, 5 % of 50 000 is 2 500, and a large chat with 300 people online
    # looks «dead» by that rule while it is busier than any small one (owner's
    # observation, 24.11.2026). So a chat qualifies on EITHER count: enough
    # people online, or a lively share of a small chat.
    parser.add_argument("--min-online-abs", type=int, default=100,
                        help="сколько человек онлайн минимум (абсолютное "
                             "число: процент зависит от размера чата)")
    parser.add_argument("--min-online", type=float, default=5.0,
                        help="доля онлайн, достаточная сама по себе — спасает "
                             "небольшие живые чаты, где 100 человек не бывает")
    parser.add_argument("--interval", type=float, default=20.0,
                        help="hours between posts for one chat")
    parser.add_argument("--jitter", type=float, default=2.0,
                        help="random spread of the interval, hours (0 = none)")
    parser.add_argument("--period", default="20h",
                        help="summary window (core period grammar)")
    parser.add_argument("--first-period", default="7d",
                        help="window of the showcase post")
    parser.add_argument("--max-messages", type=int, default=200,
                        help="post every N messages: a digest covers N and needs "
                             "N new ones since the last post (0 = default 200)")
    parser.add_argument("--publish-format", default="rich")
    parser.add_argument("--topics", type=int, default=1,
                        help="forums: 1 = serve the liveliest topic (one digest "
                             "into that topic), 0 = skip forums. A forum cannot "
                             "be recognised before the join, so this default "
                             "applies to any chat that turns out to be one")
    parser.add_argument("--account", default="guest",
                        help="reader key hint (informational)")
    parser.add_argument("--replace", action="store_true",
                        help="this file is the WHOLE campaign (see docs/chat_select.md)")
    parser.add_argument("--seed", type=int, default=20261116,
                        help="jitter is reproducible")
    args = parser.parse_args()

    if args.exclude_file:
        extra = read_excludes(args.exclude_file)
        # One list for the picks: `pick()` reads `exclude_ref` as a comma list.
        parts = [part for part in args.exclude_ref.split(",") if part.strip()]
        args.exclude_ref = ",".join(parts + extra)

    with open(args.input, encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))

    if args.merge:
        with open(args.out, encoding="utf-8") as handle:
            plan = json.load(handle)
        # Select NEW chats: the refs already in the plan are excluded BEFORE
        # `--limit` cuts the list, otherwise the liveliest rows are the same
        # ones the plan already holds and a merge can never add anything.
        have = {str(chat.get("ref", "")).lstrip("@").lower()
                for chat in plan.get("chats", [])}
        fresh = build(rows, args, exclude=have)["chats"]
        added = merge_into(plan, fresh)
        if not added:
            raise SystemExit("добавлять нечего: все эти чаты уже в плане")
        plan.setdefault("tool", {})["merged"] = (
            f"{len(added)} from {os.path.basename(args.input)}")
    else:
        plan = build(rows, args)
    if not plan["chats"]:
        raise SystemExit("отбор пуст: ослабьте фильтры (--min-online, --cluster, "
                         "--language, --limit)")

    # The service's own validator decides: a file it would refuse must not be
    # written, or the only trace would be one `outreach plan refused` line.
    report = {"version": 1, "campaign": args.campaign,
              "created_at": plan["created_at"], "defaults": plan["defaults"],
              "chats": [{key: value for key, value in chat.items()
                         if key != "spec_hash"} for chat in plan["chats"]]}
    parsed = plan_mod.parse_plan(report)
    if len(parsed.chats) != len(plan["chats"]):
        raise SystemExit("часть строк не прошла проверку — так быть не должно")

    directory = os.path.dirname(os.path.abspath(args.out)) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = f"{args.out}.{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(plan, handle, ensure_ascii=False, indent=1)
        handle.write("\n")
    os.replace(temporary, args.out)

    by_cluster: Dict[str, int] = {}
    by_language: Dict[str, int] = {}
    for chat in plan["chats"]:
        by_cluster[chat["cluster"]] = by_cluster.get(chat["cluster"], 0) + 1
        by_language[chat["language"]] = by_language.get(chat["language"], 0) + 1
    print(f"Кампания «{args.campaign}»: {len(plan['chats'])} чатов -> {args.out}"
          + (f" (добавлено {len(added)})" if args.merge else ""))
    print(f"  аудитории: {', '.join(f'{k}={v}' for k, v in sorted(by_cluster.items()))}")
    print(f"  языки:     {', '.join(f'{k}={v}' for k, v in sorted(by_language.items()))}")
    print(f"  такт: {args.interval}–{args.interval + args.jitter} ч, "
          f"пост на каждые {args.max_messages} сообщений")
    skipped = (plan.get("tool") or {}).get("skipped_ukrainian") or []
    if skipped:
        print(f"  отсеяно по языку: {len(skipped)} "
              f"({', '.join('@' + str(name) for name in skipped[:8])}"
              + (f" и ещё {len(skipped) - 8}" if len(skipped) > 8 else "") + ")")
    print(json.dumps(plan["chats"][0], ensure_ascii=False)[:300])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
