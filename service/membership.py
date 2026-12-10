"""Watching the joins that wait for a chat's admins.

A join request lives inside Telegram, in the admin queue of that chat: no API
answers «was my request approved?», and the bot is not in that chat to see it.
So the guest who added a chat reads «ожидает подключения» and nothing else — he
would learn about the approval only by pressing «саммари» again, and the chat
stayed marked ⏳ in his list meanwhile.

Two things look for the answer, and they are different in kind on purpose:

* the reader accounts' own update stream (`JoinWatcher`): the approval is a
  Telegram UPDATE TO THAT ACCOUNT, so a client subscribed to its own updates
  hears about it in seconds;
* the poll (`watch`): the same question asked on a growing delay — 1, 2, 4, 8,
  16, 32, 64 minutes, then every 64 minutes. It covers everything the stream
  does not: a client that could not be subscribed, an update kind this code does
  not recognize, a broadcast channel that joins silently.

The update is only a HINT — it names the chat to look at, never that the join
went through — so a hint that never arrives costs the poll delay and never a
wrong state; the poll is not switched off. Both paths read the CHAT itself
(`engine.check_membership`) when its id is known, or the invite LINK
(`engine.check_invite`) when the id is not known yet (the link turned into a
request, so Telegram never told us which chat it is), and both settle a row
through the same functions, where only the first write wins — so a race between
them ends in one message, not two.

Waiting is capped at `GIVE_UP_HOURS`: Telegram never says «your request was
declined», so a request nobody answered looks exactly like one nobody has seen
yet, and polling cannot go on forever. When the cap is reached the service stops
asking, forgets the pending state (the chat stays in the owner's list, marked as
«reader is not in it») and tells the owner once, so the wait ends with an
instruction instead of silence. A fresh attempt starts a fresh cap.

A link is dropped under the same rules; on top of that a dead link (revoked,
invalid) is dropped at once, because retrying cannot succeed and the hash is a
live key to that chat.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from service import alerts, engine, guest_talk, i18n, ops
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
# The «we stopped waiting» line carries the instruction button, and `runner`
# builds it for the run path too (`ui` also uses it): one definition, one
# callback. `runner` does not import this module, so there is no cycle.
from service.runner import connect_help_kb
from telethon import events, utils
from telethon.tl import types as tl_types

# Delay after the Nth re-check: the first attempt is due immediately (the row is
# written with `next_check_at = NULL`), then this sequence, then 64 forever.
CHECK_DELAYS_MIN = (1, 2, 4, 8, 16, 32, 64)

# How often the watcher wakes up to look for due rows. It is a database poll
# (no network), so a minute keeps the schedule accurate without cost.
TICK_SEC = 60

# After this long, waiting for a chat's admins is pointless: stop asking and say
# so once. Two days, because Telegram does not expire join requests and nobody
# answers at the weekend — a request sent on Friday evening must survive it —
# while a longer window only keeps a stale ⏳ and spends requests on a chat where
# nobody is going to answer. A new attempt (the owner adds the chat again)
# starts a new window.
GIVE_UP_HOURS = 48

# A FAILED connect is re-checked on a slower, growing delay (minutes): the
# account may simply have hit Telegram's join limit, and the owner may also
# bring the shared reader in by hand — an action the service cannot watch. The
# sequence then holds at the last value; there is no give-up, because the
# owner's own entry can happen days later. Only a participation CHECK is
# retried: the account is never re-joined from here.
FAILED_CHECK_DELAYS_MIN = (5, 15, 30, 60, 120, 240)

# How many failed connects one pass may probe. Each is a request by the shared
# guest account, so a backlog must not turn a wake-up into a burst.
FAILED_RETRY_PER_PASS = 10

# Reasons a re-check can change: Telegram's join limit, the account being
# restricted, a network hiccup. A dead end — a bad reference, a chat that is
# closed to the account, a spent daily budget — is not retried: checking cannot
# change it, and a request spent on it is a request wasted.
_TRANSIENT_FAILURE_RE = re.compile(r"^flood wait\b")
_TRANSIENT_FAILURE_EXACT = (engine.ACCOUNT_RESTRICTED, "too many channels")
_TRANSIENT_ERROR_NAMES = frozenset({
    "TimeoutError", "ConnectionError", "ConnectionResetError", "OSError",
    "NetworkError", "IncompleteReadError", "ServerError"})


def check_delay_minutes(checks_done: int) -> int:
    """Minutes until the next re-check after `checks_done` attempts (0 = now)."""
    if checks_done <= 0:
        return 0
    return CHECK_DELAYS_MIN[min(checks_done - 1, len(CHECK_DELAYS_MIN) - 1)]


def failed_check_delay_minutes(checks_done: int) -> int:
    """Minutes until the next re-check of a FAILED connect (`checks_done` done).

    `checks_done=0` is the fresh failure: the first look waits
    `FAILED_CHECK_DELAYS_MIN[0]`. The sequence then grows and holds at its last
    value (`FAILED_CHECK_DELAYS_MIN[-1]`).
    """
    return FAILED_CHECK_DELAYS_MIN[min(max(checks_done, 0),
                                       len(FAILED_CHECK_DELAYS_MIN) - 1)]


def _retryable_failure(reason) -> bool:
    """True when a re-check can still change this failure's outcome.

    A transient refusal (a join limit, a restricted account, a network hiccup)
    may pass on its own or after the owner brings the account in by hand; a
    permanent one (a bad reference, a private chat) cannot be helped by looking
    again. The stored value is the short reason `engine.ensure_membership`
    writes, not a sentence.
    """
    text = str(reason or "").strip()
    if not text:
        return False
    if text in _TRANSIENT_FAILURE_EXACT or _TRANSIENT_FAILURE_RE.match(text):
        return True
    return text in _TRANSIENT_ERROR_NAMES


def _at(minutes: int) -> str:
    """ISO timestamp `minutes` from now (same format as `db._utcnow_iso`)."""
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(
        microsecond=0).isoformat()


def _waited_too_long(stamp: str, now: datetime = None) -> bool:
    """True when the pending state started longer than `GIVE_UP_HOURS` ago.

    An empty stamp means «unknown» (a row written before this column existed) —
    the watcher stamps it on the first re-check, so such a row is never given up
    on the spot.
    """
    if not stamp:
        return False
    try:
        started = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return True  # unreadable stamp: do not keep polling forever
    return (now or datetime.now(timezone.utc)) - started > timedelta(
        hours=GIVE_UP_HOURS)


def _label(row) -> str:
    """The chat as the user knows it: title, else @username, else its id."""
    return (row["title"]
            or ("@" + row["username"] if row["username"] else str(row["chat_id"])))


def _chat_link(row) -> Optional[str]:
    """A `t.me` link to the chat, when it has a public username.

    A private chat has no address a client can open from a message: an invite
    link is the only way in and it is not kept after the join, and `t.me/c/...`
    needs a message id and a membership. So a private chat keeps a plain title.
    """
    username = (row["username"] or "").strip().lstrip("@")
    return f"https://t.me/{username}" if username else None


def _is_panel(row) -> bool:
    """True for the panel's own «чат для гостей» (no personal list row)."""
    try:
        return (row["via"] or "") == "panel"
    except (IndexError, KeyError):
        return False


