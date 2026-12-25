"""Summary run, publish and share handlers (Task 10 extraction).

The single bot router is composed by `service.ui.build_router`; this module
registers the summary send/cancel/hold flow, the owner's direct publish
buttons and the «📤 Отправить саммари в чат» share accounting.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

import main
from service import engine, quota, runner
from service.digest import _iso_utc, _summary_id_of_result
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.share import _verify_forward
from service.ui_connect import _show_summary_menu
from service.ui_flow import (_ack, _last_period, register_and_check,
                             _show_screen)
from service.ui_inline import (SHARE_CHECK_COOLDOWN, SHARE_INLINE_DELAY,
                               _share_pick_kb, share_note_put)
from service.ui_keyboards import _menu_keyboard, custom_period_kb
from service.ui_middleware import _publish_payload, check_access
from service.ui_period import custom_value_shape
from service.ui_summary import (_custom_unit_prompt, _run_custom_period,
                                _run_summary)
from service.uiformat import _chat_title


def register_summary_run_handlers(router, *, cfg, db, readers, core,
                                  ops_channel, publish_cache, alert_service,
                                  runner_state, inline_cache, ui_state,
                                  user_reader, sched_custom_period,
                                  states) -> None:
    """Registers the summary/publish/share handlers on `router`."""
    UI = states
    _user_reader = user_reader
    _sched_custom_period = sched_custom_period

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
