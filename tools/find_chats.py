#!/usr/bin/env python3
"""Discover public Telegram GROUP CHATS (never channels) and write a work CSV.

Why a separate tool
-------------------
The bot needs a `chat_id` and a reader that is a member; finding candidates is a
different job from summarising one, so it lives here. Nothing in this file
touches the service DB or the service itself: it only writes a CSV, and the
owner decides what to feed the bot next.

Methods (`--method`, repeatable; the results of several runs are merged)
-----------------------------------------------------------------------
  combot        The Combot top-groups ranking: a hundred public groups per
                page with the title, the member count and the language, plus
                the list's own activity order (the rank). One request per
                hundred chats — the cheapest way to reach thousands, and the
                only free source that carries size for a whole directory.
                Language slices (`--combot-lang ru|uk|uz|kk|en|all|…`) give the
                audience diversity; the default is one run over the Russian
                list. `robots.txt` of combot.org explicitly allows this path.
                Then each chat's public t.me page fills in the online snapshot.
  telegid       A hand-curated catalogue (`telegid.me`): city/country pages and
                topic lists, found through its own published sitemap. Every page
                separates «Чаты» from «Каналы» by section, so a channel never
                becomes a candidate. No size on the page, so the public t.me
                page fills it in, as for Combot. Names, titles, descriptions.
  directory     Public DIRECTORY channels: their feed is a list of chat links
                and `t.me/s/<name>` shows it with no account, page by page. The
                richest free source of Russian-speaking diaspora chats found so
                far — one page gave 189 links from `@example_360chat` and 524 from
                `@example_forum_slav`. Names only: `-m preview` reads them after.
                Invite links (`t.me/+…`) have no public page and are skipped.
  preview       No Telegram account and no API key at all: fetches the public
                `https://t.me/<username>` page, the same HTML a browser gets.
                It carries the title, the description, `N members, M online`
                and a verified mark. Chats say "members", channels say
                "subscribers" — that is how channels are filtered out here.
                This is the default when only `--input` is given.
  web           Harvest `t.me/<name>` links from DuckDuckGo HTML for each
                query, then run `preview` on them. Account-free, but search
                engines routinely block datacenter IPs: treat it as a bonus.
  github        Harvest `t.me/<name>` links from GitHub `awesome-*` link lists
                (public API, no token needed) and run `preview` on them. This
                is the reliable account-free harvester: GitHub does not block
                datacenter IPs. Default when a query or `--repo` is given.
  tgstat        TGStat API: `/channels/search` (peer_type=chat, country is a
                mandatory parameter there) plus `/channels/stat`, which is the
                only source of messages-per-day / DAU / WAU / MAU WITHOUT
                joining. Needs TGSTAT_API_TOKEN; the search method requires the
                TGStat "API Stat" plan S or higher, `stat` works on every plan.
  telegram      Own MTProto account: `contacts.search` over a query matrix,
                then `channels.getFullChannel` / `messages.getFullChat` for the
                metadata. Free and without joining, but the server caps the
                number of hits per query, so use a broad query matrix.
  probe         Resolve an explicit list of references (`--input`) through the
                MTProto session and read the metadata. No joining.
  join-sample   OPT-IN and expensive: join the chat, sample recent history for
                a real messages-per-day figure and read the pinned rules, then
                optionally leave (`--leave`). This burns the account's join
                budget (BOT_MAX_JOINS_PER_DAY) and one of the 500 subscription
                slots, so it refuses to run unless `--max-joins` is set.
  report        Not a search: reads `--out` and prints the slice of what was
                collected — audiences, languages, sizes, online share, status —
                plus the top rows per audience. No network at all, so it is safe
                to run while a harvest is still writing the file.

Audience labels (`cluster`)
---------------------------
Every row is labelled from its title and description: crypto, games, tech,
auto, logistics, jobs, parents, study, health, hobby, business, city, chat,
other. That is what turns a list of thousands into a choice of buyers: the
`tech` label marks the audience that would rather build such a bot itself.

Which methods need a Telegram account
-------------------------------------
    combot, preview, github, web, tgstat   — no account, no session (start here)
    telegram, probe                        — a session, without joining
    join-sample                            — a session, and it joins

Growing the pool (`--expand`, default 1)
----------------------------------------
A community chat lists its siblings in the description ("Чаты: @example_frontend
@css_ru"), so after the first pass the tool takes the names mentioned by the
chats it already found and reads their pages too. Two hops are usually enough to
turn ten found chats into forty; `--expand 0` turns it off, `--expand-limit`
caps how many new names one hop checks.

One live session per account
----------------------------
An account must not be driven by two clients at once. The running service holds
the admin and guest sessions, so point the session-based methods at a THIRD,
disposable account:

    SCAN_TELEGRAM_SESSION=<StringSession>   in /etc/chatsum/chatsum.env

(`tools/gen_reserve_session.py <phone>` prints such a session.) Falling back to
GUEST_TELEGRAM_SESSION / ADMIN_TELEGRAM_SESSION is allowed only with
`--allow-shared-session` and may kick the live service (AuthKeyDuplicated) —
use that only with the service stopped.

The CSV contract for the bot
----------------------------
  * utf-8-sig, `\n`, comma separated, one header row — same convention as
    `docs/backup.md`.
  * `ref` is the column a future importer feeds to `service.refs.parse_chat_ref`
    (`https://t.me/<username>`). A row without a public username is not
    importable: private chats need a human decision about an invite link.
  * `status` is the only field the workflow mutates:
    `new | queued | joined | scheduled | rejected`. On a repeated run the tool
    never overwrites `status`, `admin_contact`, `rules_bots`, `notes`.
  * Numbers come from the platform as-is; an unknown value stays empty, it is
    never guessed. `*_hidden` / `score_notes` mark what could not be read.

Scoring: 7 criteria, 0..2 each (empty = not measurable yet)
-----------------------------------------------------------
  size     2: 2 000-50 000 members; 1: 1 000-2 000 or 50 000-200 000; 0: outside
  traffic  2: >= 300 messages/day; 1: 100-299; 0: < 100
  density  2: >= 10 messages/day per 1 000 members; 1: 3-9.9; 0: < 3
  online   2: >= 5% of the members online at fetch time; 1: 1-5%; 0: < 1%.
           A snapshot from the public t.me page, free, but time-of-day
           dependent — the notes say so.
  rank     2: in the directory's first 200; 1: first 2 000; 0: deeper. Combot
           ranks groups by message volume, so the rank is an ordinal traffic
           proxy — free, but not messages/day, and the notes say that too.
  rules    2: bots/ads allowed; 1: restricted; 0: banned. Manual (`rules_bots`):
           the tool does not invent it, but `join-sample` writes a snippet.
  topic    2: title/about matches a priority niche; 1: neutral; 0: blacklisted.

`score_auto` sums size + traffic + density (the three "how big and how busy"
criteria); `score_total` sums every criterion that is known — online, rank,
rules and topic included. `*_max` is the maximum reachable given what is known,
so `score_total / score_total_max` stays comparable between rows: a row met by
`combot` alone carries different known criteria than one met by `tgstat`.

Examples
--------
    # no account, no key: the whole Russian Combot list, then t.me online data
    ./venv/bin/python tools/find_chats.py -m combot --combot-lang ru

    # no account: several language slices at once (audience diversity)
    ./venv/bin/python tools/find_chats.py -m combot \
        --combot-lang ru --combot-lang uk --combot-lang uz --combot-lang kk

    # no account, no key: read the public t.me pages of a hand-made list
    ./venv/bin/python tools/find_chats.py --input candidates.txt

    # no account: harvest links for a keyword matrix, then read their pages
    ./venv/bin/python tools/find_chats.py -m web -q "чат краснодар" -q "чат it"

    # no account: the reliable harvester — GitHub link lists, then two hops
    ./venv/bin/python tools/find_chats.py -m github -q "телеграм чаты" --expand 2

    # TGStat (paid API): Russian chats, then enrich with activity numbers
    ./venv/bin/python tools/find_chats.py -m tgstat --country ru \
        --query "крипта" --query "аренда" --category "экономика" --out chats_found.csv

    # own account: contacts.search over a keyword matrix, no joins
    ./venv/bin/python tools/find_chats.py -m telegram -q "чат краснодар" -q "it чат"

    # measure a shortlist for real (joins, then leaves)
    ./venv/bin/python tools/find_chats.py -m join-sample --input shortlist.txt \
        --max-joins 10 --leave
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import os
import random
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from html import unescape
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import quote_plus, unquote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from telethon import TelegramClient, errors, functions  # noqa: E402
from telethon.sessions import StringSession  # noqa: E402
from telethon.tl import types as tl_types  # noqa: E402

from service import refs  # noqa: E402

DEFAULT_OUT = "chats_found.csv"
DEFAULT_ENV_FILE = "/etc/chatsum/chatsum.env"

TGSTAT_BASE = "https://api.tgstat.ru"
USER_AGENT = "ChatSummariBot-finder/1.0 (+https://t.me/ChatSummariBot)"

# Column order of the CSV. "Identity" first (the bot importer reads `ref`), then
# everything readable without joining, then scoring, then the workflow fields.
COLUMNS = (
    # identity
    "ref", "username", "chat_id", "title", "peer_kind", "tgstat_id",
    # size and activity (no joining needed)
    "participants", "participants_hidden",
    "msg_per_day", "msg_per_day_sample", "msg_per_week", "msg_per_month",
    "msg_total",
    "dau", "wau", "mau", "online_day", "online_night",
    # public t.me page snapshot (available with no account at all)
    "online_now", "online_ratio",
    # metadata
    "created_at", "country", "language", "category", "about", "cluster",
    # Telegram flags
    "tg_verified", "tg_scam", "tg_fake", "tg_restricted",
    "join_by_request", "content_protected", "slowmode_seconds",
    # scoring
    "score_size", "score_traffic", "score_density", "score_rules", "score_topic",
    "score_online", "score_rank",
    "score_auto", "score_auto_max", "score_total", "score_total_max",
    "score_notes",
    # workflow: the bot importer / the human edits these
    "status", "admin_contact", "rules_bots", "rules_snippet", "notes",
    # provenance
    "found_by", "found_at", "last_checked",
    # directory provenance (Combot): which list and at what rank
    "source_list", "source_rank",
)

# Columns the workflow owns: a re-run must not wipe them. `status` is special:
# the tool may move it out of "new" (join-sample sets "joined"), never back.
MANUAL_COLUMNS = ("status", "admin_contact", "rules_bots", "notes")

# `topic` scoring keywords. Edit here, not in the middle of the code: niches the
# product fits (long, high-traffic threads people cannot keep up with).
PRIORITY_TOPICS = (
    "крипт", "трейд", "биржа", "инвест", "форекс", "арбитраж",
    "it", "айти", "python", "devops", "программист", "разработ", "фриланс",
    "работа", "ваканс", "резюме", "hr", "рекрут",
    "квартир", "аренда", "недвижим", "район", "жк",
    "мам", "родител", "дети", "детск", "садик", "школ",
    "егэ", "студент", "учёб", "учеб", "вуз", "курс",
    "авто", "автомобил", "маркетинг", "трафик", "поддержк", "саппорт",
    "финанс", "бизнес", "предпринимат", "самозанят",
)
# Content that should never be picked: the digest would be a liability, and the
# Combot top lists are full of it (dating, escort, ad-spam chats outrank real
# communities by raw message count).
BLACKLIST_TOPICS = (
    "18+", "порн", "интим", "секс", "знакомств", "эскорт", "escort", "досуг",
    "казино", "букмекер", "ставки", "промокод", "1xbet", "нарко", "оруж",
    "закладк", "обнал", "дроп", "схемы заработка", "финансовая пирамида",
    "пиар", "піар", "спам", "накрутк", "подписчик", "прогон", "обмен валют",
)


def blank_row() -> Dict[str, Any]:
    """A row with every column present and empty (NULL is an empty CSV field)."""
    return {name: "" for name in COLUMNS}


def compact(text: Optional[str], limit: int = 300) -> str:
    """One-line, length-capped copy of a free-text field (CSV stays readable)."""
    if not text:
        return ""
    line = " ".join(str(text).split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def marked_chat_id(entity) -> Optional[int]:
    """Telegram "marked" chat id, mirroring `service.engine.peer_id`.

    Kept local so discovery does not import the core (`service.engine` pulls
    `main.py`, which validates the service config at import). A test asserts the
    two agree, so the copy cannot silently drift.
    """
    if isinstance(entity, tl_types.User):
        return int(entity.id)
    if isinstance(entity, tl_types.Chat):
        return -int(entity.id)
    if isinstance(entity, tl_types.Channel):
        return -1000000000000 - int(entity.id)
    return None


def ref_for_username(username: Optional[str]) -> str:
    """`https://t.me/<name>` — the form `service.refs.parse_chat_ref` accepts."""
    name = (username or "").lstrip("@").strip().lower()
    return f"https://t.me/{name}" if name else ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _to_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first_number(text: str) -> Optional[int]:
    """`17 239` / `2,771` (any separator flavour) -> 17239; None without digits."""
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else None


# Audience clusters: the point of collecting thousands of chats is to pick the
# audiences worth selling to, so every row gets a label. Matching counts keywords
# with the title weighted twice (`cluster_of`): a plain first-match list breaks on
# stems, because «работ» sits inside «разработка» and every dev chat becomes "jobs".
CLUSTERS = (
    ("crypto", ("крипт", "crypto", "usdt", "btc", "биткоин", "bitcoin", "p2p",
                "трейд", "trading", "обмен валют", "binance", "ton coin",
                "токен", "кошел", "wallet", "майнинг", "арбитраж")),
    ("games", ("игр", "game", "гейм", "dota", "cs2", "кс 2", "gta", "wot",
               "eft", "wow", "roblox", "майнкрафт", "minecraft", "кланов",
               "гильд", "стим", "steam", "ps5", "xbox")),
    ("tech", ("python", "javascript", "java", "php", "golang", "rust", "c++",
              "kotlin", "swift", "devops", "docker", "kubernetes", "linux",
              "sql", "базы данных", "backend", "frontend", "react", "vue",
              "android", "ios", "тестировщ", "программист", "разработ",
              "разработчик", "системный администратор", "айти", "it-",
              "нейросет", "chatgpt", "промпт", "дата-", " qa")),
    ("auto", ("авто", "автомобил", "машины", "такси", "шины", "запчаст",
              "nissan", "тойота", "toyota", "bmw", "mercedes", "камаз",
              "мотоцикл", "мото ", "эвакуатор", "автосервис", "двигател")),
    ("logistics", ("грузоперевозк", "логистик", "логист", "груз", "перевозк",
                   "доставк", "cargo", "тракинг", "фур", "экспедит")),
    ("jobs", ("ваканс", "работа в", "работу ", "подработ", "резюме",
              "зарплат", "ищу сотрудник", "нанима", "собеседован", "стажиров",
              "ищу работу")),
    ("parents", ("мам", "мама", "родител", "дети", "детск", "детей", "ребен",
                 "ребён", "садик", "школьник", "беремен", "малыш", "няня")),
    ("study", ("егэ", "огэ", "студент", "универ", "вуз", "учёб", "учеб",
               "экзамен", "сессия", "диплом", "репетитор", "олимпиад")),
    ("health", ("здоров", "медиц", "врач", "похуд", "фитнес", "спортзал",
                "диет", "психолог", "психотерап", "массаж", "терапи")),
    ("hobby", ("рыбалк", "охот", "вело", "гриб", "футбол", "хокке", "шахмат",
               "кулинар", "рецепт", "огород", "дач", "цвет", "книг", "кино",
               "сериал", "музык", "гитар", "фото", "рисов", "вязан", "шить",
               "круиз", "туризм", "поход", "страйкбол", "моделист")),
    ("business", ("бизнес", "предпринимат", "маркетинг", "трафик", "продаж",
                  "клиент", "smm", "seo", "стартап", "франшиз", "инвестиц",
                  "инвест", "недвижим", "аренд", "ипотек", "финанс",
                  "бухгалтер", "налог", "тендер", "закупк")),
    ("city", ("барахолк", "район", "жк ", "жк.", "город", "сосед", "москва",
              "мск", "спб", "питер", "петербург", "краснодар", "казан",
              "екатеринбург", "новосибирск", "самар", "ростов", "уфа",
              "челябинск", "воронеж", "перм", "волгоград", "красноярск",
              "омск", "тюмен", "саратов", "ульяновск", "иркутск", "хабаровск",
              "ярославл", "владивосток", "махачкал", "томск", "оренбург",
              "кемерово", "новокузнецк", "рязан", "астрахан", "пенз", "липецк",
              "киров", "тула", "чебоксар", "калининград", "курск",
              "ставропол", "тверь", "ташкент", "алмат", "бишкек", "минск",
              "киев", "київ", "одес", "харьков", "днепр", "тбилиси", "ереван",
              "баку", "дубай", "самарканд", "бухара")),
    ("chat", ("чат", "chat", "общение", "флуд", "флудил", "болтал",
              "знакомств", "друз")),
)


def cluster_of(title: Optional[str], about: Optional[str]) -> str:
    """Audience label of a chat from its title and description.

    Keywords are counted, a title hit weighing twice a description hit: a plain
    first-match list would label every developer chat "jobs", because «работ»
    sits inside «разработка». Returns "" for a row without any text, and
    "other" when nothing matched.
    """
    title_blob = (title or "").lower()
    about_blob = (about or "").lower()
    if not title_blob.strip() and not about_blob.strip():
        return ""
    best_name, best_score = "", 0
    for name, keywords in CLUSTERS:
        score = 0
        for word in keywords:
            if word in title_blob:
                score += 2
            elif word in about_blob:
                score += 1
        if score > best_score:
            best_name, best_score = name, score
    return best_name or "other"


# ── scoring ──────────────────────────────────────────────────────────────────

def score_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Fills the score_* columns from the numbers already in the row.

    Nothing is invented: a criterion that cannot be measured stays empty and is
    named in `score_notes`. Traffic falls back to a history sample, then
    week/7, then month/30 when the daily figure is absent, and says so.
    """
    notes: List[str] = []
    for part in str(row.get("score_notes") or "").split("; "):
        if part.strip() and part.strip() not in notes:
            notes.append(part.strip())

    def note(text: str) -> None:
        if text not in notes:
            notes.append(text)

    participants = _to_int(row.get("participants"))
    per_day = _to_int(row.get("msg_per_day"))

    if per_day is None:
        sample = _to_float(row.get("msg_per_day_sample"))
        week = _to_int(row.get("msg_per_week"))
        month = _to_int(row.get("msg_per_month"))
        if sample is not None:
            per_day = round(sample)
            note("traffic from sample")
        elif week is not None:
            per_day = round(week / 7)
            note("traffic from week")
        elif month is not None:
            per_day = round(month / 30)
            note("traffic from month")

    if participants is None:
        note("participants unknown")
    if per_day is None:
        note("traffic unknown")

    size = traffic = density = online = None
    if participants is not None:
        if 2000 <= participants <= 50000:
            size = 2
        elif 1000 <= participants < 2000 or 50000 < participants <= 200000:
            size = 1
        else:
            size = 0

    if per_day is not None:
        traffic = 2 if per_day >= 300 else 1 if per_day >= 100 else 0
        if participants:
            density = (per_day * 1000.0 / participants)
            density = 2 if density >= 10 else 1 if density >= 3 else 0
        else:
            note("density needs participants")

    # The public t.me page carries "N members, M online": the only liveness
    # signal that costs nothing. It is a snapshot, so the note says so.
    online_now = _to_int(row.get("online_now"))
    if online_now is not None and participants:
        share = online_now * 100.0 / participants
        row["online_ratio"] = round(share, 1)
        online = 2 if share >= 5 else 1 if share >= 1 else 0
        note(f"online {online_now} at fetch time (snapshot)")

    # A directory rank (Combot ranks groups by messages) is an ordinal proxy for
    # traffic: free, and available for thousands of chats at once. It is not
    # messages per day, so it is labelled as what it is.
    rank = _to_int(row.get("source_rank"))
    if rank is not None:
        rank_score = 2 if rank <= 200 else 1 if rank <= 2000 else 0
        note(f"rank {rank} in {row.get('source_list') or 'directory'} "
             "(activity order, not messages/day)")
    else:
        rank_score = None

    rules = {"allowed": 2, "restricted": 1, "banned": 0}.get(
        (row.get("rules_bots") or "").strip().lower())
    if rules is None:
        note("rules not confirmed")

    text = f"{row.get('title', '')} {row.get('about', '')}".lower()
    # Derived label, recomputed like the scores (a human edits `notes`, not this).
    row["cluster"] = cluster_of(row.get("title", ""), row.get("about", ""))
    topic = None
    if text.strip():
        # The blacklist reads the TITLE, not the description. A chat states its
        # own purpose in the title («Знакомства 18+», «Казино чат»), while the
        # description is where the RULES live — and rules name the forbidden
        # things by nature: «спам запрещён», «бан за наркотики и оружие»,
        # «общение, знакомства, обмен валюты». Matching the description marked
        # exactly the well-moderated city chats as junk (14 of 125 picked chats
        # on 2026-11-17: Сочи, Хургада, Тель-Авив, Новороссийск).
        if any(word in (row.get("title") or "").lower()
               for word in BLACKLIST_TOPICS):
            topic = 0
        elif any(word in text for word in PRIORITY_TOPICS):
            topic = 2
        else:
            topic = 1
    else:
        note("topic needs a title/about")

    auto_parts = [size, traffic, density]
    auto = sum(part for part in auto_parts if part is not None)
    auto_max = 2 * sum(1 for part in auto_parts if part is not None)
    all_parts = auto_parts + [online, rank_score, rules, topic]

    row["score_size"] = "" if size is None else size
    row["score_traffic"] = "" if traffic is None else traffic
    row["score_density"] = "" if density is None else density
    row["score_online"] = "" if online is None else online
    row["score_rank"] = "" if rank_score is None else rank_score
    row["score_rules"] = "" if rules is None else rules
    row["score_topic"] = "" if topic is None else topic
    row["score_auto"] = auto
    row["score_auto_max"] = auto_max
    row["score_total"] = sum(part for part in all_parts if part is not None)
    row["score_total_max"] = 2 * sum(1 for part in all_parts if part is not None)
    row["score_notes"] = "; ".join(notes)
    return row