# Updates that can mean «OUR account is inside a chat it waited for».
#
# Every entry is about US, never about somebody else joining — that is the whole
# point of the list. Telegram delivers them to the account whose membership
# changed: the chat's own service message, and the participant updates of a
# basic group (`updateChatParticipantAdd`, the user-facing one; the newer
# `updateChatParticipant` is documented as «can only be received by bots») or of
# a member-hidden channel (`updateChannelParticipant`). A broadcast channel has
# no such signal at all: joining it is silent.
#
# The list is deliberately NARROW, because every update of every account passes
# through the handler: a plain message, a member list, another member's join —
# none of that says anything about our own wait.
_HINT_MESSAGE_UPDATES = (tl_types.UpdateNewMessage,
                         tl_types.UpdateNewChannelMessage)
_HINT_JOIN_ACTIONS = (tl_types.MessageActionChatJoinedByLink,
                      tl_types.MessageActionChatJoinedByRequest,
                      tl_types.MessageActionChatJoinedViaCommunity)


def join_hint(update, me_id) -> tuple:
    """Chats (Telethon peer ids) an update hints OUR account is inside now.

    Pure, and exact: a hint is produced only for an event that names us. The
    caller still asks Telegram whether we really are a participant — the update
    is a hint, never the verdict.
    """
    if isinstance(update, _HINT_MESSAGE_UPDATES):
        message = update.message
        if not isinstance(message, tl_types.MessageService):
            return ()
        action = message.action
        if isinstance(action, tl_types.MessageActionChatAddUser):
            # An admin (or a link) added us: the message NAMES the users added.
            if not me_id or me_id not in (action.users or ()):
                return ()
        elif isinstance(action, _HINT_JOIN_ACTIONS):
            # `messageActionChatJoinedByLink` (we joined by an invite link) and
            # `messageActionChatJoinedByRequest` (an admin accepted us — the
            # approval this watcher exists for). Both constructors carry NO
            # fields, so the only identity in the message is its sender: with no
            # sender, or with somebody else as the sender, this is not our news.
            # A sender-less service message is a channel's own post or an
            # anonymous admin, while our own join always names us — so the rule
            # is exact, not a guess (checked 10.12.2026, core.telegram.org/type/
            # MessageAction).
            if not me_id or message.sender_id != me_id:
                return ()
        else:
            return ()
        peer = message.peer_id
    elif isinstance(update, tl_types.UpdateChannelParticipant):
        # A supergroup's participant changed: only OUR own change is a hint.
        if not me_id or update.user_id != me_id or not update.new_participant:
            return ()
        peer = tl_types.PeerChannel(update.channel_id)
    elif isinstance(update, tl_types.UpdateChatParticipantAdd):
        # A basic group gained a member: ours or somebody else's.
        if not me_id or update.user_id != me_id:
            return ()
        peer = tl_types.PeerChat(update.chat_id)
    else:
        return ()
    try:
        return (utils.get_peer_id(peer),)
    except (TypeError, ValueError):
        return ()


