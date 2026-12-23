"""aiogram UI: routers, menus and FSM for the bot service (DM only).

Stage 2: the requester's reader account is routed by `engine.reader_key`
(admin -> the owner's personal account, a guest with his own account
(USER_READERS) -> that account, anyone else -> the shared guest one; the model
slot stays admin/guest); filters and schedules are per user (DB-backed); the
admin panel keeps two model slots.
"""

from __future__ import annotations

import csv
import difflib
import hashlib
import io
import json
import os
import re
import asyncio
import secrets
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import (Command, CommandObject, CommandStart,
                             StateFilter)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, CallbackQuery, FSInputFile,
                           InlineKeyboardButton, InlineKeyboardMarkup,
                           InlineQuery, InlineQueryResultArticle,
                           InlineQueryResultCachedDocument,
                           InputRichMessage, InputRichMessageContent,
                           InputProfilePhotoStatic,
                           InputTextMessageContent,
                           KeyboardButton, KeyboardButtonRequestChat,
                           LabeledPrice, MenuButtonCommands, Message,
                           PreCheckoutQuery, ReplyKeyboardMarkup,
                           ReplyKeyboardRemove, SwitchInlineQueryChosenChat)

import main
from service import (alerts, engine, guest_talk, i18n, inline_publish,
                     letters as letters_mod, mention, ops,
                     outreach, payments, publish, quota, refs, runner, stars,
                     ui_rag)
from service.db import (DEFAULT_USER_ORDER, DELIVERY_FORMATS, USER_FILTERS,
                        USER_ORDERS)
from service.htmlsafe import escape_html
from service.i18n import current_lang, t
from service.log import ev
from service.publisher import BotApiPublisher  # noqa: F401 (seam contract)
from service.scheduler import (SINCE_PERIOD, parse_days, parse_hhmm,
                               parse_limit)

# The menu is always one tap away, in one of two shapes (Bot API cannot put a
# custom button next to the attachment clip — a reply keyboard is only ever
# drawn as a panel *below* the input field):
#   True  — a persistent reply keyboard with one «📋 Меню» button;
#   False — no panel at all; the menu lives behind the client's own bot-menu
#           button (the command list registered by setup_menu), plus the
#           inline «🏠 Домой / ⬅️ Назад» buttons on every screen.

# Reply-keyboard labels are matched by typed text, so the matchers accept every
# shipped wording while the keyboards draw the active one.
MENU_BUTTONS = i18n.translations("menu.button")
CANCEL_WORDS = (i18n.translations("common.cancel")
                | i18n.translations("common.cancel_button"))
# A typed step also accepts the bare word: the reply label carries an emoji
# («❌ Отмена»), and nobody types the emoji.
CANCEL_TEXTS = {word.lower().replace("❌", "").strip()
                for word in CANCEL_WORDS}
# «👀 Образец саммари» is a reply-key label on the add screen and an inline
# button everywhere else. The reply key has its own, more visible wording; the
# matcher accepts both, because a typed label follows the keyboard that sent it.
SAMPLE_WORDS = (i18n.translations("sample.button")
                | i18n.translations("sample.picker"))

# Reply-keyboard labels are OUR words, not typed values. A press on such a key
# arrives as a text message, so without this map it read as `text_input` in the
# journal and left no row in the screen trail — the logs of 28.11.2026 showed a
# newcomer as if he had typed «👀 Образец саммари 👀» by hand. One map serves
# both: the journal line says «button <screen>», the trail gets the same code.
from service.uiformat import (_fmt_ts, period_label, last_period_label,  # noqa: F401
                              _plural, _plural_en, _count_word, period_human,
                              _row_field, _chat_title, _chat_title_html,
                              _short_label, question_button)
from service.ui_inline import (_inline_chat_name, _inline_result,  # noqa: F401
                              _inline_results, share_note_split,
                              share_note_put, share_note_take,
                              share_note_take_target, _share_pick_kb,
                              _inline_command_hint, _inline_command_hints,
                              _inline_period_hint, SHARE_NOTE_TTL_SEC,
                              SHARE_NOTE_MARK, INLINE_ANSWER_LIMIT)
from service.ui_keyboards import (main_menu_kb, help_kb, help_section_kb,  # noqa: F401
                                 _support_link, _support_button, _contact_kb,
                                 menu_reply_kb, _menu_keyboard, chat_picker_kb,
                                 summary_period_kb, settings_kb, language_kb,
                                 priority_kb, delivery_kb, topup_kb,
                                 pay_confirm_kb, custom_period_kb)
from service.ui_keyboards import *  # noqa: F401,F403
from service.ui_chats import (_join_mark, _chat_mark, _row_keys,  # noqa: F401
                              _join_label, _chat_list_view, _history_mark,
                              _recent_view, _history_view, _resend_rich,
                              _send_history_item, _chat_settings_kb,
                              _short_topic, sample_summary, _show_sample,
                              SAMPLE_FILE)
from service.ui_chats import *  # noqa: F401,F403
from service.ui_admin import (parse_grant_amount, NAV_CODES,  # noqa: F401
                             NAV_OTHER, nav_screen, _nav_text,
                             _fmt_int, _plan_label, _plan_short,
                             _user_tag, _language_of, _tell_plan_change,
                             _tell_credited, _csv_payload, _send_csv)
from service.ui_admin import *  # noqa: F401,F403
from service.ui_period import (_CUSTOM_VALUE_RE, _UNIT_SUFFIXES,  # noqa: F401
                               _ANY_UNIT_SUFFIXES, MIN_MESSAGES_MAX,
                               parse_min_messages, custom_value_shape,
                               build_custom_period)
from service.ui_period import *  # noqa: F401,F403
from service.ui_profile import (is_novice, menu_minimal,  # noqa: F401
                                setup_menu, _commands,
                                profile_signature, setup_profile,
                                MENU_COMMANDS)
from service.ui_profile import *  # noqa: F401,F403
from service.ui_flow import (_last_period, register_and_check,  # noqa: F401
                             may_spend, _no_access_text, _screen_to,
                             _ack, _resolve_error, JOIN_FAILURE_KEYS,
                             _join_error, _ref_in_text, _show_screen,
                             _reply_no_access)
from service.ui_flow import *  # noqa: F401,F403
from service.ui_connect import (_mention_ping, _show_mention_ping,  # noqa: F401
                                _chat_topics, _topics_kb, _topics_text,
                                _show_summary_menu, _ms_since, _connect_ref,
                                _log_detail, _resolve_shared_chat,
                                follow_joined_reader, verify_reused_reader,
                                _entity_on_reader, _record_kind, _guest_label,
                                _guest_link, GUEST_SELF_FIXABLE,
                                guest_failure_needs_notice, _join_why,
                                GUEST_WHY_KEYS, _guest_reason)
from service.ui_connect import *  # noqa: F401,F403
from service.ui_add_chat import _add_chat  # noqa: F401
from service.ui_summary import (_requested_messages, _send,  # noqa: F401
                               _topup_button, _ask_small_period,
                               _run_summary, _hint, _custom_period_hint,
                               _custom_unit_prompt, _run_custom_period)
from service.ui_summary import *  # noqa: F401,F403
from service.ui_middleware import (UpdateLogMiddleware,  # noqa: F401
                                  NavMiddleware, LanguageMiddleware,
                                  check_access, _publish_payload,
                                  _paysupport_view)
from service.ui_middleware import *  # noqa: F401,F403
from service.ui_const import *  # noqa: F401,F403
from service.ui_schedule import (days_label, condition_label, _days_all,  # noqa: F401
                                _days_from_state, _days_toggle, _days_invert,
                                days_token, _schedule_row_label,
                                _chat_schedules_view, WEEKDAY_ROWS)
from service.ui_inline import *  # noqa: F401,F403
from service.records import _rec, _nav  # noqa: F401
from service.share import (_verify_forward, _copy_alive, _share_chat_name,  # noqa: F401
                            recheck_shares, _share_paid_notice,
                            _share_revoked_notice)
from service.digest import (_iso_utc, _summary_id_of_result, _squeeze,  # noqa: F401
                            _header_html, _digest_title, _report_names,
                            _summary_markers, _document_name, _matches_summary,
                            _collect_rich_text, _rich_plain, _copy_of,
                            _is_command_hint, SHARE_PREFIX_CHARS)


class UiState:
    """Per-process UI state: reply-keyboard screens, share notes, sample, etc.

    One instance is built by the entry point and handed to `build_router` and
    its middleware; the UI keeps no module-level state.
    """

    def __init__(self) -> None:
        # The reply-keyboard trail: every shipped wording of a key maps to the
        # screen it opens (the journal says «button <screen>», the panel gets
        # the same code). The wordings are the module constants above.
        self.reply_screens: dict = {}
        self.reply_screens.update(
            {label: "onboarding.cancel" for label in CANCEL_WORDS})
        # The sample is one screen whichever key opens it (`NAV_CODES["sample"]`
        # is the inline button), so the trail keeps ONE code for it.
        self.reply_screens.update(
            {label: "sample.summary" for label in SAMPLE_WORDS})
        self.reply_screens.update({label: "menu.main" for label in MENU_BUTTONS})
        self.share_notes: dict = {}
        self.ping_tasks: set = set()
        self.sample = None
        self.sample_loaded: bool = False
        self.mention_last: dict = {}
        self.share_checks: dict = {}

# Chat card: the two one-tap periods; the rest is built in «Задать». Labels
# live in the catalog (`period.12h` / `period.1d`) and are resolved at build
# time, so the buttons follow the active language.

# Units offered by «Задать»: core suffix + label key. 'count' means
# messages, not time, and produces a bare number code (last N / N-M from end).

# History pane: entries per page (buttons, so a small page keeps it readable).

# The «Последние саммари» screen: the newest summaries across all chats. Ten
# rows is about two screens — enough to reach today's work, not a directory.


# «Формат саммари» (settings): code, label key, one-line hint key. The codes are
# stored in `prefs.delivery` (service.db.DELIVERY_FORMATS) and passed to the
# core; the wordings are resolved from the catalog at build time.
DELIVERY_LABELS = {code: label for code, label, _ in DELIVERY_CHOICES}

# The help table of contents: one entry per section, in reading order. Each
# code names the catalogue keys `help.section.<code>` (the button) and
# `help.<code>.text` (the section body). Admin-panel screens are deliberately
# outside the scope of user help.

# The inline share («📤 Отправить саммари в чат»): how many of the owner's chats a single
# inline query offers, and how long Telegram may cache an answer. The answer is
# personal (`is_personal=True`), so nothing is reused between users; the cache
# only saves the repeated keystrokes of one picker dialog.
INLINE_RESULT_LIMIT = 20
INLINE_CACHE_SEC = 60
# How many results one answer may carry. Telegram refused the whole answer with
# «Entity too large» (23.11.2026, 10 times against 5 sent shares): twenty rich
# digests of ~15 KB each make a request the server will not take, and the
# fallback was a plain-text wall without formatting. Now only ONE result is
# heavy (rich), the rest are short text, and the list is short.

# The text for the inline share («📤 Отправить саммари в чат» → «Добавить
# текст»), kept between the typed message and the inline query Telegram sends
# a moment later. Keyed by a token that rides in the query string, so a cached
# answer of a previous share cannot be mistaken for this one.

# Schedule limits are chosen with the very same control as the summary send
# screen (FIXED_PERIODS + «✏️ Задать»); the schedule stores the resulting core
# period code, validated by service.scheduler.parse_limit.


class UI(StatesGroup):
    waiting_chat_ref = State()
    waiting_custom_period = State()
    waiting_invite_code = State()
    waiting_filter_value = State()
    waiting_schedule_hhmm = State()
    waiting_schedule_limit = State()
    # The add wizard's two new steps: the weekday toggles (all days marked by
    # default) and the «few new messages» condition, which may need a number.
    waiting_schedule_days = State()
    waiting_schedule_cond = State()
    waiting_schedule_min = State()
    waiting_user_username = State()
    # The admin's own text for ONE user in the panel («✉️ Отправить
    # сообщение»): it goes out from the bot, and the guest's copy lands in
    # «Переписка» (`service/guest_talk.py`). The target id travels in the data.
    waiting_admin_message = State()
    # The typed @username or id for the panel's «🔍 Поиск» (29.11.2026: one
    # person among hundreds was a paging exercise).
    waiting_user_search = State()
    # A typed grant amount («✏️ Своя сумма»): the target user id travels in the
    # FSM data. The fixed buttons cover the usual sizes; this one exists for
    # any other number (400, 750, ...) without a code change.
    waiting_grant_amount = State()
    waiting_guest_chat_ref = State()
    # The typed value of one campaign setting («⚙️ Настройки рассылок»): the
    # key travels in the FSM data, the value arrives as a plain message.
    waiting_outreach_setting = State()
    # The corrected text of a letter draft («✏️ Поправить»): the draft id and
    # the message it came from travel in the FSM data.
    waiting_letter_text = State()
    # The owner's own text for the header of ONE publication (the button
    # «📤 Отправить саммари в чат» → «✍️ Добавить текст»): the chat id travels in
    # the FSM data.
    waiting_publish_note = State()
    # The same, for the INLINE share («📤 Отправить саммари в чат»): the line
    # rides inside the inline result, so it waits for Telegram's query.
    waiting_share_note = State()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


# ── keyboards ──────────────────────────────────────────────────────────────
async def _open_add_chat(message: Message, state, novice: bool, db=None,
                         user_id: int = None, prefix: str = "") -> None:
    """Opens the add-a-chat screen: the form state plus the picker keyboard.

    One entry point for the three ways in — the button «➕ Добавить чат», the
    client's «📚 Мои чаты» while the list is still empty, and `/start` for a
    novice. A novice gets «👥 Подключить группу» alone: a channel is not the
    first thing to try the service on (`ui.chat_picker_kb`).

    The screen goes into the trail as `chat.add`: for a newcomer this IS the
    first screen (via `/start`), and the panel used to show nothing at all for
    the person who never pressed a button there. `user_id` is explicit because
    a callback's `message` belongs to the bot, not to the person.
    """
    await state.set_state(UI.waiting_chat_ref)
    text = t("add.prompt")
    await message.answer(f"{prefix}\n\n{text}" if prefix else text,
                         reply_markup=chat_picker_kb(channels=not novice))
    if db is not None and user_id is not None:
        await _nav(db, user_id, "chat.add")


