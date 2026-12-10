"""Letters to chat admins: the queue, the pace, and the answers.

Why this module exists
----------------------
Asking a chat's admin for permission is the part of the campaign no automation
touched: the owner wrote every letter by hand, one at a time, in his own
Telegram client. Two things made that unworkable (19.11.2026):

* the owner cannot READ the campaign account's private messages at all — one
  live session per account, and it lives in this service — so an answer simply
  sat unread in a dialog nobody could open;
* five letters in one evening from the personal account earned a 24 h mute «за
  жалобу»: a cold message to a stranger is itself a spam signal, and the
  personal account must not carry that risk.

So the ledger and the sending moved here:

* `outreach_contacts` (service/db.py) — one card per person and chat: the role,
  the state of the negotiation, which account wrote, when he answered;
* `outreach_letters` — the queue of texts and the log of what went out;
* this module — one letter at a time, from the CAMPAIGN account, with a daily
  cap and a pause between two letters, a flood pause that is honoured, and an
  answer that is forwarded back into the ops channel («Письма»).

The text is never composed here. Words belong to the owner (`tools/letters.py`
puts them in the queue); this module only decides WHEN and FROM WHICH account,
and remembers what happened.

A letter is a private message, not a post: the caps are per SENDER account,
because Telegram's limits are, and the campaign account is disposable in a way
the owner's own account is not.
"""

from __future__ import annotations

import html
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from telethon import errors

from service import i18n, ops
from service.log import ev

# Where the flood pause is stored: a letter that hit `FLOOD_WAIT` waits it out
# instead of retrying, and the pause must survive a restart.
PAUSE_KEY = "letters.pause_until"
# The MSK day of the last digest, so it is sent once a day, not once a pass.
DIGEST_KEY = "letters.digest_day"
# The state the last digest described: an unchanged picture with nothing
# waiting for the owner is not news, and repeating it every morning turned the
# «Письма» topic into noise (owner's complaint, 26.11.2026).
DIGEST_STATE_KEY = "letters.digest_state"

# The hour (MSK) after which the daily digest is allowed to go out.
DIGEST_HOUR = 9

# Even when nothing moves, the ledger says one word about itself this often:
# silence for ever would hide a dead pipeline just as well as noise hid a live
# one.
DIGEST_QUIET_DAYS = 7

# A chat whose `fit_note` mentions one of these is not offered for a letter:
# the model saw the chat vote against digests or ban bots outright, and asking
# anyway is how an account gets reported.
RISK_MARKERS = (
    "боты запрещены", "запрещены боты", "ботов запрещено", "no bots",
    "против сводок", "против рассылки", "голосовали против",
    "голосование против", "не нужны сводки", "не приветствуются сводки",
)

# The statuses that close a chat for further letters: either the person said
# something final, or writing to him again is pointless.
CLOSED_STATUSES = ("sent", "replied", "referred", "refused", "avoid",
                   "blocked", "wrong")

# Telegram's own refusals that mean «this person cannot be written to»: a
# block, a privacy setting, a dead account. None of them is retryable.
BLOCKING_ERRORS = (
    errors.UserIsBlockedError,
    errors.UserPrivacyRestrictedError,
    errors.UserNotMutualContactError,
    errors.InputUserDeactivatedError,
    errors.UserDeactivatedError,
    errors.UserDeactivatedBanError,
)


def now_utc() -> datetime:
    """The clock of every comparison in this module (`service/db.py` format)."""
    return datetime.now(timezone.utc).replace(microsecond=0)


def stamp(moment: Optional[datetime] = None) -> str:
    """`_utcnow_iso` shape: seconds, `+00:00`, comparable as text."""
    return (moment or now_utc()).isoformat()


def parse_stamp(value) -> Optional[datetime]:
    """A stored stamp as an aware UTC datetime (naive ones are read as UTC)."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def msk_day(moment: Optional[datetime] = None) -> str:
    """The MSK calendar day: one digest per day, on the owner's clock."""
    local = (moment or now_utc()).astimezone(timezone(timedelta(hours=3)))
    return local.strftime("%Y-%m-%d")