class JoinWatcher:
    """The reader accounts' own update stream: hear an approval at once.

    Telegram pushes the approval to the account it happened to, so subscribing
    turns «wait until the next poll» into seconds. The handler is deliberately
    thin: an update is a HINT that names a chat, the database answers whether
    that chat is one we are waiting for, and the settling itself is the very
    same code the poll runs — so both paths agree on what a settled row looks
    like.

    Nothing is remembered between updates, on purpose. A hint is a JOIN — a chat
    the account is already in gained a member, which is a handful of events a
    day even for a busy account — and the lookup one costs is a primary-key
    read. A cached set of «what we wait for» would save those reads and could
    LOSE an approval: a chat added a second ago and approved a second later is
    unknown to a stale set, and no second update comes to correct it.

    `attach` subscribes one client; a client that cannot be subscribed is not an
    error (a stand-in without an update loop, an exotic object), because the
    poll finds the same approval anyway.
    """

    def __init__(self, ops_channel, alert_service, cfg, db, readers, bot) -> None:
        self._ops = ops_channel
        self._alerts = alert_service
        self._cfg = cfg
        self._db = db
        self._readers = readers
        self._bot = bot
        self._me_id = {}              # reader key -> its Telegram user id

    def attach(self, reader_key: str, client, me_id) -> bool:
        """Subscribes one reader client to its own updates.

        False means «not subscribed» — the caller logs the count, and the poll
        stays the path for that account.
        """
        self._me_id[reader_key] = int(me_id) if me_id else None
        try:
            client.add_event_handler(self._handler(reader_key), events.Raw())
        except Exception as exc:                # noqa: BLE001
            ev(f"join watch: reader={reader_key} not subscribed "
               f"({type(exc).__name__}) — the poll covers it")
            return False
        return True

    def attach_all(self, clients: dict, me_ids: dict) -> int:
        """Subscribes every reader that can be; returns how many were."""
        clients = clients or {}
        attached = 0
        for reader_key, client in clients.items():
            if self.attach(reader_key, client, (me_ids or {}).get(reader_key)):
                attached += 1
        ev(f"join watch: {attached}/{len(clients)} reader account(s) subscribed "
           f"to their own updates")
        return attached

    def _handler(self, reader_key: str):
        async def on_update(update) -> None:
            try:
                await self.on_update(reader_key, update)
            except Exception as exc:            # noqa: BLE001
                # Never let an exception reach the client's update loop: the
                # poll is untouched by this path, and one bad update must not
                # cost the account its stream.
                ev(f"join watch: update failed reader={reader_key} "
                   f"({type(exc).__name__})")
        return on_update

    async def on_update(self, reader_key: str, update) -> int:
        """One update: check what it names, right now. Returns how many owners
        were told. Public for the tests — the client itself calls `attach`.

        One line per hint goes to the log (`state=…`): it is the meter for «how
        often does this happen at all», and the only way to see that Telegram
        really sends the approval to the account (the poll would hide the
        difference).
        """
        hints = join_hint(update, self._me_id.get(reader_key))
        if not hints:
            return 0
        client = self._readers.get(reader_key)
        told = 0
        unknown = False
        for chat_id in hints:
            row = await self._db.get_membership(reader_key, chat_id)
            state = row["join_state"] if row is not None else "none"
            ev(f"join watch: hint reader={reader_key} chat_id={chat_id} "
               f"state={state}")
            if row is None:
                unknown = True      # a chat we know nothing about — maybe a link
                continue
            if state != "pending":
                continue            # not a wait of ours, or settled a moment ago
            told += await _check_pending(self._ops, self._cfg, self._db, client,
                                         row, self._bot)
        # We already know that chat, so no waiting LINK can be the answer to this
        # update: a link is the only handle on a chat whose id Telegram never
        # told us, and such a chat is exactly the one we hold NO row for. The
        # check itself is a tiny read; the request inside it happens only while
        # a link is really waiting.
        if unknown:
            for row in await self._db.list_pending_invites(reader=reader_key):
                told += await _check_invite(self._ops, self._alerts, self._cfg,
                                            self._db, client, row, self._bot)
        return told


