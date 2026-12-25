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


from service.ui_admin_panel import (register_admin_panel_handlers,  # noqa: F401
                                     register_letter_command)
from service.ui_filters_settings import register_filters_settings_handlers  # noqa: F401
from service.ui_history import register_history_handlers  # noqa: F401
from service.ui_limits import (register_limits_commands,  # noqa: F401
                               register_limits_handlers)
from service.ui_schedules import register_schedules_handlers  # noqa: F401
from service.ui_summary_run import register_summary_run_handlers  # noqa: F401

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
        # Archive questions in flight, one per Telegram user id.
        self.rag_in_flight: set = set()
        # Bounded in-memory archive dialog memory (configured in ui_rag).
        self.rag_dialog = None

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

    # Early support/admin command entry points keep priority over the
    # text-input state handlers below (their screens live in the new modules).
    register_limits_commands(router, cfg=cfg, db=db)
    register_letter_command(router, cfg=cfg, db=db,
                            alert_service=alert_service)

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


    # ── extracted handler groups (Task 10) ────────────────────────────────
    register_history_handlers(router, cfg=cfg, db=db, scheduler=scheduler,
                              alert_service=alert_service, ui_state=ui_state,
                              user_reader=_user_reader,
                              open_add_chat=_open_add_chat)
    register_filters_settings_handlers(
        router, cfg=cfg, db=db, readers=readers, engine_state=engine_state,
        alert_service=alert_service, user_reader=_user_reader,
        language_view=_language_view, states=UI,
        cancel_words=CANCEL_WORDS, delivery_labels=DELIVERY_LABELS)
    sched_custom_period = register_schedules_handlers(
        router, cfg=cfg, db=db, alert_service=alert_service,
        scheduler=scheduler, user_reader=_user_reader, states=UI,
        cancel_words=CANCEL_WORDS)
    register_summary_run_handlers(
        router, cfg=cfg, db=db, readers=readers, core=core,
        ops_channel=ops_channel, publish_cache=publish_cache,
        alert_service=alert_service, runner_state=runner_state,
        inline_cache=inline_cache, ui_state=ui_state,
        user_reader=_user_reader, sched_custom_period=sched_custom_period,
        states=UI)
    register_limits_handlers(router, cfg=cfg, db=db,
                             alert_service=alert_service)
    register_admin_panel_handlers(
        router, cfg=cfg, db=db, readers=readers, core=core,
        ops_channel=ops_channel, publish_cache=publish_cache,
        engine_state=engine_state, outreach_state=outreach_state,
        alert_service=alert_service, scheduler=scheduler, states=UI,
        cancel_words=CANCEL_WORDS, cancel_texts=CANCEL_TEXTS,
        iso=_iso, now_utc=_now_utc)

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