def msk_hour(moment: Optional[datetime] = None) -> int:
    return (moment or now_utc()).astimezone(
        timezone(timedelta(hours=3))).hour


def can_send(cfg, sent_in_day: int, last_sent) -> tuple:
    """`(allowed, why)` for one more letter from this account.

    Split out of the sending pass so the rule is testable without Telegram:
    the daily cap and the pause between two letters are the whole protection,
    and an off-by-one here is a burst nobody notices until the account is
    restricted.
    """
    if sent_in_day >= max(1, int(cfg.letters_per_day)):
        return False, "daily cap"
    last = parse_stamp(last_sent)
    if last is not None:
        gap = float(cfg.letters_gap_sec or 0)
        if gap > 0 and (now_utc() - last).total_seconds() < gap:
            return False, "pause between letters"
    return True, ""


def classify(exc: BaseException) -> tuple:
    """`(kind, label)` for a failed send: what to do, and what to call it.

    `kind` is one of:
      * `wait`    — a flood pause: the letter waits, the account pauses;
      * `blocked` — nobody can be written to: the card is closed for good;
      * `retry`   — a temporary failure: the letter is retried later.
    """
    if isinstance(exc, errors.FloodWaitError):
        seconds = int(getattr(exc, "seconds", 0) or 0)
        return "wait", f"flood {seconds}s"
    if isinstance(exc, errors.PeerFloodError):
        return "wait", "peer flood"
    if isinstance(exc, errors.FloodError):
        return "wait", "flood"
    if isinstance(exc, BLOCKING_ERRORS):
        return "blocked", type(exc).__name__
    if isinstance(exc, ValueError):
        # Telethon raises this when a username resolves to nothing.
        return "blocked", "entity_not_found"
    text = str(getattr(exc, "message", "") or exc or "")
    if "USERNAME_NOT_OCCUPIED" in text.upper():
        return "blocked", "entity_not_found"
    return "retry", type(exc).__name__


async def pause_for(db, seconds: float, reason: str = "") -> None:
    """Stops the letters until `seconds` from now (a flood refuses them)."""
    until = now_utc() + timedelta(seconds=max(60, min(seconds, 86400)))
    await db.set_setting(PAUSE_KEY, until.isoformat())
    ev(f"letters: paused until {until.isoformat()} ({reason or '-'})")


async def paused(db) -> bool:
    until = parse_stamp(await db.get_setting(PAUSE_KEY, ""))
    return until is not None and now_utc() < until


async def resume(db) -> None:
    await db.set_setting(PAUSE_KEY, "")


