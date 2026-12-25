"""Limits, Stars top-up, payments and invite/support screens (Task 10 split).

The single bot router is composed by `service.ui.build_router`; this module
registers the quota limit screen, Telegram Stars purchase flow, payment
support/terms commands and the legacy admin-invites screen.
"""

from __future__ import annotations

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, LabeledPrice, Message,
                           PreCheckoutQuery)

from service import payments, stars
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.ui_admin import _user_tag
from service.ui_flow import _ack, _show_screen, register_and_check
from service.ui_keyboards import _menu_keyboard, pay_confirm_kb, topup_kb
from service.ui_middleware import _paysupport_view
from service.uiformat import question_button


def register_limits_commands(router, *, cfg, db) -> None:
    """Registers the `/terms` and `/paysupport` support commands."""
    # ── terms & payment support (Telegram digital-goods requirements) ─────
    @router.message(Command("terms"))
    async def on_terms_command(message: Message, state: FSMContext):
        # Terms are plain text (parse_mode off): arbitrary owner wording must
        # not break on an unescaped '<'.
        await state.clear()
        await message.answer(payments.terms_text(cfg.share_bonus_percent,
                                                 cfg.share_bonus_per_day),
                             parse_mode=None, reply_markup=_menu_keyboard())

    @router.message(Command("paysupport"))
    async def on_paysupport_command(message: Message, state: FSMContext):
        await state.clear()
        text, kb = await _paysupport_view(db, cfg, message.from_user)
        await message.answer(text, reply_markup=kb)