# ── CSV input / output ───────────────────────────────────────────────────────

def _identity(row: Dict[str, Any]) -> str:
    """Merge key: public username wins, then chat_id, then the raw ref."""
    username = (row.get("username") or "").lstrip("@").strip().lower()
    if username:
        return f"u:{username}"
    chat_id = str(row.get("chat_id") or "").strip()
    if chat_id:
        return f"i:{chat_id}"
    return f"r:{(row.get('ref') or '').strip().lower()}"


def load_rows(path: str) -> Dict[str, Dict[str, Any]]:
    """Reads an existing CSV into {identity: row}; a missing file is empty."""
    if not path or not os.path.isfile(path):
        return {}
    rows: Dict[str, Dict[str, Any]] = {}
    with open(path, encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            clean = blank_row()
            for name in COLUMNS:
                value = row.get(name)
                clean[name] = "" if value is None else value
            rows[_identity(clean)] = clean
    return rows


def merge_row(old: Optional[Dict[str, Any]], new: Dict[str, Any]) -> Dict[str, Any]:
    """Refreshes measured fields, keeps what a human owns.

    Fresh numbers and titles overwrite the old ones; `MANUAL_COLUMNS` survive
    when they already carry a value, so a re-run cannot erase work. Provenance
    keeps the first sighting and appends later sources.
    """
    if not old:
        return new
    merged = dict(old)
    for name in COLUMNS:
        fresh = new.get(name, "")
        if name == "status":
            # The tool may move status forward out of "new", never back.
            if str(old.get(name) or "").strip() not in ("", "new"):
                continue
            merged[name] = fresh or old.get(name) or ""
            continue
        if name in MANUAL_COLUMNS and str(old.get(name) or "").strip():
            continue
        if name in ("found_at",):
            merged[name] = old.get(name) or fresh
            continue
        if name == "found_by":
            old_sources = {part for part in str(old.get(name) or "").split(",") if part}
            new_sources = {part for part in str(fresh).split(",") if part}
            merged[name] = ",".join(sorted(old_sources | new_sources))
            continue
        if name == "source_list":
            # A chat can sit in several directory lists; keep all of them.
            old_lists = {part for part in str(old.get(name) or "").split(",") if part}
            new_lists = {part for part in str(fresh).split(",") if part}
            merged[name] = ",".join(sorted(old_lists | new_lists))
            continue
        if str(fresh).strip() or name not in merged:
            merged[name] = fresh
    return merged


def write_rows(path: str, rows: Iterable[Dict[str, Any]]) -> int:
    """Atomic write: temp file in the target directory, then `os.replace`."""
    ordered = list(rows)
    directory = os.path.dirname(os.path.abspath(path)) or "."
    handle, temp_path = tempfile.mkstemp(prefix=".find_chats-", suffix=".csv",
                                         dir=directory)
    try:
        with os.fdopen(handle, "w", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out, lineterminator="\n")
            writer.writerow(COLUMNS)
            for row in ordered:
                writer.writerow([row.get(name, "") for name in COLUMNS])
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return len(ordered)


# ── Combot top lists: thousands of chats with member counts, no account ──────

COMBOT_BASE = "https://combot.org"
COMBOT_GROUPS_PATH = "/top/telegram/groups"
COMBOT_ROW_RE = re.compile(r'<a[^>]*class="chat-row-link"[^>]*>.*?</a>', re.S)
COMBOT_HREF_RE = re.compile(r'href="https://t\.me/([A-Za-z][A-Za-z0-9_]{4,31})"')
COMBOT_RANK_RE = re.compile(r'<span class="rank-num">\s*(\d+)\s*</span>')
COMBOT_TITLE_RE = re.compile(r'<div class="chat-title">(.*?)</div>', re.S)
COMBOT_MEMBERS_RE = re.compile(r'<div class="col-members">([\d\s.,\u00a0]*)</div>')
COMBOT_LANG_RE = re.compile(r'<div class="col-lang">\s*([A-Za-z-]{0,8})\s*</div>')


def parse_combot_rows(html: str, list_name: str) -> List[Dict[str, Any]]:
    """Reads one page of a Combot top-groups list.

    Combot ranks public groups by message volume and prints the title, the
    member count and the language next to each one, a hundred rows per page.
    That makes it the only free source with size for thousands of chats at
    once — and an activity order (the rank) to go with it. Only public metadata
    is read here, never message content.
    """
    rows: List[Dict[str, Any]] = []
    for block in COMBOT_ROW_RE.findall(html or ""):
        opening_end = block.find(">")
        href = COMBOT_HREF_RE.search(block[:opening_end])
        if not href:
            continue
        username = href.group(1).lower()
        rank = _first_number(COMBOT_RANK_RE.search(block).group(1)
                             if COMBOT_RANK_RE.search(block) else "")
        members = _first_number(COMBOT_MEMBERS_RE.search(block).group(1)
                               if COMBOT_MEMBERS_RE.search(block) else "")
        title = COMBOT_TITLE_RE.search(block)
        lang = COMBOT_LANG_RE.search(block)
        row = blank_row()
        row["ref"] = ref_for_username(username)
        row["username"] = username
        row["title"] = compact(unescape(ANY_TAG_RE.sub(" ", title.group(1)))
                              if title else "", 120)
        row["peer_kind"] = "supergroup"
        row["participants"] = members or ""
        row["language"] = (lang.group(1) if lang else "") or ""
        row["source_list"] = list_name
        row["source_rank"] = rank or ""
        row["found_by"] = "combot"
        row["found_at"] = _now_iso()
        row["last_checked"] = row["found_at"]
        row["status"] = "new"
        rows.append(row)
    return rows


# ── TeleGid: a hand-curated catalogue that tells chats from channels ─────────
# Unlike Combot, this one carries no size: it is a human-made catalogue of
# city/country pages and topic lists, and every page splits its cards into
# «Чаты» (section id="supergroup") and «Каналы» (id="channel"). That split is
# the whole value here — a channel is useless for a digest, and most catalogues
# mix the two. Size and liveness are then read from the public t.me page, as
# for every other account-free source.
TELEGID_BASE = "https://telegid.me"
TELEGID_SITEMAP = TELEGID_BASE + "/sitemap.xml"
TELEGID_SECTION_RE = re.compile(
    r'<div class="article_section mb-4" id="([a-z_]+)">(.*?)'
    r'(?=<div class="article_section mb-4" id=|</article>)', re.S)
TELEGID_CARD_RE = re.compile(r'(?=<div class="link-container")')
TELEGID_TITLE_RE = re.compile(
    r'<div class="text-truncate link-container-title">\s*(.*?)\s*</div>', re.S)
TELEGID_DESC_RE = re.compile(
    r'<div class="text-muted small link-container-desc">\s*(.*?)\s*</div>', re.S)
TELEGID_HREF_RE = re.compile(r'href="([^"]*t\.me/[^"]+)"')


def parse_telegid_page(html: str, list_name: str) -> List[Dict[str, Any]]:
    """Chats of one TeleGid page; channels are dropped, not tagged.

    The page is read as sections, not as one flat list: the id of the section
    ("supergroup" or "channel") is the catalogue's own statement of what the
    card is, and it is more reliable than a title or a member count. Only cards
    of the chat section become candidates — a channel page has «подписчики»
    instead of «участники», and the bot cannot read it at all.

    Nothing here is size-filtered: the catalogue does not know the size, so the
    caller reads the public page next, exactly as for the Combot rows.
    """
    rows: List[Dict[str, Any]] = []
    for section_id, body in TELEGID_SECTION_RE.findall(html or ""):
        if section_id != "supergroup":
            continue
        for block in TELEGID_CARD_RE.split(body):
            title = TELEGID_TITLE_RE.search(block)
            if not title:
                continue
            href = TELEGID_HREF_RE.search(block)
            if not href:
                continue
            parsed = refs.parse_chat_ref(href.group(1))
            if parsed is None or parsed.kind != "username":
                continue
            desc = TELEGID_DESC_RE.search(block)
            row = blank_row()
            row["ref"] = ref_for_username(parsed.value)
            row["username"] = parsed.value.lower()
            row["title"] = compact(unescape(ANY_TAG_RE.sub(" ", title.group(1))), 120)
            row["about"] = compact(unescape(ANY_TAG_RE.sub(" ", desc.group(1)))
                                  if desc else "", 300)
            row["peer_kind"] = "supergroup"
            row["source_list"] = list_name
            row["found_by"] = "telegid"
            row["found_at"] = _now_iso()
            row["last_checked"] = row["found_at"]
            row["status"] = "new"
            rows.append(row)
    return rows


def telegid_urls(args: argparse.Namespace) -> List[str]:
    """Pages to read: what the owner named, else the catalogue's own sitemap.

    The sitemap is the honest way in: it is published for crawlers, and it
    lists city/country pages (`/catalog/<country>/<city>`) and topic lists
    (`/catalog/supergroups/<topic>`). Channel topic pages are skipped by name —
    reading them would only produce titles we then have to throw away.
    """
    if args.telegid_url:
        return list(args.telegid_url)
    try:
        response = httpx.get(TELEGID_SITEMAP, timeout=args.http_timeout,
                             follow_redirects=True,
                             headers={"User-Agent": USER_AGENT})
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise SystemExit(f"Не удалось прочитать {TELEGID_SITEMAP}: {exc}")
    found: List[str] = []
    for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", response.text):
        path = loc.split("telegid.me", 1)[-1]
        parts = [piece for piece in path.split("/") if piece]
        if len(parts) == 3 and parts[:2] == ["catalog", "supergroups"]:
            found.append(loc)
        elif len(parts) == 3 and parts[0] == "catalog" and parts[1] != "channels":
            found.append(loc)          # /catalog/<country>/<city>
    return found


def run_telegid(args: argparse.Namespace) -> List[Dict[str, Any]]:
    """Walks TeleGid pages: names, titles, descriptions; no account involved."""
    urls = telegid_urls(args)
    if args.telegid_max_pages:
        urls = urls[:args.telegid_max_pages]
    print(f"  telegid: страниц к чтению {len(urls)}")
    rows: List[Dict[str, Any]] = []
    seen: set = set()
    errors = 0
    with httpx.Client(timeout=args.http_timeout, follow_redirects=True,
                      headers={"User-Agent": USER_AGENT,
                               "Accept-Language": "ru,en"}) as client:
        for done, url in enumerate(urls, 1):
            list_name = "telegid:" + url.split("telegid.me", 1)[-1].strip("/")
            try:
                response = client.get(url)
                if response.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        f"HTTP {response.status_code}", request=response.request,
                        response=response)
            except httpx.HTTPError as exc:
                errors += 1
                print(f"  ! {url}: {exc}", file=sys.stderr)
                if errors >= args.max_http_errors:
                    print("  ! слишком много сетевых ошибок, останавливаюсь",
                          file=sys.stderr)
                    break
                continue
            page_rows = parse_telegid_page(response.text, list_name)
            fresh = 0
            for row in page_rows:
                if row["username"] in seen:
                    continue
                seen.add(row["username"])
                rows.append(row)
                fresh += 1
            if done % 25 == 0:
                print(f"  telegid: страниц {done}/{len(urls)}, чатов {len(rows)}")
            if args.delay:
                time.sleep(args.delay)
    return rows