async def candidates(cfg, db, limit: int = 5,
                     purpose: str = "return") -> list:
    """`[{"to", "ref", "title", "fit_score", "id"}]`, the best fit first.

    `to` is the PERSON to write to, not the chat's first admin: after «это
    решает владелец» the chat stays open and the letter goes to the owner.

    TWO kinds of letter, and the default is the narrow one (owner's rule,
    21.11.2026):

    * `return` — the chat stopped accepting our posts (`publish_state`), so
      there is nothing to lose: the letter asks whether we may come back. That
      is what the list offers, and the only case where asking is free.
    * `deal` — a placement or partnership offer. It may go to a chat that
      publishes fine, because the goal is not permission but money: admins get
      such offers every day, so the message is expected rather than odd.

    A cold first-touch letter to a working chat is NOT offered any more. It
    opened nothing (publishing never required consent) while it forced a
    decision the admin would otherwise never make — and the ask, not the post,
    is the message that gets reported.

    A chat qualifies for either list when nobody has said no, its digest fit is
    good enough, an admin username is known and no letter to that chat is
    already under way. Chats the owner took for himself (`detached`) are not
    here at all: he posts them by hand.
    """
    if purpose not in ("return", "deal"):
        raise ValueError(f"unknown letter purpose: {purpose!r}")
    targets = await db.list_outreach_targets(owner_id=cfg.outreach_owner_id)
    contacts = await db.list_outreach_contacts(owner_id=cfg.outreach_owner_id)
    blocked = await db.blocked_outreach_refs(cfg.outreach_owner_id)
    by_chat: dict = {}
    for row in contacts:
        by_chat.setdefault(str(row["chat_ref"] or "").lower(), []).append(row)
    result = []
    for target in targets:
        if target["join_state"] != "joined":
            continue
        if (target["consent"] or "") not in ("", "asked"):
            continue
        # `return` needs a chat that cannot be posted into; `deal` the rest.
        if (str(target["ref"] or "").lower() in blocked) != (purpose == "return"):
            continue
        # A scored chat must clear the bar; an UNSCORED one may go when the
        # probe already called it a conversation — «no score yet» (the model
        # answered out of format) is not the same as «a board».
        if target["fit_score"] is None:
            if target["probe_verdict"] != "conversation":
                continue
        elif int(target["fit_score"]) < int(cfg.letters_min_score):
            continue
        note = (target["fit_note"] or "").lower()
        if any(marker in note for marker in RISK_MARKERS):
            continue
        cards = by_chat.get(str(target["ref"] or "").lower(), [])
        # A chat whose conversation is over stays closed UNLESS someone new is
        # waiting there: an answer «это решает владелец» (referred) does not
        # close the chat, it moves the letter to another person.
        open_cards = [row for row in cards if row["status"] in ("new", "silent")]
        if not open_cards and any(row["status"] in CLOSED_STATUSES
                                  for row in cards):
            continue
        to = open_cards[0]["username"] if open_cards else target["admin_contact"]
        if not (to or "").strip():
            continue
        result.append({"to": to, "ref": target["ref"],
                       "title": target["title"], "fit_score": target["fit_score"],
                       "id": target["id"]})
    result.sort(key=lambda row: (-(row["fit_score"] or 0), row["id"]))
    return result[:max(1, int(limit))]


def _purpose(letter) -> str:
    """`return` or `deal`; an old row (or a plain dict in tests) is `return`."""
    try:
        return str(letter["purpose"] or "return")
    except (IndexError, KeyError, TypeError):
        return "return"


async def publishes_fine(db, cfg, ref: str) -> bool:
    """True when the campaign already posts into this chat without a conflict.

    Only such a chat is frozen for cold letters. A chat that stopped accepting
    posts is NOT «fine» — asking its admin is the one case where a letter has
    nothing to lose, and it is what `candidates(purpose="return")` offers. A
    person met outside the plan (a referral, an address given by hand) has no
    campaign chat at all: nothing to protect, nothing to freeze.
    """
    if not ref:
        return False
    owner = cfg.outreach_owner_id
    if ref in await db.blocked_outreach_refs(owner):
        return False
    for target in await db.list_outreach_targets(owner_id=owner):
        if str(target["ref"] or "").lower() == ref:
            return target["join_state"] == "joined"
    return False


