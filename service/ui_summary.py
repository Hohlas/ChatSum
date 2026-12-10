"""The summary wizard helpers (from `service.ui`, step 5).

The requested-size parser, the small-prompt sender, the «too small» confirmation
screen, the run itself and the custom-period steps. Re-exported by `service.ui`,
so callers are unchanged.
"""

from __future__ import annotations

from typing import Optional

from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup)

import main
from service import engine, quota, runner
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.ui_const import CUSTOM_UNITS
from service.ui_flow import _ack, _last_period, _show_screen
from service.ui_keyboards import summary_period_kb
from service.ui_period import build_custom_period
from service.ui_profile import is_novice
from service.uiformat import (_chat_title, _count_word, _row_field,
                              period_human)


def _requested_messages(parsed) -> Optional[int]:
    """How many messages a request asks for, when knowable upfront.

    Count periods ('100', '300-400') are exact; a time period ('3h', '2d') is
    not — the count is only known after collection — so it returns None and only
    the core's hard cap applies.
    """
    if not parsed:
        return None
    if parsed.get("limit"):
        return int(parsed["limit"])
    if parsed.get("range_start") and parsed.get("range_end"):
        return max(int(parsed["range_start"]), int(parsed["range_end"]))
    return None


async def _send(target, text: str, reply_markup=None) -> None:
    """Sends a screen to a callback (its message) or a plain message."""
    if isinstance(target, CallbackQuery):
        await target.message.answer(text, reply_markup=reply_markup)
    else:
        await target.answer(text, reply_markup=reply_markup)


def _topup_button(missing: int = None) -> InlineKeyboardButton:
    """«⭐ Пополнить лимит» — the same screen the limit menu opens.

    Shown wherever an empty or too small budget blocks the user: the top-up
    picker is the only way forward then, so it must not be two screens away.
    `missing` (how many messages the request falls short of) goes into the
    label when known — the user should not have to do the arithmetic.
    """
    label = (t("limit.topup_missing", missing=int(missing))
             if missing is not None and int(missing) > 0 else t("limit.topup"))
    return InlineKeyboardButton(text=label, callback_data="lim:topup")


async def _ask_small_period(core, target, db, cfg, readers, user, chat_row,
                            parsed, state, period: str,
                            is_callback: bool) -> bool:
    """Ask before a manual TIME period that holds fewer than the threshold.

    Returns True when the question (or the empty-period screen) was shown and
    the run must not start; False when the run may proceed. A count period has a
    known request and is covered by the truncation prompt instead. Every read
    failure means «proceed»: a guard that cannot measure must not block.
    """
    threshold = int(getattr(cfg, "small_period_confirm", 0) or 0)
    if threshold <= 0 or _requested_messages(parsed) is not None:
        return False
    hours = parsed.get("hours")
    days = parsed.get("days")
    if not hours and not days:
        return False
    code = period or runner.period_code(parsed)
    try:
        reader_key = await engine.reader_for_chat(
            cfg, db, user.id, chat_row["chat_id"])
        reader = (readers or {}).get(reader_key)
        if reader is None:
            return False
        count = await main.count_period_messages(
            core,
            chat_row["chat_id"], hours=hours, days=days, client=reader,
            forum_topic_id=_row_field(chat_row, "topic_id"), cap=threshold)
    except Exception as exc:
        ev(f"small period check failed user_id={user.id}: "
           f"{type(exc).__name__}")
        return False
    if count is None or count >= threshold:
        return False
    row = await db.get_user(user.id)
    novice = is_novice(row, cfg.is_admin(user.id))
    if count == 0:
        text = t("sum.period_empty", period=period_human(code))
        kb = summary_period_kb(chat_row["id"],
                               await _last_period(db, user.id), novice=novice)
        if is_callback:
            await _show_screen(target, text, kb)
        else:
            await _send(target, text, reply_markup=kb)
        return True
    if state is not None:
        await state.update_data(pending_code=code)
    text = t("sum.small_period", count=count, threshold=threshold,
             msg=_count_word('period.msg', count),
             period=period_human(code))
    rows = [[
        InlineKeyboardButton(text=t("common.cancel_button"),
                             callback_data=f"sumno:{chat_row['id']}"),
        InlineKeyboardButton(text=t("sum.small_continue"),
                             callback_data=f"sumok:{chat_row['id']}"),
    ]]
    if is_callback:
        await _ack(target)
    await _send(target, text, reply_markup=InlineKeyboardMarkup(
        inline_keyboard=rows))
    return True