def run_combot(args: argparse.Namespace) -> List[Dict[str, Any]]:
    """Walks the Combot top-groups lists: cheap (one request per 100 chats)."""
    lists = args.combot_lang or ["ru"]
    rows: List[Dict[str, Any]] = []
    with httpx.Client(timeout=args.http_timeout, follow_redirects=True,
                      headers={"User-Agent": USER_AGENT}) as client:
        for lang in lists:
            list_name = "all" if lang in ("all", "") else lang
            path = COMBOT_GROUPS_PATH + ("" if list_name == "all" else f"/{list_name}")
            page = max(args.combot_start_page, 1)
            pages_done = 0
            while pages_done < args.combot_max_pages:
                if args.combot_pages and pages_done >= args.combot_pages:
                    break
                try:
                    response = client.get(f"{COMBOT_BASE}{path}",
                                          params={"page": page})
                except httpx.HTTPError as exc:
                    print(f"  ! combot {list_name} стр.{page}: {exc}", file=sys.stderr)
                    break
                if response.status_code != 200:
                    print(f"  ! combot {list_name} стр.{page}: HTTP "
                          f"{response.status_code}", file=sys.stderr)
                    break
                page_rows = parse_combot_rows(response.text, f"combot:{list_name}")
                if not page_rows:
                    print(f"  combot:{list_name}: конец списка на стр.{page} "
                          f"(собрано {pages_done} стр.)")
                    break
                rows.extend(page_rows)
                pages_done += 1
                page += 1
                if pages_done % 10 == 0:
                    print(f"  combot:{list_name}: {pages_done} стр., "
                          f"{len(rows)} чатов всего")
                if args.delay:
                    time.sleep(args.delay)
    return rows


