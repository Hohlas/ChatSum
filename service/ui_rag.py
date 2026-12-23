"""RAG UI: per-chat question flow and archive management.

Handlers are registered into the single router built by
`service.ui.build_router`. The question button lives in the chat's own menu,
so the scope is always one chat and its whole indexed history; no filter screen
is needed. Full rebuild/delete stay administrator-only; the global `/ask`
command is not registered.
"""

from __future__ import annotations

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

import main
from core.embeddings import profile_from_core
from service import engine, i18n
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.rag_index import (ProgressThrottle, RagIndexBusy,
                               rag_state_needs_reindex, run_index_job)
from service.rag_query import ask_archive, render_answer_html
from service.ui_flow import _show_screen, register_and_check
from service.ui_middleware import check_access
from service.uiformat import _chat_title
from service.records import _rec


class RagUI(StatesGroup):
    waiting_question = State()


def rag_allowed(cfg, tg_user_id: int) -> bool:
    """Feature flag + admin-only gate (v1). Not a quota check."""
    if not bool(getattr(cfg, "rag_enabled", False)):
        return False
    if not bool(getattr(cfg, "rag_admin_only", True)):
        return True
    return bool(cfg.is_admin(int(tg_user_id)))


def _back_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t("common.back_menu"),
                             callback_data="menu:main")]])


