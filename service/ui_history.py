"""History and chat-list navigation handlers (Task 10 split).

The single bot router is composed by `service.ui.build_router`; this module
registers the chat list, recent summaries, sample and per-chat history
screens, including the add/delete actions reached from the list.
"""

from __future__ import annotations

import os

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup)

from service import ui_rag
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.ui_chats import (_chat_list_view, _chat_title_html,
                              _history_view, _recent_view,
                              _send_history_item, _show_sample)
from service.ui_connect import _show_summary_menu
from service.ui_flow import (_ack, _no_access_text, may_spend,
                             register_and_check, _show_screen)
from service.ui_middleware import check_access
from service.ui_profile import is_novice
from service.uiformat import _chat_title


def register_history_handlers(router, *, cfg, db, scheduler, alert_service,
                              ui_state, user_reader, open_add_chat) -> None:
    """Registers chat list, sample, recent and history handlers."""
    _user_reader = user_reader
    _open_add_chat = open_add_chat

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
            refund_percent=cfg.share_bonus_percent,
            rag=ui_rag.rag_allowed(cfg, cb.from_user.id))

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
                if chat_row is not None:
                    dialog_store = getattr(ui_state, "rag_dialog", None)
                    if dialog_store is not None:
                        dialog_store.clear_chat(cb.from_user.id,
                                                int(chat_row["chat_id"]))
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
            refund_percent=cfg.share_bonus_percent,
            rag=ui_rag.rag_allowed(cfg, cb.from_user.id))