async def _run_summary(core, ops_channel, alert_service, runner_state, target, bot, db, cfg, readers, user,
                       chat_row,
                       parsed, state=None, period: str = None,
                       guard: bool = True, small_ok: bool = False, *,
                       publish_cache, inline_cache) -> bool:
    """Delegates to the shared runner (reader routing, quota, accounting).

    `target` is handed over as is, callback or message: the runner answers a
    pressed button (stops it spinning) and sends a refusal as a chat message
    either way — dropping message targets here once left a typed period with no
    answer at all (see `runner._tell_user`).

    `publish=False` is passed explicitly: `None` in the runner means a scheduled
    run and would hand the decision to the chat's persistent switch — a manual
    run must never auto-publish (publication is the button under the summary).

    Before running, the budget is checked once more: an exhausted one shows the
    screen with the top-up button and runs nothing (a time period included — its
    count is unknown, but zero left has nothing to read with), and a request
    larger than what is left (a count period like «100» while 20 messages are
    left) asks the user to confirm truncation to the remaining messages. The
    FIRST summary of a guest is additionally capped at
    `BOT_FIRST_SUMMARY_MESSAGES`, so the question counts that ceiling as the
    remaining messages; the runner applies it again on its own path.
    The truncation itself is enforced by the runner/core (`max_messages`), so it also
    holds for scheduled runs that never pass through here.
    """
    is_callback = isinstance(target, CallbackQuery)
    is_admin = cfg.is_admin(user.id)
    # The first summary of a guest is a demonstration, not a full read: its
    # ceiling (`BOT_FIRST_SUMMARY_MESSAGES`) is what lets the signup budget
    # cover two runs. The same number is applied here so the truncation
    # question says «до 200», and the runner applies it again as the last line
    # of defence (a mention and a schedule never pass through this screen).
    _row = await db.get_user(user.id)
    first_cap = runner.first_run_cap(cfg, is_admin, is_novice(_row, is_admin))

    if chat_row is None:
        ev(f"summary denied user_id={user.id} chat_row=missing")
        await _ack(target, t("common.chat_not_found"))
        return False

    if guard:
        access = quota.access_verdict(_row, is_admin)
        remaining = access.messages_left
        if first_cap is not None and remaining is not None:
            remaining = min(remaining, first_cap)
        # An empty budget stops every request, a time period included: its
        # message count is unknown up front, but zero left means there is nothing
        # to read with, so the run could only end in a refusal. Say it here, with
        # the way to buy more. A blocked plan is NOT this case (it cannot buy):
        # it falls through and the runner answers it (`common.blocked`), as does
        # every scheduled run — the runner's own budget check is the last line of
        # defence behind this screen.
        if access.reason == "no_quota":
            if is_callback:
                await _ack(target)
            rows = [[_topup_button()]] if cfg.payments_enabled else []
            rows.append([InlineKeyboardButton(text=t("common.back_menu"),
                                              callback_data="menu:main")])
            await _send(
                target,
                t("limit.no_access" if cfg.payments_enabled
                  else "limit.unavailable"),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            return False
        # Too little left to make a digest: the run is not offered at all. The user
        # never hears about our internal floor — only how much is missing to his
        # own request, and that sits on the top-up button (owner's rule,
        # 02.12.2026).
        minimum = int(getattr(cfg, "min_summary_messages", 0) or 0)
        requested = _requested_messages(parsed)
        if remaining is not None and requested is not None and requested > remaining:
            if is_callback:
                await _ack(target)
            missing = requested - remaining
            rows = [[_topup_button(missing)]] if cfg.payments_enabled else []
            if remaining < minimum:
                rows.append([InlineKeyboardButton(text=t("common.back_menu"),
                                                  callback_data="menu:main")])
                await _send(
                    target,
                    t("run.too_few_messages", requested=requested,
                      left=remaining,
                      msg=_count_word('period.msg', requested)),
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
                return False
            code = period or runner.period_code(parsed)
            if state is not None:
                await state.update_data(pending_code=code)
            rows.append([
                InlineKeyboardButton(text=t("common.cancel_button"),
                                     callback_data=f"sumno:{chat_row['id']}"),
                InlineKeyboardButton(text=t("sum.continue", remaining=remaining),
                                     callback_data=f"sumok:{chat_row['id']}"),
            ])
            body = t("sum.truncate", requested=requested,
                     left=remaining,
                     msg=_count_word('period.msg', requested))
            # When the FIRST (trial) summary is the reason, the number is the
            # demo ceiling, not the balance: say so above, or «осталось 200»
            # reads as «мой лимит 200» (owner's rule, 03.12.2026).
            if (first_cap is not None
                    and (access.messages_left is None
                         or first_cap <= access.messages_left)):
                body = t("sum.first_cap_note", cap=first_cap) + "\n\n" + body
            await _send(target, body,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            return False

    # A chat the reader is not in cannot be read at all, and a period measured
    # there holds nothing: the «few messages» guard below then answered «нет ни
    # одного сообщения» — a wrong reason, and one that edited the very screen
    # the button was on, with the same buttons, so it read as «nothing
    # happened» (10.12.2026, a chat whose join request was still waiting).
    # The reason is named first, and it is the runner's own wording, so the two
    # layers cannot drift.
    join_state = _row_field(chat_row, "join_state")
    if join_state in ("pending", "left", "failed"):
        ev(f"summary denied user_id={user.id} chat_id={chat_row['chat_id']} "
           f"state={join_state} (ui)")
        await _rec(db, user.id, "summary_denied",
                   f"chat {chat_row['chat_id']} not joined ({join_state}, ui)")
        text = runner.not_in_chat_text(join_state, _chat_title(chat_row))
        kb = runner.connect_help_kb()
        if is_callback:
            await _show_screen(target, text, kb)
        else:
            await _send(target, text, reply_markup=kb)
        return False

    if not small_ok and await _ask_small_period(
            core, target, db, cfg, readers, user, chat_row, parsed, state,
            period or runner.period_code(parsed), is_callback):
        return False

    ok = await runner.run_for_owner(
        core, ops_channel, alert_service, runner_state, cfg, db, bot, readers, user.id,
        chat_row["chat_id"], parsed,
        origin="ui", target=target, publish=False,
        # A forum chat can be pinned to one of its topics: the run then reads
        # that thread and the «Опубликовать» copy lands in it (the snapshot
        # carries the id).
        forum_topic_id=_row_field(chat_row, "topic_id"),
        forum_topic_title=_row_field(chat_row, "topic_title"),
        max_messages=first_cap, publish_cache=publish_cache,
        inline_cache=inline_cache)
    return ok


async def _hint(target, text: str) -> None:
    """Short reply to either a callback (toast) or a message (chat)."""
    if isinstance(target, CallbackQuery):
        await _ack(target, text)
    else:
        await target.answer(text)


def _custom_period_hint(unit: str, value: str = None) -> str:
    """Why the value was rejected, phrased as what to send instead."""
    key = dict(CUSTOM_UNITS).get(unit)
    label = t(key) if key else unit
    wanted = t("custom.want_count") if unit == "count" else t("custom.want_time")
    if value:
        return t("custom.hint_value", label=label, value=escape_html(value),
                  wanted=wanted)
    return t("custom.hint", label=label, wanted=wanted)


def _custom_unit_prompt(unit: str) -> str:
    """The number must be SENT: text left in the input field is invisible.

    Telegram hands a bot only sent messages; an inline-button press carries no
    text. So whenever the unit is chosen before the number, this prompt has to
    say exactly which button sends the draft.

    The unit is named as a phrase («Считаем в часах»), not quoted by its button
    label: the labels are plurals («Часов»), and «Единица «Часов» выбрана»
    reads wrong in Russian.
    """
    known = dict(CUSTOM_UNITS).get(unit)
    phrase = t(f"custom.unit_phrase_{unit}") if known else unit
    examples = t(f"custom.example_{unit}") if unit in ("h", "d", "count") else ""
    return t("custom.unit_prompt", phrase=phrase, examples=examples)


async def _run_custom_period(core, ops_channel, alert_service, runner_state, target, state, bot, db, cfg,
                             readers, user,
                             chat_row, value: str, unit: str,
                             publish_cache, inline_cache) -> bool:
    """Runs a custom period; the number and the unit may arrive in any order.

    A message sent before the chat's send menu was opened carries the value; a
    button pressed first stores the unit and waits for the message. Any invalid
    input answers with a hint and leaves the form open so the value can be
    retyped.
    """
    code = build_custom_period(value, unit)
    if code is None:
        await _hint(target, _custom_period_hint(unit, value))
        return False
    parsed = main.parse_chat_command_args("sum " + code)
    if parsed is None:
        await _hint(target, t("custom.period_bad", value=escape_html(value)))
        return False
    await state.clear()
    await db.set_last_period(user.id, code)
    ev(f"summary custom_period user_id={user.id} chat={_chat_title(chat_row)} "
       f"period={code}")
    await _run_summary(core, ops_channel, alert_service, runner_state, target, bot, db, cfg, readers, user,
                       chat_row,
                       parsed, state=state, period=code,
                       publish_cache=publish_cache, inline_cache=inline_cache)
    return True


# ── router ─────────────────────────────────────────────────────────────────