# ── the public t.me page: no Telegram account, no API key ────────────────────

PREVIEW_TITLE_RE = re.compile(
    r'<div class="tgme_page_title"[^>]*>\s*<span[^>]*>(.*?)</span>', re.S)
PREVIEW_EXTRA_RE = re.compile(r'<div class="tgme_page_extra">(.*?)</div>', re.S)
PREVIEW_DESC_RE = re.compile(r'<div class="tgme_page_description"[^>]*>(.*?)</div>', re.S)
ANY_TAG_RE = re.compile(r"<[^>]+>")

# The page is fetched with `Accept-Language: en`, but a proxy or a cache may
# still answer in Russian; both wordings are accepted.
CHAT_WORDS = ("member", "participant", "участник")
CHANNEL_WORDS = ("subscriber", "подписчик")


def parse_tme_page(html: str) -> Dict[str, Any]:
    """Reads the public preview page of `https://t.me/<username>`.

    Returns {} unless the page describes a group chat or a channel; `kind` is
    "chat" (the page says "N members") or "channel" ("N subscribers") — that
    wording is the channel filter, and it needs no account. Only the numbers
    and the texts are extracted; nothing is guessed.
    """
    extra_match = PREVIEW_EXTRA_RE.search(html or "")
    if not extra_match:
        return {}
    extra = unescape(ANY_TAG_RE.sub(" ", extra_match.group(1))).strip()
    lowered = extra.lower()
    if any(word in lowered for word in CHANNEL_WORDS):
        kind = "channel"
    elif any(word in lowered for word in CHAT_WORDS):
        kind = "chat"
    else:
        return {}

    head, _, tail = extra.partition(",")
    title_match = PREVIEW_TITLE_RE.search(html)
    desc_match = PREVIEW_DESC_RE.search(html)
    return {
        "kind": kind,
        "participants": _first_number(head),
        "online_now": _first_number(tail) if tail else None,
        "title": compact(unescape(ANY_TAG_RE.sub("", title_match.group(1)))
                         if title_match else "", 120),
        "about": compact(unescape(ANY_TAG_RE.sub(" ", desc_match.group(1)))
                         if desc_match else ""),
        "verified": int("verified-icon" in html),
    }


def row_from_preview(username: str, page: Dict[str, Any],
                     found_by: str) -> Optional[Dict[str, Any]]:
    """A row from a public preview page; channels and non-chats give None."""
    if not page or page.get("kind") != "chat":
        return None
    row = blank_row()
    row["ref"] = ref_for_username(username)
    row["username"] = username.lower()
    row["title"] = page.get("title") or ""
    row["about"] = page.get("about") or ""
    row["peer_kind"] = "supergroup"  # a public link implies a supergroup
    row["participants"] = page.get("participants") or ""
    row["online_now"] = page.get("online_now") or ""
    row["tg_verified"] = page.get("verified") or ""
    row["found_by"] = found_by
    row["found_at"] = _now_iso()
    row["last_checked"] = row["found_at"]
    row["status"] = "new"
    return row


def run_preview(args: argparse.Namespace, candidates: Iterable[str],
                found_by: str = "preview", quiet: bool = False,
                client: Optional[httpx.Client] = None) -> List[Dict[str, Any]]:
    """Reads public t.me pages: free, account-free, and it never joins.

    `quiet` turns the per-chat line into a progress counter: a bulk run over
    thousands of chats would otherwise flood the log. A caller that already has
    an `httpx.Client` (the Combot path) passes it in, so one connection pool
    serves the whole run.
    """
    rows: List[Dict[str, Any]] = []
    own_client = client is None
    if own_client:
        client = httpx.Client(timeout=args.http_timeout, follow_redirects=True,
                              headers={"User-Agent": USER_AGENT,
                                       "Accept-Language": "en"})
    errors = 0
    checked = 0
    try:
        for raw in candidates:
            checked += 1
            parsed = refs.parse_chat_ref(raw)
            if parsed is None:
                if not quiet:
                    print(f"  - {str(raw).strip()}: не ссылка на публичный чат")
                continue
            if parsed.kind != "username":
                if not quiet:
                    print(f"  - {str(raw).strip()}: инвайт-ссылка (приватный чат)")
                continue
            try:
                response = client.get(f"https://t.me/{parsed.value}")
            except httpx.HTTPError as exc:
                errors += 1
                print(f"  ! {parsed.value}: {exc}", file=sys.stderr)
                if errors >= args.max_http_errors:
                    print("  ! слишком много сетевых ошибок, останавливаюсь",
                          file=sys.stderr)
                    break
                continue
            if response.status_code == 429:
                errors += 1
                print(f"  ! {parsed.value}: 429, пауза {args.delay * 5:.0f}s",
                      file=sys.stderr)
                time.sleep(args.delay * 5)
                continue
            if response.status_code >= 400:
                errors += 1
                if not quiet:
                    print(f"  ! {parsed.value}: HTTP {response.status_code}",
                          file=sys.stderr)
                continue
            page = parse_tme_page(response.text)
            if not page:
                if not quiet:
                    print(f"  - {parsed.value}: страница без участников "
                          "(не чат/канал, или имя свободно)")
                continue
            if page["kind"] == "channel":
                if not quiet:
                    print(f"  - {parsed.value}: канал, пропуск")
                continue
            row = row_from_preview(parsed.value, page, found_by)
            rows.append(row)
            if quiet:
                if checked % 25 == 0:
                    print(f"  t.me: проверено {checked}, найдено {len(rows)}")
            else:
                print(f"  + {row['username']}: {row['participants']} участников, "
                      f"{row['online_now'] or '?'} онлайн | {row['title'][:40]}")
            if args.delay:
                time.sleep(args.delay * random.uniform(0.8, 1.2))
    finally:
        if own_client:
            client.close()
    return rows


def expand_once(args: argparse.Namespace, rows: List[Dict[str, Any]],
                seen: set, found_by: str = "expand") -> List[Dict[str, Any]]:
    """One hop through the descriptions of the rows already found.

    A community chat usually links its siblings, so the pool grows without any
    account: the new names go through the same public-page reader.
    """
    names: List[str] = []
    for row in rows:
        blob = f"{row.get('about', '')} {row.get('title', '')}"
        for name in sibling_usernames(blob):
            if name not in seen and name not in names:
                names.append(name)
    if not names:
        return []
    names = names[: args.expand_limit]
    print(f"  расширение: {len(names)} новых имён из описаний найденных чатов")
    fresh = run_preview(args, names, found_by=found_by)
    for row in fresh:
        seen.add(row["username"])
    return fresh


# ── TGStat API ───────────────────────────────────────────────────────────────

def tgstat_get(client: httpx.Client, path: str, token: str, params: Dict[str, Any],
               delay: float) -> Dict[str, Any]:
    """One TGStat call with a polite delay; raises RuntimeError on `status: error`."""
    query = dict(params)
    query["token"] = token
    response = client.get(f"{TGSTAT_BASE}{path}", params=query)
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "ok":
        raise RuntimeError(f"TGStat {path}: {payload.get('error')}")
    if delay:
        time.sleep(delay)
    return payload.get("response") or {}