def build_router(cfg, db, readers, scheduler=None, *,
                 ui_state, core, engine_state, ops_channel, publish_cache,
                 outreach_state, alert_service, runner_state,
                 inline_cache, rag_embedder=None) -> Router:
    """Handlers close over `core` and `ui_state` (the process objects).

    Explicit on purpose: the UI must not reach for a module-level object, so the
    composition root passes the same instances the rest of the process uses.
    """
    # NB: the parameter must NOT be called `runner` — it would shadow the
    # module-level `service.runner` imported above, and the handlers below call
    # both the module's functions (`runner.publish_to_source`) and this
    # schedule object's methods (`scheduler.reload`) from the same scope.
    router = Router(name="chat_sum_service")
    router.message.middleware(UpdateLogMiddleware(ui_state))
    router.callback_query.middleware(UpdateLogMiddleware(ui_state))
    # The screen trail for the admin card is written before the handler (see
    # NavMiddleware): a press is what matters, whether the screen is shown or
    # the press is refused. Messages are included because a reply-keyboard
    # press arrives as text, and those keys are the first screen of a novice.
    router.message.middleware(NavMiddleware(db, ui_state))
    router.callback_query.middleware(NavMiddleware(db, ui_state))
    lang_mw = LanguageMiddleware(db)
    router.message.middleware(lang_mw)
    router.callback_query.middleware(lang_mw)
    # A Guest Mode mention is a Message too: it gets the same one-line log and
    # the caller's own language (the status line lands in a public chat).
    router.guest_message.middleware(UpdateLogMiddleware(ui_state))
    router.guest_message.middleware(lang_mw)
    router.pre_checkout_query.middleware(lang_mw)

    # ── /start [+ deep-link invite code] ──────────────────────────────────
    @router.message(CommandStart())
    async def on_start(message: Message, command: CommandObject, state: FSMContext):
        await state.clear()
        user = message.from_user
        row, is_admin, _, reason = await register_and_check(alert_service, db, cfg, user)

        payload = (command.args or "").strip()
        await _rec(db, user.id, "start",
                   f"admin={is_admin} plan={row['plan'] if row else 'quota'}")
        if payload:
            redeemed = await db.redeem_invite(payload, now=_iso(_now_utc()))
            if redeemed:
                await db.grant_messages(user.id, cfg.grant_messages)
                row, is_admin, _, reason = await register_and_check(alert_service, db, cfg, user)
                await message.answer(t("invite.redeemed",
                                       messages=cfg.grant_messages))
                ev(f"invite redeemed user_id={user.id} messages={cfg.grant_messages}")
                await _rec(db, user.id, "invite_redeemed",
                           f"messages={cfg.grant_messages}")
            else:
                await message.answer(t("invite.invalid"))
                ev(f"invite rejected user_id={user.id}")
                await _rec(db, user.id, "invite_rejected")

        if reason == "blocked":
            ev(f"access denied user_id={user.id} reason=blocked")
            await _rec(db, user.id, "access_denied", "blocked")
            await message.answer(t("common.blocked"))
            return
        # An empty budget is not a refusal: the budget gates the work, not the
        # door (see `register_and_check`), so the menu opens either way.
        ev(f"access ok user_id={user.id} admin={is_admin} "
           f"plan={row['plan'] if row else 'quota'} reason={reason or 'ok'}")
        # A novice with no chat has exactly one useful step: connect one. The
        # menu would only stand between him and it — his first screen is the
        # add screen, with the greeting as its first line.
        novice = is_novice(row, is_admin)
        if novice:
            try:
                chats = await db.list_chats(user.id, _user_reader(user))
            except Exception as exc:
                ev(f"start chats lookup failed user_id={user.id}: "
                   f"{type(exc).__name__}")
                chats = []
            if not chats:
                await _open_add_chat(message, state, True, db=db,
                                     user_id=user.id,
                                     prefix=t("start.hello"))
                return
        await message.answer(t("start.hello"),
                             reply_markup=_menu_keyboard())
        await message.answer(t("menu.title"),
                             reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))

    # ── /menu and /help behind the client's bot-menu button ───────────────
    @router.message(Command("menu"))
    async def on_menu_command(message: Message, state: FSMContext):
        await state.clear()
        user = message.from_user
        row, is_admin, _, reason = await register_and_check(alert_service, db, cfg, user)
        if reason == "blocked":
            await message.answer(t("common.blocked"))
            return
        await message.answer(t("menu.title"),
                             reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))

    @router.message(Command("help"))
    async def on_help_command(message: Message, state: FSMContext):
        await state.clear()
        await message.answer(t("help.toc"), reply_markup=help_kb())

    async def _language_view(user):
        """(text, keyboard) of the picker; the shown choice is the resolved one."""
        current = i18n.resolve_lang(user.language_code,
                                    await db.get_language(user.id))
        return t("lang.help"), language_kb(current)

    @router.message(Command("language"))
    async def on_language_command(message: Message, state: FSMContext):
        await state.clear()
        text, kb = await _language_view(message.from_user)
        await message.answer(text, reply_markup=kb)

    # ── terms & payment support (Telegram digital-goods requirements) ─────
    @router.message(Command("terms"))
    async def on_terms_command(message: Message, state: FSMContext):
        # Terms are plain text (parse_mode off): arbitrary owner wording must
        # not break on an unescaped '<'.
        await state.clear()
        await message.answer(payments.terms_text(cfg.share_bonus_percent,
                                                 cfg.share_bonus_per_day),
                             parse_mode=None, reply_markup=_menu_keyboard())

    @router.message(Command("paysupport"))
    async def on_paysupport_command(message: Message, state: FSMContext):
        await state.clear()
        text, kb = await _paysupport_view(db, cfg, message.from_user)
        await message.answer(text, reply_markup=kb)

    # ── /letter: письмо админу чата, отправляет сам сервис ────────────────
    @router.message(Command("letter"))
    async def on_letter_command(message: Message, state: FSMContext):
        """Puts one letter into the campaign queue (`service/letters.py`).

        The owner writes the words; the service decides WHEN and FROM WHICH
        account. Not from the personal admin account: a cold message to a
        stranger is what earns a spam complaint, and five of them from
        @ownerreader earned a 24 h mute on 19.11.2026. The text is queued, not
        sent: the campaign account sends it at a human pace, and the answer
        comes back into the ops channel's «Письма» topic.
        """
        await state.clear()
        user = message.from_user
        _, is_admin, _, reason = await register_and_check(alert_service, db, cfg, user)
        if reason == "blocked":
            await message.answer(t("common.blocked"))
            return
        if not is_admin:
            await message.answer(t("letter.admin_only"))
            return
        raw = message.text or ""
        parts = raw.split(None, 1)
        body = parts[1] if len(parts) > 1 else ""
        lines = body.splitlines()
        head = lines[0].split() if lines else []
        to = head[0] if head else ""
        chat = head[1] if len(head) > 1 else ""
        # «!deal» marks a placement or partnership offer. Only such a letter may
        # go to a chat that already publishes fine: the freeze (21.11.2026)
        # cancelled cold first-touch letters there, because the ask forced a
        # decision the admin would otherwise never make.
        deal = len(head) > 2 and head[2].lower() in ("!deal", "deal")
        text = "\n".join(lines[1:]).strip()
        if not to.startswith("@") or not text:
            await message.answer(t("letter.format"))
            return
        chat_ref = "" if chat in ("", "-") else chat
        contact_id = await db.upsert_outreach_contact(
            cfg.outreach_owner_id, to, chat_ref=chat_ref, role="admin")
        card = await db.get_outreach_contact(contact_id)
        if card["status"] not in ("new", "silent"):
            await message.answer(t("letter.exists", to=card["username"],
                                   status=card["status"]))
            return
        await db.queue_letter(cfg.outreach_owner_id, contact_id, text, "guest",
                              purpose="deal" if deal else "return")
        ev(f"letters: queued from the bot to={card['username']} "
           f"chat={chat_ref or '-'} by={user.id} deal={int(deal)}")
        mark = f" — {chat_ref}" if chat_ref else ""
        await message.answer(t("letter.queued", to=card["username"], chat=mark,
                               per_day=int(cfg.letters_per_day)))
        if (not deal and chat_ref
                and await letters_mod.publishes_fine(db, cfg, chat_ref.lower())):
            await message.answer(t("letter.frozen", chat=chat_ref))

    # ── persistent «Меню» button (input row) ──────────────────────────────
    @router.message(F.text.in_(MENU_BUTTONS))
    async def on_menu_button(message: Message, state: FSMContext):
        # The chat picker swaps the input row for its own keyboard; coming from
        # there the persistent one has to be put back, or «Меню» disappears.
        was_picking = await state.get_state() == UI.waiting_chat_ref.state
        await state.clear()
        user = message.from_user
        row, is_admin, _, reason = await register_and_check(alert_service, db, cfg, user)
        if reason == "blocked":
            await message.answer(t("common.blocked"))
            return
        if was_picking:
            # Возврат из выбора чата: сбросить его клавиатуру отдельным
            # сообщением, иначе заголовок меню продублировался бы в чате.
            await message.answer(t("common.cancelled"), reply_markup=_menu_keyboard())
        await message.answer(t("menu.title"),
                             reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))

    # ── invite code entered as text ───────────────────────────────────────
    @router.message(StateFilter(UI.waiting_invite_code))
    async def on_invite_code(message: Message, state: FSMContext):
        code = (message.text or "").strip()
        await state.clear()
        user = message.from_user
        if await db.redeem_invite(code, now=_iso(_now_utc())):
            await db.grant_messages(user.id, cfg.grant_messages)
            await message.answer(t("invite.redeemed",
                                   messages=cfg.grant_messages))
            ev(f"invite redeemed user_id={user.id} messages={cfg.grant_messages}")
            await _rec(db, user.id, "invite_redeemed", f"messages={cfg.grant_messages}")
            row = await db.get_user(user.id)
            is_admin = cfg.is_admin(user.id)
            await message.answer(t("menu.title"),
                                 reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))
        else:
            await message.answer(t("invite.invalid"))
            ev(f"invite rejected user_id={user.id}")
            await _rec(db, user.id, "invite_rejected")

    # ── reply keyboard: cancel ────────────────────────────────────────────
    @router.message(F.text.in_(CANCEL_WORDS))
    async def on_cancel_reply(message: Message, state: FSMContext):
        """«❌ Отмена» leaves a way forward, not an empty screen.

        The add screen carries a reply keyboard; cancelling removes it. Without
        the menu line that followed, the only way back was the client's bot-menu
        button, which most people never find.

        A press that LEFT the add form is written to the journal (`add_chat`,
        `state=cancelled`): a reply-key press used to land only in the screen
        trail, so a newcomer's REFUSAL («arrived at the connect screen and
        pressed Отмена») looked in the journal exactly like silence («pressed
        nothing at all») — the panel's own funnel could not tell them apart
        (11.12.2026). The state decides: «Отмена» typed outside the form is a
        stray word, not a drop-off.
        """
        was_picking = await state.get_state() == UI.waiting_chat_ref.state
        await state.clear()
        user = message.from_user
        row, is_admin, _may_enter, _reason = await register_and_check(
            alert_service, db, cfg, user)
        if was_picking:
            await _rec(db, user.id, "add_chat", "state=cancelled")
        await message.answer(t("common.cancelled"),
                             reply_markup=ReplyKeyboardRemove())
        await message.answer(t("menu.title"),
                             reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))

    # ── reply keyboard: the sample summary ────────────────────────────────
    @router.message(F.text.in_(SAMPLE_WORDS))
    async def on_sample_reply(message: Message, state: FSMContext, bot):
        """«👀 Образец саммари» on the add screen: show it, then the full menu."""
        await state.clear()
        await _show_sample(ui_state, db, bot, message.from_user.id)

    # ── reader-account helper ─────────────────────────────────────────────
    def _user_reader(user) -> str:
        """The requester's reader account (admin / own account / guest)."""
        return engine.reader_key(cfg, user.id)

    # ── native chat picker result ─────────────────────────────────────────
    @router.message(F.chat_shared)
    async def on_chat_shared(message: Message, state: FSMContext):
        user = message.from_user
        await _nav(db, user.id, "onboarding.chat_shared")
        row, is_admin, ok, _ = await may_spend(alert_service, db, cfg, user)
        if not ok:
            await _reply_no_access(message)
            return
        shared = message.chat_shared
        await state.clear()
        added, awaiting_ref = await _add_chat(
            ops_channel, alert_service, message, db, cfg, user, readers, None, _user_reader(user),
            title=shared.title, chat_id=shared.chat_id,
            username=(shared.username or "").lstrip("@").lower() or None,
            novice=is_novice(row, is_admin), publish_cache=publish_cache,
            engine_state=engine_state)
        if added is None:
            if awaiting_ref:
                # The error asked for an invite link: keep the form open so the
                # next message is read as that link, not as a menu command.
                await state.set_state(UI.waiting_chat_ref)
            else:
                await message.answer(
                    t("menu.title"),
                    reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))

    # ── a mention in an unconnected chat: the DM carries the chat ─────────
    @router.callback_query(F.data.startswith("madd:"))
    async def cb_mention_add(cb: CallbackQuery, state: FSMContext):
        """«✅ Подключить этот чат» from the mention DM: name it, then add it."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = cb.data.split(":", 2)
        if len(parts) != 3:
            await _ack(cb, t("common.not_found"))
            return
        try:
            chat_id = int(parts[1])
        except ValueError:
            await _ack(cb, t("common.not_found"))
            return
        username = parts[2].strip().lstrip("@").lower()
        row, is_admin, ok, _ = await may_spend(alert_service, db, cfg, cb.from_user)
        if not ok:
            await _reply_no_access(cb.message)
            return
        await state.clear()
        await _ack(cb)
        added, awaiting_ref = await _add_chat(
            ops_channel, alert_service, cb.message, db, cfg, cb.from_user, readers, None,
            _user_reader(cb.from_user), title=None, chat_id=chat_id,
            username=username or None, novice=is_novice(row, is_admin),
            publish_cache=publish_cache, engine_state=engine_state)
        if added is None and awaiting_ref:
            await state.set_state(UI.waiting_chat_ref)

    @router.callback_query(F.data.startswith("maddlink:"))
    async def cb_mention_add_link(cb: CallbackQuery, state: FSMContext):
        """A private chat from a mention: ask for its invite link in the DM."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        row = await db.get_user(cb.from_user.id)
        is_admin = cfg.is_admin(cb.from_user.id)
        await state.clear()
        await state.set_state(UI.waiting_chat_ref)
        await _ack(cb)
        await cb.message.answer(
            t("add.prompt"),
            reply_markup=chat_picker_kb(
                channels=not is_novice(row, is_admin)))

    # ── text chat reference ───────────────────────────────────────────────
    @router.message(StateFilter(UI.waiting_chat_ref))
    async def on_chat_ref(message: Message, state: FSMContext):
        user = message.from_user
        row, is_admin, ok, _ = await may_spend(alert_service, db, cfg, user)
        if not ok:
            await _reply_no_access(message)
            return
        await state.clear()
        added, awaiting_ref = await _add_chat(
            ops_channel, alert_service, message, db, cfg, user, readers, message.text or "",
            _user_reader(user), novice=is_novice(row, is_admin),
            publish_cache=publish_cache, engine_state=engine_state)
        if added is None:
            if awaiting_ref:
                # A mistyped or partial reference: the form stays open, so the
                # corrected link is one message away.
                await state.set_state(UI.waiting_chat_ref)
            else:
                await message.answer(
                    t("menu.title"),
                    reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))

    # ── custom period: the number arrives as a message ────────────────────
    @router.message(StateFilter(UI.waiting_custom_period))
    async def on_custom_value(message: Message, state: FSMContext, bot):
        user = message.from_user
        row, is_admin, ok, _ = await register_and_check(alert_service, db, cfg, user)
        if not ok:
            await message.answer(t("common.blocked"))
            return
        data = await state.get_data()
        # Расписание использует ровно то же управление «Задать», что и экран
        # отправки саммари: отличает их только метка sched_mode в состоянии.
        if data.get("sched_mode"):
            value = (message.text or "").strip()
            if not custom_value_shape(value):
                await message.answer(t("custom.bad_value"),
                                     reply_markup=_menu_keyboard())
                return
            unit = data.get("custom_unit")
            if unit:
                await _sched_custom_period(message, state, value, unit)
                return
            await state.update_data(custom_value=value)
            await message.answer(
                t("custom.accepted", value=value),
                reply_markup=custom_period_kb(data.get("sched_chat_row_id") or 0,
                                              back="sch:step:limit"))
            return
        chat_row_id = data.get("chat_row_id")
        chat_row = (await db.get_chat_for_owner_reader(
            chat_row_id, user.id, _user_reader(user))) if chat_row_id else None
        if chat_row is None:
            await state.clear()
            await message.answer(t("custom.chat_missing"))
            return
        value = (message.text or "").strip()
        if not custom_value_shape(value):
            await message.answer(t("custom.bad_value"),
                                 reply_markup=_menu_keyboard())
            return
        unit = data.get("custom_unit")
        if unit:
            # The unit button was pressed first: run right away.
            await _run_custom_period(core, ops_channel, alert_service, runner_state, message, state, bot, db,
                                     cfg, readers, user,
                                     chat_row, value, unit,
                                     publish_cache=publish_cache,
                                     inline_cache=inline_cache)
            return
        await state.update_data(custom_value=value)
        await message.answer(
            t("custom.accepted", value=value),
            reply_markup=custom_period_kb(chat_row["id"]))

    # ── callbacks: main menu ──────────────────────────────────────────────
    @router.callback_query(F.data == "menu:main")
    async def cb_main(cb: CallbackQuery, state: FSMContext):
        await state.clear()
        row, is_admin, ok, _ = await register_and_check(alert_service, db, cfg, cb.from_user)
        if not ok:
            await _ack(cb, t("common.blocked"))
            return
        await _show_screen(cb, t("menu.title"),
                           main_menu_kb(is_admin, menu_minimal(row, is_admin),
                                        rag=ui_rag.rag_allowed(cfg, cb.from_user.id)))

    @router.callback_query(F.data == "menu:chats")
    async def cb_chats(cb: CallbackQuery, state: FSMContext):
        row, is_admin, ok, _ = await register_and_check(alert_service, db, cfg, cb.from_user)
        if not ok:
            await _ack(cb, t("common.blocked"))
            return
        # An empty list is not a screen: its only button is «➕ Добавить чат»,
        # so the tap goes straight to the add form. One tap less on the way to
        # the first result (owner's rule, 24.11.2026).
        if not await db.list_chats(cb.from_user.id, _user_reader(cb.from_user)):
            await _ack(cb)
            await _open_add_chat(cb.message, state, is_novice(row, is_admin),
                                 db=db, user_id=cb.from_user.id)
            return
        text, kb = await _chat_list_view(db, cb.from_user, _user_reader(cb.from_user))
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data == "pin:fix")
    async def cb_legacy_pin(cb: CallbackQuery):
        """An old menu still carries the removed «Закрепить ленту» button.

        The pinned card is gone; the same information is the recent list, so a
        stale press opens it instead of spinning unanswered.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        text, kb = await _recent_view(db, cb.from_user.id)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data == "menu:recent")
    async def cb_recent(cb: CallbackQuery):
        """«🕓 Последние саммари»: the newest summaries across all chats."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        text, kb = await _recent_view(db, cb.from_user.id)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data == "sample")
    @router.callback_query(F.data == "rec:sample")
    async def cb_sample(cb: CallbackQuery, bot):
        """The sample digest: the main-menu door and the entry pinned in the list."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        await _ack(cb)
        await _show_sample(ui_state, db, bot, cb.from_user.id)

    @router.callback_query(F.data.startswith("rec:"))
    async def cb_recent_summary(cb: CallbackQuery, bot):
        """A summary from the recent list: send a COPY, keep the list in place.

        The press must not edit the list message (`_show_screen` would): the
        owner may want the next entry. A copy matches the history screen —
        Bot API cannot jump to an already sent DM message.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = cb.data.split(":")
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
            return
        chat_row = await db.get_chat_for_owner_reader(
            parts[1], cb.from_user.id, _user_reader(cb.from_user))
        summary = await db.get_summary(parts[2], cb.from_user.id)
        if (chat_row is None or summary is None
                or int(summary["chat_id"]) != int(chat_row["chat_id"])):
            await _ack(cb, t("common.entry_not_found"))
            return
        await _ack(cb)
        await _send_history_item(
            cb.message, bot, cb.from_user.id, chat_row, summary,
            back_cb="menu:recent",
            share=_chat_title(chat_row) if cfg.inline_enabled else None,
            admin=bool(cfg.is_admin(cb.from_user.id)),
            refund_percent=cfg.share_bonus_percent)

    @router.callback_query(F.data == "menu:summary")
    async def cb_summary(cb: CallbackQuery, state: FSMContext):
        # Kept for inline menus still sitting in the chat history: «Саммари»
        # and «Чаты» are one screen now.
        if not await check_access(alert_service, db, cfg, cb):
            return
        row = await db.get_user(cb.from_user.id)
        if not await db.list_chats(cb.from_user.id, _user_reader(cb.from_user)):
            await _ack(cb)
            await _open_add_chat(
                cb.message, state,
                is_novice(row, cfg.is_admin(cb.from_user.id)),
                db=db, user_id=cb.from_user.id)
            return
        text, kb = await _chat_list_view(db, cb.from_user, _user_reader(cb.from_user))
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data == "menu:limit")
    async def cb_limit(cb: CallbackQuery):
        row, is_admin, _, reason = await register_and_check(alert_service, db, cfg, cb.from_user)
        if is_admin:
            await _ack(cb, t("limit.admin"))
            return
        if reason == "blocked":
            await _ack(cb, t("common.blocked"))
            return
        if row["plan"] == "active":
            await _ack(cb, t("limit.none"))
            return
        limit = int(row["msg_limit"] or 0)
        used = int(row["msg_used"] or 0)
        await _show_screen(
            cb,
            t("limit.text", used=used, limit=limit, left=max(0, limit - used),
              percent=cfg.share_bonus_percent),
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t("limit.topup"),
                                      callback_data="lim:topup")],
                [question_button("limits", "menu:limit"),
                 InlineKeyboardButton(text=t("common.back_menu"),
                                      callback_data="menu:main")],
            ]))

    # ── Telegram Stars top-up (digital goods; service/payments.py) ────────
    async def _pay_gate(cb: CallbackQuery) -> bool:
        """Top-up is closed to a blocked plan only.

        A purchase must stay reachable exactly when the quota is exhausted —
        that is the very user who has to pay. The summary path checks the
        budget on its own, so no other gate belongs here.
        """
        _, _, _, reason = await register_and_check(alert_service, db, cfg, cb.from_user)
        if reason == "blocked":
            await _ack(cb, t("common.blocked"))
            return False
        return True

    @router.callback_query(F.data == "lim:topup")
    async def cb_limit_topup(cb: CallbackQuery):
        """«Пополнить лимит»: the package picker (whole Stars per package)."""
        if not await _pay_gate(cb):
            return
        if not cfg.payments_enabled:
            await _ack(cb, t("limit.unavailable"))
            return
        await _show_screen(
            cb,
            # No `percent` here: the refund line is on the limit screen, and the
            # top-up screen does not repeat it.
            t("limit.topup_text", rate=cfg.messages_per_star),
            topup_kb(cfg.stars_packages, cfg.payments_enabled))

    @router.callback_query(F.data.startswith("pubunblock:"))
    async def cb_publish_unblock(cb: CallbackQuery):
        """«🔓 Снять блокировку» under a skipped scheduled run.

        The run was refused by the delivery-health gate (`publish_state`), not
        by anything the owner sees on a screen: a post the chat deleted, a
        chat that stopped accepting us. He decides whether the cause is gone —
        the service cannot know, and a permanent block after one removal is
        what silenced @example_startup for three days (20.11.2026).
        """
        _, is_admin, _, reason = await register_and_check(alert_service, db, cfg, cb.from_user)
        if not is_admin:
            await _ack(cb, t("run.unblock_denied"))
            return
        try:
            chat_id = int((cb.data or "").split(":", 1)[1])
        except (IndexError, ValueError):
            return
        await db.reset_publish_state(cb.from_user.id, chat_id)
        ev(f"publish unblock user_id={cb.from_user.id} chat_id={chat_id}")
        await _ack(cb, t("run.unblocked"))
        try:
            await cb.message.edit_text(t("run.unblocked"))
        except Exception:
            pass

    @router.callback_query(F.data.startswith("lt:"))
    async def cb_letter_review(cb: CallbackQuery, state: FSMContext):
        """The draft's buttons: send it, edit it, or drop it.

        Nothing leaves the campaign account without this press: the words are
        the owner's, even when an agent wrote the draft. Telegram gives a bot
        no way to pre-fill an input field, so «Поправить» cannot open an editor
        in place: the bot shows the exact text (a code block carries a copy
        button) and the owner sends the corrected version back, which is then
        shown with «Сохранить» / «Отменить».
        """
        _, is_admin, _, reason = await register_and_check(alert_service, db, cfg, cb.from_user)
        if not is_admin:
            await _ack(cb, t("letter.admin_only"))
            return
        parts = (cb.data or "").split(":")
        if len(parts) != 3:
            return
        action, raw_id = parts[1], parts[2]
        try:
            letter_id = int(raw_id)
        except ValueError:
            return
        letter = await db.get_letter(letter_id)
        if letter is None:
            await _ack(cb, t("common.cancelled"))
            return
        to = letter["to_username"]

        if action == "edit":
            if letter["status"] != "draft":
                await _ack(cb, t("letter.edit_gone"))
                return
            await state.set_state(UI.waiting_letter_text)
            await state.update_data(
                letter_id=letter_id,
                draft_chat=cb.message.chat.id,
                draft_msg=cb.message.message_id)
            await _ack(cb)
            await cb.message.answer(t("letter.edit_ask"))
            # A code block is the closest thing to an editor a bot can offer:
            # the client puts a «copy» button on it, so the owner copies the
            # text, fixes it and sends it back.
            await cb.message.answer(
                f"<pre>{escape_html(letter['body'])}</pre>", parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=t("letter.edit_cancel"),
                        callback_data=f"lt:cancel_edit:{letter_id}")]]))
            return

        if action == "cancel_edit":
            await state.clear()
            await _ack(cb, t("letter.edit_dropped"))
            try:
                await cb.message.edit_text(t("letter.edit_dropped"))
            except Exception:
                pass
            return

        if action == "save":
            data = await state.get_data()
            text = (data.get("pending") or "").strip()
            if not text:
                await _ack(cb, t("letter.edit_empty"))
                return
            updated = await db.update_letter_body(letter_id, text)
            await state.clear()
            if updated:
                lang = await i18n.lang_for_user(db, cb.from_user.id)
                fresh = await db.get_letter(letter_id)
                try:
                    await cb.bot.edit_message_text(
                        chat_id=data.get("draft_chat"),
                        message_id=data.get("draft_msg"),
                        text=letters_mod.review_text(lang, fresh),
                        parse_mode="HTML",
                        reply_markup=letters_mod.review_kb(letter_id, lang))
                except Exception as exc:
                    ev(f"letter draft refresh failed ({type(exc).__name__})")
            await _ack(cb, t("letter.edit_saved"))
            try:
                await cb.message.edit_text(t("letter.edit_saved"))
            except Exception:
                pass
            return

        # ok / no: the draft is settled either way, an open edit is over.
        await state.clear()
        if action == "ok":
            approved = await db.approve_letter(letter_id)
            text = (t("letter.approved", to=to) if approved
                    else t("common.cancelled"))
        else:
            await db.set_letter_result(letter_id, "cancelled",
                                       error="владелец удалил черновик")
            text = t("letter.dropped", to=to)
        await _ack(cb, text)
        try:
            await cb.message.edit_text(text)
        except Exception:
            pass

    @router.message(StateFilter(UI.waiting_letter_text))
    async def on_letter_edit_text(message: Message, state: FSMContext):
        """The corrected text of a draft: shown once more with «Сохранить»."""
        data = await state.get_data()
        text = (message.text or "").strip()
        if not text:
            await message.answer(t("letter.edit_empty"))
            return
        if len(text) > 3500:
            await message.answer(t("letter.edit_too_long"))
            return
        await state.update_data(pending=text)
        letter_id = int(data.get("letter_id") or 0)
        await message.answer(
            t("letter.edit_preview") + "\n\n<blockquote>"
            + escape_html(text) + "</blockquote>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=t("letter.edit_save"),
                    callback_data=f"lt:save:{letter_id}"),
                InlineKeyboardButton(
                    text=t("letter.edit_cancel"),
                    callback_data=f"lt:cancel_edit:{letter_id}")]]))

    @router.callback_query(F.data.startswith("pay:buy:"))
    async def cb_pay_buy(cb: CallbackQuery):
        """Chosen package -> confirm the terms before Telegram's invoice."""
        if not await _pay_gate(cb):
            return
        package = payments.find_package(cfg.stars_packages,
                                        cb.data.split(":", 2)[2])
        if package is None or not cfg.payments_enabled:
            await _ack(cb, t("limit.package_gone"))
            return
        await _show_screen(
            cb,
            t("pay.choose_text", messages=package.messages, stars=package.stars),
            pay_confirm_kb(package.messages, package.stars))

    @router.callback_query(F.data == "pay:terms")
    async def cb_pay_terms(cb: CallbackQuery):
        # Terms are plain text (parse_mode off): arbitrary owner wording must
        # not be read as markup. The screen replaces the one it was opened from.
        await _show_screen(
            cb, payments.terms_text(cfg.share_bonus_percent,
                                    cfg.share_bonus_per_day),
            parse_mode=None,
            kb=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("common.back"),
                                     callback_data="lim:topup")]]))

    @router.callback_query(F.data.startswith("pay:go:"))
    async def cb_pay_go(cb: CallbackQuery, bot):
        """Sends the Stars invoice (currency XTR, empty provider token).

        The callback carries the price the confirm screen showed (the buyer's
        consent), so a catalog change while that screen sits in the chat
        refuses the sale instead of charging a sum he never confirmed.
        """
        await _ack(cb)
        if not await _pay_gate(cb):
            return
        try:
            _, _, messages_text, stars_text = cb.data.split(":", 3)
            shown_stars = int(stars_text)
        except (TypeError, ValueError):
            await _ack(cb, t("limit.package_missing"))
            return
        package = payments.find_package(cfg.stars_packages, messages_text)
        if package is None or not cfg.payments_enabled:
            await _ack(cb, t("limit.package_missing"))
            return
        if package.stars != shown_stars:
            ev(f"invoice refused user_id={cb.from_user.id} "
               f"reason=price_changed messages={package.messages} "
               f"shown={shown_stars} now={package.stars}")
            await _ack(cb, t("pay.price_changed"))
            return
        user = cb.from_user
        try:
            await bot.send_invoice(
                chat_id=user.id,
                title=payments.invoice_title(package.messages),
                description=payments.invoice_description(
                    package.messages, package.stars),
                payload=payments.payload_encode(
                    user.id, package.messages, package.stars),
                currency="XTR",
                prices=[LabeledPrice(
                    label=payments.price_label(package.messages),
                    amount=package.stars)],
                provider_token="",
            )
        except Exception as exc:
            ev(f"invoice send failed user_id={user.id}: {type(exc).__name__}")
            await _ack(cb, t("pay.invoice_failed"))
            return
        ev(f"invoice sent user_id={user.id} messages={package.messages} "
           f"stars={package.stars}")
        await _rec(db, user.id, "payment_invoice",
                   f"{package.messages}/{package.stars} stars")

    @router.pre_checkout_query()
    async def on_pre_checkout(query: PreCheckoutQuery, bot):
        """Answers Telegram within 10 s; the payload is re-validated, not trusted.

        A blocked plan is refused here, before the Stars are taken: the button
        is closed for it, but an invoice issued earlier can still be paid from
        the chat history. The remaining race (a block landing between this
        answer and the receipt) is handled by `stars.credit`, which refunds.
        """
        info = payments.payload_decode(query.invoice_payload)
        package = (payments.find_package(cfg.stars_packages, info["messages"])
                   if info else None)
        blocked = False
        if info and info["user_id"] == query.from_user.id:
            row = await db.get_user(query.from_user.id)
            blocked = row is not None and row["plan"] == "blocked"
        ok = bool(
            info and package and not blocked
            and info["user_id"] == query.from_user.id
            and package.stars == info["stars"] == query.total_amount
            and query.currency == "XTR")
        error = (None if ok else
                 t("pay.blocked") if blocked else t("pay.stale"))
        try:
            await bot.answer_pre_checkout_query(query.id, ok=ok,
                                                error_message=error)
        except Exception as exc:
            ev(f"pre_checkout answer failed user_id={query.from_user.id}: "
               f"{type(exc).__name__}")
            return
        ev(f"pre_checkout user_id={query.from_user.id} ok={ok}"
           f"{' reason=blocked' if blocked else ''}")
        if blocked:
            await _rec(db, query.from_user.id, "payment_rejected",
                       f"blocked plan, pre-checkout refused, "
                       f"stars={info['stars']}")

    @router.message(F.successful_payment)
    async def on_paid(message: Message, bot):
        """Credits messages on a successful Stars payment (idempotent).

        The credit lives in `service/stars.py` — the same function is used by
        the ledger pass (`getStarTransactions`) that repairs a purchase whose
        update was lost. Messages are granted only here; answering the
        pre-checkout query does not mean the payment succeeded, and the
        Telegram charge id makes a redelivered update a no-op.
        """
        paid = message.successful_payment
        user = message.from_user
        info = payments.payload_decode(paid.invoice_payload)
        package = (payments.find_package(cfg.stars_packages, info["messages"])
                   if info else None)
        if (paid.currency != "XTR" or not info or info["user_id"] != user.id
                or package is None or package.stars != info["stars"]
                or paid.total_amount != info["stars"]):
            ev(f"payment rejected user_id={user.id} reason=payload")
            await _rec(db, user.id, "payment_rejected", "payload")
            # Money may have moved: never let this stay a silent journal line.
            await alert_service.notify(
                "payment_issue", user_id=user.id, user_label=_user_tag(user),
                fields={"reason": "payload",
                        "stars": paid.total_amount, "messages": 0,
                        "charge": paid.telegram_payment_charge_id},
                dedup_key=f"payment_issue:{paid.telegram_payment_charge_id}",
                diagnostics=(f"user_id: {user.id}\n"
                             f"charge: {paid.telegram_payment_charge_id}\n"
                             f"currency: {paid.currency}\n"
                             f"amount: {paid.total_amount}\n"
                             f"payload: {paid.invoice_payload!r}\n"
                             f"reason: платёж не сходится с каталогом — "
                             f"проверьте и верните звёзды вручную"))
            await message.answer(t("pay.not_credited"))
            return
        await register_and_check(alert_service, db, cfg, user)
        result = await stars.credit(
            alert_service, bot, db, cfg, user_id=user.id, messages=package.messages,
            stars=package.stars, charge_id=paid.telegram_payment_charge_id,
            provider_id=paid.provider_payment_charge_id,
            payload=paid.invoice_payload, username=user.username,
            source="update")
        if result == "duplicate":
            ev(f"payment duplicate user_id={user.id}")
            await message.answer(t("pay.already"))
            return
        if result == "credited":
            row = await db.get_user(user.id)
            left = max(0, int(row["msg_limit"] or 0) - int(row["msg_used"] or 0))
            await message.answer(
                t("pay.paid", stars=package.stars, messages=package.messages,
                  left=left))
        elif result == "refunded":
            await message.answer(t("pay.refunded_blocked"))
        else:
            await message.answer(t("pay.refund_failed"))

    @router.callback_query(F.data == "pay:sos")
    async def cb_pay_sos(cb: CallbackQuery, bot):
        """A payment-support request: journal it and ping the admins."""
        if not await _pay_gate(cb):
            return
        user = cb.from_user
        await _rec(db, user.id, "payment_support_request", "requested")
        ev(f"payment support request user_id={user.id}")
        for admin_id in cfg.admin_ids:
            if admin_id == user.id:
                continue
            try:
                await bot.send_message(
                    admin_id,
                    t("pay.sos_admin",
                      user=escape_html(user.username) if user.username
                      else user.id,
                      user_id=user.id))
            except Exception:
                pass
        await _show_screen(cb, t("pay.sos_sent"), _menu_keyboard())


    @router.callback_query(F.data == "menu:help")
    async def cb_help(cb: CallbackQuery):
        await _show_screen(cb, t("help.toc"), help_kb())

    @router.callback_query(F.data.startswith("help:sec:"))
    async def cb_help_section(cb: CallbackQuery):
        """One help section as its own message.

        `help:sec:<code>` comes from the contents («⬅️ Назад» returns to the
        contents); `help:sec:<code>:<back>` comes from an «❔» button, and its
        «Назад» re-runs `<back>` — the screen the button was pressed on.
        """
        section, _, back = cb.data[len("help:sec:"):].partition(":")
        if section not in HELP_SECTIONS:
            await _ack(cb, t("common.unavailable"))
            return
        # `bot` is the single template value every section gets: the mention
        # grammar names the bot's own @username, and a hardcoded one would rot.
        body = t(f"help.{section}.text", bot=cfg.bot_username or "…",
                 **({"percent": cfg.share_bonus_percent,
                     "per_day": cfg.share_bonus_per_day,
                     "hours": max(1, round(int(getattr(
                         cfg, "share_hold_minutes", 0) or 0) / 60))}
                    if section in ("limits", "share") else {}))
        if section == "addchat":
            # The invite-link recipe is shared with the chat-picker error:
            # one wording means one place to fix it.
            body = body + "\n\n" + t("add.howto_invite")
        kb = (_contact_kb(cfg.support_contact, back or None)
              if section == "contact" else help_section_kb(back or None))
        await _show_screen(cb, body, kb)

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

    # ── callbacks: admin invites ──────────────────────────────────────────
    @router.callback_query(F.data == "menu:invites")
    async def cb_invites(cb: CallbackQuery):
        # Кнопка убрана из меню (приглашения живут в «Панели»); обработчик
        # оставлен для старых клавиатур, уже отправленных в чат.
        if not cfg.is_admin(cb.from_user.id):
            await _ack(cb, t("common.unavailable"))
            return
        await _show_screen(
            cb,
            t("invites.panel"),
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t("invites.open"),
                                      callback_data="adm:inv")],
                [InlineKeyboardButton(text=t("common.back_menu"), callback_data="menu:main")],
            ]))

    # ── callbacks: add chat ───────────────────────────────────────────────
    @router.callback_query(F.data == "chat:add")
    async def cb_chat_add(cb: CallbackQuery, state: FSMContext):
        await _ack(cb)
        row, is_admin, ok, _ = await may_spend(alert_service, db, cfg, cb.from_user)
        if not ok:
            await cb.message.answer(_no_access_text())
            return
        await _open_add_chat(cb.message, state, is_novice(row, is_admin),
                             db=db, user_id=cb.from_user.id)

    # ── callbacks: per-chat ───────────────────────────────────────────────
    @router.callback_query(F.data.startswith("chat:"))
    async def cb_chat(cb: CallbackQuery):
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = cb.data.split(":")
        if parts[1] == "del" and len(parts) == 3:
            row_id = parts[2]
            chat_row = await db.get_chat_for_owner_reader(
                row_id, cb.from_user.id, _user_reader(cb.from_user))
            if chat_row is None:
                await _ack(cb, t("common.chat_not_found"))
                return
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t("card.delete"),
                                      callback_data=f"chat:delok:{row_id}")],
                [InlineKeyboardButton(text=t("common.back"),
                                      callback_data=f"sumset:{row_id}")],
            ])
            await _show_screen(
                cb, t("chat.delete_confirm", title=_chat_title_html(chat_row)), kb)
            return
        if parts[1] == "delok" and len(parts) == 3:
            chat_row = await db.get_chat_for_owner_reader(
                parts[2], cb.from_user.id, _user_reader(cb.from_user))
            title = (_chat_title(chat_row) if chat_row is not None
                     else f"row={parts[2]}")
            result = await db.delete_chat(parts[2], cb.from_user.id)
            if result['found']:
                ev(f"chat removed user_id={cb.from_user.id} row={parts[2]} "
                   f"schedules={result['schedules']} filters={result['filters']} "
                   f"summaries={result['summaries']} files={len(result['files'])}")
                await _rec(db, cb.from_user.id, "chat_removed",
                           f"{title} schedules={result['schedules']} "
                           f"filters={result['filters']} "
                           f"summaries={result['summaries']}")
                # The history rows are gone, so their saved reports are too:
                # an orphan file is unreachable from the UI. A file still
                # referenced by another summary row survives (db said so).
                for path in result['files']:
                    try:
                        os.remove(path)
                    except OSError as exc:
                        ev(f"report file not removed: {type(exc).__name__}")
                # Deleting the chat deleted its schedules rows: the running
                # scheduler must forget them now, not at the next restart.
                if result['schedules'] and scheduler is not None:
                    try:
                        await scheduler.reload()
                    except Exception as exc:
                        ev(f"schedule reload failed: {type(exc).__name__}")
            note = (t("chat.deleted_full", title=escape_html(title),
                      schedules=result['schedules'], filters=result['filters'],
                      summaries=result['summaries'])
                    if result['found'] else t("common.chat_not_found"))
            # The list is where the chat was opened from, so it is where the
            # flow ends: a bare «Удалено.» would leave the user without buttons.
            text, kb = await _chat_list_view(db, cb.from_user,
                                             _user_reader(cb.from_user), note=note)
            await _show_screen(cb, text, kb)
            return
        if len(parts) != 2 or not parts[1].isdigit():
            return
        chat_row = await db.get_chat_for_owner_reader(
            parts[1], cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        # Opening the chat acknowledges its summaries: clear the list's 🔥.
        await db.mark_chat_seen(cb.from_user.id, chat_row["chat_id"])
        await _show_summary_menu(cb, db, cfg, cb.from_user.id, chat_row)

    @router.callback_query(F.data.startswith("sumset:"))
    async def cb_chat_settings(cb: CallbackQuery, state: FSMContext):
        """«Настройки саммари» одного чата: редкие действия по этому чату."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        # Незавершённый ввод не должен тянуться за экраном.
        await state.clear()
        chat_row = await db.get_chat_for_owner_reader(
            cb.data.split(":", 1)[1], cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        await _show_screen(
            cb, t("card.settings_title", title=_chat_title_html(chat_row)),
            _chat_settings_kb(chat_row["id"],
                              _row_field(chat_row, "topic_title"),
                              rag_admin=(cfg.rag_enabled
                                         and cfg.is_admin(cb.from_user.id))))

    # ── «🧵 Тема»: which forum topic the chat is about ────────────────────
    async def _topic_screen(cb: CallbackQuery, chat_row, note: str = None):
        topics, reason = await _chat_topics(db, cfg, readers, chat_row)
        current = _row_field(chat_row, "topic_id")
        await _show_screen(
            cb, _topics_text(chat_row, topics, current, reason, note),
            _topics_kb(chat_row["id"], topics or [], current, reason))

    @router.callback_query(F.data.startswith("topic:"))
    async def cb_chat_topic(cb: CallbackQuery):
        if not await check_access(alert_service, db, cfg, cb):
            return
        chat_row = await db.get_chat_for_owner_reader(
            cb.data.split(":", 1)[1], cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        await _topic_screen(cb, chat_row)

    @router.callback_query(F.data.startswith("topicset:"))
    async def cb_topic_set(cb: CallbackQuery):
        """Pins one topic: the run reads it and the copy goes back into it."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = cb.data.split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            await _ack(cb)
            return
        chat_row = await db.get_chat_for_owner_reader(
            parts[1], cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        topics, reason = await _chat_topics(db, cfg, readers, chat_row)
        topic_id = int(parts[2])
        chosen = next((item for item in topics or [] if item["id"] == topic_id),
                      None)
        if reason is not None or chosen is None:
            # The list changed between the screen and the press (a topic was
            # closed or deleted): show the fresh one instead of storing an id
            # that no longer answers.
            await _ack(cb, t("topic.gone"))
            await _topic_screen(cb, chat_row)
            return
        await db.set_chat_topic(cb.from_user.id, chat_row["chat_id"],
                                topic_id, chosen["title"])
        ev(f"chat topic set user_id={cb.from_user.id} "
           f"chat={_chat_title(chat_row)} topic={topic_id}")
        await _rec(db, cb.from_user.id, "prefs_changed",
                   f"topic={topic_id} chat={chat_row['chat_id']}")
        chat_row = await db.get_chat_for_owner_reader(
            parts[1], cb.from_user.id, _user_reader(cb.from_user))
        await _topic_screen(cb, chat_row, note=t(
            "topic.set", topic=escape_html(_short_topic(chosen["title"], 40))))

    @router.callback_query(F.data.startswith("topicclr:"))
    async def cb_topic_clear(cb: CallbackQuery):
        """Back to the whole chat (every topic mixed, as before)."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        chat_row = await db.get_chat_for_owner_reader(
            cb.data.split(":", 1)[1], cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        await db.set_chat_topic(cb.from_user.id, chat_row["chat_id"], None)
        ev(f"chat topic cleared user_id={cb.from_user.id} "
           f"chat={_chat_title(chat_row)}")
        await _rec(db, cb.from_user.id, "prefs_changed",
                   f"topic=none chat={chat_row['chat_id']}")
        chat_row = await db.get_chat_for_owner_reader(
            chat_row["id"], cb.from_user.id, _user_reader(cb.from_user))
        await _topic_screen(cb, chat_row, note=t("topic.cleared"))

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
                chosen = await verify_reused_reader(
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

    @router.callback_query(F.data.startswith("period:"))
    async def cb_period(cb: CallbackQuery):
        # Kept for inline menus still sitting in the chat history: «period:{id}»
        # is the send screen, now reached by a plain chat tap.
        if not await check_access(alert_service, db, cfg, cb):
            return
        _, row_id = cb.data.split(":", 1)
        chat_row = await db.get_chat_for_owner_reader(
            row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        await db.mark_chat_seen(cb.from_user.id, chat_row["chat_id"])
        await _show_summary_menu(cb, db, cfg, cb.from_user.id, chat_row)

    @router.callback_query(F.data.startswith("pubarm:"))
    async def cb_pub_arm(cb: CallbackQuery):
        """Old one-shot «📣 Публиковать в исходном чате» toggle.

        The button is gone: publishing is the «Опубликовать» button under a
        ready summary. The handler answers keyboards already sitting in the chat.
        """
        await _ack(cb, t("period.publish_moved"))

    @router.callback_query(F.data.startswith("sum:"))
    async def cb_sum(cb: CallbackQuery, state: FSMContext, bot):
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = cb.data.split(":")
        if len(parts) != 3:
            await _ack(cb)
            return
        row_id, period = parts[1], parts[2]
        chat_row = await db.get_chat_for_owner_reader(
            row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        if period == "custom":
            await state.set_state(UI.waiting_custom_period)
            await state.update_data(chat_row_id=chat_row["id"],
                                    custom_value=None, custom_unit=None)
            ev(f"summary custom_prompt user_id={cb.from_user.id} chat={_chat_title(chat_row)}")
            await _show_screen(cb, t("period.custom_help"),
                               custom_period_kb(chat_row["id"]))
            return
        if period == "last":
            # No empty case any more: the screen always offers a period to run
            # (see `_last_period` — the user's own last one or DEFAULT_PERIOD).
            period = await _last_period(db, cb.from_user.id)
        parsed = main.parse_chat_command_args("sum " + period)
        if parsed is None:
            await _ack(cb, t("period.unknown"))
            return
        await _run_summary(core, ops_channel, alert_service, runner_state, cb, bot, db, cfg, readers,
                           cb.from_user, chat_row,
                           parsed, state=state, period=period,
                           publish_cache=publish_cache, inline_cache=inline_cache)

    # ── truncation warning: confirm / cancel ──────────────────────────────
    @router.callback_query(F.data.startswith("sumok:"))
    async def cb_sum_ok(cb: CallbackQuery, state: FSMContext, bot):
        """«Продолжить» on the truncation warning: run the pending period."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        data = await state.get_data()
        code = data.get("pending_code")
        await state.update_data(pending_code=None)
        row_id = cb.data.split(":", 1)[1]
        chat_row = await db.get_chat_for_owner_reader(
            row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None or not code:
            await _ack(cb, t("sum.not_found"))
            return
        parsed = main.parse_chat_command_args("sum " + code)
        if parsed is None:
            await _ack(cb, t("sum.period_unknown"))
            return
        await _run_summary(core, ops_channel, alert_service, runner_state, cb, bot, db, cfg, readers,
                           cb.from_user, chat_row,
                           parsed, state=state, period=code, guard=False,
                           small_ok=True, publish_cache=publish_cache,
                           inline_cache=inline_cache)

    @router.callback_query(F.data.startswith("sumno:"))
    async def cb_sum_no(cb: CallbackQuery, state: FSMContext):
        """«Отмена» on the truncation warning: back to the send screen.

        The warning is a message of its own under the period screen, so a plain
        toast would leave the user looking at a question he just refused. The
        message he pressed turns back into the period screen — the place the
        request started from — and the period choice is one tap away again.
        """
        await state.update_data(pending_code=None)
        row_id = cb.data.split(":", 1)[1]
        chat_row = await db.get_chat_for_owner_reader(
            row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            # The chat was deleted between the warning and the refusal.
            await _ack(cb, t("common.cancelled"))
            return
        await _show_summary_menu(cb, db, cfg, cb.from_user.id, chat_row)

    # ── answer to a HELD run: the period is bigger than the limit ─────────
    @router.callback_query(F.data == "truncyes")
    async def cb_trunc_yes(cb: CallbackQuery, bot):
        """«✅ Продолжить (N)»: finish the held run on the messages already read.

        Nothing was charged and no tokens were spent while the question stood;
        the answer calls the model on the read the hold kept in the run cache,
        so the chat is not read a second time.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        if runner.pending_truncation(runner_state, cb.from_user.id) is None:
            await _ack(cb, t("trunc.expired"))
            return
        await _ack(cb)
        try:
            # Drop the buttons: the question is answered, a second press must
            # not start the run twice.
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await runner.continue_truncation(core, ops_channel, alert_service, runner_state, cfg, db, bot, readers,
                                         cb.from_user.id,
                                         publish_cache=publish_cache,
                                         inline_cache=inline_cache)

    @router.callback_query(F.data == "truncno")
    async def cb_trunc_no(cb: CallbackQuery):
        """«❌ Отмена» on a held run: drop it, free the read, charge nothing."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        if runner.drop_truncation(runner_state, cb.from_user.id) is None:
            await _ack(cb, t("trunc.expired"))
            return
        await _ack(cb)
        try:
            # Turn the question into the way out: the chat list is one tap
            # away, where the period screen offers a shorter period or a count.
            await cb.message.edit_text(
                t("trunc.cancelled"),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=t("menu.chats"),
                                         callback_data="menu:chats")]]))
        except Exception:
            pass

    # ── «Опубликовать» под готовым саммари ────────────────────────────────
    def _publish_target(data: str) -> tuple:
        """`(chat_id, summary_id)` from `prefix:<chat>[:<summary>]`."""
        parts = str(data or "").split(":")
        try:
            chat_id = int(parts[1])
        except (IndexError, ValueError):
            chat_id = 0
        summary_id = None
        if len(parts) > 2 and parts[2].isdigit():
            summary_id = int(parts[2])
        return chat_id, summary_id

    def _publish_chat_id(data: str) -> int:
        return _publish_target(data)[0]

    @router.callback_query(F.data.startswith(("pubsend:", "pubok:", "pubno:")))
    async def cb_publish_gone(cb: CallbackQuery):
        """Старая кнопка «Опубликовать»: с аккаунта сервиса больше не публикуем.

        Кнопки в истории живут вечно, поэтому любое из трёх старых нажатий
        («Опубликовать», «Да», «Нет») получает объяснение, а не молчание и не
        публикацию: саммари уходит в чат только от аккаунта самого
        пользователя — «📤 Отправить саммари в чат», ручная пересылка и «Вернуть
        N % сообщений» или (у владельца сервиса) «📣 Опубликовать».

        Новые кнопки идут другими callback'ами (`pubask:`/`pubgo:`/`pubskip:`)
        намеренно: старые «Да» из истории не должны выстрелить постом в чужой
        чат спустя месяцы.
        """
        await _ack(cb, t("run.publish_gone"))
        try:
            await cb.message.edit_text(t("run.publish_gone"))
        except TelegramBadRequest:
            await cb.message.answer(t("run.publish_gone"))

    # «📣 Опубликовать» у владельца сервиса: пост идёт с аккаунта-читателя тем
    # же путём, что у планового прогона с галкой «📣 Публиковать в исходном
    # чате» — приветствие на языке чата, анти-flood пауза, состояние доставки,
    # защита от второй копии. Гостю кнопки нет: у него саммари уходит от его
    # собственного аккаунта, а возврат считается по этому факту.
    def _publish_status_text(status: str, title: str) -> str:
        """Итог публикации одной строкой — и для кнопки, и для текста."""
        return {
            runner.PUBLISHED: t("run.publish_done", title=escape_html(title)),
            runner.PUBLISH_BUSY: t("run.publish_busy"),
            runner.PUBLISH_DUPLICATE: t("run.publish_duplicate",
                                        title=escape_html(title)),
            runner.PUBLISH_BLOCKED: t("run.publish_blocked"),
            runner.PUBLISH_PAUSED: t("run.publish_paused"),
            runner.PUBLISH_TOO_SHORT: t("run.publish_too_short"),
            runner.PUBLISH_EMPTY: t("run.publish_none"),
            runner.PUBLISH_UNAVAILABLE: t("run.publish_unavailable"),
        }.get(status, t("run.publish_failed"))

    @router.callback_query(F.data.startswith("pubask:"))
    async def cb_publish_ask(cb: CallbackQuery):
        """Экран перед постом: свой текст в шапку или публиковать как есть.

        Старое «Да/Нет» убрано (решение владельца, 23.11.2026): одно нажатие
        уже было подтверждением, а второй вопрос о том же — лишний шаг. Вместо
        него один выбор, который и решает, каким будет пост.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        if not cfg.is_admin(cb.from_user.id):
            # Кнопка живёт в истории: нажатие может прийти и от бывшего админа.
            await _ack(cb, t("common.unavailable"))
            return
        chat_id, summary_id = _publish_target(cb.data)
        payload = await _publish_payload(db, cb.from_user.id, chat_id,
                                         summary_id)
        if payload is None:
            await _ack(cb, t("run.publish_none"))
            return
        title = str(payload.get("chat_name") or chat_id)
        suffix = f":{summary_id}" if summary_id else ""
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t("run.publish_note_without"),
                                  callback_data=f"pubgo:{chat_id}{suffix}"),
             InlineKeyboardButton(text=t("run.publish_note_with"),
                                  callback_data=f"pubnote:{chat_id}{suffix}")],
            # A way out: the screen is a new message under the digest, and a
            # person who changed his mind must not have to abandon the flow.
            [InlineKeyboardButton(text=t("common.cancel"),
                                  callback_data=f"pubskip:{chat_id}{suffix}")],
        ])
        # Новым сообщением, а не правкой: под кнопкой лежит само саммари
        # (rich-сообщение под спойлером), и правка уничтожила бы его.
        await _ack(cb)
        await cb.message.answer(
            t("run.publish_note_prompt", title=escape_html(title)),
            reply_markup=kb)

    @router.callback_query(F.data.startswith("pubnote:"))
    async def cb_publish_note(cb: CallbackQuery, state: FSMContext):
        """«Добавить текст»: ждём текст одним сообщением, потом публикуем."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        if not cfg.is_admin(cb.from_user.id):
            await _ack(cb, t("common.unavailable"))
            return
        chat_id, summary_id = _publish_target(cb.data)
        payload = await _publish_payload(db, cb.from_user.id, chat_id,
                                         summary_id)
        if payload is None:
            await _show_screen(cb, t("run.publish_none"))
            return
        title = str(payload.get("chat_name") or chat_id)
        await state.set_state(UI.waiting_publish_note)
        await state.update_data(chat_id=chat_id, title=title,
                                summary_id=summary_id)
        suffix = f":{summary_id}" if summary_id else ""
        await _show_screen(
            cb, t("run.publish_note_wait", title=escape_html(title)),
            kb=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("common.cancel"),
                                     callback_data=f"pubskip:{chat_id}{suffix}")]]))

    @router.message(StateFilter(UI.waiting_publish_note), F.text,
                    ~F.text.startswith("/"))
    async def on_publish_note_text(message: Message, state: FSMContext):
        """The owner's text for the header: it goes into the post, then out."""
        data = await state.get_data()
        chat_id = int(data.get("chat_id") or 0)
        summary_id = data.get("summary_id")
        title = str(data.get("title") or chat_id)
        note = " ".join((message.text or "").split())
        if not note:
            await message.answer(t("run.publish_note_empty"))
            return
        if len(note) > runner.NOTE_MAX_CHARS:
            await message.answer(t("run.publish_note_too_long",
                                   limit=runner.NOTE_MAX_CHARS))
            return
        await state.clear()
        payload = await _publish_payload(db, message.from_user.id, chat_id,
                                         summary_id)
        if payload is None:
            await message.answer(t("run.publish_none"))
            return
        notice = await message.answer(
            t("run.publish_progress", title=escape_html(title)))
        status = await runner.publish_to_source(
            alert_service, runner_state, cfg, db, readers, message.from_user.id, chat_id, payload,
            note=note, publish_cache=publish_cache,
            inline_cache=inline_cache)
        ev(f"source published by button user_id={message.from_user.id} "
           f"chat_id={chat_id} status={status} note={len(note)}")
        text = _publish_status_text(status, title)
        try:
            await notice.edit_text(text)
        except TelegramBadRequest:
            await message.answer(text)

    @router.callback_query(F.data.startswith("pubgo:"))
    async def cb_publish_go(cb: CallbackQuery):
        """«Без текста»: публикуем и правим окно подтверждения итогом.

        Публикация идёт до минуты. Кнопки снимаются СРАЗУ (окно становится
        «⏳ Публикую…»), иначе оно выглядит неотвеченным и по нему жмут ещё
        раз — от второй копии защищает только `PUBLISH_IN_FLIGHT`, и то лишь
        пока первый пост в полёте.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        if not cfg.is_admin(cb.from_user.id):
            await _ack(cb, t("common.unavailable"))
            return
        chat_id, summary_id = _publish_target(cb.data)
        payload = await _publish_payload(db, cb.from_user.id, chat_id,
                                         summary_id)
        if payload is None:
            await _show_screen(cb, t("run.publish_none"))
            return
        title = str(payload.get("chat_name") or chat_id)
        # The press is answered here; the result edits the same message. A
        # second `_ack` would be a second answer to one query, and Telegram
        # keeps only the first.
        await _show_screen(cb, t("run.publish_progress",
                                 title=escape_html(title)))
        status = await runner.publish_to_source(
            alert_service, runner_state, cfg, db, readers, cb.from_user.id, chat_id, payload,
            publish_cache=publish_cache, inline_cache=inline_cache)
        text = _publish_status_text(status, title)
        ev(f"source published by button user_id={cb.from_user.id} "
           f"chat_id={chat_id} status={status}")
        try:
            await cb.message.edit_text(text)
        except TelegramBadRequest:
            await cb.message.answer(text)

    @router.callback_query(F.data.startswith("pubskip:"))
    async def cb_publish_skip(cb: CallbackQuery, state: FSMContext):
        """«Отмена»: закрыть окно, ничего не отправляя.

        The state is cleared here too: otherwise the next plain message the
        owner sends would be taken as the header text of a post he cancelled.
        """
        await state.clear()
        await _show_screen(cb, t("common.cancelled"),
                           toast=t("common.cancelled"))

    # ── share: «📤 Отправить саммари в чат» и возврат за рекламу ──────────────────
    @router.callback_query(F.data.startswith("shareask:"))
    async def cb_share_ask(cb: CallbackQuery):
        """«📤 Отправить саммари в чат»: короткое объяснение и выбор чата.

        Один шаг вместо прежней вилки «добавить текст / без текста» (владелец,
        02.12.2026): шаг текста убран из гостевого пути — именно на нём гость
        застревал (находка 5 аудита). Саммари уходит без шапки, а саму отправку
        Telegram подтверждает (`chosen_inline_result`), поэтому второй кнопки
        «Без текста» тоже не нужно. Ручная пересылка из потока убрана; её
        обработчики (`sharego:`, `sharenote:`, `sharecheck:`) остаются для
        старых клавиатур.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        if cfg.is_admin(cb.from_user.id):
            # The owner's account can publish through the chat's reader
            # account, so his share is the same direct post as «Опубликовать».
            # Inline rich results are silently unsendable in Telegram Android
            # (tdlib/telegram-bot-api#859), so the owner must not depend on
            # the inline picker; guests keep it (the only way from their own
            # account).
            await cb_publish_ask(cb)
            return
        chat_id, summary_id = _publish_target(cb.data)
        payload = await _publish_payload(db, cb.from_user.id, chat_id,
                                         summary_id)
        if payload is None:
            await _ack(cb, t("run.publish_none"))
            return
        title = str(payload.get("chat_name") or chat_id)
        token = (share_note_put(ui_state, cb.from_user.id, chat_id, "",
                                summary_id=summary_id)
                 if summary_id else "")
        await _ack(cb)
        await cb.message.answer(
            t("run.share_ask", percent=cfg.share_bonus_percent),
            reply_markup=_share_pick_kb(chat_id, title, token))

    @router.callback_query(F.data.startswith("sharego:"))
    async def cb_share_go(cb: CallbackQuery, state: FSMContext):
        """«Без текста»: the picker opens, the share goes as the digest is."""
        await state.clear()
        chat_id, summary_id = _publish_target(cb.data)
        payload = await _publish_payload(db, cb.from_user.id, chat_id,
                                         summary_id)
        title = str((payload or {}).get("chat_name") or chat_id)
        token = (share_note_put(ui_state, cb.from_user.id, chat_id, "",
                                summary_id=summary_id)
                 if summary_id else "")
        await _show_screen(cb, t("run.share_pick_prompt"),
                           kb=_share_pick_kb(chat_id, title, token))

    @router.callback_query(F.data.startswith("sharenote:"))
    async def cb_share_note(cb: CallbackQuery, state: FSMContext):
        """«Добавить текст»: we wait for the line, then offer the picker."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        chat_id, summary_id = _publish_target(cb.data)
        payload = await _publish_payload(db, cb.from_user.id, chat_id,
                                         summary_id)
        if payload is None:
            await _show_screen(cb, t("run.publish_none"))
            return
        title = str(payload.get("chat_name") or chat_id)
        await state.set_state(UI.waiting_share_note)
        await state.update_data(chat_id=chat_id, title=title,
                                summary_id=summary_id)
        await _show_screen(
            cb, t("run.publish_note_wait", title=escape_html(title)),
            kb=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("common.cancel"),
                                     callback_data="sharecancel")]]))

    @router.callback_query(F.data == "sharecancel")
    async def cb_share_cancel(cb: CallbackQuery, state: FSMContext):
        """«Отмена»: forget the typed line, keep the state clean."""
        await state.clear()
        await _show_screen(cb, t("common.cancelled"),
                           toast=t("common.cancelled"))

    @router.message(StateFilter(UI.waiting_share_note), F.text,
                    ~F.text.startswith("/"))
    async def on_share_note_text(message: Message, state: FSMContext):
        """The typed header line: remembered for the very next inline share."""
        data = await state.get_data()
        chat_id = int(data.get("chat_id") or 0)
        summary_id = data.get("summary_id")
        title = str(data.get("title") or chat_id)
        note = " ".join((message.text or "").split())
        if not note:
            await message.answer(t("run.publish_note_empty"))
            return
        if len(note) > runner.NOTE_MAX_CHARS:
            await message.answer(t("run.publish_note_too_long",
                                   limit=runner.NOTE_MAX_CHARS))
            return
        await state.clear()
        token = share_note_put(ui_state, message.from_user.id, chat_id, note,
                               summary_id=summary_id)
        await message.answer(
            t("run.share_note_ready", title=escape_html(title)),
            reply_markup=_share_pick_kb(chat_id, title, token))

    async def _claim_share(owner_id: int, summary_id: int,
                           source: str) -> tuple:
        """`(refunded, reason, spent, amount)` — verify the copy, then wait.

        The reward is a REFUND, not a grant: the run charged its analysed
        messages (`summaries.messages`), and `share_bonus_percent` of that
        charge comes back to the budget. So the user must have spent real
        messages on the analysis first; there is nothing to farm.

        The copy must be found **in the summary's own chat** — the owner's rule
        («цитирование строго в исходный чат»). The chat comes from the summary
        row, never from the caller: a share into any other chat is not found and
        is not paid. One refund per summary (`db.add_share_bonus` refuses a
        repeat), and a scan is rate-limited because it costs the shared reader
        account a history request.

        The messages are NOT returned here. The claim stores the proof and the
        moment the copy must still be seen (`BOT_SHARE_HOLD_MINUTES`, a day),
        and `recheck_shares` pays out then: a digest deleted an hour after the
        press spread nothing, and paying first and taking back later put the
        user in debt he did not choose (owner's rule, 24.11.2026). `refunded`
        is non-zero only when the hold period is switched off.
        """
        summary_id = int(summary_id)
        owner_id = int(owner_id)
        if await db.share_bonus_paid(owner_id, summary_id):
            return 0, "already", 0, 0
        row = await db.get_summary(summary_id, owner_id)
        if row is None:
            return 0, "no_summary", 0, 0
        user = await db.get_user(owner_id)
        if user is None or user["plan"] == "blocked":
            return 0, "blocked", 0, 0
        spent = int(row["messages"] or 0)
        percent = max(0, min(100, int(cfg.share_bonus_percent or 0)))
        if spent <= 0 or percent <= 0:
            return 0, "nothing", 0, 0
        cap = max(1, int(cfg.share_bonus_per_day or 1))
        if await db.count_share_bonus(owner_id, quota.day_key()) >= cap:
            return 0, "daily", 0, 0
        source_chat = int(row["chat_id"])
        payload = runner.payload_from_row(row)
        if payload is None:
            return 0, "no_summary", 0, 0
        reader = (readers or {}).get(engine.reader_key(cfg, owner_id))
        if reader is None:
            return 0, "unavailable", 0, 0
        key = (owner_id, source_chat)
        now = time.monotonic()
        stamp = ui_state.share_checks.get(key)
        if stamp is not None and now - stamp < SHARE_CHECK_COOLDOWN:
            return 0, "soon", 0, 0
        # The stamp goes before the reading: repeated taps must not queue
        # history requests on the shared reader account.
        ui_state.share_checks[key] = now
        if source == "inline" and SHARE_INLINE_DELAY > 0:
            # The pick is reported before the message is guaranteed to be in the
            # chat: one brief wait, then the escalating look.
            await asyncio.sleep(SHARE_INLINE_DELAY)
        verdict, proof_id = await _verify_forward(
            reader, source_chat, owner_id, payload,
            bot_id=int(getattr(cfg, "bot_id", 0) or 0),
            ours=await db.publication_msg_ids(owner_id, source_chat))
        if verdict != "ok":
            ev(f"share check failed user_id={owner_id} summary={summary_id} "
               f"chat={source_chat} verdict={verdict}")
            return 0, ("unavailable" if verdict == "unavailable" else "not_found"), 0, 0
        # Rounded UP: the owner's rule. A half of an odd number goes to the
        # user, so 199 messages at 50 % return 100, not 99.
        amount = (spent * percent + 99) // 100
        if amount <= 0:
            return 0, "nothing", 0, 0
        # The claim is armed here: `recheck_at` is the moment the copy must
        # still be in the chat, and what that check finds decides the payment.
        # 0 minutes in the settings means «pay at once, never look again».
        hold = int(getattr(cfg, "share_hold_minutes", 0) or 0)
        recheck_at = None
        state = "kept"
        if hold > 0:
            recheck_at = _iso_utc(datetime.now(timezone.utc)
                                  + timedelta(minutes=hold))
            state = "pending"
        if not await db.add_share_bonus(owner_id, summary_id, source, amount,
                                        chat_id=source_chat, msg_id=proof_id,
                                        state=state, recheck_at=recheck_at):
            return 0, "already", 0, 0
        if hold > 0:
            await _rec(db, owner_id, "share_claim",
                       f"summary={summary_id} chat={source_chat} "
                       f"{amount}/{spent} ({source}) hold={hold}m")
            ev(f"share claim user_id={owner_id} summary={summary_id} "
               f"{amount}/{spent} source={source} hold={hold}m")
            return 0, "pending", spent, amount
        refunded = await db.refund_messages(owner_id, amount)
        # What the budget really returned (it never returns more than the user
        # had spent).
        await db.set_share_refunded(owner_id, summary_id, refunded)
        if refunded <= 0:
            # Nothing came back, so there is nothing to report either.
            await db.settle_share_bonus(
                await db.get_share_bonus_id(owner_id, summary_id), "kept")
        await _rec(db, owner_id, "share_refund",
                   f"summary={summary_id} chat={source_chat} "
                   f"+{refunded}/{spent} ({source})")
        ev(f"share refund user_id={owner_id} summary={summary_id} "
           f"+{refunded}/{spent} source={source}")
        return refunded, "", spent, amount

    def _share_note(refunded: int, reason: str, spent: int,
                    amount: int = 0) -> str:
        if reason == "pending":
            hold = max(1, round(int(getattr(cfg, "share_hold_minutes", 0)
                                   or 0) / 60))
            return t("share.refund_pending", amount=amount or spent,
                     spent=spent, hours=hold)
        if refunded:
            return t("share.refund_ok", amount=refunded, spent=spent)
        percent = max(0, min(100, int(getattr(cfg, "share_bonus_percent", 0)
                                      or 0)))
        return t(f"share.refund_{reason}", percent=percent)

    @router.chosen_inline_result()
    async def on_share_chosen(chosen, bot):
        """Подтверждение инлайн-отправки — `chosen_inline_result`.

        Telegram присылает этот апдейт, когда пользователь выбрал наш результат
        и отправил его; `result_id` — id нашего результата, то есть id саммари.
        Номера чата в апдейте НЕТ, поэтому «куда отправлено» решает не апдейт, а
        проверка: аккаунт-читатель ищет копию в чате самого саммари. Требует
        включённого inline feedback (/setinlinefeedback у @BotFather) — без него
        апдейт не приходит вовсе.
        """
        user = getattr(chosen, "from_user", None)
        summary_id = _summary_id_of_result(getattr(chosen, "result_id", ""))
        if user is None or summary_id is None:
            return
        # The log line is the only way to tell «Telegram не прислал апдейт»
        # (inline feedback выключен в @BotFather) from «пришёл и отказал»:
        # when inline feedback is off, this handler is never called at all.
        ev(f"share chosen user_id={user.id} summary={summary_id}")
        if await db.get_summary(summary_id, user.id) is None:
            ev(f"share chosen: summary={summary_id} is not user_id={user.id}")
            return
        refunded, reason, spent, amount = await _claim_share(
            user.id, summary_id, "inline")
        ev(f"share chosen result user_id={user.id} summary={summary_id} "
           f"reason={reason or 'ok'} refunded={refunded}")
        try:
            await bot.send_message(
                user.id, _share_note(refunded, reason, spent, amount))
        except Exception as exc:
            ev(f"share notice failed user_id={user.id}: {type(exc).__name__}")

    @router.callback_query(F.data.startswith("sharecheck:"))
    async def cb_share_check(cb: CallbackQuery):
        """«Вернуть {percent} % сообщений»: копию ищем в чате самого саммари.

        Для ручной пересылки это единственный способ подтверждения: пересылка
        руками не даёт боту ни одного апдейта. Читает аккаунт-читатель — он в
        этом чате состоит (он же готовил саммари), поэтому видит копию.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        chat_id = _publish_chat_id(cb.data)
        row = await db.get_latest_summary(cb.from_user.id, chat_id)
        if row is None:
            await _ack(cb, t("share.check_none"))
            return
        await _ack(cb, t("share.check_started"))
        refunded, reason, spent, amount = await _claim_share(
            cb.from_user.id, row["id"], "forward")
        await cb.message.answer(
            _share_note(refunded, reason, spent, amount))

    # ── custom period: unit pressed (a value may already be waiting) ───────
    @router.callback_query(F.data.startswith("cper:"))
    async def cb_custom_unit(cb: CallbackQuery, state: FSMContext, bot):
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = cb.data.split(":")
        if len(parts) != 3:
            await _ack(cb)
            return
        row_id, unit = parts[1], parts[2]
        chat_row = await db.get_chat_for_owner_reader(
            row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        data = await state.get_data()
        value = (data.get("custom_value") or "").strip()
        if data.get("sched_mode"):
            # «Задать» в расписании: то же управление, но результат идёт в
            # расписание, а не в разовый прогон.
            if not value:
                await state.update_data(sched_chat_row_id=chat_row["id"],
                                        custom_unit=unit)
                await _show_screen(
                    cb, _custom_unit_prompt(unit),
                    custom_period_kb(chat_row["id"], back="sch:step:limit"),
                    toast=t("custom.send_number"))
                return
            await _sched_custom_period(cb, state, value, unit)
            return
        if not value:
            # Button first: remember the unit and wait for the sent number.
            await state.update_data(chat_row_id=chat_row["id"], custom_unit=unit)
            # The screen is EDITED, not posted again: the user is looking at the
            # units they just pressed, and a second bubble at the bottom of the
            # chat is out of sight — the client keeps the reading position, and
            # the Bot API cannot scroll it (measured 19.11: the screen opened in
            # an old card, the hint landed at the bottom, the user had to travel
            # down for every typed step). The input field itself is always on
            # screen, so the only thing a scroll buys here is losing the screen.
            # The ANSWER to the sent number is still a new message: sending it
            # scrolls the client down by itself, and the answer is what the user
            # then looks at.
            await _show_screen(cb, _custom_unit_prompt(unit),
                               custom_period_kb(chat_row["id"]),
                               toast=t("custom.send_number"))
            return
        await _run_custom_period(core, ops_channel, alert_service, runner_state, cb, state, bot, db, cfg,
                                 readers, cb.from_user,
                                 chat_row, value, unit, publish_cache=publish_cache,
                                 inline_cache=inline_cache)

    # ── callbacks: history of one chat ────────────────────────────────────
    @router.callback_query(F.data.startswith("hist:"))
    async def cb_history(cb: CallbackQuery):
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = cb.data.split(":")
        if len(parts) != 3 or not parts[1].isdigit():
            return
        chat_row = await db.get_chat_for_owner_reader(
            parts[1], cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        # Opening the history also acknowledges the chat's new summaries.
        await db.mark_chat_seen(cb.from_user.id, chat_row["chat_id"])
        page = int(parts[2]) if parts[2].lstrip("-").isdigit() else 0
        text, kb = await _history_view(db, cb.from_user, chat_row, page)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data.startswith("hists:"))
    async def cb_history_item(cb: CallbackQuery, bot):
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = cb.data.split(":")
        if len(parts) != 4 or not parts[3].isdigit():
            return
        chat_row = await db.get_chat_for_owner_reader(
            parts[1], cb.from_user.id, _user_reader(cb.from_user))
        summary = await db.get_summary(parts[3], cb.from_user.id)
        if chat_row is None or summary is None:
            await _ack(cb, t("common.entry_not_found"))
            return
        await _ack(cb)
        page = int(parts[2]) if parts[2].lstrip("-").isdigit() else 0
        await _send_history_item(
            cb.message, bot, cb.from_user.id, chat_row, summary,
            back_cb=f"hist:{chat_row['id']}:{page}",
            share=_chat_title(chat_row) if cfg.inline_enabled else None,
            admin=bool(cfg.is_admin(cb.from_user.id)),
            refund_percent=cfg.share_bonus_percent)

    # ══════════════════════ settings (per user) ══════════════════════
    def _settings_view() -> tuple:
        return t("settings.title"), settings_kb()

    @router.callback_query(F.data == "menu:settings")
    async def cb_settings(cb: CallbackQuery, state: FSMContext):
        if not await check_access(alert_service, db, cfg, cb):
            return
        await state.clear()
        text, kb = _settings_view()
        await _show_screen(cb, text, kb)

    # Старые сообщения с кнопкой «🎛 Фильтры»: списки стали початовыми.
    @router.callback_query(F.data == "menu:filters")
    async def cb_filters(cb: CallbackQuery):
        await _ack(cb, t("filters.moved"))

    @router.callback_query(F.data == "menu:lang")
    async def cb_language(cb: CallbackQuery, state: FSMContext):
        """«Язык»: ручной выбор языка интерфейса (ru/en)."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        await state.clear()
        text, kb = await _language_view(cb.from_user)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data.startswith("set:lang:"))
    async def cb_set_language(cb: CallbackQuery):
        code = cb.data.split(":")[2]
        if code not in i18n.LANGS:
            await _ack(cb, t("common.unavailable"))
            return
        if not await check_access(alert_service, db, cfg, cb):
            return
        await db.set_language(cb.from_user.id, code)
        # Speak the newly picked language from here on, including the notice.
        i18n.set_lang(code)
        ev(f"language set user_id={cb.from_user.id} lang={code}")
        await _rec(db, cb.from_user.id, "prefs_changed", f"language={code}")
        text, kb = await _language_view(cb.from_user)
        await _show_screen(cb, text, kb,
                           toast=t("lang.ack", label=i18n.LANG_LABELS[code]))

    @router.callback_query(F.data.startswith("chatprio:"))
    async def cb_chat_priority(cb: CallbackQuery, state: FSMContext):
        """«Приоритет сообщений» одного чата: шапка и вход в оба списка."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        # Незавершённый ввод имени не должен тянуться за экраном.
        await state.clear()
        chat_row = await db.get_chat_for_owner_reader(
            cb.data.split(":", 1)[1], cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        await _show_screen(
            cb, t("priority.help", chat=_chat_title_html(chat_row)),
            priority_kb(chat_row["id"]))

    @router.callback_query(F.data == "menu:prio")
    async def cb_priority_legacy(cb: CallbackQuery):
        """Кнопка из старого «Настройки»: списки переехали в «Настройки саммари»."""
        await _ack(cb, t("filters.moved"))

    @router.callback_query(F.data.startswith("set:format"))
    async def cb_format(cb: CallbackQuery):
        """«Формат саммари»: from «Настройки» (`set:format`) or a chat's settings.

        The per-chat variant (`set:format:sumset:{id}`) shows the same owner-wide
        setting and only points «Назад» at the chat's settings menu the user came
        from.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        back = (cb.data.split(":", 2)[2]
                if cb.data.startswith("set:format:") else "menu:settings")
        delivery = await db.get_delivery(cb.from_user.id)
        await _show_screen(cb, t("format.help"),
                           delivery_kb(delivery, back=back))

    @router.callback_query(F.data.startswith("set:fmt:"))
    async def cb_set_format(cb: CallbackQuery):
        # `set:fmt:{code}` from «Настройки», `set:fmt:{code}:{back}` from a card.
        code, _, back = cb.data[len("set:fmt:"):].partition(":")
        back = back or "menu:settings"
        if not await check_access(alert_service, db, cfg, cb):
            return
        if code not in DELIVERY_FORMATS:
            await _ack(cb, t("format.unknown"))
            return
        await db.set_delivery(cb.from_user.id, code)
        ev(f"delivery set user_id={cb.from_user.id} format={code}")
        await _rec(db, cb.from_user.id, "prefs_changed", f"format={code}")
        await _show_screen(cb, t("format.help"), delivery_kb(code, back=back),
                           toast=t("format.set", label=t(DELIVERY_LABELS[code])))

    # ══════════════════════ filters (per user, per chat) ══════════════════════
    _FILTER_DESCRIPTION_KEYS = {
        "excluded": "filters.excluded_desc",
        "priority": "filters.priority_desc",
    }

    async def _filter_list(cb: CallbackQuery, kind: str, chat_row_id,
                           toast: str = None) -> None:
        uid = cb.from_user.id
        chat_row = await db.get_chat_for_owner_reader(
            chat_row_id, uid, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        values = await db.list_filters(uid, chat_row["chat_id"], kind)
        lines = "\n".join(f"• {escape_html(v)}" for v in values) if values else t("common.empty")
        # Порядок как в расписании: сначала имена (это данные, их читают и
        # удаляют чаще всего), под ними действие «Добавить», внизу — выход.
        rows = []
        for value in values:
            # «Чат» идёт до имени: имя может содержать «:», а поле чата — нет.
            rows.append([InlineKeyboardButton(
                text=t("filters.del_button", value=value),
                callback_data=f"flt:del:{chat_row['id']}:{kind}:{value}")])
        rows.append([InlineKeyboardButton(
            text=t("common.add"),
            callback_data=f"flt:add:{kind}:{chat_row['id']}")])
        rows.append([InlineKeyboardButton(text=t("common.back"),
                                          callback_data=f"chatprio:{chat_row['id']}")])
        await _show_screen(
            cb,
            t("filters.list", chat=_chat_title_html(chat_row),
              description=t(_FILTER_DESCRIPTION_KEYS[kind]),
              list=t("common.list", count=len(values), lines=lines)),
            InlineKeyboardMarkup(inline_keyboard=rows), toast=toast)

    def _chat_scoped(data: str) -> tuple:
        """(kind, chat_row_id) from a `flt:...` callback, or (None, None).

        The lists are per chat: a callback without a chat id is a button from an
        older layout and is answered with a short explanation, not silently.
        """
        parts = data.split(":")
        if (len(parts) == 4 and parts[2] in _FILTER_DESCRIPTION_KEYS
                and parts[3].isdigit()):
            return parts[2], parts[3]
        return None, None

    @router.callback_query(F.data.startswith("flt:list:"))
    async def cb_flt_list(cb: CallbackQuery):
        if not await check_access(alert_service, db, cfg, cb):
            return
        kind, chat_row_id = _chat_scoped(cb.data)
        if kind is None:
            await _ack(cb, t("filters.moved"))
            return
        await _filter_list(cb, kind, chat_row_id)

    # Старые сообщения: кнопки фильтров звали flt:excluded / flt:priority (без
    # чата) — теперь списки у каждого чата свои, отвечаем подсказкой.
    @router.callback_query(F.data.in_({"flt:excluded", "flt:priority"}))
    async def cb_flt_legacy(cb: CallbackQuery):
        await _ack(cb, t("filters.moved"))

    @router.callback_query(F.data.startswith("flt:add:"))
    async def cb_flt_add(cb: CallbackQuery, state: FSMContext):
        if not await check_access(alert_service, db, cfg, cb):
            return
        kind, chat_row_id = _chat_scoped(cb.data)
        if kind is None:
            await _ack(cb, t("filters.moved"))
            return
        chat_row = await db.get_chat_for_owner_reader(
            chat_row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        await state.set_state(UI.waiting_filter_value)
        await state.update_data(filter_kind=kind,
                                filter_chat_id=chat_row["chat_id"],
                                filter_chat_row=chat_row["id"])
        label = (t("filters.kind_excluded") if kind == "excluded"
                 else t("filters.kind_priority"))
        # Шаг ждёт ввода имени: подсказка должна стоять рядом с полем ввода.
        await _ack(cb)
        await cb.message.answer(
            t("filters.add_prompt", label=label),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("common.cancel_button"),
                                     callback_data="flt:cancel")]]))

    @router.callback_query(F.data == "flt:cancel")
    async def cb_flt_cancel(cb: CallbackQuery, state: FSMContext):
        """«Отмена» на шаге ввода имени: выйти из ввода и вернуть список."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        data = await state.get_data()
        await state.clear()
        kind = data.get("filter_kind")
        chat_row = data.get("filter_chat_row")
        if kind in _FILTER_DESCRIPTION_KEYS and chat_row is not None:
            await _filter_list(cb, kind, chat_row, toast=t("common.cancelled"))
            return
        await _show_screen(cb, t("common.cancelled"), _menu_keyboard())

    def _filter_del_parse(data: str, head: str) -> tuple:
        """(chat_row, kind, value) из `flt:<head>:{row}:{kind}:{value}`.

        Имя может содержать «:», поэтому отделяем ровно четыре первых поля.
        Старый формат без строки чата (`flt:del:{kind}:{value}`) сюда не
        подходит по счётчику полей.
        """
        parts = data.split(":", 4)
        if (len(parts) != 5 or parts[0] != "flt" or parts[1] != head
                or not parts[2].isdigit()
                or parts[3] not in _FILTER_DESCRIPTION_KEYS or not parts[4]):
            return None, None, None
        return parts[2], parts[3], parts[4]

    @router.callback_query(F.data.startswith("flt:del:"))
    async def cb_flt_del(cb: CallbackQuery):
        """Удаление — через подтверждение: кнопка 🗑 стоит в списке рядом с
        «Добавить», и промах по ней стоил бы потерянного имени."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        chat_row_id, kind, value = _filter_del_parse(cb.data, "del")
        if kind is None:
            await _ack(cb, t("filters.moved"))
            return
        chat_row = await db.get_chat_for_owner_reader(
            chat_row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        await _show_screen(
            cb, t("filters.del_confirm", value=escape_html(value)),
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=t("card.delete"),
                    callback_data=f"flt:delok:{chat_row_id}:{kind}:{value}")],
                [InlineKeyboardButton(
                    text=t("common.back"),
                    callback_data=f"flt:list:{kind}:{chat_row_id}")],
            ]))

    @router.callback_query(F.data.startswith("flt:delok:"))
    async def cb_flt_delok(cb: CallbackQuery):
        if not await check_access(alert_service, db, cfg, cb):
            return
        chat_row_id, kind, value = _filter_del_parse(cb.data, "delok")
        if kind is None:
            await _ack(cb, t("filters.moved"))
            return
        chat_row = await db.get_chat_for_owner_reader(
            chat_row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        removed = await db.remove_filter(cb.from_user.id, chat_row["chat_id"],
                                         kind, value)
        ev(f"filter removed user_id={cb.from_user.id} chat_id={chat_row['chat_id']} "
           f"kind={kind} found={removed}")
        await _rec(db, cb.from_user.id, "filter_changed",
                   f"chat={chat_row['chat_id']} {kind} removed={removed}")
        # Итог уходит плашкой, а сам список остаётся на месте нажатия.
        await _filter_list(cb, kind, chat_row["id"],
                           toast=t("common.deleted") if removed
                           else t("common.not_found"))

    def _name_key(value) -> str:
        """Comparison key of a sender name: case-folded, single spaces.

        The core compares an excluded sender with `casefold()` and a priority
        sender exactly (main.optimize_messages / the report header), so a name
        typed with different spacing quietly stops matching. The key is only for
        looking names up, never for storing: the stored value keeps the chat's
        own spelling, which is the one that matches.
        """
        return " ".join(str(value or "").casefold().split())

    async def _filter_name_check(user, chat_id, name) -> tuple:
        """Checks a typed filter name against the chat's recent senders.

        Returns (status, matched, candidates):
          'match'     — an exact sender name (the chat's own spelling);
          'unknown'   — nobody with that name wrote recently;
          'unchecked' — the check could not be made (no access, network, empty
                        chat); the name is then taken as typed.

        Why a name check at all: a filter that matches nobody is invisible — the
        summary simply keeps the messages the user wanted to drop, and a typo is
        never reported. See engine.chat_sender_names for why the chat's members
        cannot be listed directly.
        """
        reader_key = _user_reader(user)
        reader = readers.get(reader_key) if readers else None
        if reader is None:
            return "unchecked", None, []
        try:
            entity = await engine.resolve_by_id(chat_id, reader)
        except engine.ChatResolveError as exc:
            ev(f"filter name check resolve failed user_id={user.id}: {exc}")
            return "unchecked", None, []
        names = await engine.chat_sender_names(reader, entity,
                                               cache_key=(reader_key, int(chat_id)),
                                               engine_state=engine_state)
        if not names:
            return "unchecked", None, []
        wanted = _name_key(name)
        found = {_name_key(n): n for n in names}
        if wanted in found:
            return "match", found[wanted], []
        close = difflib.get_close_matches(wanted, list(found), n=3, cutoff=0.75)
        return "unknown", None, [found[key] for key in close]

    async def _add_filter_by_name(user, kind: str, chat_id, name: str) -> str:
        """Writes one name into the chat's list; returns the outcome text key."""
        changed = await db.add_filter(user.id, chat_id, kind, name)
        ev(f"filter add user_id={user.id} chat_id={chat_id} kind={kind} "
           f"changed={changed}")
        await _rec(db, user.id, "filter_changed",
                   f"chat={chat_id} {kind} add={changed}")
        return "filters.added" if changed else "filters.already"

    async def _filter_confirm_screen(message, state, status: str, name: str,
                                     candidates: list) -> None:
        """Подтверждение перед записью имени в список — всегда.

        Спрашивается и когда имя найдено точно: список отправителей — не место
        для догадок, а «Добавить» без вопроса легко нажать и промахнуться. Что
        именно нашлось, видно в заголовке, а кнопки несут имя в написании чата
        (регистр и пробелы важны: приоритетные имена ядро сравнивает как есть).

        `status`: 'match' — точное совпадение, 'unknown' — такого отправителя
        среди последних сообщений нет, 'unchecked' — проверить не удалось.
        """
        await state.update_data(filter_typed=name, filter_candidates=candidates)
        if status == "match":
            headline = t("filters.match_confirm", value=escape_html(name))
        elif status == "unknown":
            lines = "\n".join(f"• {escape_html(v)}" for v in candidates)
            headline = (t("filters.unknown_name", value=escape_html(name),
                          scanned=engine.FILTER_SCAN_MESSAGES)
                        + "\n" + (t("filters.similar", lines=lines) if candidates
                                   else t("filters.no_similar")))
        else:
            headline = t("filters.confirm_unchecked", value=escape_html(name))
        rows = [[InlineKeyboardButton(text=f"✅ {v}", callback_data=f"flt:pick:{i}")]
                for i, v in enumerate(candidates)]
        if status != "match":
            # При точном совпадении «как ввёл» предлагало бы заведомо хуже:
            # сохранённое написание из чата — единственное, что совпадёт.
            rows.append([InlineKeyboardButton(text=t("filters.add_as_typed"),
                                              callback_data="flt:astyped")])
        rows.append([InlineKeyboardButton(text=t("common.cancel_button"),
                                          callback_data="flt:cancel")])
        await message.answer(headline,
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("flt:pick:"))
    async def cb_flt_pick(cb: CallbackQuery, state: FSMContext):
        """Выбрано похожее имя: пишем его в том написании, что есть в чате."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        data = await state.get_data()
        index = cb.data.split(":", 2)[2]
        candidates = data.get("filter_candidates") or []
        kind = data.get("filter_kind")
        chat_id = data.get("filter_chat_id")
        chat_row = data.get("filter_chat_row")
        if (not index.isdigit() or int(index) >= len(candidates)
                or kind not in _FILTER_DESCRIPTION_KEYS or chat_id is None):
            await _ack(cb, t("filters.session_lost"))
            return
        name = candidates[int(index)]
        await state.clear()
        note = await _add_filter_by_name(cb.from_user, kind, chat_id, name)
        await _filter_list(cb, kind, chat_row, toast=t(note))

    @router.callback_query(F.data == "flt:astyped")
    async def cb_flt_as_typed(cb: CallbackQuery, state: FSMContext):
        """«Добавить как ввёл»: имя остаётся так, как его набрал пользователь."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        data = await state.get_data()
        name = (data.get("filter_typed") or "").strip()
        kind = data.get("filter_kind")
        chat_id = data.get("filter_chat_id")
        chat_row = data.get("filter_chat_row")
        if (not name or kind not in _FILTER_DESCRIPTION_KEYS or chat_id is None):
            await _ack(cb, t("filters.session_lost"))
            return
        await state.clear()
        note = await _add_filter_by_name(cb.from_user, kind, chat_id, name)
        await _filter_list(cb, kind, chat_row, toast=t(note))

    @router.message(StateFilter(UI.waiting_filter_value))
    async def on_filter_value(message: Message, state: FSMContext):
        user = message.from_user
        row, is_admin, ok, _ = await register_and_check(alert_service, db, cfg, user)
        if not ok:
            await message.answer(t("common.blocked"))
            return
        data = await state.get_data()
        if str(message.text or "").strip() in CANCEL_WORDS:
            await state.clear()
            await message.answer(t("common.cancelled"), reply_markup=_menu_keyboard())
            await message.answer(t("menu.title"),
                             reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))
            return
        name = (str(message.text) or "").strip()
        if not name or len(name) > 64:
            await message.answer(t("filters.too_long"))
            return
        kind = data.get("filter_kind")
        chat_id = data.get("filter_chat_id")
        chat_row = data.get("filter_chat_row")
        if kind not in _FILTER_DESCRIPTION_KEYS or chat_id is None:
            await state.clear()
            return
        # Имя сначала проверяется по отправителям чата: опечатка сделала бы
        # фильтр бесполезным и молча — он бы просто никого не отсеивал. Затем
        # спрашивается подтверждение — независимо от результата проверки.
        status, matched, candidates = await _filter_name_check(user, chat_id, name)
        if status == "match":
            candidates = [matched]
        await _filter_confirm_screen(message, state, status, name, candidates)

    # ══════════════════════ schedules (per user, per chat) ══════════════════════
    def _schedules_kb(rows, is_admin: bool) -> InlineKeyboardMarkup:
        # Порядок: сначала сами записи, под ними «Добавить», внизу — справка и
        # «Домой». Почему так: строки расписания — это данные, их читают
        # сверху вниз и жмут чаще всего; «Добавить» — действие, оно рядом с
        # остальными действиями у нижнего края (там же, где «Домой»), а не
        # отталкивает данные вниз самим фактом своего существования.
        #
        # Кнопка чата открывает меню правки (удалить / публиковать / время /
        # объём), а не удаляет строку сразу — удаление стало осознанным шагом.
        rows_kb = [[InlineKeyboardButton(
            text=_schedule_row_label(r, can_publish=is_admin),
            callback_data=f"sch:edit:{r['id']}")]
            for r in rows]
        rows_kb.append([InlineKeyboardButton(text=t("common.add"), callback_data="sch:add")])
        rows_kb.append([question_button("schedule", "menu:schedules"),
                        InlineKeyboardButton(text=t("common.back_menu"), callback_data="menu:main")])
        return InlineKeyboardMarkup(inline_keyboard=rows_kb)

    def _schedules_text(rows) -> str:
        # Записи расписания уже показаны на кнопках (как чаты в «Чатах»):
        # список в тексте не повторяем, в шапке только заголовок (и пустота).
        header = t("sched.header")
        return header if rows else header + "\n" + t("common.empty")

    async def _schedules_screen(uid: int) -> tuple:
        rows = await db.list_schedules(uid, reader=engine.reader_key(cfg, uid))
        return _schedules_text(rows), _schedules_kb(rows, cfg.is_admin(uid))

    async def _show(target, text: str, kb=None, **kwargs) -> None:
        """Показывает экран и из callback-запроса, и из обработчика сообщения.

        Раньше подтверждение расписания уходило через `target.answer`, а у
        callback-запроса это answerCallbackQuery: всплывающая плашка, а не
        сообщение. Длинный текст Telegram в ней отклоняет — пользователь не
        видел ничего, хотя строка в расписании уже появлялась.

        Из callback экран правит сообщение с нажатой кнопкой (`_screen_to`):
        окно у пользователя не прокручивается, и новый экран внизу он бы не
        увидел.
        """
        await _screen_to(target, text, kb, **kwargs)

    @router.callback_query(F.data == "menu:schedules")
    async def cb_schedules(cb: CallbackQuery, state: FSMContext):
        row, is_admin, ok, _ = await register_and_check(alert_service, db, cfg, cb.from_user)
        if not ok:
            await _ack(cb, t("common.blocked"))
            return
        await state.clear()
        text, kb = await _schedules_screen(cb.from_user.id)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data == "sch:add")
    async def cb_sch_add(cb: CallbackQuery, state: FSMContext):
        row, is_admin, ok, _ = await register_and_check(alert_service, db, cfg, cb.from_user)
        if not ok:
            await _ack(cb, t("common.blocked"))
            return
        # Чистый выбор чата: сюда же ведёт «Назад» с шага «во сколько», и
        # незавершённое добавление расписания не должно тянуться за ним.
        await state.clear()
        reader = _user_reader(cb.from_user)
        chats = await db.list_chats(cb.from_user.id, reader)
        joined = [c for c in (chats or []) if c["join_state"] == "joined"]
        if not joined:
            await _show_screen(
                cb, t("sched.need_chat"),
                InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=t("menu.chats"),
                                         callback_data="menu:chats")]]))
            return
        rows = [[InlineKeyboardButton(
            text=_chat_title(c), callback_data=f"sch:chat:{c['id']}")]
            for c in joined]
        rows.append([InlineKeyboardButton(text=t("sched.back"), callback_data="menu:schedules")])
        await _show_screen(cb, t("sched.choose_chat"),
                           InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("chatsch:"))
    async def cb_chat_schedules(cb: CallbackQuery, state: FSMContext):
        """«Расписание» из «Настроек саммари» чата: то же меню, суженное до чата.

        Другой путь к тому же «Расписанию»: строки открывают обычное меню
        правки, «Добавить» сразу спрашивает время для ЭТОГО чата, «Назад»
        возвращает в «Настройки саммари» чата.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        row_id = cb.data.split(":", 1)[1]
        if not row_id.isdigit():
            await _ack(cb)
            return
        chat_row = await db.get_chat_for_owner_reader(
            row_id, cb.from_user.id, _user_reader(cb.from_user))
        if chat_row is None:
            await _ack(cb, t("common.chat_not_found"))
            return
        # Незавершённое добавление расписания не должно тянуться за экраном.
        await state.clear()
        text, kb = await _chat_schedules_view(
            db, chat_row, cfg.is_admin(chat_row["owner_id"]))
        await _show_screen(cb, text, kb)

    def _schedule_limit_kb(last_code=None,
                           back: str = "sch:step:days") -> InlineKeyboardMarkup:
        """Объём: то же управление, что на экране отправки саммари.

        Те же кнопки периодов и та же «✏️ Задать» (число/промежуток + единица);
        отличие только в том, куда ведёт «Назад» (`back` — шаг, с которого
        пришли: шаг порога при добавлении, меню строки при правке) и что
        сохранение идёт в расписание, а не в разовый прогон.

        Сверху широкой кнопкой — «с момента последней публикации»: это не
        фиксированный период, а окно до того, что чат последний раз видел.
        Размер такого окна выбирает чат, поэтому у него есть потолок
        (`BOT_SCHEDULE_SINCE_MAX_MESSAGES`), и он стоит отдельно от обычных
        кнопок, чтобы его не нажимали «между делом».
        """
        rows = [[InlineKeyboardButton(text=t("sched.limit_since"),
                                      callback_data="schl:since")]]
        rows.append([InlineKeyboardButton(text=t(f"period.{code}"), callback_data=f"schl:{code}")
                     for code in FIXED_PERIODS])
        row = []
        if last_code:
            row.append(InlineKeyboardButton(text="▶️ " + last_period_label(last_code),
                                            callback_data="schl:last"))
        row.append(InlineKeyboardButton(text=t("period.custom"), callback_data="schl:custom"))
        rows.append(row)
        rows.append([InlineKeyboardButton(text=t("common.back"), callback_data=back),
                     InlineKeyboardButton(text=t("common.cancel_button"), callback_data="sch:cancel")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _schedule_limit_text(hhmm: str = "") -> str:
        if hhmm:
            return t("sched.limit_text", hhmm=hhmm)
        return t("sched.limit_text_add")

    # ── шаг «период»: дни недели и время ─────────────────────────────────
    # По умолчанию отмечены все семь дней: ежедневное саммари — норма, и «ОК»
    # без единого переключения должен означать именно её. Пустой выбор «ОК» не
    # принимает: строка без дней не сработала бы никогда, а это не то, что
    # человек имеет в виду, снимая последнюю галку.
    #
    # Время живёт здесь же, с 25.11.2026: раньше это был отдельный шаг и
    # отдельная кнопка «Установить время» в карточке строки, и человек,
    # которому нужно «по порогу», всё равно проходил через обязательный
    # вопрос о времени. Теперь время — такое же поле периода, как дни, и его
    # можно не задавать: строка без времени живёт по порогу сообщений.
    def _schedule_days_text(days, hhmm: str = "", editing: bool = False) -> str:
        """Текст шага: у добавления — подсказка про умолчание, у правки — нет.

        «По умолчанию отмечены все» верно только пока строки ещё нет: в правке
        человек видит своё же состояние, и фраза об умолчании сбивала бы.
        """
        key = "sched.days_text_edit" if editing else "sched.days_text"
        return t(key, days=(days_label(days_token(days)) if days
                            else t("sched.days_none_marked")),
                 time=(hhmm or t("sched.time_none")))

    def _schedule_days_kb(days, hhmm: str = "") -> InlineKeyboardMarkup:
        """Галки, «Инвертировать», время и нижний ряд [Назад][ОК].

        «ОК» — в нижнем углу, где рука заканчивает работу с экраном: галки
        ставят сверху, «Инвертировать» — тоже, подтверждение ищут внизу.
        Явной «Отмены» здесь нет намеренно: она отнимала целый ряд, а выход из
        формы остаётся в один шаг назад и в «📋 Меню», которое чистит
        состояние из любого места. Сосед «ОК» слева — «Назад», и это самый
        безопасный сосед: ошибка стоит повторного ввода, а не потерянной формы.
        """
        rows = []
        for row_days in WEEKDAY_ROWS:
            rows.append([InlineKeyboardButton(
                text=("✅ " if number in days else "") + t(f"day.{number}"),
                callback_data=f"schd:{number}") for number in row_days])
        rows.append([InlineKeyboardButton(text=t("sched.invert"),
                                          callback_data="schd:inv")])
        time_row = [InlineKeyboardButton(text=t("sched.time_set"),
                                         callback_data="schd:time")]
        if hhmm:
            time_row.append(InlineKeyboardButton(text=t("sched.time_clear"),
                                                 callback_data="schd:notime"))
        rows.append(time_row)
        rows.append([InlineKeyboardButton(text=t("common.back"),
                                          callback_data="schd:back"),
                     InlineKeyboardButton(text=t("sched.ok"),
                                          callback_data="schd:ok")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    # ── шаг «порог сообщений» ────────────────────────────────────────────
    def _schedule_cond_text(need) -> str:
        return t("sched.cond_text", value=condition_label(need))

    def _schedule_cond_kb(need=None) -> InlineKeyboardMarkup:
        """«Пропустить» / «Сбросить», «Установить» и ниже — «Назад».

        «Пропустить» остаётся у новой строки (порога ещё нет), «Сбросить» —
        у строки, где он уже есть: два разных намерения, и одно слово не
        должно означать оба. «Назад» здесь — единственное нажатие, которое
        ничего не сохраняет.
        """
        rows = []
        if need:
            rows.append([InlineKeyboardButton(text=t("sched.cond_clear"),
                                              callback_data="schc:clear")])
        else:
            rows.append([InlineKeyboardButton(text=t("sched.cond_skip"),
                                              callback_data="schc:skip")])
        rows.append([InlineKeyboardButton(text=t("sched.cond_set"),
                                          callback_data="schc:set")])
        rows.append([InlineKeyboardButton(text=t("common.back"),
                                          callback_data="schc:back")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _schedule_cond_screen(target, need=None) -> None:
        await _show(target, _schedule_cond_text(need),
                    _schedule_cond_kb(need))

    @router.callback_query(F.data.startswith("sch:chat:"))
    async def cb_sch_chat(cb: CallbackQuery, state: FSMContext):
        await _ack(cb)
        if not await check_access(alert_service, db, cfg, cb):
            return
        _, _, row_id = cb.data.split(":")
        reader = _user_reader(cb.from_user)
        chat_row = await db.get_chat_for_owner_reader(row_id, cb.from_user.id, reader)
        if chat_row is None or chat_row["join_state"] != "joined":
            await _ack(cb, t("sched.not_in_chat"))
            return
        await state.set_state(UI.waiting_schedule_limit)
        await state.update_data(sched_chat_row_id=int(row_id),
                                sched_chat_id=chat_row["chat_id"],
                                sched_username=chat_row["username"],
                                sched_title=chat_row["title"],
                                sched_hhmm="", sched_min_messages=None,
                                sched_days=_days_all(),
                                sched_edit_row_id=None, sched_edit_field=None)
        # Порядок с 25.11.2026: объём -> порог -> период (дни и время). Время
        # спрашивается последним, потому что только к этому шагу известно,
        # задан ли порог: без порога время обязательно, с порогом — нет.
        await cb.message.answer(
            _schedule_limit_text(),
            reply_markup=_schedule_limit_kb(
                await _last_period(db, cb.from_user.id), back="sch:add"))

    @router.message(StateFilter(UI.waiting_schedule_hhmm))
    async def on_sch_hhmm(message: Message, state: FSMContext):
        user = message.from_user
        row, is_admin, ok, _ = await register_and_check(alert_service, db, cfg, user)
        if not ok:
            await message.answer(t("common.blocked"))
            return
        if str(message.text or "").strip() in CANCEL_WORDS:
            await state.clear()
            await message.answer(t("common.cancelled"), reply_markup=_menu_keyboard())
            await message.answer(t("menu.title"),
                             reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))
            return
        hhmm = parse_hhmm(message.text)
        if hhmm is None:
            await message.answer(t("sched.time_bad"),
                                 reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                     InlineKeyboardButton(
                                         text=t("common.back"),
                                         callback_data="schd:timeback")]]))
            return
        data = await state.get_data()
        await _drop_prompt(message, data)
        await state.update_data(sched_hhmm=hhmm, sched_prompt_id=None,
                                sched_prompt_chat=None)
        await state.set_state(UI.waiting_schedule_days)
        days = _days_from_state(data)
        # Время — поле шага «Период», а не отдельное сохранение: человек видит
        # дни и время рядом и подтверждает их одной кнопкой. Ответ уходит
        # НОВЫМ сообщением: он оказывается под только что набранным текстом.
        await message.answer(
            _schedule_days_text(days, hhmm,
                                editing=bool(data.get("sched_edit_row_id"))),
            reply_markup=_schedule_days_kb(days, hhmm))

    async def _drop_prompt(message: Message, data: dict) -> None:
        """Takes the keyboard off the typed step's prompt once it is answered.

        The prompt stays in the history ABOVE the person's own message; a live
        «Назад» on it would later edit exactly that message and pull a form up
        over the text that was just typed (owner's request, 25.11.2026). One
        small edit per typed step buys «nothing from the previous output between
        the form and the input field».
        """
        chat_id = data.get("sched_prompt_chat")
        message_id = data.get("sched_prompt_id")
        if not (chat_id and message_id):
            return
        try:
            await message.bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=message_id, reply_markup=None)
        except Exception as exc:                    # noqa: BLE001
            ev(f"schedule prompt cleanup failed: {type(exc).__name__}")

    async def _ask_schedule_time(cb, state: FSMContext, data: dict,
                                 days, toast: str = None) -> None:
        """Спрашивает время и оставляет путь назад — к тому же шагу «Период».

        Время спрашивается последним (25.11.2026): только здесь известно,
        задан ли порог, а без порога строка без времени не сработала бы
        никогда. «Назад» возвращает на шаг, ничего не теряя.
        """
        await state.set_state(UI.waiting_schedule_hhmm)
        await state.update_data(
            sched_days=days,
            sched_prompt_chat=getattr(cb.message, "chat", None) and
            cb.message.chat.id,
            sched_prompt_id=getattr(cb.message, "message_id", None))
        await _show_screen(
            cb, t("sched.time_prompt"),
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("common.back"),
                                     callback_data="schd:timeback")]]),
            toast=toast)

    @router.callback_query(F.data.startswith("schd:"))
    async def cb_schedule_days(cb: CallbackQuery, state: FSMContext):
        """Шаг «Период»: дни недели, время и «ОК».

        Всё делается правкой одного сообщения: дни отмечаются галками, «ОК»
        ведёт дальше, и ни один экран не уезжает от того места, куда человек
        смотрит (поле ввода при этом не листается — оно всегда на экране).
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        action = cb.data.split(":", 1)[1]
        data = await state.get_data()
        days = _days_from_state(data)
        hhmm = str(data.get("sched_hhmm") or "")
        editing = bool(data.get("sched_edit_row_id"))
        if action == "inv":
            days = _days_invert(days)
        elif action == "time":
            await _ask_schedule_time(cb, state, data, days)
            return
        elif action == "timeback":
            # «Назад» from the typed step: the same period screen, nothing lost.
            await state.set_state(UI.waiting_schedule_days)
            await _show_screen(cb, _schedule_days_text(days, hhmm, editing),
                               _schedule_days_kb(days, hhmm))
            return
        elif action == "notime":
            await state.update_data(sched_hhmm="")
            hhmm = ""
        elif action == "back":
            if editing:
                row = await db.get_schedule(data.get("sched_edit_row_id"),
                                            cb.from_user.id)
                if row is None:
                    await _ack(cb, t("sched.row_missing"))
                    return
                await _schedule_edit_screen(cb, cb.from_user.id, row)
                return
            await state.set_state(UI.waiting_schedule_cond)
            await _schedule_cond_screen(cb, data.get("sched_min_messages"))
            return
        elif action == "ok":
            if not days:
                await _show_screen(cb, _schedule_days_text(days, hhmm, editing),
                                   _schedule_days_kb(days, hhmm),
                                   toast=t("sched.days_nothing"))
                return
            if not hhmm and not int(data.get("sched_min_messages") or 0):
                # Neither a time nor a threshold: such a row would never fire.
                await _ask_schedule_time(cb, state, data, days,
                                         toast=t("sched.need_time"))
                return
            await state.update_data(sched_days=days)
            if editing:
                await _sched_store(cb, state, data, days=days_token(days),
                                   hhmm=hhmm)
                return
            await _sched_store(cb, state, await state.get_data())
            return
        elif action.isdigit() and 1 <= int(action) <= 7:
            days = _days_toggle(days, int(action))
        else:
            await _ack(cb)
            return
        await state.update_data(sched_days=days)
        await _show_screen(cb, _schedule_days_text(days, hhmm, editing),
                           _schedule_days_kb(days, hhmm))

    @router.callback_query(F.data == "sch:step:days")
    async def cb_sch_step_days(cb: CallbackQuery, state: FSMContext):
        """«Назад» с шага объёма: вернуть дни недели."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        data = await state.get_data()
        await state.set_state(UI.waiting_schedule_days)
        days = _days_from_state(data)
        await _show_screen(cb, _schedule_days_text(
            days, data.get("sched_edit_field") == "days"),
            _schedule_days_kb(days))

    @router.callback_query(F.data.startswith("schc:"))
    async def cb_schedule_cond(cb: CallbackQuery, state: FSMContext):
        """Шаг «Порог сообщений»: «Установить», «Пропустить»/«Сбросить», «Назад».

        У новой строки шаг идёт ПЕРЕД периодом: без порога строка обязана
        получить время, с порогом — может жить без него. У правки каждое
        действие сохраняет сразу.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        action = cb.data.split(":", 1)[1]
        data = await state.get_data()
        editing = bool(data.get("sched_edit_row_id"))
        if action in ("skip", "clear"):
            if editing:
                await _sched_store(cb, state, data, min_messages=0)
                return
            await state.update_data(sched_min_messages=None)
            await state.set_state(UI.waiting_schedule_days)
            await _schedule_period_screen(cb, await state.get_data())
            return
        if action == "set":
            await state.set_state(UI.waiting_schedule_min)
            await state.update_data(
                sched_prompt_chat=getattr(cb.message, "chat", None) and
                cb.message.chat.id,
                sched_prompt_id=getattr(cb.message, "message_id", None))
            # «Назад» с шага числа возвращает к самим условиям: промах по
            # «Установить» не должен стоить всей формы.
            await _show_screen(
                cb, t("sched.cond_prompt"),
                InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=t("common.back"),
                                         callback_data="schc:again"),
                    InlineKeyboardButton(text=t("common.cancel_button"),
                                         callback_data="sch:cancel")]]))
            return
        if action == "again":
            await state.set_state(UI.waiting_schedule_cond)
            await _schedule_cond_screen(cb, data.get("sched_min_messages"))
            return
        if action == "back":
            if editing:
                row = await db.get_schedule(data.get("sched_edit_row_id"),
                                            cb.from_user.id)
                if row is None:
                    await _ack(cb, t("sched.row_missing"))
                    return
                await _schedule_edit_screen(cb, cb.from_user.id, row)
                return
            await state.set_state(UI.waiting_schedule_limit)
            await _show_screen(
                cb, _schedule_limit_text(),
                _schedule_limit_kb(await _last_period(db, cb.from_user.id),
                                   back="sch:add"))
            return
        await _ack(cb)

    async def _schedule_period_screen(target, data: dict) -> None:
        """The «Период» screen from state: days, time and the way back."""
        days = _days_from_state(data)
        hhmm = str(data.get("sched_hhmm") or "")
        editing = bool(data.get("sched_edit_row_id"))
        await _show(target, _schedule_days_text(days, hhmm, editing),
                    _schedule_days_kb(days, hhmm))

    @router.message(StateFilter(UI.waiting_schedule_min))
    async def on_sch_min(message: Message, state: FSMContext):
        """Число для «порога сообщений» пришло сообщением."""
        user = message.from_user
        row, is_admin, ok, _ = await register_and_check(alert_service, db, cfg, user)
        if not ok:
            await message.answer(t("common.blocked"))
            return
        if str(message.text or "").strip() in CANCEL_WORDS:
            await state.clear()
            await message.answer(t("common.cancelled"), reply_markup=_menu_keyboard())
            await message.answer(t("menu.title"),
                             reply_markup=main_menu_kb(
                                 is_admin, menu_minimal(row, is_admin),
                                 rag=ui_rag.rag_allowed(cfg, message.from_user.id)))
            return
        need = parse_min_messages(message.text)
        if need is None:
            await message.answer(t("sched.cond_bad"))
            return
        data = await state.get_data()
        await _drop_prompt(message, data)
        await state.update_data(sched_min_messages=need,
                                sched_prompt_id=None, sched_prompt_chat=None)
        if data.get("sched_edit_row_id"):
            await _sched_store(message, state, data, min_messages=need)
            return
        await state.set_state(UI.waiting_schedule_days)
        await _schedule_period_screen(message, await state.get_data())

    @router.callback_query(F.data == "sch:step:time")
    async def cb_sch_step_time(cb: CallbackQuery, state: FSMContext):
        """Old «back to the time» button: the time now lives in «Период»."""
        await _ack(cb)
        if not await check_access(alert_service, db, cfg, cb):
            return
        data = await state.get_data()
        if data.get("sched_chat_row_id"):
            await state.set_state(UI.waiting_schedule_days)
            await _schedule_period_screen(cb, data)
            return
        text, kb = await _schedules_screen(cb.from_user.id)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data == "sch:step:limit")
    async def cb_sch_step_limit(cb: CallbackQuery, state: FSMContext):
        """«Назад» с шага своего объёма: вернуть кнопки объёма."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        data = await state.get_data()
        edit_id = data.get("sched_edit_row_id")
        await state.set_state(UI.waiting_schedule_limit)
        await _show_screen(
            cb, _schedule_limit_text(str(data.get("sched_hhmm") or "")),
            _schedule_limit_kb(
                await _last_period(db, cb.from_user.id),
                back=(f"sch:edit:{edit_id}" if edit_id else "sch:add")))

    @router.callback_query(F.data == "sch:cancel")
    async def cb_sch_cancel(cb: CallbackQuery, state: FSMContext):
        """Явная «Отмена» на шагах расписания: закрыть форму, показать список."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        await state.clear()
        text, kb = await _schedules_screen(cb.from_user.id)
        await _show(cb, text, kb, toast=t("common.cancelled"))

    # ── меню правки одной строки расписания ──────────────────────────────
    def _schedule_edit_kb(row, publish: bool,
                          is_admin: bool) -> InlineKeyboardMarkup:
        """Что можно сделать со строкой: удалить, публиковать, время, объём.

        «📣 Публиковать в исходном чате» — только у владельца сервиса: с
        аккаунта сервиса публикует лишь он (у гостя саммари уходит в чат от
        его собственного имени, кнопкой «📤 Отправить саммари в чат»). Гостю кнопка
        не показывается: нажимать её ему нечего, а включённая галка обещала бы
        копию, которой не будет.
        """
        rows = [[InlineKeyboardButton(text=t("card.delete"),
                                      callback_data=f"sch:del:{row['id']}")]]
        if is_admin:
            # The megaphone IS the state of this switch (owner's rule,
            # 22.11.2026): it appears exactly when the copy into the chat is on,
            # the same way the row's own label shows it. A ✅ next to it said
            # nothing the mark did not already say.
            rows.append([InlineKeyboardButton(
                text=("📣 " if publish else "") + t("period.publish"),
                callback_data=f"sch:pub:{row['id']}")])
        rows.append([InlineKeyboardButton(text=t("sched.edit_limit"),
                                          callback_data=f"sch:lim:{row['id']}")])
        rows.append([InlineKeyboardButton(text=t("sched.edit_days"),
                                          callback_data=f"sch:days:{row['id']}")])
        rows.append([InlineKeyboardButton(text=t("sched.edit_cond"),
                                          callback_data=f"sch:cond:{row['id']}")])
        rows.append([InlineKeyboardButton(text=t("sched.edit_ok"),
                                          callback_data="menu:schedules")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _schedule_when(hhmm: str, days) -> str:
        """How the row's timing reads: «пн, ср в 07:15 МСК» or «по порогу»."""
        if hhmm:
            return t("sched.when_time", days=days, hhmm=hhmm)
        return t("sched.when_threshold", days=days)

    async def _schedule_edit_screen(target, uid: int, row,
                                    headline: str = "") -> None:
        text = t("sched.edit_text", title=_chat_title_html(row),
                 when=_schedule_when(str(row['hhmm'] or ""),
                                     days_label(_row_field(row, "days"))),
                 period=period_label(row['period']),
                 cond=condition_label(_row_field(row, "min_messages")))
        if headline:
            text = headline + "\n\n" + text
        is_admin = cfg.is_admin(uid)
        await _show(target, text,
                    _schedule_edit_kb(
                        row,
                        is_admin and await db.get_chat_publish_source(
                            uid, row["chat_id"]),
                        is_admin))

    @router.callback_query(F.data.startswith("sch:edit:"))
    async def cb_sch_edit(cb: CallbackQuery, state: FSMContext):
        if not await check_access(alert_service, db, cfg, cb):
            return
        await state.clear()
        row = await db.get_schedule(cb.data.split(":")[2], cb.from_user.id)
        if row is None:
            await _ack(cb, t("sched.row_missing"))
            return
        await _schedule_edit_screen(cb, cb.from_user.id, row)

    @router.callback_query(F.data.startswith("sch:pub:"))
    async def cb_sch_pub(cb: CallbackQuery):
        """Галка чата для плановых саммари — только у владельца сервиса.

        С аккаунта сервиса публикует лишь он: у гостя саммари уходит в чат от
        его собственного имени. Кнопки у гостя нет, но кнопки в истории чата
        живут вечно — поэтому нажатие отвечает отказом и НЕ пишет галку:
        записанная галка обещала бы копию, которой не будет, и ожила бы, если
        человека потом сделают админом.
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        if not cfg.is_admin(cb.from_user.id):
            await _ack(cb, t("common.unavailable"))
            return
        row = await db.get_schedule(cb.data.split(":")[2], cb.from_user.id)
        if row is None:
            await _ack(cb, t("sched.row_missing"))
            return
        enabled = not await db.get_chat_publish_source(cb.from_user.id,
                                                       row["chat_id"])
        changed = await db.set_chat_publish_source(cb.from_user.id,
                                                   row["chat_id"], enabled)
        ev(f"chat publish_source user_id={cb.from_user.id} "
           f"chat_id={row['chat_id']} enabled={enabled} changed={changed}")
        await _rec(db, cb.from_user.id, "publish_source_changed",
                   f"chat_id={row['chat_id']} enabled={enabled}")
        await _schedule_edit_screen(cb, cb.from_user.id, row)

    @router.callback_query(F.data.startswith("sch:time:"))
    async def cb_sch_time(cb: CallbackQuery, state: FSMContext):
        """The old «Установить время» button: the time now lives in «Период».

        Buttons in the chat history live for ever, so an old press must open
        the right screen instead of doing nothing: it opens the period step,
        where days and time are set together (25.11.2026).
        """
        if not await check_access(alert_service, db, cfg, cb):
            return
        row = await db.get_schedule(cb.data.split(":")[2], cb.from_user.id)
        if row is None:
            await _ack(cb, t("sched.row_missing"))
            return
        days = parse_days(_row_field(row, "days")) or _days_all()
        hhmm = str(row["hhmm"] or "")
        await state.set_state(UI.waiting_schedule_days)
        await state.update_data(sched_edit_row_id=row["id"],
                                sched_edit_field="days",
                                sched_chat_id=row["chat_id"],
                                sched_chat_row_id=row["chat_row_id"],
                                sched_hhmm=hhmm,
                                sched_min_messages=_row_field(row, "min_messages"),
                                sched_username=row["username"],
                                sched_title=row["title"],
                                sched_days=days)
        await _show_screen(cb, _schedule_days_text(days, hhmm, editing=True),
                           _schedule_days_kb(days, hhmm))

    @router.callback_query(F.data.startswith("sch:lim:"))
    async def cb_sch_lim(cb: CallbackQuery, state: FSMContext):
        """«Объём саммари» у существующей строки: тот же выбор периодов."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        row = await db.get_schedule(cb.data.split(":")[2], cb.from_user.id)
        if row is None:
            await _ack(cb, t("sched.row_missing"))
            return
        await state.set_state(UI.waiting_schedule_limit)
        await state.update_data(sched_edit_row_id=row["id"],
                                sched_edit_field="period",
                                sched_chat_id=row["chat_id"],
                                sched_chat_row_id=row["chat_row_id"],
                                sched_hhmm=row["hhmm"],
                                sched_username=row["username"],
                                sched_title=row["title"])
        await _show_screen(
            cb,
            t("sched.limit_edit", title=_chat_title_html(row), period=row['period']),
            _schedule_limit_kb(await _last_period(db, cb.from_user.id),
                               back=f"sch:edit:{row['id']}"))

    @router.callback_query(F.data.startswith("sch:days:"))
    async def cb_sch_days_edit(cb: CallbackQuery, state: FSMContext):
        """«Дни недели» у существующей строки: те же галки, что при добавлении."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        row = await db.get_schedule(cb.data.split(":")[2], cb.from_user.id)
        if row is None:
            await _ack(cb, t("sched.row_missing"))
            return
        days = parse_days(_row_field(row, "days")) or _days_all()
        hhmm = str(row["hhmm"] or "")
        await state.set_state(UI.waiting_schedule_days)
        await state.update_data(sched_edit_row_id=row["id"],
                                sched_edit_field="days",
                                sched_chat_id=row["chat_id"],
                                sched_chat_row_id=row["chat_row_id"],
                                sched_hhmm=hhmm,
                                sched_min_messages=_row_field(row, "min_messages"),
                                sched_username=row["username"],
                                sched_title=row["title"],
                                sched_days=days)
        await _show_screen(cb, _schedule_days_text(days, hhmm, editing=True),
                           _schedule_days_kb(days, hhmm))

    @router.callback_query(F.data.startswith("sch:cond:"))
    async def cb_sch_cond_edit(cb: CallbackQuery, state: FSMContext):
        """«Условия выполнения» у существующей строки."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        row = await db.get_schedule(cb.data.split(":")[2], cb.from_user.id)
        if row is None:
            await _ack(cb, t("sched.row_missing"))
            return
        need = _row_field(row, "min_messages")
        await state.set_state(UI.waiting_schedule_cond)
        await state.update_data(sched_edit_row_id=row["id"],
                                sched_edit_field="condition",
                                sched_chat_id=row["chat_id"],
                                sched_chat_row_id=row["chat_row_id"],
                                sched_hhmm=row["hhmm"],
                                sched_username=row["username"],
                                sched_title=row["title"],
                                sched_min_messages=need)
        await _show_screen(cb, _schedule_cond_text(need),
                           _schedule_cond_kb(need))

    @router.callback_query(F.data.startswith("schl:"))
    async def cb_schl(cb: CallbackQuery, state: FSMContext):
        """Объём выбран: «12 часов», «1 день», «▶️ последнее» или «✏️ Задать»."""
        if not await check_access(alert_service, db, cfg, cb):
            return
        code = cb.data.split(":", 1)[1]
        data = await state.get_data()
        if code == "custom":
            # То же управление «Задать», что на экране отправки: единицы
            # измерения и число отправляются так же, меняется только приёмник.
            await state.set_state(UI.waiting_custom_period)
            await state.update_data(sched_mode=True, custom_value=None,
                                    custom_unit=None)
            await _show_screen(
                cb, t("period.custom_help"),
                custom_period_kb(data.get("sched_chat_row_id") or 0,
                                 back="sch:step:limit"))
            return
        if not (data.get("sched_edit_row_id") or data.get("sched_chat_row_id")):
            await state.clear()
            await _ack(cb, t("sched.session_lost"))
            return
        if code == "last":
            # Same rule as on the send screen: the slot is never empty
            # (see `_last_period`), so the button always has a period to store.
            code = await _last_period(db, cb.from_user.id)
        if code == SINCE_PERIOD:
            # Not a core period: the window is resolved at fire time from the
            # last publication (`scheduler._since_window`), so it is stored as
            # a marker and never lands in «мой период».
            await _sched_after_limit(cb, state, data, code)
            return
        # Кнопка может прийти и подделанным callback-ом: в БД пишем только
        # объём, который ядро реально разбирает.
        if parse_limit(code) is None:
            await _ack(cb, t("sched.bad_limit"))
            return
        await _sched_after_limit(cb, state, data, code)

    async def _sched_custom_period(target, state: FSMContext, value: str,
                                   unit: str) -> None:
        """«Задать» в расписании: собрать код периода и записать его в строку."""
        code = build_custom_period(value, unit)
        if code is None:
            await _hint(target, _custom_period_hint(unit, value))
            return
        data = await state.get_data()
        await db.set_last_period(target.from_user.id, code)
        ev(f"schedule custom_period user_id={target.from_user.id} period={code}")
        await _sched_after_limit(target, state, data, code)

    async def _sched_after_limit(target, state: FSMContext, data: dict,
                                 code: str) -> None:
        """Объём выбран: правка сохраняется сразу, добавление идёт дальше.

        У новой строки остались шаг «Порог сообщений» и шаг «Период»,
        поэтому запись создаётся только после них: полусозданная строка (уже в
        расписании, но без времени и порога) показывала бы не то, что человек
        выбрал, а отказаться от неё он уже не мог бы — «Назад» вёл бы в список.
        """
        if data.get("sched_edit_row_id"):
            await _sched_store(target, state, data, code)
            return
        await state.update_data(sched_period=code)
        await state.set_state(UI.waiting_schedule_cond)
        data = await state.get_data()
        await _schedule_cond_screen(target, data.get("sched_min_messages"))

    async def _sched_store(target, state: FSMContext, data: dict,
                           limit_token: str = None, hhmm: str = None,
                           days: str = None, min_messages=None) -> None:
        """Пишет строку расписания: добавление или правка одного поля."""
        uid = target.from_user.id
        edit_id = data.get("sched_edit_row_id")
        field = data.get("sched_edit_field")
        chat_id = data.get("sched_chat_id")
        username = data.get("sched_username")
        title = data.get("sched_title")
        if hhmm is None:
            hhmm = str(data.get("sched_hhmm") or "")
        # The period screen owns BOTH days and time now, so a save from it
        # writes both; a row may have no time at all when it lives by its
        # threshold.
        hhmm_arg = hhmm if field in ("time", "days") else None
        period_arg = limit_token if field == "period" else None
        days_arg = days if field == "days" else None
        min_arg = min_messages if field == "condition" else None
        # У добавления объём приходит из шага объёма и лежит в состоянии: до
        # записи его отдельно не передают.
        limit_token = limit_token or data.get("sched_period")
        if edit_id:
            if (not hhmm_arg and not period_arg and days_arg is None
                    and min_arg is None):
                await _ack(target, t("sched.session_lost_short"))
                return
        elif not (data.get("sched_chat_row_id") and chat_id and limit_token):
            await _ack(target, t("sched.session_add"))
            return
        elif not hhmm and not int(data.get("sched_min_messages") or 0):
            # Neither a time nor a threshold: this row would never fire.
            await _ack(target, t("sched.need_time"))
            return
        label = title or (("@" + username) if username else str(chat_id))
        await state.clear()
        if edit_id:
            ok = await db.update_schedule(edit_id, uid, hhmm=hhmm_arg,
                                          period=period_arg, days=days_arg,
                                          min_messages=min_arg)
            ev(f"schedule updated user_id={uid} row={edit_id} field={field} ok={ok}")
            await _rec(db, uid, "schedule_updated",
                       f"{label} {field} {'ok' if ok else 'conflict'}")
            if not ok:
                text, kb = await _schedules_screen(uid)
                await _show(target, t("sched.conflict") + text, kb)
                return
            headline = t("sched.updated")
        else:
            days_value = (days if days is not None
                          else days_token(_days_from_state(data)))
            need_value = (min_messages if min_messages is not None
                          else data.get("sched_min_messages"))
            row_id_new = await db.add_schedule(
                uid, chat_id, hhmm, limit_token, username=username, title=title,
                days=days_value, min_messages=need_value)
            if row_id_new:
                # A schedule is the owner saying «это мой чат»: exactly like a
                # manual add, it takes the chat out of the running campaigns.
                # The campaign's own sweep (`detach_personal_targets`) would
                # catch it a minute later; doing it here keeps the two paths one
                # gesture, and the target leaves before the next pass.
                await db.detach_outreach_target(uid, chat_id)
                ev(f"schedule added user_id={uid} chat_id={chat_id} "
                   f"hhmm={hhmm} limit={limit_token} days={days_value or '*'}"
                   f" min={need_value or 0}")
                await _rec(db, uid, "schedule_added",
                           f"{label} {hhmm} {limit_token} "
                           f"days={days_value or '*'} min={need_value or 0}")
                headline = t(
                    "sched.created", label=escape_html(label),
                    when=_schedule_when(hhmm, days_label(days_value)))
            else:
                headline = t("sched.exists")
        if scheduler is not None:
            # Время могло измениться: перерегистрируем задания из базы.
            try:
                await scheduler.reload()
            except Exception as exc:
                ev(f"schedule reload failed: {type(exc).__name__}")
        # И конец мастера, и любая правка поля заканчиваются КАРТОЧКОЙ строки, а
        # не списком: человек видит, что получилось, и следующее поле — одно
        # нажатие; «ОК» внизу возвращает к списку (решение 25.11.2026).
        row_id_shown = edit_id or row_id_new
        if row_id_shown:
            row = await db.get_schedule(row_id_shown, uid)
            if row is not None:
                await _schedule_edit_screen(target, uid, row, headline=headline)
                return
        # Подтверждение — сообщением (см. _show), а не всплывающей плашкой
        # answerCallbackQuery: она ограничена 200 знаками и списка не показывает.
        text, kb = await _schedules_screen(uid)
        await _show(target, headline + "\n\n" + text, kb)

    @router.callback_query(F.data.startswith("sch:del:"))
    async def cb_sch_del(cb: CallbackQuery):
        if not await check_access(alert_service, db, cfg, cb):
            return
        row_id = cb.data.split(":")[2]
        removed = await db.delete_schedule(row_id, cb.from_user.id)
        ev(f"schedule removed user_id={cb.from_user.id} row={row_id} found={removed}")
        await _rec(db, cb.from_user.id, "schedule_removed", f"row={row_id} found={removed}")
        if scheduler is not None and removed:
            try:
                await scheduler.reload()
            except Exception as exc:
                ev(f"schedule reload failed: {type(exc).__name__}")
        text, kb = await _schedules_screen(cb.from_user.id)
        await _show_screen(
            cb, (t("common.deleted") if removed else t("common.not_found"))
            + "\n" + text, kb)

    # ══════════════════════ admin panel ══════════════════════
    async def _admin_only(cb: CallbackQuery) -> bool:
        if not cfg.is_admin(cb.from_user.id):
            await _ack(cb, t("common.unavailable"))
            return False
        return True

    def _slot_values(role: str) -> tuple:
        if role == 'admin':
            return core.admin_llm_provider, core.admin_model
        return core.guest_llm_provider, core.guest_model

    async def _model_panel_text() -> str:
        def _slot_lines(role: str) -> list:
            provider, model = _slot_values(role)
            if not provider and not model:
                src = t("models.src_none")
                prov, model = core.llm_provider, core.current_model
            else:
                src = t("models.src_slot")
                prov = provider or core.llm_provider
            return [
                t("models.slot", name='👑 Admin' if role == 'admin' else '👥 Guest',
                  model=escape_html(model or t("models.none")), provider=prov, src=src,
                  reasoning=main.reasoning_display(core, prov)),
            ]
        lines = [t("models.title"), ""] + _slot_lines('admin') \
            + _slot_lines('guest') + [""]
        if core.reserve_provider and core.reserve_model:
            lines.append(t("models.reserve_line",
                           model=escape_html(core.reserve_model),
                           provider=core.reserve_provider))
        else:
            lines.append(t("models.reserve_unset"))
        lines.append("")
        lines.append(t("models.note"))
        return "\n".join(lines)

    def _model_panel_kb() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t("models.admin_button"),
                                  callback_data="adm:modelpick:admin")],
            [InlineKeyboardButton(text=t("models.guest_button"),
                                  callback_data="adm:modelpick:guest")],
            [InlineKeyboardButton(text=t("models.reason_button"),
                                  callback_data="adm:reasonpick")],
            [InlineKeyboardButton(text=t("models.reserve_button"),
                                  callback_data="adm:reservepick")],
            [InlineKeyboardButton(text=t("admin.back"), callback_data="adm:main")],
        ])

    @router.callback_query(F.data == "adm:main")
    async def cb_adm_main(cb: CallbackQuery, state: FSMContext, bot):
        if not await _admin_only(cb):
            return
        await state.clear()
        # Retention: journal older than BOT_EVENTS_RETENTION_DAYS is dropped here
        # (the screen trail follows the same window).
        cutoff = _iso(_now_utc() - timedelta(days=cfg.events_retention_days))
        pruned = await db.prune_events(cutoff)
        pruned_nav = await db.prune_nav(cutoff)
        today = quota.day_key()
        users = await db.count_users()
        summ_today = await db.get_usage_total(today)
        summ_all = await db.get_usage_total()
        tok_today = await db.get_token_usage(day=today)
        tok_all = await db.get_token_usage()
        # Stars: our own ledger (credited / refunded) plus the bot's live
        # balance. The balance is a network call, so a failure only blanks it.
        stars = await db.sum_stars()
        stars_balance = "—"
        try:
            amount = await bot.get_my_star_balance()
            stars_balance = _fmt_int(int(getattr(amount, "amount", 0) or 0))
        except Exception as exc:
            ev(f"star balance failed: {type(exc).__name__}")
        text = t(
            "admin.panel_title", today=today,
            starts=await db.count_events_of_kind('start', today),
            summ_today=summ_today,
            quota_denied=await db.count_events_of_kind('quota_denied', today),
            access_denied=await db.count_events_of_kind('access_denied', today),
            summary_error=await db.count_events_of_kind('summary_error', today),
            tok_today=_fmt_int(tok_today['total_tokens']),
            users=users, summ_all=summ_all, runs=tok_all['runs'],
            tok_all=_fmt_int(tok_all['total_tokens']),
            prompt=_fmt_int(tok_all['prompt_tokens']),
            completion=_fmt_int(tok_all['completion_tokens']),
            errors=_fmt_int(tok_all['errors']), events=await db.count_events(),
            idle=await db.count_start_only_users(),
            cancelled=await db.count_start_cancel_users(),
            stars_paid=_fmt_int(stars['paid']),
            stars_refunded=_fmt_int(stars['refunded']),
            stars_balance=stars_balance,
            pruned=(t("admin.panel_pruned", pruned=pruned, nav=pruned_nav)
                    if pruned or pruned_nav else ""),
            admin_model=core.admin_model or core.current_model or t("models.none"),
            admin_provider=core.admin_llm_provider or core.llm_provider,
            guest_model=core.guest_model or core.current_model or t("models.none"),
            guest_provider=core.guest_llm_provider or core.llm_provider)
        guest_counts = await db.guest_join_counts()
        guest_problems = sum(int(guest_counts.get(state, 0) or 0)
                             for state in ("pending", "failed", "gave_up"))
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t("admin.panel_users"), callback_data="adm:users:0")],
            [InlineKeyboardButton(text=t("admin.panel_journal"), callback_data="adm:log:0")],
            [InlineKeyboardButton(text=t("admin.panel_pubs"), callback_data="adm:pubs")],
            [InlineKeyboardButton(text=t("admin.panel_sched"), callback_data="adm:sched")],
            [InlineKeyboardButton(text=t("admin.panel_model"), callback_data="adm:model")],
            [InlineKeyboardButton(text=t("admin.panel_invites"), callback_data="adm:inv")],
            [InlineKeyboardButton(text=t("admin.panel_guestchat"), callback_data="adm:guestchat")],
            # The guests' own failures: a personal add never touches a campaign
            # plan, so its list cannot live with the campaign's one. The label
            # carries the COUNT — the panel is where the owner notices there is
            # something to work through, and opening the screen to find an empty
            # list is a wasted tap.
            [InlineKeyboardButton(
                text=t("admin.panel_guests_count", count=guest_problems)
                if guest_problems else t("admin.panel_guests"),
                callback_data="adm:guests:0")],
            [InlineKeyboardButton(text=t("admin.panel_csv_users"), callback_data="adm:csv:users")],
            [InlineKeyboardButton(text=t("admin.panel_csv_events"), callback_data="adm:csv:events")],
            [InlineKeyboardButton(text=t("admin.panel_alert_test"), callback_data="adm:alerttest")],
            # The campaign lives one level deeper now — a submenu of switches
            # and intervals that apply without a restart — but its label still
            # carries the STATE, so «is it stopped?» is answered without
            # opening it.
            [InlineKeyboardButton(
                text=t("admin.panel_outreach_state",
                       label=t("admin.panel_outreach_settings"),
                       state=t("admin.os_short_paused"
                               if await outreach.paused(db)
                               else "admin.os_short_running")),
                callback_data="adm:outreach")],
            [InlineKeyboardButton(text=t("common.back_menu"), callback_data="menu:main")],
        ])
        await _show_screen(cb, text, kb)

    # ── «⚙️ Настройки рассылок»: switches that apply without a restart ─────
    # Values written here land in the `settings` table and the campaign loop
    # re-reads them on every pass (`outreach.load_runtime`), so nothing on these
    # screens waits for `systemctl restart`. The tracked files stay the
    # defaults: BOT_CONFIG.txt for the intervals, the plan file for a chat's own
    # `max_messages`; «Вернуть из файла» drops the override.
    def _os_plain(setting, value) -> str:
        """A value in its own unit: seconds as s/min/h, messages as a count.

        Seconds keep their remainder: 90 must read «1 мин 30 с», not «1 мин» —
        the operator compares the screen with BOT_CONFIG.txt, where 90 is exact.
        No «от/до» here: the bounds need the bare number, the row adds the half.
        """
        if value is None:
            return t("admin.os_unset")
        value = int(value)
        if setting.kind == "messages":
            return t("admin.os_fmt_msgs", value=value)
        if value < 60:
            return t("admin.os_fmt_sec", value=value)
        if value < 3600:
            minutes, seconds = divmod(value, 60)
            if seconds:
                return t("admin.os_fmt_min_sec", minutes=minutes, seconds=seconds)
            return t("admin.os_fmt_min", value=minutes)
        hours, rest = divmod(value, 3600)
        minutes = rest // 60
        if minutes:
            return t("admin.os_fmt_hm", hours=hours, minutes=minutes)
        return t("admin.os_fmt_hour", value=hours)

    def _os_value(setting, value) -> str:
        return _os_edge(setting, _os_plain(setting, value))

    def _os_bounds(setting) -> str:
        """The allowed range in the units the setting is READ in.

        «от 0 до 86400 секунд» is arithmetically right and useless next to a row
        that says «15 мин»: the operator cannot compare them.
        """
        if setting.kind == "messages":
            return t("admin.os_bounds_messages",
                     min=setting.minimum, max=setting.maximum)
        return t("admin.os_bounds", low=_os_plain(setting, setting.minimum),
                 high=_os_plain(setting, setting.maximum))

    def _os_hint(setting) -> str:
        """How to write the value: the screen shows minutes, the DB keeps seconds."""
        return t("admin.os_hint_messages" if setting.kind == "messages"
                 else "admin.os_hint_seconds")

    def _os_edge(setting, value: str) -> str:
        """«от 15 мин» / «до 10 мин» — the pair's half goes into the value.

        The screen is a list of buttons, and a name like «Пауза между
        вступлениями: минимум» wraps and gets cut by Telegram — the two rows of
        a pair then stop being readable at a glance. Saying «Между вступлениями
        — от 1 мин» keeps the shared part short and puts the difference where
        the number already is. Settings that are not half of a pair are unchanged.
        """
        if setting.edge in ("min", "max"):
            return t(f"admin.os_edge_{setting.edge}", value=value)
        return value

    def _os_file_value(setting):
        """What the tracked files give, or None when they give nothing."""
        if setting.attr is None:
            return None
        return int(getattr(cfg, setting.attr, 0) or 0)

    async def _os_current(setting):
        """(value in force, True when the panel overrides the file)."""
        stored = outreach.parse_setting(setting,
                                        await db.get_setting(setting.key))
        if stored is not None:
            return stored, True
        return _os_file_value(setting), False

    def _os_name(setting) -> str:
        return t(f"admin.os_{setting.key}_name")

    MANUAL_PER_PAGE = 8

    def _manual_label(row) -> str:
        """The button/line name of one chat, escaped and clipped.

        Escaped because a chat title is foreign data and the bot sends with
        `parse_mode=HTML`; clipped because a button label wraps, and a name cut
        at 48 characters still says which chat to open.
        """
        name = row["title"] or (("@" + row["username"]) if row["username"]
                                else row["ref"])
        name = escape_html(name)
        return name if len(name) <= 48 else name[:47] + "…"

    async def _manual_view(offset: int):
        """(text, keyboard) of «куда не удалось вступить».

        Built from `outreach.manual_rows` — the same rows `manual.csv` is
        written from, so the panel and the file cannot disagree. A chat with an
        openable link becomes a URL button; a captcha or a request the chat's
        admins decide cannot be passed from here, and the short reason says
        which of the two it is.
        """
        all_rows = await outreach.manual_rows(db)
        rows = [row for row in all_rows if row["state"] in outreach.HUMAN_STATES]
        counts: dict = {}
        for row in all_rows:
            counts[row["state"]] = counts.get(row["state"], 0) + 1
        back = [InlineKeyboardButton(text=t("admin.os_back"),
                                     callback_data="adm:outreach")]
        if not rows:
            return (t("admin.manual_empty"),
                    InlineKeyboardMarkup(inline_keyboard=[back]))
        pages = max(1, -(-len(rows) // MANUAL_PER_PAGE))
        page = max(0, min(offset // MANUAL_PER_PAGE, pages - 1))
        window = rows[page * MANUAL_PER_PAGE:(page + 1) * MANUAL_PER_PAGE]
        lines = [t("admin.manual_title", count=len(rows)), "",
                 t("admin.manual_hint")]
        buttons = []
        for row in window:
            label = _manual_label(row)
            # A chat that muted us until a captcha is passed ends up `blocked`
            # when the wait is over; «заблокирован» alone hides the one action
            # that can bring it back (pass the check in your own client).
            reason_key = f"admin.manual_reason_{row['state']}"
            if (row["state"] == "blocked"
                    and str(row.get("last_error") or "").startswith(
                        "verify_timeout")):
                reason_key = "admin.manual_reason_verify_timeout"
            elif (row["state"] == "blocked"
                  and str(row.get("last_error") or "").startswith(
                      "gate_timeout")):
                reason_key = "admin.manual_reason_gate"
            reason = t(reason_key)
            lines.append(t("admin.manual_row" if row["link"]
                           else "admin.manual_row_nolink",
                           title=label, reason=reason))
            if row["link"]:
                # A URL button opens the chat in the client: the operator taps
                # and joins by hand, which is the whole point of this screen.
                buttons.append([InlineKeyboardButton(text=label,
                                                     url=row["link"])])
        if pages > 1:
            lines.append(t("admin.manual_page", page=page + 1, pages=pages))
        lines += ["", t("admin.manual_note",
                        rejected=counts.get("rejected", 0),
                        dropped=counts.get("dropped", 0))]
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                text=t("admin.page_prev"),
                callback_data=f"adm:os:manual:{(page - 1) * MANUAL_PER_PAGE}"))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(
                text=t("admin.page_next"),
                callback_data=f"adm:os:manual:{(page + 1) * MANUAL_PER_PAGE}"))
        if nav:
            buttons.append(nav)
        buttons.append(back)
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)

    async def _guest_joins_view(offset: int):
        """(text, keyboard) of «куда не удалось вступить гостям».

        Built from `guest_joins` (`service/db.py`), the record an add through
        the bot's own «Добавить чат» writes — the campaign's manual list cannot
        answer this: its rows belong to a plan, and a personal failure lived
        only in `memberships`, which is keyed by the shared ACCOUNT and never
        says WHICH guest asked. Settled rows are left out: a chat the guest did
        get into (or one whose request was approved later) disappears by itself.
        """
        rows = await db.list_guest_joins(("pending", "failed", "gave_up"))
        counts = await db.guest_join_counts()
        back = [InlineKeyboardButton(text=t("admin.back"),
                                     callback_data="adm:main")]
        if not rows:
            return (t("admin.guests_empty"),
                    InlineKeyboardMarkup(inline_keyboard=[back]))
        pages = max(1, -(-len(rows) // MANUAL_PER_PAGE))
        page = max(0, min(offset // MANUAL_PER_PAGE, pages - 1))
        window = rows[page * MANUAL_PER_PAGE:(page + 1) * MANUAL_PER_PAGE]
        lines = [t("admin.guests_title", count=len(rows)), "",
                 t("admin.guests_hint")]
        buttons = []
        names: dict = {}
        for row in window:
            owner = int(row["owner_id"])
            keys = row.keys() if hasattr(row, "keys") else ()
            if (row["via"] if "via" in keys else None) == "panel":
                # The panel's own connection, not a guest's: naming the admin
                # who pressed it as «гость» was a lie of the row (22.11.2026).
                who = t("admin.guests_who_panel")
            else:
                if owner not in names:
                    names[owner] = await _guest_name(owner)
                who = names[owner]
            label = _guest_label(row)
            link = _guest_link(row)
            lines.append(t("admin.guests_row" if link
                           else "admin.guests_row_nolink",
                           who=who, title=label,
                           reason=_guest_reason(row["state"], row["reason"])))
            if link:
                buttons.append([InlineKeyboardButton(text=label, url=link)])
        if pages > 1:
            lines.append(t("admin.guests_page", page=page + 1, pages=pages))
        lines += ["", t("admin.guests_note", joined=counts.get("joined", 0))]
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                text=t("admin.page_prev"),
                callback_data=f"adm:guests:{(page - 1) * MANUAL_PER_PAGE}"))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(
                text=t("admin.page_next"),
                callback_data=f"adm:guests:{(page + 1) * MANUAL_PER_PAGE}"))
        if nav:
            buttons.append(nav)
        buttons.append(back)
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)

    async def _guest_name(owner_id: int) -> str:
        """Who tried: @username, else the name Telegram shows, else the id.

        The screen is HTML, so the name (free text) is escaped here; `@name`
        and «id N» only ever carry safe characters.
        """
        return escape_html(await guest_talk.identity_for(db, owner_id))

    async def _os_view():
        """(text, keyboard) of the settings screen — shared by both entry paths."""
        paused = await outreach.paused(db)
        rows = [[InlineKeyboardButton(
            text=t("admin.os_resume" if paused else "admin.os_pause"),
            callback_data="adm:os:pause")]]
        for setting in outreach.SETTINGS:
            value, own = await _os_current(setting)
            # «✳️» marks a value the panel overrides: the file is not in force,
            # and a reset would change the behaviour back.
            rows.append([InlineKeyboardButton(
                text=("✳️ " if own else "")
                     + t("admin.os_row", name=_os_name(setting),
                         value=_os_value(setting, value)),
                callback_data=f"adm:os:set:{setting.key}")])
        # Two tools of the same trade, one level down with the switches: the
        # delivery report and the chats a human may still enter by hand.
        rows.append([InlineKeyboardButton(text=t("admin.panel_sched"),
                                          callback_data="adm:sched:os")])
        rows.append([InlineKeyboardButton(text=t("admin.panel_pubs"),
                                          callback_data="adm:pubs:os")])
        rows.append([InlineKeyboardButton(text=t("admin.os_manual"),
                                          callback_data="adm:os:manual")])
        rows.append([InlineKeyboardButton(text=t("admin.back"),
                                          callback_data="adm:main")])
        text = t("admin.os_title") + "\n\n" + t(
            "admin.os_hint",
            state=t("admin.os_state_paused" if paused
                    else "admin.os_state_running"))
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    @router.callback_query(F.data == "adm:outreach")
    async def cb_adm_outreach(cb: CallbackQuery, state: FSMContext):
        if not await _admin_only(cb):
            return
        await state.clear()
        text, kb = await _os_view()
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data == "adm:os:pause")
    async def cb_adm_os_pause(cb: CallbackQuery, state: FSMContext):
        """«⏸/▶️ Рассылка»: switch the campaign off or on, at once.

        `BOT_OUTREACH_ENABLED` decides whether the feature is installed; this
        decides whether it works right now. It has to be a button, not a config
        line: the moment a campaign must be stopped is the moment there is no
        time for a file edit and `systemctl restart`. The flag lives in the DB
        (`outreach.paused`), so it survives a restart and the loop sees it on
        its next pass — the two files keep being written either way.
        """
        if not await _admin_only(cb):
            return
        now_paused = not await outreach.paused(db)
        await outreach.set_paused(db, now_paused)
        await _rec(db, cb.from_user.id, "admin_action",
                   f"outreach {'paused' if now_paused else 'resumed'}")
        ev(f"outreach switched {'off' if now_paused else 'on'} "
           f"by user_id={cb.from_user.id}")
        await _ack(cb, t("admin.outreach_paused" if now_paused
                         else "admin.outreach_resumed"))
        await cb_adm_outreach(cb, state)

    @router.callback_query(F.data.startswith("adm:guests"))
    async def cb_adm_guests(cb: CallbackQuery, state: FSMContext):
        """«👥 Куда не удалось вступить гостям»: personal adds that did not work.

        The twin of the campaign's list, and a different question: these rows
        come from the bot's own «Добавить чат», not from a plan, and they name
        the user who tried. A settled row leaves the list by itself — the
        membership watcher closes it when the chat's admins approve.
        """
        if not await _admin_only(cb):
            return
        await state.clear()
        parts = cb.data.split(":")
        offset = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, kb = await _guest_joins_view(offset)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data.startswith("adm:os:manual"))
    async def cb_adm_os_manual(cb: CallbackQuery, state: FSMContext):
        """«🚪 Куда не удалось вступить»: the chats a human can still enter.

        The list is the manual work file in another form (`outreach.manual_rows`
        is what `manual.csv` is built from), so the panel and the file can never
        disagree. A chat with an openable link becomes a URL button; a captcha
        or a pending request cannot be passed from here, and saying so is the
        point of the short reason.
        """
        if not await _admin_only(cb):
            return
        await state.clear()
        parts = cb.data.split(":")
        offset = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, kb = await _manual_view(offset)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data.startswith("adm:os:set:"))
    async def cb_adm_os_setting(cb: CallbackQuery, state: FSMContext):
        if not await _admin_only(cb):
            return
        await state.clear()
        setting = outreach.SETTINGS_BY_KEY.get(cb.data.split(":", 3)[3])
        if setting is None:
            await _ack(cb, t("admin.os_stale"))
            return
        value, own = await _os_current(setting)
        text = t("admin.os_card",
                 name=_os_name(setting),
                 help=t(f"admin.os_{setting.key}_help"),
                 value=_os_value(setting, value),
                 source=t("admin.os_source_panel" if own
                          else "admin.os_source_file"),
                 bounds=_os_bounds(setting),
                 # This setting has no config field: the plan file carries it
                 # per chat, so «из файла: не задано» would be a lie.
                 file=(t("admin.os_file_per_chat") if setting.attr is None
                       else _os_value(setting, _os_file_value(setting))))
        rows = [[InlineKeyboardButton(
            text=t("admin.os_edit"),
            callback_data=f"adm:oset:{setting.key}")]]
        if own:
            rows.append([InlineKeyboardButton(
                text=t("admin.os_reset"),
                callback_data=f"adm:os:del:{setting.key}")])
        rows.append([InlineKeyboardButton(text=t("admin.os_back"),
                                          callback_data="adm:outreach")])
        await _show_screen(cb, text, InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:oset:"))
    async def cb_adm_os_prompt(cb: CallbackQuery, state: FSMContext):
        """«Изменить»: the prompt REPLACES the card the button was on.

        Measured 17.11: the owner pressed a button high in the chat history and
        the prompt appeared at the very bottom, so he had to scroll back and
        forth to read what to type. The Bot API cannot scroll a client, so the
        only place a screen can appear is where the message already is — hence
        an edit, like every other screen (`_show_screen`).
        """
        if not await _admin_only(cb):
            return
        setting = outreach.SETTINGS_BY_KEY.get(cb.data.split(":", 2)[2])
        if setting is None:
            await _ack(cb, t("admin.os_stale"))
            return
        await state.set_state(UI.waiting_outreach_setting)
        value, _own = await _os_current(setting)
        # The key travels in the FSM data: the answer is a plain message, and
        # there is no callback to carry the setting.
        await state.update_data(outreach_setting=setting.key,
                                outreach_prompt=cb.message.message_id)
        await _show_screen(cb, t(
            "admin.os_prompt", name=_os_name(setting),
            value=_os_value(setting, value), bounds=_os_bounds(setting),
            hint=_os_hint(setting)),
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text=t("common.cancel_button"),
                callback_data="adm:os:cancel")]]))

    @router.callback_query(F.data == "adm:os:cancel")
    async def cb_adm_os_cancel(cb: CallbackQuery, state: FSMContext):
        """«❌ Отмена» on the prompt: back to the settings screen, in place."""
        if not await _admin_only(cb):
            return
        await state.clear()
        await cb_adm_outreach(cb, state)

    @router.callback_query(F.data.startswith("adm:os:del:"))
    async def cb_adm_os_reset(cb: CallbackQuery, state: FSMContext):
        if not await _admin_only(cb):
            return
        setting = outreach.SETTINGS_BY_KEY.get(cb.data.split(":", 3)[3])
        if setting is None:
            await _ack(cb, t("admin.os_stale"))
            return
        await db.delete_setting(setting.key)
        await outreach.load_runtime(outreach_state, db)
        file_value = _os_file_value(setting)
        await _rec(db, cb.from_user.id, "admin_action",
                   f"outreach setting {setting.key}=reset")
        ev(f"outreach setting {setting.key} reset by user_id={cb.from_user.id}")
        await _ack(cb, t("admin.os_reset_done", name=_os_name(setting),
                         value=_os_value(setting, file_value))
                   if file_value is not None else t("admin.os_reset_none"))
        await cb_adm_outreach(cb, state)

    @router.message(StateFilter(UI.waiting_outreach_setting))
    async def on_adm_os_value(message: Message, state: FSMContext, bot):
        """The typed value of a campaign setting: validated, saved, applied.

        The ANSWER goes below the typed message — that is where the owner is.
        The PROMPT was an edit of the card up in the chat, and once it has done
        its work it is removed: an armed-looking «Отмена» must not stay above a
        screen whose live copy is now at the bottom.
        """
        user = message.from_user
        if not cfg.is_admin(user.id):
            await state.clear()
            return
        data = await state.get_data()
        key = str(data.get("outreach_setting") or "")
        prompt_id = data.get("outreach_prompt")
        setting = outreach.SETTINGS_BY_KEY.get(key)
        text = (message.text or "").strip()

        async def _drop_prompt() -> None:
            """Best-effort: a message already gone must not break the save."""
            if prompt_id is None:
                return
            try:
                await bot.delete_message(message.chat.id, int(prompt_id))
            except Exception as exc:
                ev(f"outreach prompt cleanup failed user_id={user.id}: "
                   f"{type(exc).__name__}")
        if text in CANCEL_WORDS or not text:
            await state.clear()
            await _drop_prompt()
            await message.answer(t("common.cancelled"),
                                 reply_markup=_menu_keyboard())
            return
        if setting is None:
            await state.clear()
            await _drop_prompt()
            await message.answer(t("admin.os_stale"))
            return
        # The typed value may carry a unit («5 мин»): the screen shows minutes,
        # the stored number is seconds, and a bare «5» used to mean 5 seconds.
        value = outreach.parse_setting_input(setting, text)
        if value is None:
            # The prompt stays open: a typo must not cost the setting screen.
            await message.answer(t("admin.os_bad", hint=_os_hint(setting)))
            return
        # The ends of a range must not cross: a minimum above the maximum is
        # not a range, and the pause would silently fall back to one end.
        for low_key, high_key in outreach.SETTING_PAIRS:
            if key not in (low_key, high_key):
                continue
            other_key = high_key if key == low_key else low_key
            other = outreach.SETTINGS_BY_KEY[other_key]
            other_value, _own = await _os_current(other)
            if other_value is None:
                continue
            crossed = (value > other_value if key == low_key
                       else value < other_value)
            if crossed:
                await message.answer(t(
                    "admin.os_order",
                    value=_os_plain(setting, value),
                    side=t("admin.os_side_min" if key == low_key
                           else "admin.os_side_max"),
                    other_name=_os_name(other),
                    other_value=_os_value(other, other_value)))
                return
        await state.clear()
        await db.set_setting(key, str(value))
        # Apply at once rather than on the next pass: the screen below shows
        # what the campaign will really use, not what was typed.
        await outreach.load_runtime(outreach_state, db)
        await _rec(db, user.id, "admin_action",
                   f"outreach setting {key}={value}")
        ev(f"outreach setting {key}={value} by user_id={user.id}")
        text_view, kb = await _os_view()
        await _drop_prompt()
        await message.answer(t("admin.os_saved", name=_os_name(setting),
                                value=_os_value(setting, value))
                             + "\n\n" + text_view, reply_markup=kb)

    # ── users ─────────────────────────────────────────────────────────────
    def _norm_filters(raw) -> str:
        """Canonical filter string: known codes only, in catalog order."""
        present = set(str(raw or ""))
        return "".join(code for code in USER_FILTERS if code in present)

    async def _admin_filter_view(order: str, filters: str):
        """(text, keyboard) of the filter picker with the current selection."""
        count = await db.count_users(filters)
        rows = []
        for code in USER_FILTERS:
            mark = "✅ " if code in filters else "▫️ "
            rows.append([InlineKeyboardButton(
                text=mark + t(f"admin.filter_{code}"),
                callback_data=f"adm:uftog:{order}:{filters}:{code}")])
        rows.append([InlineKeyboardButton(
            text=t("admin.filter_show", count=count),
            callback_data=f"adm:users:0:{order}:{filters}")])
        rows.append([
            InlineKeyboardButton(
                text=t("admin.filter_reset"),
                callback_data=f"adm:ufilter:{order}:"),
            InlineKeyboardButton(
                text=t("admin.back"),
                callback_data=f"adm:users:0:{order}:{filters}"),
        ])
        return (t("admin.filter_title", count=count),
                InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:users:"))
    async def cb_adm_users(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        parts = cb.data.split(":")
        offset = int(parts[2] or 0)
        order = (parts[3] if len(parts) > 3 and parts[3] else DEFAULT_USER_ORDER)
        if order not in USER_ORDERS:
            order = DEFAULT_USER_ORDER
        filters = _norm_filters(parts[4] if len(parts) > 4 else "")
        today = quota.day_key()
        total = await db.count_users(filters)
        users = await db.list_users_with_stats(today, ADMIN_PAGE_USERS, offset,
                                               order, filters)
        rows = []
        for user in users:
            crown = "👑 " if user["is_admin"] else ""
            name = user["username"] or str(user["tg_user_id"])
            rows.append([InlineKeyboardButton(
                text=t("admin.user_row", crown=crown, name=name,
                       plan=_plan_short(user),
                       summaries=user['summaries_total'],
                       stars=_fmt_int(user['stars_paid'])),
                callback_data=f"adm:user:{user['tg_user_id']}")])
        rows.append([
            InlineKeyboardButton(text=t("admin.search_button"),
                                 callback_data="adm:usearch"),
            InlineKeyboardButton(text=t("admin.add_user"),
                                 callback_data="adm:adduser"),
        ])
        nav = []
        if offset > 0:
            nav.append(InlineKeyboardButton(
                text=t("admin.page_prev"),
                callback_data=f"adm:users:{max(0, offset - ADMIN_PAGE_USERS)}:"
                              f"{order}:{filters}"))
        if offset + ADMIN_PAGE_USERS < total:
            nav.append(InlineKeyboardButton(
                text=t("admin.page_next"),
                callback_data=f"adm:users:{offset + ADMIN_PAGE_USERS}:"
                              f"{order}:{filters}"))
        if nav:
            rows.append(nav)
        rows.append([InlineKeyboardButton(
            text=t("admin.filter_button", count=len(filters)),
            callback_data=f"adm:ufilter:{order}:{filters}")])
        rows.append([InlineKeyboardButton(
            text=t("admin.sort_button", sort=t(f"admin.sort_{order}")),
            callback_data=f"adm:usort:{order}:{filters}")])
        rows.append([InlineKeyboardButton(text=t("admin.back"),
                                          callback_data="adm:main")])
        shown = f"{offset + 1}–{offset + len(users)}" if users else "0"
        await _show_screen(cb, t("admin.users_title", shown=shown, total=total),
                           InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data == "adm:usearch")
    async def cb_adm_usearch(cb: CallbackQuery, state: FSMContext):
        """The panel's «🔍 Поиск»: a typed @username or id."""
        if not await _admin_only(cb):
            return
        await _ack(cb)
        await state.set_state(UI.waiting_user_search)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=t("common.cancel"), callback_data="adm:usearch_cancel")]])
        await _show_screen(cb, t("admin.search_prompt"), kb)

    @router.callback_query(F.data == "adm:usearch_cancel")
    async def cb_adm_usearch_cancel(cb: CallbackQuery, state: FSMContext):
        if not await _admin_only(cb):
            return
        await state.clear()
        await _ack(cb)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=t("common.list_back"), callback_data="adm:users:0")]])
        await _show_screen(cb, t("common.cancelled"), kb)

    @router.callback_query(F.data.startswith("adm:usort:"))
    async def cb_adm_usort(cb: CallbackQuery):
        """Sort-key picker for the user list; a choice re-opens the list."""
        if not await _admin_only(cb):
            return
        parts = cb.data.split(":")
        current = parts[2] or DEFAULT_USER_ORDER
        if current not in USER_ORDERS:
            current = DEFAULT_USER_ORDER
        filters = _norm_filters(parts[3] if len(parts) > 3 else "")
        rows = []
        for key in USER_ORDERS:
            mark = "✅ " if key == current else ""
            rows.append([InlineKeyboardButton(
                text=mark + t(f"admin.sort_{key}"),
                callback_data=f"adm:users:0:{key}:{filters}")])
        rows.append([InlineKeyboardButton(
            text=t("common.list_back"),
            callback_data=f"adm:users:0:{current}:{filters}")])
        await _show_screen(cb, t("admin.sort_title"),
                           InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:ufilter:"))
    async def cb_adm_ufilter(cb: CallbackQuery):
        """Filter (narrowing) picker for the user list."""
        if not await _admin_only(cb):
            return
        parts = cb.data.split(":")
        order = parts[2] or DEFAULT_USER_ORDER
        if order not in USER_ORDERS:
            order = DEFAULT_USER_ORDER
        filters = _norm_filters(parts[3] if len(parts) > 3 else "")
        await _show_screen(cb, *await _admin_filter_view(order, filters))

    @router.callback_query(F.data.startswith("adm:uftog:"))
    async def cb_adm_uftog(cb: CallbackQuery):
        """Toggles one filter code and re-renders the filter screen."""
        if not await _admin_only(cb):
            return
        parts = cb.data.split(":")
        order = parts[2] or DEFAULT_USER_ORDER
        if order not in USER_ORDERS:
            order = DEFAULT_USER_ORDER
        filters = _norm_filters(parts[3] if len(parts) > 3 else "")
        code = parts[4] if len(parts) > 4 else ""
        if code in USER_FILTERS:
            present = set(filters) ^ {code}
            filters = _norm_filters("".join(present))
        await _show_screen(cb, *await _admin_filter_view(order, filters))

    async def _admin_user_view(uid: int):
        """The admin card of one user: (text, keyboard) or None if gone.

        One builder for both places that need it: opening the card and changing
        the plan (the card is re-rendered so its button shows the new action).
        """
        row = await db.get_user(uid)
        if row is None:
            return None
        today = quota.day_key()
        stats = await db.get_user_stats(uid, today)
        tok = await db.get_token_usage(tg_user_id=uid)
        chats = await db.list_chats(uid, engine.reader_key(cfg, uid))
        chat_lines = [f"• {_chat_title_html(c)} ({_join_label(c['join_state'])})"
                      for c in chats] or [t("admin.chats_none")]
        nav = await db.list_nav(uid)
        share = await db.share_bonus_of(uid)
        text = t(
            "admin.user_card", name=escape_html(row['username'] or t("admin.no_handle")),
            uid=uid, plan=_plan_label(row),
            admin_note=t("admin.role_admin") if row["is_admin"] else "",
            share_shares=share["shares"],
            share_messages=_fmt_int(share["messages"]),
            created=_fmt_ts(row['created_at']), logins=stats.get('logins', 0),
            summary_total=stats.get('summaries_total', 0),
            summary_today=stats.get('summaries_today', 0),
            tokens=_fmt_int(tok['total_tokens']),
            prompt=_fmt_int(tok['prompt_tokens']),
            completion=_fmt_int(tok['completion_tokens']),
            errors=tok['errors'], first_seen=_fmt_ts(stats.get('first_seen')),
            last_seen=_fmt_ts(stats.get('last_seen')),
            events=stats.get('events_total', 0),
            last_kind=escape_html(stats.get('last_kind') or t("admin.none")),
            chats="\n".join(chat_lines),
            nav=_nav_text(nav))
        if row["plan"] == "blocked":
            plan_buttons = [InlineKeyboardButton(
                text=t("admin.unblock"),
                callback_data=f"adm:setplan:{uid}:quota")]
        else:
            plan_buttons = [InlineKeyboardButton(
                text=t("admin.block"),
                callback_data=f"adm:setplan:{uid}:blocked")]
        rows = [
            plan_buttons,
            [InlineKeyboardButton(text=t("admin.message_button"),
                                  callback_data=f"adm:msg:{uid}")],
            [InlineKeyboardButton(text=t("admin.grant_button"),
                                  callback_data=f"adm:grantmenu:{uid}")],
            [InlineKeyboardButton(text=t("admin.payments_button"),
                                  callback_data=f"adm:pays:{uid}")],
            [InlineKeyboardButton(text=t("admin.ulog_button"),
                                  callback_data=f"adm:ulog:{uid}:0")],
        ]
        # Deleting an ADMIN is refused: the row comes back from the config at
        # the next message, so the button would only destroy history for a
        # moment. Everyone else gets it behind a confirmation.
        if not int(row["is_admin"] or 0):
            rows.append([InlineKeyboardButton(
                text=t("admin.delete"), callback_data=f"adm:userdel:{uid}")])
        rows.append([InlineKeyboardButton(text=t("common.list_back"),
                                          callback_data="adm:users:0")])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        return text, kb

    @router.callback_query(F.data.startswith("adm:user:"))
    async def cb_adm_user(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        uid = int(cb.data.split(":")[2])
        view = await _admin_user_view(uid)
        if view is None:
            await _ack(cb, t("common.user_not_found"))
            return
        text, kb = view
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data.startswith("adm:userdel:"))
    async def cb_adm_userdel(cb: CallbackQuery):
        """Delete a user after an explicit second tap.

        «Заблокировать» keeps the record and only closes the door; deleting is
        for a fresh first-run test (and for cleaning up), so the confirm screen
        names exactly what disappears. Irreversible, hence two steps.
        """
        if not await _admin_only(cb):
            return
        parts = cb.data.split(":")
        uid = int(parts[2])
        row = await db.get_user(uid)
        if row is None:
            await _ack(cb, t("common.user_not_found"))
            return
        name = escape_html(row["username"] or str(uid))
        if int(row["is_admin"] or 0):
            await _ack(cb, t("admin.delete_admin_refused"))
            return
        if len(parts) == 3:
            text = t("admin.delete_confirm", name=name, uid=uid)
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text=t("admin.delete_yes"),
                    callback_data=f"adm:userdel:{uid}:yes")],
                [InlineKeyboardButton(
                    text=t("common.cancel"),
                    callback_data=f"adm:user:{uid}")],
            ])
            await _show_screen(cb, text, kb)
            return
        result = await db.delete_user(uid)
        for path in result.get("files") or []:
            try:
                os.remove(path)
            except OSError:
                pass
        if scheduler is not None:
            # The deleted rows may have been live CronTriggers: without this
            # reload a schedule would keep firing for a user who no longer
            # exists (docs/AlgDescription.md, the scheduler section).
            await scheduler.reload()
        ev(f"admin deleteuser user_id={uid} by={cb.from_user.id} "
           f"chats={result.get('chats', 0)} schedules={result.get('schedules', 0)}")
        await _rec(db, cb.from_user.id, "admin_action", f"delete_user {uid}")
        text = t("admin.deleted", name=name, uid=uid)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=t("common.list_back"), callback_data="adm:users:0")]])
        await _show_screen(cb, text, kb, toast=text)

    @router.message(StateFilter(UI.waiting_user_search))
    async def on_admin_user_search(message: Message, state: FSMContext):
        """One typed query -> the user's card, or the matching few."""
        user = message.from_user
        if not cfg.is_admin(user.id):
            await state.clear()
            return
        query = (message.text or "").strip()
        if not query:
            await message.answer(t("admin.search_prompt"))
            return
        found = await db.search_users(query, limit=10)
        if not found:
            # The state stays: a typo is one more message, not a walk back.
            await message.answer(t("admin.search_none",
                                   query=escape_html(query)))
            return
        await state.clear()
        if len(found) == 1:
            view = await _admin_user_view(int(found[0]["tg_user_id"]))
            if view is not None:
                text, kb = view
                await message.answer(text, reply_markup=kb)
                return
        rows = []
        for row in found:
            crown = "👑 " if row["is_admin"] else ""
            name = row["username"] or str(row["tg_user_id"])
            rows.append([InlineKeyboardButton(
                text=f"{crown}{name} · {row['tg_user_id']}",
                callback_data=f"adm:user:{row['tg_user_id']}")])
        rows.append([InlineKeyboardButton(text=t("common.list_back"),
                                          callback_data="adm:users:0")])
        await message.answer(
            t("admin.search_title", query=escape_html(query),
              count=len(found)),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:msg:"))
    async def cb_adm_msg(cb: CallbackQuery, state: FSMContext):
        """The panel's «✉️ Отправить сообщение»: a text typed by the owner.

        Why it exists: a guest can only be answered through the bot's own DM,
        and until now the owner had no way to start that talk — a failed join
        left the guest with an answer he could not fix. The target id rides in
        the FSM data while the text is typed.
        """
        if not await _admin_only(cb):
            return
        uid = int(cb.data.split(":")[2])
        row = await db.get_user(uid)
        if row is None:
            await _ack(cb, t("common.user_not_found"))
            return
        await _ack(cb)
        await state.set_state(UI.waiting_admin_message)
        await state.update_data(admin_msg_uid=uid)
        name = escape_html(row["username"] or str(uid))
        await cb.message.answer(t("admin.message_prompt", name=name, uid=uid))

    @router.message(StateFilter(UI.waiting_admin_message))
    async def on_admin_message(message: Message, state: FSMContext, bot):
        """The typed text: one DM from the bot, mirrored into «Переписка»."""
        user = message.from_user
        if not cfg.is_admin(user.id):
            await state.clear()
            return
        data = await state.get_data()
        uid = int(data.get("admin_msg_uid") or 0)
        if not uid:
            await state.clear()
            await message.answer(t("common.cancelled"),
                                 reply_markup=_menu_keyboard())
            return
        text = (message.text or "").strip()
        if not text:
            # A photo or a sticker carries no text to resend: keep the state,
            # so the owner can simply type the words instead.
            await message.answer(t("admin.message_text_only"))
            return
        await state.clear()
        row = await db.get_user(uid)
        name = escape_html((row["username"] if row is not None else "") or str(uid))
        sent = await guest_talk.to_guest(ops_channel, cfg, db, bot, uid, text)
        ev(f"admin message user_id={uid} by={user.id} ok={1 if sent else 0}")
        await _rec(db, user.id, "admin_action",
                   f"message {uid} ok={1 if sent else 0}")
        await message.answer(
            t("admin.message_sent" if sent else "admin.message_failed",
              name=name, uid=uid),
            reply_markup=_menu_keyboard())

    @router.callback_query(F.data.startswith("adm:setplan:"))
    async def cb_adm_setplan(cb: CallbackQuery, bot):
        if not await _admin_only(cb):
            return
        _, _, uid, plan = cb.data.split(":")
        if plan not in ("blocked", "quota", "active"):
            await _ack(cb)
            return
        uid = int(uid)
        before = await db.get_user(uid)
        await db.set_plan(uid, plan)
        ev(f"admin setplan user_id={uid} plan={plan} by={cb.from_user.id}")
        await _rec(db, cb.from_user.id, "admin_action", f"setplan {uid} -> {plan}")
        # The user cannot see the panel: tell him when the door opened or
        # closed. A switch between quota and active only changes the limits
        # screen (which he opens himself), so it stays silent.
        was_blocked = bool(before) and (before["plan"] or "") == "blocked"
        if was_blocked != (plan == "blocked"):
            await _tell_plan_change(db, bot, uid, plan)
        # The card is re-rendered in place (its button must show the new action)
        # and the outcome is repeated as a notification, so the admin sees it
        # even if the card is scrolled out of view.
        view = await _admin_user_view(uid)
        if view is None:
            await _ack(cb, t("admin.setplan", uid=uid, plan=plan))
            return
        text, kb = view
        await _show_screen(cb, text, kb,
                           toast=t("admin.setplan", uid=uid, plan=plan))

    # ── message quota: grant, and adding a user by @username ───────────────
    def _grant_menu_kb(uid: int) -> InlineKeyboardMarkup:
        rows = []
        for amount in GRANT_CHOICES:
            mark = "⭐ " if amount == cfg.grant_messages else ""
            rows.append([InlineKeyboardButton(
                text=t("admin.grant_amount", mark=mark, amount=amount),
                callback_data=f"adm:grant:{uid}:{amount}")])
        # The usual sizes are buttons; a typed amount covers the rest (400,
        # 750, ...) without editing code for every number.
        rows.append([InlineKeyboardButton(
            text=t("admin.grant_custom_button"),
            callback_data=f"adm:grantcustom:{uid}")])
        rows.append([
            InlineKeyboardButton(text=t("admin.card_button"), callback_data=f"adm:user:{uid}"),
            InlineKeyboardButton(text=t("common.list_back"), callback_data="adm:users:0"),
        ])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _send_grant_menu(target, row) -> None:
        await _screen_to(
            target,
            t("admin.grant_menu", name=escape_html(row['username'] or t("admin.no_handle")),
              uid=row['tg_user_id'], plan=_plan_label(row)),
            _grant_menu_kb(int(row["tg_user_id"])))

    async def _credit_user(bot, uid: int, amount: int, by: int):
        """Grants `amount` to `uid`, tells the guest, returns `(row, notified)`.

        One place for both the fixed buttons and the typed amount: the journal,
        the guest's notice and the admin's confirmation must not drift apart.
        """
        await db.grant_messages(uid, amount)
        row = await db.get_user(uid)
        ev(f"admin grant user_id={uid} messages={amount} by={by}")
        await _rec(db, uid, "topup_granted",
                   f"+{amount} messages by={by} "
                   f"budget={row['msg_limit']} used={row['msg_used']}")
        # The guest learns about the credit from the bot, not from a screen he
        # has to find himself. Best-effort: the admin's confirmation below is
        # shown either way (see `_tell_credited`).
        notified = await _tell_credited(db, bot, uid, amount, row)
        return row, notified

    def _grant_confirmation(amount: int, row, notified: bool) -> str:
        left = max(0, int(row["msg_limit"] or 0) - int(row["msg_used"] or 0))
        return t("admin.grant_confirmed", amount=amount, left=left,
                 notice=t("admin.grant_notice_yes" if notified
                          else "admin.grant_notice_no"))

    @router.callback_query(F.data == "adm:adduser")
    async def cb_adm_adduser(cb: CallbackQuery, state: FSMContext):
        await _ack(cb)
        if not await _admin_only(cb):
            return
        await state.set_state(UI.waiting_user_username)
        await cb.message.answer(t("admin.adduser_prompt"))

    @router.message(StateFilter(UI.waiting_user_username))
    async def on_admin_adduser(message: Message, state: FSMContext):
        user = message.from_user
        if not cfg.is_admin(user.id):
            await state.clear()
            return
        text = (message.text or "").strip()
        if text in CANCEL_WORDS or not text:
            await state.clear()
            await message.answer(t("common.cancelled"), reply_markup=_menu_keyboard())
            return
        name = refs.normalize_chat_ref(text)
        if not name:
            await message.answer(t("admin.adduser_bad"))
            return
        reader = readers.get("admin") if readers else None
        if reader is None:
            await state.clear()
            await message.answer(t("admin.reader_unavailable"))
            return
        try:
            entity = await engine.resolve_user(reader, name)
        except engine.ChatResolveError as exc:
            ev(f"admin adduser failed name={name} by={user.id}")
            await message.answer(t("admin.adduser_failed", name=escape_html(name),
                                   exc=escape_html(_resolve_error(exc))))
            return
        await state.clear()
        uid = int(entity.id)
        username = (getattr(entity, "username", None) or name).lstrip("@")
        created = await db.upsert_user(uid, username,
                                       signup_messages=cfg.signup_messages,
                                       display_name=guest_talk.full_name(entity))
        row = await db.get_user(uid)
        ev(f"admin adduser user_id={uid} username={username} by={user.id}")
        if created:
            # The row did not exist before: same registration event as /start.
            await _rec(db, uid, "register",
                       f"plan={row['plan']} budget={row['msg_limit']} "
                       f"by={user.id}")
        await _rec(db, user.id, "admin_action", f"adduser {uid} @{username}")
        await message.answer(t("admin.adduser_done", username=username, uid=uid))
        await _send_grant_menu(message, row)

    # ── admin: connect a chat for the shared guest reader ─────────────────
    @router.callback_query(F.data == "adm:guestchat")
    async def cb_adm_guestchat(cb: CallbackQuery, state: FSMContext):
        """Brings the shared guest account into a chat, once, for everyone.

        Guests read with the guest reader account, so a private chat (no
        public @username) stays out of their reach until that one account is
        inside it: the picker gives a numeric id, and an account that is not a
        member has no access key for it. Doing this here replaces the same
        failed attempt in every guest's own list.
        """
        await _ack(cb)
        if not await _admin_only(cb):
            return
        await state.set_state(UI.waiting_guest_chat_ref)
        await cb.message.answer(t("admin.guestchat_prompt") + "\n\n"
                                + t("add.howto_invite"))

    @router.message(StateFilter(UI.waiting_guest_chat_ref))
    async def on_guest_chat_ref(message: Message, state: FSMContext):
        user = message.from_user
        if not cfg.is_admin(user.id):
            await state.clear()
            return
        text = (message.text or "").strip()
        if text in CANCEL_WORDS or not text:
            await state.clear()
            await message.answer(t("common.cancelled"),
                                 reply_markup=_menu_keyboard())
            return
        await state.clear()
        # The form closes: the answer below already says what to do next.
        # The panel's «чат для гостей» connects the chat for the account that
        # reads for guests NOW (`BOT_GUEST_READER_SLOT`), not for a hardcoded
        # slot-1 key: after the reader moves, the old account would be filled
        # with chats no guest is served by.
        _, awaiting_ref = await _add_chat(
            ops_channel, alert_service, message, db, cfg, user, readers, text,
            getattr(cfg, "guest_reader_key", "") or "guest", reader_only=True,
            publish_cache=publish_cache, engine_state=engine_state)
        if awaiting_ref:
            await state.set_state(UI.waiting_guest_chat_ref)

    @router.callback_query(F.data.startswith("adm:grantmenu:"))
    async def cb_adm_grantmenu(cb: CallbackQuery, state: FSMContext):
        if not await _admin_only(cb):
            return
        # Leaving the typed-amount step (its «Отмена» leads here): a stale state
        # would eat the next plain message as an amount for the old user.
        await state.clear()
        uid = int(cb.data.split(":")[2])
        row = await db.get_user(uid)
        if row is None:
            await _ack(cb, t("common.user_not_found"))
            return
        await _send_grant_menu(cb, row)

    @router.callback_query(F.data.startswith("adm:grant:"))
    async def cb_adm_grant(cb: CallbackQuery, bot):
        if not await _admin_only(cb):
            return
        parts = cb.data.split(":")
        uid = int(parts[2])
        amount = (int(parts[3]) if len(parts) > 3 and parts[3].isdigit()
                  else cfg.grant_messages)
        row = await db.get_user(uid)
        if row is None:
            await _ack(cb, t("common.user_not_found"))
            return
        row, notified = await _credit_user(bot, uid, amount, cb.from_user.id)
        # The confirmation is a NEW message, not an edit of the menu: the grant
        # menu used to turn into a terse screen silently, and the owner reported
        # «no result, the menu just vanished» (02.12.2026). A toast answers the
        # press where he looks; the message stays as the record.
        await cb.message.answer(
            _grant_confirmation(amount, row, notified),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("admin.card_button"),
                                     callback_data=f"adm:user:{uid}")]]))
        await _ack(cb, t("admin.grant_toast", amount=amount))

    @router.callback_query(F.data.startswith("adm:grantcustom:"))
    async def cb_adm_grantcustom(cb: CallbackQuery, state: FSMContext):
        """«✏️ Своя сумма»: the target id rides in the FSM data."""
        if not await _admin_only(cb):
            return
        uid = int(cb.data.split(":")[2])
        row = await db.get_user(uid)
        if row is None:
            await _ack(cb, t("common.user_not_found"))
            return
        await state.set_state(UI.waiting_grant_amount)
        await state.update_data(grant_uid=uid)
        await _show_screen(
            cb,
            t("admin.grant_custom_prompt",
              name=escape_html(row["username"] or str(uid)), uid=uid,
              max=GRANT_CUSTOM_MAX),
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("common.cancel_button"),
                                     callback_data=f"adm:grantmenu:{uid}")]]))

    @router.message(StateFilter(UI.waiting_grant_amount))
    async def on_grant_amount(message: Message, state: FSMContext, bot):
        """The typed amount: a whole number within the typo guard."""
        user = message.from_user
        if not cfg.is_admin(user.id):
            await state.clear()
            return
        data = await state.get_data()
        uid = int(data.get("grant_uid") or 0)
        row = await db.get_user(uid) if uid else None
        if row is None:
            await state.clear()
            await message.answer(t("common.cancelled"),
                                 reply_markup=_menu_keyboard())
            return
        text = (message.text or "").strip()
        if text.lower() in CANCEL_TEXTS:
            await state.clear()
            await message.answer(t("common.cancelled"),
                                 reply_markup=_menu_keyboard())
            return
        amount = parse_grant_amount(text)
        if amount is None:
            # Keep the state: the number can simply be retyped.
            await message.answer(t("admin.grant_custom_bad",
                                   max=GRANT_CUSTOM_MAX))
            return
        await state.clear()
        row, notified = await _credit_user(bot, uid, amount, user.id)
        await message.answer(
            _grant_confirmation(amount, row, notified),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("admin.card_button"),
                                     callback_data=f"adm:user:{uid}")]]))

    # ── payments: list & refund (Telegram Stars) ──────────────────────────
    async def _admin_payments_view(uid: int):
        """(text, keyboard) of one user's purchases.

        The purchases are listed as TEXT and only the refund is a button — an
        informational button (the old `adm:noop` row) looks pressable but is
        dead, and the destructive action must not sit next to a dead one.
        """
        rows = await db.list_payments(uid, 20, 0)
        lines, buttons = [], []
        for n, payment in enumerate(rows, 1):
            status = (t("pay.status_refunded") if payment["status"] == "refunded"
                      else t("pay.status_paid"))
            lines.append(t("admin.pay_row", n=n,
                           ts=_fmt_ts(payment['created_at']),
                           stars=payment['stars'], messages=payment['messages'],
                           status=status))
            if payment["status"] == "paid":
                buttons.append([InlineKeyboardButton(
                    text=t("admin.pay_refund_row", n=n,
                           stars=payment['stars']),
                    callback_data=f"adm:payref:{payment['id']}")])
        if not rows:
            lines.append(t("admin.pay_empty"))
        totals = await db.sum_stars(uid)
        text = t("admin.pay_title", uid=uid, paid=totals['paid'],
                 refunded=totals['refunded'], list="\n".join(lines))
        buttons.append([InlineKeyboardButton(
            text=t("admin.back_to_card"), callback_data=f"adm:user:{uid}")])
        return text, InlineKeyboardMarkup(inline_keyboard=buttons)

    @router.callback_query(F.data.startswith("adm:pays:"))
    async def cb_adm_pays(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        uid = int(cb.data.split(":")[2])
        text, kb = await _admin_payments_view(uid)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data.startswith("adm:payref:"))
    async def cb_adm_payref(cb: CallbackQuery, bot):
        if not await _admin_only(cb):
            return
        pid = int(cb.data.split(":")[2])
        payment = await db.get_payment(pid)
        if payment is None or payment["status"] != "paid":
            await _ack(cb, t("admin.pay_missing"))
            return
        uid = int(payment["tg_user_id"])
        try:
            await bot.refund_star_payment(
                user_id=uid,
                telegram_payment_charge_id=payment["telegram_payment_charge_id"])
        except Exception as exc:
            ev(f"refund failed payment_id={pid} user_id={uid}: "
               f"{type(exc).__name__}")
            await _ack(cb, t("admin.refund_failed"))
            return
        await db.mark_payment_refunded(pid)
        await db.revoke_messages(uid, int(payment["messages"]))
        row = await db.get_user(uid)
        ev(f"admin refund payment_id={pid} user_id={uid} "
           f"stars={payment['stars']} by={cb.from_user.id}")
        await _rec(db, uid, "topup_refunded",
                   f"-{payment['messages']} messages, {payment['stars']} stars, "
                   f"payment={pid} by={cb.from_user.id} "
                   f"budget={row['msg_limit'] if row else '?'} "
                   f"used={row['msg_used'] if row else '?'}")
        # The buyer hears about the refund in HIS language, and the outcome is
        # journaled — the admin's press must not speak for him (see
        # `_language_of`). Best-effort, like the grant notice: a buyer who
        # blocked the bot must not break the admin's screen.
        left = max(0, int(row["msg_limit"] or 0) - int(row["msg_used"] or 0)
                   ) if row else 0
        lang = await _language_of(db, uid)
        try:
            await bot.send_message(
                uid, i18n.text(lang, "admin.refund_notice",
                               stars=payment['stars'], left=left))
        except Exception as exc:
            ev(f"refund notice failed user_id={uid}: {type(exc).__name__}")
            await _rec(db, uid, "refund_notice_failed",
                       f"stars={payment['stars']} {type(exc).__name__}")
        else:
            await _rec(db, uid, "refund_notice",
                       f"stars={payment['stars']} left={left}")
        # Re-render in place: the refunded row must stop offering «Вернуть».
        text, kb = await _admin_payments_view(uid)
        await _show_screen(cb, text, kb,
                           toast=t("admin.refund_done", stars=payment['stars'],
                                   pid=pid))

    # ── journal ───────────────────────────────────────────────────────────
    def _journal_text(rows, total, offset, title):
        lines = [t("journal.header", title=title, total=total), ""]
        for event in rows:
            detail = (event["detail"] or "").strip()
            if len(detail) > 70:
                detail = detail[:67] + "…"
            lines.append(f"{_fmt_ts(event['ts'])} · {event['tg_user_id'] or '—'} · "
                         f"{event['kind']}"
                         + (f" · {escape_html(detail)}" if detail else ""))
        if not rows:
            lines.append(t("journal.empty"))
        return "\n".join(lines)

    def _journal_kb(prefix: str, offset: int, total: int, back: str) -> InlineKeyboardMarkup:
        nav = []
        if offset > 0:
            nav.append(InlineKeyboardButton(
                text=t("admin.page_prev"),
                callback_data=f"{prefix}:{max(0, offset - ADMIN_PAGE_EVENTS)}"))
        if offset + ADMIN_PAGE_EVENTS < total:
            nav.append(InlineKeyboardButton(
                text=t("admin.page_next"),
                callback_data=f"{prefix}:{offset + ADMIN_PAGE_EVENTS}"))
        rows = ([nav] if nav else []) + [
            [InlineKeyboardButton(text=t("common.back"), callback_data=back)]]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @router.callback_query(F.data.startswith("adm:log:"))
    async def cb_adm_log(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        offset = int(cb.data.split(":")[2] or 0)
        total = await db.count_events()
        rows = await db.list_events(ADMIN_PAGE_EVENTS, offset)
        await _show_screen(
            cb, _journal_text(rows, total, offset, t("journal.events")),
            _journal_kb("adm:log", offset, total, "adm:main"))

    @router.callback_query(F.data.startswith("adm:ulog:"))
    async def cb_adm_ulog(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        _, _, uid, offset = cb.data.split(":")
        uid, offset = int(uid), int(offset or 0)
        total = await db.count_events(tg_user_id=uid)
        rows = await db.list_events(ADMIN_PAGE_EVENTS, offset, tg_user_id=uid)
        await _show_screen(
            cb,
            _journal_text(rows, total, offset, t("journal.user", uid=uid)),
            _journal_kb(f"adm:ulog:{uid}", offset, total, f"adm:user:{uid}"))

    # ── publications (delivery health; service/publish.py) ────────────────
    def _pubs_chat_label(row) -> str:
        title = row["title"] or (("@" + row["username"]) if row["username"]
                                 else str(row["chat_id"]))
        return escape_html(title)

    def _pubs_result(row) -> str:
        ts = _fmt_ts(row["last_ts"])
        if row["last_ts"] is None:
            return t("admin.pubs_result_none")
        if not row["last_ok"]:
            return t("admin.pubs_result_failed", ts=ts,
                     cls=escape_html(row["last_error"] or "-"))
        if row["last_removed"]:
            return t("admin.pubs_result_removed", ts=_fmt_ts(row["last_removed"]))
        return t("admin.pubs_result_ok",
                 route=escape_html(row["last_route"] or "-"), ts=ts)

    def _pubs_state(row) -> str:
        return t(f"admin.pubs_state_{row['state']}"
                 if row["state"] in ("ok", "blocked", "removing")
                 else "admin.pubs_state_ok")

    SCHED_ROWS = 25

    async def _admin_schedule_view(back: str = "adm:main"):
        """(text, keyboard) of «🗓 Расписание публикаций».

        The campaign's own timetable — the question «📣 Публикации» cannot
        answer, because that screen is built for the REQUESTER's account and
        the campaign works from another one (`cfg.outreach_owner_id`). Per
        chat: the plan's interval, the next slot, the post/skip counters and
        the reason the last round did not post. The reason is stored by the
        campaign (`last_skip_note`), so it needs no log reading.
        """
        owner_id = int(cfg.outreach_owner_id or 0)
        joined = await db.list_outreach_targets(
            states=("joined",), owner_id=owner_id or None)
        blocked = (await db.blocked_outreach_refs(owner_id)
                   if owner_id else set())
        joined.sort(key=lambda row: (row["next_run_at"] is None,
                                     row["next_run_at"] or ""))
        buttons = [[InlineKeyboardButton(text=t("admin.sched_refresh"),
                                         callback_data="adm:sched")],
                   [InlineKeyboardButton(text=t("admin.back"),
                                         callback_data=back)]]
        if not joined:
            return (t("admin.sched_empty"),
                    InlineKeyboardMarkup(inline_keyboard=buttons))
        campaign = ", ".join(sorted({str(row["campaign"]) for row in joined}))
        hours = [float(row["interval_hours"] or 0) for row in joined
                 if row["interval_hours"]]
        # One number per chat: the digest window and the posting bar are the
        # same value now, so the screen no longer shows a derived «half».
        windows = {outreach.window_size(outreach_state, row)
                   for row in joined}
        floor_text = ("—" if not windows else
                      str(min(windows)) if len(windows) == 1
                      else f"{min(windows)}–{max(windows)}")
        lines = [t("admin.sched_title"),
                 t("admin.sched_head", campaign=escape_html(campaign),
                   count=len(joined), tick=int(cfg.outreach_tick_sec)),
                 t("admin.sched_rule",
                   lo=f"{min(hours):.0f}" if hours else "—",
                   hi=f"{max(hours):.0f}" if hours else "—",
                   floor=floor_text)]
        last = None
        for row in joined:
            if row["last_post_at"] and (last is None
                                        or row["last_post_at"] > last["last_post_at"]):
                last = row
        if last is not None:
            lines.append(t("admin.sched_last", chat=escape_html(last["ref"]),
                           when=_fmt_ts(last["last_post_at"])))
        lines.append("")
        live = [row for row in joined
                if str(row["ref"]).lower() not in blocked]
        for row in live[:SCHED_ROWS]:
            note = (row["last_skip_note"] or "").strip()
            lines.append(t(
                "admin.sched_row_skip" if note else "admin.sched_row",
                chat=escape_html(row["ref"]),
                when=_fmt_ts(row["next_run_at"]) if row["next_run_at"] else "—",
                hours=f"{float(row['interval_hours'] or 0):.1f}",
                ok=int(row["posts_ok"] or 0),
                skip=int(row["posts_skipped"] or 0),
                note=escape_html(note)))
        if len(live) > SCHED_ROWS:
            lines.append(t("admin.sched_more", more=len(live) - SCHED_ROWS))
        blocked_joined = [row for row in joined
                          if str(row["ref"]).lower() in blocked]
        if blocked_joined:
            lines += ["", t("admin.sched_blocked_title",
                            count=len(blocked_joined))]
            for row in blocked_joined:
                state_row = (await db.get_publish_state(
                    owner_id, int(row["chat_id"]))
                    if row["chat_id"] is not None else None)
                state = str(state_row["state"]) if state_row else ""
                lines.append(t(
                    "admin.sched_blocked_row",
                    chat=escape_html(row["ref"]),
                    reason=t("admin.sched_reason_removed"
                             if state == "removing"
                             else "admin.sched_reason_blocked")))
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)

    @router.callback_query(F.data.startswith("adm:sched"))
    async def cb_adm_sched(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        back = "adm:outreach" if (cb.data or "").endswith(":os") else "adm:main"
        text, kb = await _admin_schedule_view(back)
        await _show_screen(cb, text, kb)

    async def _admin_pubs_view(uid: int, back: str = "adm:main"):
        """(text, keyboard) of «📣 Публикации» for the requester.

        Numbers are global (the panel is monitoring); the chat list is the
        requester's own — his chats do not mix with another admin's. A chat
        whose state blocks publication gets a reset button: without it the
        flag could only be cleared by hand in the database.
        """
        today = quota.day_key()
        reader_key = engine.reader_key(cfg, uid)
        stats = await db.publication_stats(today)
        chats = await db.publish_overview(uid, reader_key)
        account = await db.get_account_state(reader_key)
        classes = ", ".join(f"{escape_html(name or '-')} {count}"
                            for name, count in stats["classes"][:4])
        account_text = t("admin.pubs_account_ok")
        until = None
        if account is not None and account["until"]:
            try:
                until = datetime.fromisoformat(account["until"])
            except ValueError:
                until = None
        if until is not None and until > _now_utc():
            account_text = t("admin.pubs_account_paused",
                             until=_fmt_ts(account["until"]),
                             reason=escape_html(account["reason"] or "-"))
        lines = [t("admin.pubs_title", day=today,
                   attempts=stats["attempts"], sent=stats["sent"],
                   failed=stats["failed"],
                   classes=t("admin.pubs_classes", classes=classes)
                   if classes else "",
                   removed=stats["removed"], account=account_text)]
        if chats:
            lines += ["", t("admin.pubs_mine")]
            for row in chats:
                lines.append(t("admin.pubs_row", chat=_pubs_chat_label(row),
                               state=_pubs_state(row),
                               streak=row["fail_streak"],
                               result=_pubs_result(row)))
        else:
            lines += ["", t("admin.pubs_empty")]
        rows = []
        for row in chats:
            if row["state"] in ("blocked", "removing"):
                rows.append([InlineKeyboardButton(
                    text=t("admin.pubs_reset", chat=_pubs_chat_label(row)),
                    callback_data=f"adm:pubreset:{uid}:{row['chat_id']}")])
        rows.append([InlineKeyboardButton(text=t("admin.back"),
                                          callback_data=back)])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    @router.callback_query(F.data == "adm:pubs")
    async def cb_adm_pubs(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        text, kb = await _admin_pubs_view(cb.from_user.id)
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data == "adm:pubs:os")
    async def cb_adm_pubs_from_outreach(cb: CallbackQuery):
        """The same report, opened from «Настройки рассылок»: «назад» ведёт туда."""
        if not await _admin_only(cb):
            return
        text, kb = await _admin_pubs_view(cb.from_user.id, back="adm:outreach")
        await _show_screen(cb, text, kb)

    @router.callback_query(F.data.startswith("adm:pubreset:"))
    async def cb_adm_pubreset(cb: CallbackQuery):
        """Clears one chat's publication flag («я поправил чат/аккаунт»)."""
        if not await _admin_only(cb):
            return
        _, _, owner, chat = cb.data.split(":")
        owner, chat = int(owner), int(chat)
        await db.reset_publish_state(owner, chat)
        # The cached readiness verdict («forbidden», hours long) must go with
        # it, or the next run would be skipped on a stale answer.
        publish.reset_cache(publish_cache)
        ev(f"admin publish reset owner={owner} chat_id={chat} by={cb.from_user.id}")
        await _rec(db, cb.from_user.id, "admin_action",
                   f"publish reset {owner}/{chat}")
        text, kb = await _admin_pubs_view(cb.from_user.id)
        await _show_screen(cb, text, kb,
                           toast=t("admin.pubs_reset_done", chat=chat))

    # ── CSV export ────────────────────────────────────────────────────────
    @router.callback_query(F.data == "adm:alerttest")
    async def cb_adm_alerttest(cb: CallbackQuery):
        """Sends one test alert: the way to verify the channel and the rights."""
        if not await _admin_only(cb):
            return
        ok = await alert_service.send_test(cb.from_user.id)
        await _ack(cb, t("admin.alert_test_done" if ok
                         else "admin.alert_test_failed"))

    @router.callback_query(F.data == "adm:csv:users")
    async def cb_adm_csv_users(cb: CallbackQuery, bot):
        await _ack(cb)
        if not await _admin_only(cb):
            return
        today = quota.day_key()
        users = await db.list_users_with_stats(today, 10000, 0)
        payload = _csv_payload(
            ["tg_user_id", "username", "plan", "msg_limit", "msg_used",
             "stars_paid", "is_admin", "created_at", "logins",
             "summaries_total", "summaries_today", "runs_total", "tokens_total",
             "tokens_today", "last_seen"],
            [[u["tg_user_id"], u["username"], u["plan"], u["msg_limit"],
              u["msg_used"], u["stars_paid"], u["is_admin"],
              u["created_at"], u["logins"], u["summaries_total"],
              u["summaries_today"], u["runs_total"], u["tokens_total"],
              u["tokens_today"], u["last_seen"]] for u in users])
        await _send_csv(bot, cb.from_user.id, "users.csv", payload,
                        t("admin.csv_users", day=today))

    @router.callback_query(F.data == "adm:csv:events")
    async def cb_adm_csv_events(cb: CallbackQuery, bot):
        await _ack(cb)
        if not await _admin_only(cb):
            return
        events = await db.list_events(10000, 0)
        payload = _csv_payload(
            ["id", "ts", "tg_user_id", "kind", "detail"],
            [[e["id"], e["ts"], e["tg_user_id"], e["kind"], e["detail"]]
             for e in events])
        await _send_csv(bot, cb.from_user.id, "events.csv", payload,
                        t("admin.csv_events", count=len(events)))

    # ── invites ───────────────────────────────────────────────────────────
    @router.callback_query(F.data == "adm:inv")
    async def cb_adm_inv(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        invites = await db.list_invites()
        rows = [[InlineKeyboardButton(text=t("admin.inv_new"), callback_data="adm:invnew")]]
        for inv in invites[:25]:
            used = f"{inv['uses']}/{inv['max_uses']}"
            exp = (t("admin.inv_expires", ts=_fmt_ts(inv['expires_at']))
                   if inv["expires_at"] else "")
            rows.append([
                InlineKeyboardButton(text=t("admin.inv_row", code=inv['code'],
                                            used=used, exp=exp),
                                     callback_data="adm:noop"),
                InlineKeyboardButton(text=t("admin.inv_delete"),
                                     callback_data=f"adm:invdel:{inv['code']}"),
            ])
        rows.append([InlineKeyboardButton(text=t("admin.back"), callback_data="adm:main")])
        await _show_screen(cb, t("admin.inv_title", count=len(invites)),
                           InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data == "adm:invnew")
    async def cb_adm_invnew(cb: CallbackQuery, bot):
        if not await _admin_only(cb):
            return
        code = secrets.token_urlsafe(8)
        await db.create_invite(code, cb.from_user.id, max_uses=1,
                               expires_at=_iso(_now_utc() + timedelta(days=7)))
        ev(f"invite created user_id={cb.from_user.id} max_uses=1 days=7")
        await _rec(db, cb.from_user.id, "invite_created", "max_uses=1 days=7")
        try:
            me = await bot.me()
            link = f"https://t.me/{me.username}?start={code}"
        except Exception:
            link = f"/start {code}"
        await _ack(cb)
        await cb.message.answer(t("admin.inv_created", link=link))

    @router.callback_query(F.data.startswith("adm:invdel:"))
    async def cb_adm_invdel(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        code = cb.data.split(":", 2)[2]
        removed = await db.delete_invite(code)
        ev(f"admin invite_revoked by={cb.from_user.id} found={removed}")
        await _rec(db, cb.from_user.id, "admin_action", f"invite_revoked found={removed}")
        await _ack(cb, t("admin.inv_revoked") if removed
                   else t("admin.inv_missing"))

    @router.callback_query(F.data == "adm:noop")
    async def cb_adm_noop(cb: CallbackQuery):
        await _ack(cb)

    # ── model / reasoning ─────────────────────────────────────────────────
    @router.callback_query(F.data == "adm:model")
    async def cb_adm_model(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        await _show_screen(cb, await _model_panel_text(), _model_panel_kb())

    @router.callback_query(F.data.startswith("adm:modelpick:"))
    async def cb_adm_modelpick(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        role = cb.data.split(":")[2]
        if role not in ("admin", "guest"):
            await _ack(cb)
            return
        rows = []
        current_model = (_slot_values(role)[1] or '').strip()
        for number, (provider, model, label) in enumerate(main.MODEL_CHOICES, 1):
            mark = " ✅" if model == current_model else ""
            rows.append([InlineKeyboardButton(
                text=f"{number}. {label} ({provider}){mark}",
                callback_data=f"adm:setmodel:{role}:{number}")])
        rows.append([InlineKeyboardButton(text=t("common.back"), callback_data="adm:model")])
        await _show_screen(
            cb,
            t("models.pick", role=(t("models.role_admin") if role == "admin"
                                   else t("models.role_guest"))),
            InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:setmodel:"))
    async def cb_adm_setmodel(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        _, _, role, number_txt = cb.data.split(":")
        if role not in ("admin", "guest") or not number_txt.isdigit():
            await _ack(cb)
            return
        number = int(number_txt)
        if not 1 <= number <= len(main.MODEL_CHOICES):
            await _ack(cb, t("models.out_of_range"))
            return
        provider, model, label = main.MODEL_CHOICES[number - 1]
        async with core.config_lock:
            before = _slot_values(role)
            written = main.apply_role_model_selection(core, role, provider, model)
        if written is None:
            await _ack(cb, t("models.write_failed"))
            return
        ev(f"admin setmodel role={role} by={cb.from_user.id} "
           f"{before[0]}/{before[1] or '-'} -> {provider}/{model}")
        await _rec(db, cb.from_user.id, "admin_action",
                   f"model[{role}] {provider}/{model}")
        await _show_screen(cb, await _model_panel_text(), _model_panel_kb())

    @router.callback_query(F.data == "adm:reservepick")
    async def cb_adm_reservepick(cb: CallbackQuery):
        """The shared reserve model: where a summary goes when keys run dry."""
        if not await _admin_only(cb):
            return
        rows = []
        for number, (provider, model, label) in enumerate(main.MODEL_CHOICES, 1):
            mark = " ✅" if (provider == core.reserve_provider
                             and model == core.reserve_model) else ""
            rows.append([InlineKeyboardButton(
                text=f"{number}. {label} ({provider}){mark}",
                callback_data=f"adm:setreserve:{number}")])
        rows.append([InlineKeyboardButton(
            text=t("models.reserve_off"), callback_data="adm:reserveoff")])
        rows.append([InlineKeyboardButton(text=t("common.back"),
                                          callback_data="adm:model")])
        await _show_screen(
            cb, t("models.reserve_pick"),
            InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:setreserve:"))
    async def cb_adm_setreserve(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        number_txt = cb.data.split(":")[2]
        if not number_txt.isdigit():
            await _ack(cb)
            return
        number = int(number_txt)
        if not 1 <= number <= len(main.MODEL_CHOICES):
            await _ack(cb, t("models.out_of_range"))
            return
        provider, model, label = main.MODEL_CHOICES[number - 1]
        async with core.config_lock:
            before = (core.reserve_provider, core.reserve_model)
            written = main.apply_reserve_model_selection(core, provider, model)
        if written is None:
            await _ack(cb, t("models.write_failed"))
            return
        ev(f"admin setreserve by={cb.from_user.id} "
           f"{before[0]}/{before[1] or '-'} -> {provider}/{model}")
        await _rec(db, cb.from_user.id, "admin_action",
                   f"reserve {provider}/{model}")
        await _show_screen(cb, await _model_panel_text(), _model_panel_kb())

    @router.callback_query(F.data == "adm:reserveoff")
    async def cb_adm_reserveoff(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        async with core.config_lock:
            ok = main.clear_reserve_model_selection(core)
        if not ok:
            await _ack(cb, t("models.reserve_clear_failed"))
            return
        ev(f"admin reserve off by={cb.from_user.id}")
        await _rec(db, cb.from_user.id, "admin_action", "reserve off")
        await _show_screen(cb, await _model_panel_text(), _model_panel_kb())

    @router.callback_query(F.data == "adm:reasonpick")
    async def cb_adm_reasonpick(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        provider = core.admin_llm_provider or core.llm_provider
        rows = [[InlineKeyboardButton(
            text=f"{i}. {effort} — {main.REASONING_LABELS[effort]}"
                 + (" ✅" if effort == str(main.provider_reasoning_effort(core, provider) or '').lower() else ""),
            callback_data=f"adm:reason:{provider}:{effort}")]
            for i, effort in enumerate(main.REASONING_CHOICES, 1)]
        rows.append([InlineKeyboardButton(text=t("common.back"), callback_data="adm:model")])
        await _show_screen(
            cb,
            t("models.reason_title", provider=provider,
              model=core.admin_model or core.current_model or t("models.none")),
            InlineKeyboardMarkup(inline_keyboard=rows))

    @router.callback_query(F.data.startswith("adm:reason:"))
    async def cb_adm_reason(cb: CallbackQuery):
        if not await _admin_only(cb):
            return
        _, _, provider, effort = cb.data.split(":")
        if provider not in main.ALLOWED_LLM_PROVIDERS \
                or effort not in main.REASONING_CHOICES:
            await _ack(cb, t("models.bad_value"))
            return
        before = str(main.provider_reasoning_effort(core, provider) or '').strip().lower()
        async with core.config_lock:
            ok = main.save_reasoning_effort(core, main.MODEL_CONFIG_FILE, provider, effort)
        if not ok:
            await _ack(cb, t("models.reason_failed"))
            return
        ev(f"admin setreason by={cb.from_user.id} provider={provider} {before} -> {effort}")
        await _rec(db, cb.from_user.id, "admin_action",
                   f"reasoning {provider} {before or 'none'} -> {effort}")
        await _show_screen(
            cb,
            t("models.reason_saved", provider=provider,
              before=before or t("models.reason_none"), effort=effort,
              model=core.current_model,
              display=main.reasoning_display(core, provider)),
            _model_panel_kb())

    @router.callback_query(F.data == "adm:provider")
    async def cb_adm_provider(cb: CallbackQuery):
        """Retired screen (stage-2): each model pick carries its provider."""
        return

    # ── a chat reference sent as a plain message ──────────────────────────
    # Registered last: every flow that expects its own text (the add form, a
    # custom period, a filter name, a schedule time) has already had its say,
    # so a chat reference is only caught when no other screen is waiting for
    # input.
    @router.message(StateFilter(None), F.text)
    async def on_ref_in_text(message: Message, state: FSMContext):
        """A chat reference in any message offers to connect that chat.

        Two kinds count. A private invite link (`t.me/+...`) counts wherever it
        sits in the text — that is how such links arrive. A public reference
        (`@username`, `t.me/name`) counts only when the whole message IS that
        reference: a username inside ordinary speech must not pop up a join
        button.

        Nothing is joined before «✅ Подключить»: a forwarded or accidental link
        must never pull the reader account into a chat silently. And a message
        that clearly tries to be a link but cannot be used (a link to a single
        message, `t.me/c/…/…`) gets a short answer instead of silence — silence
        is what a person reads as «the bot ignored me».
        """
        user = message.from_user

        async def allowed() -> bool:
            """The access check every reader-spending step passes first.

            Called only when the message really asks for something: a stray
            text must not register the sender (`register_and_check` writes the
            user row), so the reference is read before the door is checked.
            """
            _row, _is_admin, ok, _ = await may_spend(alert_service, db, cfg, user)
            if not ok:
                await _reply_no_access(message)
            return ok

        text = (message.text or "").strip()
        target = _ref_in_text(text)
        if target is None:
            if refs.looks_like_chat_link(text):
                if await allowed():
                    row = await db.get_user(user.id)
                    await message.answer(
                        t("add.bad_ref"),
                        reply_markup=chat_picker_kb(
                            channels=not is_novice(row, cfg.is_admin(user.id))))
                return
            # Ordinary text outside any form. Silence reads as «the bot ignored
            # me»; a short route with two buttons is the cheapest answer. The
            # sender is NOT registered here: a stray line must not create a user
            # row, and the callbacks register him the moment he presses one.
            row = await db.get_user(user.id)
            if row is not None and str(row["plan"] or "") == "blocked":
                await message.answer(t("common.blocked"))
                return
            if user is not None:
                await _nav(db, user.id, "text.idle")
            await message.answer(
                t("text.route"),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text=t("sample.button"),
                                          callback_data="sample")],
                    [InlineKeyboardButton(text=t("menu.button"),
                                          callback_data="menu:main")],
                ]))
            return
        if not await allowed():
            return
        await state.update_data(pending_ref=target)
        await message.answer(
            t("add.invite_confirm", link=escape_html(target)),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("add.invite_yes"),
                                     callback_data="add:inv:yes"),
                InlineKeyboardButton(text=t("add.invite_no"),
                                     callback_data="add:inv:no"),
            ]]))

    @router.callback_query(F.data == "add:inv:yes")
    async def cb_invite_yes(cb: CallbackQuery, state: FSMContext):
        await _ack(cb)
        link = (await state.get_data()).get("pending_ref")
        await state.clear()
        # The buttons are one-shot: a second press must not join twice.
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        if not link:
            await cb.message.answer(t("add.invite_lost"))
            return
        row, is_admin, ok, _ = await may_spend(alert_service, db, cfg, cb.from_user)
        if not ok:
            await cb.message.answer(_no_access_text())
            return
        await _add_chat(ops_channel, alert_service, cb.message, db, cfg, cb.from_user, readers, link,
                        _user_reader(cb.from_user),
                        novice=is_novice(row, is_admin),
                        publish_cache=publish_cache, engine_state=engine_state)

    @router.callback_query(F.data == "add:inv:no")
    async def cb_invite_no(cb: CallbackQuery, state: FSMContext):
        await state.clear()
        try:
            await cb.message.edit_text(t("common.cancelled"))
        except TelegramBadRequest:
            await _ack(cb, t("common.cancelled"))
            return
        await _ack(cb)

    ui_rag.register_rag_handlers(
        router, cfg=cfg, db=db, readers=readers, core=core,
        engine_state=engine_state, ops_channel=ops_channel,
        publish_cache=publish_cache, outreach_state=outreach_state,
        alert_service=alert_service, runner_state=runner_state,
        ui_state=ui_state, embedder=rag_embedder)
    return router
