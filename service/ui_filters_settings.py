"""Filters, chat settings, delivery and settings handlers (Task 10 split).

The single bot router is composed by `service.ui.build_router`; this module
registers the per-chat settings/topic screens, language/format settings and
the per-chat excluded/priority filter flow.
"""

from __future__ import annotations

import difflib

from aiogram import F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

from service import engine, i18n, ui_rag
from service.db import DELIVERY_FORMATS
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.ui_chats import (_chat_settings_kb, _short_topic)
from service.ui_connect import _chat_topics, _topics_kb, _topics_text
from service.ui_flow import (_ack, register_and_check, _show_screen)
from service.ui_keyboards import (delivery_kb, language_kb, main_menu_kb,
                                  _menu_keyboard, priority_kb, settings_kb)
from service.ui_middleware import check_access
from service.ui_profile import menu_minimal
from service.uiformat import _chat_title, _chat_title_html, _row_field


def register_filters_settings_handlers(router, *, cfg, db, readers,
                                        engine_state, alert_service,
                                        user_reader, language_view, states,
                                        cancel_words, delivery_labels,
                                        ui_state=None) -> None:
    """Registers chat settings, filters and delivery/settings handlers."""
    UI = states
    _user_reader = user_reader
    _language_view = language_view
    CANCEL_WORDS = cancel_words
    DELIVERY_LABELS = delivery_labels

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
        dialog_store = getattr(ui_state, "rag_dialog", None)
        if dialog_store is not None:
            dialog_store.clear_chat(cb.from_user.id, int(chat_row["chat_id"]))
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
        dialog_store = getattr(ui_state, "rag_dialog", None)
        if dialog_store is not None:
            dialog_store.clear_chat(cb.from_user.id, int(chat_row["chat_id"]))
        ev(f"chat topic cleared user_id={cb.from_user.id} "
           f"chat={_chat_title(chat_row)}")
        await _rec(db, cb.from_user.id, "prefs_changed",
                   f"topic=none chat={chat_row['chat_id']}")
        chat_row = await db.get_chat_for_owner_reader(
            chat_row["id"], cb.from_user.id, _user_reader(cb.from_user))
        await _topic_screen(cb, chat_row, note=t("topic.cleared"))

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