def row_from_tgstat_item(item: Dict[str, Any], found_by: str) -> Optional[Dict[str, Any]]:
    """Maps a `/channels/search` item to a row; channels and junk give None."""
    if (item.get("peer_type") or "").lower() != "chat":
        return None
    username = (item.get("username") or "").lstrip("@").strip().lower()
    if not username:
        return None
    row = blank_row()
    row["ref"] = ref_for_username(username)
    row["username"] = username
    row["title"] = compact(item.get("title"), 120)
    row["about"] = compact(item.get("about"))
    row["peer_kind"] = "chat"
    row["tgstat_id"] = item.get("id") or ""
    row["participants"] = item.get("participants_count") or ""
    created = _to_int(item.get("created_at"))
    if created:
        row["created_at"] = datetime.fromtimestamp(
            created, tz=timezone.utc).replace(microsecond=0).isoformat()
    row["found_by"] = found_by
    row["found_at"] = _now_iso()
    row["last_checked"] = row["found_at"]
    row["status"] = "new"
    return row


def apply_tgstat_stat(row: Dict[str, Any], stat: Dict[str, Any]) -> Dict[str, Any]:
    """Copies the chat-specific `channels/stat` numbers into the row."""
    mapping = {
        "participants": "participants_count",
        "dau": "dau",
        "wau": "wau",
        "mau": "mau",
        "online_day": "online_count_day_time",
        "online_night": "online_count_night_time",
        "msg_per_day": "messages_count_yesterday",
        "msg_per_week": "messages_count_last_week",
        "msg_per_month": "messages_count_last_month",
        "msg_total": "messages_count_total",
    }
    for column, key in mapping.items():
        value = stat.get(key)
        if value is not None:
            row[column] = value
    if stat.get("title") and not row.get("title"):
        row["title"] = compact(stat.get("title"), 120)
    return row


def run_tgstat(args: argparse.Namespace, token: str) -> List[Dict[str, Any]]:
    """Searches TGStat for chats and enriches each hit with `/channels/stat`."""
    if not args.country:
        raise SystemExit("--method tgstat требует --country (TGStat требует "
                         "географию): например --country ru")
    queries = list(args.query)
    if not queries and not args.category:
        raise SystemExit("--method tgstat: нужен хотя бы --query или --category")
    rows: List[Dict[str, Any]] = []
    found_by = "tgstat"
    with httpx.Client(timeout=30.0, headers={"User-Agent": USER_AGENT},
                      follow_redirects=True) as client:
        jobs = []
        for category in (args.category or [None]):
            for query in (queries or [None]):
                jobs.append((query, category))
        for query, category in jobs:
            params: Dict[str, Any] = {
                "peer_type": "chat",
                "country": args.country,
                "language": args.language,
                "limit": min(args.limit, 100),
            }
            if query:
                params["q"] = query
            if category:
                params["category"] = category
            if not query and not category:
                continue
            try:
                response = tgstat_get(client, "/channels/search", token, params,
                                      args.delay)
            except (httpx.HTTPError, RuntimeError) as exc:
                print(f"  ! tgstat search {query or category}: {exc}", file=sys.stderr)
                continue
            items = response.get("items") or []
            print(f"  tgstat «{query or category}» -> {len(items)} hits")
            for item in items:
                row = row_from_tgstat_item(item, found_by)
                if row:
                    row["category"] = category or ""
                    row["country"] = args.country
                    row["language"] = args.language
                    rows.append(row)

        if args.enrich:
            for index, row in enumerate(rows, 1):
                try:
                    stat = tgstat_get(client, "/channels/stat", token,
                                      {"channelId": row["ref"]}, args.delay)
                except (httpx.HTTPError, RuntimeError) as exc:
                    print(f"  ! tgstat stat {row['username']}: {exc}", file=sys.stderr)
                    continue
                apply_tgstat_stat(row, stat)
                print(f"  [{index}/{len(rows)}] stat {row['username']}: "
                      f"{row.get('participants') or '?'} участников, "
                      f"{row.get('msg_per_day') or '?'} сообщений/сутки")
    return rows


# ── Telegram (MTProto), no joining ───────────────────────────────────────────

def _is_chat_entity(entity) -> bool:
    """True for a group chat: a supergroup, or a basic group (`chat`).

    In practice only supergroups reach the CSV: the TL `chat` object has no
    `username` field, so a basic group cannot be found by a public username at
    all (public links are a supergroup/channel feature). The basic-group branch
    is kept for the rare entity that still arrives with one.
    """
    if isinstance(entity, tl_types.Chat):
        return True
    if isinstance(entity, tl_types.Channel):
        return bool(getattr(entity, "megagroup", False))
    return False


def row_from_entity(entity, found_by: str) -> Optional[Dict[str, Any]]:
    """Maps a resolved Telethon entity to a row; channels and anonymous
    chats give None.

    A row is only useful when the chat has a public username: that is the `ref`
    the bot importer feeds to `service.refs.parse_chat_ref`. The TL `chat`
    object has no username field, so basic groups drop out here — as they must,
    because they cannot be discovered publicly in the first place.
    """
    if not _is_chat_entity(entity):
        return None
    username = (getattr(entity, "username", None) or "").lstrip("@").lower()
    if not username:
        return None
    row = blank_row()
    row["ref"] = ref_for_username(username)
    row["username"] = username
    row["title"] = compact(getattr(entity, "title", None), 120)
    row["chat_id"] = marked_chat_id(entity) or ""
    row["peer_kind"] = "basic_group" if isinstance(entity, tl_types.Chat) else "supergroup"
    row["about"] = compact(getattr(entity, "about", None))
    created = getattr(entity, "date", None)
    if created is not None:
        row["created_at"] = created.astimezone(timezone.utc).replace(
            microsecond=0).isoformat()
    row["tg_verified"] = int(bool(getattr(entity, "verified", False)))
    row["tg_scam"] = int(bool(getattr(entity, "scam", False)))
    row["tg_fake"] = int(bool(getattr(entity, "fake", False)))
    row["tg_restricted"] = int(bool(getattr(entity, "restricted", False)))
    row["join_by_request"] = int(bool(getattr(entity, "join_request", False)))
    row["content_protected"] = int(bool(getattr(entity, "noforwards", False)))
    slowmode = getattr(entity, "slowmode_seconds", None)
    row["slowmode_seconds"] = slowmode or ""
    row["found_by"] = found_by
    row["found_at"] = _now_iso()
    row["last_checked"] = row["found_at"]
    row["status"] = "new"
    return row


async def enrich_entity(client, entity, row: Dict[str, Any]) -> Dict[str, Any]:
    """Reads participants / about / pinned id without joining (best effort)."""
    if isinstance(entity, tl_types.Channel):
        try:
            full = (await client(functions.channels.GetFullChannelRequest(
                channel=entity))).full_chat
        except Exception as exc:  # noqa: BLE001 - discovery must not die on one chat
            row["score_notes"] = compact(f"enrich failed: {exc}", 120)
            return row
        if full.participants_count is None:
            row["participants_hidden"] = 1
        else:
            row["participants"] = full.participants_count
        if full.about:
            row["about"] = compact(full.about)
        slowmode = getattr(full, "slowmode_seconds", None)
        if slowmode:
            row["slowmode_seconds"] = slowmode
        if getattr(full, "linked_chat_id", None):
            row["notes"] = f"linked_chat_id={full.linked_chat_id}"
    else:  # basic group: the member list arrives with the full chat
        try:
            full = (await client(functions.messages.GetFullChatRequest(
                chat_id=entity.id))).full_chat
        except Exception as exc:  # noqa: BLE001
            row["score_notes"] = compact(f"enrich failed: {exc}", 120)
            return row
        participants = getattr(full, "participants", None)
        if isinstance(participants, tl_types.ChatParticipants):
            row["participants"] = len(participants.participants)
        elif participants is not None:
            row["participants_hidden"] = 1
        if getattr(full, "about", None):
            row["about"] = compact(full.about)
    return row


async def resolve_ref(client, text: str):
    """`service.refs.parse_chat_ref` -> a Telethon entity, or (None, reason)."""
    parsed = refs.parse_chat_ref(text)
    if parsed is None:
        return None, "unparsed"
    if parsed.kind != "username":
        return None, "invite (private chat: not discoverable this way)"
    try:
        entity = await client.get_entity("@" + parsed.value)
    except errors.UsernameNotOccupiedError:
        return None, "username not found"
    except errors.UsernameInvalidError:
        return None, "username invalid"
    except Exception as exc:  # noqa: BLE001
        return None, compact(str(exc), 120)
    if not _is_chat_entity(entity):
        return None, "not a group chat (channel or user)"
    return entity, "ok"


async def probe_refs(client, candidates: Iterable[str], args: argparse.Namespace,
                     found_by: str) -> List[Dict[str, Any]]:
    """Resolves and enriches explicit references without joining."""
    rows: List[Dict[str, Any]] = []
    for raw in candidates:
        entity, reason = await resolve_ref(client, raw)
        if entity is None:
            print(f"  - {raw.strip()}: {reason}")
            continue
        row = row_from_entity(entity, found_by)
        if row is None:
            print(f"  - {raw.strip()}: not a group chat")
            continue
        if args.enrich:
            row = await enrich_entity(client, entity, row)
        rows.append(row)
        print(f"  + {row['username']}: {row.get('participants') or '?'} участников"
              f"{', участники скрыты' if row.get('participants_hidden') else ''}")
        await _pause(args)
    return rows


async def run_telegram(args: argparse.Namespace, client) -> List[Dict[str, Any]]:
    """`contacts.search` over the query matrix; the server caps hits per query."""
    if not args.query:
        raise SystemExit("--method telegram: нужен хотя бы один --query")
    rows: List[Dict[str, Any]] = []
    seen: set = set()
    for query in args.query:
        try:
            found = await client(functions.contacts.SearchRequest(
                q=query, limit=args.search_limit))
        except errors.FloodWaitError as exc:
            await asyncio.sleep(_flood_wait(exc, args))
            continue
        except Exception as exc:  # noqa: BLE001
            print(f"  ! search «{query}»: {compact(str(exc), 120)}", file=sys.stderr)
            continue
        hits = [entity for entity in (found.chats or []) if _is_chat_entity(entity)]
        print(f"  telegram «{query}» -> {len(found.chats or [])} объектов, "
              f"{len(hits)} чатов")
        for entity in hits:
            row = row_from_entity(entity, "telegram")
            if row is None or _identity(row) in seen:
                continue
            seen.add(_identity(row))
            if args.enrich:
                row = await enrich_entity(client, entity, row)
            rows.append(row)
            await _pause(args)
    return rows


