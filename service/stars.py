"""The Telegram Stars money path: credit one charge, reconcile the ledger.

Why this module exists separately from `service/payments.py`: that one is the
network-free half (catalog, payload codec, terms), while this one touches the
database, the Bot API and the admin alerts. Both the UI handler and the
background pass must credit a purchase the same way, so the credit lives here.

Primary source: Telegram's own Star ledger (`getStarTransactions`). A Bot API
update is confirmed by the dispatcher as soon as the poll returns, so an
exception between "payment recorded" and "budget granted" — or a redelivered
update dropped as a duplicate — would leave a paid user with nothing and no
signal. The ledger pass compares the bot's transactions with the local
`payments` table, credits what is missing and reports what it cannot apply.

Facts the code relies on (core.telegram.org/bots/api):
- `StarTransaction.id` coincides with `SuccessfulPayment.telegram_payment_charge_id`
  for a successful incoming payment, and with the original transaction id for a
  refund — so the charge id is the join key in both directions.
- `getStarTransactions` returns transactions in chronological order, 1-100 per
  page, `offset` = number of transactions to skip.
- An incoming sale has `source` = TransactionPartnerUser (`user`,
  `invoice_payload`); a refund to the buyer is an outgoing transaction with
  `receiver` = that same partner.
"""

from __future__ import annotations

from typing import Optional

from service import alerts, i18n, payments
from service.log import ev

# Page size of `getStarTransactions` (Bot API maximum) and a safety cap: the
# pass must reach the newest transactions, so it pages until a short page. A
# cap this high is never hit by this service; hitting it means the ledger has
# outgrown this approach, and that is worth an alert rather than silence.
PAGE_LIMIT = 100
MAX_PAGES = 100


def classify(tx) -> dict:
    """One `StarTransaction` -> what to do with it (no network, no types).

    Keys: kind (`in` | `out` | `skip`), amount, charge, user_id, username,
    payload. A transaction without a Telegram user on the relevant side (a
    Fragment refund, a withdrawal) is `skip`.
    """
    amount = int(getattr(tx, "amount", 0) or 0)
    charge = str(getattr(tx, "id", "") or "")
    if amount > 0:
        partner = getattr(tx, "source", None)
        kind = "in"
    elif amount < 0:
        partner = getattr(tx, "receiver", None)
        kind = "out"
    else:
        return {"kind": "skip", "amount": 0, "charge": charge,
                "user_id": None, "username": None, "payload": None}
    user = getattr(partner, "user", None)
    if user is None:
        return {"kind": "skip", "amount": amount, "charge": charge,
                "user_id": None, "username": None, "payload": None}
    return {
        "kind": kind,
        "amount": amount,
        "charge": charge,
        "user_id": getattr(user, "id", None),
        "username": getattr(user, "username", None),
        "payload": getattr(partner, "invoice_payload", None),
    }


async def _journal(db, user_id: Optional[int], kind: str, detail: str) -> None:
    """Journals a money event; a journal failure must not break the credit."""
    try:
        await db.log_event(user_id, kind, detail)
    except Exception as exc:
        ev(f"journal write failed kind={kind}: {type(exc).__name__}")


def _label(user_id: int, username: Optional[str] = None,
           display_name: Optional[str] = None) -> str:
    """'@name (id N)' / 'Name (id N)' / 'id N' — how a money alert names the buyer.

    A guest without an @username is named by the name Telegram shows
    (`users.display_name`), not by the numeric id (07.12.2026).
    """
    name = (username or "").strip().lstrip("@")
    if name:
        return f"@{name} ({user_id})"
    display = (display_name or "").strip()
    return f"{display} ({user_id})" if display else str(user_id)


async def _alert_issue(alert_service, user_id: Optional[int], reason: str, stars: int,
                       messages: int, charge: str, diagnostics: str = "",
                       label: Optional[str] = None) -> None:
    """An incoming charge that was not credited — always worth a human look."""
    await alert_service.notify(
        "payment_issue", user_id=user_id, user_label=label,
        fields={"reason": reason, "stars": stars, "messages": messages,
                "charge": charge},
        diagnostics=diagnostics,
        dedup_key=f"payment_issue:{charge or user_id}")


async def _tell_buyer(db, bot, user_id: int, key: str, **fmt) -> bool:
    """The buyer's message from a pass that is not his own update.

    The UI answers a purchase inside the payment update; when that update is
    lost, the ledger pass credits the payment instead — and without this the
    payer would watch his Stars disappear and hear nothing. Same wording as the
    update path (`pay.paid`, `pay.refunded_telegram`) and the same language
    rule: the buyer's, never the pass's (`i18n.lang_for_user`). Best-effort
    and journaled: a blocked bot must not stop the repair the pass came for.
    """
    lang = await i18n.lang_for_user(db, user_id)
    try:
        await bot.send_message(user_id, i18n.text(lang, key, **fmt))
    except Exception as exc:
        ev(f"payment notice failed user_id={user_id}: {type(exc).__name__}")
        await _journal(db, user_id, "payment_notice_failed",
                       f"{key} {type(exc).__name__}")
        return False
    await _journal(db, user_id, "payment_notice", f"{key}")
    return True


