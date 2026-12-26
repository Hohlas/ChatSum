"""Engine: resolve a chat, ensure reader membership, run a summary.

Stage 2: several reader accounts live in one process. The requester's reader
(`reader_key`: 'admin' | 'guest' | 'u<tg_user_id>') selects the Telethon client
for joining/reading; membership is stored per reader account in the
`memberships` table and shared by all users of that reader. A guest may bring
his own account (`USER_READERS`), so a private chat that only his account can
read stays readable for him alone. The model slot is chosen separately by
`model_role` ('admin' | 'guest'). Chats are addressed by Telegram chat_id, so
public (username) and private (invite link) chats behave the same.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from datetime import datetime
from typing import Optional

import main
from service import quota
from service.log import ev
from telethon import functions
from telethon import errors
from telethon.tl import types as tl_types


class ChatResolveError(Exception):
    """Chat resolution failed (unknown id/username, bad invite, no access, network).

    The exception carries a stable `code`; the UI turns that code into a sentence
    in the user's own language (`service.i18n`, keys `resolve.<code>`). Telegram's
    own wording ("Username not occupied", "Could not find the input entity") is
    kept in `detail` for the log only: shown inside a Russian screen it reads as a
    foreign language, and inside an English one it reads as a machine report.
    """

    def __init__(self, code: str = "failed", detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail

    def __str__(self) -> str:
        """`code: telegram detail` — greppable in the log, never shown to a user."""
        return f"{self.code}: {self.detail}" if self.detail else self.code


# `PEER_FLOOD`: Telegram has restricted the ACCOUNT itself (spam reports, see
# @SpamBot). It blocks joining public groups and writing to strangers, so the
# same answer must stop every join of that account instead of being read as a
# verdict about one chat.
ACCOUNT_RESTRICTED = "account restricted by Telegram"


def why_code(detail) -> str:
    """A log field out of a detail sentence: `flood wait 120s` -> `flood_wait_120s`.

    The connect path logs `why=<code>` so the steps can be counted with a grep
    and compared over weeks; a free-form sentence with spaces would split a
    `key=value` line and defeat that.
    """
    text = str(detail or "").strip()
    return re.sub(r"[^A-Za-z0-9_.:-]+", "_", text)[:48] if text else "-"


def reader_key(cfg, tg_user_id) -> str:
    """The account that reads for this Telegram user.

    `'admin'` | `'u<id>'` | a guest slot key (`'guest'`, `'g<telegram id>'`).
    Three rules:

    * the owner of a GUEST account (its id is learned at startup from the
      account itself, `cfg.guest_account_ids`) always works on that account,
      even when his id is also in `admin_ids`: the role decides what a person
      may do (panel, no limits), the account decides who reads. Without this
      rule an admin logged in as a guest account would read with the admin's
      personal session — silently, on the wrong account;
    * a personal reader (`cfg.user_readers`) wins over the shared guest account,
      and an admin reads with the admin account;
    * everybody else is read by the slot named `BOT_GUEST_READER_SLOT`
      (`cfg.guest_reader_key`) — the account that never posts (READERS.txt).
    """
    uid = int(tg_user_id)
    accounts = getattr(cfg, "guest_account_ids", None) or {}
    if uid in accounts:
        return accounts[uid]
    guest_id = int(getattr(cfg, "guest_account_id", 0) or 0)
    if guest_id and uid == guest_id:
        return getattr(cfg, "guest_reader_key", "guest") or "guest"
    if cfg.is_admin(uid):
        return "admin"
    if cfg.has_own_reader(uid):
        return f"u{uid}"
    return getattr(cfg, "guest_reader_key", "guest") or "guest"


def reader_label(cfg, key: str) -> str:
    """A human name of a reader account: `@username`, else the key itself.

    The names are learned at startup from the accounts themselves
    (`bot_service.py` → `cfg.reader_names`), because the code has no other way
    to turn a key into an account: the secrets hold sessions, not names. Why it
    matters: an ops line that says «pass the captcha» without saying WITH WHICH
    ACCOUNT is a puzzle, and the owner had to guess (24.11.2026).
    """
    names = getattr(cfg, "reader_names", None) or {}
    return str(names.get(key) or key)


def campaign_keys(cfg, guest_keys) -> tuple:
    """Accounts that POST in the campaign.

    Every guest slot except the reader for guests, plus the campaign owner's own
    account (`BOT_OUTREACH_OWNER_ID`): it keeps the chats it already joined even
    after `BOT_GUEST_READER_SLOT` points at another account, and it must keep
    the long pause between posts. Order: the owner first, then the slots.
    """
    keys = [key for key in guest_keys if key != cfg.guest_reader_key]
    owner = (reader_key(cfg, cfg.outreach_owner_id)
             if getattr(cfg, "outreach_owner_id", 0) else "")
    if owner and owner in guest_keys and owner not in keys:
        keys.insert(0, owner)
    return tuple(keys)


def manual_join_cap(cfg) -> int:
    """Daily join budget for a HUMAN add: the shared cap plus its reserve.

    The campaign stops at `max_joins_per_day`; a person pressing «Добавить чат»
    (or the panel's «чат для гостей») may spend `manual_join_bonus` more. The
    reserve is part of the same anti-flood budget — the account never performs
    more than `max + bonus` join actions a day, it just leaves the last `bonus`
    for the human (owner's rule, 27.11.2026: the campaign used all 20 by 03:06
    and the owner's own add at 10:07 was refused).
    """
    total = int(getattr(cfg, "max_joins_per_day", 0) or 0)
    bonus = int(getattr(cfg, "manual_join_bonus", 0) or 0)
    return total + max(0, bonus)


async def pick_chat_reader(cfg, db, chat_id, fallback: str,
                           available=None, prefer: str = "") -> str:
    """Which account should serve a chat the user is ADDING or MENTIONING.

    An account already inside the chat is reused: a second membership of the
    same chat is a second footprint in a stranger's chat and buys nothing — the
    summary is read by whoever is already there. Otherwise the fallback is
    returned (the add path may then join with the guest reader; a mention never
    joins).

    Candidates, in order: `prefer` (the caller's own reader — a mention must
    keep the account the person already uses), the guest reader, the campaign
    accounts, then the owner's personal account (`admin`). The last one is
    allowed on purpose (owner's decision, 26.11.2026): if `@Ownerreader` is already
    inside the chat, reading it adds no membership and the guest gets a
    summary. It is LAST so the owner's account is only a fallback, not the
    default reader for strangers' chats.

    A personal reader (`u<id>`) belongs to one guest and is never a candidate
    for another: only the caller's own key may arrive through `prefer`.
    `available` is the set of keys whose client really came up — a session that
    failed at startup must not be picked.
    """
    lookup = getattr(db, "joined_readers", None)
    inside = list(await lookup(chat_id)) if lookup is not None else []
    allowed = set(available) if available is not None else None
    candidates = [prefer] if prefer else []
    candidates.append(getattr(cfg, "guest_reader_key", "") or "")
    candidates += list(getattr(cfg, "campaign_keys", ()) or ())
    candidates.append("admin")
    for key in candidates:
        if key and key in inside and (allowed is None or key in allowed):
            return key
    return fallback


def legacy_reader_key(cfg, tg_user_id) -> str:
    """The account an OLD chat row belonged to (written before the pool).

    Before the pool the account was derived from the owner, so this is the
    historical meaning and must stay frozen: `guest` for every plain user, and
    for the owner of the ONE historical guest account (slot 1) — not for the
    owner of any later slot. A slot that appears today owns chats that were read
    by the shared account yesterday, and pinning them to the new account would
    make them unreadable (it is not in those chats).
    """
    uid = int(tg_user_id)
    legacy_guest = int(getattr(cfg, "legacy_guest_id", 0) or 0)
    if legacy_guest and uid == legacy_guest:
        return "guest"
    if cfg.has_own_reader(uid):
        return f"u{uid}"
    if cfg.is_admin(uid):
        return "admin"
    return "guest"


async def reader_for_chat(cfg, db, owner_id, chat_id) -> str:
    """The account that serves THIS chat: its pin, else the owner's own.

    One user's chats may be served by different accounts (a chat a banned
    reader cannot open is moved to another one), so everything that reads or
    posts asks by chat, not by owner. A row from before the pool has no pin and
    keeps meaning «the owner's own account».
    """
    lookup = getattr(db, "chat_reader", None)
    pinned = await lookup(owner_id, chat_id) if lookup is not None else ""
    return pinned or reader_key(cfg, owner_id)


def model_role(cfg, tg_user_id) -> str:
    """Model slot for the requester: 'admin' or 'guest'.

    Separate from `reader_key`: a personal reader account still uses the guest
    model slot (only two slots are kept: admin and guest).
    """
    return "admin" if cfg.is_admin(tg_user_id) else "guest"


async def resolve_by_id(chat_id, client):
    """Resolve a numeric chat_id on the given reader (native picker path).

    Telethon resolves a numeric id from its in-memory peer cache first. A
    StringSession keeps nothing on disk, so after a restart the cache is empty
    and a private chat known only by its id (what the Bot API picker hands
    over) fails with "Could not find the input entity". One dialog pass fills
    the cache; it costs a request or two and only runs when a lookup failed.
    """
    try:
        return await client.get_entity(chat_id)
    except Exception as exc:
        first = exc
    await _warm_entity_cache(client)
    try:
        return await client.get_entity(chat_id)
    except Exception as exc:  # no access, network, etc.
        raise ChatResolveError("entity", str(first or exc)) from first


async def _warm_entity_cache(client) -> None:
    """Caches the reader's peers in memory once per process (see resolve_by_id)."""
    if getattr(client, "_chatsum_entities_warmed", False):
        return
    try:
        client._chatsum_entities_warmed = True
    except Exception:  # exotic client stand-in without attribute writes
        return
    try:
        await client.get_dialogs(limit=None)
        ev("entity cache warmed from dialogs")
    except Exception as exc:
        ev(f"entity cache warm-up failed: {type(exc).__name__}")


async def resolve_username(username: str, client):
    """Resolve '@username' to a Telethon entity on the given reader."""
    try:
        entity = await client.get_entity("@" + username)
    except errors.UsernameNotOccupiedError as exc:
        raise ChatResolveError("username_not_found", str(exc)) from exc
    except errors.UsernameInvalidError as exc:
        raise ChatResolveError("username_invalid", str(exc)) from exc
    except ValueError as exc:
        # Telethon does NOT let the specific error above arrive: for a free
        # username it turns `UsernameNotOccupiedError` into a plain ValueError
        # («No user has "x" as username», `client._get_entity_from_string`), with
        # the real error chained as `__cause__`. Classified as transient, a dead
        # reference cost no attempt — and since the join queue serves the
        # least-tried target first, it stayed at the head and failed on every
        # tick: @example_names starved the whole campaign from 01:22 to 08:50
        # on 17.11, and not one chat was joined in those seven hours.
        cause = getattr(exc, "__cause__", None)
        if (isinstance(cause, errors.UsernameNotOccupiedError)
                or "as username" in str(exc)):
            raise ChatResolveError("username_not_found", str(exc)) from exc
        raise ChatResolveError("failed", str(exc)) from exc
    except Exception as exc:  # network, privacy, etc.
        raise ChatResolveError("failed", str(exc)) from exc
    return entity


async def resolve_user(client, username: str):
    """Resolve '@username' to a Telegram USER entity (admin user registry).

    Only a real user account (a reader via Telethon) can turn a username into a
    user id — the Bot API cannot. Raises ChatResolveError for a chat/channel
    username or an unknown user.
    """
    entity = await resolve_username(username, client)
    if not isinstance(entity, tl_types.User):
        raise ChatResolveError("not_a_user")
    return entity


async def resolve_invite(invite_hash: str, client):
    """Inspect an invite link without joining.

    Returns (entity, True, title) when the reader is already a member, or
    (None, False, title) when a join is needed. Raises ChatResolveError for a
    bad or expired link.

    `title` is the chat's name as the link tells it. A join request hides the
    chat's ID but NOT its name, and that name is the only handle on the chat
    once the link dies: without it the failure can only name the hash
    (`service/membership.py::_guest_dead_invite`).
    """
    try:
        invite = await client(functions.messages.CheckChatInviteRequest(invite_hash))
    except errors.InviteHashExpiredError as exc:
        raise ChatResolveError("invite_expired", str(exc)) from exc
    except errors.InviteHashInvalidError as exc:
        raise ChatResolveError("invite_invalid", str(exc)) from exc
    except Exception as exc:
        raise ChatResolveError("failed", str(exc)) from exc
    chat = getattr(invite, "chat", None)
    if chat is None:  # ChatInvite: not a member yet
        return None, False, (getattr(invite, "title", None) or None)
    title = (getattr(chat, "title", None) or None)
    return await resolve_by_id(peer_id(chat), client), True, title


def peer_id(entity) -> int:
    """Telegram "marked" chat id: `-1000000000000-id` for channels/supergroups,
    `-id` for basic groups, `+id` for users.

    This is the form messages carry and the core (main.collect_messages)
    expects. A raw `entity.id` is wrong for channels: its positive value is
    interpreted as a *user* id and resolution fails with PeerUser.
    """
    if isinstance(entity, tl_types.User):
        return int(entity.id)
    if isinstance(entity, tl_types.Chat):
        return -int(entity.id)
    if isinstance(entity, tl_types.Channel):
        return -1000000000000 - int(entity.id)
    # Lightweight stand-ins (tests) carry the id directly.
    return int(getattr(entity, "id", entity))


def is_private_user(entity) -> bool:
    """True for a personal chat (a User), which the service does not summarize."""
    return isinstance(entity, (tl_types.User, tl_types.UserEmpty))


def _entity_fields(entity):
    """(chat_id, username-or-None, title-or-None) for a Telethon entity."""
    username = (getattr(entity, "username", None) or "").lower() or None
    return peer_id(entity), username, getattr(entity, "title", None)


async def _is_participant(client, entity) -> bool:
    """True if the reader account is already in the chat.

    Channels and supergroups have a direct participant probe. A basic group
    does not: its members arrive with the full chat, and the account can only
    resolve such a chat while it is a member, so the probe reads that list.
    Without this a private basic group (still not migrated to a supergroup)
    would end up as 'failed' even for the account that is already inside.

    A personal conversation (`User`) has no participant list at all: the probe
    used to fall through to `GetParticipantRequest(channel=<User>)`, which
    Telethon refuses with a TypeError and the log then read as «the reader is
    not in the chat». The service never summarizes a personal chat (see
    `ui.add.private`), so the honest answer is already «not a participant».
    """
    if is_private_user(entity):
        return False
    try:
        if isinstance(entity, tl_types.Chat):
            full = await client(functions.messages.GetFullChatRequest(
                chat_id=entity.id))
            me = await client.get_me()
            participants = getattr(getattr(full, "full_chat", None),
                                   "participants", None)
            users = getattr(participants, "participants", None) or []
            return any(getattr(row, "user_id", None) == getattr(me, "id", None)
                       for row in users)
        await client(
            functions.channels.GetParticipantRequest(channel=entity, participant="me"))
        return True
    except errors.UserNotParticipantError:
        # The ordinary answer for a chat we are not in: the caller joins.
        return False
    except Exception as exc:
        # «Not a member» and «could not tell» end up in the same place, and only
        # the first one belongs to a join attempt: a flood, a lost access hash
        # or a network hiccup here silently spends a join on a chat the account
        # may already be in. One line names the difference.
        ev(f"membership probe failed: {type(exc).__name__}")
        return False


def join_stamp() -> str:
    """Wall-clock stamp of a new join in the quota clock (MSK).

    `joined_at` is compared by calendar date (substr) with `quota.day_key()`,
    which is the MSK day; storing UTC would shift the per-reader join cap by
    three hours around midnight.
    """
    return datetime.now(main.MSK).replace(microsecond=0).isoformat()


async def check_membership(client, chat_id: int, username: str = None) -> bool:
    """Is the reader account a participant of the chat RIGHT NOW?

    A join REQUEST lives inside Telegram, in the chat's admin queue: no API
    answers «was my request approved?». What can be checked is participation,
    and that needs an entity: a public chat resolves by its username; a private
    one only once it is in the account's dialogs (it is not, before the join).
    False means «still not in, or cannot tell right now» — the caller looks
    again later either way, so the difference does not matter.
    """
    entity = None
    if username:
        try:
            entity = await resolve_username(username, client)
        except ChatResolveError:
            entity = None
    if entity is None:
        try:
            entity = await resolve_by_id(chat_id, client)
        except ChatResolveError:
            return False
    return await _is_participant(client, entity)


async def check_invite(invite_hash: str, client):
    """The chat behind an invite link, once the account is in it.

    Returns `(chat_id, title, username)` when Telegram answers
    `ChatInviteAlready` (the request was approved), or None while the account
    is still outside. Raises ChatResolveError for a dead link, so the caller
    can stop retrying a link that will never work.
    """
    try:
        invite = await client(functions.messages.CheckChatInviteRequest(invite_hash))
    except errors.InviteHashExpiredError as exc:
        raise ChatResolveError("invite_expired", str(exc)) from exc
    except errors.InviteHashInvalidError as exc:
        raise ChatResolveError("invite_invalid", str(exc)) from exc
    except Exception as exc:
        raise ChatResolveError("failed", str(exc)) from exc
    chat = getattr(invite, "chat", None)  # ChatInviteAlready → the chat itself
    if chat is None:
        return None
    username = (getattr(chat, "username", None) or "").lower() or None
    return peer_id(chat), getattr(chat, "title", None), username


# Anti-flood gate for joins: one slot per reader account, at least
# `join_min_interval` seconds apart. Telegram publishes no per-day join limit;
# the anti-spam signal is FLOOD_WAIT, and a burst of joins is exactly what
# triggers it. The gate is async (`asyncio.sleep`) and holds only its own
# per-account lock, so waiting never blocks other updates or accounts.
class EngineState:
    """Per-process engine state: join pacing and the sender-name cache.

    One object, created by the entry point and handed in explicitly: pacing and
    the cache only work while every caller shares the same instance.
    """

    def __init__(self) -> None:
        self.join_locks: dict = {}
        self.join_last: dict = {}
        self.sender_names: dict = {}


async def join_slot(reader: str, min_interval: float, *,
                    engine_state: EngineState) -> None:
    """Waits until this reader account may join a chat again (non-blocking)."""
    interval = float(min_interval or 0)
    if interval <= 0:
        return
    st = engine_state
    lock = st.join_locks.get(reader)
    if lock is None:
        lock = st.join_locks[reader] = asyncio.Lock()
    async with lock:
        wait = interval - (time.monotonic() - st.join_last.get(reader, 0.0))
        if wait > 0:
            await asyncio.sleep(wait)
        st.join_last[reader] = time.monotonic()


async def ensure_membership(entity, db, reader: str, max_joins_per_day: int,
                            client, invite_hash: str = None,
                            join_min_interval: float = 0.0, via: str = "",
                            *, engine_state: EngineState):
    """Ensure the given reader account is in the chat.

    Returns (join_state, detail) where join_state is one of
    'joined' | 'pending' | 'failed'. Never raises for expected Telegram
    outcomes; respects the per-reader daily join cap and the per-account
    spacing (`join_slot`) between joins. `invite_hash` joins a private chat by
    invite; without it a public channel/supergroup is joined via
    JoinChannelRequest. Membership is remembered for ever (state in
    `memberships`) and THIS path never removes it: only the outreach campaign
    leaves, and only a chat it refused on its own criteria
    (`service/outreach.py::leave_tick`).

    `via` names the caller for the log (`guest_add`, `reader_only`, `campaign`):
    the same function serves the guests' own adds and the campaign, and a line
    that cannot say WHICH flow it belongs to cannot be counted per flow.
    """
    started = time.monotonic()
    chat_id, username, title = _entity_fields(entity)

    def done(state, detail, step, wait_ms=None, why=None):
        """One line per call: where it ended, why, how long the slot held it."""
        ev(f"join via={via or '-'} reader={reader} chat={chat_id} state={state}"
           f" step={step}"
           + (f" wait_ms={wait_ms}" if wait_ms is not None else "")
           + f" why={why or why_code(detail)}"
           f" ms={int((time.monotonic() - started) * 1000)}")
        return state, detail

    if is_private_user(entity):
        # A personal conversation is not a chat: there is nothing to join and
        # no participant list to read. The caller (`ui._add_chat`) turns this
        # into «это личная переписка»; without the early exit the join request
        # for a User is a TypeError, not an answer.
        return done("failed", "private_chat", "private")

    if await _is_participant(client, entity):
        await db.upsert_membership(reader, chat_id, username=username,
                                   title=title, join_state="joined")
        return done("joined", None, "member")

    day = quota.day_key()
    if await db.count_joins_for_day(reader, day) >= int(max_joins_per_day):
        await db.upsert_membership(reader, chat_id, username=username,
                                   title=title, join_state="failed")
        return done("failed", "daily join cap reached", "budget")

    # Space joins of one account so a burst cannot trigger FLOOD_WAIT.
    slot_started = time.monotonic()
    await join_slot(reader, join_min_interval, engine_state=engine_state)
    waited = int((time.monotonic() - slot_started) * 1000)

    try:
        if invite_hash:
            await client(functions.messages.ImportChatInviteRequest(invite_hash))
        else:
            await client(functions.channels.JoinChannelRequest(channel=entity))
    except errors.UserAlreadyParticipantError:
        await db.upsert_membership(reader, chat_id, username=username,
                                   title=title, join_state="joined")
        # The detail stays None on purpose: this is «joined», and a caller that
        # saw the chat as unreachable must not start showing a reason.
        return done("joined", None, "join", wait_ms=waited,
                    why="already_member")
    except errors.InviteRequestSentError:
        await db.upsert_membership(reader, chat_id, username=username,
                                   title=title, join_state="pending")
        return done("pending", "join request sent for approval", "join",
                    wait_ms=waited)
    except errors.FloodWaitError as exc:
        detail = f"flood wait {exc.seconds}s"
    except errors.PeerFloodError:
        detail = ACCOUNT_RESTRICTED
    except errors.ChannelsTooMuchError:
        detail = "too many channels"
    except errors.ChannelPrivateError:
        detail = "chat is private / banned"
    except Exception as exc:
        detail = type(exc).__name__
    else:
        # The join itself succeeded: this is a NEW membership and the only
        # place a join is stamped (the per-reader daily cap counts these).
        await db.upsert_membership(reader, chat_id, username=username,
                                   title=title, join_state="joined",
                                   joined_at=join_stamp())
        return done("joined", None, "join", wait_ms=waited)

    await db.upsert_membership(reader, chat_id, username=username,
                               title=title, join_state="failed")
    return done("failed", detail, "join", wait_ms=waited)


async def join_by_invite(invite_hash: str, db, reader: str,
                         max_joins_per_day: int, client,
                         join_min_interval: float = 0.0, via: str = "",
                         *, engine_state: EngineState):
    """Join a private chat by invite; returns (entity, join_state, detail).

    The chat_id is only known after the join, so this carries the cap check,
    the per-account spacing (`join_slot`) and the membership write itself.
    Nothing here removes the membership; the campaign's `leave_tick` does, and
    only for a chat it refused itself. `via` names the caller for the log (see
    `ensure_membership`); the invite hash is never written there.
    """
    started = time.monotonic()
    chat_id = None

    def done(entity, state, detail, step, wait_ms=None):
        ev(f"join via={via or '-'} reader={reader} chat={chat_id or '-'}"
           f" state={state} step={step}"
           + (f" wait_ms={wait_ms}" if wait_ms is not None else "")
           + f" why={why_code(detail)}"
           f" ms={int((time.monotonic() - started) * 1000)}")
        return entity, state, detail

    day = quota.day_key()
    if await db.count_joins_for_day(reader, day) >= int(max_joins_per_day):
        return done(None, "failed", "daily join cap reached", "budget")

    slot_started = time.monotonic()
    await join_slot(reader, join_min_interval, engine_state=engine_state)
    waited = int((time.monotonic() - slot_started) * 1000)

    try:
        updates = await client(functions.messages.ImportChatInviteRequest(invite_hash))
    except errors.UserAlreadyParticipantError:
        entity, _already, _title = await resolve_invite(invite_hash, client)
        if entity is None:
            return done(None, "failed", "already a participant", "invite",
                        wait_ms=waited)
    except errors.InviteRequestSentError:
        return done(None, "pending", "join request sent for approval", "invite",
                    wait_ms=waited)
    except errors.FloodWaitError as exc:
        return done(None, "failed", f"flood wait {exc.seconds}s", "invite",
                    wait_ms=waited)
    except errors.PeerFloodError:
        return done(None, "failed", ACCOUNT_RESTRICTED, "invite",
                    wait_ms=waited)
    except errors.ChannelsTooMuchError:
        return done(None, "failed", "too many channels", "invite",
                    wait_ms=waited)
    except Exception as exc:
        return done(None, "failed", type(exc).__name__, "invite",
                    wait_ms=waited)
    else:
        chats = getattr(updates, "chats", None) or []
        if not chats:
            # Telegram took the import without an error but returned no chat:
            # the account is not inside. For a chat whose admins approve new
            # members this is what a REPEAT attempt looks like — the first one
            # raises InviteRequestSentError, and the request is then already in
            # the admins' queue. Calling that «failed» told the user «не
            # удалось» about a request the admins were already reviewing, and
            # sent him to press the link again. Told as pending instead: the
            # caller stores the link, the watcher (`membership._watch_invites`)
            # re-checks it and reports the approval — or gives up with
            # instructions after GIVE_UP_HOURS.
            return done(None, "pending", "join request sent for approval",
                        "invite", wait_ms=waited)
        entity = chats[0]

    chat_id, username, title = _entity_fields(entity)
    await db.upsert_membership(reader, chat_id, username=username, title=title,
                               join_state="joined", joined_at=join_stamp())
    return done(entity, "joined", None, "invite", wait_ms=waited)


async def run_summary(core, client, chat_name, chat_id, username, parsed,
                      publisher, role, excluded=None, priority=None,
                      usage_sink=None,
                      report_meta=None,
                      delivery='rich', post_to_source=False,
                      max_messages=None, reply_markup=None,
                      truncation_markup=None,
                      forum_topic_id=None,
                      min_messages=None, warn_few=False,
                      truncation_text=None,
                      resume_key=None, hold_truncation=False,
                      trim_reused=False,
                      empty_text=None) -> bool:
    """Runs main.run_analysis through the publisher seam with all stage-2 seams.

    `client` is the requester's reader account; role selects the model slot;
    excluded/priority are the sender-filter lists of THIS chat (per-chat DB
    filters); `delivery` is the owner's chosen report format
    ('telegraph' | 'rich' | 'html' | 'md').
    `post_to_source` tells the core the summary will also be copied into the
    source chat, so a rich run can prepare the .md report used as the fallback
    (the actual posting stays with the runner). `max_messages` caps the summary
    to the user's remaining message quota (None = unlimited): the core keeps the
    newest N of the collected messages. `reply_markup` (optional aiogram
    keyboard) puts the bot's «🏠 Домой» / «Назад» buttons under the finished
    summary. Returns True only on a full success (same contract as the core).
    `report_meta` (optional dict) collects the report's language for the caller
    (see main.detect_chat_lang): the header published into the source chat must
    be written in the language of that chat, and only the core sees the
    messages.
    `truncation_markup` (optional aiogram keyboard, or a factory taking the
    missing-message count) rides the core's quota note —
    the line saying the summary was cut to the remaining budget. A time period
    («12 часов») cannot be counted before the run, so for it that note is the
    first and only place where the user learns of the cut: the button belongs
    there.
    `truncation_text` (optional `fn(requested, kept) -> str`) is that note's
    ONLY wording: the caller keeps the sentence (its own screen asks with the
    same one, in the user's language). None — no note at all (the caller
    already asked, e.g. the send screen for a count request).
    `resume_key` + `hold_truncation` — the «hold before the model» path: with
    hold, a run whose period is bigger than the quota stops before the model,
    the collected messages stay under `resume_key`, and the caller asks the
    user. A later call with the SAME `resume_key` (and hold off) reuses the read
    instead of repeating it (see main.run_analysis).

    `forum_topic_id` reads ONE forum topic (the id of its root message) instead
    of the mixed feed; the core passes it to `main.collect_messages`.
    """
    result = await main.run_analysis(
        core=core,
        chat_id=chat_id,
        chat_name=chat_name or ("@" + username),
        username=username,
        hours=parsed.get("hours"),
        days=parsed.get("days"),
        limit=parsed.get("limit"),
        range_start=parsed.get("range_start"),
        range_end=parsed.get("range_end"),
        time_range_start=parsed.get("time_range_start"),
        time_range_end=parsed.get("time_range_end"),
        use_ai=True,
        post_to_source=post_to_source,
        post_as_telegram=False,
        publisher=publisher,
        usage_sink=usage_sink,
        report_meta=report_meta,
        client=client,
        excluded_users=excluded,
        priority_users=priority,
        role=role,
        delivery=delivery,
        max_messages=max_messages,
        reply_markup=reply_markup,
        truncation_markup=truncation_markup,
        forum_topic_id=forum_topic_id,
        min_messages=min_messages,
        warn_few=warn_few,
        truncation_text=truncation_text,
        resume_key=resume_key,
        hold_truncation=hold_truncation,
        trim_reused=trim_reused,
        empty_text=empty_text,
    )
    return result is True


async def send_rich(client, chat_id: int, html: str,
                    forum_topic_id: Optional[int] = None) -> Optional[int]:
    """Posts one rich message into a chat from the reader's own account.

    Rich messages (`messages.sendMessage` with the `rich_message` field,
    MTProto layer 227+) are available to user accounts as well as to bots —
    the service uses the Bot API method for the owner's DM and this one for the
    «publish to source» copy, which no bot can make (no bot is in those chats).

    A *user* account needs Premium: Telegram's rich-text editor is a Premium
    feature (the official announcement, July 2026), and the server is expected
    to refuse the send otherwise. The error is raised to the caller
    (`runner._publish_to_source`), which falls back to the .md report; nothing
    is swallowed here.

    Returns the id of the sent message when the server reports one: the
    publication health check reads the post back later (`service/publish.py`),
    and without the id a silent deletion by the chat's filter stays invisible.

    The peer goes through `resolve_by_id`: a StringSession keeps no entities on
    disk, so right after a restart a bare `get_input_entity(chat_id)` raises
    («Could not find the input entity») and the dialog pass has to warm the
    cache first.

    `forum_topic_id` posts into a forum topic: the topic's id is the id of its
    root message, and `messages.sendMessage` takes it as `reply_to_msg_id`
    (core.telegram.org/api/forum). «General» (id 1) is the ordinary send and
    keeps `reply_to` unset.
    """
    entity = await resolve_by_id(chat_id, client)
    peer = await client.get_input_entity(entity)
    reply_to = None
    if forum_topic_id and int(forum_topic_id) > 1:
        reply_to = tl_types.InputReplyToMessage(
            reply_to_msg_id=int(forum_topic_id))
    request = functions.messages.SendMessageRequest(
        peer=peer, message="",
        rich_message=tl_types.InputRichMessageHTML(html=html),
        reply_to=reply_to)
    updates = await client(request)
    return _sent_message_id(updates)


def _sent_message_id(updates) -> Optional[int]:
    """The id of the message an `updates` response reports, if it does.

    Telegram answers a send with either a full `Updates` (an
    `UpdateNewMessage` / `UpdateNewChannelMessage` carrying the message) or a
    short `UpdateShortSentMessage` (an id only). The id is what the later
    read-back needs, so it is not decoration.
    """
    for update in getattr(updates, "updates", None) or ():
        message = getattr(update, "message", None)
        value = getattr(message, "id", 0)
        if value:
            return int(value)
    value = (getattr(updates, "id", 0)
             if type(updates).__name__ == "UpdateShortSentMessage" else 0)
    return int(value) if value else None


# How long the publishing account waits for the bot to answer its inline query.
# The bot lives in this very process (`service/ui.py`, `on_inline_query`), so an
# answer takes a second or two; the ceiling only keeps a silent bot from
# stalling a publication.
INLINE_ANSWER_WAIT_SEC = 20.0


async def send_inline(client, bot_username: str, chat_id: int, token: str,
                      forum_topic_id: Optional[int] = None) -> Optional[int]:
    """Posts the bot's inline result into a chat from the reader's own account.

    The reserve route (`BOT_PUBLISH_INLINE`, `service/inline_publish.py`): a user
    account cannot compose a rich message without Premium, but it can deliver
    one the bot composed — an inline result is sent AS this account, with a small
    «via @bot» mark and no «Forwarded from» header, which a forward always
    carries (`messages.forwardMessages`, even with `drop_author`: on 24.11.2026
    the server ignored that flag for rich messages and kept the author).

    `token` is the hand-off key the runner stored the text under; the bot serves
    it to this account only. Nothing here knows the text.

    Returns the id of the sent message when Telegram reports one: the
    publication health check reads the post back later (`service/publish.py`).
    Raises on any refusal — the caller falls back to composing the message with
    the account itself, then to the .md report.

    `forum_topic_id` posts into a forum topic, as in `send_rich`: the topic id is
    the id of its root message, and `sendInlineBotResult` takes it as
    `reply_to`.
    """
    entity = await resolve_by_id(chat_id, client)
    peer = await client.get_input_entity(entity)
    name = str(bot_username or "").strip()
    if not name:
        raise RuntimeError("inline publication: the bot's username is unknown")
    if not name.startswith("@"):
        name = "@" + name
    bot = await client.get_input_entity(name)
    results = await asyncio.wait_for(
        client(functions.messages.GetInlineBotResultsRequest(
            bot=bot, peer=peer, query=token, offset="")),
        timeout=INLINE_ANSWER_WAIT_SEC)
    answers = list(getattr(results, "results", None) or ())
    if not answers:
        raise RuntimeError("inline publication: the bot returned no result")
    reply_to = None
    if forum_topic_id and int(forum_topic_id) > 1:
        reply_to = tl_types.InputReplyToMessage(
            reply_to_msg_id=int(forum_topic_id))
    updates = await client(functions.messages.SendInlineBotResultRequest(
        peer=peer, query_id=int(results.query_id), id=answers[0].id,
        random_id=secrets.randbits(62), reply_to=reply_to))
    return _sent_message_id(updates)


# How many recent messages are scanned when a filter name is typed: enough to
# meet anyone who writes regularly, cheap enough to run on a tap (one request
# per hundred messages).
FILTER_SCAN_MESSAGES = 300

# A scan costs the reader account a few requests, and a user who mistyped a name
# types it again — the chat's senders do not change within minutes, so a good
# result is kept for a while. Keyed by (reader key, chat id); failures are not
# cached, a retry may well succeed.
_SENDER_NAMES_TTL = 600.0


async def chat_sender_names(client, entity, limit: int = FILTER_SCAN_MESSAGES,
                            cache_key=None, *, engine_state: EngineState):
    """Display names of the chat's recent senders, for filter typo checks.

    Why messages and not the member list: Telegram lets an ordinary member read
    the chat but not enumerate its members — `channels.getParticipants` answers
    «CHAT_ADMIN_REQUIRED: You must be an admin in this chat to do this» (see
    core.telegram.org/method/channels.getParticipants). A basic group's members
    do arrive with `messages.getFullChat`, but that covers only basic groups.

    The names come from `main.get_sender_name`, the very function the core
    compares a filter against, so a name that matches here matches the filter.

    Returns a set of names, or None when the check could not be made at all
    (no access, network, an empty chat): the caller then lets the name through
    instead of blocking a legitimate entry.
    """
    st = engine_state
    if cache_key is not None:
        cached = st.sender_names.get(cache_key)
        if cached and time.monotonic() - cached[0] < _SENDER_NAMES_TTL:
            return set(cached[1])
    names = set()
    scanned = 0
    try:
        async for message in client.iter_messages(entity, limit=int(limit)):
            scanned += 1
            sender = getattr(message, "sender", None)
            if sender is None:
                try:
                    sender = await message.get_sender()
                except Exception:
                    continue
            if sender is not None:
                names.add(main.get_sender_name(sender))
    except Exception as exc:
        ev(f"filter name scan failed: {type(exc).__name__}")
        return None
    ev(f"filter name scan done scanned={scanned} senders={len(names)}")
    if not names:
        return None
    if cache_key is not None:
        if len(st.sender_names) > 200:  # не растим память на весь процесс
            st.sender_names.clear()
        st.sender_names[cache_key] = (time.monotonic(), frozenset(names))
    return set(names)
