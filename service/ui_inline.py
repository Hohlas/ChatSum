"""Inline-mode results: the digest catalog and the «отправить в чат» picker.

Extracted from `service.ui` (step 5). Re-imported by `service.ui`, so callers
are unchanged. Reply-keyboard constants of the share note live here too.
"""

from __future__ import annotations

import secrets
import time

from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup,
                           InlineQuery, InlineQueryResultArticle,
                           InlineQueryResultCachedDocument,
                           InputRichMessage, InputRichMessageContent,
                           InputTextMessageContent, SwitchInlineQueryChosenChat)

from service import engine, i18n, inline_publish, mention, runner
from service.i18n import t
from service.log import ev
from service.digest import _summary_markers
from service.htmlsafe import escape_html
from service.ui_flow import register_and_check
from service.uiformat import _fmt_ts, period_human, period_label

INLINE_ANSWER_LIMIT = 6
INLINE_RESULT_LIMIT = 20
INLINE_CACHE_SEC = 60
SHARE_NOTE_TTL_SEC = 600
SHARE_NOTE_MARK = " ~"


def _inline_chat_name(row) -> str:
    """A chat's name in the picker: title, else @username, else the id."""
    title = row["title"]
    if title:
        return str(title)
    username = row["member_username"] or row["chat_username"]
    return f"@{username}" if username else str(row["chat_id"])


def _inline_result(row, rich: bool = True, note: str = ""):
    """One inline result for a stored summary, or None when nothing is sendable.

    What goes out is the SAME content the owner got in the DM: one rich message
    rides as rich content (Bot API 10.2, `InputRichMessageContent`), the
    telegra.ph links go as text, and a FILE-format summary (html/md) goes as the
    document itself (`InlineQueryResultCachedDocument` over the `file_id` the
    bot received when it delivered it). A summary split into several rich parts
    cannot become one inline message, and sending a truncated tail silently is
    worse than saying so: the first part goes and the description names the
    rest (see `publisher.RICH_BYTES_LIMIT`). When the snapshot carries the
    single chat copy (`rich_source`), that copy goes: first part plus the bot
    signature and without the part number — the message that advertises the
    bot, which is the whole point of the 50% share.

    `rich=False` is the retry after a server that refused rich content in an
    inline result: the same digest goes as plain text (the first part, cut to
    Telegram's message length), or as the links when the run produced a
    telegra.ph page.

    `note` — the owner's own line for the header of THIS share (typed on the
    same screen as for the bot-side publication). It rides inside the result,
    because an inline message is composed by Telegram from what the bot
    returns: nothing else can be added to it (owner's rule, 23.11.2026).
    """
    payload = runner.payload_from_row(row)
    if not payload:
        return None
    note = " ".join(str(note or "").split())[:runner.NOTE_MAX_CHARS]
    parts = [part for part in payload.get("rich_parts") or [] if part]
    # What actually goes out: the single chat copy when the snapshot has one
    # (it carries the bot signature and no part number), else the first part.
    # The signature is the reason the share exists — it must ride the message
    # the chat receives, including this inline one (owner's decision, 21.11.2026).
    copy = payload.get("rich_source") or (parts[0] if parts else "")
    links = [link for link in payload.get("links") or [] if link]
    file_ids = [str(fid) for fid in payload.get("document_file_ids") or [] if fid]
    name = _inline_chat_name(row)
    date = _fmt_ts(row["created_at"])
    period = row["period"] or ""
    content = None
    description = ""
    if rich and len(parts) == 1:
        content = InputRichMessageContent(
            rich_message=InputRichMessage(
                html=(f"<p>{escape_html(note)}</p>\n{copy}" if note else copy)))
        description = t("inline.desc", date=date, period=period)
    elif links:
        body = "\n".join(f"• {link}" for link in links)
        head = f"{escape_html(note)}\n\n" if note else ""
        content = InputTextMessageContent(
            message_text=(f"📄 <b>{escape_html(name)}</b>\n{escape_html(date)}"
                          f"\n\n{head}{body}"),
            parse_mode="HTML")
        description = t("inline.desc_links", date=date, period=period,
                        count=len(links))
    elif rich and parts:
        content = InputRichMessageContent(
            rich_message=InputRichMessage(
                html=(f"<p>{escape_html(note)}</p>\n{copy}" if note else copy)))
        description = t("inline.desc_part", date=date, parts=len(parts))
    elif parts:
        # Plain-text retry: same first part, tags stripped, cut to a message.
        from service.publisher import _html_to_plain
        body = _html_to_plain(copy).strip()
        if len(body) > 3500:
            body = body[:3497] + "…"
        head = f"{note}\n\n" if note else ""
        content = InputTextMessageContent(
            message_text=f"📄 {name}\n{date}\n\n{head}{body}")
        description = t("inline.desc_part", date=date, parts=len(parts))
    if content is None:
        # A FILE-format digest (html/md) has neither text nor a link: it reached
        # the owner as a document, so the copy is that very document. Telegram
        # re-sends a stored file by `file_id` — the publisher keeps it for this.
        # A summary delivered before that id was stored has nothing to offer;
        # its picker entry stays empty (the manual forward still works).
        if not file_ids:
            return None
        return InlineQueryResultCachedDocument(
            id=str(int(row["id"])),
            title=name[:64],
            document_file_id=file_ids[0],
            description=t("inline.desc_file", date=date, period=period)[:128])
    return InlineQueryResultArticle(
        id=str(int(row["id"])),
        title=name[:64],
        description=description[:128],
        input_message_content=content)