async def _messages_left(db, user_id: int) -> int:
    """The buyer's remaining budget, for the wording of a receipt."""
    try:
        row = await db.get_user(user_id)
    except Exception:
        row = None
    if row is None:
        return 0
    return max(0, int(row["msg_limit"] or 0) - int(row["msg_used"] or 0))


async def credit(alert_service, bot, db, cfg, *, user_id: int, messages: int, stars: int,
                 charge_id: str, provider_id: Optional[str] = None,
                 payload: Optional[str] = None, username: Optional[str] = None,
                 source: str = "update") -> str:
    """Records and grants one validated purchase; the single credit path.

    Returns `credited` | `duplicate` | `refunded` | `refund_failed`. A blocked
    plan is never sold: the charge is recorded (so it stays traceable and
    refundable) and handed back with `refundStarPayment`; if that call fails the
    admins are alerted and the user is told to write to support.

    The caller validates the payload against the catalog first — this function
    takes the package as given and only enforces the plan and the idempotency.
    """
    row = await db.get_user(user_id)
    if row is None:
        # A purchase from an account the bot has never seen: create the row so
        # the budget has somewhere to go (no signup grant, this is not /start).
        await db.upsert_user(user_id, username, signup_messages=0)
        row = await db.get_user(user_id)
    label = _label(
        user_id, username,
        row["display_name"] if row is not None and "display_name" in row.keys()
        else None)

    if row is not None and row["plan"] == "blocked":
        fresh = await db.apply_payment(
            user_id, messages, stars, charge_id, provider_id, payload,
            grant=False)
        if not fresh:
            return "duplicate"
        await _journal(db, user_id, "payment_rejected",
                       f"blocked plan, {stars} stars not credited, "
                       f"charge={charge_id}, source={source}")
        payment = await db.get_payment_by_charge(charge_id)
        try:
            await bot.refund_star_payment(
                user_id=user_id, telegram_payment_charge_id=charge_id)
        except Exception as exc:
            ev(f"payment refund failed user_id={user_id} "
               f"charge={charge_id}: {type(exc).__name__}")
            await _alert_issue(
                alert_service, user_id, "blocked_refund_failed", stars, messages, charge_id,
                diagnostics=f"user_id: {user_id}\ncharge: {charge_id}\n"
                            f"reason: план blocked, автоматический возврат "
                            f"не выполнен ({type(exc).__name__})",
                label=label)
            return "refund_failed"
        if payment is not None:
            await db.mark_payment_refunded(int(payment["id"]))
        await _journal(db, user_id, "topup_refunded",
                       f"-{messages} messages not credited, {stars} stars "
                       f"returned, plan=blocked, charge={charge_id}, "
                       f"source={source}")
        await _alert_issue(
            alert_service, user_id, "blocked_refunded", stars, messages, charge_id,
            diagnostics=f"user_id: {user_id}\ncharge: {charge_id}\n"
                        f"reason: план blocked — оплата возвращена "
                        f"автоматически, сообщения не начислены",
            label=label)
        ev(f"payment refunded user_id={user_id} stars={stars} reason=blocked")
        return "refunded"

    fresh = await db.apply_payment(
        user_id, messages, stars, charge_id, provider_id, payload)
    if not fresh:
        return "duplicate"
    row = await db.get_user(user_id)
    left = max(0, int(row["msg_limit"] or 0) - int(row["msg_used"] or 0))
    await _journal(db, user_id, "topup_paid",
                   f"+{messages} messages for {stars} stars, "
                   f"budget={row['msg_limit']} used={row['msg_used']} "
                   f"charge={charge_id}, source={source}")
    # The charge id is unique per payment, so a second purchase alerts again
    # while a redelivered update is already dropped by `apply_payment`.
    await alert_service.notify(
        "payment", user_id=user_id, user_label=label,
        dedup_key=f"payment:{charge_id}",
        fields={"messages": messages, "stars": stars,
                "budget": row["msg_limit"]},
        diagnostics=(f"user_id: {user_id}\ncharge: {charge_id}\n"
                     f"stars: {stars}\nmessages: {messages}\n"
                     f"budget: {row['msg_limit']} used: {row['msg_used']}\n"
                     f"left: {left}\nsource: {source}"))
    ev(f"payment credited user_id={user_id} messages={messages} "
       f"stars={stars} left={left} source={source}")
    return "credited"