def register_limits_handlers(router, *, cfg, db, alert_service) -> None:
    """Registers limits, payments and support/invites handlers."""

    @router.callback_query(F.data == "menu:limit")
    async def cb_limit(cb: CallbackQuery):
        row, is_admin, _, reason = await register_and_check(alert_service, db, cfg, cb.from_user)
        if is_admin:
            await _ack(cb, t("limit.admin"))
            return
        if reason == "blocked":
            await _ack(cb, t("common.blocked"))
            return
        if row["plan"] == "active":
            await _ack(cb, t("limit.none"))
            return
        limit = int(row["msg_limit"] or 0)
        used = int(row["msg_used"] or 0)
        await _show_screen(
            cb,
            t("limit.text", used=used, limit=limit, left=max(0, limit - used),
              percent=cfg.share_bonus_percent),
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t("limit.topup"),
                                      callback_data="lim:topup")],
                [question_button("limits", "menu:limit"),
                 InlineKeyboardButton(text=t("common.back_menu"),
                                      callback_data="menu:main")],
            ]))

    # ── Telegram Stars top-up (digital goods; service/payments.py) ────────
    async def _pay_gate(cb: CallbackQuery) -> bool:
        """Top-up is closed to a blocked plan only.

        A purchase must stay reachable exactly when the quota is exhausted —
        that is the very user who has to pay. The summary path checks the
        budget on its own, so no other gate belongs here.
        """
        _, _, _, reason = await register_and_check(alert_service, db, cfg, cb.from_user)
        if reason == "blocked":
            await _ack(cb, t("common.blocked"))
            return False
        return True

    @router.callback_query(F.data == "lim:topup")
    async def cb_limit_topup(cb: CallbackQuery):
        """«Пополнить лимит»: the package picker (whole Stars per package)."""
        if not await _pay_gate(cb):
            return
        if not cfg.payments_enabled:
            await _ack(cb, t("limit.unavailable"))
            return
        await _show_screen(
            cb,
            # No `percent` here: the refund line is on the limit screen, and the
            # top-up screen does not repeat it.
            t("limit.topup_text", rate=cfg.messages_per_star),
            topup_kb(cfg.stars_packages, cfg.payments_enabled))

    @router.callback_query(F.data.startswith("pay:buy:"))
    async def cb_pay_buy(cb: CallbackQuery):
        """Chosen package -> confirm the terms before Telegram's invoice."""
        if not await _pay_gate(cb):
            return
        package = payments.find_package(cfg.stars_packages,
                                        cb.data.split(":", 2)[2])
        if package is None or not cfg.payments_enabled:
            await _ack(cb, t("limit.package_gone"))
            return
        await _show_screen(
            cb,
            t("pay.choose_text", messages=package.messages, stars=package.stars),
            pay_confirm_kb(package.messages, package.stars))

    @router.callback_query(F.data == "pay:terms")
    async def cb_pay_terms(cb: CallbackQuery):
        # Terms are plain text (parse_mode off): arbitrary owner wording must
        # not be read as markup. The screen replaces the one it was opened from.
        await _show_screen(
            cb, payments.terms_text(cfg.share_bonus_percent,
                                    cfg.share_bonus_per_day),
            parse_mode=None,
            kb=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=t("common.back"),
                                     callback_data="lim:topup")]]))

    @router.callback_query(F.data.startswith("pay:go:"))
    async def cb_pay_go(cb: CallbackQuery, bot):
        """Sends the Stars invoice (currency XTR, empty provider token).

        The callback carries the price the confirm screen showed (the buyer's
        consent), so a catalog change while that screen sits in the chat
        refuses the sale instead of charging a sum he never confirmed.
        """
        await _ack(cb)
        if not await _pay_gate(cb):
            return
        try:
            _, _, messages_text, stars_text = cb.data.split(":", 3)
            shown_stars = int(stars_text)
        except (TypeError, ValueError):
            await _ack(cb, t("limit.package_missing"))
            return
        package = payments.find_package(cfg.stars_packages, messages_text)
        if package is None or not cfg.payments_enabled:
            await _ack(cb, t("limit.package_missing"))
            return
        if package.stars != shown_stars:
            ev(f"invoice refused user_id={cb.from_user.id} "
               f"reason=price_changed messages={package.messages} "
               f"shown={shown_stars} now={package.stars}")
            await _ack(cb, t("pay.price_changed"))
            return
        user = cb.from_user
        try:
            await bot.send_invoice(
                chat_id=user.id,
                title=payments.invoice_title(package.messages),
                description=payments.invoice_description(
                    package.messages, package.stars),
                payload=payments.payload_encode(
                    user.id, package.messages, package.stars),
                currency="XTR",
                prices=[LabeledPrice(
                    label=payments.price_label(package.messages),
                    amount=package.stars)],
                provider_token="",
            )
        except Exception as exc:
            ev(f"invoice send failed user_id={user.id}: {type(exc).__name__}")
            await _ack(cb, t("pay.invoice_failed"))
            return
        ev(f"invoice sent user_id={user.id} messages={package.messages} "
           f"stars={package.stars}")
        await _rec(db, user.id, "payment_invoice",
                   f"{package.messages}/{package.stars} stars")

    @router.pre_checkout_query()
    async def on_pre_checkout(query: PreCheckoutQuery, bot):
        """Answers Telegram within 10 s; the payload is re-validated, not trusted.

        A blocked plan is refused here, before the Stars are taken: the button
        is closed for it, but an invoice issued earlier can still be paid from
        the chat history. The remaining race (a block landing between this
        answer and the receipt) is handled by `stars.credit`, which refunds.
        """
        info = payments.payload_decode(query.invoice_payload)
        package = (payments.find_package(cfg.stars_packages, info["messages"])
                   if info else None)
        blocked = False
        if info and info["user_id"] == query.from_user.id:
            row = await db.get_user(query.from_user.id)
            blocked = row is not None and row["plan"] == "blocked"
        ok = bool(
            info and package and not blocked
            and info["user_id"] == query.from_user.id
            and package.stars == info["stars"] == query.total_amount
            and query.currency == "XTR")
        error = (None if ok else
                 t("pay.blocked") if blocked else t("pay.stale"))
        try:
            await bot.answer_pre_checkout_query(query.id, ok=ok,
                                                error_message=error)
        except Exception as exc:
            ev(f"pre_checkout answer failed user_id={query.from_user.id}: "
               f"{type(exc).__name__}")
            return
        ev(f"pre_checkout user_id={query.from_user.id} ok={ok}"
           f"{' reason=blocked' if blocked else ''}")
        if blocked:
            await _rec(db, query.from_user.id, "payment_rejected",
                       f"blocked plan, pre-checkout refused, "
                       f"stars={info['stars']}")

    @router.message(F.successful_payment)
    async def on_paid(message: Message, bot):
        """Credits messages on a successful Stars payment (idempotent).

        The credit lives in `service/stars.py` — the same function is used by
        the ledger pass (`getStarTransactions`) that repairs a purchase whose
        update was lost. Messages are granted only here; answering the
        pre-checkout query does not mean the payment succeeded, and the
        Telegram charge id makes a redelivered update a no-op.
        """
        paid = message.successful_payment
        user = message.from_user
        info = payments.payload_decode(paid.invoice_payload)
        package = (payments.find_package(cfg.stars_packages, info["messages"])
                   if info else None)
        if (paid.currency != "XTR" or not info or info["user_id"] != user.id
                or package is None or package.stars != info["stars"]
                or paid.total_amount != info["stars"]):
            ev(f"payment rejected user_id={user.id} reason=payload")
            await _rec(db, user.id, "payment_rejected", "payload")
            # Money may have moved: never let this stay a silent journal line.
            await alert_service.notify(
                "payment_issue", user_id=user.id, user_label=_user_tag(user),
                fields={"reason": "payload",
                        "stars": paid.total_amount, "messages": 0,
                        "charge": paid.telegram_payment_charge_id},
                dedup_key=f"payment_issue:{paid.telegram_payment_charge_id}",
                diagnostics=(f"user_id: {user.id}\n"
                             f"charge: {paid.telegram_payment_charge_id}\n"
                             f"currency: {paid.currency}\n"
                             f"amount: {paid.total_amount}\n"
                             f"payload: {paid.invoice_payload!r}\n"
                             f"reason: платёж не сходится с каталогом — "
                             f"проверьте и верните звёзды вручную"))
            await message.answer(t("pay.not_credited"))
            return
        await register_and_check(alert_service, db, cfg, user)
        result = await stars.credit(
            alert_service, bot, db, cfg, user_id=user.id, messages=package.messages,
            stars=package.stars, charge_id=paid.telegram_payment_charge_id,
            provider_id=paid.provider_payment_charge_id,
            payload=paid.invoice_payload, username=user.username,
            source="update")
        if result == "duplicate":
            ev(f"payment duplicate user_id={user.id}")
            await message.answer(t("pay.already"))
            return
        if result == "credited":
            row = await db.get_user(user.id)
            left = max(0, int(row["msg_limit"] or 0) - int(row["msg_used"] or 0))
            await message.answer(
                t("pay.paid", stars=package.stars, messages=package.messages,
                  left=left))
        elif result == "refunded":
            await message.answer(t("pay.refunded_blocked"))
        else:
            await message.answer(t("pay.refund_failed"))

    @router.callback_query(F.data == "pay:sos")
    async def cb_pay_sos(cb: CallbackQuery, bot):
        """A payment-support request: journal it and ping the admins."""
        if not await _pay_gate(cb):
            return
        user = cb.from_user
        await _rec(db, user.id, "payment_support_request", "requested")
        ev(f"payment support request user_id={user.id}")
        for admin_id in cfg.admin_ids:
            if admin_id == user.id:
                continue
            try:
                await bot.send_message(
                    admin_id,
                    t("pay.sos_admin",
                      user=escape_html(user.username) if user.username
                      else user.id,
                      user_id=user.id))
            except Exception:
                pass
        await _show_screen(cb, t("pay.sos_sent"), _menu_keyboard())

    # ── callbacks: admin invites ──────────────────────────────────────────
    @router.callback_query(F.data == "menu:invites")
    async def cb_invites(cb: CallbackQuery):
        # Кнопка убрана из меню (приглашения живут в «Панели»); обработчик
        # оставлен для старых клавиатур, уже отправленных в чат.
        if not cfg.is_admin(cb.from_user.id):
            await _ack(cb, t("common.unavailable"))
            return
        await _show_screen(
            cb,
            t("invites.panel"),
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t("invites.open"),
                                      callback_data="adm:inv")],
                [InlineKeyboardButton(text=t("common.back_menu"), callback_data="menu:main")],
            ]))
