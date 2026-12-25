"""Guest Mode handlers: a mention in a chat the bot is not a member of.

Extracted from `service.ui` (Task 8): the handler and its two helpers stay a
cohesive module; `service.ui` re-exports/registers them in the router.
"""

from __future__ import annotations

import sys
import time

from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup,
                           InlineQueryResultArticle, InputTextMessageContent,
                           Message)

import main
from service import engine, mention, quota, runner
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.ui_chats import GROUP_ANONYMOUS_BOT_ID, MENTION_COOLDOWN_SEC
from service.ui_connect import _show_mention_ping, verify_reused_reader
from service.uiformat import _row_field


def _facade_attr(name, default):
    """Resolve a collaborator through `service.ui` so existing patches work."""
    facade = sys.modules.get('service.ui')
    if facade is None:
        return default
    return getattr(facade, name, default)


def register_guest_handlers(router, *, cfg, db, readers, core, ops_channel,
                            publish_cache, inline_cache, alert_service,
                            runner_state, ui_state) -> None:
    # ── Guest Mode: a mention in a chat the bot is NOT a member of ────────
    async def _mention_answer(bot, message, text: str) -> None:
        """The ONE reply a guest mention is allowed (`answerGuestQuery`).

        It lands in the chat as the bot's own message, so it is a status line,
        not the digest: the digest is a report of many parts and belongs in the
        caller's DM (or in the chat as a publication).
        """
        query_id = getattr(message, "guest_query_id", None)
        if not query_id:
            return
        try:
            await bot.answer_guest_query(
                guest_query_id=str(query_id),
                result=InlineQueryResultArticle(
                    id="chat-sum",
                    title=(text or "ChatSum")[:60],
                    input_message_content=InputTextMessageContent(
                        message_text=text)))
        except Exception as exc:
            ev(f"mention answer failed: {type(exc).__name__}")

    async def _mention_chat_dm(bot, caller, chat) -> None:
        """Continue a «chat is not connected» mention in the caller's DM.

        The update already carries the chat id, title and @username, so the
        person does not have to find and name the same chat again. Only a
        registered caller can be written to: a bot cannot open a DM with a
        stranger who never pressed Start. A failed send is logged and ignored —
        the answer in the chat has already been given.
        """
        title = escape_html(getattr(chat, "title", "") or str(chat.id))
        public = (getattr(chat, "username", "") or "").lstrip("@")
        try:
            if public:
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=t("mention.chat_add"),
                        callback_data=f"madd:{int(chat.id)}:{public}")]])
                text = t("mention.chat_dm", chat=title)
            else:
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=t("mention.chat_link"),
                        callback_data=f"maddlink:{int(chat.id)}")]])
                text = t("mention.chat_dm_private", chat=title)
            await bot.send_message(caller.id, text, reply_markup=kb)
        except Exception as exc:
            ev(f"mention chat dm failed user_id={caller.id}: "
               f"{type(exc).__name__}")

    @router.guest_message()
    async def on_guest_message(message: Message, bot):
        """`@BotName 200` in someone's chat: run a summary for the caller.

        Guest Mode gives the chat, the forum topic and the caller without the bot
        joining anything. A chat the caller's reader account is already inside is
        added to his list on the spot; a mention never makes an account JOIN a
        chat on someone's word. `+` publishes the digest back into the chat, and
        only the service owner may publish from a reader account (same rule as
        the button).
        """
        caller = message.guest_bot_caller_user or message.from_user
        chat = message.chat
        if caller is None or chat is None:
            return
        if getattr(caller, "is_bot", False) or int(caller.id) == GROUP_ANONYMOUS_BOT_ID:
            # An anonymous group admin posts as Telegram's service account
            # (GroupAnonymousBot, 2000000011). There is no DM to open with it,
            # so a run would charge the message budget and deliver nothing. Say
            # whose name to use instead (01.12.2026).
            ev(f"mention anonymous user_id={caller.id} chat_id={chat.id}")
            await _mention_answer(
                bot, message,
                t("mention.anonymous", bot=cfg.bot_username or "..."))
            return
        # A guest update is evidence that the mention reached us at all: without
        # this line a refusal left no trace anywhere (23.11.2026 — the client was
        # opening inline mode instead, and the log could not tell).
        ev(f"guest message user_id={caller.id} chat_id={chat.id} "
           f"thread={getattr(message, 'message_thread_id', None) or '-'} "
           f"text_len={len(message.text or '')}")
        username = cfg.bot_username or "…"
        requested = mention.parse_query(message.text or "",
                                        cfg.bot_username or "")
        if requested is None:
            await _mention_answer(bot, message,
                                  t("mention.grammar", bot=username))
            return
        # A private conversation is not a chat: there is no participant list a
        # reader account could be in, and the service does not summarize one.
        # Saying «чат не подключён» here was wrong twice — the reason and the
        # probe behind it (a User entity used to raise TypeError in
        # `engine._is_participant`). The honest sentence is the same one the
        # add screen uses.
        if getattr(chat, "type", "") == "private" or int(chat.id) > 0:
            await _mention_answer(bot, message, t("add.private"))
            return
        row = await db.get_user(caller.id)
        if row is None:
            await _mention_answer(bot, message,
                                  t("mention.start_first", bot=username))
            return
        access = quota.access_verdict(row, cfg.is_admin(caller.id))
        if not access.allowed:
            await _mention_answer(
                bot, message,
                t("mention.blocked") if access.reason == "blocked"
                else t("mention.no_quota", bot=username))
            return
        now = time.monotonic()
        last = ui_state.mention_last.get(int(chat.id), 0.0)
        if now - last < MENTION_COOLDOWN_SEC:
            # Silent in the chat on purpose: a rate limited chat must not get
            # one more message per attempt — that is the noise this cooldown
            # exists to prevent. The log still keeps the dropped request, or a
            # second guest mentioning the bot in the same minute would vanish
            # without a trace (01.12.2026).
            ev(f"mention cooldown user_id={caller.id} chat_id={chat.id} "
               f"wait={int(MENTION_COOLDOWN_SEC - (now - last))}s")
            return
        ui_state.mention_last[int(chat.id)] = now
        chat_row_id = await db.chat_row_id(caller.id, chat.id)
        if chat_row_id is None:
            # Not in THIS caller's list. Any account the pool already has
            # inside is reused; the caller's own reader is preferred, so a
            # mention keeps the account the person already uses. One DB query
            # picks the candidate (`joined_readers`), then at most ONE
            # permissions request verifies the chosen one — never N checks for
            # N accounts. A mention never joins: a stale record means «no
            # reader», and `verify_reused_reader` corrects it for the next try.
            chosen = await engine.pick_chat_reader(
                cfg, db, chat.id, fallback="",
                available=set(readers or {}),
                prefer=engine.reader_key(cfg, caller.id))
            if chosen:
                chosen = await _facade_attr(
                    'verify_reused_reader', verify_reused_reader)(
                    db, readers, chosen, "", chat.id,
                    getattr(chat, "username", None),
                    getattr(chat, "title", None),
                    publish_cache=publish_cache)
            if not chosen:
                # No record to reuse: the caller's own account may still be
                # inside with nothing written down (23.11.2026: «чат не был
                # подключён, но я в нём состоял»). One live check, never a join.
                key = engine.reader_key(cfg, caller.id)
                client = (readers or {}).get(key)
                if client is not None:
                    try:
                        if await engine.check_membership(
                                client, chat.id,
                                getattr(chat, "username", None)):
                            chosen = key
                    except Exception:
                        chosen = ""
            if not chosen:
                await _mention_answer(bot, message,
                                      t("mention.no_chat", bot=username))
                # The caller already named the chat; the DM should remember it
                # while the intent is hot, not ask him to find it again.
                if await db.get_user(caller.id) is not None:
                    await _mention_chat_dm(bot, caller, chat)
                return
            chat_row_id = await db.ensure_chat_row(
                caller.id, chat.id, getattr(chat, "username", None), chosen)
            # The pin rides the new row; the membership row is written for the
            # CHOSEN account, so the next run asks the same one instead of
            # falling back to the caller's reader again.
            await db.upsert_membership(
                chosen, chat.id, username=getattr(chat, "username", None),
                title=getattr(chat, "title", None), join_state="joined")
            ev(f"mention chat added user_id={caller.id} chat_id={chat.id} "
               f"reader={chosen}")

        chat_row = await db.get_chat_for_owner_reader(
            chat_row_id, caller.id, engine.reader_key(cfg, caller.id))
        if chat_row is None:
            await _mention_answer(bot, message,
                                  t("mention.no_chat", bot=username))
            return

        # The topic of the mention wins over the chat's own pin: asking inside
        # «Руководители ПВЗ» is a deliberate choice, while the pin is the
        # chat's default. Outside a topic the pin stands.
        topic_id = _row_field(chat_row, "topic_id")
        topic_title = _row_field(chat_row, "topic_title")
        thread = getattr(message, "message_thread_id", None)
        if (getattr(message, "is_topic_message", False) and thread
                and int(thread) > 1):
            if int(thread) != topic_id:
                topic_id, topic_title = int(thread), None
        parsed = main.parse_chat_command_args("sum " + requested["code"])
        if parsed is None:
            await _mention_answer(bot, message,
                                  t("mention.grammar", bot=username))
            return
        wants_publish = bool(requested["publish"])
        publish = wants_publish and cfg.is_admin(caller.id)
        # The reader must be inside the chat; the base knows it, and the runner
        # re-checks. Saying «Собираю…» and refusing a second later in the DM is
        # a promise we cannot keep (23.11.2026, @example_phuket: the join request
        # had never been approved), so the chat gets the truth and the DM gets
        # the instruction the runner sends with it.
        reader_key = await engine.reader_for_chat(cfg, db, caller.id, chat.id)
        membership = await db.get_membership(reader_key, chat.id)
        joined = (membership is not None
                  and membership["join_state"] == "joined")
        if not joined:
            # The record can be stale: an account may have joined by hand, or a
            # join request may have been approved after the campaign gave up
            # (23.11.2026, @example_phuket: campaignreader was inside, the base said
            # «none»). A mention may CORRECT the record, never create a
            # membership — this is «am I inside?», not a join.
            client = (readers or {}).get(reader_key)
            if client is not None:
                try:
                    inside = await engine.check_membership(
                        client, chat.id, _row_field(chat_row, "username"))
                except Exception:
                    inside = False
                if inside:
                    await db.upsert_membership(
                        reader_key, chat.id,
                        username=_row_field(chat_row, "username"),
                        title=_row_field(chat_row, "title"),
                        join_state="joined")
                    ev(f"mention membership confirmed reader={reader_key} "
                       f"chat={chat.id}")
                    joined = True
        # A guest reply is a REAL message in that chat, and Telegram gives a
        # guest bot no way to remove it later: there is no delete method for a
        # guest/inline message (only `editMessageText` by `inline_message_id`),
        # and the bot is not a member there. So the chat gets no digest from
        # the bot: the digest goes to the DM, and with «+» it lands in the chat
        # as a publication from the reader account. What the chat does see is
        # the reader's one-second «collecting» line below (owner's rule,
        # 23.11.2026); only a request the user must act on is answered with a
        # guest reply.
        if not joined:
            await _mention_answer(bot, message, t("mention.not_joined"))
        else:
            # The chat sees a «collecting» line for a second — the only proof
            # that a mention does something, since the digest itself arrives in
            # the DM (owner's rule, 23.11.2026). From the reader account, which
            # is the member here; the bot cannot post in this chat at all.
            client = (readers or {}).get(reader_key)
            if client is not None:
                _show_mention_ping(ui_state, client, chat.id, topic_id)
        ev(f"mention run user_id={caller.id} chat_id={chat.id} "
           f"topic={topic_id or '-'} period={requested['code']} "
           f"publish={int(publish)} reader={reader_key} joined={int(joined)}")
        await runner.run_for_owner(core, ops_channel,
            alert_service, runner_state, cfg, db, bot, readers, caller.id, chat.id, parsed,
            origin="mention", publish=publish,
            forum_topic_id=topic_id, forum_topic_title=topic_title,
            publish_cache=publish_cache, inline_cache=inline_cache)