def _inline_results(rows, query: str = "", rich: bool = True,
                    note: str = "", note_chat_id: int = 0) -> list:
    """The results of one inline query: matching rows first, newest first.

    A non-empty query (the share button prefills the chat's name) narrows the
    list. A query that matches nothing shows everything: a renamed chat or a
    mistyped letter must not leave the user with an empty picker.

    At most `INLINE_ANSWER_LIMIT` results, and only the FIRST of them heavy: a
    full rich digest is ~15 KB, and Telegram refused an answer of twenty such
    bodies outright («Entity too large», 23.11.2026 — the share then went out as
    a plain-text wall). The rest stay short text: they are alternatives in a
    picker, not posts.

    `note` (the owner's own line) rides only the summary of `note_chat_id`: a
    text typed for one chat must not appear in a share of another.
    """
    needle = (query or "").strip().casefold()

    def build(rows_subset, start_rich=False):
        results = []
        heavy = start_rich
        for row in rows_subset:
            row_note = (note if note_chat_id
                        and int(row["chat_id"]) == int(note_chat_id) else "")
            result = _inline_result(row, heavy, note=row_note)
            if result is None:
                continue
            results.append(result)
            heavy = False
        return results[:INLINE_ANSWER_LIMIT]

    matching = [row for row in rows
                if needle and needle in _inline_chat_name(row).casefold()]
    if matching:
        return build(matching, rich)
    return build(rows, rich)


def share_note_split(query: str) -> tuple:
    """`(name, token)` — the chat name and the note token hidden in the query.

    The token makes the query string differ from a note-less one, so a cached
    answer cannot carry the previous share's text (Bot API caches answers by
    query string).
    """
    text = query or ""
    if SHARE_NOTE_MARK not in text:
        return text, ""
    name, _, token = text.rpartition(SHARE_NOTE_MARK)
    token = token.strip()
    return name, (token if token.isalnum() else "")


def share_note_put(ui_state, user_id: int, chat_id: int, note: str,
                   summary_id: int = None) -> str:
    """Remembers the typed line; returns the token that carries it to the query.

    `summary_id` pins the share to one history record (the history button);
    without it the picker offers the chat's newest digest as before.
    """
    token = secrets.token_hex(6)
    ui_state.share_notes[token] = {
        "user_id": int(user_id), "chat_id": int(chat_id),
        "note": note,
        "summary_id": int(summary_id) if summary_id else None,
        "until": time.monotonic() + SHARE_NOTE_TTL_SEC}
    return token


def share_note_take_target(ui_state, token: str, user_id: int) -> tuple:
    """`(note, chat_id, summary_id)`: the share target, consumed once."""
    entry = ui_state.share_notes.pop(token, None) if token else None
    if not entry or entry["until"] < time.monotonic():
        return "", 0, 0
    if entry["user_id"] != int(user_id):
        return "", 0, 0
    return entry["note"], entry["chat_id"], int(entry.get("summary_id") or 0)


def share_note_take(ui_state, token: str, user_id: int) -> tuple:
    """`(note, chat_id)`: the typed line and its chat, consumed once."""
    note, chat_id, _summary_id = share_note_take_target(ui_state, token, user_id)
    return note, chat_id


def _share_pick_kb(chat_id: int, name: str, token: str = ""):
    """The «pick a chat» button: the only way to start an inline share.

    The token is the typed header line waiting for this share (see
    `share_note_put`); without it the query is the chat's name, exactly as
    before. It rides INSIDE the query string because an inline answer is built
    before the chat is known: the text can be attached to nothing else.
    """
    query = f"{name}{SHARE_NOTE_MARK}{token}" if token else str(name)
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=t("run.share_pick"),
            switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(
                query=query[:64], allow_group_chats=True,
                allow_channel_chats=True))]])


