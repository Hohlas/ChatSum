"""Service configuration (stage 2: reader accounts).

Two kinds of input:
  * secrets (bot token, sessions, API keys, BOT_ADMIN_IDS) — only from the
    environment, in production fed by /etc/chatsum/chatsum.env;
  * non-secret service settings (message/publish quotas, limits, db path,
    retention) — from the tracked KEY=VALUE file `BOT_CONFIG.txt`, which wins
    over the environment: it is the single source of truth for these knobs.

An extra reader is identified by the Telegram user id of the account it belongs
to — that id is read from the account itself at startup, so `USER_READERS` holds
session strings only.

Secrets are never printed or logged: `__repr__` is overridden to redact them.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional

from core.config_parse import (parse_bool as _bool_env,
                               parse_float as _float_env,
                               parse_int as _int_env)
from service.payments import (DEFAULT_MESSAGES_PER_STAR, DEFAULT_PACKAGES,
                              parse_packages)

_REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Tracked file with the non-secret service settings. Overridable for tests and
# unusual deployments (CHATSUM_BOT_CONFIG); missing file -> built-in defaults.
# Resolved lazily at call time: the env file may be loaded after import.
_DEFAULT_CONFIG_FILE = os.path.join(_REPO_DIR, "BOT_CONFIG.txt")


def config_file_path() -> str:
    override = os.environ.get("CHATSUM_BOT_CONFIG")
    if override:
        return override
    if os.path.exists(_DEFAULT_CONFIG_FILE):
        return _DEFAULT_CONFIG_FILE
    example = _DEFAULT_CONFIG_FILE + ".example"
    if os.path.exists(example):
        return example
    return _DEFAULT_CONFIG_FILE


def __getattr__(name):
    if name == "CONFIG_FILE":
        return config_file_path()
    raise AttributeError(name)

# Keys read from CONFIG_FILE. Never secrets: a secret accidentally pasted into
# a tracked file must not be used.
SERVICE_SETTING_KEYS = (
    "BOT_SIGNUP_MESSAGES",
    "BOT_GRANT_MESSAGES",
    "BOT_FIRST_SUMMARY_MESSAGES",
    "BOT_MIN_SUMMARY_MESSAGES",
    "BOT_MESSAGES_PER_STAR",
    "BOT_STARS_PACKAGES",
    "BOT_PAYMENTS_ENABLED",
    "BOT_SUPPORT_CONTACT",
    "BOT_PAYMENTS_RECONCILE_HOURS",
    "BOT_PUBLISH_MIN_INTERVAL",
    "BOT_PUBLISH_JITTER_SEC",
    "BOT_PUBLISH_CAMPAIGN_MIN_SEC",
    "BOT_PUBLISH_CAMPAIGN_MAX_SEC",
    "BOT_PUBLISH_SCHEDULE_MIN_SEC",
    "BOT_PUBLISH_SCHEDULE_MAX_SEC",
    "BOT_PUBLISH_PREFLIGHT",
    "BOT_GUEST_READER_SLOT",
    "BOT_GUEST_JOIN_CAP",
    "BOT_SMALL_PERIOD_CONFIRM",
    "BOT_PUBLISH_ACCOUNT_PAUSE_HOURS",
    "BOT_PUBLISH_INLINE",
    "BOT_SHARE_BONUS_PERCENT",
    "BOT_SHARE_BONUS_PER_DAY",
    "BOT_SHARE_HOLD_MINUTES",
    "BOT_PROFILE_PHOTO",
    "BOT_JOIN_MIN_INTERVAL",
    "BOT_MAX_JOINS_PER_DAY",
    "BOT_JOIN_START_SPREAD_MIN",
    "BOT_MANUAL_JOIN_BONUS",
    "BOT_MAX_CONCURRENT_SUMMARIES",
    "BOT_OUTREACH_ENABLED",
    "BOT_OUTREACH_OWNER_ID",
    "BOT_OUTREACH_PLAN",
    "BOT_OUTREACH_REPORT",
    "BOT_OUTREACH_MANUAL",
    "BOT_OUTREACH_TICK_SEC",
    "BOT_JOINED_REPORT_HOUR",
    "BOT_OUTREACH_CHECK_SEC",
    "BOT_OUTREACH_JOIN_ATTEMPTS",
    "BOT_OUTREACH_JOIN_MIN_SEC",
    "BOT_OUTREACH_JOIN_MAX_SEC",
    "BOT_OUTREACH_FIRST_POST_MIN_SEC",
    "BOT_OUTREACH_FIRST_POST_MAX_SEC",
    "BOT_OUTREACH_REQUIRE_CONSENT",
    "BOT_OUTREACH_POOL",
    "BOT_OUTREACH_TOPUP_DAYS",
    "BOT_OUTREACH_TOPUP_LIMIT",
    "BOT_OUTREACH_TOPUP_MIN",
    "BOT_OUTREACH_TOPUP_GAP_MIN",
    "BOT_OUTREACH_DAILY_HOUR",
    "BOT_VERIFY_GIVE_UP_HOURS",
    "BOT_GATE_RECHECK_HOURS",
    "BOT_CHATS_PRESENCE_SEC",
    "BOT_LETTERS_ENABLED",
    "BOT_LETTERS_PER_DAY",
    "BOT_LETTERS_GAP_SEC",
    "BOT_LETTERS_MIN_SCORE",
    "BOT_LETTERS_SILENCE_DAYS",
    "BOT_LETTERS_MAX_ATTEMPTS",
    "BOT_LETTERS_TICK_SEC",
    "BOT_DB_PATH",
    "BOT_EVENTS_RETENTION_DAYS",
    "BOT_SUMMARY_TIMEOUT_SEC",
    "BOT_SCHEDULE_MISFIRE_GRACE_SEC",
    "BOT_SCHEDULE_COUNT_PER_PASS",
    "BOT_SCHEDULE_SINCE_MAX_MESSAGES",
    "BOT_SHUTDOWN_GRACE_SEC",
    "BOT_BACKUP_DIR",
    "BOT_BACKUP_INTERVAL_MIN",
    "BOT_BACKUP_GIT_PUSH",
    "BOT_BACKUP_GIT_BRANCH",
    "BOT_BACKUP_GIT_INTERVAL_MIN",
    "BOT_BACKUP_GIT_REPO",
    "BOT_ALERTS_ENABLED",
    "BOT_ALERT_MIN_INTERVAL",
    "BOT_ALERT_KINDS",
    "BOT_ALERT_TRUNCATION_SILENT_ONLY",
    "BOT_ALERT_CHAT_ID",
    "BOT_OPS_CHAT_ID",
    "BOT_RAG_ENABLED",
    "BOT_RAG_ADMIN_ONLY",
    "BOT_RAG_MODEL_DIR",
    "BOT_RAG_THREADS",
    "BOT_RAG_BATCH_SIZE",
    "BOT_RAG_INDEX_BATCH_SIZE",
    "BOT_RAG_MAX_INDEX_MESSAGES",
    "BOT_RAG_REBUILD_MAX_MESSAGES",
    "BOT_RAG_CHUNK_TARGET_TOKENS",
    "BOT_RAG_CHUNK_MAX_MESSAGES",
    "BOT_RAG_CHUNK_OVERLAP_MESSAGES",
    "BOT_RAG_LEXICAL_TOP",
    "BOT_RAG_VECTOR_TOP",
    "BOT_RAG_FINAL_CHUNKS",
    "BOT_RAG_CONTEXT_WINDOW",
    "BOT_RAG_MAX_CONTEXT_CHARS",
    "BOT_RAG_MAX_QUERY_CHARS",
    "BOT_RAG_MAX_ANSWER_TOKENS",
    "BOT_RAG_RETENTION_DAYS",
    "BOT_RAG_MAX_CHUNKS_PER_CHAT",
    "BOT_RAG_DB_MAX_MB",
    "BOT_RAG_SYNC_INTERVAL_HOURS",
    "BOT_RAG_SYNC_BATCH_MESSAGES",
    "BOT_RAG_SYNC_CHATS_PER_PASS",
    "BOT_RAG_DIALOG_TURNS",
    "BOT_RAG_DIALOG_TTL_MIN",
)

# Environment/secrets keys read by Config.from_env: secrets (never in the
# tracked file) plus the env fallback names for every tracked service setting.
SERVICE_SECRET_ENV_KEYS = frozenset({
    "BOT_API_TOKEN", "ADMIN_TELEGRAM_SESSION", "GUEST_TELEGRAM_SESSION",
    "BOT_ADMIN_IDS", "USER_READERS", "BOT_BACKUP_GIT_TOKEN",
    "BOT_ALERT_BOT_TOKEN",
} | {f"GUEST_TELEGRAM_SESSION{i}" for i in range(2, 11)})
SERVICE_ENV_KEYS = frozenset(SERVICE_SETTING_KEYS) | SERVICE_SECRET_ENV_KEYS

# Alert classes the admin can switch on/off (`BOT_ALERT_KINDS`). The same names
# group the concrete kinds in service/alerts.py (`KIND_GROUPS`).
ALERT_KIND_GROUPS = ("truncation", "publish", "llm", "crash", "startup",
                     "backup", "signup", "payment", "join", "guests")


def load_settings(path: Optional[str] = None,
                  keys: Iterable[str] = SERVICE_SETTING_KEYS) -> dict:
    """Reads the tracked settings file: `KEY=VALUE`, `#` comments, a trailing
    ` # comment` stripped (same convention as MODEL_CONFIG.txt).

    Only known, non-secret keys are returned; unknown lines — and any secret
    accidentally pasted there — are ignored. A missing/unreadable file yields
    {} so the built-in defaults apply.
    """
    values = {}
    path = config_file_path() if path is None else path
    if not path or not os.path.isfile(path):
        return values
    known = set(keys)
    try:
        with open(path, encoding="utf-8") as handle:
            for raw in handle.read().splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, value = line.split("=", 1)
                name = name.strip().upper()
                if name in known:
                    values[name] = value.split("#", 1)[0].strip()
    except OSError:
        return {}
    return values


def parse_admin_ids(raw: Optional[str]) -> frozenset:
    """Comma-separated Telegram user ids -> frozenset[int].

    Empty chunks are ignored; a non-numeric chunk is a configuration error.
    """
    ids = set()
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            ids.add(int(chunk))
        except ValueError as exc:
            raise ValueError(f"BOT_ADMIN_IDS must be integers, got {chunk!r}") from exc
    return frozenset(ids)


def parse_alert_kinds(raw: Optional[str]) -> tuple:
    """`BOT_ALERT_KINDS` -> tuple of alert groups (service/alerts.py).

    A comma list of `truncation/publish/llm/crash/startup/backup/signup/payment`;
    an empty value means
    "no classes" (the caller decides what an unset key means). An unknown name
    is a configuration error: a typo must fail loudly instead of silently muting
    an alert.
    """
    groups = []
    for chunk in (raw or "").split(","):
        chunk = chunk.strip().lower()
        if not chunk:
            continue
        if chunk not in ALERT_KIND_GROUPS:
            raise ValueError(
                "BOT_ALERT_KINDS must be a comma list of "
                f"{'/'.join(ALERT_KIND_GROUPS)}, got {chunk!r}")
        if chunk not in groups:
            groups.append(chunk)
    return tuple(groups)


def parse_alert_chat_id(raw: Optional[str],
                        key: str = "BOT_ALERT_CHAT_ID") -> str:
    """`BOT_ALERT_CHAT_ID`/`BOT_OPS_CHAT_ID` -> a `chat_id` for `sendMessage`.

    Accepts a numeric marked id (`-100...`), a bare `@username`, a `t.me/<name>`
    link or the name itself. An invite link (`t.me/+hash`) is refused loudly:
    the Bot API cannot post to a chat it was never added to, and a silent
    mismatch would surface as "alerts never arrive".
    """
    value = (raw or "").strip()
    if not value:
        return ""
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):].strip("/")
            break
    if value.startswith("+"):
        raise ValueError(
            f"{key}: ссылка-приглашение не годится — добавьте бота "
            "в канал админом и укажите @имя или id (-100...)")
    if value.startswith("@"):
        value = value[1:]
    if re.fullmatch(r"-?\d+", value):
        return value
    if re.fullmatch(r"[A-Za-z0-9_]{4,}", value):
        return "@" + value
    raise ValueError(
        f"{key} must be @username, t.me/<name> or a -100... id, "
        f"got {raw!r}")


def parse_session_list(raw: Optional[str]) -> tuple:
    """`USER_READERS` -> tuple of StringSession strings.

    Sessions are separated by ';', a comma or whitespace (a StringSession is
    urlsafe base64, so it never contains any of those). Duplicates are dropped;
    an obviously malformed chunk is a configuration error — a truncated paste
    must fail loudly instead of silently producing a reader that cannot log in.
    """
    values = []
    for chunk in re.split(r"[;,\s]+", raw or ""):
        chunk = chunk.strip()
        if not chunk:
            continue
        if len(chunk) < 100 or chunk[0] != "1":
            raise ValueError(
                "USER_READERS must contain StringSession values (each starts with "
                f"'1' and is ~350 characters), got {len(chunk)} characters")
        if chunk not in values:
            values.append(chunk)
    return tuple(values)


# ── guest reader slots ────────────────────────────────────────────────────────
# There is more than one non-admin account, and their ROLES differ: the slot
# named by `BOT_GUEST_READER_SLOT` reads for guests (it never posts and must
# stay clean), every other guest slot is a CAMPAIGN account (it joins new chats
# and posts digests there). Slots are read from `GUEST_TELEGRAM_SESSION` (slot
# 1, the historical name) and `GUEST_TELEGRAM_SESSION2..10`. A slot number is
# only an ordering, never an account name: the keys in the database are `guest`
# for slot 1 and `g<telegram id>` for the rest, so editing this file never
# moves another account's records (naming: READERS.txt).
GUEST_SLOT_LIMIT = 10
GUEST_SLOT_RE = re.compile(r"^GUEST_TELEGRAM_SESSION(\d+)$")


def parse_guest_slots(env: Mapping[str, str]) -> tuple:
    """`GUEST_TELEGRAM_SESSION*` -> ((slot, session), ...) sorted by slot.

    The historical name has no number and is checked as loosely as before (it
    is a plain string the deployment already uses); a NUMBERED slot is new, so
    a truncated paste fails loudly with its slot number instead of producing an
    account that cannot log in while guests wait for a summary nobody can
    build.
    """
    slots = {}
    legacy = (env.get("GUEST_TELEGRAM_SESSION") or "").strip()
    if legacy:
        slots[1] = legacy
    for name, value in env.items():
        match = GUEST_SLOT_RE.match(str(name))
        if not match:
            continue
        slot = int(match.group(1))
        if not 1 <= slot <= GUEST_SLOT_LIMIT:
            raise ValueError(f"{name}: slot must be 1..{GUEST_SLOT_LIMIT}")
        text = (value or "").strip()
        if not text:
            raise ValueError(f"{name} is empty")
        if len(text) < 100 or text[0] != "1":
            raise ValueError(
                f"{name} is not a StringSession: expected ~350 characters "
                f"starting with '1', got {len(text)}")
        slots[slot] = text
    return tuple(sorted(slots.items()))


@dataclass(repr=False)
class Config:
    bot_api_token: str = ""
    admin_session: str = ""   # StringSession of the admin reader (ADMIN_PHONE)
    guest_session: str = ""   # StringSession of guest slot 1 (GUEST_TELEGRAM_SESSION)
    # All guest slots, ((slot, session), ...): slot 1 is the historical account,
    # the rest are the numbered ones. Roles are decided by `guest_reader_slot`.
    guest_sessions: tuple = ()
    # Which slot reads for guests (`BOT_GUEST_READER_SLOT`, a non-secret setting
    # in BOT_CONFIG.txt); the other slots are campaign accounts. Default 1 keeps
    # the deployment that predates the pool working unchanged.
    guest_reader_slot: int = 1
    # Filled by `bot_service` at startup: Telegram id -> reader key for every
    # guest slot ('guest' for slot 1, 'g<id>' for the rest), plus the key of the
    # slot that reads for guests. `engine.reader_key` uses them; the database
    # keeps the keys, so they must never be renamed.
    guest_account_ids: dict = field(default_factory=dict)
    guest_reader_key: str = "guest"
    # The Telegram id of the account in SLOT 1 — the historical shared guest
    # account. `legacy_reader_key` needs it to pin chat rows written before the
    # pool: a slot added later owns chats that were read by the shared account,
    # not by itself.
    legacy_guest_id: int = 0
    # Guest slots that ARE the campaign: they join chats and post digests, so
    # they get the long random pause between publications. Filled at startup as
    # «every guest slot except the guest reader».
    campaign_keys: tuple = ()
    admin_ids: frozenset = field(default_factory=frozenset)
    # USER_READERS: personal reader accounts (StringSession each). Their owner
    # is discovered at startup via get_me(), so `user_readers` maps
    # tg_user_id -> session string once the clients are connected.
    user_sessions: tuple = ()
    user_readers: dict = field(default_factory=dict)
    # The Telegram user id behind GUEST_TELEGRAM_SESSION, discovered at startup
    # via get_me(). `engine.reader_key` returns 'guest' for it even when the
    # id is also in `admin_ids`: the ROLE decides what a person may do (panel,
    # no limits), the ACCOUNT decides who reads and publishes. Without this the
    # owner of the guest session, logged in as an admin, would read and publish
    # with the admin's personal account.
    guest_account_id: int = 0
    # The bot's own identity, learned at startup from `getMe()`. `inline_enabled`
    # is Telegram's `supports_inline_queries`: inline mode is switched on by the
    # owner in @BotFather (`/setinline`), and until it is on the «📤 Отправить
    # саммари в чат» button must not be shown — pressing it in a client whose bot
    # has no inline mode does nothing at all.
    inline_enabled: bool = False
    bot_username: str = ""
    # The bot's numeric id (`getMe().id`): a digest the user shares carries it
    # in `via_bot_id` (inline send) or in `fwd_from` (a forward from the DM with
    # the bot), which is the proof of provenance the share check uses.
    bot_id: int = 0
    # Access is a message quota, not days: a grant adds messages to the user's
    # budget; the summary is allowed while messages remain. `signup_messages`
    # is granted once, at registration; `grant_messages` is the admin/invite
    # top-up amount. Messages are the only thing charged — sending a summary
    # into its own chat is refunded, not charged.
    signup_messages: int = 400
    grant_messages: int = 500
    # The ceiling of a guest's FIRST summary (`BOT_FIRST_SUMMARY_MESSAGES`).
    # The signup budget must cover two of them: the first digest is the
    # demonstration, and one time-period press used to eat the whole budget
    # (29.11.2026). 0 switches the cap off; admins are never capped.
    first_summary_messages: int = 200
    # The smallest digest worth a model call (`BOT_MIN_SUMMARY_MESSAGES`). When
    # the run could analyse fewer messages than this — the budget is nearly
    # spent — the request is refused with the top-up offer instead of spending
    # a full model call on a near-empty result (owner's rule, 02.12.2026: one
    # guest got «1 из 9771» and paid ~2k tokens for it). 0 switches the guard
    # off.
    min_summary_messages: int = 10
    # Telegram Stars top-up (digital goods; docs/plan, service/payments):
    # `messages_per_star` is the sale rate, `stars_packages` the catalog the
    # buyer picks from (messages per whole Stars). `payments_enabled` is the
    # kill switch for a live service; `support_contact` is shown by /paysupport.
    messages_per_star: int = DEFAULT_MESSAGES_PER_STAR
    stars_packages: tuple = field(default_factory=lambda: parse_packages(
        DEFAULT_PACKAGES, DEFAULT_MESSAGES_PER_STAR))
    payments_enabled: bool = True
    support_contact: str = ""
    # Ledger reconciliation (`service/stars.py`): every this many hours the bot
    # compares its own Star transactions (`getStarTransactions`) with the local
    # `payments` table and repairs what a lost update left behind. 0 switches
    # the pass off. See the module docstring for why the ledger, not the update
    # stream, is the primary source.
    payments_reconcile_hours: int = 24
    # Anti-flood: the publishing reader account must not post into source chats
    # more often than this many seconds apart (Telegram publishes no exact rate
    # for user accounts; the concrete signal is FLOOD_WAIT). The gate is async
    # and per reader account, so waiting never blocks summaries. This is the
    # SHORT pause: the owner's own account and the guest reader (which never
    # posts) use it.
    publish_min_interval: float = 3.0
    # A random pause before an AUTOMATIC publication (a scheduled run, a
    # campaign post), drawn anew for every post: a digest that lands at
    # 07:00:03 every day is what an anti-spam bot reads as a machine. 0 switches
    # the pause off. A press («📣 Опубликовать») is never delayed — a human is
    # already in the loop there.
    publish_jitter_sec: float = 300.0
    # The pause of a CAMPAIGN account (`campaign_keys`): it posts into strangers'
    # chats, where a burst is what anti-spam bots read as spam, so it gets a
    # human-sized random pause between two publications.
    publish_campaign_min_sec: float = 600.0
    publish_campaign_max_sec: float = 1800.0
    # The pause of a SCHEDULED post (a run by the clock, into a chat that
    # already gets our digest): short, because the owner chose the minute and
    # half an hour of waiting turned a morning digest into an afternoon one.
    # Several schedules due together still do not land together.
    publish_schedule_min_sec: float = 60.0
    publish_schedule_max_sec: float = 180.0
    # Publication health (`service/publish.py`): a pre-flight check before a
    # SCHEDULED run with publication on — is the account still in the chat and
    # allowed to post? A refusal skips the whole run, which is where the tokens
    # are saved. `publish_account_pause_hours` is how long one reader account
    # stays paused after Telegram restricts it (PEER_FLOOD / dead session).
    publish_preflight: bool = True
    publish_account_pause_hours: int = 24
    # RESERVE route of a rich publication: the account sends the BOT's inline
    # result instead of composing the message itself. A rich message needs
    # Premium from a user account; an inline result is delivered AS the account,
    # with a «via @bot» mark and no «Forwarded from» header, and costs no
    # Premium (service/inline_publish.py, engine.send_inline). Empty/«0» keeps
    # the normal path; «1»/«on»/«all» switches every rich post; a chat id
    # switches exactly that chat, which is how it is checked live.
    publish_inline: str = ""    # Sharing a digest into its SOURCE chat is rewarded by a refund: the run
    # charged its analysed messages, and this percent of that charge comes back
    # to the budget once the copy is found in that chat (inline share or a
    # manual forward). The reward is self-limiting: to get X back, the user has
    # to spend 2X on real analysis first; one refund per summary.
    share_bonus_percent: int = 50
    # At most this many refunds a day per user. The refund is proportional to
    # real spend (see above), so the count is the only thing that can grow
    # without limit: a busy advertiser could refund on every summary he runs.
    share_bonus_per_day: int = 3
    # How long the copy of a digest must SURVIVE in its chat before the messages
    # come back, in minutes. A day: the point of a share is that the chat read
    # the digest, so the refund is paid after the copy has been there for a day
    # (owner's rule, 24.11.2026). 0 pays at once and never looks again.
    share_hold_minutes: int = 1440
    # The bot's own profile (name, about, description) is set from i18n at
    # startup; this is the optional path to its avatar (empty = leave the
    # current picture alone). Tracked in BOT_CONFIG.txt.
    profile_photo: str = ""
    # Anti-flood: minimum seconds between NEW joins of one reader account, so a
    # burst cannot trigger FLOOD_WAIT (the join itself yields to the event loop
    # via `engine.join_slot`, so it never blocks other users).
    join_min_interval: float = 10.0
    max_joins_per_day: int = 30  # per reader account
    # The first join of a new day is spread over the first hour instead of
    # firing at 00:00:00 sharp every night (owner's rule, 28.11.2026). The
    # minute is derived from the account and the day, so a restart cannot
    # re-roll it. 0 disables the spread.
    join_start_spread_min: int = 60
    # Extra entries a HUMAN add («Добавить чат», the panel's guest chat) may use
    # on top of `max_joins_per_day`. The campaign stops at the shared cap; the
    # reserve is what keeps a person's own connect from being refused after the
    # campaign spent the budget by morning (owner's rule, 27.11.2026). The
    # account's total actions stay `max + bonus`.
    manual_join_bonus: int = 5
    # The separate daily join budget of the shared GUEST reader, if the owner
    # wants it above the common `max_joins_per_day + manual_join_bonus`. 0 keeps
    # the shared cap. It is deliberately not «unlimited»: the cap protects the
    # account's reputation, not the service's margin.
    guest_join_cap: int = 0
    # A manual time period holding fewer messages than this asks the user
    # before spending tokens. 0 disables the question.
    small_period_confirm: int = 20
    max_concurrent_summaries: int = 1
    # ── Outreach campaigns (docs/chat_select.md, docs/chat_select.md) ─────────────────
    # A campaign is driven by FILES, not by bot screens: a plan file is read
    # from `outreach_plan`, applied to the DB, and a report is written to
    # `outreach_report`. Both paths are relative to the repo working directory
    # unless absolute. The operator (an agent) writes the plan and reads the
    # report, so the bot's own interface gains no campaign screens.
    # `outreach_owner_id` is the Telegram user id the campaign runs as: for
    # `@Campaignreader` it makes `engine.reader_key` return `guest`, so the posts go
    # out from that account and its daily join cap applies.
    outreach_enabled: bool = False
    outreach_owner_id: int = 0
    outreach_plan: str = "outreach/plan.json"
    outreach_report: str = "outreach/report.csv"
    # Chats the campaign could NOT enter, with the reason and a link to open by
    # hand. Rewritten on every report pass; nothing here is ever deleted.
    outreach_manual: str = "outreach/manual.csv"
    # The files `tools/find_chats.py` leaves behind: what was found but never
    # put into a plan. The daily report subtracts the plan from them, and that
    # difference is the answer to «пора искать новые каталоги или ещё есть из
    # чего брать». A comma-separated list; a missing file is skipped.
    outreach_pool: str = "chats_found.csv,chats_shortlist.csv"
    # The periodic top-up (service/topup.py): the campaign refills its own plan
    # from the pool, because the owner handed the choice over (29.11.2026).
    # It runs by CONSUMPTION (owner's rule, 2.12.2026): below `topup_min` untried
    # rows it appends at most `topup_limit` chats — whatever the calendar day —
    # and `topup_gap_min` is the least pause between two runs. `topup_days` is
    # left for the one case where waiting beats re-running: a pool that had
    # nothing to give is re-scanned on that beat. 0 days switches the top-up off.
    outreach_topup_days: int = 7
    outreach_topup_limit: int = 30
    outreach_topup_min: int = 10
    outreach_topup_gap_min: int = 15
    # The hour (MSK) the campaign's daily report goes into «Рассылка». The
    # report covers the days since the previous one, so the hour only decides
    # when the owner reads it.
    outreach_daily_hour: int = 10
    # The hour (MSK) of the daily «Перепроверка вступивших чатов»: the list of
    # chats we already post into, one collapsed block per chat. It is a report
    # of the stored probe (numbers and the model's verdict), not a new probe:
    # re-reading every served chat daily would be a read plus a model call per
    # chat per day.
    joined_report_hour: int = 11
    outreach_tick_sec: float = 60.0
    # How often a due campaign target is looked at: one counter read (no tokens)
    # decides whether its window has filled. Deliberately shorter than the
    # cadence (`interval_hours` keeps the minimum gap between two POSTS), so a
    # busy chat posts soon after reaching the window instead of a day later.
    outreach_check_sec: float = 7200.0
    # How many failed joins a target may collect before it is set aside
    # (`join_state='blocked'`): a private or banned chat must not be retried
    # forever, and every retry costs a request and a join-budget slot.
    outreach_join_attempts: int = 3
    # The campaign's OWN pace between two joins, in seconds, drawn uniformly
    # from this range. Deliberately not `join_min_interval`: that one is the
    # shared anti-burst gate of the reader account, and a guest adding a chat
    # by hand must not wait minutes for it. This range models the ACCOUNT's
    # behaviour instead — uneven pauses look human, a metronome does not, and
    # a long spread keeps 100 joins from becoming a burst. 0/0 disables it.
    outreach_join_min_sec: float = 90.0
    outreach_join_max_sec: float = 900.0
    # 1 = publish only into chats whose admin said yes (`consent` in the
    # DB). Off by default: the campaign's existing chats were publishing
    # before the question was ever asked, and turning the gate on is the
    # owner's decision, made once the answers are in (docs/chat_select.md).
    outreach_require_consent: int = 0
    # How long after a chat is confirmed writable its FIRST summary waits, in
    # seconds, drawn from this range (2-6 h by default). Not zero: posting a
    # digest seconds after joining is a spam signal on its own, and the window
    # also gives the first summary something to read.
    outreach_first_post_min_sec: float = 7200.0
    outreach_first_post_max_sec: float = 21600.0
    # How long a chat that muted us (an anti-spam check, a captcha) stays on the
    # verification list before it is set aside. A write ban for a newcomer lasts
    # from an hour to several days depending on the chat, and the owner does not
    # pass every captcha the same day: 48 hours closed chats he never saw. A
    # week is the ceiling (owner's rule, 1.12.2026) — the account keeps reading
    # the chat, and after the window the chat is set aside with a reason the
    # daily look still re-checks, so a late check does not lose it.
    verify_give_up_hours: float = 168.0
    # How long a chat that threw us out BEFORE we ever posted is watched daily.
    # Such a verdict is not «this chat is closed to us»: it is what a chat does
    # to an account that has not passed its newbie gate yet, and the account is
    # often back inside a day later. 48 hours of daily looks, then the usual
    # once-a-day check (26.11.2026).
    gate_recheck_hours: float = 48.0
    # The «is the account still inside?» sweep of the OWNER's own chats. Each
    # chat is asked ONCE A DAY; this is only how often the loop wakes to take
    # the next few (5 per pass, paced so a hundred requests never leave the
    # account in one burst). There is deliberately NO per-run permission
    # request: a chat the owner left costs nothing, because the core cannot
    # read its history and never reaches the model — the run is refused and the
    # chat is marked (26.11.2026).
    chats_presence_sec: float = 600.0
    # ── Letters to admins (`service/letters.py`) ──────────────────────────────
    # The queue lives in the DB (`outreach_letters`): `tools/letters.py` puts a
    # text in, the service sends it from the CAMPAIGN account at a human pace.
    # Not from the admin's personal account: a cold message to a stranger is
    # what earns a spam complaint, and the personal account is the one that
    # must not be risked (19.11.2026: a 24 h mute after five letters).
    letters_enabled: bool = False
    # How many letters one account may send per day, and the smallest pause
    # between two of them. Both are per SENDER account, because Telegram's
    # limits are per account. The defaults are the owner's own pace: 3-5 a day.
    letters_per_day: int = 3
    letters_gap_sec: float = 2400.0
    # A chat is offered for a letter only when its digest-fit score is at least
    # this. The score ranks the queue; a chat that is mostly ads is not asked.
    letters_min_score: int = 4
    # How long a silence lasts before the card leaves the waiting list.
    letters_silence_days: int = 7
    # How many attempts a letter gets on a retryable error before it is a
    # verdict. A flood pause is NOT an attempt: the letter waits it out.
    letters_max_attempts: int = 2
    letters_tick_sec: float = 60.0
    # Per-run safety net for a summary that got stuck while still *looking*
    # alive. The core has its own deadline computed from the time estimate
    # (main.RUN_DEADLINE_*); this one here covers the case where that estimate
    # never got a chance to arm. `runner` wraps the whole run in
    # `asyncio.wait_for`, and on expiry the user is told a time limit was hit
    # instead of waiting in silence (incident 2026-11-16: a scheduled run hung
    # for two hours on a gateway that trickled a few bytes per second, so no
    # read timeout ever fired). Deliberately generous: a backstop, not a plan.
    summary_timeout_sec: int = 3600
    # APScheduler misfire grace for schedules: a fire that is later than this
    # many seconds is dropped instead of being run (documented APScheduler
    # behaviour). A restart therefore still carries out the runs it missed if
    # it comes back within the grace — BOT_SHUTDOWN_GRACE_SEC plus start-up
    # takes minutes. A too large value means a burst of catch-up runs after a
    # long outage; they queue behind each other (one summary per owner).
    schedule_misfire_grace_sec: int = 1800
    # Schedules without a time live by their message threshold: the counting
    # pass reads one chat history per row and fires the run when the bar is
    # reached. How many rows one pass may check — the only brake on how much
    # load hundred users with ten schedules each can add. The pass runs every
    # minute, so 5 gives 300 reads an hour in total, spread over the accounts.
    schedule_count_per_pass: int = 5
    # Ceiling of one digest whose window is «since the last publication»: the
    # window's size is chosen by the chat, not by the owner, so a month of
    # silence must not turn into a month of history for the model. 0 lifts the
    # ceiling for good (the owner's call). There is no day-based cap on the
    # window itself: the message ceiling is the only bound (01.12.2026).
    schedule_since_max_messages: int = 250
    # Shutdown: how long a restart may wait for the work that is already under
    # way — a summary run and a publication into the source chat
    # (`runner.wait_for_running`). A run under way is minutes and tokens
    # already spent, and killing it leaves the user with nothing after «Начинаю
    # анализ…». MUST stay below the systemd unit's `TimeoutStopSec`, otherwise
    # systemd kills the process in the middle of the wait. A killed publication
    # is no better: its parts go out one by one, so the source chat can be left
    # with half a summary.
    shutdown_grace_sec: int = 300
    db_path: str = "bot_service.db"
    events_retention_days: int = 90
    # Disaster-recovery backup: the DB is exported to CSV under this directory
    # (relative to the service's working directory, i.e. the repo), every
    # `backup_interval_min` minutes. Empty value disables the export entirely.
    # The owner commits `backup/` to git; the service only writes it, unless
    # `backup_git_push` is on (see below).
    backup_dir: str = "backup"
    backup_interval_min: int = 10
    # Automatic offsite copy: commit `backup_dir` and push it to `origin`.
    # Off by default — it needs a token with write access to the repository,
    # and a fresh install must work without one. The token is a secret and
    # therefore lives only in the environment (`BOT_BACKUP_GIT_TOKEN`), never
    # in the tracked settings file. `backup_git_interval_min` throttles the
    # commits: every export rewrites the payload CSV, so a commit per export
    # would bloat the repository. The service never pulls: a diverged branch is
    # a reason to alert the admin, not to merge code on a live server.
    backup_git_push: bool = False
    # Directory of the git checkout that owns `backup_dir` (for a
    # public code checkout whose backup/ is symlinked into a private
    # state repository). Empty -> the service's own repository root.
    backup_git_repo: str = ""
    backup_git_token: str = ""
    backup_git_branch: str = "main"
    backup_git_interval_min: int = 60
    # Automatic admin alerts (service/alerts.py): a DM to every admin when a
    # user hits a problem he cannot fix himself. `alert_kinds` selects the
    # classes (BOT_ALERT_KINDS); `alert_min_interval` is the per-subject
    # cooldown in seconds; `alert_truncation_silent_only` alerts only about
    # truncation the user was never asked about (a scheduled run or a
    # time-period cap) — an explicit «урезано, Продолжить?» is his own choice.
    alerts_enabled: bool = True
    alert_min_interval: int = 1800
    alert_kinds: tuple = ALERT_KIND_GROUPS
    alert_truncation_silent_only: bool = True
    # Where the alerts go: empty -> a DM to every id in `admin_ids`; otherwise
    # one chat (a channel or a group the bot was added to as an admin). The id
    # belongs in BOT_CONFIG.txt (non-secret).
    alert_chat_id: str = ""
    # Secret, environment only (`/etc/chatsum/chatsum.env`): a dedicated bot
    # token for the alerts. Needed only when the alerts should keep arriving
    # even if the UI bot itself is blocked or its token is revoked; the bot of
    # that token must be an admin of the alert channel.
    alert_bot_token: str = ""
    # Where service messages for the owner go (service/ops.py): one group
    # split into topics by message class. Empty -> such messages keep going
    # to the owner's DM, so turning the group off is a one-line change.
    # The id belongs in BOT_CONFIG.txt, never in the secrets file: agents
    # and tools may read it.
    ops_chat_id: str = ""
    # RAG over opted-in chat archives (local ONNX embeddings). Off by default;
    # the first rollout is admin-only. The model profile itself (identity,
    # variant, dimension, token limit, prefixes) lives in MODEL_CONFIG.txt.
    rag_enabled: bool = False
    rag_admin_only: bool = True
    rag_model_dir: str = "models/multilingual-e5-small"
    rag_threads: int = 1
    rag_batch_size: int = 16
    rag_index_batch_size: int = 16
    rag_max_index_messages: int = 2000
    rag_rebuild_max_messages: int = 0
    rag_chunk_target_tokens: int = 375
    rag_chunk_max_messages: int = 20
    rag_chunk_overlap_messages: int = 2
    rag_lexical_top: int = 50
    rag_vector_top: int = 50
    rag_final_chunks: int = 10
    rag_context_window: int = 2
    rag_max_context_chars: int = 20000
    rag_max_query_chars: int = 500
    rag_max_answer_tokens: int = 1200
    # Archive limits enforced by the queue worker: per-chat chunk cap, global
    # SQLite file cap (0 disables), and age retention (0 disables).
    rag_retention_days: int = 100
    rag_max_chunks_per_chat: int = 1500
    rag_db_max_mb: int = 500
    rag_sync_interval_hours: int = 24
    rag_sync_batch_messages: int = 100
    rag_sync_chats_per_pass: int = 1
    rag_dialog_turns: int = 5
    rag_dialog_ttl_min: int = 30

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None,
                 settings_file: Optional[str] = None) -> "Config":
        """Builds the config from the environment plus the tracked settings file.

        `env=None` (the service entrypoint) reads os.environ and overlays
        `settings_file` (default `CONFIG_FILE`); the file wins, so the
        non-secret knobs live in one tracked place. An explicit `env` mapping
        (tests) is used as-is and no file is read unless `settings_file` is
        passed explicitly.
        """
        if env is None:
            env = os.environ
            settings_file = (config_file_path() if settings_file is None
                             else settings_file)
        values = dict(env)
        if settings_file:
            for name, value in load_settings(settings_file).items():
                current = (values.get(name) or "").strip()
                if current and current != value:
                    print(f"⚠️  {name}: {settings_file} ({value}) важнее "
                          f"окружения ({current})")
                values[name] = value
        messages_per_star = _int_env(values, "BOT_MESSAGES_PER_STAR",
                                     DEFAULT_MESSAGES_PER_STAR)
        guest_slots = parse_guest_slots(values)
        guest_reader_slot = _int_env(values, "BOT_GUEST_READER_SLOT", 1)
        if guest_slots and guest_reader_slot not in dict(guest_slots):
            known = ", ".join(str(slot) for slot, _ in guest_slots)
            raise ValueError(
                f"BOT_GUEST_READER_SLOT={guest_reader_slot} is not a configured "
                f"guest slot (configured: {known})")
        return cls(
            bot_api_token=(values.get("BOT_API_TOKEN") or "").strip(),
            admin_session=(values.get("ADMIN_TELEGRAM_SESSION") or "").strip(),
            guest_session=(values.get("GUEST_TELEGRAM_SESSION") or "").strip(),
            guest_sessions=guest_slots,
            guest_reader_slot=guest_reader_slot,
            admin_ids=parse_admin_ids(values.get("BOT_ADMIN_IDS")),
            user_sessions=parse_session_list(values.get("USER_READERS")),
            signup_messages=_int_env(values, "BOT_SIGNUP_MESSAGES", 400),
            grant_messages=_int_env(values, "BOT_GRANT_MESSAGES", 500),
            first_summary_messages=_int_env(
                values, "BOT_FIRST_SUMMARY_MESSAGES", 200),
            min_summary_messages=_int_env(
                values, "BOT_MIN_SUMMARY_MESSAGES", 10),
            messages_per_star=messages_per_star,
            stars_packages=parse_packages(
                values.get("BOT_STARS_PACKAGES") or DEFAULT_PACKAGES,
                messages_per_star),
            payments_enabled=_bool_env(values, "BOT_PAYMENTS_ENABLED", True),
            support_contact=(values.get("BOT_SUPPORT_CONTACT") or "").strip(),
            payments_reconcile_hours=_int_env(
                values, "BOT_PAYMENTS_RECONCILE_HOURS", 24),
            publish_min_interval=_float_env(values, "BOT_PUBLISH_MIN_INTERVAL", 3.0),
            publish_jitter_sec=_float_env(
                values, "BOT_PUBLISH_JITTER_SEC", 300.0),
            publish_campaign_min_sec=_float_env(
                values, "BOT_PUBLISH_CAMPAIGN_MIN_SEC", 600.0),
            publish_campaign_max_sec=_float_env(
                values, "BOT_PUBLISH_CAMPAIGN_MAX_SEC", 1800.0),
            publish_schedule_min_sec=_float_env(
                values, "BOT_PUBLISH_SCHEDULE_MIN_SEC", 60.0),
            publish_schedule_max_sec=_float_env(
                values, "BOT_PUBLISH_SCHEDULE_MAX_SEC", 180.0),
            publish_preflight=_bool_env(values, "BOT_PUBLISH_PREFLIGHT", True),
            publish_account_pause_hours=_int_env(
                values, "BOT_PUBLISH_ACCOUNT_PAUSE_HOURS", 24),
            publish_inline=(values.get("BOT_PUBLISH_INLINE") or "").strip(),
            share_bonus_percent=_int_env(values, "BOT_SHARE_BONUS_PERCENT", 50),
            share_bonus_per_day=_int_env(values, "BOT_SHARE_BONUS_PER_DAY", 3),
            share_hold_minutes=_int_env(
                values, "BOT_SHARE_HOLD_MINUTES", 1440),
            profile_photo=(values.get("BOT_PROFILE_PHOTO") or "").strip(),
            join_min_interval=_float_env(values, "BOT_JOIN_MIN_INTERVAL", 10.0),
            max_joins_per_day=_int_env(values, "BOT_MAX_JOINS_PER_DAY", 30),
            join_start_spread_min=_int_env(
                values, "BOT_JOIN_START_SPREAD_MIN", 60),
            manual_join_bonus=_int_env(values, "BOT_MANUAL_JOIN_BONUS", 5),
            guest_join_cap=_int_env(values, "BOT_GUEST_JOIN_CAP", 0),
            small_period_confirm=_int_env(values, "BOT_SMALL_PERIOD_CONFIRM", 20),
            max_concurrent_summaries=_int_env(values, "BOT_MAX_CONCURRENT_SUMMARIES", 1),
            outreach_enabled=_bool_env(values, "BOT_OUTREACH_ENABLED", False),
            outreach_owner_id=_int_env(values, "BOT_OUTREACH_OWNER_ID", 0),
            outreach_plan=(values.get("BOT_OUTREACH_PLAN")
                           or "outreach/plan.json").strip(),
            outreach_report=(values.get("BOT_OUTREACH_REPORT")
                             or "outreach/report.csv").strip(),
            outreach_manual=(values.get("BOT_OUTREACH_MANUAL")
                             or "outreach/manual.csv").strip(),
            outreach_pool=(values.get("BOT_OUTREACH_POOL")
                           or "chats_found.csv,chats_shortlist.csv").strip(),
            outreach_topup_days=_int_env(
                values, "BOT_OUTREACH_TOPUP_DAYS", 7),
            outreach_topup_limit=_int_env(
                values, "BOT_OUTREACH_TOPUP_LIMIT", 30),
            outreach_topup_min=_int_env(
                values, "BOT_OUTREACH_TOPUP_MIN", 10),
            outreach_topup_gap_min=_int_env(
                values, "BOT_OUTREACH_TOPUP_GAP_MIN", 15),
            outreach_daily_hour=_int_env(values, "BOT_OUTREACH_DAILY_HOUR", 10),
            joined_report_hour=_int_env(values, "BOT_JOINED_REPORT_HOUR", 11),
            outreach_tick_sec=_float_env(values, "BOT_OUTREACH_TICK_SEC", 60.0),
            outreach_check_sec=_float_env(
                values, "BOT_OUTREACH_CHECK_SEC", 7200.0),
            outreach_join_attempts=_int_env(values, "BOT_OUTREACH_JOIN_ATTEMPTS", 3),
            outreach_join_min_sec=_float_env(
                values, "BOT_OUTREACH_JOIN_MIN_SEC", 90.0),
            outreach_join_max_sec=_float_env(
                values, "BOT_OUTREACH_JOIN_MAX_SEC", 900.0),
            outreach_require_consent=_int_env(
                values, "BOT_OUTREACH_REQUIRE_CONSENT", 0),
            outreach_first_post_min_sec=_float_env(
                values, "BOT_OUTREACH_FIRST_POST_MIN_SEC", 7200.0),
            outreach_first_post_max_sec=_float_env(
                values, "BOT_OUTREACH_FIRST_POST_MAX_SEC", 21600.0),
            verify_give_up_hours=_float_env(
                values, "BOT_VERIFY_GIVE_UP_HOURS", 168.0),
            gate_recheck_hours=_float_env(
                values, "BOT_GATE_RECHECK_HOURS", 48.0),
            chats_presence_sec=_float_env(
                values, "BOT_CHATS_PRESENCE_SEC", 600.0),
            letters_enabled=_bool_env(values, "BOT_LETTERS_ENABLED", False),
            letters_per_day=_int_env(values, "BOT_LETTERS_PER_DAY", 3),
            letters_gap_sec=_float_env(values, "BOT_LETTERS_GAP_SEC", 2400.0),
            letters_min_score=_int_env(values, "BOT_LETTERS_MIN_SCORE", 4),
            letters_silence_days=_int_env(values, "BOT_LETTERS_SILENCE_DAYS", 7),
            letters_max_attempts=_int_env(values, "BOT_LETTERS_MAX_ATTEMPTS", 2),
            letters_tick_sec=_float_env(values, "BOT_LETTERS_TICK_SEC", 60.0),
            summary_timeout_sec=_int_env(values, "BOT_SUMMARY_TIMEOUT_SEC", 3600),
            schedule_misfire_grace_sec=_int_env(
                values, "BOT_SCHEDULE_MISFIRE_GRACE_SEC", 1800),
            schedule_count_per_pass=_int_env(
                values, "BOT_SCHEDULE_COUNT_PER_PASS", 5),
            schedule_since_max_messages=_int_env(
                values, "BOT_SCHEDULE_SINCE_MAX_MESSAGES", 250),
            shutdown_grace_sec=_int_env(values, "BOT_SHUTDOWN_GRACE_SEC", 300),
            db_path=(values.get("BOT_DB_PATH") or "bot_service.db").strip(),
            events_retention_days=_int_env(values, "BOT_EVENTS_RETENTION_DAYS", 90),
            backup_dir=(values.get("BOT_BACKUP_DIR")
                        if values.get("BOT_BACKUP_DIR") is not None
                        else "backup").strip(),
            backup_interval_min=_int_env(values, "BOT_BACKUP_INTERVAL_MIN", 10),
            backup_git_push=_bool_env(values, "BOT_BACKUP_GIT_PUSH", False),
            backup_git_repo=(values.get("BOT_BACKUP_GIT_REPO") or "").strip(),
            backup_git_token=(values.get("BOT_BACKUP_GIT_TOKEN") or "").strip(),
            backup_git_branch=(values.get("BOT_BACKUP_GIT_BRANCH") or "main"
                               ).strip() or "main",
            backup_git_interval_min=_int_env(
                values, "BOT_BACKUP_GIT_INTERVAL_MIN", 60),
            alerts_enabled=_bool_env(values, "BOT_ALERTS_ENABLED", True),
            alert_min_interval=_int_env(values, "BOT_ALERT_MIN_INTERVAL", 1800),
            alert_kinds=parse_alert_kinds(
                values.get("BOT_ALERT_KINDS")
                if values.get("BOT_ALERT_KINDS") is not None
                else ",".join(ALERT_KIND_GROUPS)),
            alert_truncation_silent_only=_bool_env(
                values, "BOT_ALERT_TRUNCATION_SILENT_ONLY", True),
            alert_chat_id=parse_alert_chat_id(values.get("BOT_ALERT_CHAT_ID")),
            alert_bot_token=(values.get("BOT_ALERT_BOT_TOKEN") or "").strip(),
            ops_chat_id=parse_alert_chat_id(values.get("BOT_OPS_CHAT_ID"),
                                            key="BOT_OPS_CHAT_ID"),
            rag_enabled=_bool_env(values, "BOT_RAG_ENABLED", False),
            rag_admin_only=_bool_env(values, "BOT_RAG_ADMIN_ONLY", True),
            rag_model_dir=(values.get("BOT_RAG_MODEL_DIR")
                           or "models/multilingual-e5-small").strip(),
            rag_threads=min(2, max(1, _int_env(
                values, "BOT_RAG_THREADS", 1))),
            rag_batch_size=max(1, _int_env(
                values, "BOT_RAG_BATCH_SIZE", 16)),
            rag_index_batch_size=max(1, _int_env(
                values, "BOT_RAG_INDEX_BATCH_SIZE", 16)),
            rag_max_index_messages=max(1, _int_env(
                values, "BOT_RAG_MAX_INDEX_MESSAGES", 2000)),
            rag_rebuild_max_messages=max(0, _int_env(
                values, "BOT_RAG_REBUILD_MAX_MESSAGES", 0)),
            rag_chunk_target_tokens=max(32, _int_env(
                values, "BOT_RAG_CHUNK_TARGET_TOKENS", 375)),
            rag_chunk_max_messages=max(1, _int_env(
                values, "BOT_RAG_CHUNK_MAX_MESSAGES", 20)),
            rag_chunk_overlap_messages=max(0, _int_env(
                values, "BOT_RAG_CHUNK_OVERLAP_MESSAGES", 2)),
            rag_lexical_top=max(1, _int_env(
                values, "BOT_RAG_LEXICAL_TOP", 50)),
            rag_vector_top=max(1, _int_env(
                values, "BOT_RAG_VECTOR_TOP", 50)),
            rag_final_chunks=max(1, _int_env(
                values, "BOT_RAG_FINAL_CHUNKS", 10)),
            rag_context_window=max(0, _int_env(
                values, "BOT_RAG_CONTEXT_WINDOW", 2)),
            rag_max_context_chars=max(1000, _int_env(
                values, "BOT_RAG_MAX_CONTEXT_CHARS", 20000)),
            rag_max_query_chars=max(1, _int_env(
                values, "BOT_RAG_MAX_QUERY_CHARS", 500)),
            rag_max_answer_tokens=max(64, _int_env(
                values, "BOT_RAG_MAX_ANSWER_TOKENS", 1200)),
            rag_retention_days=max(0, _int_env(
                values, "BOT_RAG_RETENTION_DAYS", 100)),
            rag_max_chunks_per_chat=max(1, _int_env(
                values, "BOT_RAG_MAX_CHUNKS_PER_CHAT", 1500)),
            rag_db_max_mb=max(0, _int_env(
                values, "BOT_RAG_DB_MAX_MB", 500)),
            rag_sync_interval_hours=max(0, _int_env(
                values, "BOT_RAG_SYNC_INTERVAL_HOURS", 24)),
            rag_sync_batch_messages=max(1, _int_env(
                values, "BOT_RAG_SYNC_BATCH_MESSAGES", 100)),
            rag_sync_chats_per_pass=max(1, _int_env(
                values, "BOT_RAG_SYNC_CHATS_PER_PASS", 1)),
            rag_dialog_turns=max(0, _int_env(
                values, "BOT_RAG_DIALOG_TURNS", 5)),
            rag_dialog_ttl_min=max(0, _int_env(
                values, "BOT_RAG_DIALOG_TTL_MIN", 30)),
        )

    def validate(self) -> list:
        """Returns a list of missing required variable names (empty = ok)."""
        missing = []
        if not self.bot_api_token:
            missing.append("BOT_API_TOKEN")
        if not self.admin_session:
            missing.append("ADMIN_TELEGRAM_SESSION")
        if not self.guest_session:
            missing.append("GUEST_TELEGRAM_SESSION")
        return missing

    def is_admin(self, tg_user_id: int) -> bool:
        return int(tg_user_id) in self.admin_ids

    def has_own_reader(self, tg_user_id: int) -> bool:
        """True if this user brought a personal reader account (USER_READERS)."""
        return int(tg_user_id) in self.user_readers

    def publish_inline_for(self, chat_id: int, key: str = "") -> bool:
        """Is the reserve publication route allowed for this chat/account?

        `BOT_PUBLISH_INLINE` is empty or «0» by default (off): the rich post is
        composed by the reader account itself. «1»/«on»/«all» switches every rich
        publication to the bot's inline result, a list of chat ids
        (`-1001111111111,-1002222222222`) switches exactly those chats, and a
        reader KEY (`g2000000003`, `guest`, `admin`, `u<id>`) switches every
        chat that account serves.

        The account key is the one that matters for a non-Premium reader: a user
        account without Premium cannot compose a rich message at all, so the
        inline result is not a reserve there but the only way to keep the digest
        rich (a new account, 29.11.2026).
        """
        ref = (self.publish_inline or "").strip().lower()
        if not ref or ref in ("0", "off", "no", "false"):
            return False
        wanted = str(key or "").strip().lower()
        for token in re.split(r"[\s,;]+", ref):
            if not token:
                continue
            if token in ("1", "on", "yes", "true", "all"):
                return True
            if wanted and token == wanted:
                return True
            try:
                if int(token) == int(chat_id):
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def __repr__(self) -> str:
        # Never leak the token or the session strings.
        return (
            f"Config(admin_ids={sorted(self.admin_ids)}, "
            f"signup_messages={self.signup_messages}, "
            f"grant_messages={self.grant_messages}, "
            f"messages_per_star={self.messages_per_star}, "
            f"stars_packages={[(p.messages, p.stars) for p in self.stars_packages]}, "
            f"payments_enabled={self.payments_enabled}, "
            f"support_contact={'set' if self.support_contact else 'missing'}, "
            f"payments_reconcile_hours={self.payments_reconcile_hours}, "
            f"publish_min_interval={self.publish_min_interval}, "
            f"publish_jitter_sec={self.publish_jitter_sec}, "
            f"publish_preflight={self.publish_preflight}, "
            f"publish_inline={self.publish_inline or 'off'}, "
            f"profile_photo={self.profile_photo or 'unchanged'}, "
            f"join_min_interval={self.join_min_interval}, "
            f"max_joins_per_day={self.max_joins_per_day}, "
            f"manual_join_bonus={self.manual_join_bonus}, "
            f"max_concurrent_summaries={self.max_concurrent_summaries}, "
            f"outreach={('on ' + self.outreach_plan) if self.outreach_enabled else 'off'}"
            f" (owner={self.outreach_owner_id or 'unset'}, "
            f"tick={self.outreach_tick_sec}s), "
            f"summary_timeout={self.summary_timeout_sec}s, "
            f"schedule_misfire_grace={self.schedule_misfire_grace_sec}s, "
            f"shutdown_grace={self.shutdown_grace_sec}s, "
            f"db_path={self.db_path!r}, events_retention_days={self.events_retention_days}, "
            f"backup_dir={self.backup_dir or 'off'} "
            f"({self.backup_interval_min} min), "
            f"backup_git={'on' if self.backup_git_push else 'off'} "
            f"(token {'set' if self.backup_git_token else 'missing'}, "
            f"{self.backup_git_branch}, {self.backup_git_interval_min} min), "
            f"alerts={self.alert_kinds if self.alerts_enabled else 'off'} "
            f"({self.alert_min_interval}s to "
            f"{self.alert_chat_id or 'admins'}), "
            f"alert_bot={'set' if self.alert_bot_token else 'main'}, "
            f"ops_chat={self.ops_chat_id or 'off'}, "
            f"rag={'on' if self.rag_enabled else 'off'}"
            f"{' admin-only' if self.rag_admin_only else ''} "
            f"(model_dir={self.rag_model_dir!r}, threads={self.rag_threads}), "
            f"user_reader_sessions={len(self.user_sessions)}, "
            f"user_reader_ids={sorted(self.user_readers)}, "
            f"token={'set' if self.bot_api_token else 'missing'}, "
            f"admin_session={'set' if self.admin_session else 'missing'}, "
            f"guest_session={'set' if self.guest_session else 'missing'})"
        )

    __str__ = __repr__


def redact_secret(value: str) -> str:
    """Returns a short non-reversible marker for a secret value."""
    return "set" if value else "missing"
