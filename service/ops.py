"""The ops channel: service messages for the owner, split by forum topics.

Why this exists: alerts (`service/alerts.py`) are for things that are broken
and must be loud, and they go to their own chat (`BOT_ALERT_CHAT_ID`). The rest
— notices that only need to be read later — used to land in the owner's DM,
mixed with the working UI. One group with a topic per KIND of work keeps them
tidy: «Проверка чатов» (a captcha to pass, a chat to reconnect), «Сбои
запусков», «Письма», «Рассылка».

What must NOT move here: anything carrying inline buttons that edit the
message they sit on, or a reply keyboard. Those screens (`ui._show_screen`)
are part of the DM navigation and would break in a group.

The catalogue below is the single source of truth for both sides:
`tools/create_ops_topics.py` creates the topics from it, and the runtime
resolves a message class to a topic id by the same slug. Ids live in the
`settings` table under `ops.topic.<slug>` (Bot API has no way to list topics,
so the id has to be remembered once it exists).

Titles are Russian on purpose and are not in `service/i18n.py`: a topic name
is created once and stays as it was, while the UI language of the owner may
change. The ops group belongs to the operator, not to a guest.
"""

from __future__ import annotations

import os
from typing import Optional

from service.log import ev

# slug, topic title, icon colour. Colours are the six allowed by Bot API
# (`createForumTopic.icon_color`): 7322096 blue, 16766590 yellow, 13338331
# purple, 9367192 green, 16749490 pink, 16478047 red.
OPS_TOPICS = (
    # Everything that waits for the owner's hand AROUND THE CAMPAIGN: a captcha
    # to pass, a join request the chat never approved (owner's rule,
    # 24.11.2026 — those timeouts used to land in «Гости», which is about
    # people, not about the campaign's routine).
    ("verify", "Проверка чатов", 9367192),
    ("failures", "Сбои запусков", 16478047),
    ("letters", "Письма", 7322096),
    # Connecting a GUEST's chat: the add failed, the invite died. Not an alert
    # (nothing is broken), not a letter (nobody asked) — the owner acts on it
    # by hand, sometimes by writing to the person who added the chat
    # (19.11.2026). Kept apart from the campaign list on purpose: a routine
    # checklist and a one-off incident read differently (owner's rule,
    # 24.11.2026).
    ("guests", "Гости", 16766590),
    # What the bot told a guest and what he wrote back. Kept apart from «Гости»
    # on purpose: that topic is a work list (one row per chat), this one is a
    # feed, and mixing the two would bury both (owner's rule, 28.11.2026).
    ("dialog", "Переписка с гостями", 13338331),
    # Everything the CAMPAIGN says: the progress lines of a background summary
    # and the digest it produced. It used to land in the owner's DM and clutter
    # it with runs he did not start (owner's rule, 22.11.2026).
    ("campaign", "Рассылка", 13338331),
)

# `settings` key of a topic id: one row per class, the value is the id of the
# topic's first message (`message_thread_id` for `sendMessage`).
TOPIC_KEY_PREFIX = "ops.topic."

def topic_key(slug: str) -> str:
    """The `settings` key that stores the id of the topic for `slug`."""
    return TOPIC_KEY_PREFIX + slug


def topic_title(slug: str) -> str:
    """The title the topic for `slug` was created with ('' when unknown)."""
    for known, title, _ in OPS_TOPICS:
        if known == slug:
            return title
    return ""


def known_slugs() -> tuple:
    """All message classes the ops channel knows, in reading order."""
    return tuple(slug for slug, _, _ in OPS_TOPICS)


def account_text(cfg, accounts, body: str) -> str:
    """`body` with the account it belongs to as its first line.

    The «Письма» topic mixes messages of several reader accounts — a letter
    sent from one, an answer read on another, a reply under a digest published
    by a third — and a line without a name made the owner guess (his rule,
    02.12.2026). The name is the live `@username` learned at startup
    (`cfg.reader_names`), stripped of the leading «@»: the header is a label,
    not a link. A key without a name stays itself, as in `engine.reader_label`
    — but that lives in the analysis core, and this page must work without it.
    `accounts` is one key or a list (the morning digest covers the whole
    ledger).
    """
    keys = [accounts] if isinstance(accounts, str) else list(accounts or ())
    names = getattr(cfg, "reader_names", None) or {}
    parts = []
    for key in keys or ("?",):
        name = str(names.get(key or "") or key or "?").strip().lstrip("@")
        parts.append(name or "?")
    return f"{', '.join(parts)}:\n{body}"


def configured_chat() -> str:
    """The ops group id from `BOT_CONFIG.txt` ('' when the group is off).

    The tracked config wins over the environment, exactly as it does for the
    service (`Config.from_env`), so a tool and a running bot never disagree
    about the group. Tools use this instead of their own defaults: the id is
    written down in one place.
    """
    import os

    from service.config import load_settings, parse_alert_chat_id

    raw = load_settings().get("BOT_OPS_CHAT_ID")
    if raw is None:
        raw = os.environ.get("BOT_OPS_CHAT_ID")
    return parse_alert_chat_id(raw, key="BOT_OPS_CHAT_ID")