# The three ready commands the inline panel answers with when it opens with no
# text («@ChatSummariBot» typed into the field): a message that STARTS with the
# bot's username never reaches the bot — Telegram takes it as an inline query —
# so the panel is where the user lands by mistake, and the panel shows him the
# commands that DO work. The period goes BEFORE the mention: the sent message is
# then an ordinary mention (Guest Mode), not another inline query. One row per
# command, each sending exactly the text it shows.
INLINE_COMMAND_CODES = ("1d", "12h", "200")


def _inline_command_hint(code: str, bot_username: str) -> InlineQueryResultArticle:
    """One command the empty inline panel offers; tapping sends that command."""
    command = f"{code} @{bot_username}"
    return InlineQueryResultArticle(
        id=f"cmd-{code}",
        title=command[:64],
        description=t("inline.command_desc", period=period_human(code))[:128],
        input_message_content=InputTextMessageContent(message_text=command))


def _inline_command_hints(bot_username: str) -> list:
    """The three ready commands for an empty inline query (see the constant)."""
    return [_inline_command_hint(code, bot_username)
            for code in INLINE_COMMAND_CODES]


def _inline_period_hint(code: str, bot_username: str) -> InlineQueryResultArticle:
    """The one result that fixes «@bot 1d» — a mention typed into inline mode.

    Telegram opens inline mode when a message STARTS with a bot's username, so
    that gesture can only ever offer ready digests: a NEW summary needs the chat
    id, and an inline query carries none. The panel is where the user is looking
    when he makes the mistake, so the panel says what to do instead — in the
    SHORT form (`1d @bot`), where the mention is not the first word and the
    command therefore works. Its content repeats that text, so a tap is at worst
    a visible hint.
    """
    command = f"{code} @{bot_username}"
    return InlineQueryResultArticle(
        id="period-hint",
        title=t("inline.period_hint_title", period=period_human(code)),
        description=t("inline.period_hint_desc", command=command),
        input_message_content=InputTextMessageContent(message_text=command))


# ── the share bonus: proof that the digest really went into a chat ─────────
# Two proofs exist, and only these two:
#  * `inline` — Telegram's `chosen_inline_result` (the user picked our result
#    and sent it); it carries the user and the result id, never the chat, so the
#    chat is unknown and a day cap is the only anti-farm rule;
#  * `forward` — the reader account is IN the chat (it made the summary there),
#    so it can look at recent messages and find the copy posted by that user.
# A classical forward by hand leaves no update for the bot at all; that is why
# it needs the second, reader-side check.
SHARE_CHECK_COOLDOWN = 60.0
# The window of a verification grows: the newest 10 messages, then 20, then 40 —
# each step reads only what the previous one did not (see `_verify_forward`). An
# inline send reaches the chat a moment after the pick, so that path waits
# briefly before the first look; the manual check button is the retry for it.
# The horizon is deliberately short: the copy is a fresh message, and a wider
# window only spends history requests of the shared reader account.
# An inline send reaches the chat a moment after the pick: one brief wait.
SHARE_INLINE_DELAY = 1.5
# Safety cap for the digest's OPENING (`_summary_markers`): the header is cut by
# the template itself (up to the first topic spoiler), and this number only stops
# a template without a nested spoiler from turning a whole digest into a marker.
# Short on purpose: the label line («Саммари чата …») is enough to recognise the
# digest, and the fewer blocks the marker spans, the fewer chances the block
# reconstruction has to differ.

# The refund is NOT paid at the moment of the press: the copy must first stay
# in the chat for the hold period (`BOT_SHARE_HOLD_MINUTES`, a day). The point
# of a share is that the chat READ the digest, and a copy deleted an hour later
# spread nothing — while paying first and taking back later told the user about
# a debt he did not choose (owner's rule, 24.11.2026). The check costs one
# request by message id — the id was stored at the claim — and only a MISSING id
# triggers the full search (an owner may have deleted the old copy and posted a
# new one).
#
# A chat that cannot be read is never a reason to refuse money to the user: the
# attempt is repeated once, an hour later (`SHARE_RECHECK_RETRY_MINUTES`), and
# that second look is also the deadline — after an hour of failures the refund
# is paid without proof (owner's rule, 20.11/24.11.2026). A chat the reader
# cannot open is usually gone for good (kicked, deleted), so a shorter interval
# would only spend requests on an account that is the pipeline's bottleneck:
# four looks an hour change no verdict, one does.