async def _pause(args: argparse.Namespace) -> None:
    """Polite, slightly jittered delay so the account does not look like a bot."""
    delay = max(args.delay, 0.0)
    if delay:
        await asyncio.sleep(delay * random.uniform(0.8, 1.2))


def _flood_wait(exc, args: argparse.Namespace) -> float:
    """Seconds to wait for a FloodWait, or a SystemExit when it is too long.

    Never sleep silently for hours: a long FloodWait aborts with advice.
    """
    seconds = int(getattr(exc, "seconds", 0) or 0)
    if seconds > args.max_floodwait:
        raise SystemExit(
            f"Telegram FloodWait {seconds}s (> --max-floodwait {args.max_floodwait}). "
            "Подождите или возьмите другой аккаунт для сканирования.")
    print(f"  ~ FloodWait {seconds}s, ждём…")
    return seconds + 1


# ── join-sample: the only method that joins ──────────────────────────────────

async def join_and_sample(client, entity, row: Dict[str, Any],
                          args: argparse.Namespace) -> Dict[str, Any]:
    """Joins, samples history for a real messages/day figure, optionally leaves."""
    if isinstance(entity, tl_types.Chat):
        row["score_notes"] = compact(
            "basic group: API cannot join, needs an invite by a member")
        row["status"] = "rejected"
        return row
    try:
        await client(functions.channels.JoinChannelRequest(channel=entity))
    except errors.FloodWaitError as exc:
        await asyncio.sleep(_flood_wait(exc, args))
        return row
    except Exception as exc:  # noqa: BLE001
        row["score_notes"] = compact(f"join failed: {exc}", 160)
        print(f"  ! join {row['username']}: {compact(str(exc), 120)}", file=sys.stderr)
        return row

    messages = [msg async for msg in client.iter_messages(entity, limit=args.sample_limit)]
    dates = [msg.date for msg in messages if getattr(msg, "date", None)]
    if dates:
        span_days = max((max(dates) - min(dates)).days, 1) + 1
        row["msg_per_day_sample"] = round(len(dates) / span_days, 1)
    try:
        full = (await client(functions.channels.GetFullChannelRequest(
            channel=entity))).full_chat
        if full.participants_count:
            row["participants"] = full.participants_count
        pinned_id = getattr(full, "pinned_msg_id", None)
        if pinned_id:
            pinned = await client.get_messages(entity, ids=pinned_id)
            if pinned is not None:
                row["rules_snippet"] = compact(getattr(pinned, "raw_text", ""), 400)
    except Exception as exc:  # noqa: BLE001
        print(f"  ! full info {row['username']}: {compact(str(exc), 100)}",
              file=sys.stderr)

    if args.leave:
        try:
            await client(functions.channels.LeaveChannelRequest(channel=entity))
        except Exception as exc:  # noqa: BLE001
            print(f"  ! leave {row['username']}: {compact(str(exc), 100)}",
                  file=sys.stderr)
    return row


async def run_join_sample(args: argparse.Namespace, client,
                          candidates: Iterable[str]) -> List[Dict[str, Any]]:
    """Measures a shortlist for real. Explicitly bounded: joins cost a quota."""
    if args.max_joins <= 0:
        raise SystemExit(
            "--method join-sample вступает в чаты: укажите --max-joins N "
            "(лимит Telegram — 30 вступлений в сутки на аккаунт, "
            "потолок 500 подписок; в BOT_CONFIG.txt это BOT_MAX_JOINS_PER_DAY).")
    rows: List[Dict[str, Any]] = []
    joined = 0
    for raw in candidates:
        if joined >= args.max_joins:
            print(f"  ~ достигнут --max-joins {args.max_joins}, останавливаюсь")
            break
        entity, reason = await resolve_ref(client, raw)
        if entity is None:
            print(f"  - {raw.strip()}: {reason}")
            continue
        row = row_from_entity(entity, "join-sample")
        if row is None:
            print(f"  - {raw.strip()}: not a group chat")
            continue
        row = await join_and_sample(client, entity, row, args)
        if row.get("status") == "new":
            row["status"] = "joined"
        rows.append(row)
        joined += 1
        print(f"  + {row['username']}: {row.get('participants') or '?'} участников, "
              f"{row.get('msg_per_day_sample') or '?'} сообщений/сутки (выборка)")
        await _pause(args)
    return rows


# ── web harvest (best effort) ────────────────────────────────────────────────

TME_RE = re.compile(r"t\.me/([A-Za-z][A-Za-z0-9_]{4,31})")
DDG_URL = "https://html.duckduckgo.com/html/?q="
GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
GITHUB_README_URL = "https://api.github.com/repos/{repo}/readme"
GITHUB_DEFAULT_QUERIES = ("awesome telegram", "awesome telegram chats")


def tme_usernames(text: str, limit: int = 0) -> List[str]:
    """Unique `t.me/<name>` names from free text, in order; bots dropped."""
    found: List[str] = []
    for name in TME_RE.findall(unquote(text or "")):
        lowered = name.lower()
        if lowered.endswith("bot") or lowered in found:
            continue
        found.append(lowered)
    return found[:limit] if limit else found


MENTION_RE = re.compile(r"[@/]([A-Za-z][A-Za-z0-9_]{4,31})\b")


def sibling_usernames(text: str) -> List[str]:
    """Names a chat points at: `t.me/name` links and `@name` mentions.

    Community chats list their siblings in the description ("Чаты: @example_frontend
    @css_ru"), which is how the pool grows without an account: one hop through
    the descriptions of what was already found. Bots and duplicates are dropped.
    """
    found: List[str] = []
    for name in MENTION_RE.findall(unquote(text or "")):
        lowered = name.lower()
        if lowered.endswith("bot") or lowered in found:
            continue
        found.append(lowered)
    return found


def ddg_usernames(html: str) -> List[str]:
    """Unique `t.me/<name>` names from a DuckDuckGo result page, in order."""
    return tme_usernames(html)


# Public preview of a channel: `t.me/s/<name>` is what a browser shows for a
# channel's posts, and it needs no Telegram account. Channels that exist to
# announce groups keep their links there, page after page.
DIRECTORY_URL = "https://t.me/s/"
DIRECTORY_POST_RE = re.compile(r'data-post="[^/"]+/(\d+)"')
# Seeded from the about-texts of the chats already collected (the network of
# «Эмигранты 360°» and the Slavic forum): these are the richest free sources of
# Russian-speaking diaspora chats found so far.
DIRECTORY_DEFAULT_CHANNELS = ("example_360chat", "example_forum_slav")


def parse_directory_page(html: str, channel: str) -> tuple:
    """`(names, invites, oldest_post_id)` from one page of a channel's feed.

    Pure, so the shape of a directory page is testable without the network: the
    channel itself never appears in its own list, bots are dropped by
    `tme_usernames`, and `oldest_post_id` is what paging walks back from
    (`?before=<id>`).
    """
    names = [name for name in tme_usernames(html or "")
             if name != str(channel).lower()]
    invites = len(re.findall(r"t\.me/\+[A-Za-z0-9_-]{4,}", html or ""))
    posts = [int(value) for value in DIRECTORY_POST_RE.findall(html or "")]
    return names, invites, (min(posts) if posts else None)


def run_directory(args: argparse.Namespace) -> List[str]:
    """Harvests chat links from public DIRECTORY channels.

    The strongest free source found so far, and the same trick as a chat's own
    description, one level up: a channel that announces groups is a list of
    links, and its feed is readable without an account. Measured on 2026-11-16,
    ONE page each: 189 unique chat links from `@example_360chat`, 524 from
    `@example_forum_slav` — already grouped by country and city by whoever runs
    the network.

    What comes out are only NAMES: `-m preview` reads their public pages
    afterwards, exactly as it does for `-m github`. An invite link
    (`t.me/+hash`) has no public page, so it is counted and skipped — nothing
    can be said about such a chat without joining it. Bots are dropped by
    `tme_usernames`, and the channels themselves never appear in their own list.
    """
    channels = args.channel or list(DIRECTORY_DEFAULT_CHANNELS)
    names: List[str] = []
    invites = 0
    for channel in channels:
        before = None
        for page in range(1, max(1, args.channel_pages) + 1):
            url = f"{DIRECTORY_URL}{channel}"
            if before:
                url += f"?before={before}"
            with httpx.Client(timeout=args.http_timeout, follow_redirects=True,
                              headers={"User-Agent": USER_AGENT}) as client:
                try:
                    response = client.get(url)
                    response.raise_for_status()
                except httpx.HTTPError as exc:
                    print(f"  ! channel {channel}: {exc}", file=sys.stderr)
                    break
            page_names, page_invites, before = parse_directory_page(
                response.text, channel)
            invites += page_invites
            fresh = [name for name in page_names if name not in names]
            names.extend(fresh)
            print(f"  channel {channel} стр.{page}: +{len(fresh)} ссылок "
                  f"(всего {len(names)})")
            if not fresh or before is None:
                break
            if args.delay:
                time.sleep(args.delay * random.uniform(1.0, 2.0))
    if invites:
        print(f"  channel: приглашений (t.me/+…) пропущено — у них нет "
              f"публичной страницы: {invites}", file=sys.stderr)
    return names[: args.limit] if args.limit else names


def run_web(args: argparse.Namespace) -> List[str]:
    """Harvests candidate usernames from DuckDuckGo; probing happens later.

    Search engines block datacenter IPs routinely (DuckDuckGo answers with its
    anomaly page, Bing serves nonsense), so a failure here is normal: `-m github`
    reads curated link lists instead and is the reliable account-free harvester.
    """
    if not args.query:
        raise SystemExit("--method web: нужен хотя бы один --query")
    names: List[str] = []
    with httpx.Client(timeout=args.http_timeout, headers={"User-Agent": USER_AGENT},
                      follow_redirects=True) as client:
        for query in args.query:
            url = DDG_URL + quote_plus(f"site:t.me {query}")
            try:
                response = client.get(url)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                print(f"  ! web «{query}»: {exc}", file=sys.stderr)
                continue
            found = tme_usernames(response.text)
            print(f"  web «{query}» -> {len(found)} ссылок t.me")
            if not found:
                print("    (движок, похоже, отдал заглушку — попробуйте "
                      "-m github)", file=sys.stderr)
            names.extend(found)
            if args.delay:
                time.sleep(args.delay * random.uniform(1.0, 2.0))
    unique: List[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)
    return unique[: args.limit]


