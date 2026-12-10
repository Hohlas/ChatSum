"""Share verification: an inline/forwarded copy of a digest into its own chat.

Extracted from `service.ui` (step 5): the reader-side scan that confirms the
copy, the pending-refund re-check and its notices. Re-imported by `service.ui`,
so callers are unchanged.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from service import engine, i18n, runner
from service.log import ev
from service.records import _rec
from service.digest import (SHARE_PREFIX_CHARS, _summary_markers,  # noqa: F401
                            _document_name, _header_html, _digest_title,
                            _copy_of, _is_command_hint, _collect_rich_text,
                            _rich_plain, _matches_summary, _summary_id_of_result,
                            _squeeze, _iso_utc)
from service.htmlsafe import escape_html


SHARE_VERIFY_BATCHES = (10, 20, 40)
SHARE_RECHECK_RETRY_MINUTES = 60
SHARE_RECHECK_GIVE_UP_HOURS = 1
SHARE_RECHECK_BATCH = 50


async def _verify_forward(reader, chat_id: int, owner_id: int,
                          payload: dict,
                          steps=SHARE_VERIFY_BATCHES,
                          bot_id: int = 0,
                          ours=None) -> tuple:
    """`(ok | not_found | unavailable, message_id)` — did the digest reach its chat?

    Reads the summary's chat with the reader account (it is a member there by
    definition — it made the summary) and looks for a message that is the
    OWNER'S OWN share. The chat id comes from the summary row, never from the
    caller: a share into any other chat is not found and is not paid — the
    owner's rule «цитирование строго в исходный чат».

    A share is recognised by what Telegram recorded, in two shapes:

    * **inline** (`via_bot_id` = our bot) — the message was sent through the
      bot's inline mode, and the inline catalog holds the owner's own digests
      (`db.list_inline_summaries`) plus the ready COMMANDS the panel shows
      (`_inline_command_hints`). No text is compared here: the content is
      guaranteed by what the bot offered — and a command hint is excluded by
      `_is_command_hint`, so the digest list stays the only payable content.
    * **forward** (`fwd_from` points at the bot) — the owner forwarded a message
      from the DM with the bot. A forward can carry anything the bot ever sent
      (a menu, a notice), so here the digest's OPENING must be present as well
      (`_copy_of`). This is the only place text is compared, and it is limited
      to `SHARE_PREFIX_CHARS` characters read from the payload.

    Messages the SERVICE published into this chat are skipped (`ours`, see
    `db.publication_msg_ids`): our own post goes out from the reading account —
    which is the owner's own account for his chats — and carries the bot's id
    exactly as a share does, so without this set the refund would fire for a
    post the owner did not make (found live on 24.11.2026, after the reserve
    inline route made that shape common).

    The sender must be the owner in both cases: a digest someone else shared
    into the chat must not pay the owner back. `from_id` is the sender of the
    message as Telegram recorded it; a channel post made «as the channel» has no
    user sender, so a share into a channel this way is not counted.

    The window grows: the newest 10 messages, then 20, then 40. Each step reads
    only what the previous one did not (Telethon's `max_id` walks into the past).

    A chat the account cannot read (kicked, gone) is `unavailable`, not
    `not_found`: a network or access failure must not be reported as «вы не
    отправляли».

    The second element is the id of the message that proved the share (0 when
    the verdict is not `ok`). The refund remembers it: an hour later the delayed
    re-check (`recheck_shares`) looks at that very message, and a chat id is not
    enough — the chat holds other people's messages too.
    """
    # An inline mark needs no text at all, so an empty opening (a digest that
    # went out as a document, say) must not stop the check: it only means the
    # forward branch has nothing to compare.
    links, opening, names = _summary_markers(payload)
    bot_id = int(bot_id or 0)
    ours = set(int(value) for value in (ours or ()) if str(value).isdigit())
    if not bot_id:
        # Without the bot's own id the provenance cannot be read at all: say so
        # in the log instead of quietly refusing every share.
        ev("share verify: bot id is unknown — the share cannot be confirmed")
    try:
        entity = await engine.resolve_by_id(chat_id, reader)
    except Exception as exc:
        ev(f"share verify read failed chat_id={chat_id}: {type(exc).__name__}")
        return "unavailable", 0
    seen = 0
    oldest = None
    # Counters for the log: they tell a later refusal apart («the copy is not in
    # the window» from «the copy is there but is not the owner's share»).
    # Numbers only — never message text.
    mine = via_hits = fwd_hits = copies = skipped = hints = 0
    for target in steps:
        need = int(target) - seen
        if need <= 0:
            continue
        try:
            # Telethon's own arithmetic breaks on `max_id=None`
            # (`offset_id = max(offset_id, max_id)`), so the first batch is read
            # without the argument at all: it is the newest messages anyway.
            read = {"limit": need}
            if oldest:
                read["max_id"] = int(oldest)
            messages = list(await reader.get_messages(entity, **read) or ())
        except Exception as exc:
            ev(f"share verify read failed chat_id={chat_id} "
               f"step={target}: {type(exc).__name__}")
            return "unavailable", 0
        for message in messages:
            message_id = int(getattr(message, "id", 0) or 0)
            if message_id in ours:
                # OUR OWN publication: the account sent it, the bot id sits in
                # it, the title matches — everything a share needs. It pays
                # nobody.
                skipped += 1
                continue
            sender = getattr(getattr(message, "from_id", None), "user_id", None)
            from_owner = sender is not None and int(sender) == int(owner_id)
            via = int(getattr(message, "via_bot_id", 0) or 0)
            fwd = getattr(getattr(message, "fwd_from", None), "from_id", None)
            fwd_id = int(getattr(fwd, "user_id", 0) or 0)
            if from_owner:
                mine += 1
            if bot_id and via == bot_id:
                via_hits += 1
            if bot_id and fwd_id == bot_id:
                fwd_hits += 1
            if not from_owner:
                continue        # someone else's share pays nobody
            if bot_id and via == bot_id:
                body = (getattr(message, "message", None)
                        or getattr(message, "text", None) or "")
                if _is_command_hint(body):
                    # A ready command from the panel, not a digest: the bot
                    # offers those too, so the mark alone no longer proves a
                    # share. It must not pay a refund.
                    hints += 1
                    continue
                # an inline send of one of the owner's digests
                return "ok", message_id
            if bot_id and fwd_id == bot_id and _copy_of(message, links, opening,
                                                        names):
                # a forwarded digest: its marker is present
                return "ok", message_id
            if _copy_of(message, links, opening, names):
                copies += 1
        seen += len(messages)
        if len(messages) < need:
            break            # the history ended: a wider window has nothing new
        oldest = int(getattr(messages[-1], "id", 0) or 0) or None
        if oldest is None:
            break
    ev(f"share verify miss chat_id={chat_id} owner_id={owner_id} read={seen} "
       f"mine={mine} copies={copies} via_bot={via_hits} fwd_bot={fwd_hits} "
       f"hints={hints} ours={skipped} bot_id={bot_id}")
    return "not_found", 0


async def _copy_alive(reader, chat_id: int, msg_id: int) -> Optional[bool]:
    """True / False / None — is that very message still in the chat?

    One request by id, no history scan. None means «cannot tell» (no id, no
    access to the chat, a failed request): a revocation is never decided on it.

    Deletion leaves no trace Telegram would tell the bot about — no service
    update, no counter — so a stored id that no longer resolves IS the signal.
    Which is also why an edited digest is not a deletion: it is still there.
    """
    if not msg_id:
        return None
    try:
        entity = await engine.resolve_by_id(chat_id, reader)
        found = await reader.get_messages(entity, ids=[int(msg_id)])
    except Exception as exc:
        ev(f"share recheck read failed chat_id={chat_id} "
           f"msg_id={msg_id}: {type(exc).__name__}")
        return None
    return any(message is not None for message in (found or ()))


def _share_chat_name(row) -> str:
    """How the notice names the chat: its title, else its id."""
    try:
        payload = runner.payload_from_row(row) or {}
    except Exception:
        payload = {}
    return str(payload.get("chat_name") or "").strip()


async def recheck_shares(cfg, db, readers, bot, now=None) -> dict:
    """Settles every refund whose hold period is over — pays or refuses it.

    A share is paid when the copy of the digest has SURVIVED the hold period in
    its chat (`BOT_SHARE_HOLD_MINUTES`, a day by default): the point of a share
    is that the chat read the digest, and a copy deleted an hour later spread
    nothing (owner's rule, 24.11.2026). So the refund is not paid at the press
    any more — the press only claims it, and this pass pays out.

    Both share paths are settled the same way, inline included: the claim
    already found the copy in the summary's own chat and stored its id, so the
    update that started it (with nothing but a user and a result id) is not
    needed anymore.

    Rules, in order of importance:

    * a chat that cannot be read is not a deletion — the attempt is repeated
      an hour later, and after that hour the refund is paid without
      proof: money is never refused on a guess;
    * a deleted copy is not the verdict yet — another copy of the same digest
      may have been posted (the old one deleted and the digest shared again),
      so a missing id triggers the full search first;
    * the messages are paid at most once: the credit row is the guard.

    Returns counters for the log line: checked / kept / revoked / retry.
    """
    moment = now or datetime.now(timezone.utc)
    stats = {"checked": 0, "kept": 0, "revoked": 0, "retry": 0}
    rows = await db.due_share_rechecks(_iso_utc(moment),
                                       limit=SHARE_RECHECK_BATCH)
    if not rows:
        return stats

    def _hours_since(stamp) -> float:
        try:
            created = datetime.fromisoformat(str(stamp))
        except (TypeError, ValueError):
            return 0.0
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return (moment - created).total_seconds() / 3600.0

    for row in rows:
        stats["checked"] += 1
        owner_id = int(row["tg_user_id"])
        summary_id = int(row["summary_id"])
        chat_id = int(row["chat_id"] or 0)
        amount = int(row["amount"] or 0)
        # A row written by the PREVIOUS rule (refund paid at the press, `state`
        # pending) already returned its money: paying it again would refund the
        # same share twice. Such a row is only settled, never paid.
        paid_before = int(row["refunded"] or 0)
        source = str(row["source"] or "?")

        async def _pay(note: str = "", msg_id: Optional[int] = None) -> None:
            """The copy held (or could not be checked): the messages come back."""
            if paid_before > 0:
                await db.settle_share_bonus(
                    int(row["id"]), "kept", checked_at=_iso_utc(moment),
                    msg_id=msg_id, detail=f"already paid {paid_before}")
                stats["kept"] += 1
                return
            taken = await db.refund_messages(owner_id, amount)
            await db.set_share_refunded(owner_id, summary_id, taken)
            await db.settle_share_bonus(
                int(row["id"]), "kept", checked_at=_iso_utc(moment),
                msg_id=msg_id,
                detail=f"+{taken}" + (f" ({note})" if note else ""))
            stats["kept"] += 1
            if taken <= 0:
                # Nothing was spent on that run, so there is nothing to return
                # and nothing to tell: the row is closed quietly.
                return
            await _rec(db, owner_id, "share_refund",
                       f"summary={summary_id} chat={chat_id} "
                       f"+{taken}/{amount} ({source})")
            ev(f"share refund user_id={owner_id} summary={summary_id} "
               f"+{taken}/{amount} source={source}"
               + (f" note={note}" if note else ""))
            await _share_paid_notice(
                db, bot, owner_id,
                await db.get_summary(summary_id, owner_id), taken)

        async def _retry(reason: str) -> None:
            """Cannot decide now: try again, and pay after an hour of failures.

            The hour is counted from the FIRST look: `checked_at` is stamped on
            the first retry, and the due moment stands in for it before that
            (a fresh claim has no `checked_at`). Without this anchor every
            retry would move `recheck_at` forward and the hour would never come.
            """
            anchor = row["checked_at"] or row["recheck_at"] or row["ts"]
            if _hours_since(anchor) >= SHARE_RECHECK_GIVE_UP_HOURS:
                ev(f"share recheck give_up id={row['id']} user={owner_id} "
                   f"chat={chat_id} reason={reason}")
                await _pay(f"unreadable {reason}")
                return
            stats["retry"] += 1
            await db.settle_share_bonus(
                int(row["id"]), "pending",
                checked_at=row["checked_at"] or _iso_utc(moment),
                recheck_at=_iso_utc(moment + timedelta(
                    minutes=SHARE_RECHECK_RETRY_MINUTES)))
            ev(f"share recheck retry id={row['id']} user={owner_id} "
               f"chat={chat_id} reason={reason}")

        if not chat_id or amount <= 0:
            # Nothing to look at and nothing to pay: settle quietly.
            await db.settle_share_bonus(int(row["id"]), "kept",
                                        checked_at=_iso_utc(moment),
                                        detail="nothing to check")
            stats["kept"] += 1
            continue

        reader = (readers or {}).get(engine.reader_key(cfg, owner_id))
        if reader is None:
            await _retry("no_reader")
            continue

        alive = await _copy_alive(reader, chat_id, int(row["msg_id"] or 0))
        if alive is None:
            await _retry("unreadable")
            continue
        if alive:
            await _pay()
            continue

        # The stored copy is gone. It may have been replaced by another one, so
        # the digest gets a last chance to be found in the chat.
        summary = await db.get_summary(summary_id, owner_id)
        payload = runner.payload_from_row(summary) if summary is not None else None
        verdict, new_id = ("not_found", 0)
        if payload is not None:
            verdict, new_id = await _verify_forward(
                reader, chat_id, owner_id, payload,
                bot_id=int(getattr(cfg, "bot_id", 0) or 0),
                ours=await db.publication_msg_ids(owner_id, chat_id))
        if verdict == "unavailable":
            await _retry("verify_unavailable")
            continue
        if verdict == "ok":
            await _pay("new copy", msg_id=new_id)
            continue

        # Nothing is taken back, not even for a row paid under the previous
        # rule: «never charge a share back» is the rule now, and a windfall is
        # cheaper than a debt the user did not choose.
        await db.settle_share_bonus(
            int(row["id"]), "revoked", checked_at=_iso_utc(moment),
            detail="copy gone")
        stats["revoked"] += 1
        await _rec(db, owner_id, "share_revoked",
                   f"summary={summary_id} chat={chat_id} ({source})")
        ev(f"share revoked user_id={owner_id} summary={summary_id} "
           f"chat={chat_id} source={source}")
        await _share_revoked_notice(db, bot, owner_id, summary, amount)
    return stats


async def _share_paid_notice(db, bot, owner_id: int, summary,
                             amount: int) -> None:
    """Tells the user the messages are back, and why they took a day."""
    lang = await i18n.lang_for_user(db, owner_id)
    name = (_share_chat_name(summary)
            or i18n.text(lang, "common.chat_fallback_plain"))
    text = i18n.text(lang, "share.refund_paid",
                     chat=escape_html(name), amount=amount)
    try:
        await bot.send_message(owner_id, text)
    except Exception as exc:
        ev(f"share paid notice failed user_id={owner_id}: "
           f"{type(exc).__name__}")


async def _share_revoked_notice(db, bot, owner_id: int, summary,
                                amount: int) -> None:
    """Tells the user the messages are not coming back, in his own language.

    The wording is neutral on purpose: Telegram does not say WHO deleted the
    message — the owner, a chat moderator or the chat's own anti-spam all leave
    the same trace — so the notice states the consequence without accusing.
    Nothing is charged back: the refund was never paid (owner's rule,
    24.11.2026).
    """
    lang = await i18n.lang_for_user(db, owner_id)
    name = (_share_chat_name(summary)
            or i18n.text(lang, "common.chat_fallback_plain"))
    text = i18n.text(lang, "share.recheck_revoked",
                     chat=escape_html(name), amount=amount)
    try:
        await bot.send_message(owner_id, text)
    except Exception as exc:
        ev(f"share revoked notice failed user_id={owner_id}: "
           f"{type(exc).__name__}")