async def watch(ops_channel, alert_service, cfg, db, readers, bot) -> int:
    """One pass over everything that is due; returns how many owners were told.

    Never raises: an item that cannot be checked right now (reader session gone,
    Telegram hiccup) is checked on the next pass — the state is unchanged and the
    schedule moves on.
    """
    told = await _watch_memberships(ops_channel, cfg, db, readers, bot)
    told += await _watch_invites(ops_channel, alert_service, cfg, db, readers, bot)
    told += await _watch_failed(ops_channel, cfg, db, readers, bot)
    return told


async def _watch_memberships(ops_channel, cfg, db, readers, bot) -> int:
    """Pending memberships of a KNOWN chat: look at participation."""
    told = 0
    for row in await db.due_memberships():
        client = readers.get(row["reader"]) if readers else None
        if client is None:
            continue
        told += await _check_pending(ops_channel, cfg, db, client, row, bot)
    return told


async def _check_pending(ops_channel, cfg, db, client, row, bot) -> int:
    """One pending membership: ask whether the account is in yet, then settle.

    Shared by the poll (`watch`, over every due row) and the update stream
    (`JoinWatcher`, over the one chat an update named), so both end in the same
    message — and the row itself decides who sends it: `claim_pending_membership`
    flips `pending` to `joined` once, and the slower caller finds it settled and
    stays silent. Returns how many owners were told.

    Never raises: a check that cannot be made right now (session gone, Telegram
    hiccup) leaves the row as it is, and the next look covers it.
    """
    reader_key = row["reader"]
    try:
        joined = await engine.check_membership(client, row["chat_id"],
                                               row["username"])
    except Exception as exc:
        ev(f"membership watch: check failed reader={reader_key} "
           f"chat_id={row['chat_id']} ({type(exc).__name__})")
        joined = False
    if joined:
        if not await db.claim_pending_membership(reader_key, row["chat_id"],
                                                 engine.join_stamp()):
            return 0        # already settled by the other path a moment ago
        # A personal add that waited for the admins is done: the row leaves
        # the admin panel's guest list by itself (service/db.py::guest_joins).
        try:
            await db.settle_guest_joins("joined", reader=reader_key,
                                        chat_id=row["chat_id"])
        except Exception as exc:
            ev(f"guest join settle failed chat_id={row['chat_id']} "
               f"({type(exc).__name__})")
        label = _label(row)
        ev(f"membership approved reader={reader_key} chat_id={row['chat_id']}")
        return await _announce_owners(ops_channel, cfg, db, bot, reader_key,
                                      row["chat_id"], label, link=_chat_link(row))
    if _waited_too_long(row["pending_since"]):
        # Checked first, given up after: the approval may have landed in the
        # last minutes, and one request is cheaper than losing the news.
        if await db.drop_pending_membership(reader_key, row["chat_id"]):
            try:
                await db.settle_guest_joins("gave_up", reader=reader_key,
                                            chat_id=row["chat_id"])
            except Exception as exc:
                ev(f"guest join settle failed chat_id={row['chat_id']} "
                   f"({type(exc).__name__})")
            label = _label(row)
            ev(f"membership give up reader={reader_key} chat_id={row['chat_id']}")
            return await _announce_owners(ops_channel, cfg, db, bot, reader_key,
                                          row["chat_id"], label,
                                          key="chat.gave_up",
                                          kind="chat_timeout",
                                          link=_chat_link(row))
        return 0
    attempts = int(row["attempts"] or 0) + 1
    await db.mark_membership_checked(reader_key, row["chat_id"], attempts,
                                     _at(check_delay_minutes(attempts)),
                                     pending_since=_at(0))
    return 0


