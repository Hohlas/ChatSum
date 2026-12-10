"""The «add a chat» flow (from `service.ui`, step 5).

Connecting one chat: parsing the reference, picking and verifying a reader,
resolving the entity, joining, probing membership and ending on the chat card.
Re-exported by `service.ui`, so callers are unchanged.
"""

from __future__ import annotations

import time
from typing import Optional

from aiogram.types import Message

from service import alerts, engine, guest_talk, i18n, ops, refs, runner
from service.htmlsafe import escape_html
from service.i18n import t
from service.log import ev
from service.records import _rec
from service.ui_connect import (_connect_ref, _entity_on_reader,
                                _log_detail, _ms_since, _record_kind,
                                _resolve_shared_chat, _show_summary_menu,
                                GUEST_WHY_KEYS, follow_joined_reader,
                                guest_failure_needs_notice, _join_why,
                                verify_reused_reader)
from service.ui_flow import _join_error, _resolve_error
from service.ui_keyboards import _menu_keyboard, chat_picker_kb


async def _add_chat(ops_channel, alert_service, message: Message, db, cfg, user, readers, raw_ref: str,
                    reader_key: str, title=None, chat_id=None,
                    username=None, reader_only: bool = False, novice: bool = False, *,
                    publish_cache, engine_state=None) -> tuple[Optional[int], bool]:
    """Add a chat to the user's list.

    Returns `(row_id, awaiting_ref)`: the chats row id, or None plus a hint
    whether the add form should stay open (`awaiting_ref`). A failure the user
    can fix by sending another reference — a private chat that needs an invite
    link, an unreadable link, a failed join — keeps the form open, so the fix
    is one message away instead of a walk back through the menu. A dead end
    (no reader account, a private conversation) closes it.

    `reader_only=True` connects the chat for `reader_key` and writes no row
    into anyone's list: this is the admin panel's «чат для гостей», where the
    point is that the shared guest reader is inside the chat, so any guest can
    then add it with the picker button. The answer speaks about that account
    instead of about the caller's chat list.

    Three inputs: a chat_id (+ title and public username) from the native
    picker; a public reference (@username / t.me/name); or an invite link
    (t.me/+hash) for a private chat the reader then joins. On success the
    chat's send menu (periods / history / settings) is opened right away.

    `reader_key` is the requester's reader account (engine.reader_key), not the
    model role: membership belongs to the account that will do the reading.
    """
    reader = readers.get(reader_key) if readers else None

    def join_cap() -> int:
        """The day budget this add spends: a human has the shared reserve.

        A guest spends the shared guest reader's budget; `BOT_GUEST_JOIN_CAP`
        may give that account a separate number, but never «unlimited» — the
        cap is what keeps the account Telegram-bannable, and all guests read
        with it. 0 keeps the common `max + manual bonus`.
        """
        if reader_only or cfg.is_admin(user.id):
            return engine.manual_join_cap(cfg)
        return (int(getattr(cfg, "guest_join_cap", 0) or 0)
                or engine.manual_join_cap(cfg))

    async def serving_reader(entity) -> str:
        """The account that will serve this chat: reuse first, guest reader next.

        A second membership of the same chat is a second footprint in a
        stranger's chat and buys nothing, so an account already inside reads it
        for the guest. The owner's own chats and the panel's «чат для гостей»
        keep the account they were opened with (the owner's copy is published
        with his own account).
        """
        if reader_only or cfg.is_admin(user.id) or readers is None:
            return reader_key
        if readers.get(reader_key) is None:
            return reader_key
        peer = engine.peer_id(entity)
        chosen = await engine.pick_chat_reader(
            cfg, db, peer, reader_key, available=set(readers))
        return await verify_reused_reader(
            db, readers, chosen, reader_key, peer,
            username=(getattr(entity, "username", None) or None),
            title=getattr(entity, "title", None),
            publish_cache=publish_cache)
    ref = refs.parse_chat_ref(raw_ref) if raw_ref else None
    # The key this add is remembered under for the admin panel («куда не
    # удалось вступить гостям»): the public name, the invite, or the id from the
    # picker — the same shapes a chat reference has everywhere else.
    guest_ref = (f"@{ref.value}" if ref is not None and ref.kind == "username"
                 else f"+{ref.value}" if ref is not None
                 else str(chat_id) if chat_id is not None
                 else (raw_ref or "").strip()[:64])

    # One vocabulary for the whole connect path, so «where did it break?» is a
    # grep and not a guess: `connect start` opens the add, `connect step=…`
    # names a sub-step worth counting (resolve tries, the store), and the single
    # `connect done` line says where it ended, why and how long the guest
    # waited. Volume is a few lines per add — this path is the hardest one in
    # the service and the only one analysed by hand afterwards.
    started = time.monotonic()
    mode = "reader_only" if reader_only else "guest_add"
    ref_for_log = _connect_ref(ref, chat_id)
    ev(f"connect start user_id={user.id} reader={reader_key} "
       f"ref={ref_for_log} mode={mode}")

    def finish(step, value, state="-", why=None):
        """Closes one add with the line that answers «at which step»."""
        ev(f"connect done user_id={user.id} reader={reader_key} "
           f"ref={ref_for_log} mode={mode} step={step} state={state} "
           f"why={engine.why_code(why)} ms={_ms_since(started)}")
        return value

    async def record_guest_join(state, reason=None, chat_id=None,
                                username=None, title=None):
        """Remembers this connect for the admin's guest work list.

        The campaign has its own list, and `memberships` cannot answer this
        question: it is keyed by the shared ACCOUNT, so it never says WHICH
        attempt it was. The admin panel's own tool («чат для гостей») is
        recorded too, marked `via='panel'`: a chat the shared reader could not
        be brought into is the owner's to-do whoever pressed, and before
        22.11.2026 that attempt lived only in the answer to the person who
        pressed it. A record that fails must never fail the add itself.
        """
        via = "panel" if reader_only else "guest"
        try:
            previous = await db.upsert_guest_join(
                user.id, reader_key, guest_ref, state, reason=reason,
                chat_id=chat_id, username=username, title=title, via=via)
        except Exception as exc:
            ev(f"connect step=store ok=0 user_id={user.id} "
               f"why=record_failed detail=\"{type(exc).__name__}\"")
            return
        if not guest_failure_needs_notice(state, reason, previous):
            return
        await _notify_guest_failure(reason, title)
        await _alert_join_failure(reason, title, chat_id)

    async def _notify_guest_failure(reason, title):
        """One line into «Гости»: a dead end nobody would notice otherwise.

        The screen already lists every failed attempt, but the owner has to
        open it to see one, and the account that could not get in has no other
        way to reach him. Every wording names BOTH the reason and the account
        that failed — «войти не удалось» without the account leaves the owner
        guessing which of his accounts to fix (owner's request, 24.11.2026).
        Russian on purpose: the ops channel is the operator's, and its topic
        titles are Russian too (`service/ops.py`).
        """
        chat = escape_html(title or guest_ref)
        why_key = GUEST_WHY_KEYS.get(str(reason or ""))
        why = (i18n.text("ru", why_key) if why_key
               else escape_html(_join_why(reason)))
        # WHICH account could not get in: the owner must know whose captcha or
        # which account's membership he is fixing (owner's request,
        # 24.11.2026). It is the account that tried, not the person who asked.
        account = escape_html(engine.reader_label(cfg, reader_key))
        if str(reason or "").startswith("resolve:invite"):
            if reader_only:
                text = i18n.text("ru", "guest_alert.panel_join_failed",
                                 chat=chat,
                                 why=i18n.text("ru", "admin.guests_why_invite"),
                                 account=account)
            else:
                who = guest_talk.identity(user)
                text = i18n.text("ru", "guest_alert.dead_invite",
                                 who=escape_html(who),
                                 ref=escape_html(guest_ref),
                                 account=account)
        elif reader_only:
            text = i18n.text("ru", "guest_alert.panel_join_failed",
                             chat=chat, why=why, account=account)
        else:
            who = guest_talk.identity(user)
            text = i18n.text("ru", "guest_alert.join_failed",
                             who=escape_html(who), chat=chat, why=why,
                             account=account)
        ok = await ops_channel.notify_guests(getattr(message, "bot", None), cfg, text)
        if not ok:
            # The owner's copy is lost: the panel still has the row, so this is
            # not fatal — but it must be visible, or the silence looks like
            # «nothing failed».
            ev(f"connect step=notify ok=0 user_id={user.id} "
               f"ref={ref_for_log} why=not_delivered")

    async def _alert_join_failure(reason, title, chat_id):
        """The same news into the alert channel («ChatBotAlert»).

        Why twice: «Гости» is the owner's work list (one line per chat), the
        alert channel is what he must look at now — the shared guest reader is
        the account every guest depends on, so a chat it cannot enter is a
        service-wide problem, not one user's mishap. The cooldown is the chat
        (`BOT_ALERT_MIN_INTERVAL`), so a retry of the same broken chat does not
        flood the channel, while another chat is always news.
        """
        who = guest_talk.identity(user)
        if reader_only:
            who = i18n.text("ru", "admin.guests_who_panel")
        try:
            link = (await runner._chat_link(db, user.id, chat_id, reader_key)
                    if chat_id is not None else "")
        except Exception:
            link = ""
        await alert_service.notify(
            "join_failed", user_id=user.id,
            dedup_key=f"join:{reader_key}:{chat_id or guest_ref}",
            fields={"chat": title or guest_ref, "reader": reader_key,
                    "by": who, "reason": str(reason or "?"), "link": link})

    if reader is None:
        # A personal reader whose session did not come up at startup.
        await record_guest_join("failed", "reader_unavailable")
        await message.answer(t("add.reader_unavailable"),
                             reply_markup=_menu_keyboard())
        return finish("reader", (None, False), "failed", "reader_unavailable")
    if chat_id is None and ref is None:
        # The one add that leaves no row and no state change: a reference the
        # service cannot read. Written to the journal so a user's «я прислал
        # ссылку, ничего не произошло» can be told from «сообщение не дошло».
        await _rec(db, user.id, _record_kind(reader_only), "state=bad_ref")
        await message.answer(
            t("add.bad_ref"),
            reply_markup=chat_picker_kb(channels=not novice))
        return finish("parse", (None, True), "failed", "bad_ref")

    # Instant feedback. Resolving takes a request or two, and a join waits in
    # the per-account slot (`BOT_JOIN_MIN_INTERVAL`, 10 s), so the chat can stay
    # silent for a while — which is exactly what makes a novice press the same
    # button again. One short line names what is being connected.
    early = title or (("@" + username) if username else None)
    if early is None and ref is not None and ref.kind == "username":
        early = "@" + ref.value
    await message.answer(t("add.connecting", label=escape_html(early)) if early
                         else t("add.connecting_link"))

    entity = None
    join_state = detail = None
    # The chat's name as an INVITE link tells it: a pending request hides the
    # chat's ID, so this name is the last thing that can later say WHICH chat
    # the wait was about (`service/membership.py`, dead link).
    invite_title = None
    if chat_id is not None:
        entity, _reason = await _resolve_shared_chat(chat_id, username, reader)
        if entity is None:
            label = title or (("@" + username) if username else str(chat_id))
            # An id from the picker that the reader cannot resolve is a normal
            # outcome (the Bot API hands over ids, not access keys), and it is
            # the one branch of an add that leaves NO row in the base — without
            # this line the journal could not tell it from a message that never
            # arrived.
            await _rec(db, user.id, _record_kind(reader_only),
                       f"{label} state=unresolved")
            await record_guest_join("failed", "unresolved", chat_id=chat_id,
                                    title=title)
            await message.answer(
                t("add.id_unresolved", label=escape_html(label)) + "\n\n"
                + t("add.howto_invite"),
                reply_markup=chat_picker_kb(channels=not novice))
            return finish("resolve", (None, True), "failed", "unresolved")
        # The chat is served by an account that already sits inside it, but the
        # entity was resolved by the REQUESTER's account: its access hash is
        # worthless for the chosen one (CHANNEL_INVALID). Re-resolve with the
        # account that will act; if it cannot, keep the original one — its hash
        # is valid and it can join.
        chosen = await serving_reader(entity)
        if chosen != reader_key:
            client = (readers or {}).get(chosen)
            fresh = (await _entity_on_reader(entity, client, chat_id=chat_id)
                     if client is not None else None)
            ev(f"connect step=reselect reader={chosen} chat={chat_id} "
               f"ok={1 if fresh is not None else 0}")
            if fresh is not None:
                entity, reader_key, reader = fresh, chosen, client
        join_state, detail = await engine.ensure_membership(
            entity, db, reader_key, join_cap(), reader,
            join_min_interval=cfg.join_min_interval, via=mode,
            engine_state=engine_state)
    elif ref.kind == "username":
        resolved_at = time.monotonic()
        try:
            entity = await engine.resolve_username(ref.value, reader)
        except engine.ChatResolveError as exc:
            ev(f"connect step=resolve try=username ref=@{ref.value} ok=0 "
               f"why={exc.code} ms={_ms_since(resolved_at)} "
               f"detail=\"{_log_detail(exc)}\"")
            await record_guest_join("failed", f"resolve:{exc.code}")
            await message.answer(
                t("add.username_failed", value=escape_html(ref.value),
                  exc=escape_html(_resolve_error(exc))),
                reply_markup=chat_picker_kb(channels=not novice))
            return finish("resolve", (None, True), "failed", f"resolve:{exc.code}")
        ev(f"connect step=resolve try=username ref=@{ref.value} ok=1 "
           f"ms={_ms_since(resolved_at)}")
        chosen = await serving_reader(entity)
        if chosen != reader_key:
            client = (readers or {}).get(chosen)
            fresh = (await _entity_on_reader(entity, client)
                     if client is not None else None)
            ev(f"connect step=reselect reader={chosen} "
               f"ref=@{ref.value} ok={1 if fresh is not None else 0}")
            if fresh is not None:
                entity, reader_key, reader = fresh, chosen, client
        join_state, detail = await engine.ensure_membership(
            entity, db, reader_key, join_cap(), reader,
            join_min_interval=cfg.join_min_interval, via=mode,
            engine_state=engine_state)
    else:  # invite link
        resolved_at = time.monotonic()
        try:
            entity, _already, invite_title = await engine.resolve_invite(
                ref.value, reader)
        except engine.ChatResolveError as exc:
            ev(f"connect step=resolve try=invite ok=0 why={exc.code} "
               f"ms={_ms_since(resolved_at)} detail=\"{_log_detail(exc)}\"")
            await record_guest_join("failed", f"resolve:{exc.code}")
            await message.answer(
                t("add.invite_failed", exc=escape_html(_resolve_error(exc))),
                                 reply_markup=chat_picker_kb(channels=not novice))
            return finish("resolve", (None, True), "failed", f"resolve:{exc.code}")
        ev(f"connect step=resolve try=invite ok=1 "
           f"ms={_ms_since(resolved_at)} already={1 if _already else 0}")
        if entity is not None:  # the reader is already a member
            join_state, detail = await engine.ensure_membership(
                entity, db, reader_key, join_cap(), reader,
                join_min_interval=cfg.join_min_interval, via=mode,
                engine_state=engine_state)
        else:
            entity, join_state, detail = await engine.join_by_invite(
                ref.value, db, reader_key, join_cap(), reader,
                join_min_interval=cfg.join_min_interval, via=mode,
                engine_state=engine_state)

    if entity is None:
        # Invite join failed/pending: the chat_id is unknown, nothing to store.
        await _rec(db, user.id, _record_kind(reader_only),
                   f"state={join_state} detail={detail or '-'}")
        await record_guest_join(join_state or "failed", detail,
                                title=invite_title)
        detail_text = escape_html(_join_error(detail))
        if join_state == "pending":
            # The admin flow has no chat title to name (nothing was stored),
            # so it speaks about the guest account instead of the chat. The chat
            # id is unknown until the account is let in, so the link is the only
            # way back to it: the watcher re-checks the link itself (growing
            # delay) and deletes it once the chat is known
            # (`service/membership.py`). The panel's own connection registers it
            # too — before 22.11.2026 that request was never looked at again.
            await db.add_pending_invite(user.id, reader_key, ref.value,
                                        via="panel" if reader_only else "guest",
                                        title=invite_title)
            if reader_only:
                text = t("admin.guestchat_pending_link")
            else:
                text = t("add.pending_unknown")
            await message.answer(
                text, reply_markup=runner.connect_help_kb(chats=False)
                if not reader_only else _menu_keyboard())
            return finish("join", (None, False), "pending", detail)
        await message.answer(
            t("admin.guestchat_failed_link", detail=detail_text) if reader_only
            else t("add.join_failed", detail=detail_text),
            reply_markup=(_menu_keyboard() if reader_only
                          else chat_picker_kb(channels=not novice)))
        return finish("join", (None, True), "failed", detail)

    if engine.is_private_user(entity):
        await message.answer(t("add.private"),
                             reply_markup=_menu_keyboard())
        return finish("check", (None, False), "failed", "private_chat")
    entity_id = engine.peer_id(entity)
    username = (getattr(entity, "username", None) or "").lower() or None
    chat_title = title or getattr(entity, "title", None)
    label = chat_title or (("@" + username) if username else str(entity_id))

    # The chat joins the user's list when the reader is in
    # the chat (or the join request is pending). A failed join leaves no row:
    # the chat cannot be read and a stale warning row only clutters the list.
    # `reader_only` connects the chat for a reader account alone — no list row.
    previous_reader = (await db.chat_reader(user.id, entity_id)
                       if not reader_only else "")
    chat_row_id = (await db.add_chat(user.id, entity_id, username,
                                     reader=reader_key)
                   if join_state != "failed" and not reader_only else None)
    if chat_row_id is not None and await follow_joined_reader(
            db, user.id, entity_id, previous_reader, reader_key,
            join_state == "joined"):
        ev(f"connect step=pin user_id={user.id} chat={entity_id} "
           f"reader={reader_key} was={previous_reader}")
    ev(f"connect step=store user_id={user.id} chat={entity_id} "
       f"username={username or '-'} row_id={chat_row_id or '-'} "
       f"state={join_state}")
    await _rec(db, user.id, _record_kind(reader_only),
               f"{label} state={join_state}" + (f" detail={detail}" if detail else ""))
    await record_guest_join(join_state or "failed", detail, chat_id=entity_id,
                            username=username, title=chat_title)

    # One line into «Гости» about the funnel itself: a guest connecting a chat
    # is the step most novices stop at, and the owner wants to see it as it
    # happens (24.11.2026). Failures have their own, longer notices above; the
    # owner's own adds are left out — the topic is for guests.
    if (not reader_only and join_state in ("joined", "pending")
            and not cfg.is_admin(user.id)):
        who = escape_html(guest_talk.identity(user))
        shown = f" (@{username})" if username else ""
        account = engine.reader_label(cfg, reader_key)
        line = (f"🆕 {who} подключил «{label}»{shown} — аккаунт {account}."
                if join_state == "joined" else
                f"⏳ {who}: заявка на «{label}»{shown} ждёт одобрения — "
                f"аккаунт {account}.")
        try:
            await ops_channel.notify_guests(getattr(message, "bot", None), cfg, line)
        except Exception as exc:
            ev(f"connect step=notify ok=0 user_id={user.id} "
               f"why={type(exc).__name__}")
        # The alert channel gets the same news: the onboarding funnel is what
        # the owner watches as it happens, and «Гости» is the work list he goes
        # through later (owner's rule, 10.12.2026). Plain text fields — alerts
        # are sent with `parse_mode=None`, so the guest's own name arrives
        # unescaped. The dedup key is the guest, the chat and the state: a
        # retry of the same add is not news, the same chat from another guest is.
        name = guest_talk.identity(user)
        alert_chat = f"{label} (@{username})" if username else label
        await alert_service.notify(
            "guest_joined" if join_state == "joined" else "guest_pending",
            user_id=user.id,
            dedup_key=f"guestjoin:{user.id}:{entity_id}:{join_state}",
            fields={"who": name, "chat": alert_chat, "reader": account})

    if reader_only:
        # The caller's own list is untouched: he only needs to know whether the
        # reader account is in, because that is what unblocks the guests.
        if join_state == "joined":
            text = t("admin.guestchat_joined", label=escape_html(label))
        elif join_state == "pending":
            text = t("admin.guestchat_pending", label=escape_html(label))
        else:
            text = t("admin.guestchat_failed", label=escape_html(label),
                     detail=escape_html(_join_error(detail)))
        await message.answer(text, reply_markup=_menu_keyboard())
        return finish("answer", (None, False), join_state, detail)

    if join_state == "joined":
        text = t("add.joined", label=escape_html(label))
        markup = _menu_keyboard()
    elif join_state == "pending":
        # Still waiting for the chat's admins: the chat is stored, so the only
        # useful next step is the instruction (the guest may try a link).
        text = t("add.pending", label=escape_html(label))
        markup = runner.connect_help_kb()
    else:
        text = t("add.failed_label", label=escape_html(label),
                 detail=escape_html(_join_error(detail)))
        markup = _menu_keyboard()
    await message.answer(text, reply_markup=markup)
    if chat_row_id is None or join_state == "pending":
        # A pending chat has nothing to send yet: opening the period screen
        # would promise a summary that the run path must refuse.
        return finish("answer", (chat_row_id, False), join_state, detail)
    # Straight to the new chat's menu: periods, history and settings in one tap.
    chat_row = await db.get_chat_for_owner_reader(chat_row_id, user.id, reader_key)
    if chat_row is None:
        return finish("menu", (None, False), join_state, "row_missing")
    await _show_summary_menu(message, db, cfg, user.id, chat_row)
    return finish("menu", (chat_row["id"], False), join_state, detail)