def _index_kb(chat_row_id: int, has_state: bool, ready: bool):
    rows = []
    if not has_state:
        rows.append([InlineKeyboardButton(
            text=t("rag.index_start"),
            callback_data=f"rag:build:{chat_row_id}")])
    else:
        rows.append([InlineKeyboardButton(
            text=t("rag.index_reindex"),
            callback_data=f"rag:build:{chat_row_id}")])
        rows.append([InlineKeyboardButton(
            text=t("rag.index_delete"),
            callback_data=f"rag:del:{chat_row_id}")])
    rows.append([InlineKeyboardButton(
        text=t("rag.back"), callback_data=f"sumset:{chat_row_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _index_view(db, cfg, core, owner_id: int, chat_row,
                      note: str = None) -> tuple:
    chat_id = int(chat_row["chat_id"])
    state = await db.get_rag_state(owner_id, chat_id)
    profile = profile_from_core(core)
    coverage = await db.rag_coverage(owner_id, chat_id)
    lines = [
        t("rag.index_title") + " · " + escape_html(_chat_title(chat_row)),
        "",
        t("rag.index_disclosure"),
        "",
    ]
    has_state = False
    ready = False
    if state is None or not state["enabled"] or state["active_generation"] is None:
        lines.append(t("rag.index_not_indexed"))
    else:
        has_state = True
        if state["status"] == "indexing":
            lines.append(t("rag.indexing"))
        elif rag_state_needs_reindex(state, profile):
            lines.append(t("rag.index_needs_reindex"))
        else:
            ready = True
            lines.append(t("rag.index_ready",
                           messages=coverage["messages"],
                           chunks=coverage["chunks"],
                           sent_from=str(coverage["sent_from"] or "")[:10],
                           sent_to=str(coverage["sent_to"] or "")[:10]))
    if (state is not None and state["status"] == "failed"
            and state["last_error"]):
        lines.append(t("rag.index_failed",
                       error=escape_html(state["last_error"])))
    if note:
        lines.extend(["", note])
    return "\n".join(lines), _index_kb(chat_row["id"], has_state, ready)


async def _edit_chunks(message, html: str, kb=None) -> None:
    chunks = main.split_telegram_html(html, 0, limit=4000)
    first = chunks[0] if chunks else ""
    try:
        await message.edit_text(first, reply_markup=kb)
    except TelegramBadRequest:
        await message.answer(first, reply_markup=kb)
    for chunk in chunks[1:]:
        await message.answer(chunk)


def register_rag_handlers(router, *, cfg, db, readers, core, engine_state,
                          ops_channel, publish_cache, outreach_state,
                          alert_service, runner_state, ui_state,
                          embedder=None) -> None:
    def _reader_key(user_id: int) -> str:
        return engine.reader_key(cfg, user_id)

    async def _chat_row(owner_id: int, row_id):
        return await db.get_chat_for_owner_reader(
            row_id, owner_id, _reader_key(owner_id))

    @router.message(StateFilter(RagUI.waiting_question))
    async def on_rag_question(message: Message, state):
        user = message.from_user
        if not rag_allowed(cfg, user.id):
            await state.clear()
            await message.answer(t("rag.not_allowed"))
            return
        _, _, may_enter, _reason = await register_and_check(
            alert_service, db, cfg, user)
        if not may_enter:
            await state.clear()
            await message.answer(t("common.blocked"))
            return
        data = await state.get_data()
        chat_id = data.get("rag_chat_id")
        row_id = data.get("rag_row_id")
        if chat_id is None:
            await state.clear()
            await message.answer(t("rag.no_index"), reply_markup=_back_menu_kb())
            return
        question = (message.text or "").strip()
        if not question:
            await message.answer(t("rag.ask_prompt"))
            return
        if len(question) > int(cfg.rag_max_query_chars):
            await message.answer(t("rag.question_too_long",
                                   limit=cfg.rag_max_query_chars))
            return
        await state.clear()
        status = await message.answer(t("rag.searching"))
        lang = await i18n.lang_for_user(db, user.id)
        outcome = await ask_archive(
            core, cfg, db, embedder, user.id, question,
            chat_ids=[int(chat_id)], date_from=None, date_to=None, lang=lang)
        html = render_answer_html(outcome, lang)
        if outcome.status == "error":
            html += "\n\n" + escape_html(
                t("rag.error", reason=outcome.error or "error"))
        await _edit_chunks(status, html)

    @router.callback_query(F.data.startswith("rag:"))
    async def cb_rag(cb: CallbackQuery, state):
        if not await check_access(alert_service, db, cfg, cb):
            return
        parts = (cb.data or "").split(":")
        action = parts[1] if len(parts) > 1 else ""
        uid = cb.from_user.id
        if not rag_allowed(cfg, uid):
            await _ack_screen(cb, t("rag.not_allowed"), _back_menu_kb())
            return
        if action == "askchat" and len(parts) >= 3:
            try:
                chat_row = await _chat_row(uid, parts[2])
            except Exception:
                chat_row = None
            if chat_row is None:
                await _show_screen(cb, t("common.chat_not_found"),
                                   _back_menu_kb())
                return
            chat_id = int(chat_row["chat_id"])
            rag_state = await db.get_rag_state(uid, chat_id)
            if (rag_state is None or not rag_state["enabled"]
                    or rag_state["active_generation"] is None):
                await _show_screen(
                    cb, t("rag.chat_not_indexed"),
                    InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text=t("common.back"),
                            callback_data=f"chat:{chat_row['id']}")]]))
                return
            await state.update_data(rag_chat_id=chat_id,
                                    rag_row_id=int(chat_row["id"]))
            await state.set_state(RagUI.waiting_question)
            await _show_screen(
                cb, t("rag.ask_title") + "\n\n" + t("rag.ask_prompt"),
                InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=t("common.back"),
                        callback_data=f"chat:{chat_row['id']}")]]))
            return
        if action in ("index", "build", "del", "delok") and len(parts) >= 3:
            if not cfg.is_admin(uid):
                await _ack_screen(cb, t("rag.not_allowed"), _back_menu_kb())
                return
            try:
                row_id = parts[2]
                chat_row = await _chat_row(uid, row_id)
            except Exception:
                chat_row = None
            if chat_row is None:
                await _show_screen(cb, t("common.chat_not_found"),
                                   _back_menu_kb())
                return
            if action == "index":
                text, kb = await _index_view(db, cfg, core, uid, chat_row)
                await _show_screen(cb, text, kb)
                return
            if action == "del":
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=t("rag.index_delete"),
                        callback_data=f"rag:delok:{row_id}")],
                    [InlineKeyboardButton(
                        text=t("rag.back"),
                        callback_data=f"rag:index:{row_id}")],
                ])
                await _show_screen(cb, t("rag.index_delete_confirm"), kb)
                return
            if action == "delok":
                await db.delete_rag_archive(uid, int(chat_row["chat_id"]))
                ev(f"rag archive deleted owner={uid} chat={chat_row['chat_id']}")
                await _rec(db, uid, "rag_index", f"deleted chat={chat_row['chat_id']}")
                text, kb = await _index_view(
                    db, cfg, core, uid, chat_row, note=t("rag.index_deleted"))
                await _show_screen(cb, text, kb)
                return
            # build / reindex
            if embedder is None:
                text, kb = await _index_view(
                    db, cfg, core, uid, chat_row,
                    note=t("rag.index_no_embedder"))
                await _show_screen(cb, text, kb)
                return
            await _show_screen(cb, t("rag.indexing"),
                               InlineKeyboardMarkup(inline_keyboard=[[
                                   InlineKeyboardButton(
                                       text=t("rag.back"),
                                       callback_data=f"rag:index:{row_id}")]]))

            async def _progress(payload):
                try:
                    await cb.message.edit_text(t(
                        "rag.index_progress",
                        done=payload["done"], total=payload["total"],
                        messages=payload["messages"], chunks=payload["chunks"]))
                except Exception:
                    pass

            throttle = ProgressThrottle(_progress, min_interval=5.0)
            try:
                outcome = await run_index_job(
                    core, cfg, db, readers, runner_state, uid,
                    int(chat_row["chat_id"]), embedder=embedder,
                    reindex=True, progress=throttle)
            except RagIndexBusy:
                outcome = None
                note = t("rag.index_busy")
            else:
                note = None
                if not outcome.ok:
                    note = t("rag.index_failed",
                             error=escape_html(outcome.error))
                else:
                    note = t("rag.index_done", messages=outcome.messages,
                             chunks=outcome.chunks)
                await _rec(db, uid, "rag_index",
                           f"{outcome.mode} ok={int(outcome.ok)} "
                           f"chat={chat_row['chat_id']} "
                           f"messages={outcome.messages} chunks={outcome.chunks}")
            if outcome is None:
                note = t("rag.index_busy")
            text, kb = await _index_view(db, cfg, core, uid, chat_row,
                                         note=note)
            try:
                await cb.message.edit_text(text, reply_markup=kb)
            except TelegramBadRequest:
                await cb.message.answer(text, reply_markup=kb)
            return
        await _show_screen(cb, t("common.not_found"), _back_menu_kb())


async def _ack_screen(cb, text: str, kb=None) -> None:
    await _show_screen(cb, text, kb)