async def _watch_invites(ops_channel, alert_service, cfg, db, readers, bot) -> int:
    """Pending invites: the chat id is unknown, so the LINK is the check."""
    told = 0
    for row in await db.due_pending_invites():
        client = readers.get(row["reader"]) if readers else None
        if client is None:
            continue
        told += await _check_invite(ops_channel, alert_service, cfg, db, client,
                                    row, bot)
    return told


async def _check_invite(ops_channel, alert_service, cfg, db, client, row, bot) -> int:
    """One pending invite link: ask Telegram what is behind it, then settle.

    Shared by the poll and the update stream. The invite ROW is the token that
    picks the single announcer (`delete_pending_invite`): both paths may find
    the same link approved at the same second, and the writes above the token
    (membership, chat row) are idempotent. Returns how many owners were told.
    """
    try:
        found = await engine.check_invite(row["invite_hash"], client)
    except engine.ChatResolveError as exc:
        # Dead link: retrying cannot succeed, and the hash is a live key —
        # drop it now rather than keep it until the TTL.
        ev(f"membership watch: invite dropped id={row['id']} ({exc})")
        await db.delete_pending_invite(row["id"])
        await _guest_dead_invite(ops_channel, alert_service, cfg, db, bot, row, exc)
        return 0
    except Exception as exc:
        ev(f"membership watch: invite check failed id={row['id']} "
           f"({type(exc).__name__})")
        found = None
    if found is None:
        if not _waited_too_long(row["created_at"]):
            attempts = int(row["attempts"] or 0) + 1
            await db.mark_invite_checked(row["id"], attempts,
                                         _at(check_delay_minutes(attempts)))
            return 0
        # The wait is over: the hash is a live key, keeping it while
        # polling anyway would make no sense, and the owner is told
        # once — a dead end should end with an instruction.
        ev(f"membership give up invite id={row['id']}")
        await db.delete_pending_invite(row["id"])
        try:
            await db.settle_guest_joins(
                "gave_up", owner_id=row["owner_id"],
                reader=row["reader"], ref=f"+{row['invite_hash']}")
        except Exception as exc:
            ev(f"guest join settle failed invite id={row['id']} "
               f"({type(exc).__name__})")
        panel = _is_panel(row)
        if await _announce(
                ops_channel, cfg, db, bot, row["owner_id"], None, None, "invite",
                key=("guest.panel_gave_up_unknown" if panel
                     else "chat.gave_up_unknown"),
                kind="chat_timeout",
                extra={"hours": GIVE_UP_HOURS} if panel else None,
                # No chat id: an unresolved invite is never a campaign
                # chat, so this line belongs to «Гости».
                chat_id=None):
            return 1
        return 0
    chat_id, title, username = found
    await db.upsert_membership(row["reader"], chat_id, username=username,
                               title=title, join_state="joined",
                               joined_at=engine.join_stamp())
    # The chat row could not be written when the id was unknown; the owner
    # asked for this chat, so it belongs in his list now — unless the link
    # came from the panel's «чат для гостей»: that chat is connected for
    # the shared reader, not added to the presser's personal list.
    panel = _is_panel(row)
    row_id = None if panel else await db.add_chat(
        row["owner_id"], chat_id, username, reader=row["reader"])
    label = title or ("@" + username if username else str(chat_id))
    if not await db.delete_pending_invite(row["id"]):
        # The other path settled this link first: the rows above are its own
        # writes too, and the news is its to send.
        return 0
    ev(f"membership approved via invite owner={row['owner_id']} "
       f"chat_id={chat_id} via={'panel' if panel else 'guest'}")
    try:
        await db.settle_guest_joins("joined", owner_id=row["owner_id"],
                                    reader=row["reader"],
                                    ref=f"+{row['invite_hash']}")
    except Exception as exc:
        ev(f"guest join settle failed invite id={row['id']} "
           f"({type(exc).__name__})")
    if await _announce(ops_channel, cfg, db, bot, row["owner_id"], row_id, label,
                       "invite", key=("guest.panel_approved" if panel
                                      else "chat.approved")):
        return 1
    return 0


