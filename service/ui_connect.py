"""Connect/join helpers and the topic chooser (from `service.ui`, step 5).

The «collecting» ping and the topic screens, the small formatting helpers of
the connect path (`_ms_since`, `_connect_ref`, `_log_detail`), reader resolution
and reuse verification, and the wording of a failed connect. Re-exported by
`service.ui`, so callers are unchanged.
"""

from __future__ import annotations

import asyncio
import time

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from service import engine, outreach, publish, refs
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.ui_chats import MENTION_PING_SEC, TOPIC_BUTTONS, _short_topic
from service.ui_flow import (JOIN_FAILURE_KEYS, _last_period, _screen_to)
from service.ui_keyboards import summary_period_kb
from service.ui_profile import is_novice
from service.uiformat import _chat_title_html, _row_field, question_button


async def _mention_ping(reader, chat_id: int, thread_id=None) -> None:
    """One «collecting» line from the reader account, removed a moment later."""
    reply_to = (int(thread_id)
                if thread_id and int(thread_id) > 1 else None)
    try:
        message = await reader.send_message(chat_id, t("mention.ping"),
                                            reply_to=reply_to, silent=True)
    except Exception as exc:                    # noqa: BLE001
        ev(f"mention ping failed chat_id={chat_id}: {type(exc).__name__}")
        return
    # Logged on success too: without it «the chat saw nothing» cannot be told
    # apart from «the line went out and lived a second» (23.11.2026, the owner
    # reported silence in a chat where nothing failed).
    ev(f"mention ping shown chat_id={chat_id} message={getattr(message, 'id', 0)}")
    try:
        await asyncio.sleep(MENTION_PING_SEC)
        await reader.delete_messages(chat_id, [message.id])
    except Exception as exc:                    # noqa: BLE001
        ev(f"mention ping not removed chat_id={chat_id}: "
           f"{type(exc).__name__}")


def _show_mention_ping(ui_state, reader, chat_id: int, thread_id=None) -> None:
    """Runs `_mention_ping` aside: the summary must not wait for the line."""
    task = asyncio.create_task(_mention_ping(reader, chat_id, thread_id))
    ui_state.ping_tasks.add(task)
    task.add_done_callback(ui_state.ping_tasks.discard)


async def _chat_topics(db, cfg, readers, chat_row) -> tuple:
    """Open topics of the chat, and a refusal key when there are none.

    Returns `(topics, None)` with `[{"id", "title"}]`, or `(None, key)` where
    `key` names the reason for the user: no reader account, an unreachable
    chat, a plain chat, a failed read.
    """
    key = (_row_field(chat_row, "reader")
           or engine.reader_key(cfg, int(chat_row["owner_id"])))
    client = (readers or {}).get(key)
    if client is None:
        return None, "topic.no_reader"
    entity, _ = await _resolve_shared_chat(chat_row["chat_id"],
                                           chat_row["username"], client)
    if entity is None:
        return None, "topic.no_chat"
    if not getattr(entity, "forum", False):
        return None, "topic.not_forum"
    try:
        raw = await outreach.forum_topic_list(
            client, entity, limit=outreach.FORUM_TOPICS_PAGE)
    except Exception as exc:
        ev(f"topic list failed chat_id={chat_row['chat_id']}: "
           f"{type(exc).__name__}")
        return None, "topic.no_topics"
    topics = []
    for item in raw:
        if type(item).__name__ == "ForumTopicDeleted":
            continue
        topic_id = int(getattr(item, "id", 0) or 0)
        # «General» (id 1) is the topic-less feed, and a closed one refuses the
        # post: neither can be served.
        if (topic_id <= 1 or getattr(item, "closed", False)
                or getattr(item, "hidden", False)):
            continue
        title = str(getattr(item, "title", "") or "").strip()
        topics.append({"id": topic_id, "title": title or f"#{topic_id}"})
    return topics, None


