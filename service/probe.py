"""Is this chat a conversation, or a listing board? (docs/chat_select.md)

A digest is useful where many threads interleave and things get lost. A LISTING
loses its meaning when compressed: its contacts, price and terms ARE the
message. Titles do not answer the question — «STAFF HUNTER | Бариста СПБ» says
nothing about the chat being a job board, and a car club mentions spare parts in
its description without being a shop. So the question is decided from a SAMPLE of
the chat's own messages.

The metrics are plain arithmetic, so most samples are judged without a model.
Only the ambiguous middle is worth a request, and that request asks for a short
reasoning as well as a verdict — the reasoning is what a human reads in the
report when a chat is turned down.

Everything here is pure: message stubs in, numbers and a verdict out. Reading
the sample and calling the model live in `service/outreach.py`. The numbers go
into the report, so the thresholds below get tuned on the chats the campaign
actually meets instead of being guessed twice.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, List, Optional, Tuple

VERDICT_CONVERSATION = "conversation"
VERDICT_BOARD = "board"
VERDICT_FOREIGN = "foreign"
# A forum: its messages belong to topics, and one digest for all of them mixes
# unrelated threads while a post with no topic goes to «General» — where nobody
# looks. Not a defect of the chat, a shape our single-digest pipeline cannot
# serve yet (see docs/chat_select.md).
VERDICT_TOPICS = "topics"
VERDICT_UNCLEAR = "unclear"

# ── язык выборки ───────────────────────────────────────────────────────────
# The digest is written in the chat's own language (`PROMPT.txt`), so a chat is
# served whatever its people write — with ONE exception the owner named on
# 21.11.2026: Ukrainian chats are out. Until then the rule was «only Russian and
# English»; every other language used to be refused as FOREIGN. Now FOREIGN
# means «Ukrainian», and only it.
#
# The WORDS carry the verdict. Counting only the letters і/ї/є/ґ against
# ы/э/ъ/ё looks precise but misses the case it exists for: Ukrainian typed on a
# Russian keyboard layout has NONE of those letters («спильнота», «питання»),
# so the sample carries no evidence at all and the chat passes as Russian —
# measured on the live probe, 17.11. Form words fix exactly that: «що»,
# «якщо», «це», «треба», «дякую» have no Russian form and are among the most
# frequent words of any text, so a short sample decides.
#
# The letters stay as the second signal: they need no word list and catch a
# sample made mostly of names and links. The Ukrainian «і» is the Cyrillic
# letter U+0456, a different character from the Latin «i», so English words are
# counted in neither alphabet.
UK_LETTERS = frozenset("іїєґІЇЄҐ")
RU_LETTERS = frozenset("ыэъёЫЭЪЁ")
FOREIGN_RATIO = 0.85
MIN_LETTERS = 40
# The share of serving words above which the sample is Ukrainian. Half and half
# stays (the owner's decision of 17.11): only a clear Ukrainian majority is
# somebody else's audience, because a mixed diaspora chat is still read in
# Russian.
LANG_SHARE = 0.6
MIN_LANG_WORDS = 3

# Words whose FORM differs between the two languages: the serving words and the
# most frequent adverbs and pronouns. A shared word that looks the same in both
# («люди», «думаю», «нет» в украинском тексте) proves nothing and must be in
# NEITHER list — it would be counted for the first one checked.
UA_WORDS = frozenset("""
що щось щоб як якщо яка яке які який яким яких якось
цей ця це ці цього цьому цим цих цьому
дуже треба можна потрібно вже але також тому
дякую вітаю привіт немає нема є було буде бути
від під або чи хто де коли ніж теж лише тільки
зараз сьогодні скільки чому мабуть знову завжди ніколи
куди звідки саме взагалі насправді звісно можливо
багато трохи цікаво друзі
і й та
""".split())
RU_WORDS = frozenset("""
что чтобы как какая какое какие какой каким каких
этот эта это эти этого этому этим этих
очень надо нужно уже но также поэтому
спасибо привет здравствуйте пожалуйста нет есть был была было были будет быть
от или ли кто где когда чем тоже только
сейчас сегодня сколько почему наверное опять всегда никогда
куда откуда именно вообще конечно возможно
много немного интересно друзья
и а но
""".split())
# Word BEGINNINGS, for the forms a list cannot hold: «спільнота», «спільноти»,
# «спільноті» are one stem. Each stem is checked to have no Russian twin —
# «новин-» was dropped because Russian «новинка» starts the same way.
UA_STEMS = ("спільнот", "спілкуван", "спілкуй", "спілкує", "допомож", "допомог",
            "оголошен", "зустріч", "порад", "питан", "відповід", "дяку", "віта",
            "працю", "робот", "місц", "цікав", "можливост", "потріб", "треба",
            "корист", "стосовн", "належ")
RU_STEMS = ("сообществ", "общени", "общат", "помощ", "объявлен", "встреч",
            "совет", "вопрос", "ответ", "благодар", "приветств", "работ",
            "место", "новост", "интерес", "возможност", "нужно", "использ",
            "касающ", "принадлеж")
_WORD_RE = re.compile(r"[а-яёіїєґА-ЯЁІЇЄҐ]+(?:['’][а-яёіїєґА-ЯЁІЇЄҐ]+)*")


def by_words(texts: Iterable[str]) -> Tuple[int, int]:
    """`(ukrainian, russian)` serving words over the sample."""
    uk = ru = 0
    for text in texts:
        for raw in _WORD_RE.findall(text or ""):
            word = raw.lower()
            if word in UA_WORDS:
                uk += 1
            elif word in RU_WORDS:
                ru += 1
            elif word.startswith(UA_STEMS):
                uk += 1
            elif word.startswith(RU_STEMS):
                ru += 1
    return uk, ru


def by_letters(texts: Iterable[str]) -> Tuple[int, int]:
    """`(ukrainian, russian)` letters that exist in one alphabet only."""
    uk = ru = 0
    for text in texts:
        for char in text or "":
            if char in UK_LETTERS:
                uk += 1
            elif char in RU_LETTERS:
                ru += 1
    return uk, ru

# A board: a listing per author, nobody answers anybody, prices and contacts
# everywhere. A conversation: the same people come back, and people reply.
# The gaps between these two sets are deliberate — what the arithmetic cannot
# settle is put to the model, and since 29.11.2026 EVERY chat goes there.
BOARD_AUTHOR_RATIO = 0.75
BOARD_REPLY_SHARE = 0.05
BOARD_CONTACT_SHARE = 0.20
# A marketplace where people STILL chat a little: nobody answers, and a third
# of the sample is offers with prices or contacts. The author-ratio rule above
# misses it — an автобазар has 47 % distinct authors, below 0.75, and passed as
# a conversation (22.11.2026: 7 of 14 joined chats were such boards — autobazar,
# «Gorbushka price», «БИЗНЕС ОНЛАЙН», a beauty-services chat, a job-ads chat).
# Replies are the discriminator: a discussion answers, a listing does not.
BOARD_QUIET_CONTACT_SHARE = 0.30
# The «услуги» feed: nobody answers, and a fifth of the sample carries a price
# or a contact. Measured on the live campaign 29.11.2026 — 13 of 134 accepted
# chats had 2 % replies or fewer and looked exactly like this: four freight
# boards, flat rentals, a wholesale market, fitness offers, a tours chat, all
# of them already published to. The rule above needs 30 % contacts, and the
# author gate needs 75 % distinct authors; these feeds have FEW authors (the
# sellers write) and 1-25 % contacts, so they passed as conversations.
BOARD_SILENT_REPLY_SHARE = 0.02
BOARD_SILENT_CONTACT_SHARE = 0.15
TALK_AUTHOR_RATIO = 0.50
TALK_REPLY_SHARE = 0.15
# Below this many messages there is nothing to judge: a quiet chat says nothing
# about what kind of chat it is.
MIN_SAMPLE = 40
# A single author flooding the sample is a monologue, not a discussion.
MAX_RUN_SHARE = 0.50

# Price and contact markers. Cyrillic and Latin both, because the pool is.
CONTACT_RE = re.compile(
    r"(цена|ціна|price|торг\b|в лс|в личку|пиши в|пишите в|заказ|звони|"
    r"телефон|\+\d[\d ()-]{8,}|@[A-Za-z][A-Za-z0-9_]{4,})",
    re.IGNORECASE)

# ── the verdict ask: the class the arithmetic cannot settle ────────────────
# It is made for EVERY chat the arithmetic has not already refused (owner's
# rule, 29.11.2026): the arithmetic lets a services feed with few authors and
# no replies through as a conversation, and that is exactly the chat the
# campaign must not publish to. One short request per joined chat is cheap next
# to a digest: ~6k tokens against ~60k, and it runs ONCE per chat.
#
# The answer is JSON with two ANCHORS, so the verdict is checkable instead of a
# mood: the recurring themes the model can name, and how many messages answer
# another person. A model that liked the chat but can name neither two threads
# nor a single answer has said «board» in its own words — `judged()` reads it
# that way.
#
# The language is NOT asked here (owner's rule, 29.11.2026): it is decided in
# code by the word list and the letters, and the one refusal left (Ukrainian)
# must not depend on a model answer. A chat that slips through is served.
MODEL_SAMPLE = 100
JUDGE_SAMPLE_CHARS = 14000
JUDGE_PROMPT = (
    "Ты отбираешь чаты, где ежедневная сводка обсуждений полезна. Сводка "
    "сжимает разговор: если содержание сообщения — само предложение (цена, "
    "контакт, условия), сжимать нечего, и сводка только мешает.\n"
    "Доска: объявления, прайсы, «куплю/продам», вакансии, аренда, грузы, "
    "услуги, ссылки и пересылки. Каждое сообщение уникально, отвечать на него "
    "некому — даже если пишут немногие и по одному сообщению.\n"
    "Разговор: несколько людей обсуждают общие темы и отвечают друг другу, в "
    "выборке не меньше двух тем, которые возвращаются, есть вопросы и ответы.\n\n"
    "Ответь ТОЛЬКО JSON, без пояснений и без markdown:\n"
    '{"verdict":"CONVERSATION","threads":[{"topic":"о чём",'
    '"examples":["2-4 слова из сообщения"]}],"answers":0,'
    '"ads_share":0.0,"reason":"одна фраза"}\n'
    "verdict — ровно CONVERSATION или BOARD; threads — темы, которые "
    "возвращаются в выборке, с короткими примерами дословно; answers — сколько "
    "сообщений выборки отвечают другому человеку; ads_share — доля объявлений "
    "и рекламы от 0 до 1; reason — одна фраза.\n"
    "Если не можешь назвать двух повторяющихся тем и хотя бы одного ответа — "
    "verdict BOARD."
)


# ── the fit score: how well a daily digest suits this chat ─────────────────
# The verdict above answers «разговор или доска» — enough to stop a post, too
# coarse to choose WHOM to write to. This ask returns a number, so a hundred
# chats can be ranked, and two anchors that make the number checkable: the share
# of ads in the sample, and the risks that no score can offset («боты
# запрещены» in the pinned rules, adult content, a political flame war).
SCORE_PROMPT = (
    "Ты оцениваешь, будет ли ежедневная сводка тем полезна и уместна в этом "
    "чате Telegram. Дано: название, описание, выборка последних сообщений.\n"
    "Суди только по выборке, не додумывай. Если сообщений меньше 50 — поставь "
    "score: null.\n"
    "Шкала 0-10:\n"
    "9-10 — живой разговор: несколько параллельных обсуждений, вопросы и "
    "ответы, темы меняются в течение дня;\n"
    "5-8 — есть разговор, но он разбавлен объявлениями, пересылками или "
    "односторонними анонсами;\n"
    "1-4 — слабо: в основном объявления, прайсы, «куплю/продам», вакансии, "
    "ссылки;\n"
    "0 — доска: содержанием сообщения является само предложение (цена, "
    "контакты, условия), сжимать нечего.\n\n"
    "Дополнительно:\n"
    "- ads_share: доля сообщений, которые являются предложениями, рекламой или "
    "повторяющимися пересылками, от 0 до 1;\n"
    "- risks: короткие пометки, из-за которых постить бота не стоит (например, "
    "«в правилах запрещены боты», «политические конфликты», «18+»); пустой "
    "список, если такого нет;\n"
    "- reason: одно предложение с конкретной причиной, по тому, что видно в "
    "выборке.\n\n"
    "Язык сообщений назови в поле lang: RU, EN, UA или OTHER.\n"
    "Ответь только JSON, без пояснений:\n"
    '{"lang":"RU","score":0,"ads_share":0.0,"risks":[],"reason":""}'
)


def build_score_prompt(title: str, about: str, rows) -> str:
    """The scoring ask: title, description and the same message sample."""
    head = f"Название: {title or '-'}\nОписание: {about or '-'}\n"
    return f"{head}\n{SCORE_PROMPT}\n\n--- выборка ---\n" + "\n".join(
        f"{_author(row)}: {_body(row)}" for row in (rows or []))


def parse_score(answer: Optional[str]) -> Optional[dict]:
    """`{lang, score, ads_share, risks, reason}` out of a JSON answer.

    None means «the model did not answer in the shape we asked for» — never a
    zero: a broken answer must not look like a bad chat. The score is clamped to
    0-10, and a null score (the model saw too little) stays None, which is also
    what an unparsable score becomes.
    """
    text = str(answer or "").strip()
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        raw = json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    score = raw.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        score = None
    else:
        score = max(0, min(10, int(round(float(score)))))
    share = raw.get("ads_share")
    if isinstance(share, bool) or not isinstance(share, (int, float)):
        share = None
    else:
        share = max(0.0, min(1.0, float(share)))
    risks = raw.get("risks")
    if isinstance(risks, str):
        risks = [risks]
    risks = [str(item).strip() for item in (risks or []) if str(item).strip()][:5]
    lang = str(raw.get("lang") or "").strip().upper()
    if lang not in ("RU", "EN", "UA", "OTHER"):
        lang = ""
    return {"lang": lang, "score": score, "ads_share": share,
            "risks": risks, "reason": str(raw.get("reason") or "").strip()[:300]}


def score_verdict(score: Optional[int], ads_share: Optional[float]) -> str:
    """The verdict the score implies, with one sanity rule.

    A high score next to a high ad share is a contradiction: a chat where ads
    are most of the traffic is a board, whatever the model wrote in the score.
    The rule is in code, not in the prompt, because a prompt can be argued with
    and a check cannot.
    """
    if score is None:
        return VERDICT_UNCLEAR
    if ads_share is not None and ads_share >= 0.6 and score >= 7:
        return VERDICT_BOARD
    if score >= 6:
        return VERDICT_CONVERSATION
    if score <= 2:
        return VERDICT_BOARD
    return VERDICT_UNCLEAR


def _field(message: Any, name: str, default: Any = None) -> Any:
    """A message field, from a dict (tests) or an object (Telethon)."""
    if isinstance(message, dict):
        return message.get(name, default)
    return getattr(message, name, default)


def _body(message: Any) -> str:
    text = _field(message, "text") or _field(message, "message") or ""
    return str(text)


def _author(message: Any) -> Any:
    value = _field(message, "sender_id")
    if value is None:
        value = _field(message, "from_id")
    return value


def _reply_target(message: Any) -> Any:
    """The message id this one answers, or None.

    Inside a forum topic every message carries a reply header that points at
    the topic's root (`forum_topic=True`, `reply_to_msg_id` = topic id). That
    is a reference to the thread, not an answer: counting it would make every
    message of a topic a reply and hand the board/conversation verdict a share
    near 100%. A real answer inside a topic has `reply_to_top_id` (the topic)
    next to `reply_to_msg_id` (the answered message).

    The HEADER is read first on purpose: a Telethon `Message` also exposes
    `reply_to_msg_id` as a convenience property (it simply returns the header's
    value), and taking that shortcut is exactly how the topic root used to be
    counted as a reply — the live probes showed «ответов 100%» on every forum.
    """
    header = _field(message, "reply_to")
    if header is not None and not isinstance(header, int):
        replied = getattr(header, "reply_to_msg_id", None)
        if not replied:
            return None
        if getattr(header, "forum_topic", False):
            top = getattr(header, "reply_to_top_id", None)
            if top is None or top == replied:
                return None
        return replied
    value = _field(message, "reply_to_msg_id")
    if value is None:
        value = header  # a dict stub: reply_to is the id itself
    return value


def _is_reply(message: Any) -> bool:
    return _reply_target(message) is not None


def _is_service(message: Any) -> bool:
    """A join/leave/pin notice carries no text and no author worth counting."""
    return not _body(message).strip()


def metrics(messages: Iterable[Any]) -> dict:
    """The arithmetic a verdict is built from (see the thresholds above)."""
    rows = [row for row in messages if not _is_service(row)]
    count = len(rows)
    if not count:
        return {"messages": 0, "authors": 0, "author_ratio": 0.0,
                "reply_share": 0.0, "contact_share": 0.0,
                "median_length": 0, "longest_run_share": 0.0,
                "uk_letters": 0, "ru_letters": 0, "uk_ratio": None,
                "uk_words": 0, "ru_words": 0, "lang_share": None,
                "lang_evidence": 0}

    authors = [_author(row) for row in rows]
    texts = [_body(row) for row in rows]
    lengths = sorted(len(text) for text in texts)
    replies = sum(1 for row in rows if _is_reply(row))
    contacts = sum(1 for text in texts if CONTACT_RE.search(text))

    runs = []
    current = 1
    for left, right in zip(authors, authors[1:]):
        if left == right:
            current += 1
        else:
            runs.append(current)
            current = 1
    runs.append(current)

    uk_letters, ru_letters = by_letters(texts)
    letter_evidence = uk_letters + ru_letters
    uk_words, ru_words = by_words(texts)
    word_evidence = uk_words + ru_words

    return {
        "uk_letters": uk_letters,
        "ru_letters": ru_letters,
        # None means "not enough letters to say": a quiet sample, or one spoken
        # in a language that has neither letter set (English, Turkish).
        "uk_ratio": (uk_letters / letter_evidence) if letter_evidence >= MIN_LETTERS
        else None,
        "uk_words": uk_words,
        "ru_words": ru_words,
        # The share of serving words above which the sample is Ukrainian, and
        # None when there are too few of them to say anything.
        "lang_share": (uk_words / word_evidence) if word_evidence >= MIN_LANG_WORDS
        else None,
        "lang_evidence": word_evidence,
        "messages": count,
        "authors": len({author for author in authors if author is not None}),
        "author_ratio": (len({author for author in authors if author is not None})
                         / count),
        "reply_share": replies / count,
        "contact_share": contacts / count,
        "median_length": lengths[count // 2],
        "longest_run_share": max(runs) / count,
    }


def language(values: dict) -> Optional[str]:
    """`'uk'` / `'ru'` / None — what the SAMPLE says about the chat's language.

    `None` is «not enough evidence», never «Russian»: a chat is judged by what
    its people write, and silence is not a verdict. Both signals are read, and
    Ukrainian wins a conflict — the cost of missing a Ukrainian chat (its slots
    and its posts) is higher than the cost of one more look at a Russian one.
    """
    share = values.get("lang_share")
    letters = values.get("uk_ratio")
    if ((share is not None and share > LANG_SHARE)
            or (letters is not None and letters >= FOREIGN_RATIO)):
        return "uk"
    if ((share is not None and share < 1 - LANG_SHARE)
            or (letters is not None and letters <= 1 - FOREIGN_RATIO)):
        return "ru"
    return None


def verdict(values: dict) -> str:
    """`conversation` / `board` / `foreign` / `unclear`, from the metrics alone.

    Being unsure is a verdict of its own: the caller asks a model, and a chat
    is never rejected on arithmetic alone.
    """
    if values.get("messages", 0) < MIN_SAMPLE:
        return VERDICT_UNCLEAR
    if language(values) == "uk":
        # Ukrainian chats are the one language the campaign does not serve
        # (owner's rule, 21.11.2026). The digest would come out in Ukrainian —
        # the chat's own language — and the audience, the pitch and the answers
        # are not.
        return VERDICT_FOREIGN
    author_ratio = values.get("author_ratio", 0.0)
    reply_share = values.get("reply_share", 0.0)
    contact_share = values.get("contact_share", 0.0)
    run_share = values.get("longest_run_share", 0.0)

    if (author_ratio >= BOARD_AUTHOR_RATIO
            and reply_share <= BOARD_REPLY_SHARE
            and contact_share >= BOARD_CONTACT_SHARE):
        return VERDICT_BOARD
    # The same verdict without the author gate: a feed of offers where nobody
    # answers. Checked BEFORE the conversation rule below, because that rule
    # calls half of such chats a conversation on the author ratio alone.
    if (reply_share <= BOARD_REPLY_SHARE
            and contact_share >= BOARD_QUIET_CONTACT_SHARE):
        return VERDICT_BOARD
    # The services feed: no replies at all and a fifth of the sample priced or
    # «пишите в личку». It is the same mistake one step lower — and it must
    # also come before the conversation rule, which reads few authors as
    # «monologue» and lets the feed through (measured 29.11.2026).
    if (reply_share <= BOARD_SILENT_REPLY_SHARE
            and contact_share >= BOARD_SILENT_CONTACT_SHARE):
        return VERDICT_BOARD
    if (author_ratio <= TALK_AUTHOR_RATIO or reply_share >= TALK_REPLY_SHARE):
        return VERDICT_CONVERSATION
    if run_share >= MAX_RUN_SHARE:
        # One voice filling the sample: a channel-like monologue, not a board.
        return VERDICT_CONVERSATION
    return VERDICT_UNCLEAR


def describe(values: dict) -> str:
    """The numbers, short enough for a report cell."""
    if not values.get("messages"):
        return "сообщений в выборке нет"
    # The language share is not shown: the verdict «чужой язык» already says
    # everything it can change, and a percent next to every chat was noise
    # (owner's request, 30.11.2026). The metric itself still decides the
    # verdict — only the wording dropped it.
    return (f"сообщений {values['messages']}, авторов {values['authors']} "
            f"({values['author_ratio']:.0%}), ответов {values['reply_share']:.0%}, "
            f"с ценами/контактами {values['contact_share']:.0%}, "
            f"медиана длины {values['median_length']}")


def build_judge_prompt(title: str, about: str, messages: Iterable[Any],
                       limit: int = MODEL_SAMPLE,
                       chars: int = JUDGE_SAMPLE_CHARS) -> str:
    """The verdict ask: title, description and the newest messages of the sample.

    The sample is the SAME read the metrics are computed from (the caller reads
    it once), so the ask costs no extra Telegram request. It is capped by COUNT
    and by CHARACTERS: a chat of long posts would otherwise send more text to
    the model than a digest does.

    The author is prefixed to every line on purpose — «несколько людей
    отвечают друг другу» is the half of the question the text alone cannot
    show, and the reader is asked to judge the people, not the wording.
    """
    lines: List[str] = []
    used = 0
    for row in list(messages or [])[:int(limit)]:
        text = " ".join(_body(row).split())
        if not text:
            continue
        if len(text) > 200:
            text = text[:199] + "…"
        author = _author(row)
        text = f"{author}: {text}" if author is not None else text
        if used + len(text) > chars:
            break
        used += len(text) + 1
        lines.append(text)
    head = f"Название: {title or '-'}\nОписание: {about or '-'}\n"
    return f"{head}\n{JUDGE_PROMPT}\n\n--- выборка ---\n" + "\n".join(lines)


def parse_judgement(answer: Optional[str]) -> Optional[dict]:
    """`{verdict, threads, answers, ads_share, reason}` out of a JSON answer.

    None means «the model did not answer in the shape we asked for» — never a
    verdict: a cut-off or chatty answer must leave the chat to the arithmetic,
    because refusing a good chat over our own broken request is worse than one
    wasted run. Missing numbers stay None and never fire a rule of their own.
    """
    text = str(answer or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        raw = json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    head = str(raw.get("verdict") or "").strip().upper()
    if head not in ("CONVERSATION", "BOARD"):
        return None
    topics: List[str] = []
    for item in (raw.get("threads") if isinstance(raw.get("threads"), list)
                 else []):
        topic = item.get("topic") if isinstance(item, dict) else item
        topic = str(topic or "").strip()
        if topic:
            topics.append(topic[:80])
    answers = raw.get("answers")
    if isinstance(answers, bool) or not isinstance(answers, (int, float)):
        answers = None
    else:
        answers = max(0, int(answers))
    share = raw.get("ads_share")
    if isinstance(share, bool) or not isinstance(share, (int, float)):
        share = None
    else:
        share = max(0.0, min(1.0, float(share)))
    return {"verdict": VERDICT_BOARD if head == "BOARD" else VERDICT_CONVERSATION,
            "threads": topics, "answers": answers, "ads_share": share,
            "reason": str(raw.get("reason") or "").strip()[:300]}


def judged(parsed: Optional[dict]) -> Optional[str]:
    """The verdict the answer implies, with the checks that live in CODE.

    Three anchors, any of them a board: the verdict word itself; an ad share of
    0.6 or more next to a positive verdict (the same contradiction rule the fit
    score uses); and an answer that cannot name two recurring themes or a
    single message that answers another person. Without them «вроде живой чат»
    would pass a services feed — the exact class the mandatory ask exists for.
    A prompt can be argued with, a check cannot.
    """
    if not parsed:
        return None
    if (parsed["verdict"] == VERDICT_BOARD
            or (parsed["ads_share"] is not None and parsed["ads_share"] >= 0.6)
            or len(parsed["threads"]) < 2
            or parsed["answers"] == 0):
        return VERDICT_BOARD
    return VERDICT_CONVERSATION


def judge_note(parsed: dict) -> str:
    """The reason plus the numbers behind it, for the report cell."""
    answers = ("ответов ?" if parsed["answers"] is None
               else f"ответов {parsed['answers']}")
    bits = [parsed["reason"] or "-", f"тем {len(parsed['threads'])}", answers]
    if parsed["ads_share"] is not None:
        bits.append(f"реклама {parsed['ads_share']:.0%}")
    return "модель: " + ", ".join(bits)


def judge(messages: Iterable[Any]) -> Tuple[str, str, dict]:
    """`(verdict, note, metrics)` from the sample alone (no model)."""
    rows = list(messages)
    values = metrics(rows)
    result = verdict(values)
    return result, describe(values), values
