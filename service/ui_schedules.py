"""Schedule creation, edit and limit handlers (Task 10 split).

The single bot router is composed by `service.ui.build_router`; this module
registers the per-chat schedule list and the add/edit/limit flow. The
`_sched_custom_period` callback is returned for the summary custom-period
input, which shares the same «✏️ Задать» control with `sched_mode`.
"""

from __future__ import annotations

from aiogram import F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

from service import engine, ui_rag
from service.i18n import t
from service.htmlsafe import escape_html
from service.log import ev
from service.records import _rec
from service.scheduler import (SINCE_PERIOD, parse_days, parse_hhmm,
                               parse_limit)
from service.ui_const import FIXED_PERIODS
from service.ui_flow import (_ack, _last_period, register_and_check,
                             _screen_to, _show_screen)
from service.ui_keyboards import (custom_period_kb, main_menu_kb,
                                  _menu_keyboard, question_button)
from service.ui_middleware import check_access
from service.ui_period import (build_custom_period, parse_min_messages)
from service.ui_profile import menu_minimal
from service.ui_schedule import (WEEKDAY_ROWS, _chat_schedules_view,
                                 _days_all, _days_from_state, _days_invert,
                                 _days_toggle, _schedule_row_label,
                                 condition_label, days_label, days_token)
from service.ui_summary import _custom_period_hint, _hint
from service.uiformat import (_chat_title, _chat_title_html, _row_field,
                              last_period_label, period_label)


def register_schedules_handlers(router, *, cfg, db, alert_service, scheduler,
                                user_reader, states, cancel_words):
    """Registers schedule handlers; returns `_sched_custom_period`."""
    UI = states
    _user_reader = user_reader
    CANCEL_WORDS = cancel_words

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

    return _sched_custom_period