async def _watch_failed(ops_channel, cfg, db, readers, bot) -> int:
    """Re-check a FAILED connect: the account may be inside the chat by now.

    A failure is final for the ADD path (nothing waits for it), but not for
    reality: Telegram's join limit passes, and the OWNER may bring the shared
    reader into the chat by hand — an action the service cannot watch. So this
    pass looks at failed personal adds as well, on a slower growing delay
    (`FAILED_CHECK_DELAYS_MIN`), and checks only PARTICIPATION
    (`engine.check_membership`). The account is never re-joined from here, so a
    chat that is really closed to it cannot be made worse and no join budget is
    spent.

    The first look is SCHEDULED, not immediate: a fresh failure is usually
    Telegram's own pause, and asking again within the same minute wastes a
    request. A row written before this pass has no schedule yet
    (`next_check_at = NULL`), so it is stamped here.

    Returns how many owners were told the connect went through.
    """
    told = 0
    seen = set()
    probed = 0
    for row in await db.list_failed_guest_joins():
        reader_key = row["reader"]
        chat_id = int(row["chat_id"])
        key = (reader_key, chat_id)
        if key in seen:                       # one probe serves every attempt
            continue
        seen.add(key)
        if not _retryable_failure(row["reason"]):
            continue
        membership = await db.get_membership(reader_key, chat_id)
        if membership is None or membership["join_state"] != "failed":
            continue                          # settled elsewhere in the meantime
        due = membership["next_check_at"]
        if not due:
            await db.mark_membership_checked(
                reader_key, chat_id, 0, _at(failed_check_delay_minutes(0)))
            continue
        if due > _at(0):                      # not due yet
            continue
        client = readers.get(reader_key) if readers else None
        if client is None:
            continue
        if probed >= FAILED_RETRY_PER_PASS:
            break
        probed += 1
        joined = await _failed_participation(client, reader_key, chat_id,
                                             row["username"])
        if not joined:
            attempts = int(membership["attempts"] or 0) + 1
            await db.mark_membership_checked(
                reader_key, chat_id, attempts,
                _at(failed_check_delay_minutes(attempts)))
            continue
        told += await _recover_failed_join(ops_channel, cfg, db, bot, reader_key, chat_id,
                                           row)
    return told


async def _failed_participation(client, reader_key, chat_id, username) -> bool:
    """A participation probe that never raises: a hiccup is «not yet»."""
    try:
        return bool(await engine.check_membership(client, chat_id, username))
    except Exception as exc:                       # noqa: BLE001
        ev(f"failed join watch: check failed reader={reader_key} "
           f"chat_id={chat_id} ({type(exc).__name__})")
        return False


async def _recover_failed_join(ops_channel, cfg, db, bot, reader_key, chat_id, row) -> int:
    """Finish a connect the account turned out to be inside, and tell everyone.

    The account is already in the chat — by Telegram's own timing or by the
    owner's hand — so the connect is complete without a new join. Every failed
    attempt that named this chat becomes a success: the membership is joined,
    each requester gets his personal row back, the row leaves the panel's work
    list, and `_announce_owners` sends the same «подключён» message (and the
    button into the chat) the approval path sends.
    """
    username = row["username"] or None
    title = row["title"] or None
    label = _label(row)
    await db.upsert_membership(reader_key, chat_id, username=username,
                               title=title, join_state="joined",
                               joined_at=engine.join_stamp())
    # `reader` comes from each attempt, not from the membership: a guest with
    # his own reader account may have tried through another key.
    for attempt in await db.list_failed_guest_joins(reader=reader_key,
                                                    chat_id=chat_id):
        owner_id = int(attempt["owner_id"])
        await db.add_chat(owner_id, chat_id, username, reader=reader_key)
        await db.upsert_guest_join(owner_id, attempt["reader"], attempt["ref"],
                                   "joined", chat_id=chat_id,
                                   username=username, title=title,
                                   via=attempt["via"])
    ev(f"failed join recovered reader={reader_key} chat_id={chat_id}")
    return await _announce_owners(ops_channel, cfg, db, bot, reader_key, chat_id, label,
                                  key="chat.approved", kind="chat_joined",
                                  link=_chat_link(row))


