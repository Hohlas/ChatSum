"""Admin-panel helpers (from `service.ui`, step 5).

The screen trail (`NAV_CODES`/`nav_screen`), the user-card formatters
(plan/user labels, integers), the notices sent to a guest when the panel
changes his access or credits messages, and the CSV export of the summary
statistics. Re-exported by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

import csv
import io
import os
import tempfile

from aiogram.types import (FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup)

from service import guest_talk, i18n
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.ui_const import ADMIN_NAV_ROWS, GRANT_CUSTOM_MAX
from service.uiformat import _fmt_ts


def parse_grant_amount(text, maximum: int = GRANT_CUSTOM_MAX):
    """A typed grant amount, or None when it is not a whole number in range.

    Spaces and underscores are treated as thousand separators («1 000»), which
    is how people type money — the value is what matters, not the spelling.
    """
    value = str(text or "").strip().replace(" ", "").replace("_", "")
    if not value.isdigit():
        return None
    amount = int(value)
    return amount if 1 <= amount <= maximum else None

# ── screen trail (admin card «🧭 Экраны») ──────────────────────────────────
# Which screens a user opened, for onboarding diagnosis. The callback data of a
# button is NOT a screen: it carries row ids (`chat:12345`), and one trail row
# per id would make the list unreadable and drag those ids into the
# diagnostics. `nav_screen` folds a callback into a stable code: the longest
# literal prefix found here, everything after it (ids, codes) dropped. An
# unknown callback becomes `other` — raw callback data is never stored.
NAV_CODES = {
    # main menu and the screens reachable from it
    "menu:main": "menu.main",
    "menu:chats": "menu.chats",
    "menu:summary": "menu.summary",
    "menu:schedules": "menu.schedules",
    "menu:limit": "menu.limit",
    "menu:settings": "menu.settings",
    "menu:help": "menu.help",
    "menu:lang": "menu.language",
    "menu:filters": "menu.filters",
    "menu:prio": "menu.priority",
    "menu:invites": "menu.invites",
    "help:sec": "help.section",
    "back": "back",
    # the newest summaries across chats
    "menu:recent": "menu.recent",
    "sample": "sample.summary",
    "rec:sample": "sample.summary",  # the pinned entry in the recent list
    "pin:fix": "pin.legacy",         # old menus: the button now opens the list
    "rec": "recent.summary",         # rec:<chat row id>:<summary id>
    # the chat list and one chat
    "chat:add": "chat.add",
    "add:inv:yes": "chat.add.invite_yes",
    "add:inv:no": "chat.add.invite_no",
    "chat": "chat.card",             # chat:<row id>
    "chat:del": "chat.delete",
    "chat:delok": "chat.delete_confirm",
    "chatprio": "chat.priority",     # chatprio:<row id>
    "chatsch": "chat.schedule",      # chatsch:<row id>
    "sumset": "chat.send_menu",      # sumset:<row id>
    # a chat's forum topic: the picker and the choice
    "topic": "chat.topic",           # topic:<row id>
    "topicset": "chat.topic_set",    # topicset:<row id>:<topic id>
    "topicclr": "chat.topic_clear",
    # a chat's sender filters
    "flt:list:excluded": "filter.excluded_list",
    "flt:list:priority": "filter.priority_list",
    "flt:add:excluded": "filter.excluded_add",
    "flt:add:priority": "filter.priority_add",
    "flt:pick": "filter.pick",
    "flt:del": "filter.delete",
    "flt:delok": "filter.delete_confirm",
    "flt:astyped": "filter.as_typed",
    "flt:cancel": "filter.cancel",
    "flt:excluded": "filter.excluded_list",   # buttons on old messages
    "flt:priority": "filter.priority_list",   # buttons on old messages
    # period, history, delivery
    "period": "period.pick",         # period:<code>
    "schl:last": "period.last",
    "schl:custom": "period.custom",
    "schd": "sched.days_text",       # schd:<weekday|inv|ok|back>
    "schc": "sched.cond_text",       # schc:<skip|set|back>
    "schl": "period.pick_last",      # schl:<row id>
    "cper": "period.typed",          # cper:<row id>:<range>
    "hist": "summary.history",
    "hists": "summary.history_send",
    "set:format": "settings.format",
    "set:fmt": "settings.format_pick",
    "set:lang": "settings.language",
    "sum": "summary.run",            # sum:<row id>:<period>
    "sumok": "summary.truncate_yes",
    "sumno": "summary.truncate_no",
    "lim:topup": "limit.topup",
    "pay:go": "pay.checkout",
    "pay:buy": "pay.buy",
    "pay:terms": "pay.terms",
    "pay:sos": "pay.support",
    # publishing a finished summary into the source chat
    "pubarm": "publish.arm",
    "pubsend": "publish.send",
    "pubok": "publish.done_ok",
    "pubno": "publish.done_no",
    # the owner's own button under a finished summary (old messages keep the
    # three above: they answer «published from the service account is gone»)
    "pubask": "publish.ask",
    "pubgo": "publish.go",
    "pubskip": "publish.skip",
    # schedules
    "sch:add": "schedule.add",
    "sch:step:time": "schedule.step_time",
    "sch:step:limit": "schedule.step_limit",
    "sch:edit": "schedule.edit",
    "sch:time": "schedule.time",
    "sch:lim": "schedule.limit",
    "sch:pub": "schedule.publish",
    "sch:del": "schedule.delete",
    "sch:chat": "schedule.add_for_chat",
    "sch:cancel": "schedule.cancel",
    # the admin panel (the owner's own trail)
    "adm:main": "admin.panel",
    "adm:users": "admin.users",
    "adm:usort": "admin.users_sort",
    "adm:ufilter": "admin.users_filter",
    "adm:uftog": "admin.users_filter",
    "adm:user": "admin.user_card",
    "adm:ulog": "admin.user_journal",
    "adm:log": "admin.journal",
    "adm:model": "admin.model",
    "adm:modelpick": "admin.model_slot",
    "adm:reasonpick": "admin.reason",
    "adm:reason": "admin.reason_set",
    "adm:setmodel": "admin.model_set",
    "adm:provider": "admin.provider",
    "adm:inv": "admin.invites",
    "adm:invnew": "admin.invite_new",
    "adm:invdel": "admin.invite_delete",
    "adm:guestchat": "admin.guest_chat",
    "adm:guests": "admin.guest_attempts",
    "adm:adduser": "admin.add_user",
    "adm:setplan": "admin.set_plan",
    "adm:grantmenu": "admin.grant_menu",
    "adm:grant": "admin.grant",
    "adm:pays": "admin.payments",
    "adm:payref": "admin.refund",
    "adm:csv": "admin.csv",
    "adm:alerttest": "admin.alert_test",
    # «⚙️ Настройки рассылок»: the submenu, one setting's card, and the
    # prompt — three screens, so the trail shows where the owner stopped.
    "adm:outreach": "admin.outreach_settings",
    "adm:os:set": "admin.outreach_setting",
    "adm:os:manual": "admin.outreach_manual",
    "adm:os": "admin.outreach_settings",
    "adm:pubs": "admin.publications",
    "adm:sched": "admin.schedule",
    "adm:oset": "admin.outreach_setting",
    "adm:noop": "admin.noop",
}

NAV_OTHER = "other"


def nav_screen(data) -> str:
    """The screen code behind a button press (`None`/unknown -> `other`).

    The longest key of `NAV_CODES` that the callback starts with wins
    (`chat:add` is a screen, `chat:12345` is the chat card), so ids never
    reach the trail.
    """
    key = str(data or "")
    best = ""
    for candidate in NAV_CODES:
        if key.startswith(candidate) and len(candidate) > len(best):
            best = candidate
    return NAV_CODES[best] if best else NAV_OTHER


def _nav_text(rows, limit: int = ADMIN_NAV_ROWS) -> str:
    """The «🧭 Экраны» block of the user card, or the «no presses» line.

    Ordered by the FIRST visit — that is the path the user walked — with the
    press count and the last time per screen. The last line names the most
    recent screen overall: that is where he stopped.
    """
    if not rows:
        return t("admin.nav_none")
    newest = max(rows, key=lambda row: row["last_ts"])
    lines = [t("admin.nav_last", screen=newest["screen"],
               ts=_fmt_ts(newest["last_ts"])), ""]
    for row in rows[:limit]:
        first, last = _fmt_ts(row["first_ts"]), _fmt_ts(row["last_ts"])
        # One visit reads as one moment; several get a «from … to …» span.
        key = "admin.nav_row_once" if row["first_ts"] == row["last_ts"] else "admin.nav_row"
        lines.append(t(key, screen=row["screen"], hits=row["hits"],
                       first=first, last=last))
    if len(rows) > limit:
        lines.append(t("admin.nav_more", more=len(rows) - limit))
    return "\n".join(lines)


def _fmt_int(value) -> str:
    try:
        return f"{int(value):,}".replace(",", " ")
    except (TypeError, ValueError):
        return str(value)


def _plan_label(row) -> str:
    plan = row["plan"] if row else "?"
    if plan == "quota":
        used = int(row["msg_used"] or 0)
        limit = int(row["msg_limit"] or 0)
        return t("admin.plan_quota", used=used, limit=limit,
                 left=max(0, limit - used))
    if plan == "active":
        return t("common.unlimited")
    return plan


def _plan_short(row) -> str:
    """Compact plan badge for the admin user list."""
    if row["is_admin"]:
        return t("common.unlimited")
    plan = row["plan"]
    if plan == "quota":
        return f"{int(row['msg_used'] or 0)}/{int(row['msg_limit'] or 0)}"
    if plan == "active":
        return t("common.unlimited")
    return plan


def _user_tag(user) -> str:
    """'@name (id N)' / 'Name (id N)' / 'id N' — how an alert names the user."""
    username = (getattr(user, "username", None) or "").strip().lstrip("@")
    if username:
        return f"@{username} (id {user.id})"
    name = guest_talk.full_name(user)
    return f"{name} (id {user.id})" if name else f"id {user.id}"


async def _language_of(db, tg_user_id: int, fallback: str = "ru") -> str:
    """The language to write to THAT user in — never the current one's.

    A press belongs to whoever pressed it: an admin granting messages or
    issuing a refund must not address the guest in the admin's language. The
    rule and its fallback live in `i18n.lang_or_default` / `lang_for_user`.
    """
    return await i18n.lang_for_user(db, tg_user_id, fallback)


async def _tell_plan_change(db, bot, tg_user_id: int, plan: str) -> bool:
    """Tells the user his access was closed or opened by the panel.

    A plan change is invisible to him: he has no panel, and after a block he
    only runs into a refusal. Told on the `blocked` boundary only — a switch
    between `quota` and `active` changes the limits screen, which he can open
    himself, and messaging about it would be noise. Best-effort and journaled,
    like the grant and refund notices: a blocked bot must not break the panel.
    """
    key = "common.blocked" if plan == "blocked" else "access.restored"
    lang = await _language_of(db, tg_user_id)
    try:
        await bot.send_message(tg_user_id, i18n.text(lang, key))
    except Exception as exc:
        ev(f"plan notice failed user_id={tg_user_id}: {type(exc).__name__}")
        await _rec(db, tg_user_id, "plan_notice_failed",
                   f"plan={plan} {type(exc).__name__}")
        return False
    await _rec(db, tg_user_id, "plan_notice", f"plan={plan}")
    return True


async def _tell_credited(db, bot, tg_user_id: int, amount: int, row) -> bool:
    """Tells the guest his budget grew after a manual grant from the panel.

    Before this, only the admin saw «Начислено N сообщений»: a guest whose
    messages were added by hand had no way to learn it except opening
    «📊 Лимиты» himself. The notice is best-effort — a blocked bot or a dead
    network must not undo the grant nor break the admin's screen — and it is
    skipped for a blocked plan: «у вас N сообщений» would promise exactly what
    the runner then refuses. Every outcome lands in the journal, so the user's
    card shows whether he was told.
    """
    left = max(0, int(row["msg_limit"] or 0) - int(row["msg_used"] or 0))
    if (row["plan"] or "") == "blocked":
        await _rec(db, tg_user_id, "grant_notice_skipped", "plan=blocked")
        return False
    lang = await _language_of(db, tg_user_id)
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=i18n.text(lang, "menu.limit"),
                             callback_data="menu:limit")]])
    try:
        await bot.send_message(
            tg_user_id,
            i18n.text(lang, "grant.notice", amount=amount, left=left),
            reply_markup=markup)
    except Exception as exc:
        ev(f"grant notice failed user_id={tg_user_id}: {type(exc).__name__}")
        await _rec(db, tg_user_id, "grant_notice_failed",
                   f"messages={amount} {type(exc).__name__}")
        return False
    await _rec(db, tg_user_id, "grant_notice", f"+{amount} left={left}")
    return True


def _csv_payload(header: list, rows: list) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


async def _send_csv(bot, chat_id: int, filename: str, payload: bytes, caption: str) -> None:
    fd, path = tempfile.mkstemp(prefix="chatsum_", suffix=".csv")
    os.close(fd)
    try:
        with open(path, "wb") as fh:
            fh.write(payload)
        await bot.send_document(chat_id, FSInputFile(path), caption=caption)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