async def send_one(ops_channel, cfg, db, readers) -> Optional[dict]:
    """Sends at most one queued letter; returns a short outcome for the log.

    `None` means «nothing to do» — a letter was not due, the cap was reached,
    or the queue is empty. The campaign account is the sender by definition
    (`cfg.outreach_owner_id`); the personal admin account is never used here,
    because a cold message must not burn the account the owner lives in.
    """
    if not cfg.letters_enabled:
        return None
    if await paused(db):
        return None
    # Imported here, not at module level: `service.engine` pulls the analysis
    # core (`main`), which reads the secret env file at import. The queue tool
    # must work without that file — it never sends anything.
    from service import engine
    account = engine.reader_key(cfg, cfg.outreach_owner_id)
    campaign = getattr(cfg, "campaign_keys", ()) or ("guest",)
    if account not in campaign:
        # Letters go out from a CAMPAIGN account (`BOT_OUTREACH_OWNER_ID`).
        # If the id ever resolves to the owner's personal account or to the
        # guest reader, sending would burn the account the owner lives in or the
        # one that must stay clean — so the letters stop instead of guessing.
        ev(f"letters: campaign account resolves to {account!r}, which is not "
           f"a campaign account ({', '.join(campaign)}) — nothing sent")
        return None
    client = readers.get(account)
    if client is None:
        ev(f"letters: no reader for account {account!r}, nothing sent")
        return None

    day_ago = stamp(now_utc() - timedelta(hours=24))
    sent_today = await db.letters_sent_since(day_ago, account)
    allowed, why = can_send(cfg, sent_today,
                            await db.last_letter_sent_at(account))
    if not allowed:
        return {"sent": 0, "reason": why}

    letter = await db.next_letter(stamp())
    if letter is None:
        return None
    username = letter["to_username"]
    ref = str(letter["to_chat_ref"] or "").lower()
    # The freeze (owner's rule, 21.11.2026): a cold first-touch letter into a
    # chat that already publishes fine is not sent. It asks for a permission
    # nobody needed, it forces a decision the admin would otherwise never make,
    # and it is the message most likely to be reported. Only a `deal` letter
    # (a placement or partnership offer) may go there.
    if _purpose(letter) != "deal" and await publishes_fine(db, cfg, ref):
        await db.set_letter_result(
            letter["id"], "cancelled",
            error="в чате и так выходят сводки: холодные письма заморожены")
        await ops_channel.send(
            "letters",
            ops.account_text(
                cfg, account,
                f"⏸ Письмо для {html.escape(username)} не отправлено: в чате и "
                f"так выходят сводки. Просить там разрешение — лишний повод "
                f"для жалобы; письмо уместно только как предложение "
                f"размещения."))
        ev(f"letters: cancelled to={username} chat={ref or '-'}: publishes fine")
        return {"sent": 0, "reason": "chat publishes"}
    try:
        entity = await client.get_entity(username)
        message = await client.send_message(entity, letter["body"])
        message_id = getattr(message, "id", None)
    except Exception as exc:
        kind, label = classify(exc)
        if kind == "wait":
            seconds = int(getattr(exc, "seconds", 0) or 0) or 3600
            await pause_for(db, seconds, label)
            await ops_channel.send("letters",
                           ops.account_text(
                               cfg, account,
                               f"⏸ Письма на паузе: {html.escape(label)}. "
                               f"Письмо для {html.escape(username)} осталось "
                               f"в очереди."))
            return {"sent": 0, "reason": label}
        if kind == "blocked":
            await db.set_contact_status(letter["contact_id"], "blocked",
                                        note=f"отправка невозможна: {label}")
            await db.set_letter_result(letter["id"], "failed",
                                       error=label, attempt=True)
            await ops_channel.send("letters",
                           ops.account_text(
                               cfg, account,
                               f"⛔ {html.escape(username)}: написать нельзя "
                               f"({html.escape(label)}). Карточка закрыта."))
            ev(f"letters: blocked contact={username} ({label})")
            return {"sent": 0, "reason": label}

        attempts = int(letter["attempts"] or 0) + 1
        final = attempts >= max(1, int(cfg.letters_max_attempts))
        await db.set_letter_result(
            letter["id"], "failed" if final else "queued", error=label,
            attempt=True,
            due_at=None if final else stamp(now_utc() + timedelta(hours=1)))
        if final:
            await db.set_contact_status(
                letter["contact_id"], "blocked",
                note=f"письмо не ушло: {label}")
            await ops_channel.send("letters",
                           ops.account_text(
                               cfg, account,
                               f"⛔ {html.escape(username)}: письмо не ушло "
                               f"({html.escape(label)}), попытки кончились."))
        ev(f"letters: send failed to={username} kind={kind} "
           f"attempt={attempts} final={final} ({label})")
        return {"sent": 0, "reason": label}

    await db.set_letter_result(letter["id"], "sent", message_id=message_id)
    await db.mark_contact_out(letter["contact_id"], message_id)
    chat = letter["to_chat_ref"] or ""
    await ops_channel.send("letters",
                   ops.account_text(
                       cfg, account,
                       f"📤 Письмо ушло: {html.escape(username)}"
                       + (f" — {html.escape(chat)}" if chat else "")
                       + f". Ждём ответа."))
    ev(f"letters: sent to={username} chat={chat or '-'} id={message_id}")
    return {"sent": 1, "to": username, "chat": chat}