def _topics_kb(chat_row_id: int, topics, current, reason: str = None) -> InlineKeyboardMarkup:
    """The topic picker: every open topic, the current one ticked, «весь чат»."""
    rows = []
    if reason is None:
        for item in topics[:TOPIC_BUTTONS]:
            mark = "✅ " if current == item["id"] else ""
            rows.append([InlineKeyboardButton(
                text=mark + _short_topic(item["title"], 40),
                callback_data=f"topicset:{chat_row_id}:{item['id']}")])
    rows.append([InlineKeyboardButton(
        text=t("topic.whole_chat_choice", mark="✅ " if current is None else ""),
        callback_data=f"topicclr:{chat_row_id}")])
    # The topic is the one setting whose consequences are not obvious from the
    # screen: the help section is one tap away, and «Назад» returns HERE (the
    # callback reopens the topic picker, not the summary settings above it).
    rows.append([question_button("topic", f"topic:{chat_row_id}")])
    rows.append([InlineKeyboardButton(text=t("common.back"),
                                      callback_data=f"sumset:{chat_row_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _topics_text(chat_row, topics, current, reason: str = None,
                 note: str = None) -> str:
    """The picker's text: what is chosen now, and why a list is missing."""
    title = _chat_title_html(chat_row)
    if reason is not None:
        return t("topic.screen_title", title=title) + "\n\n" + t(reason)
    selected = next((item for item in topics if item["id"] == current), None)
    now = t("topic.whole_chat") if selected is None else escape_html(
        selected["title"])
    lines = [t("topic.screen_title", title=title), "",
             t("topic.current", topic=now), "", t("topic.pick_hint")]
    if len(topics) > TOPIC_BUTTONS:
        lines += ["", t("topic.truncated", shown=TOPIC_BUTTONS, total=len(topics))]
    if note:
        lines += ["", note]
    return "\n".join(lines)


async def _show_summary_menu(target, db, cfg, owner_id: int, chat_row) -> None:
    """Every chat tap lands here: periods, and history/settings once earned.

    The chat card that used to open first is gone — the summary is the reason
    the chat is in the list at all, so the send screen is one tap away. The
    membership state that card carried is already in the list's row marks
    (`_chat_mark`: ⏳ pending / ⚠️ no reader).

    `target` is a CallbackQuery when the chat was tapped in the list (the screen
    replaces that list) or a Message after the picker (a new screen is sent).

    A novice sees the periods only: history and per-chat settings are detours
    from the first result and come back after it (`is_novice`).
    """
    row = None
    try:
        row = await db.get_user(owner_id)
    except Exception as exc:
        ev(f"summary menu user lookup failed user_id={owner_id}: "
           f"{type(exc).__name__}")
    novice = is_novice(row, cfg.is_admin(owner_id))
    from service import ui_rag
    await _screen_to(
        target,
        (t("period.title_topic", title=_chat_title_html(chat_row),
           topic=escape_html(_row_field(chat_row, "topic_title")))
         if _row_field(chat_row, "topic_title")
         else t("period.title", title=_chat_title_html(chat_row))),
        summary_period_kb(chat_row["id"], await _last_period(db, owner_id),
                          novice=novice,
                          rag=ui_rag.rag_allowed(cfg, owner_id)))


def _ms_since(started: float) -> int:
    """Milliseconds since a `time.monotonic()` mark (elapsed time, not a clock)."""
    return int((time.monotonic() - started) * 1000)


def _connect_ref(ref, chat_id=None) -> str:
    """The reference as the log may carry it: an invite hash is NEVER written.

    The hash is a live key to a private chat (`docs/chat_select.md`), so the log
    names only the KIND there; a public name and a picker's id are harmless and
    are what makes a failure traceable.
    """
    if ref is not None and ref.kind == "username":
        return "@" + ref.value
    if ref is not None:
        return "invite"
    return f"id:{chat_id}" if chat_id is not None else "bad"


def _log_detail(value, limit: int = 120) -> str:
    """A one-line log field out of a free-form error text (never multi-line)."""
    text = " ".join(str(value or "").split())
    return text[:limit].replace('"', "'") if text else "-"


async def _resolve_shared_chat(chat_id, username, reader):
    """Resolve the numeric id the bot picker hands over, on the reader account.

    Telethon turns an id into an entity only from its peer cache, so the reader
    must already know the chat; a guest account that never entered a public
    chat fails with "Could not find the input entity". The picker also returns
    the public username (Bot API 7.0+), and a username resolves on any account
    and carries the access hash needed to join — so it is tried first.

    Both tries are logged as `connect step=resolve`: which one failed is the
    difference between «the chat does not exist» and «this account has no
    access to it», and that is what the guest connect path is analysed for.

    Returns (entity, None) or (None, last_error_text).
    """
    last = None
    if username:
        started = time.monotonic()
        try:
            entity = await engine.resolve_username(username, reader)
        except engine.ChatResolveError as exc:
            last = exc
            ev(f"connect step=resolve try=username ref=@{username} ok=0 "
               f"why={exc.code} ms={_ms_since(started)} "
               f"detail=\"{_log_detail(exc)}\"")
        else:
            ev(f"connect step=resolve try=username ref=@{username} ok=1 "
               f"ms={_ms_since(started)}")
            return entity, None
    started = time.monotonic()
    try:
        entity = await engine.resolve_by_id(chat_id, reader)
    except engine.ChatResolveError as exc:
        ev(f"connect step=resolve try=id ref=id:{chat_id} ok=0 why={exc.code} "
           f"ms={_ms_since(started)} detail=\"{_log_detail(last or exc)}\"")
        return None, str(exc if username is None else (last or exc))
    ev(f"connect step=resolve try=id ref=id:{chat_id} ok=1 "
       f"ms={_ms_since(started)}")
    return entity, None


async def follow_joined_reader(db, owner_id: int, chat_id: int,
                               previous: str, joined_reader: str,
                               joined: bool) -> bool:
    """Point the chat at the account that really joined it. True when pinned.

    The pin (`chats.reader`) is written once, on INSERT, because switching a
    running chat to another account would make its membership unusable. That
    rule has one exception: the old account is no longer inside (see
    `verify_reused_reader`), and then the pin must follow the account that
    joined — otherwise every run keeps reading with the old one and is refused
    (26.11.2026: the guest kept getting «нет доступа» after the reader left).
    """
    if not joined or not previous or previous == joined_reader:
        return False
    old = await db.get_membership(previous, chat_id)
    if old is not None and old["join_state"] == "joined":
        return False
    await db.pin_chat_reader(owner_id, chat_id, joined_reader)
    return True


async def verify_reused_reader(db, readers, chosen: str, fallback: str,
                               chat_id: int, username=None,
                               title=None, *, publish_cache) -> str:
    """The account picked for REUSE, verified against Telegram.

    `engine.pick_chat_reader` trusts the membership record, and the record can
    say «joined» about an account the owner walked out of — nothing has looked
    at that chat since. Re-adding the chat would then JOIN with exactly the
    account he promised to keep out (26.11.2026: the guest's «Добавить чат»
    would have put @campaignreader back into a chat its admins refused).

    One permissions request settles it. A «left» answer corrects the record and
    hands the chat to `fallback` — the guest reader, the account that never
    posts. `unknown` keeps the reuse: a hiccup must not move a chat to another
    account behind the owner's back.
    """
    if not chosen or chosen == fallback:
        return chosen
    client = (readers or {}).get(chosen)
    if client is None:
        return chosen
    status, note = await publish.can_write(client, int(chat_id), refresh=True,
                                           cache=publish_cache)
    if status != "left":
        return chosen
    await db.upsert_membership(
        chosen, int(chat_id), username=username, title=title,
        join_state="left" if note == "left" else "failed")
    ev(f"connect step=reuse reader={chosen} state={note or 'left'} "
       f"-> {fallback}")
    return fallback


async def _entity_on_reader(entity, client, chat_id=None):
    """The same chat as ANOTHER account sees it, or None.

    An access hash belongs to the account that resolved the entity: handing one
    reader's object to a second reader answers CHANNEL_INVALID. The membership
    probe reads that as «not a member», so the service spent a join on a chat
    the account was already in (29.11.2026, «Тотал Футбол»: the campaign
    account had posted a digest there four minutes earlier). Username first —
    one request, no dialog pass; the numeric id is the fallback.
    """
    name = (getattr(entity, "username", None) or "").strip().lstrip("@")
    try:
        if name:
            return await engine.resolve_username(name, client)
        if chat_id is not None:
            return await engine.resolve_by_id(int(chat_id), client)
    except engine.ChatResolveError:
        return None
    return None


def _record_kind(reader_only: bool) -> str:
    """Journal kind of an add: a personal list entry or a reader connection."""
    return "guest_chat" if reader_only else "add_chat"


def _guest_label(row) -> str:
    """The chat as the operator knows it: title, else @username, else the ref."""
    name = str(row["title"] or ("@" + row["username"] if row["username"]
                                else row["ref"]) or "")
    name = escape_html(name)
    return name if len(name) <= 48 else name[:47] + "..."


def _guest_link(row) -> str:
    """A link the operator can open himself: `t.me/name`, or the invite back."""
    ref = refs.parse_chat_ref(row["ref"] or "")
    if ref is None:
        return ""
    return (f"https://t.me/+{ref.value}" if ref.kind == "invite"
            else f"https://t.me/{ref.value}")


# The one way a failed connect stays in the panel only: the guest can fix it
# himself by sending another reference (a mistyped name, an unreadable link).
# Everything else — a chat the reader cannot open at all, a dead invite, a join
# the account was refused — is a dead end for him and a to-do for the owner, so
# it is pushed to «Гости» and to the alert channel (22.11.2026: a join
# refusal used to stay silent — the owner learned about it only by opening the
# panel, and for the panel's own «чат для гостей» not even that).
#
# `unresolved` joined this list on 11.12.2026, when the picker stopped hiding
# private chats: an id the reader cannot open is now the ORDINARY answer to a
# private pick, and the person is told the fix in the same message (send the
# invite link, `add.id_unresolved`). Pushing that to the owner would turn a
# step of the flow into a queue of «problems» — the row stays in the panel's
# list as the signal of what guests are trying to connect, the push does not
# happen. A public pick whose username failed is the same kind of fixable.
GUEST_SELF_FIXABLE = ("resolve:username_not_found", "resolve:username_invalid",
                      "bad_ref", "unresolved")


def guest_failure_needs_notice(state, reason, previous=None) -> bool:
    """True when this connect is a dead end the owner has not been told about.

    `previous` is the state the row had before this attempt (None for a new
    one): the same failure repeated on a second tap is not news, while a failure
    that follows a success is.
    """
    return (state == "failed" and previous != "failed"
            and str(reason or "") not in GUEST_SELF_FIXABLE)


def _join_why(detail) -> str:
    """A join refusal in the operator's words: a known code gets a phrase, an
    unknown one is printed as it came (an unmapped code must stay searchable)."""
    code = str(detail or "").strip()
    key = JOIN_FAILURE_KEYS.get(code)
    if code.startswith("flood wait"):
        return t("joinreason.flood")
    return t(key) if key else (code or t("joinreason.unknown"))


# Codes the connect path produces itself (they are not join refusals, but the
# same «why» slot of the owner's notice).
GUEST_WHY_KEYS = {
    "unresolved": "admin.guests_why_unresolved",
    "reader_unavailable": "admin.guests_why_reader",
}


def _guest_reason(state: str, reason) -> str:
    """Why a personal add did not work, in the operator's words.

    The stored value is a short reason, not a sentence: a known token becomes a
    phrase, and anything else is shown as it came (escaped, truncated) — an
    unknown failure must still be readable instead of being swallowed.
    """
    if state == "pending":
        return t("admin.guests_reason_pending")
    if state == "gave_up":
        return t("admin.guests_reason_gave_up")
    raw = str(reason or "").strip()
    for prefix, key in (("unresolved", "admin.guests_why_unresolved"),
                        ("reader_unavailable", "admin.guests_why_reader"),
                        ("resolve:username_not_found",
                         "admin.guests_why_not_found"),
                        ("resolve:username_invalid", "admin.guests_why_invalid"),
                        ("resolve:", "admin.guests_why_invite")):
        if raw.startswith(prefix):
            return t("admin.guests_reason_failed") + ": " + t(key)
    if raw:
        # A join refusal (`ensure_membership`'s own codes): a known one gets a
        # phrase, an unmapped one stays readable verbatim.
        return t("admin.guests_reason_failed") + ": " + escape_html(
            _join_why(raw)[:60])
    return t("admin.guests_reason_failed")