async def _guest_dead_invite(ops_channel, alert_service, cfg, db, bot, row, exc) -> None:
    """A link died while its request waited: close the add and say so.

    Without this the panel kept the row «ждёт одобрения» for ever — the link is
    the only handle on that chat, so nothing would ever settle it — and nobody
    learned that the request can no longer be approved. It is the same dead end
    the add path reports at once (`service/ui.py::GUEST_ALERT_REASONS`), so it
    gets the same line in the owner's «Гости» topic.

    The person who added the chat is told as well, in his own DM: he is the one
    who can create a fresh link, the ops topic is not his to read, and the bot
    promised him an answer (`add.pending_unknown`). The chat's NAME comes from
    the link (`pending_invites.title`) — the id never arrived, and after the
    link dies the name is the only way to say WHICH chat this was.
    """
    ref = f"+{row['invite_hash']}"
    title = (row["title"] or "").strip()
    chat = f" (чат «{escape_html(title)}»)" if title else ""
    panel = _is_panel(row)
    reason = f"resolve:{getattr(exc, 'code', '') or 'invite_invalid'}"
    try:
        settled = await db.settle_guest_joins(
            "failed", reason=reason, owner_id=row["owner_id"],
            reader=row["reader"], ref=ref)
    except Exception as error:
        ev(f"guest join settle failed invite id={row['id']} "
           f"({type(error).__name__})")
        return
    if not settled or bot is None:
        return
    owner_id = int(row["owner_id"])
    account = escape_html(engine.reader_label(cfg, row["reader"]))
    who = (i18n.text("ru", "admin.guests_who_panel") if panel
           else await _guest_who(db, owner_id))
    # The alert channel as well: «Гости» is the work list the owner goes through
    # later, while a link that died mid-request is a decision he takes now — the
    # guest is stuck until a fresh link arrives (owner's rule, 28.11.2026). The
    # cooldown key is the link itself, so a retry of the same dead link does not
    # flood the channel.
    await alert_service.notify("join_failed", user_id=owner_id,
                        dedup_key=f"join:{row['reader']}:{ref}",
                        fields={"chat": title or ref, "reader": row["reader"],
                                "by": who, "reason": reason, "link": ""})
    if panel:
        await ops_channel.notify_guests(bot, cfg, i18n.text(
            "ru", "guest_alert.panel_dead_invite_wait",
            ref=escape_html(ref), chat=chat, account=account))
        return
    await ops_channel.notify_guests(bot, cfg, i18n.text(
        "ru", "guest_alert.dead_invite_wait", who=escape_html(who),
        ref=escape_html(ref), chat=chat, account=account))
    if cfg.is_admin(owner_id):
        return  # the ops line IS the owner's copy
    key = "chat.dead_invite_guest" if title else "chat.dead_invite_guest_unknown"
    text = await _text(db, owner_id, key, label=escape_html(title),
                       account=account)
    await guest_talk.to_guest(ops_channel, cfg, db, bot, owner_id, text,
                              connect_help_kb(chats=bool(title)))


async def _guest_who(db, owner_id) -> str:
    """Who tried: @username, else the name Telegram shows, else the id.

    Raw (not HTML-escaped): the caller escapes where the wording is HTML
    (`service/guest_talk.py::identity_for`).
    """
    return await guest_talk.identity_for(db, owner_id)


async def _announce_owners(ops_channel, cfg, db, bot, reader_key: str, chat_id: int,
                           label: str, key: str = "chat.approved",
                           kind: str = "chat_joined",
                           link: str = None) -> int:
    """Everyone whose reader is THIS account learns how the chat stands."""
    told = 0
    seen = set()
    for owner in await db.list_chat_owners(chat_id):
        owner_id = int(owner["owner_id"])
        # A row can belong to another reader account (an admin's own chat, a
        # personal reader): that chat was readable long ago or needs its own
        # account, so this verdict says nothing about it.
        if engine.reader_key(cfg, owner_id) != reader_key:
            continue
        seen.add(owner_id)
        if await _announce(ops_channel, cfg, db, bot, owner_id, int(owner["id"]), label,
                           reader_key, key=key, kind=kind, link=link,
                           chat_id=chat_id):
            told += 1
    # A chat connected through the panel's «чат для гостей» writes no `chats`
    # row at all, so the loop above knows nobody and the wait used to end in
    # silence (found 22.11.2026). The attempt itself is the record of who to
    # tell: `guest_joins` names the person who pressed (or the guest who added
    # the chat) and the shared account that could not join.
    for owner_id in await db.guest_join_owners(reader_key, int(chat_id)):
        if owner_id in seen:
            continue
        seen.add(owner_id)
        panel_key = ("guest.panel_approved" if kind == "chat_joined"
                     else "guest.panel_gave_up")
        if await _announce(ops_channel, cfg, db, bot, owner_id, None, label, reader_key,
                           key=panel_key, kind=kind, link=link,
                           extra={"hours": GIVE_UP_HOURS}, chat_id=chat_id):
            told += 1
    return told