def review_kb(letter_id: int, lang: str):
    """The two buttons under a draft: send it, or drop it."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    # «Поправить» sits next to «Отправить»: the draft is the owner's text, and
    # an agent's wording is rarely his first choice. «Удалить» keeps its own
    # row — a destructive button should not sit under a thumb aiming at Send.
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=i18n.text(lang, "letter.review_ok"),
                              callback_data=f"lt:ok:{int(letter_id)}"),
         InlineKeyboardButton(text=i18n.text(lang, "letter.edit"),
                              callback_data=f"lt:edit:{int(letter_id)}")],
        [InlineKeyboardButton(text=i18n.text(lang, "letter.review_no"),
                              callback_data=f"lt:no:{int(letter_id)}")],
    ])


def review_text(lang: str, letter) -> str:
    """The draft as the owner reads it: whom, where, and the exact words.

    The purpose is part of the card because it decides whether the letter may
    go out at all: a `return` letter to a chat that publishes fine is cancelled
    by the send pass (`send_one`), a `deal` one is not. Reading it here saves a
    puzzling «не отправлено» later.
    """
    body = (letter["body"] or "").strip()
    if len(body) > 3500:
        body = body[:3500] + "…"
    return i18n.text(lang, "letter.review",
                     to=letter["to_username"],
                     chat=letter["to_chat_ref"] or "—",
                     purpose=i18n.text(lang, f"letter.purpose_{_purpose(letter)}"),
                     body=html.escape(body))


async def drafts_tick(cfg, db, bot, admin_ids=(), limit: int = 3) -> int:
    """Shows new drafts to the owner; nothing leaves the account without him.

    A letter is written by an agent but sent from the owner's own account, so
    the words are his responsibility: the draft arrives in his DM with the
    exact text and two buttons. «Отправить» puts it in the queue, «Удалить»
    cancels it. A draft nobody could be told about stays unnotified and is
    retried on the next pass.
    """
    if not cfg.letters_enabled or bot is None:
        return 0
    shown = 0
    for letter in await db.drafts_due(limit=limit):
        delivered = False
        for admin_id in sorted(admin_ids or ()):
            lang = await i18n.lang_for_user(db, int(admin_id))
            try:
                await bot.send_message(
                    int(admin_id), review_text(lang, letter),
                    parse_mode="HTML",
                    reply_markup=review_kb(letter["id"], lang))
                delivered = True
            except Exception as exc:
                ev(f"letters: draft notice to {admin_id} failed "
                   f"({type(exc).__name__})")
        if delivered:
            await db.mark_letter_notified(letter["id"])
            shown += 1
    return shown


async def tick(ops_channel, cfg, db, readers, limit: int = 1) -> dict:
    """One sending pass: at most `limit` letters, respecting the pace."""
    if not cfg.letters_enabled:
        return {"sent": 0, "reason": "off"}
    total = 0
    reason = ""
    for _ in range(max(1, int(limit))):
        outcome = await send_one(ops_channel, cfg, db, readers)
        if not outcome or not outcome.get("sent"):
            reason = (outcome or {}).get("reason", "")
            break
        total += 1
    return {"sent": total, "reason": reason}


async def _forward(ops_channel, cfg, contact, bot, admin_ids, text: str) -> bool:
    """Puts one answer in front of the owner: the ops topic, else his DM.

    The message carries the account the answer belongs to as its first line
    (`ops.account_text`): the ledger is written from more than one account, and
    an answer without a name is a puzzle.
    """
    name = contact["username"]
    where = contact["chat_ref"] or contact["title"] or ""
    body = ops.account_text(
        cfg, contact["account"] or "guest",
        f"💬 Ответ от {html.escape(name)}"
        + (f" — {html.escape(str(where))}" if where else "")
        + f"\n\n{html.escape(text)}")
    if await ops_channel.send("letters", body, parse_mode="HTML"):
        return True
    if bot is None:
        return False
    delivered = False
    for admin_id in sorted(admin_ids or ()):
        try:
            await bot.send_message(admin_id, body, parse_mode="HTML")
            delivered = True
        except Exception as exc:
            ev(f"letters: reply forward failed ({type(exc).__name__})")
    return delivered


async def replies_tick(ops_channel, cfg, db, readers, bot=None, admin_ids=(),
                       limit: int = 20) -> dict:
    """Looks for answers to the letters that went out, and moves the cards.

    The owner cannot open the campaign account's dialogs (one live session per
    account), so an answer has to be carried to him: the text goes into the ops
    topic «Письма». Only messages NEWER than our own letter are taken
    (`min_id`), so the log never repeats an old conversation.
    """
    if not cfg.letters_enabled:
        return {"replies": 0}
    found = 0
    silenced = 0
    for contact in await db.contacts_for_reply_check(limit=limit):
        client = readers.get(contact["account"] or "guest")
        if client is None:
            continue
        last_out = parse_stamp(contact["last_out_at"])
        if last_out and (now_utc() - last_out).days >= int(
                cfg.letters_silence_days or 7) and contact["status"] == "sent":
            await db.set_contact_status(contact["id"], "silent",
                                        note="ответа нет")
            silenced += 1
            continue
        floor = contact["last_in_id"] or contact["last_out_id"] or 0
        # A letter that went out by hand has no message id (the owner wrote it
        # in his own client). Then the send stamp is the floor: an answer is a
        # message NEWER than it, not the whole old conversation.
        cutoff = None if floor else parse_stamp(
            contact["last_in_at"] or contact["last_out_at"])
        try:
            entity = await client.get_entity(contact["username"])
            messages = await client.get_messages(entity, limit=20,
                                                 min_id=int(floor))
        except Exception as exc:
            kind, label = classify(exc)
            if kind == "blocked":
                await db.set_contact_status(contact["id"], "blocked",
                                            note=f"переписка закрыта: {label}")
                ev(f"letters: contact {contact['username']} is blocked "
                   f"({label})")
            continue
        incoming = [m for m in (messages or [])
                    if not getattr(m, "out", False)
                    and (cutoff is None
                         or (getattr(m, "date", None) or cutoff) > cutoff)]
        if not incoming:
            continue
        incoming.sort(key=lambda m: (getattr(m, "id", 0) or 0))
        last = incoming[-1]
        text = (getattr(last, "message", None) or "").strip()
        if not text:
            text = "«сообщение без текста: фото, файл или стикер»"
        if await _forward(ops_channel, cfg, contact, bot, admin_ids, text[:1500]):
            await db.mark_contact_in(contact["id"], getattr(last, "id", None))
            found += 1
            ev(f"letters: reply from={contact['username']} "
               f"chat={contact['chat_ref'] or '-'}")
    return {"replies": found, "silent": silenced}


def _days_since(older: str, newer: str) -> int:
    """Whole days between two ISO dates; 999 when one cannot be read."""
    try:
        return (date.fromisoformat(newer) - date.fromisoformat(older)).days
    except (TypeError, ValueError):
        return 999


async def digest_tick(ops_channel, cfg, db, bot=None, admin_ids=()) -> bool:
    """One morning summary of the negotiations, once per MSK day.

    Sent only when it has something to say: a draft waits for the owner, a
    letter is queued, or the picture changed since the last digest. An
    unchanged state repeats itself without asking anything, and a daily copy
    of it is noise (owner's complaint, 26.11.2026). A week of total silence
    still gets one short line, so a dead pipeline cannot hide behind the
    quiet.
    """
    if not cfg.letters_enabled:
        return False
    today = msk_day()
    if await db.get_setting(DIGEST_KEY, "") == today:
        return False
    if msk_hour() < DIGEST_HOUR:
        return False
    counts = await db.contact_counts(cfg.outreach_owner_id)
    queue = await db.letter_counts()
    state = "|".join([f"d={int(queue.get('draft', 0))}",
                      f"q={int(queue.get('queued', 0))}"]
                     + [f"{key}={int(counts.get(key, 0))}"
                        for key in sorted(counts)])
    # Only a DRAFT waits for the owner; a queued letter is the service's own
    # work and leaves by itself, so it is a change of picture at most.
    if (int(queue.get("draft", 0)) <= 0
            and state == await db.get_setting(DIGEST_STATE_KEY, "")):
        last_day = await db.get_setting(DIGEST_KEY, "")
        if last_day and _days_since(last_day, today) < DIGEST_QUIET_DAYS:
            return False
    lines = ["<b>📇 Переговоры</b>"]
    order = (("replied", "ответили"), ("sent", "ждём ответа"),
             ("referred", "перенаправили"), ("refused", "отказали"),
             ("blocked", "не написать"), ("wrong", "не тот адресат"),
             ("silent", "молчат"), ("new", "новые"))
    parts = [f"{label} {int(counts.get(key, 0))}"
             for key, label in order if counts.get(key)]
    lines.append("Состояние: " + (", ".join(parts) if parts else "пусто"))
    # No «whom to write next» list: a list of candidates read as a to-do list
    # and pushed the owner to write to chats that publish fine (21.11.2026).
    # What he needs here is only what waits for HIM.
    drafts = int(queue.get("draft", 0))
    queued = int(queue.get("queued", 0))
    lines.append(f"Черновики на ваше решение: {drafts} · в очереди: {queued}")
    silent = int(counts.get("silent", 0))
    if silent:
        lines.append(f"Без ответа дольше {int(cfg.letters_silence_days)} дней: "
                     f"{silent}")
    accounts = await db.contact_accounts(cfg.outreach_owner_id)
    if not accounts:
        # An empty ledger still names the account that would write, so the
        # header is never a bare «?».
        from service import engine
        accounts = [engine.reader_key(cfg, cfg.outreach_owner_id)]
    digest_text = ops.account_text(cfg, accounts, "\n".join(lines))
    delivered = await ops_channel.send("letters", digest_text, parse_mode="HTML")
    if not delivered and bot is not None:
        for admin_id in sorted(admin_ids or ()):
            try:
                await bot.send_message(admin_id, digest_text,
                                       parse_mode="HTML")
                delivered = True
            except Exception:
                pass
    if delivered:
        # Both keys, and both paths: a digest carried by the DM fallback used to
        # leave the day unmarked and repeated every pass of the loop.
        await db.set_setting(DIGEST_KEY, today)
        await db.set_setting(DIGEST_STATE_KEY, state)
    return delivered


async def seed_contacts(cfg, db) -> int:
    """Fills the ledger from what the campaign already knows about admins.

    Idempotent: an existing card keeps its status and its answer, only empty
    fields are filled. Gate bots are deliberately NOT cards — they are not
    people, and a card would put a robot in the «whom to write» list.
    """
    added = 0
    for target in await db.list_outreach_targets(owner_id=cfg.outreach_owner_id):
        contact = (target["admin_contact"] or "").strip()
        if not contact:
            continue
        await db.upsert_outreach_contact(
            int(target["owner_id"]), contact, chat_ref=target["ref"],
            title=target["title"], role="admin")
        added += 1
    return added
