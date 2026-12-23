"""RAG UI: admin-only question flow, filters and per-chat index management.

Handlers are registered into the single router built by
`service.ui.build_router`; there is no second router wiring in `bot_service`.
Only the inline main-menu button and the per-chat settings button are added;
the global `/ask` command is deliberately NOT registered in v1.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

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
    choosing_filters = State()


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


def _filter_kb(states: list, selected: list, period: str, labels=None):
    selected_set = set(selected or ())
    labels = labels or {}
    rows = []
    for state in states:
        chat_id = int(state["chat_id"])
        mark = t("rag.filter_selected") if chat_id in selected_set else t("rag.filter_unselected")
        label = mark.format(title=str(labels.get(chat_id, chat_id)))
        rows.append([InlineKeyboardButton(
            text=label[:64], callback_data=f"rag:fchat:{chat_id}")])
    rows.append([
        InlineKeyboardButton(
            text=("• " if period == "all" else "") + t("rag.period_all"),
            callback_data="rag:fperiod:all"),
        InlineKeyboardButton(
            text=("• " if period == "7d" else "") + t("rag.period_7d"),
            callback_data="rag:fperiod:7d"),
    ])
    rows.append([
        InlineKeyboardButton(
            text=("• " if period == "30d" else "") + t("rag.period_30d"),
            callback_data="rag:fperiod:30d"),
    ])
    rows.append([InlineKeyboardButton(
        text=t("rag.go"), callback_data="rag:go")])
    rows.append([InlineKeyboardButton(
        text=t("common.cancel"), callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _indexed_states(db, owner_id: int) -> list:
    rows = await db.rag_state_rows(owner_id)
    return [row for row in rows
            if row["enabled"] and row["active_generation"] is not None]


async def _filter_view(db, owner_id: int, selected: list, period: str) -> tuple:
    states = await _indexed_states(db, owner_id)
    labels = await db.rag_chat_labels(
        owner_id, [int(row["chat_id"]) for row in states])
    text = t("rag.choose_title") + "\n\n" + t("rag.choose_text")
    return text, _filter_kb(states, selected, period, labels)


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
        _, _, may_enter, reason = await register_and_check(
            alert_service, db, cfg, user)
        if not may_enter:
            await state.clear()
            await message.answer(t("common.blocked"))
            return
        question = (message.text or "").strip()
        if not question:
            await message.answer(t("rag.ask_prompt"))
            return
        if len(question) > int(cfg.rag_max_query_chars):
            await message.answer(t("rag.question_too_long",
                                   limit=cfg.rag_max_query_chars))
            return
        indexed = await _indexed_states(db, user.id)
        if not indexed:
            await state.clear()
            await message.answer(t("rag.no_index"), reply_markup=_back_menu_kb())
            return
        selected = [int(row["chat_id"]) for row in indexed]
        await state.update_data(rag_question=question, rag_selected=selected,
                                rag_period="all")
        await state.set_state(RagUI.choosing_filters)
        text, kb = await _filter_view(db, user.id, selected, "all")
        await message.answer(text, reply_markup=kb)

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
        if action == "ask":
            indexed = await _indexed_states(db, uid)
            if not indexed:
                await _show_screen(cb, t("rag.no_index"),
                                   _back_menu_kb())
                return
            await state.set_state(RagUI.waiting_question)
            await _show_screen(
                cb, t("rag.ask_title") + "\n\n" + t("rag.ask_prompt"),
                _back_menu_kb())
            return
        if action == "fchat" and len(parts) >= 3:
            try:
                chat_id = int(parts[2])
            except ValueError:
                await _show_screen(cb, t("common.not_found"))
                return
            data = await state.get_data()
            selected = [int(item) for item in data.get("rag_selected") or ()]
            if chat_id in selected:
                selected = [item for item in selected if item != chat_id]
            else:
                selected.append(chat_id)
            await state.update_data(rag_selected=selected)
            period = data.get("rag_period") or "all"
            text, kb = await _filter_view(db, uid, selected, period)
            await _show_screen(cb, text, kb)
            return
        if action == "fperiod" and len(parts) >= 3:
            period = parts[2]
            if period not in ("all", "7d", "30d"):
                period = "all"
            data = await state.get_data()
            selected = [int(item) for item in data.get("rag_selected") or ()]
            await state.update_data(rag_period=period)
            text, kb = await _filter_view(db, uid, selected, period)
            await _show_screen(cb, text, kb)
            return
        if action == "go":
            data = await state.get_data()
            question = str(data.get("rag_question") or "").strip()
            if not question:
                await state.clear()
                await _show_screen(cb, t("rag.no_index"),
                                   _back_menu_kb())
                return
            selected = [int(item) for item in data.get("rag_selected") or ()]
            period = data.get("rag_period") or "all"
            date_from = None
            if period in ("7d", "30d"):
                days = 7 if period == "7d" else 30
                date_from = (datetime.now(timezone.utc)
                             - timedelta(days=days)).strftime(
                                 "%Y-%m-%d %H:%M:%S")
            await state.clear()
            await _show_screen(cb, t("rag.searching"))
            lang = await i18n.lang_for_user(db, uid)
            outcome = await ask_archive(
                core, cfg, db, embedder, uid, question,
                chat_ids=selected, date_from=date_from,
                date_to=None, lang=lang)
            html = render_answer_html(outcome, lang)
            if outcome.status == "error":
                html += "\n\n" + escape_html(
                    t("rag.error", reason=outcome.error or "error"))
            await _edit_chunks(cb.message, html)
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