def register_inline_handlers(router, *, cfg, db, alert_service, ui_state,
                             inline_cache) -> None:
    """Register the inline-query handler (share picker and publish token)."""
    # ── inline: «📤 Отправить саммари в чат» ────────────────────────────────────────
    @router.inline_query()
    async def on_inline_query(inline: InlineQuery, bot):
        """Отправка саммари в чат от имени самого пользователя (inline mode).

        Кнопка «📤 Отправить саммари в чат» под готовым саммари несёт
        `switch_inline_query_chosen_chat`: клиент спрашивает, в какой чат
        отправить, и запускает инлайн-запрос. Выбранный результат Telegram
        доставляет как СОБСТВЕННОЕ сообщение пользователя (с пометкой
        «via @bot») — в чате виден гость, а не аккаунт-читатель, и ни один наш
        аккаунт ничего не постит (docs/AlgDescription.md, «В чат от себя»).

        Отдаются только саммари самого спрашивающего, ответ помечен
        `is_personal=True`: чужое и закэшированное между пользователями сюда не
        попадает.
        """
        user = inline.from_user
        if user is None:
            await bot.answer_inline_query(inline.id, [], cache_time=5,
                                          is_personal=True)
            return
        if (inline.query or "").startswith(inline_publish.QUERY_PREFIX):
            # A PUBLICATION asking for its own text (reserve route, see
            # `service/inline_publish.py` and `BOT_PUBLISH_INLINE`): the runner
            # stored the exact text it would have posted, and the account will
            # send this result into the chat itself — so the post goes out from
            # the account with a «via @bot» mark and no «Forwarded from» header,
            # which no Premium is needed for. Only the publishing account is
            # answered; a stranger who types a token gets an empty picker.
            served = inline_cache.peek(inline.query, user.id)
            if not served:
                await bot.answer_inline_query(inline.id, [], cache_time=0,
                                              is_personal=True)
                return
            result = InlineQueryResultArticle(
                id="pub",
                title=(served["title"] or "…")[:64],
                input_message_content=InputRichMessageContent(
                    rich_message=InputRichMessage(html=served["html"])))
            await bot.answer_inline_query(inline.id, [result], cache_time=0,
                                          is_personal=True)
            return
        # «@bot» at the start of a message is intercepted by inline mode: the
        # panel opens (no chat id arrives, so nothing can run there) and shows
        # the three working commands; a period typed into it gets one hint in the
        # short form. The typed line for the header rides a token in the query
        # string; the rest of the query is the chat's name for the share picker.
        name, token = share_note_split(inline.query or "")
        if not (inline.query or "").strip():
            # The panel opened by typing «@ChatSummariBot» into the field: an
            # inline query carries no chat, so nothing can be summarized here.
            # Answer with the three commands that DO work (the period goes
            # before the mention, so the sent message reaches the bot) instead
            # of the digest list — that list is the share picker's job, and the
            # share button already opens it with the chat's name as the query.
            await bot.answer_inline_query(
                inline.id, _inline_command_hints(cfg.bot_username or "..."),
                cache_time=0, is_personal=True)
            return
        typed = mention.parse_query(name, cfg.bot_username or "")
        if typed is not None:
            await bot.answer_inline_query(
                inline.id,
                [_inline_period_hint(typed["code"], cfg.bot_username or "…")],
                cache_time=0, is_personal=True)
            return
        row, _, may_enter, _ = await register_and_check(alert_service, db, cfg, user)
        if not may_enter:
            await bot.answer_inline_query(inline.id, [], cache_time=5,
                                          is_personal=True)
            return
        reader_key = engine.reader_key(cfg, user.id)
        note, note_chat, note_summary = share_note_take_target(
            ui_state, token, user.id)
        if note_summary:
            specific = await db.get_inline_summary(note_summary, user.id,
                                                   reader_key)
            rows = [specific] if specific is not None else []
        else:
            rows = await db.list_inline_summaries(
                user.id, reader_key, INLINE_RESULT_LIMIT)
        results = _inline_results(rows, name, note=note,
                                  note_chat_id=note_chat)
        ev(f"inline query user_id={user.id} query={name[:60]!r} "
           f"results={len(results)}")
        try:
            await bot.answer_inline_query(inline.id, results,
                                          cache_time=(0 if note
                                                      else INLINE_CACHE_SEC),
                                          is_personal=True)
        except Exception as exc:
            # A server or client that refuses rich content inside an inline
            # result must not leave the user with an empty picker: the same
            # digest goes as plain text (or as its links), once.
            ev(f"inline share rich refused: {type(exc).__name__}")
            try:
                await bot.answer_inline_query(
                    inline.id, _inline_results(rows, name, rich=False,
                                               note=note,
                                               note_chat_id=note_chat),
                    cache_time=INLINE_CACHE_SEC, is_personal=True)
            except Exception as again:
                ev(f"inline share failed: {type(again).__name__}")