async def reconcile(alert_service, bot, db, cfg, *, page_limit: int = PAGE_LIMIT,
                    max_pages: int = MAX_PAGES) -> dict:
    """Compares Telegram's Star ledger with the local table and repairs it.

    Incoming charges missing locally are validated exactly as the UI does
    (payload user, package, price) and credited through `credit`; an invalid
    one is alerted, never guessed. A refund the bot did not issue is applied
    locally (status + budget). Known charges are skipped, so a repeated pass
    changes nothing.

    Never raises for one bad transaction; a failed API call does raise and the
    caller decides (startup/scheduled passes log and alert).
    """
    stats = {"pages": 0, "seen": 0, "credited": 0, "duplicates": 0,
             "refunded": 0, "unmatched": 0, "skipped": 0}
    offset = 0
    while stats["pages"] < max_pages:
        page = await bot.get_star_transactions(offset=offset, limit=page_limit)
        transactions = list(getattr(page, "transactions", None) or [])
        stats["pages"] += 1
        for tx in transactions:
            stats["seen"] += 1
            info = classify(tx)
            if info["kind"] == "skip":
                stats["skipped"] += 1
                continue
            local = await db.get_payment_by_charge(info["charge"])
            if info["kind"] == "out":
                if local is not None and local["status"] == "paid":
                    await db.mark_payment_refunded(int(local["id"]))
                    await db.revoke_messages(int(local["tg_user_id"]),
                                             int(local["messages"]))
                    await _journal(
                        db, int(local["tg_user_id"]), "topup_refunded",
                        f"-{local['messages']} messages, {local['stars']} "
                        f"stars returned by Telegram, payment={local['id']}, "
                        f"charge={info['charge']}")
                    # The refund was not the panel's doing: the buyer must learn
                    # it from the bot, not from a missing budget.
                    await _tell_buyer(
                        db, bot, int(local["tg_user_id"]),
                        "pay.refunded_telegram",
                        left=await _messages_left(db, int(local["tg_user_id"])))
                    await _alert_issue(
                        alert_service, int(local["tg_user_id"]), "refund_seen",
                        int(local["stars"]), int(local["messages"]),
                        info["charge"],
                        diagnostics=f"user_id: {local['tg_user_id']}\n"
                                    f"charge: {info['charge']}\n"
                                    f"reason: в журнале Telegram есть возврат, "
                                    f"которого не было в панели — бюджет "
                                    f"уменьшен до фактически потраченного")
                    stats["refunded"] += 1
                continue
            if local is not None:
                stats["duplicates"] += 1
                continue
            payload = info["payload"] or ""
            decoded = payments.payload_decode(payload)
            package = (payments.find_package(cfg.stars_packages,
                                             decoded["messages"])
                       if decoded else None)
            valid = bool(decoded and package and package.stars == decoded["stars"]
                         and decoded["stars"] == info["amount"]
                         and decoded["user_id"] == info["user_id"])
            if not valid:
                await _journal(
                    db, info["user_id"], "payment_rejected",
                    f"ledger: {info['amount']} stars, payload={payload!r}, "
                    f"charge={info['charge']}")
                await _alert_issue(
                    alert_service, info["user_id"], "ledger_unmatched", info["amount"], 0,
                    info["charge"],
                    diagnostics=f"user_id: {info['user_id']}\n"
                                f"charge: {info['charge']}\n"
                                f"amount: {info['amount']}\n"
                                f"payload: {payload!r}\n"
                                f"reason: платёж есть в журнале Telegram, но "
                                f"не сходится с каталогом")
                stats["unmatched"] += 1
                continue
            result = await credit(
                alert_service, bot, db, cfg, user_id=info["user_id"],
                messages=package.messages, stars=package.stars,
                charge_id=info["charge"], payload=payload,
                username=info["username"], source="ledger")
            if result == "credited":
                stats["credited"] += 1
                # The update stream never told him (that is why this pass ran):
                # the receipt is the pass's job.
                await _tell_buyer(
                    db, bot, info["user_id"], "pay.paid",
                    stars=package.stars, messages=package.messages,
                    left=await _messages_left(db, info["user_id"]))
            elif result == "refunded":
                stats["refunded"] += 1
                await _tell_buyer(db, bot, info["user_id"],
                                  "pay.refunded_blocked")
            elif result == "refund_failed":
                # The Stars could not be handed back automatically: the buyer
                # must be pointed at /paysupport, as in the update path.
                stats["unmatched"] += 1
                await _tell_buyer(db, bot, info["user_id"], "pay.refund_failed")
            elif result == "duplicate":
                stats["duplicates"] += 1
            else:
                stats["unmatched"] += 1
        if len(transactions) < page_limit:
            return stats
        offset += len(transactions)
    await _alert_issue(
        alert_service, None, "ledger_truncated", 0, 0, "",
        diagnostics=f"просмотрено страниц: {stats['pages']} по {page_limit}; "
                    f"журнал Telegram длиннее — сверка не дошла до новых "
                    f"операций, нужен другой способ выборки")
    return stats