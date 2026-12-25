"""Link and invite handling: plain-message chat references and add buttons.

Extracted from `service.ui` (Task 8). Registered after all text-input flows so
a chat reference is caught only when no other screen expects input.
"""

from __future__ import annotations

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

from service import refs
from service.htmlsafe import escape_html
from service.i18n import t
from service.records import _nav
from service.ui_add_chat import _add_chat
from service.ui_flow import (_ack, _no_access_text, _ref_in_text,
                             _reply_no_access, may_spend)
from service.ui_keyboards import chat_picker_kb
from service.ui_profile import is_novice


def register_link_handlers(router, *, cfg, db, readers, ops_channel,
                           alert_service, publish_cache, engine_state,
                           user_reader) -> None:
    _user_reader = user_reader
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
