"""Admin panel, users, grants, model panel and admin handlers (Task 10 split).

The single bot router is composed by `service.ui.build_router`; this module
registers the `adm:*` panel screens, user/grant/payment/journal/invite/model
management and the admin letter review callbacks.
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta

from aiogram import F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

import main
from service import (engine, guest_talk, i18n, letters as letters_mod,
                     outreach, publish, quota, refs)
from service.db import DEFAULT_USER_ORDER, USER_FILTERS, USER_ORDERS
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.ui_add_chat import _add_chat
from service.ui_admin import (_csv_payload, _fmt_int, _language_of, _nav_text,
                              _plan_label, _plan_short, _send_csv,
                              _tell_credited, _tell_plan_change,
                              parse_grant_amount)
from service.ui_chats import _join_label
from service.ui_connect import _guest_label, _guest_link, _guest_reason
from service.ui_const import (ADMIN_PAGE_EVENTS, ADMIN_PAGE_USERS,
                              GRANT_CHOICES, GRANT_CUSTOM_MAX)
from service.ui_flow import (_ack, _resolve_error, _screen_to, _show_screen,
                             register_and_check)
from service.ui_keyboards import _menu_keyboard
from service.uiformat import _chat_title_html, _fmt_ts


def register_letter_command(router, *, cfg, db, alert_service) -> None:
    """Registers the admin `/letter` command."""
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


def register_admin_panel_handlers(router, *, cfg, db, readers, core,
                                  ops_channel, publish_cache, engine_state,
                                  outreach_state, alert_service, scheduler,
                                  states, cancel_words, cancel_texts,
                                  iso, now_utc, ui_state=None) -> None:
    """Registers the admin panel, admin letters and `adm:*` callbacks."""
    UI = states
    CANCEL_WORDS = cancel_words
    CANCEL_TEXTS = cancel_texts
    _iso = iso
    _now_utc = now_utc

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
        dialog_store = getattr(ui_state, "rag_dialog", None)
        if dialog_store is not None:
            dialog_store.clear_owner(uid)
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