def run_github(args: argparse.Namespace) -> List[str]:
    """Harvests `t.me/<name>` links from GitHub `awesome-*` link lists.

    The public GitHub API needs no token (60 requests an hour) and no Telegram
    account, and it does not block datacenter IPs the way search engines do.
    Repositories come from `--github-query` (defaults to the two well-known
    awesome-telegram lists) plus any explicit `--repo owner/name`.
    """
    queries = args.github_query or list(GITHUB_DEFAULT_QUERIES)
    repos: List[str] = list(args.repo)
    names: List[str] = []
    with httpx.Client(timeout=args.http_timeout, follow_redirects=True,
                      headers={"User-Agent": USER_AGENT,
                               "Accept": "application/vnd.github+json"}) as client:
        for query in queries:
            try:
                response = client.get(GITHUB_SEARCH_URL,
                                      params={"q": query, "per_page": args.github_repos})
                response.raise_for_status()
                items = (response.json().get("items") or [])
            except (httpx.HTTPError, ValueError) as exc:
                print(f"  ! github search «{query}»: {exc}", file=sys.stderr)
                continue
            found = [item.get("full_name") for item in items if item.get("full_name")]
            print(f"  github «{query}» -> {len(found)} репозиториев")
            repos.extend(found)
            if args.delay:
                time.sleep(args.delay)

        seen: List[str] = []
        for repo in repos:
            if repo in seen:
                continue
            seen.append(repo)
            if len(seen) > args.github_repos_total:
                break
            try:
                response = client.get(GITHUB_README_URL.format(repo=repo))
                response.raise_for_status()
                payload = response.json()
                text = base64.b64decode(payload.get("content") or "").decode(
                    "utf-8", "ignore")
            except (httpx.HTTPError, ValueError) as exc:
                print(f"  ! github readme {repo}: {exc}", file=sys.stderr)
                continue
            found = tme_usernames(text)
            print(f"  github {repo} -> {len(found)} ссылок t.me")
            names.extend(found)
            if args.delay:
                time.sleep(args.delay)

    unique: List[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)
    print(f"  github: всего {len(unique)} уникальных ссылок")
    return unique[: args.limit]


# ── CLI ──────────────────────────────────────────────────────────────────────

def read_candidates(path: str) -> List[str]:
    """Reads a refs file: one reference per line, `#` comments, blanks skipped."""
    if not os.path.isfile(path):
        raise SystemExit(f"--input: файл не найден: {path}")
    with open(path, encoding="utf-8") as handle:
        return [line.strip() for line in handle
                if line.strip() and not line.lstrip().startswith("#")]


def pick_session(args: argparse.Namespace) -> str:
    """Dedicated scan account first; sharing a service session needs consent."""
    scan = (os.environ.get("SCAN_TELEGRAM_SESSION") or "").strip()
    if scan:
        print("  сессия: SCAN_TELEGRAM_SESSION (отдельный аккаунт — правильно)")
        return scan
    for name in ("GUEST_TELEGRAM_SESSION", "ADMIN_TELEGRAM_SESSION"):
        value = (os.environ.get(name) or "").strip()
        if not value:
            continue
        if not args.allow_shared_session:
            raise SystemExit(
                f"Нет SCAN_TELEGRAM_SESSION, а {name} занят живым сервисом.\n"
                "Сгенерируйте отдельный аккаунт:\n"
                "  ./venv/bin/python tools/gen_reserve_session.py +79...\n"
                "и впишите строку в /etc/chatsum/chatsum.env как "
                "SCAN_TELEGRAM_SESSION.\n"
                "Осознанное исключение (сервис должен быть остановлен): "
                "--allow-shared-session")
        print(f"  !!! сессия: {name} — общий аккаунт с сервисом, "
              "сервис может отвалиться (AuthKeyDuplicated)")
        return value
    raise SystemExit("Не найдена сессия: задайте SCAN_TELEGRAM_SESSION в "
                     "/etc/chatsum/chatsum.env")


async def connect(args: argparse.Namespace) -> TelegramClient:
    api_id = _to_int(os.environ.get("TELEGRAM_API_ID"))
    api_hash = (os.environ.get("TELEGRAM_API_HASH") or "").strip()
    if not api_id or not api_hash:
        raise SystemExit("TELEGRAM_API_ID / TELEGRAM_API_HASH не заданы "
                         "(файл секретов: /etc/chatsum/chatsum.env)")
    client = TelegramClient(StringSession(pick_session(args)), api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Сессия не авторизована: проверьте, что строка сессии "
                         "взята с того же аккаунта и приложения (api_id).")
    return client


def filter_rows(rows: List[Dict[str, Any]], args: argparse.Namespace) -> List[Dict[str, Any]]:
    """Applies the size window; rows with unknown size survive unless asked out."""
    kept: List[Dict[str, Any]] = []
    for row in rows:
        participants = _to_int(row.get("participants"))
        if participants is None:
            if args.drop_unknown_participants:
                print(f"  - {row.get('username')}: участники неизвестны, пропуск")
                continue
        elif not (args.min_participants <= participants <= args.max_participants):
            print(f"  - {row.get('username')}: {participants} участников вне "
                  f"[{args.min_participants}, {args.max_participants}]")
            continue
        kept.append(row)
    return kept


def run_report(args: argparse.Namespace) -> int:
    """Prints a slice of the collected CSV: audiences, sizes, languages, rules.

    Local only: this never touches the network, so it is safe to run while a
    harvest is still writing the file (the writer replaces the file atomically).
    """
    rows = list(load_rows(args.out).values())
    if not rows:
        raise SystemExit(f"Файл пуст или не найден: {args.out}")
    for row in rows:
        score_row(row)

    def distribution(name: str, key) -> None:
        counts: Dict[str, int] = {}
        for row in rows:
            value = key(row) or "?"
            counts[value] = counts.get(value, 0) + 1
        ordered = sorted(counts.items(), key=lambda item: -item[1])
        print(f"\n{name}:")
        for value, count in ordered[:20]:
            print(f"  {value:<16} {count}")

    print(f"Файл: {args.out}")
    print(f"Всего строк: {len(rows)}")
    distribution("Аудитории (cluster)", lambda r: r.get("cluster"))
    distribution("Язык", lambda r: (r.get("language") or "").upper())
    distribution("Размер", lambda r: {"1": "1–2 тыс.", "2": "2–50 тыс.",
                                      "0": "вне окна"}.get(str(r.get("score_size"))))
    distribution("Онлайн-доля (score_online)",
                 lambda r: {"2": "≥5%", "1": "1–5%", "0": "<1%",
                            "": "нет данных"}.get(str(r.get("score_online"))))
    distribution("Правила (rules_bots)", lambda r: r.get("rules_bots") or "не подтверждено")
    distribution("Статус", lambda r: r.get("status"))

    relevant = [r for r in rows if str(r.get("score_topic")) != "0"]
    print(f"\nБез явного мусора (score_topic ≠ 0): {len(relevant)}")

    if args.export:
        wanted = set(args.cluster or [])
        subset = []
        for row in relevant:
            if wanted and row.get("cluster") not in wanted:
                continue
            participants = _to_int(row.get("participants")) or 0
            if not (args.min_participants <= participants <= args.max_participants):
                continue
            share = _to_float(row.get("online_ratio"))
            if share is None or share < args.min_online:
                continue
            subset.append(row)
        subset.sort(key=lambda r: (
            _to_float(r.get("online_ratio")) or 0,
            _to_int(r.get("score_total")) or 0,
            _to_int(r.get("participants")) or 0), reverse=True)
        written = write_rows(args.export, subset)
        print(f"\nШортлист: {written} строк выгружено в {args.export} "
              f"(онлайн ≥ {args.min_online}%, размер "
              f"{args.min_participants}–{args.max_participants}, аудитории: "
              f"{', '.join(args.cluster) if args.cluster else 'все'})")
        print("Дальше: впишите admin_contact, проверьте правила чата, поставьте "
              "status=queued и передайте файл боту.")

    ranked = sorted(relevant, key=lambda r: (
        _to_int(r.get("score_total")) or 0,
        _to_int(r.get("score_total_max")) or 0,
        _to_int(r.get("participants")) or 0), reverse=True)
    names = args.cluster or [name for name, _ in CLUSTERS]
    for cluster in names:
        subset = [r for r in ranked if r.get("cluster") == cluster]
        print(f"\nТоп-{min(args.top, len(subset))} в аудитории «{cluster}» "
              f"(всего {len(subset)}):")
        for row in subset[: args.top]:
            print(f"  {str(row.get('score_total','')):>2}/"
                  f"{row.get('score_total_max','')} | "
                  f"@{row.get('username',''):<28} | "
                  f"{str(row.get('participants') or '?'):>7} | "
                  f"{str(row.get('online_ratio') or '?'):>5}% | "
                  f"{(row.get('title') or '')[:38]}")
    return 0


