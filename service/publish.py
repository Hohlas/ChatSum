"""Publication health: error classes, rights pre-flight, per-chat rules.

Why this module exists: a summary prepared for a chat that no longer accepts our
account (muted, banned, kicked — or deleting our posts with an anti-spam filter)
costs tokens and produces nothing. The journal already recorded *that* a
publication failed; here the failure gets a machine-readable class, and the
rules turn it into a state the scheduled path can act on: skip the whole run,
alert the admin, pause the account.

No Telethon import on purpose. Errors are classified by class name (Telethon
mirrors the TL API error names, e.g. `ChatWriteForbiddenError` for
CHAT_WRITE_FORBIDDEN) plus the generic `code`, so the rules stay testable with
plain stubs and do not depend on the library's internals. A renamed class would
fall back to the `code` branch or to `other` — never crash.

Failure classes and what they mean for us:

* `chat_forbidden` / `chat_banned` / `chat_gone` — THIS chat does not accept THIS
  account: muted, banned, kicked, no posting right, chat gone. The chat is
  blocked; the account is fine.
* `peer_flood` / `auth` — the ACCOUNT is restricted by Telegram (anti-spam
  «too many peers», dead session). Every chat stops, not just this one.
* `flood_wait` / `slowmode` — a pause Telegram itself names; routine, retry on
  the next run.
* `network` / `other` — unknown or temporary; blocked only after a streak, so
  one hiccup does not disable a chat for a day.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

# ── classes ────────────────────────────────────────────────────────────────
CHAT_FORBIDDEN = "chat_forbidden"
CHAT_BANNED = "chat_banned"
CHAT_GONE = "chat_gone"
# One TOPIC is closed or deleted — the CHAT is fine and another topic may be
# served. Telegram answers TOPIC_CLOSED / TOPIC_DELETED with code 406, which
# would otherwise fall into `other` and, after three attempts, block the whole
# chat (docs/chat_select.md).
TOPIC_GONE = "topic_gone"
PEER_FLOOD = "peer_flood"
AUTH = "auth"
FLOOD_WAIT = "flood_wait"
SLOWMODE = "slowmode"
NETWORK = "network"
OTHER = "other"

CLASSES = (CHAT_FORBIDDEN, CHAT_BANNED, CHAT_GONE, TOPIC_GONE, PEER_FLOOD,
           AUTH, FLOOD_WAIT, SLOWMODE, NETWORK, OTHER)

# A class name on the left, Telethon error names on the right.
_NAMES = {
    CHAT_FORBIDDEN: (
        "ChatWriteForbiddenError",
        "ChatSendPlainForbiddenError", "ChatSendMediaForbiddenError",
        "ChatSendStickersForbiddenError", "ChatSendGifsForbiddenError",
        "ChatSendPhotosForbiddenError", "ChatSendVideosForbiddenError",
        "ChatSendDocsForbiddenError", "ChatSendAudiosForbiddenError",
        "ChatSendPollsForbiddenError", "ChatSendInlineForbiddenError",
        "ChatSendRoundForbiddenError", "ChatGuestSendForbiddenError",
        "ChatRestrictedError",
    ),
    CHAT_BANNED: (
        "UserBannedInChannelError", "ChannelPrivateError",
        "ChatAdminRequiredError", "ChannelAdminRequiredError",
        "UserNotParticipantError",
    ),
    CHAT_GONE: (
        "ChannelInvalidError", "PeerIdInvalidError", "ChatIdInvalidError",
        "ChannelPublicGroupNaError",
    ),
    TOPIC_GONE: ("TopicClosedError", "TopicDeletedError"),
    PEER_FLOOD: ("PeerFloodError",),
    AUTH: (
        "AuthKeyUnregisteredError", "AuthKeyDuplicatedError",
        "AuthKeyNotFoundError", "UserDeactivatedError",
        "UserDeactivatedBanError", "SessionRevokedError", "UnauthorizedError",
    ),
    FLOOD_WAIT: ("FloodWaitError",),
    SLOWMODE: ("SlowModeWaitError",),
    NETWORK: (
        "TimedOutError", "ServerError", "RpcCallFailError", "RpcMcgetFailError",
    ),
}

_NAME_TO_CLASS = {name: kind for kind, names in _NAMES.items() for name in names}

# ── states of one chat ─────────────────────────────────────────────────────
STATE_OK = "ok"
STATE_BLOCKED = "blocked"      # the chat refuses us (mute, ban, no rights)
STATE_REMOVING = "removing"    # the chat accepts the post and deletes it
BLOCKING_STATES = frozenset({STATE_BLOCKED, STATE_REMOVING})

# How many ordinary failures in a row turn a chat off, and how many deleted
# posts in a row mean "this chat removes what we publish".
FAIL_STREAK_LIMIT = 3
# ONE deleted post is enough (owner's decision, 18.11.2026). A chat that removes
# our message removes it on purpose — its own anti-spam filter or a moderator —
# and the second attempt would only repeat the offence under the same account
# that is being judged by every other chat. The cost of being wrong is one chat
# that never sees a digest again; the cost of the old rule (two removals in a
# row) was a second deleted post in a chat that had already said no.
REMOVAL_LIMIT = 1

# Caches: a pre-flight must be cheap, and the answers change slowly. Both are
# per-process (a restart only costs one extra request per chat). The permissions
# cache is keyed by the ACCOUNT too: one chat may be read by the guest reader and
# by a campaign account at once, and a verdict is about one account's rights.
PERMISSION_TTL = 6 * 3600.0
VERIFIED_TTL = 600.0


class PublishCache:
    """Per-process publication-health caches, as one object.

    One instance is built by the entry point (`bot_service.py`) and handed to
    every path that posts (interactive, scheduled, campaign). The whole process
    sharing one object is the point: the admin «reset» must clear exactly the
    verdicts the runner's pre-flight reads.
    """

    def __init__(self) -> None:
        self.permissions: dict = {}   # (reader id, chat_id) -> (verdict, note, stamp)
        self.verified: dict = {}      # (owner_id, chat_id) -> monotonic stamp

    def reset(self) -> None:
        self.permissions.clear()
        self.verified.clear()

    def permission(self, key, now):
        """Cached (verdict, note) while fresh, else None."""
        cached = self.permissions.get(key)
        if cached is not None and now - cached[2] < PERMISSION_TTL:
            return cached[0], cached[1]
        return None

    def remember(self, key, verdict, now) -> None:
        self.permissions[key] = (verdict[0], verdict[1], now)

    def mark_verified(self, owner_id: int, chat_id: int, now=None) -> None:
        self.verified[(int(owner_id), int(chat_id))] = (
            time.monotonic() if now is None else now)

    def verified_recently(self, owner_id: int, chat_id: int) -> bool:
        stamp = self.verified.get((int(owner_id), int(chat_id)))
        return stamp is not None and time.monotonic() - stamp < VERIFIED_TTL


def reset_cache(cache: PublishCache) -> None:
    """Forgets the cached verdicts (tests, and after a manual reset)."""
    cache.reset()


def classify(exc: Optional[BaseException]) -> str:
    """The failure class of a send exception (never raises, never returns None)."""
    if exc is None:
        return OTHER
    known = _NAME_TO_CLASS.get(type(exc).__name__)
    if known:
        return known
    code = getattr(exc, "code", None)
    if code == 403:
        return CHAT_FORBIDDEN
    if code == 406:
        # Telethon 1.45 knows TopicDeletedError but not TOPIC_CLOSED: the
        # latter arrives as a generic RPCError with code 406 and the server's
        # own text, e.g. "TOPIC_CLOSED". Both mean the same for us.
        text = str(getattr(exc, "message", "") or "").upper()
        if "TOPIC_" in text:
            return TOPIC_GONE
    if code == 420:
        return FLOOD_WAIT
    if isinstance(code, int) and 500 <= code < 600:
        return NETWORK
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return NETWORK
    return OTHER


@dataclass(frozen=True)
class Failure:
    """What one failed publication does to the chat, the account and the admin.

    `state` is None when the chat's own state must stay as it is (a restricted
    ACCOUNT says nothing about this chat). `alert` is a specific alert kind;
    `notify` asks the caller for the generic «публикация не ушла» alert.
    """

    state: Optional[str]
    streak: int
    alert: Optional[str] = None
    notify: bool = False
    account_pause: bool = False


def decide(error_class: str, streak: int = 0) -> Failure:
    """The rules table: one failure of `error_class` after `streak` failures."""
    streak = int(streak or 0)
    if error_class == TOPIC_GONE:
        # The topic is closed or deleted; the chat and the account are fine.
        # No chat state, no streak, no alert: the campaign re-picks a topic.
        return Failure(None, streak)
    if error_class in (CHAT_FORBIDDEN, CHAT_BANNED, CHAT_GONE):
        return Failure(STATE_BLOCKED, streak + 1, alert="publish_forbidden")
    if error_class in (PEER_FLOOD, AUTH):
        return Failure(None, streak, alert="publish_account_restricted",
                       account_pause=True)
    if error_class in (FLOOD_WAIT, SLOWMODE):
        # Routine: Telegram named the pause, there is nothing to decide.
        return Failure(None, streak + 1)
    # network / other: one hiccup is bad luck, a streak is a dead chat.
    if streak + 1 >= FAIL_STREAK_LIMIT:
        return Failure(STATE_BLOCKED, streak + 1, alert="publish_forbidden")
    return Failure(None, streak + 1, notify=True)


def removal(streak: int = 0) -> Failure:
    """The previous post is gone: the chat (or its filters) removed it."""
    streak = int(streak or 0)
    return Failure(STATE_REMOVING if streak + 1 >= REMOVAL_LIMIT else None,
                   streak + 1, alert="publish_removed")


def blocks(state: Optional[str]) -> bool:
    """True when this chat state must stop a run before any tokens are spent."""
    return (state or STATE_OK) in BLOCKING_STATES


# How long a chat-level block holds before ONE owner-requested attempt is
# allowed again. Rights come back — a mute expires, an admin restores posting —
# and the only other way out is the admin panel, where a guest's chats are not
# listed at all. `removing` is never retried this way: that chat deletes what we
# post, and another try is exactly what the state exists to stop.
BLOCK_RETRY_HOURS = 24


def block_retry_due(state: Optional[str], updated_at: Optional[str],
                    now: Optional[datetime] = None) -> bool:
    """True when a `blocked` state is old enough to be ignored for one attempt.

    Freshness comes from the row's own `updated_at`, and every unclear case
    answers «no»: a state that is not `blocked`, an empty or unparseable stamp,
    a stamp in the future. A defect in the row must not open the retry — a wrong
    «yes» costs one wasted attempt, a wrong «no» leaves a chat silent. Pure:
    no database, no network, no exceptions.
    """
    if (state or "") != STATE_BLOCKED:
        return False
    stamp = _parse_stamp(updated_at)
    if stamp is None:
        return False
    now = now or datetime.now(timezone.utc)
    return now - stamp >= timedelta(hours=BLOCK_RETRY_HOURS)


def _parse_stamp(value: Optional[str]) -> Optional[datetime]:
    """An ISO stamp from the database as aware UTC, or None when unusable."""
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


# ── asking Telegram ────────────────────────────────────────────────────────
async def previous_gone(reader, chat_id: int, msg_ids) -> tuple:
    """`('ok' | 'gone' | 'error', note)` — are the last published posts still there?

    Read back the ids the previous publication returned: a message deleted by
    the chat's anti-spam filter (or by its admins) is the silent failure the
    API cannot report at send time. `error` means we could not look — the caller
    must not treat that as a deletion.
    """
    ids = [int(value) for value in (msg_ids or ()) if str(value).isdigit()]
    if not ids:
        return "ok", ""
    try:
        found = await reader.get_messages(chat_id, ids=ids)
    except Exception as exc:
        return "error", classify(exc)
    if found is None:
        found = []
    if not isinstance(found, (list, tuple)):
        found = [found]
    alive = [m for m in found if m is not None and getattr(m, "id", 0)]
    return ("gone", "") if not alive else ("ok", "")


async def can_write(reader, chat_id: int, refresh: bool = False, *,
                     cache: PublishCache) -> tuple:
    """`('ok' | 'forbidden' | 'left' | 'unknown', note)` — may we post here now?

    Uses `get_permissions(entity, me)`: a muted member is a banned participant
    whose rights allow viewing — exactly the case that makes every publication
    fail while the account still reads the chat. A plain member of a read-only
    chat is not detected here (that costs another request); the send itself
    classifies it.

    `unknown` (a hiccup, a chat kind Telethon cannot answer for) never blocks a
    run: a stale verdict must not cost a legitimate publication.

    `refresh` ignores the cached verdict. A chat that mutes new members with an
    anti-spam captcha answers «forbidden» until a human passes the check, and
    after that the answer must be seen at once — not when the six-hour cache
    expires.
    """
    key = (id(reader), int(chat_id))
    if not refresh:
        cached = cache.permission(key, time.monotonic())
        if cached is not None:
            return cached
    try:
        entity = await reader.get_entity(chat_id)
        me = await reader.get_me()
        permissions = await reader.get_permissions(entity, me)
    except Exception as exc:
        verdict = _from_error(classify(exc))
        if verdict[0] != "unknown":
            cache.remember(key, verdict, time.monotonic())
        return verdict
    verdict = _from_permissions(permissions)
    if verdict[0] != "unknown":
        cache.remember(key, verdict, time.monotonic())
    return verdict


def _from_error(error_class: str) -> tuple:
    """A permissions request that failed: banned/gone vs merely unanswered."""
    if error_class == CHAT_BANNED:
        return "left", error_class
    if error_class == CHAT_GONE:
        return "left", error_class
    return "unknown", error_class


def _from_permissions(permissions) -> tuple:
    """`ParticipantPermissions` -> ('ok' | 'forbidden' | 'left' | 'unknown')."""
    if permissions is None:
        return "unknown", ""
    if getattr(permissions, "has_left", False):
        return "left", "left"
    if getattr(permissions, "is_banned", False):
        rights = getattr(getattr(permissions, "participant", None),
                         "banned_rights", None)
        # Cannot even read = kicked out. Restricted to write = muted.
        if rights is not None and getattr(rights, "view_messages", False):
            return "left", "kicked"
        if rights is None or getattr(rights, "send_messages", False):
            return "forbidden", "muted"
        return "ok", ""
    if getattr(permissions, "is_admin", False):
        # A channel admin without «post messages» cannot publish either.
        if getattr(permissions, "is_chat", False):
            return "ok", ""
        return ("ok", "") if getattr(permissions, "post_messages", False) \
            else ("forbidden", "no_post_right")
    if getattr(permissions, "has_default_permissions", False):
        return "ok", ""
    return "unknown", ""


def mark_verified(owner_id: int, chat_id: int, cache: PublishCache) -> None:
    """Notes that the previous post was just read back (see VERIFIED_TTL)."""
    cache.mark_verified(owner_id, chat_id)


def verified_recently(owner_id: int, chat_id: int, cache: PublishCache) -> bool:
    return cache.verified_recently(owner_id, chat_id)