async def _announce(ops_channel, cfg, db, bot, owner_id: int, row_id, label: str,
                    source: str, key: str = "chat.approved",
                    kind: str = "chat_joined", extra: dict = None,
                    link: str = None, chat_id: int = None) -> bool:
    """Sends one line about a chat's join; journaling is part of it.

    Good news carries the button into that chat's summary screen
    (`ui.cb_chat`) — the news costs one tap to act on. The «we stopped waiting»
    line carries the instruction instead (`runner.connect_help_kb`): that chat
    still cannot be read, so a summary button would only promise a refusal.

    `row_id` is that chat's `chats` row, and it is None for a chat connected
    through the panel's «чат для гостей» — there is no personal list row, so
    the button has nowhere to lead and the line goes without one. `extra` fills
    placeholders of the panel's own wordings (`{hours}`).
    `link` (a `t.me` address of a public chat) makes the chat's NAME in the line
    clickable: the owner reads a verdict about one chat among many and must be
    able to open that chat in one tap.

    `chat_id` decides WHICH topic a «we stopped waiting» line lands in: a chat
    of the CAMPAIGN is its routine and goes to «Проверка чатов» (a join request
    the admins never approved is the same kind of work as a captcha to pass),
    while a guest's own chat goes to «Гости» — that one may need a word with
    the person who added it (owner's rule, 24.11.2026).
    """
    if bot is None:
        return False
    values = {}
    if label:
        shown = escape_html(label)
        values["label"] = (f'<a href="{escape_html(link)}">{shown}</a>'
                           if link else shown)
    values.update(extra or {})
    # WHICH account this is about: «попробуйте подключить ещё раз» without it is
    # a puzzle — the owner had to guess between three accounts (24.11.2026).
    # `source` is the reader key that tried to join (or the account that owns
    # the chat), and the names are learned at startup.
    values["account"] = escape_html(engine.reader_label(cfg, source))
    text = await _text(db, owner_id, key, **values)
    if kind == "chat_timeout" and ops_channel.enabled():
        # «We stopped waiting» is a to-do, not news: the owner works through
        # such chats by hand, so the line goes to the ops group instead of his
        # DM (19.11.2026). A refusal from the ops side falls through to the DM
        # below — the news must never be lost because the group is
        # misconfigured.
        topic = "guests"
        text_for_ops = text
        if chat_id and await db.find_outreach_target(chat_id=int(chat_id)):
            # The campaign's own queue: routine, one line among many, and it
            # already stands in the report and the manual list. Its wording is
            # two lines — the chat and the account — because the guest's «try
            # again» advice is useless to the owner (29.11.2026).
            topic = "verify"
            text_for_ops = await _text(
                db, owner_id, "outreach.gave_up",
                label=values.get("label") or escape_html(label or "-"),
                account=values.get("account") or "")
        if await ops_channel.send(topic, text_for_ops, parse_mode="HTML"):
            await _journal(db, owner_id, kind, f"{label or '-'} ({source})")
            await _tell_guest(ops_channel, cfg, db, bot, owner_id, text)
            return True
    if kind == "chat_timeout" or row_id is None:
        markup = connect_help_kb() if kind == "chat_timeout" else None
    else:
        button = await _text(db, owner_id, "chat.summary_button")
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=button, callback_data=f"chat:{row_id}")]])
    if not await guest_talk.to_guest(ops_channel, cfg, db, bot, owner_id, text, markup):
        return False
    await _journal(db, owner_id, kind, f"{label or '-'} ({source})")
    return True


async def _tell_guest(ops_channel, cfg, db, bot, owner_id: int, text: str) -> None:
    """The same verdict to the person who added the chat, when that is a guest.

    A «we stopped waiting» line goes to the ops topic as the owner's to-do, but
    a guest cannot read that topic — and the bot promised him an answer
    (`add.pending`: «если не одобрят, тоже напишу»). Without this copy the wait
    ended in silence for the very person who pressed the button. The owner's
    own chats skip it: the ops line IS his copy.
    """
    if bot is None or cfg.is_admin(int(owner_id)):
        return
    await guest_talk.to_guest(ops_channel, cfg, db, bot, owner_id, text,
                              connect_help_kb())


async def _text(db, owner_id: int, key: str, **fmt) -> str:
    """The wording in the owner's language.

    A background task has no update, so there is no Telegram `language_code` to
    fall back on: the hand-picked language wins, otherwise the same default the
    scheduler's messages use (Russian), not the UI's English.
    """
    try:
        lang = await db.get_language(owner_id)
    except Exception:
        lang = None
    return i18n.text(lang, key, **fmt) if lang else t(key, **fmt)


async def _journal(db, owner_id: int, kind: str, detail: str) -> None:
    """Journal write that must never break the notification (see `_record`)."""
    try:
        await db.log_event(owner_id, kind, detail)
    except Exception as exc:
        ev(f"journal write failed kind={kind} ({type(exc).__name__})")