def print_summary(rows: List[Dict[str, Any]], top: int) -> None:
    ranked = sorted(
        rows,
        key=lambda r: (
            _to_int(r.get("score_total")) or 0,
            _to_int(r.get("score_total_max")) or 0,
            _to_int(r.get("participants")) or 0,
        ),
        reverse=True)
    print(f"\nВсего строк: {len(rows)}")
    print(f"Топ-{min(top, len(ranked))} по оценке "
          "(score: авто | всего, участники, сообщений/сутки):")
    for row in ranked[:top]:
        print(f"  {str(row.get('score_auto', '')):>2}/{row.get('score_auto_max', '')}"
              f" | {str(row.get('score_total', '')):>2}/{row.get('score_total_max', '')}"
              f" | @{row.get('username', ''):<28}"
              f" | {str(row.get('participants') or '?'):>7} | "
              f"{str(row.get('msg_per_day') or '?'):>5} | {row.get('title', '')[:40]}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ищет публичные чаты Telegram (не каналы) и пишет рабочий CSV.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Подробности, контракт CSV и правила оценки — в docstring файла.")
    parser.add_argument("-m", "--method", action="append", default=[],
                        choices=["combot", "telegid", "directory", "preview", "web",
                                 "github", "tgstat",
                                 "telegram", "probe", "join-sample", "report"],
                        help="способ поиска; можно повторять. «report» читает "
                             "--out и печатает срез по аудиториям (без сети). "
                             "Без аккаунта: combot, telegid, preview, github, "
                             "web, tgstat")
    parser.add_argument("--cluster", action="append", default=[],
                        help="для -m report: какие аудитории показать "
                             "(по умолчанию все)")
    parser.add_argument("--export", default="",
                        help="для -m report: выгрузить шортлист в отдельный CSV")
    parser.add_argument("--min-online", type=float, default=5.0,
                        help="для --export: минимальная доля онлайна, %%")
    parser.add_argument("--channel", action="append", default=[],
                        help="канал-каталог для -m directory (можно повторять; "
                             "по умолчанию example_360chat, example_forum_slav)")
    parser.add_argument("--channel-pages", type=int, default=2,
                        help="сколько страниц ленты канала читать (листается "
                             "через ?before=)")
    parser.add_argument("--combot-lang", action="append", default=[],
                        help="языковой срез списка Combot (ru, uk, uz, kk, en, "
                             "all…); можно повторять, по умолчанию ru")
    parser.add_argument("--combot-pages", type=int, default=0,
                        help="сколько страниц на список (0 = до конца списка)")
    parser.add_argument("--combot-start-page", type=int, default=1,
                        help="с какой страницы начинать")
    parser.add_argument("--telegid-url", action="append", default=[],
                        help="страница TeleGid для чтения (можно повторять); "
                             "по умолчанию — все города и темы из sitemap")
    parser.add_argument("--telegid-max-pages", type=int, default=0,
                        help="сколько страниц TeleGid читать (0 = все)")
    parser.add_argument("--combot-max-pages", type=int, default=400,
                        help="предохранитель: максимум страниц на список")
    parser.add_argument("--out", default=DEFAULT_OUT, help="файл результата (CSV)")
    parser.add_argument("-q", "--query", action="append", default=[],
                        help="ключевое слово; можно повторять")
    parser.add_argument("--github-query", action="append", default=[],
                        help="поисковые запросы к GitHub API для -m github "
                             "(по умолчанию два известных списка awesome telegram)")
    parser.add_argument("--repo", action="append", default=[],
                        help="конкретный репозиторий owner/name для -m github")
    parser.add_argument("--github-repos", type=int, default=8,
                        help="сколько репозиториев брать на один запрос GitHub")
    parser.add_argument("--github-repos-total", type=int, default=20,
                        help="максимум репозиториев за прогон (лимит API — 60/час)")
    parser.add_argument("--category", action="append", default=[],
                        help="категория TGStat; можно повторять")
    parser.add_argument("--input", action="append", default=[],
                        help="файл со ссылками (@name, t.me/name), для probe/join-sample")
    parser.add_argument("--country", default="", help="страна для TGStat (ru, kz, by, ua…)")
    parser.add_argument("--language", default="russian", help="язык контента TGStat")
    parser.add_argument("--min-participants", type=int, default=1000)
    parser.add_argument("--max-participants", type=int, default=200000)
    parser.add_argument("--drop-unknown-participants", action="store_true",
                        help="выбрасывать чаты, у которых размер скрыт")
    parser.add_argument("--limit", type=int, default=100,
                        help="максимум результатов на запрос (TGStat: до 100)")
    parser.add_argument("--search-limit", type=int, default=50,
                        help="contacts.search limit (сервер может урезать)")
    parser.add_argument("--enrich", dest="enrich", action="store_true", default=True,
                        help="дозапрашивать метаданные (по умолчанию да)")
    parser.add_argument("--no-enrich", dest="enrich", action="store_false")
    parser.add_argument("--sample-limit", type=int, default=200,
                        help="сколько последних сообщений читать в join-sample")
    parser.add_argument("--expand", type=int, default=1,
                        help="сколько шагов расширения по описаниям найденных "
                             "чатов делать (0 = выключить)")
    parser.add_argument("--expand-limit", type=int, default=40,
                        help="сколько новых имён проверять на один такой шаг")
    parser.add_argument("--max-joins", type=int, default=0,
                        help="join-sample: сколько вступлений разрешено (0 = запрет)")
    parser.add_argument("--leave", action="store_true",
                        help="join-sample: выйти из чата после замера")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="пауза между сетевыми запросами, секунды")
    parser.add_argument("--http-timeout", type=float, default=20.0,
                        help="таймаут HTTP-запросов (t.me, TGStat), секунды")
    parser.add_argument("--max-http-errors", type=int, default=10,
                        help="столько сетевых ошибок подряд — и остановка")
    parser.add_argument("--max-floodwait", type=int, default=120,
                        help="дольше этого FloodWait — остановка с подсказкой")
    parser.add_argument("--allow-shared-session", action="store_true",
                        help="разрешить аккаунт сервиса (сервис должен быть остановлен)")
    parser.add_argument("--no-merge", action="store_true",
                        help="не подмешивать прежние строки из --out")
    parser.add_argument("--dry-run", action="store_true",
                        help="не писать CSV, только показать результат")
    parser.add_argument("--quiet", action="store_true",
                        help="не печатать строку на каждый чат (для больших прогонов: "
                             "прогресс каждые 25 проверок)")
    parser.add_argument("--top", type=int, default=15, help="сколько строк показать")
    parser.add_argument("--env-file", default="",
                        help="файл секретов (по умолчанию CHATSUM_ENV_FILE "
                             "или /etc/chatsum/chatsum.env)")
    return parser


async def _run(args: argparse.Namespace) -> int:
    if "report" in args.method:
        return run_report(args)

    candidates: List[str] = []
    for path in args.input:
        candidates.extend(read_candidates(path))

    # Default: a hand-made list is read straight off the public pages, a keyword
    # matrix is harvested first. Both need no Telegram account at all.
    methods = list(args.method)
    if not methods:
        if candidates:
            methods = ["preview"]
        elif args.query or args.repo:
            methods = ["github"]
        else:
            methods = ["combot"]

    need_telegram = any(name in ("telegram", "probe", "join-sample")
                        for name in methods)
    need_input = any(name in ("probe", "join-sample", "preview")
                     for name in methods)
    if need_input and not candidates:
        raise SystemExit(f"Методы {', '.join(methods)} требуют --input FILE "
                         "(список ссылок: @name или t.me/name, по одной в строке)")

    rows: List[Dict[str, Any]] = []
    token = (os.environ.get("TGSTAT_API_TOKEN") or "").strip()

    if "preview" in methods:
        rows.extend(run_preview(args, candidates, quiet=args.quiet))

    if "combot" in methods:
        combot_rows = run_combot(args)
        print(f"  combot: собрано {len(combot_rows)} строк метаданных")
        # Combot gives the member count, so the size window can be applied
        # BEFORE the per-chat t.me page: that keeps the expensive part small.
        combot_rows = filter_rows(combot_rows, args)
        if args.enrich and combot_rows:
            with httpx.Client(timeout=args.http_timeout, follow_redirects=True,
                              headers={"User-Agent": USER_AGENT,
                                       "Accept-Language": "en"}) as client:
                fresh_rows = run_preview(args, [row["username"] for row in combot_rows],
                                         found_by="preview", quiet=True, client=client)
            fresh_by_name = {row["username"]: row for row in fresh_rows}
            merged = []
            for row in combot_rows:
                fresh = fresh_by_name.get(row["username"])
                merged.append(merge_row(row, fresh) if fresh else row)
            print(f"  combot: страницы t.me прочитаны для {len(fresh_rows)} "
                  f"из {len(combot_rows)}")
            combot_rows = merged
        rows.extend(combot_rows)
        del combot_rows

    if "telegid" in methods:
        telegid_rows = run_telegid(args)
        print(f"  telegid: собрано {len(telegid_rows)} строк метаданных")
        # The catalogue knows no sizes, so each chat gets one public t.me page —
        # except the names the pool already carries with a number: re-reading
        # them would cost hours and change nothing (a member count that drifts
        # is refreshed by the next run of the bot itself, not here).
        if args.enrich and telegid_rows:
            already = {} if args.no_merge else load_rows(args.out)
            sizes = {row.get("username"): _to_int(row.get("participants"))
                     for row in already.values()}
            todo = [row["username"] for row in telegid_rows
                    if sizes.get(row["username"]) is None]
            print(f"  telegid: публичных страниц t.me к чтению {len(todo)} "
                  f"(уже с размером в пуле: {len(telegid_rows) - len(todo)})")
            fresh_rows = run_preview(args, todo, found_by="telegid",
                                     quiet=True)
            fresh_by_name = {row["username"]: row for row in fresh_rows}
            merged_rows = []
            for row in telegid_rows:
                fresh = fresh_by_name.get(row["username"])
                merged_rows.append(merge_row(row, fresh) if fresh else row)
            telegid_rows = merged_rows
        rows.extend(filter_rows(telegid_rows, args))
        del telegid_rows

    if "tgstat" in methods:
        if not token:
            raise SystemExit("TGSTAT_API_TOKEN не задан (файл секретов)")
        rows.extend(run_tgstat(args, token))

    if "directory" in methods:
        directory_names = run_directory(args)
        rows.extend(run_preview(args, directory_names, found_by="directory"))

    if "web" in methods:
        web_names = run_web(args)
        rows.extend(run_preview(args, web_names, found_by="web"))

    if "github" in methods:
        github_names = run_github(args)
        rows.extend(run_preview(args, github_names, found_by="github"))

    client = None
    try:
        if need_telegram:
            client = await connect(args)
        if "telegram" in methods:
            rows.extend(await run_telegram(args, client))
        if "probe" in methods:
            rows.extend(await probe_refs(client, candidates, args, "probe"))
        if "join-sample" in methods:
            rows.extend(await run_join_sample(args, client, candidates))
    finally:
        if client is not None:
            await client.disconnect()

    rows = filter_rows(rows, args)

    if args.expand:
        seen = {row.get("username") for row in rows}
        seen.discard("")
        for hop in range(args.expand):
            fresh = expand_once(args, rows, seen)
            print(f"  расширение {hop + 1}/{args.expand}: +{len(fresh)} чатов")
            if not fresh:
                break
            rows.extend(filter_rows(fresh, args))

    existing = {} if args.no_merge else load_rows(args.out)
    merged: Dict[str, Dict[str, Any]] = dict(existing)
    for row in rows:
        key = _identity(row)
        merged[key] = merge_row(existing.get(key), row)
    # Re-score everything: a re-run refreshes the numbers and a hand-edited
    # `rules_bots` on an old row changes its score too.
    final = [score_row(row) for row in merged.values()]

    print_summary(final, args.top)
    if args.dry_run:
        print("\n--dry-run: CSV не записан")
        return 0
    written = write_rows(args.out, final)
    fresh = len(final) - len(existing)
    print(f"\nЗаписано {written} строк в {args.out} "
          f"(новых: {fresh}, обновлено: {max(written - fresh, 0)})")
    print("Дальше: отфильтруйте по score_total, впишите admin_contact и status, "
          "затем передайте файл боту для подключения чатов и расписаний.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    env_file = args.env_file or os.environ.get("CHATSUM_ENV_FILE") or DEFAULT_ENV_FILE
    load_dotenv(env_file, override=False)
    if os.path.isfile(env_file):
        print(f"Конфигурация: {env_file}")
    else:
        print(f"! Файл секретов не найден: {env_file} (работают только "
              "переменные окружения)")
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("\nПрервано пользователем", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