# ── runtime ───────────────────────────────────────────────────────

class OpsChannel:
    """Delivers one message class into its topic of the ops group.

    The topic id is read from `settings` once and cached. Bot API cannot list
    forum topics, so a forgotten id is recreated only when Telegram says the
    thread is gone (the owner deleted the topic by hand) — the message is then
    retried once in the new topic instead of being lost.

    A single instance is built by the entry point (`bot_service.py`) and handed
    to every subsystem that writes into the group: the campaign, the letters,
    the guest feed, the alerts. The channel keeps no module-level global — a
    caller holds the one object it depends on.
    """

    def __init__(self, bot, cfg, db):
        self._bot = bot
        self._cfg = cfg
        self._db = db
        self._topics: dict = {}

    @property
    def chat_id(self) -> str:
        # `cfg` is None only for the suite's "no group" placeholder; a real
        # channel is always built with a `Config`.
        return str(getattr(self._cfg, "ops_chat_id", "") or "").strip()

    def enabled(self) -> bool:
        return bool(self.chat_id)

    async def _create(self, slug: str) -> int:
        colour = next((c for known, _, c in OPS_TOPICS if known == slug), None)
        created = await self._bot.create_forum_topic(
            self.chat_id, name=topic_title(slug) or slug, icon_color=colour)
        thread = created.message_thread_id
        await self._db.set_setting(topic_key(slug), str(thread))
        ev(f"ops topic created slug={slug} thread={thread}")
        return thread

    async def _topic(self, slug: str) -> int:
        cached = self._topics.get(slug)
        if cached:
            return cached
        stored = await self._db.get_setting(topic_key(slug))
        try:
            thread = int(stored) if stored not in (None, "") else 0
        except (TypeError, ValueError):
            thread = 0
        if not thread:
            thread = await self._create(slug)
        self._topics[slug] = thread
        return thread

    @staticmethod
    def _thread_gone(exc: Exception) -> bool:
        """Telegram's wording for a topic that no longer exists."""
        return "thread not found" in str(exc).lower()

    async def _with_topic(self, slug: str, send) -> bool:
        for attempt in (1, 2):
            try:
                thread = await self._topic(slug)
                await send(thread)
                return True
            except Exception as exc:
                if attempt == 1 and self._thread_gone(exc):
                    # The topic was deleted in Telegram: forget the id, open a
                    # new topic and retry once. A manual cleanup must not turn
                    # into a silent hole in the notices.
                    self._topics.pop(slug, None)
                    try:
                        await self._db.delete_setting(topic_key(slug))
                    except Exception:
                        pass
                    ev(f"ops topic gone slug={slug} — recreating")
                    continue
                ev(f"ops send failed slug={slug}: {type(exc).__name__}: {exc}")
                return False
        return False

    async def send(self, slug: str, text: str,
                   parse_mode: Optional[str] = None) -> bool:
        if not self.enabled():
            return False
        return await self._with_topic(
            slug, lambda thread: self._bot.send_message(
                self.chat_id, text, message_thread_id=thread,
                parse_mode=parse_mode))

    async def send_rich(self, slug: str, html: str) -> bool:
        """One rich message into the topic; False = nothing was sent.

        The only way to get a digest-style `<details>` spoiler into a Bot API
        message: `sendMessage` has `<blockquote expandable>` but no `<details>`.
        An API without `sendRichMessage` answers False, so the caller keeps its
        plain-text form instead of losing the notice.
        """
        if not self.enabled():
            return False
        if not hasattr(self._bot, "send_rich_message"):
            return False
        from aiogram.types import InputRichMessage

        return await self._with_topic(
            slug, lambda thread: self._bot.send_rich_message(
                self.chat_id, InputRichMessage(html=html),
                message_thread_id=thread))

    async def send_document(self, slug: str, path: str, caption: str) -> bool:
        if not self.enabled():
            return False
        from aiogram.types import FSInputFile

        return await self._with_topic(
            slug, lambda thread: self._bot.send_document(
                self.chat_id, FSInputFile(path), caption=caption[:1024],
                message_thread_id=thread, parse_mode=None))

    async def destination(self, slug: str) -> tuple:
        """`(chat_id, thread)` of a topic's group, or `("", 0)` when unconfigured.

        The campaign's own output goes here instead of the owner's DM: a
        background run he did not start must not talk to his personal chat
        (owner's rule, 22.11.2026). The topic is created on first use, like
        every other ops message; a failure to do so falls back to the DM rather
        than losing the digest.
        """
        if not self.enabled():
            return "", 0
        try:
            return self.chat_id, await self._topic(slug)
        except Exception as exc:                    # noqa: BLE001
            ev(f"ops destination failed slug={slug}: {type(exc).__name__}")
            return "", 0

    async def notify_guests(self, bot, cfg, text: str) -> bool:
        """One line for «Гости»; the admins' DMs when the group refuses it.

        A guest's failed add is a to-do for the owner, and that topic is where
        he works through such chats — but the group can be unconfigured, and a
        deleted topic or a missing right must not swallow the news. Same rule as
        the «we stopped waiting» line (`service/membership.py::_announce`):
        the topic first, a DM per admin as the fallback. `bot`/`cfg` are the
        caller's DM pair (the same the channel was built with, in the service).
        Returns True when at least one copy went out.
        """
        if await self.send("guests", text):
            return True
        if bot is None:
            # No bot to fall back with (a background pass without one): the
            # topic was already tried, so there is nowhere else to go.
            return False
        sent = False
        for admin_id in getattr(cfg, "admin_ids", ()) or ():
            try:
                await bot.send_message(int(admin_id), text)
                sent = True
            except Exception as exc:
                ev(f"guest notice failed user_id={admin_id} "
                   f"({type(exc).__name__})")
        return sent

    async def spool_tick(self, limit: int = 5) -> int:
        """Sends the files waiting in the outbox; returns how many went out.

        A file is named `<topic>--<anything>.md`: the part before the separator
        is the topic slug (`letters`, `verify`, `failures`, `guests`). The text
        is read as-is — HTML like every other message of the channel. A sent
        file is MOVED into `sent/`, so nothing is sent twice; a file with an
        unknown topic goes to `dead/` with a log line instead of being retried
        for ever.

        One bad file never stops the pass: a file the service cannot move (a
        directory owned by another user, a full disk) is logged and skipped,
        and the next one is tried. Before 19.11.2026 a single `PermissionError`
        on the first file aborted every pass for hours, so the whole outbox
        looked dead while the log filled with one line a minute.
        """
        if not self.enabled():
            return 0
        root = outbox_dir()
        names = sorted(
            (name for name in os.listdir(root)
             if not name.startswith(".") and os.path.isfile(os.path.join(root, name))
             and name.endswith((".md", ".txt", ".html"))),
            key=lambda name: os.path.getmtime(os.path.join(root, name)))
        sent = 0
        for name in names[:limit]:
            try:
                if await self._spool_one(root, name):
                    sent += 1
            except Exception as exc:
                ev(f"ops outbox: {name} failed ({type(exc).__name__}), kept")
        return sent

    async def _spool_one(self, root: str, name: str) -> bool:
        """Handles one outbox file; True when it was sent to a topic."""
        path = os.path.join(root, name)
        slug = name.split(SEPARATOR, 1)[0].strip().lower()
        if slug not in known_slugs():
            _park(root, "dead", name)
            ev(f"ops outbox: unknown topic {slug!r} in {name}, moved to dead/")
            return False
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read().strip()
        except OSError as exc:
            ev(f"ops outbox: cannot read {name} ({type(exc).__name__})")
            return False
        if not text:
            _park(root, "dead", name)
            ev(f"ops outbox: empty file {name}, moved to dead/")
            return False
        if await self.send(slug, text, parse_mode="HTML"):
            _park(root, "sent", name)
            ev(f"ops outbox: sent {name} -> {slug}")
            return True
        # A failed send stays where it is: the next pass retries it, and a
        # broken group must not swallow the message.
        ev(f"ops outbox: send failed for {name}, kept")
        return False


