"""Chat list, history and sample screens (from `service.ui`, step 5).

Re-imported by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

import os
import json

from aiogram.types import (FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, InputRichMessage)

from service import i18n, runner
from service.log import ev
from service.i18n import t
from service.digest import _summary_markers
from service.htmlsafe import escape_html
from service.uiformat import (_chat_title, _chat_title_html, _short_label,
                              period_human, period_label, _row_field, _fmt_ts)
from service.ui_keyboards import chat_picker_kb, menu_reply_kb, question_button
from service.ui_const import HISTORY_PAGE, RECENT_LIMIT

def _join_mark(state) -> str:
    """How the chats list marks the account's place in the chat.

    ❌ is the red cross the owner asked for (26.11.2026): the account is out of
    the chat — he walked out himself or was thrown out — so a summary there is
    impossible until he connects the chat again. ⚠️ is «cannot tell» (a join
    that failed for a transient reason), ⏳ a request the admins must approve.
    """
    if state == "joined":
        return "✅"
    if state == "pending":
        return "⏳"
    if state == "left":
        return "❌"
    return "⚠️"


def _chat_mark(row) -> str:
    """Leading icon of a chats-list row.

    A membership problem wins (no reader in the chat — no summary at all);
    otherwise 🔥 tells the owner the chat has summaries it has not opened yet
    (a word would be clearer, but the leading slot already means "state", and
    the legend under the list explains the icon).
    A chat that is joined and read up gets no icon: a permanent ✅ carried no
    information once every chat was joined.
    """
    state = row["join_state"] if "join_state" in _row_keys(row) else None
    if state != "joined":
        return _join_mark(state)
    return "🔥" if ("has_new" in _row_keys(row) and row["has_new"]) else ""


def _row_keys(row) -> tuple:
    return row.keys() if hasattr(row, "keys") else ()


def _join_label(state) -> str:
    key = {"joined": "join.joined", "pending": "join.pending",
           "failed": "join.failed", "left": "join.left",
           None: "join.none"}.get(state)
    return t(key) if key else (state or "?")


async def _chat_list_view(db, user, reader: str, note: str = None) -> tuple:
    """The «Мои чаты» screen: the owner's chats plus «добавить»/«домой».

    The last row carries «❔» (the «Добавление чата» help section, returning to
    this very screen) left of «🏠 Домой».

    `note` is a one-line outcome ("Удалено.") shown above the list when the
    screen is where an action lands — the user stays in the list instead of
    getting a bare confirmation with no buttons.
    """
    def _with_note(text: str) -> str:
        return f"{note}\n\n{text}" if note else text

    # The first screen a novice lands on: it carries the «❔» help button
    # besides «Домой» (same last-row shape as the schedules screen), so the
    # answer to «что это за экран и как добавить чат» is one tap away.
    tail = [question_button("addchat", "menu:chats"),
            InlineKeyboardButton(text=t("common.back_menu"),
                                 callback_data="menu:main")]
    chats = await db.list_chats(user.id, reader)
    if not chats:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t("chats.add"), callback_data="chat:add")],
            tail,
        ])
        return _with_note(t("chats.empty")), kb
    rows = []
    has_new = False
    has_pending = False
    has_warn = False
    has_gone = False
    for chat in chats:
        mark = _chat_mark(chat)
        has_new = has_new or mark == "🔥"
        has_pending = has_pending or mark == "⏳"
        has_warn = has_warn or mark == "⚠️"
        has_gone = has_gone or mark == "❌"
        label = f"{mark} {_chat_title(chat)}" if mark else _chat_title(chat)
        rows.append([InlineKeyboardButton(text=label,
                                          callback_data=f"chat:{chat['id']}")])
    rows.append([InlineKeyboardButton(text=t("chats.add"), callback_data="chat:add")])
    rows.append(tail)
    text = t("chats.pick")
    if has_new:
        text += "\n\n" + t("chats.new")
    if has_pending:
        # ⏳ had no legend: a chat whose join request still waits for the admins
        # looked connected (it is in the list, and that is all a novice reads),
        # and the first summary then refused for a reason he was never told
        # (10.12.2026). The mark is named in plain words here.
        text += "\n\n" + t("chats.pending")
    if has_warn:
        # A bare ⚠️ says nothing to a novice: the legend names it in plain
        # words, and «вступление не подтверждено» is what the state really is.
        text += "\n\n" + t("chats.warn")
    if has_gone:
        # The red cross: the account is out of the chat, and the owner asked
        # for that to be visible in the list itself (26.11.2026).
        text += "\n\n" + t("chats.gone")
    return _with_note(text), InlineKeyboardMarkup(inline_keyboard=rows)


def _history_mark(item) -> str:
    """Иконка записи истории: чем откроется её содержимое (см. `_send_history_item`).

    «💬» — в записи сохранена rich-копия саммари: нажатие присылает её заново.
    Иконка решает, что важнее: у rich-записи на диске тоже лежит файл отчёта
    (копия для истории), но нажатие отдаёт rich-копию, а не файл.
    """
    if (runner.payload_from_row(item) or {}).get("rich_parts"):
        return "💬"
    if item["links"]:
        return "🔗"
    if item["file_path"]:
        return "📄"
    return "•"


# The sample digest shipped with the code: a real summary of a public chat the
# service posts into (open entry, no captcha). A static asset on purpose — a
# sample must not change under a guest, and refreshing it would cost a model
# run nobody asked for.
SAMPLE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "assets", "sample_summary.json")


async def _recent_view(db, owner_id: int) -> tuple:
    """«🕓 Последние саммари»: the newest summaries across all chats.

    The newest is the BOTTOM summary button (thumb reach), old ones drop off the
    top at `RECENT_LIMIT`. A press sends a copy (`cb_recent_summary`) and leaves
    this screen in place, so the next entry is one tap away. The list is built
    on demand, so it is always current — no stored message to keep in sync.
    """
    rows = await db.recent_summaries(owner_id, RECENT_LIMIT)
    # The sample is PINNED above the list: it is the one entry that is always
    # there, so a guest can come back to it and a novice who has just opened it
    # sees the full menu with the same entry in place.
    buttons = [[InlineKeyboardButton(text=t("sample.button"),
                                     callback_data="rec:sample")]]
    buttons += [
        [InlineKeyboardButton(
            text=f"{_fmt_ts(row['created_at'])} · {_short_label(row['title'])}",
            callback_data=f"rec:{row['row_id']}:{row['summary_id']}")]
        for row in reversed(rows)
    ]
    buttons.append([InlineKeyboardButton(text=t("common.back_menu"),
                                         callback_data="menu:main")])
    if not rows:
        return t("recent.empty"), InlineKeyboardMarkup(inline_keyboard=buttons)
    return t("recent.hint"), InlineKeyboardMarkup(inline_keyboard=buttons)


async def _history_view(db, user, chat_row, page: int = 0) -> tuple:
    """«История саммари»: the owner's past summaries of one chat, newest first.

    Returns (text, keyboard); entries are buttons (a long list scrolls page by
    page), each opening the stored rich copy of the summary or, when there is
    none, its delivered links / report file (see `_send_history_item`).
    """
    total = await db.count_summaries(user.id, chat_row["chat_id"])
    page = max(0, int(page))
    if total and page * HISTORY_PAGE >= total:
        page = (total - 1) // HISTORY_PAGE
    items = await db.list_summaries(user.id, chat_row["chat_id"],
                                    limit=HISTORY_PAGE, offset=page * HISTORY_PAGE)
    # The title goes into the message body only (the buttons below carry dates).
    title = _chat_title_html(chat_row)
    rows = []
    for item in items:
        mark = _history_mark(item)
        rows.append([InlineKeyboardButton(
            text=f"{mark} {_fmt_ts(item['created_at'])} · {period_human(item['period'])}",
            callback_data=f"hists:{chat_row['id']}:{page}:{item['id']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            text=t("hist.newer"), callback_data=f"hist:{chat_row['id']}:{page - 1}"))
    if page * HISTORY_PAGE + len(items) < total:
        nav.append(InlineKeyboardButton(
            text=t("hist.older"), callback_data=f"hist:{chat_row['id']}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=t("common.back"),
                                      callback_data=f"chat:{chat_row['id']}")])
    if not total:
        return (t("hist.empty", title=title),
                InlineKeyboardMarkup(inline_keyboard=rows))
    first = page * HISTORY_PAGE + 1
    last = page * HISTORY_PAGE + len(items)
    return (t("hist.page", title=title, first=first, last=last, total=total),
            InlineKeyboardMarkup(inline_keyboard=rows))


async def _resend_rich(bot, chat_id: int, parts: list, reply_markup=None) -> int:
    """Присылает сохранённые rich-сообщения копией; возвращает, сколько ушло.

    Части берутся из снимка истории как есть: пересборки здесь нет. Отсутствие
    метода у клиента или отказ сервера останавливают цикл — вызывающий тогда
    откатывается к файлу отчёта, но только если не ушла НИ ОДНА часть: половина
    копии плюс файл удвоили бы одно и то же саммари в чате.
    """
    if not hasattr(bot, "send_rich_message"):
        return 0
    sent = 0
    for index, part in enumerate(parts):
        extra = ({"reply_markup": reply_markup}
                 if reply_markup is not None and index == len(parts) - 1 else {})
        try:
            await bot.send_rich_message(chat_id, InputRichMessage(html=part),
                                        **extra)
        except Exception as exc:
            ev(f"history rich resend failed chat_id={chat_id}: {type(exc).__name__}")
            break
        sent += 1
    return sent


async def _send_history_item(message, bot, owner_id: int, chat_row,
                             summary, back_cb: str = "menu:recent",
                             share: str = None, admin: bool = False,
                             refund_percent: int = 0,
                             rag: bool = False) -> None:
    """Sends one stored summary: its rich copy, else its links and report file.

    Саммари в формате rich живёт в чате сообщением, и история хранит именно
    его (`pub_payload.rich_parts` — тот же снимок, что «Опубликовать» постит в
    исходный чат). Нажатие присылает эти части заново: Bot API не умеет
    переходить к уже отправленному сообщению, поэтому показать саммари в том же
    виде можно только копией.

    Записи без такого снимка (другой формат доставки или строка старше снимка)
    открываются как раньше: карточка со ссылками telegra.ph и файл отчёта. У
    rich-записи карточки нет: копия приходит сама, а дата и период и так стоят
    на кнопке записи в списке; карточка остаётся только тем случаям, когда
    копия не ушла и показать больше нечего.

    `back_cb` is where «⬅️ Назад» returns: the caller knows the origin — the
    recent list (`menu:recent`) or the chat's history page (`hist:<row>:<page>`).
    """
    links = [url for url in (summary["links"] or "").split("\n") if url]
    payload = runner.payload_from_row(summary) or {}
    rich_parts = [part for part in (payload.get("rich_parts") or []) if part]
    path = summary["file_path"]
    file_exists = bool(path) and os.path.exists(path)
    lines = [t("hist.item_title", title=_chat_title_html(chat_row)),
             t("hist.item_meta", ts=_fmt_ts(summary['created_at']),
               period=period_human(summary['period']))]
    if links:
        lines.append("")
        lines.append(t("hist.link_many") if len(links) > 1 else t("hist.link_one"))
        lines.extend(links)
    if not links and not file_exists and not rich_parts:
        lines.append("")
        lines.append(t("hist.item_gone"))
    # The action buttons reuse the fresh-summary screens, but pin the chosen
    # record: pubask/shareask carry `:<summary_id>` so an old digest publishes
    # or shares itself, not the chat's newest one. They need a stored payload;
    # an old row without one has nothing to send and keeps only the exits.
    rows = []
    if rag:
        rows.append([InlineKeyboardButton(
            text=t("menu.rag"),
            callback_data=f"rag:askchat:{int(chat_row['id'])}")])
    if payload and (admin or max(0, min(100, int(refund_percent or 0))) > 0) \
            and share is not None:
        rows.append([InlineKeyboardButton(
            text=t("run.share"),
            callback_data=f"shareask:{int(chat_row['chat_id'])}:"
                          f"{int(summary['id'])}")])
    if payload and admin:
        rows.append([InlineKeyboardButton(
            text=t("run.publish"),
            callback_data=f"pubask:{int(chat_row['chat_id'])}:"
                          f"{int(summary['id'])}")])
    # Two ways out under a sent summary: «🏠 Домой» to the main menu (the
    # standard escape from any screen) and «⬅️ Назад» to where the summary was
    # opened from — the recent list or the chat's history. Home sits on the
    # LEFT: the first button in a row is the left one.
    rows.append([
        InlineKeyboardButton(text=t("common.back_menu"),
                             callback_data="menu:main"),
        InlineKeyboardButton(text=t("common.back"),
                             callback_data=back_cb)])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    # The rich copy comes on its own: the entry button already carries the date
    # and the period, so a card above the copy would only repeat them. The card
    # stays for what it is for — the links, the «nothing kept» line and the way
    # back when there is no copy to show.
    sent = (await _resend_rich(bot, owner_id, rich_parts, kb)
            if rich_parts else 0)
    if rich_parts and sent == len(rich_parts):
        return
    await message.answer("\n".join(lines), reply_markup=kb)
    if sent:
        # A cut-short copy is already in the chat: the card brings the way back,
        # the file would be the same summary a second time.
        return
    if file_exists:
        try:
            await bot.send_document(owner_id, FSInputFile(path),
                                    caption=t("common.report_file"))
        except Exception as exc:
            ev(f"history file send failed: {type(exc).__name__}")


def _chat_settings_kb(chat_row_id: int, topic_title: str = None,
                      rag_admin: bool = False) -> InlineKeyboardMarkup:
    """«Настройки саммари» одного чата: удалить, расписание, формат, приоритет.

    Одна дверь для редких действий: они не заслоняют частый выбор периода на
    экране отправки. «Удалить» стоит первым — единственное необратимое
    действие, его не задевают тапом по самой нижней кнопке («Назад» — там).
    Публикация живёт не здесь: у плановых саммари — в меню расписания, у
    разовых — кнопкой под готовым саммари.
    """
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("card.delete_chat"),
                              callback_data=f"chat:del:{chat_row_id}")],
        # The forum topic is a property of the chat, like its format: one
        # setting answers «what exactly is a summary of this chat about».
        [InlineKeyboardButton(
            text=t("topic.button",
                   topic=(_short_topic(topic_title) if topic_title
                          else t("topic.whole_chat"))),
            callback_data=f"topic:{chat_row_id}")],
        [InlineKeyboardButton(text=t("card.schedule"),
                              callback_data=f"chatsch:{chat_row_id}")],
        # «Формат саммари» is duplicated here for convenience: it is the same
        # owner-wide setting as in «Настройки», only «Назад» returns to this
        # chat's settings menu.
        [InlineKeyboardButton(text=t("settings.format"),
                              callback_data=f"set:format:sumset:{chat_row_id}")],
        # «Приоритет сообщений» is per chat now: its two lists belong to this chat.
        [InlineKeyboardButton(text=t("settings.priority"),
                              callback_data=f"chatprio:{chat_row_id}")],
        *([[InlineKeyboardButton(text=t("rag.index_button"),
                                 callback_data=f"rag:index:{chat_row_id}")]]
          if rag_admin else []),
        [InlineKeyboardButton(text=t("common.back"),
                              callback_data=f"chat:{chat_row_id}")],
    ])


def _short_topic(title: str, limit: int = 26) -> str:
    """The topic name as a button label: one line, no runaway width."""
    text = " ".join(str(title or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


# A forum holds separate conversations; a digest of the mixed feed mixes them.
# The list comes from the reader account (Bot API cannot list forum topics at
# all) and is ordered by the topics' own last message, so the busiest come
# first. The cap keeps one screen a keyboard, not a directory.
TOPIC_BUTTONS = 30

# One mention per chat per this many seconds. A mention is answered in the chat
# itself and costs the caller's messages and the reader account's requests, so a
# big group must not be able to turn every mention into a run: a cooldown is per
# CHAT, because one person speaking for everyone is the real abuse here.
MENTION_COOLDOWN_SEC = 60

# Telegram's service account for anonymous group admins. A mention from it is
# not a person: there is no DM to deliver a summary to, and registering it as a
# user only creates a row that can never be served (audit, 01.12.2026).
GROUP_ANONYMOUS_BOT_ID = 2000000011

# A mention otherwise leaves no trace in the chat: the digest goes to the
# caller's DM, and a status line that stayed for ever was worse than none
# (23.11.2026). Owner's rule (23.11.2026): the READER account shows a short line
# and removes it a moment later, so the chat sees a reaction and keeps no
# litter. Sent SILENT — a notification for a line about to vanish is worse than
# no line at all. A user account may delete its own message within 48 hours; a
# refusal (slow mode, a read-only chat, a lost membership) costs nothing,
# because Telegram rejects the SEND itself and the chat's budget is untouched.
MENTION_PING_SEC = 3.0


def sample_summary(ui_state) -> dict:
    """The shipped sample (rich parts + source), or {} when it is missing."""
    if not ui_state.sample_loaded:
        try:
            with open(SAMPLE_FILE, encoding="utf-8") as fh:
                ui_state.sample = json.load(fh)
        except Exception as exc:
            ev(f"sample summary unavailable: {type(exc).__name__}")
            ui_state.sample = {}
        ui_state.sample_loaded = True
    return ui_state.sample


async def _show_sample(ui_state, db, bot, user_id: int) -> bool:
    """Sends the sample digest with its hint; True when a part went out.

    The hint above the digest is the reading key: the text is collapsed under
    spoilers, and the author's name inside a quote is the link to the source
    message. A successful view marks the sample as seen — that is what opens
    the full menu (`menu_minimal`).
    """
    sample = sample_summary(ui_state)
    parts = [part for part in (sample.get("rich_parts") or []) if part]
    if not parts:
        await bot.send_message(user_id, t("sample.unavailable"))
        return False
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t("common.back_menu"),
                             callback_data="menu:main"),
        InlineKeyboardButton(text=t("menu.chats"),
                             callback_data="menu:chats")]])
    await bot.send_message(
        user_id,
        t("sample.hint", chat=escape_html(str(sample.get("chat") or "—"))))
    sent = await _resend_rich(bot, user_id, parts, kb)
    if not sent:
        await bot.send_message(user_id, t("sample.unavailable"))
        return False
    try:
        await db.mark_sample_seen(user_id)
    except Exception as exc:
        ev(f"sample seen mark failed user_id={user_id}: {type(exc).__name__}")
    return True