def chat_left_text(name: str, account: str, back: bool = False) -> str:
    """The «вы вышли из чата» message for the «Рассылка» topic.

    One text for the two paths that can notice the exit: the daily sweep
    (`outreach.chats_presence_tick`) and the check right before a run
    (`runner.run_summary`). Two copies would drift, and the owner would get
    two different explanations of one fact.
    """
    from service.htmlsafe import escape_html

    name = escape_html(name)
    account = escape_html(account)
    if back:
        return ("↩️ <b>Вы снова в чате.</b>\n"
                f"{name} — аккаунт {account}\n"
                "Пометка «покинут» снята. Публикация осталась выключенной: "
                "включите её заново, если сводка там нужна.")
    return ("🚪 <b>Вы вышли из чата.</b>\n"
            f"{name} — аккаунт {account}\n"
            "Публикации туда остановлены: сводка не собирается и пост не "
            "уходит. Если вернётесь в чат, публикацию нужно включить заново.")


# ── the outbox: how an agent writes into the ops channel ────────────────────
# The bot token lives in a 0600 file owned by the service user, so a tool that
# is not the service cannot send anything (and should not read the secret at
# all). The outbox turns that around: whoever can write a file in the repo drops
# it into `ops/outbox/`, and the running service — which already holds the token
# — sends it to the named topic. Nothing secret is copied or exposed.
OUTBOX_RELATIVE = ("ops", "outbox")
SEPARATOR = "--"


def outbox_dir() -> str:
    """`<repo>/ops/outbox`, created on first use."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, *OUTBOX_RELATIVE)
    os.makedirs(path, exist_ok=True)
    return path


def outbox_name(slug_hint: str, name: str = "") -> str:
    """The file name an agent should use: `<topic>--<anything>.md`."""
    tail = (name or "note").strip().replace(os.sep, "_")
    return f"{slug_hint}{SEPARATOR}{tail}"


def _park(root: str, folder: str, name: str) -> None:
    """Moves a finished file into `sent/` or `dead/`."""
    target = os.path.join(root, folder)
    os.makedirs(target, exist_ok=True)
    os.replace(os.path.join(root, name), os.path.join(target, name))
