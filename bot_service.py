"""Entry point: ChatSum Bot Service (stage 2, reader accounts).

One process: the shared reader accounts (admin = owner's personal account,
guest = the shared guest account) plus optional personal readers
(USER_READERS — a guest's own account, for chats only that account can read),
one aiogram dispatcher (Bot API, the DM UI) and one APScheduler instance
(per-user schedules). The analysis core is main.py; no other process may hold
any reader account's session.

Readers are built from StringSessions (never file sessions) so they cannot
collide with any leftover `session_name.session` of an old userbot. One
Telegram application (TELEGRAM_API_ID/API_HASH) holds all accounts.
"""

import asyncio


def startup_notice_text(*, moment, uptime, elapsed, readers, schedules,
                        campaign, updates, profile) -> str:
    """The «бот запущен» message for the «Сбои запусков» topic.

    `uptime` is the MACHINE's, in seconds, or None when unreadable: a reboot
    and a service restart are different events for the owner, and only the boot
    time tells them apart. `updates` is what the dispatcher received in the
    first minute — zero is normal, but the number is the proof that polling is
    alive rather than the process merely running (the failure of 29.11.2026).
    """
    if uptime is None:
        uptime_text = "неизвестно"
        boot = "Служба перезапущена."
    elif uptime < 900:
        minutes = max(1, round(uptime / 60))
        uptime_text = f"{minutes} мин"
        boot = f"Сервер загружен {minutes} мин назад."
    else:
        uptime_text = f"{uptime / 3600:.0f} ч"
        boot = "Служба перезапущена."
    return "\n".join([
        f"✅ Бот запущен: {moment:%H:%M} / uptime: {uptime_text}",
        boot,
        f"Старт занял {elapsed} с. Читатели: {readers}. "
        f"Расписаний: {schedules}.",
        f"Кампания: {'включена' if campaign else 'выключена'}"
        f". Обновлений за первую минуту: {updates}.",
        f"Профиль бота: {profile}.",
    ])


def prepare_environment() -> None:
    """Load the secrets/env file before main/service imports capture paths."""
    from env_bootstrap import load_env_file_once
    load_env_file_once()


async def _run() -> None:
    from datetime import datetime, timedelta, timezone
    import json
    import os
    import time
    from aiogram.exceptions import TelegramRetryAfter

    prepare_environment()
    started_monotonic = time.monotonic()

    # One INFO line per handled update (aiogram.event) + our `ev()` lines;
    # verbose libraries stay quiet (httpx would log every LLM API request).
    import logging
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for noisy in ("telethon", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    import main
    from service import (alerts, backup, daily, engine, guest_talk, i18n,
                         inline_publish, letters, membership, ops, outreach,
                         publish, rag_queue, runner, stars, topup)
    from service import ui as ui_module
    from service import plan as plan_mod
    from service.db import Database
    from service.errors import install_error_handler
    from service.bootstrap import build_runtime
    # `SafeBot` = `Bot` that re-sends a message without markup instead of
    # losing it when Telegram refuses to parse the HTML.
    from service.htmlsafe import SafeBot
    from service.log import ev
    from service.scheduler import ScheduleRunner
    from service.ui import (MENU_COMMANDS, build_router, profile_signature,
                            recheck_shares, setup_menu, setup_profile)

    # One bootstrap: the secrets file was already loaded above, so do not
    # reload it here; build Config and the core, report both validations once.
    cfg, core = build_runtime(load_env=False)
    print(f"🤖 ChatSum Bot Service starting; {cfg}")
    if cfg.payments_enabled and not cfg.support_contact:
        print("⚠️  BOT_SUPPORT_CONTACT пуст: заполните контакт поддержки перед "
              "запуском продаж за звёзды (требование Telegram к цифровым товарам).")

    from aiogram import Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from aiogram.fsm.storage.memory import MemoryStorage
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    db = await Database(cfg.db_path).connect()
    recovered_rag = await db.recover_interrupted_rag_indexing()
    if recovered_rag:
        ev(f"rag recovery: reset {recovered_rag} interrupted indexing row(s)")
    # Journal retention at startup (BOT_EVENTS_RETENTION_DAYS).
    cutoff = (datetime.now(timezone.utc) - timedelta(days=cfg.events_retention_days)
              ).replace(microsecond=0).isoformat()
    pruned = await db.prune_events(cutoff)
    pruned_nav = await db.prune_nav(cutoff)
    ev(f"journal retention {cfg.events_retention_days}d, pruned={pruned}, "
       f"screen trail pruned={pruned_nav}")

    async def build_reader(session_string: str, label: str, required: bool = True):
        """Connects one reader account; the session string never reaches the log.

        `required=False` for the personal readers (USER_READERS): one guest's
        expired session must not take the whole service down — his jobs are
        refused with a notice instead (service/runner.py).
        """
        if not session_string:
            if required:
                raise SystemExit(f"{label}: сессия не задана")
            raise RuntimeError(f"{label}: сессия не задана")
        client = TelegramClient(
            StringSession(session_string), core.api_id, core.api_hash)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                message = (f"{label}: ссылочная сессия не авторизована "
                           "(проверьте соответствие сессии и аккаунта в файле секретов)")
                if required:
                    raise SystemExit(message)
                raise RuntimeError(message)
            return client
        except BaseException:
            try:
                await client.disconnect()
            except Exception:
                pass
            raise

    admin_reader = None
    readers = {}              # every connected reader account, by key
    reader_ids = {}           # reader key -> its own Telegram user id
    extra_readers = []
    backup_task = None
    membership_task = None
    key_probe_task = None
    payments_task = None
    outreach_task = None
    presence_task = None
    shares_task = None
    schedule_count_task = None
    rag_queue_task = None
    profile_task = None
    startup_task = None
    alert_bot = None
    bot = SafeBot(cfg.bot_api_token,
                  default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    # Service messages for the owner that are not alerts (publish failures,
    # the outreach verify notice, run refusals) go to one group split into
    # topics (`BOT_OPS_CHAT_ID`, service/ops.py). One channel per process,
    # handed to every subsystem that writes into the group.
    ops_channel = ops.OpsChannel(bot, cfg, db)
    dp = Dispatcher(storage=MemoryStorage())
    # «Зелёный старт» (owner's request, 30.11.2026): a running process proves
    # nothing — an update reaching the dispatcher is what proves the bot
    # listens. The counter is the first-minute evidence in that notice and
    # costs one call per update.
    start_counters = {"updates": 0}

    async def _count_update(handler, event, data):
        start_counters["updates"] += 1
        return await handler(event, data)

    dp.update.outer_middleware(_count_update)
    # Every message a guest sends to the bot is copied into «Переписка с
    # гостями» before the handlers see it: the owner answers for a dialog he
    # never reads himself (`service/guest_talk.py`).
    dp.message.outer_middleware(guest_talk.middleware(ops_channel, cfg))
    scheduler = None
    try:
        admin_reader = await build_reader(cfg.admin_session, "admin")
        # Guest slots. Slot 1 keeps the key `guest` (every record made before
        # the pool refers to it), the rest are keyed `g<telegram id>`: the id is
        # read from the account itself, so the key cannot drift when the secrets
        # file is edited (READERS.txt maps the keys to human names).
        slots = cfg.guest_sessions or ((1, cfg.guest_session),)
        guest_readers = {}          # key -> (client, me)
        slot_keys = {}              # slot -> key
        for slot, session in slots:
            label = f"guest slot {slot}"
            client = await build_reader(session, label)
            me = await client.get_me()
            if me is None or not me.id:
                raise SystemExit(f"{label}: аккаунт не определён")
            key = "guest" if int(slot) == 1 else f"g{me.id}"
            if key in guest_readers:
                raise SystemExit(f"{label}: ключ {key} уже занят другим слотом")
            guest_readers[key] = (client, me)
            slot_keys[int(slot)] = key
            cfg.guest_account_ids[int(me.id)] = key
        # The historical shared guest account is whatever slot 1 is: old chat
        # rows were read by it, whoever the guest-reader slot points at today.
        cfg.legacy_guest_id = int(
            next(me.id for key, (_, me) in guest_readers.items()
                 if key == "guest"))
        admin_me = await admin_reader.get_me()
        # Anti-collision check: all readers must be DIFFERENT Telegram accounts.
        # Two sessions of one account in one process desync updates and risk
        # killing the authorization (non-negotiable in the handoff).
        seen = {}
        if admin_me:
            seen[int(admin_me.id)] = "admin"
        for key, (_, me) in guest_readers.items():
            if int(me.id) in seen:
                raise SystemExit(
                    f"GUEST slot {key} resolves to the SAME Telegram account as "
                    f"{seen[int(me.id)]} (@{me.username} id={me.id}). Every "
                    "reader must use a DIFFERENT account — generate its session "
                    "with tools/gen_reserve_session.py on that account.")
            seen[int(me.id)] = key
        # The slot that reads for guests; the rest are campaign accounts.
        reader_slot = int(cfg.guest_reader_slot or 1)
        if reader_slot not in slot_keys:
            raise SystemExit(
                f"BOT_GUEST_READER_SLOT={reader_slot} is not a configured guest "
                f"slot (configured: {sorted(slot_keys)})")
        cfg.guest_reader_key = slot_keys[reader_slot]
        cfg.campaign_keys = engine.campaign_keys(cfg, tuple(guest_readers))
        # Persisted for the tools and the panel: `tools/handover.py` must refuse
        # a target that is not a campaign account WITHOUT holding any session,
        # and it cannot learn that from the secrets file (keys are ids).
        await db.set_setting("reader.guest_reader", cfg.guest_reader_key)
        await db.set_setting("reader.campaign", ",".join(cfg.campaign_keys))
        cfg.guest_account_id = int(
            next(me.id for key, (_, me) in guest_readers.items()
                 if key == cfg.guest_reader_key))
        ev(f"readers connected: admin=@{admin_me.username} (id={admin_me.id}), "
           + ", ".join(f"{key}=@{me.username} (id={me.id})"
                       for key, (_, me) in guest_readers.items())
           + f"; guest reader={cfg.guest_reader_key} (slot {reader_slot})")
        # Key -> @username, for every message that tells the owner WHICH account
        # has to act (`engine.reader_label`). Persisted too: the panel and the
        # tools answer «кто это» without holding a session.
        cfg.reader_names = {"admin": f"@{admin_me.username}"}
        cfg.reader_names.update({key: f"@{me.username}"
                                 for key, (_, me) in guest_readers.items()})
        try:
            await db.set_setting("reader.names",
                                 json.dumps(cfg.reader_names,
                                            ensure_ascii=False, sort_keys=True))
        except Exception as exc:                # noqa: BLE001
            ev(f"reader names not stored: {type(exc).__name__}")
        readers["admin"] = admin_reader
        reader_ids["admin"] = int(admin_me.id) if admin_me else None
        readers.update({key: client for key, (client, _) in guest_readers.items()})
        reader_ids.update({key: int(me.id)
                           for key, (_, me) in guest_readers.items()})
        # Personal reader accounts (USER_READERS): a guest's own Telegram
        # account, so chats only it can read stay readable for that guest.
        # The owner (Telegram user id) is read from the account itself; the
        # session string stays only in /etc/chatsum/chatsum.env and in memory.
        # `seen` is the admin account plus EVERY guest slot: a personal reader
        # that resolves to one of them is the same account twice.
        accounts = dict(seen)
        for number, session in enumerate(cfg.user_sessions, 1):
            label = f"personal reader #{number}"
            try:
                client = await build_reader(session, label, required=False)
            except Exception as exc:
                ev(f"{label}: not connected ({type(exc).__name__})")
                continue
            try:
                me = await client.get_me()
            except Exception as exc:
                ev(f"{label}: get_me failed ({type(exc).__name__})")
                await client.disconnect()
                continue
            if me is None or not me.id:
                ev(f"{label}: аккаунт не определён — пропускаю")
                await client.disconnect()
                continue
            key = f"u{me.id}"
            if me.id in accounts:
                # Same account as another reader: one live session per account.
                ev(f"{label} skipped: аккаунт уже подключён как {accounts[me.id]}")
                await client.disconnect()
                continue
            accounts[me.id] = key
            readers[key] = client
            reader_ids[key] = int(me.id)
            extra_readers.append(client)
            cfg.user_readers[me.id] = session
            ev(f"personal reader connected: reader={key} @{me.username} (id={me.id})")
        if cfg.user_sessions:
            ev(f"personal readers: configured={len(cfg.user_sessions)} "
               f"active={len(extra_readers)}")

        # Rows written before the pool carry no reader account, and back then
        # the account was derived from the owner. Pin that meaning NOW, before
        # `BOT_GUEST_READER_SLOT` can point at another account: an old guest
        # chat keeps being read by the slot-1 account that is already in it, a
        # personal reader keeps its `u<id>` key.
        unpinned = await db.chats_without_reader()
        for row in unpinned:
            owner = int(row["owner_id"])
            await db.pin_chat_reader(owner, int(row["chat_id"]),
                                     engine.legacy_reader_key(cfg, owner))
        if unpinned:
            ev(f"chat readers pinned: {len(unpinned)} rows from before the pool")
        # A row pinned to an account that was never asked about the chat is a
        # bad pin (the first version of the backfill used the account of any
        # guest slot, so a guest who owns a slot got his old chats moved onto an
        # account that is not in them). Repair it to the historical account.
        orphans = await db.orphan_pinned_chats()
        repaired = 0
        for row in orphans:
            owner = int(row["owner_id"])
            key = engine.legacy_reader_key(cfg, owner)
            if key == row["reader"]:
                # Already on the historical account: the membership is simply
                # gone (a campaign chat the campaign left or was thrown out of).
                # Nothing to repair and nothing worth a log line.
                continue
            await db.pin_chat_reader(owner, int(row["chat_id"]), key)
            repaired += 1
            ev(f"chat reader repaired: owner={owner} chat_id={row['chat_id']} "
               f"{row['reader']} -> {key}")
        if repaired:
            ev(f"chat readers repaired: {repaired} rows")

        # Automatic alerts to the admins (`service/alerts.py`): a user's problem
        # becomes a message instead of waiting for the user to write. Delivery
        # is either a DM to every admin or one channel (`BOT_ALERT_CHAT_ID`);
        # `BOT_ALERT_BOT_TOKEN` (optional, secrets file) switches to a dedicated
        # alert bot, whose messages keep arriving even if the UI bot is blocked
        # or its token is revoked. Only `sendMessage` is used — never polling —
        # so a second token cannot clash with a running bot elsewhere.
        # One instance for the whole process: it carries the anti-noise state
        # (`_last_sent`, `_suppressed`), so a fresh object per call would reset
        # the cooldowns and re-send what was just suppressed.
        if cfg.alert_bot_token:
            alert_bot = SafeBot(cfg.alert_bot_token, default=DefaultBotProperties(
                parse_mode=ParseMode.HTML))
            try:
                alert_me = await alert_bot.get_me()
                ev(f"alert bot connected: @{alert_me.username} "
                   f"(id={alert_me.id})")
            except Exception as exc:
                # Auxiliary path: fall back to the main bot instead of dying.
                ev(f"alert bot unavailable ({type(exc).__name__}) — "
                   f"alerts go through the main bot")
                await alert_bot.session.close()
                alert_bot = None
        alert_service = alerts.AlertService(alert_bot or bot, cfg, db,
                                            ops_channel)

        # Publication-health state is owned here and shared by every path that
        # posts (interactive, scheduled, campaign). One instance for the whole
        # process matters: the admin «reset» must clear exactly the verdicts the
        # runner's pre-flight reads.
        publish_cache = publish.PublishCache()
        # The inline hand-off table of the reserve publication route: one
        # instance for the whole process, shared by the runner that prepares a
        # text and the bot's inline handler that serves it back.
        inline_cache = inline_publish.InlineCache()
        engine_state = engine.EngineState()
        ui_state = ui_module.UiState()
        outreach_state = outreach.CampaignState()
        runner_state = runner.RunnerState()
        rag_embedder = None
        rag_index_queue = None
        if cfg.rag_enabled:
            from core.embeddings import LocalEmbedder, profile_from_core
            rag_profile = profile_from_core(core)
            rag_embedder = LocalEmbedder(
                rag_profile, cfg.rag_model_dir, threads=cfg.rag_threads,
                batch_size=cfg.rag_batch_size)
            try:
                await rag_embedder.warm_up()
                ev(f"rag: local embedding model ready "
                   f"model={rag_profile.model_id} "
                   f"variant={rag_profile.onnx_variant} "
                   f"dim={rag_profile.dimension} "
                   f"threads={rag_embedder.threads}")
            except Exception as exc:          # noqa: BLE001
                ev(f"rag: embedding model unavailable: "
                   f"{type(exc).__name__}: {exc}")
                rag_embedder.close()
                rag_embedder = None
        if rag_embedder is not None:
            rag_index_queue = rag_queue.RagIndexQueue(
                core=core, cfg=cfg, db=db, readers=readers,
                runner_state=runner_state, embedder=rag_embedder)
            runner_state.rag_queue = rag_index_queue
        scheduler = ScheduleRunner(core, ops_channel, cfg, db, bot, readers,
                                   publish_cache=publish_cache,
                                   inline_cache=inline_cache,
                                   alert_service=alert_service,
                                   runner_state=runner_state)
        dp.include_router(
            build_router(cfg, db, readers, scheduler=scheduler,
                         publish_cache=publish_cache,
                         inline_cache=inline_cache,
                         ui_state=ui_state,
                         core=core, engine_state=engine_state,
                         ops_channel=ops_channel,
                         outreach_state=outreach_state,
                         alert_service=alert_service,
                         runner_state=runner_state,
                         rag_embedder=rag_embedder))
        # Every unhandled handler error goes to the journal (kind='error') and
        # to the file log with a traceback (`service/errors.py`).
        install_error_handler(dp, db)

        async def _key_event(event):
            """A refused model key: one short line to the admins.

            Rotation itself is routine — free tiers count the allowance per
            key, so every new summary takes the next key (main.py). The guest
            never hears about it: the run continues on the next key. The
            operator gets it as a bookkeeping signal: which key, in which
            position, how many keys are dry and when they come back, plus the
            provider's own wording for later analysis. `transient` rotations
            are logged by the core and not alerted: they mean a brief server
            failure, not a key that stopped working.
            """
            reason = str(event.get("reason") or "")
            kind = {"quota": "llm_quota", "auth": "llm_auth"}.get(reason)
            if not kind and reason != "recovered":
                return
            # Key outages must survive a restart: a fresh process otherwise
            # starts on a key the provider has already declared empty. Only
            # fingerprints and moments are stored — never key values.
            try:
                await db.set_setting("llm.dry_keys",
                                     json.dumps(main.export_dry_keys(core)))
                await db.set_setting("llm.key_backoff",
                                     json.dumps(main.export_key_backoff(core)))
            except Exception as exc:
                ev(f"dry keys save failed: {type(exc).__name__}")
            if reason == "recovered":
                return
            # Key values and their fragments never reach the journal or the
            # alert: only a non-reversible fingerprint identifies a key.
            key_ref = event.get("fingerprint")
            if not key_ref and event.get("key"):
                key_ref = main._key_fingerprint(event.get("key"))
            key_ref = key_ref or "?"
            # Raw provider answer into the journal, not the alert: the alert's
            # diagnostics are capped at 300 chars, which once hid the body
            # entirely and made a refusal look like an empty response
            # (28.11.2026). Suppressed repeats land here too — that is exactly
            # the evidence needed when a key keeps coming back.
            try:
                detail = (
                    f"llm_key_response key={key_ref} "
                    f"provider={event.get('provider') or '?'} "
                    f"model={event.get('model') or '?'} "
                    f"position={event.get('index')}/{event.get('count')} "
                    f"reason={reason} status={event.get('status') or '-'}\n"
                    f"headers: {event.get('headers') or '-'}\n"
                    f"body: {event.get('response') or event.get('error') or '-'}")
                await db.log_event(None, "llm_key_response", detail)
            except Exception as exc:
                ev(f"llm key response save failed: {type(exc).__name__}")
            if event.get("notify", True) is False:
                # The pause moved, but this is the same outage: persist it and
                # stay quiet. Only the first refusal of an episode is news.
                return
            dry = event.get("dry") or {}
            lines = [f"key position: {event.get('index')}/{event.get('count')}",
                     f"reason: {event.get('reason')}"]
            if dry.get("total"):
                lines.append(f"dry keys: {dry.get('count')}/{dry.get('total')}"
                             + (f", next recovery {dry.get('next')}"
                                if dry.get("next") else ""))
                for item in dry.get("keys") or []:
                    suffix = ""
                    if item.get("basis") == "backoff":
                        suffix = f" (quarantine, step " \
                                 f"{int(item.get('level') or 0) + 1})"
                    item_ref = item.get("fingerprint")
                    if not item_ref and item.get("key"):
                        item_ref = main._key_fingerprint(item.get("key"))
                    lines.append(f"  · {item_ref or '?'} until "
                                 f"{item.get('until')}{suffix}")
            lines.append(f"provider response: {event.get('error') or '-'}")
            await alert_service.notify(
                kind,
                dedup_key=f"llm_key:{event.get('provider')}:{key_ref}",
                fields={"provider": event.get("provider") or "?",
                        "model": event.get("model") or "?"},
                diagnostics="\n".join(lines))

        core.key_event_hook = _key_event

        # Restore the key outages of the previous process (see `_key_event`).
        try:
            saved_dry = await db.get_setting("llm.dry_keys")
            if saved_dry:
                restored = main.import_dry_keys(core, json.loads(saved_dry))
                ev(f"dry keys restored: {restored}")
        except Exception as exc:
            ev(f"dry keys restore failed: {type(exc).__name__}")
        try:
            saved_backoff = await db.get_setting("llm.key_backoff")
            if saved_backoff:
                restored = main.import_key_backoff(core,
                                                   json.loads(saved_backoff))
                ev(f"key quarantines restored: {restored}")
        except Exception as exc:
            ev(f"key quarantines restore failed: {type(exc).__name__}")

        # The ops channel was built above; an empty `BOT_OPS_CHAT_ID` leaves
        # the group off and those messages keep going to the owner's DM.
        ev(f"ops channel: {cfg.ops_chat_id or 'off (owner DM)'}")

        # The startup check below is offline — it reads the already loaded keys,
        # so it costs no request and no boot delay; only the alert itself is a
        # network call, and only when a slot is actually broken.
        missing_keys = []
        for slot in ("admin", "guest"):
            provider = main.resolve_role_model(core, slot)[0]
            keys = main.llm_key_status(core, provider)
            if not keys["count"]:
                missing_keys.append(f"{slot}={provider}")
            else:
                ev(f"alert check: slot {slot} provider={provider} "
                   f"keys={keys['count']}")
        if missing_keys:
            ev(f"alert check: slots without a key: {', '.join(missing_keys)}")
            await alert_service.notify(
                "startup", dedup_key="startup:keys",
                fields={"slots": ", ".join(missing_keys)},
                diagnostics="\n".join(
                    f"{slot} provider, key count: "
                    f"{main.llm_key_status(core, main.resolve_role_model(core, slot)[0])['count']}"
                    for slot in ("admin", "guest")))
        # The client's bot-menu button: the command list with /menu behind it.
        # Setup must not kill the service if Telegram is briefly unhappy.
        try:
            await setup_menu(bot)
            ev("bot menu button set: " + ",".join(name for name, _ in MENU_COMMANDS))
        except Exception as exc:
            ev(f"bot menu button setup failed: {type(exc).__name__}")

        # The bot's public profile (name, about, description, avatar): the
        # texts live in i18n, so another bot token gets the same profile on
        # the next start. Separate from the menu: one failure must not skip
        # the other, and neither may stop the service.
        #
        # Runs in the background on purpose. Telegram may answer a profile
        # change with a flood pause of hours, and this block used to sit in
        # front of `start_polling`: on 29.11.2026 a 72348-second pause left the
        # bot without polling for the whole wait — buttons and commands
        # unanswered. An unchanged profile is not written at all; the
        # fingerprint is stored only after a successful write.
        # The outcome is kept for the «бот запущен» notice below: the owner
        # must see whether the profile went out or is still waiting.
        profile_state = {"text": "идёт обновление"}

        async def _profile_setup() -> None:
            try:
                wanted = profile_signature(cfg.profile_photo)
                if await db.get_setting("bot.profile_signature") == wanted:
                    ev("bot profile unchanged: not rewritten")
                    profile_state["text"] = "без изменений"
                    return
                await setup_profile(bot, photo=cfg.profile_photo)
                await db.set_setting("bot.profile_signature", wanted)
                ev("bot profile set: name/about/description "
                   f"({i18n.DEFAULT_LANG} as default, "
                   + ",".join(i18n.LANGS) + ")")
                profile_state["text"] = "обновлён"
            except TelegramRetryAfter:
                profile_state["text"] = "отложено (лимит Telegram)"
            except Exception as exc:              # noqa: BLE001
                ev(f"bot profile setup failed: {type(exc).__name__}")
                profile_state["text"] = f"ошибка: {type(exc).__name__}"
        profile_task = asyncio.create_task(_profile_setup())

        try:
            me = await bot.get_me()
            # Inline mode («📤 Отправить саммари в чат»): the owner switches it on in
            # @BotFather (`/setinline`), Telegram then reports
            # `supports_inline_queries`. Until it is on, the button is hidden —
            # a client whose bot has no inline mode does nothing when the user
            # presses it, and a button that does nothing is worse than none.
            cfg.inline_enabled = bool(getattr(me, "supports_inline_queries", False))
            # Guest Mode: the owner switches it on in @BotFather (the bot's
            # settings MiniApp). With it, a mention of the bot in a chat it is
            # NOT a member of is delivered and answered there — that is the only
            # way to run a summary from inside someone else's chat.
            ev(f"guest mode: "
               f"{'on' if getattr(me, 'supports_guest_queries', False) else 'off'}")
            cfg.bot_username = me.username or ""
            cfg.bot_id = int(getattr(me, "id", 0) or 0)
            ev(f"polling starting bot=@{me.username} id={me.id} "
               f"inline={'on' if cfg.inline_enabled else 'off'}")
        except Exception as exc:
            ev(f"polling starting (get_me failed: {exc})")

        # One-time cleanup of the removed pinned «latest summaries» card: it sat
        # at the top of the DM and covered the working area (owner's report,
        # 26.11.2026). Delete the messages the short-lived version left and
        # forget their ids; the menu's «Последние саммари» screen replaces them.
        # Best effort — a blocked bot or an already deleted message changes
        # nothing for the rest of the service.
        try:
            feeds = await db.pinned_feeds()
            for row in feeds:
                user_id = int(row["tg_user_id"])
                message_id = int(row["pinned_msg_id"])
                cleared = False
                try:
                    await bot.delete_message(user_id, message_id)
                    cleared = True
                except Exception as exc:          # noqa: BLE001
                    # Already gone is as good as deleted; a blocked bot or a
                    # transient failure keeps the id so the next start retries.
                    cleared = "not found" in str(exc).lower()
                    ev(f"legacy pin delete failed user_id={user_id}: "
                       f"{type(exc).__name__}")
                if cleared:
                    await db.clear_pinned_feed(user_id)
            if feeds:
                ev(f"legacy pinned feeds removed: {len(feeds)}")
        except Exception as exc:                  # noqa: BLE001
            ev(f"legacy pin cleanup failed: {type(exc).__name__}")

        # The git-tracked backup (`BOT_BACKUP_DIR`): the DB is never committed,
        # its CSV export is. The export reads one consistent snapshot and only
        # rewrites files whose content changed, so a run with no activity is a
        # no-op in git. A failure must never stop the service.
        async def _push_backup(reason: str) -> bool:
            """Commits the CSV copy and pushes it; never raises.

            `reason` names the trigger and goes into the commit subject, so
            `git log` says why a snapshot appeared. Returns True when the step
            failed, so the caller retries much sooner than the normal interval.
            The admin is alerted on any failure: a copy that stops leaving the
            server is worth knowing about, and a diverged branch needs a human.
            """
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            backup_repo = os.path.abspath(os.path.expanduser(
                cfg.backup_git_repo or os.getcwd()))
            result = await asyncio.to_thread(
                backup.git_commit_push, backup_repo, cfg.backup_dir,
                message=f"backup: {stamp} CSV snapshot · {reason}",
                branch=cfg.backup_git_branch, token=cfg.backup_git_token)
            if result["error"]:
                reason = str(result["error"]).rstrip(". ")
                ev(f"backup git: {reason}")
                await alert_service.notify("backup_push_failed",
                                    fields={"reason": reason},
                                    dedup_key="backup:git")
                return True
            ev(f"backup git: committed={int(result['committed'])} "
               f"pushed={int(result['pushed'])} head={result['head'] or '-'}")
            return False

        async def backup_loop() -> None:
            interval = max(1, int(cfg.backup_interval_min)) * 60
            push_every = max(1, int(cfg.backup_git_interval_min)) * 60
            last_push = 0.0        # monotonic time of the last attempt
            last_failed = False    # the last attempt was refused (retry sooner)
            while True:
                urgent = []
                try:
                    stats = await asyncio.to_thread(
                        backup.export, cfg.db_path, cfg.backup_dir)
                    if stats["state_changed"] or stats["events_added"]:
                        ev(f"backup export: events+={stats['events_added']} "
                           f"state={','.join(stats['state_changed']) or '-'}")
                    urgent = stats["important_events"]
                except Exception as exc:
                    # A failing export freezes the offsite copy just as surely
                    # as a failing push, so it is not a silent journal line.
                    detail = f"export failed: {type(exc).__name__}: {exc}"
                    ev(f"backup {detail}")
                    if cfg.backup_git_push:
                        await alert_service.notify("backup_push_failed",
                                            fields={"reason": detail.rstrip(". ")},
                                            dedup_key="backup:export")
                # Offsite copy (`BOT_BACKUP_GIT_PUSH`): throttled, because every
                # export rewrites the payload CSV and a commit per export would
                # bloat the repository. A commit left behind by a failed push
                # goes out on the next attempt (the push is checked separately).
                # A payment, grant or invite skips the throttle: that is the
                # data whose loss costs money, so it leaves the server at once.
                # A refused attempt also skips it — but only down to the export
                # period: retrying every second would hammer GitHub for nothing.
                if cfg.backup_git_push:
                    now = time.monotonic()
                    first = last_push <= 0.0
                    if backup.push_due(now, last_push, last_failed,
                                       interval=push_every,
                                       retry_interval=interval,
                                       urgent=bool(urgent)):
                        reason = backup.push_reason(urgent=bool(urgent),
                                                    failed=last_failed,
                                                    first=first)
                        if urgent:
                            ev("backup git: immediate push after "
                               + ",".join(urgent))
                        else:
                            ev(f"backup git: push ({reason})")
                        last_push = now
                        last_failed = await _push_backup(reason)
                await asyncio.sleep(interval)

        async def membership_loop() -> None:
            """Tells a guest when the chat he added stopped waiting for approval.

            A join request is approved inside Telegram, by the chat's admins —
            so the service looks again on a growing delay (1, 2, 4, 8, 16, 32
            minutes, see `service/membership.py`) and sends one message per owner
            the moment the chat becomes readable. The update stream
            (`JoinWatcher`) is the fast path to the same conclusion; this loop is
            what covers everything the stream does not.
            """
            while True:
                await asyncio.sleep(membership.TICK_SEC)
                try:
                    told = await membership.watch(ops_channel, alert_service, cfg, db,
                                                  readers, bot)
                    if told:
                        ev(f"membership watch: {told} chat(s) connected")
                except Exception as exc:
                    ev(f"membership watch failed: {type(exc).__name__}")

        # The approval of a join request is an UPDATE to the reader account
        # itself, so every reader client is subscribed to its own stream: the
        # news arrives in seconds instead of waiting for the next poll. The poll
        # above keeps running — an update is a hint about WHICH chat to look at,
        # and `engine.check_membership` still decides (`service/membership.py`).
        join_watch = membership.JoinWatcher(ops_channel, alert_service, cfg, db,
                                            readers, bot)
        join_watch.attach_all(readers, reader_ids)

        async def key_probe_loop() -> None:
            """Recovers quarantined keys while the reserve serves user work.

            A key with no provider-named reset is probed only after its pause;
            one provider gets one probe at a time (`core.key_probing`). With a
            reserve configured this keeps the free key out of a user's run,
            and the free model returns by itself after a successful probe.
            """
            while True:
                await asyncio.sleep(main.KEY_PROBE_TICK_SEC)
                providers = {
                    (core.llm_provider or '').strip().lower(),
                    (core.reserve_provider or '').strip().lower(),
                }
                for provider in providers:
                    if not provider:
                        continue
                    try:
                        if await main.probe_due_key(core, provider):
                            ev(f"key probe recovered provider={provider}")
                    except Exception as exc:
                        ev(f"key probe failed provider={provider}: "
                           f"{type(exc).__name__}")

        if cfg.backup_dir:
            backup_task = asyncio.create_task(backup_loop())
        else:
            ev("backup export disabled (BOT_BACKUP_DIR is empty)")
        membership_task = asyncio.create_task(membership_loop())
        key_probe_task = asyncio.create_task(key_probe_loop())

        async def outreach_loop() -> None:
            """The campaign loop: file -> DB, join, verify, post, report.

            One pass per `BOT_OUTREACH_TICK_SEC`, in this order on purpose.
            The plan is applied first (a new file must not wait for the rest),
            then the joins and the permission checks (a chat that mutes new
            members is not posted to), then ONE dispatch (the account posts one
            summary at a time), and only then the two files the operator reads:
            the report and the manual work list. Every step is idempotent, so a
            restart in the middle of a pass costs nothing but the pass.
            """
            last_plan_note = None
            last_paused = await outreach.paused(db)
            while True:
                try:
                    try:
                        applied = await outreach.apply_plan_file(
                            db, cfg.outreach_plan, cfg.outreach_owner_id)
                    except plan_mod.PlanError as exc:
                        # A typo in a new plan file must not stop a running
                        # campaign: the rows from the last good file are still
                        # there, so the pass continues without applying it.
                        ev(f"outreach plan refused: {len(exc.problems)} "
                           f"problem(s), first={exc.problems[0] if exc.problems else '-'}")
                        applied = {"applied": False, "campaign": ""}
                    # A missing file is a normal state at first (nothing was
                    # written yet), and one line a minute would bury the log.
                    note = (outreach.summarize(applied)
                            if applied.get("error") or applied.get("applied")
                            else "")
                    if note and note != last_plan_note:
                        ev(f"outreach {note}")
                    last_plan_note = note
                    tick = await outreach.campaign_tick(
                        core, outreach_state, ops_channel, alert_service, runner_state, cfg, db,
                        bot, readers,
                        publish_cache=publish_cache,
                        inline_cache=inline_cache,
                        engine_state=engine_state)
                    await outreach.topics_rescan_tick(outreach_state,
                                                      ops_channel, cfg,
                                                      db, readers)
                    # The one-off re-probe of chats joined before the mandatory
                    # ask: one chat per pass, no posts, and a board leaves by
                    # itself through `leave_tick`.
                    await outreach.probe_rescan_tick(core, ops_channel, cfg,
                                                     db, readers)
                    # A chat whose probe the model could not answer is asked
                    # again later: one chat per pass, bounded attempts, so a
                    # gateway failure cannot leave a services feed unwatched.
                    await outreach.probe_reask_tick(core, cfg, db, readers)
                    # The periodic top-up of the plan from the pool (owner's rule,
                    # 29.11.2026): quiet unless the untried rows run low.
                    await topup.run(ops_channel, cfg, db)
                    reader_key = engine.reader_key(cfg, cfg.outreach_owner_id)
                    # The two files are written even on pause: the owner has to
                    # see what the switch is holding back.
                    await outreach.write_report(outreach_state, db,
                                                cfg.outreach_report,
                                                reader_key)
                    await outreach.write_manual(outreach_state, db,
                                                cfg.outreach_manual,
                                                reader_key=reader_key)
                    await outreach.verify_notice(outreach_state, ops_channel,
                                                 cfg, db, bot)
                    # The daily list of chats that will not let a
                    # newcomer write: the owner works them by hand, and
                    # the panel buries them (26.11.2026).
                    await outreach.gate_notice(ops_channel, cfg, db)
                    # The daily re-check of the chats we serve: one collapsed
                    # block per chat, built from the stored probe (no network,
                    # no model).
                    await outreach.joined_report_tick(ops_channel, cfg, db, bot)
                    # The campaign's own daily summary: how the day went and
                    # whether there is material left to join. Sent once a day
                    # (10:00 MSK) and free on every other pass.
                    await daily.report(ops_channel, cfg, db, bot)
                    if tick["paused"] != last_paused:
                        # One line per change, not per minute.
                        ev("outreach: paused from the admin panel"
                           if tick["paused"] else
                           "outreach: resumed from the admin panel")
                        last_paused = tick["paused"]
                    if not tick["paused"] and (tick["joined"] or tick["checked"]
                                               or tick["left"] or tick["gone"]
                                               or tick["replies"]
                                               or tick["posted"]
                                               or tick["blocked"]
                                               or tick["skipped"]):
                        ev(f"outreach tick: joined={tick['joined']} "
                           f"checked={tick['checked']} "
                           f"rejected={tick['rejected']} "
                           f"left={tick['left']} gone={tick['gone']} "
                           f"replies={tick['replies']} "
                           f"posted={tick['posted']} "
                           f"blocked={tick['blocked']} "
                           f"skipped={tick['skipped']} "
                           f"reason={tick['reason'] or '-'}")
                except Exception as exc:
                    ev(f"outreach tick failed: {type(exc).__name__}")
                await asyncio.sleep(max(5.0, float(cfg.outreach_tick_sec)))

        if cfg.outreach_enabled and cfg.outreach_owner_id:
            outreach_task = asyncio.create_task(outreach_loop())
            ev(f"outreach campaign loop started: plan={cfg.outreach_plan} "
               f"owner={cfg.outreach_owner_id} tick={cfg.outreach_tick_sec}s")
        else:
            ev("outreach campaign loop disabled "
               "(BOT_OUTREACH_ENABLED=0 or no BOT_OUTREACH_OWNER_ID)")

        async def chats_presence_loop() -> None:
            """The OWNER's chats: «are we still inside?», a few per pass.

            Separate from the campaign loop on purpose: publishing into his own
            chats happens with the campaign switched off, paused or not.
            """
            while True:
                try:
                    result = await outreach.chats_presence_tick(
                        ops_channel, cfg, db, readers,
                        publish_cache=publish_cache)
                    if result["gone"] or result["checked"]:
                        ev(f"chats presence: checked={result['checked']} "
                           f"gone={result['gone']}")
                except Exception as exc:            # noqa: BLE001
                    ev(f"chats presence failed: {type(exc).__name__}")
                await asyncio.sleep(max(60.0, float(cfg.chats_presence_sec)))

        presence_task = asyncio.create_task(chats_presence_loop())
        ev(f"chats presence loop started: "
           f"every {cfg.chats_presence_sec:.0f}s")

        async def outbox_loop() -> None:
            """Sends whatever agents put into `ops/outbox/` (service/ops.py).

            The bot token is readable only by the service user, so a tool run by
            someone else cannot post into the ops channel. A file dropped into
            `ops/outbox/<topic>--<name>.md` is the way in: the service sends it
            and moves it to `sent/`. Twenty seconds is short enough to feel
            immediate and long enough not to hammer Telegram.
            """
            while True:
                try:
                    sent = await ops_channel.spool_tick()
                    if sent:
                        ev(f"ops outbox: sent {sent} message(s)")
                except Exception as exc:
                    ev(f"ops outbox: pass failed ({type(exc).__name__})")
                await asyncio.sleep(20)

        outbox_task = asyncio.create_task(outbox_loop())

        async def letters_loop() -> None:
            """Sends the queued letters to admins, one at a time.

            The owner cannot read the campaign account's private messages
            (one live session per account, and it lives here), so the letters
            and their answers are carried by the service: the text is queued
            by `tools/letters.py`, the pace is the account's (a daily cap and a
            pause between two letters), and every answer is forwarded into the
            ops channel's «Письма» topic. Off unless `BOT_LETTERS_ENABLED=1`.
            """
            await asyncio.sleep(20)
            while True:
                try:
                    # Drafts first: a letter written by an agent is shown to the
                    # owner and waits for his «✅ Отправить». Only an approved
                    # letter reaches the queue, so nothing leaves HIS account
                    # in words he has not read.
                    shown = await letters.drafts_tick(cfg, db, bot, cfg.admin_ids)
                    if shown:
                        ev(f"letters: {shown} draft(s) shown to the owner")
                    outcome = await letters.tick(ops_channel, cfg, db, readers)
                    if outcome.get("sent"):
                        ev(f"letters tick: sent={outcome['sent']}")
                except Exception as exc:
                    ev(f"letters tick failed: {type(exc).__name__}")
                await asyncio.sleep(max(20.0, float(cfg.letters_tick_sec)))

        async def letters_replies_loop() -> None:
            """Looks for answers every 10 minutes, and sends the daily digest.

            Reading a dialog is one request per waiting contact, so this is
            deliberately slower than the sending pass: an answer that is ten
            minutes old is still an answer, and the account's request budget is
            better spent on posts.
            """
            await asyncio.sleep(45)
            while True:
                try:
                    stats = await letters.replies_tick(
                        ops_channel, cfg, db, readers, bot, cfg.admin_ids)
                    if stats.get("replies") or stats.get("silent"):
                        ev(f"letters replies: found={stats['replies']} "
                           f"silent={stats['silent']}")
                    await letters.digest_tick(ops_channel, cfg, db, bot, cfg.admin_ids)
                except Exception as exc:
                    ev(f"letters replies failed: {type(exc).__name__}")
                await asyncio.sleep(600)

        letters_task = asyncio.create_task(letters_loop())
        letters_replies_task = asyncio.create_task(letters_replies_loop())

        async def shares_loop() -> None:
            """Settles share refunds whose hold period is over.

            A share is claimed at the press and paid a day later, if the copy
            is still in the chat (`BOT_SHARE_HOLD_MINUTES`): a digest deleted
            an hour after the check spread nothing, and the user is not asked to
            give money back — see `ui.recheck_shares`. One pass is one request
            per due refund and one full search only for a copy that
            disappeared, so five minutes is both cheap and prompt; deliberate
            silence when there is nothing to do (no log line per tick).
            """
            await asyncio.sleep(90)
            while True:
                try:
                    stats = await recheck_shares(cfg, db, readers, bot)
                    if stats["checked"]:
                        ev(f"share recheck checked={stats['checked']} "
                           f"kept={stats['kept']} "
                           f"revoked={stats['revoked']} "
                           f"retry={stats['retry']}")
                except Exception as exc:
                    ev(f"share recheck failed: {type(exc).__name__}")
                await asyncio.sleep(300)

        shares_task = asyncio.create_task(shares_loop())

        async def schedule_count_loop() -> None:
            """The frequent check of schedules that live by their threshold.

            A row without a time is not fired by a clock: this pass reads the
            chat's new messages and starts the run when the bar is reached, at
            any hour. The pass itself is bounded (`BOT_SCHEDULE_COUNT_PER_PASS`)
            and the queue is ordered by the last check, so a hundred users with
            ten schedules each cannot turn into a burst of history reads — they
            wait their turn instead.
            """
            await asyncio.sleep(30)
            while True:
                try:
                    stats = await scheduler.count_check()
                    if stats["checked"] or stats["fired"]:
                        ev(f"schedule count checked={stats['checked']} "
                           f"fired={stats['fired']}")
                except Exception as exc:
                    ev(f"schedule count failed: {type(exc).__name__}")
                await asyncio.sleep(60)

        schedule_count_task = asyncio.create_task(schedule_count_loop())

        if rag_index_queue is not None:
            rag_queue_task = rag_index_queue.start()
            ev("rag queue: low-priority incremental worker started")

        async def payments_loop() -> None:
            """Repairs the message budget from Telegram's own Star ledger.

            `successful_payment` is the only trigger for a credit, and the
            dispatcher confirms an update before the handler finishes: an
            exception or a lost update between "charge exists" and "budget
            granted" would leave a paid user with nothing and no local signal
            (the duplicate is dropped by the UNIQUE charge id). Telegram keeps
            the ledger itself (`getStarTransactions`), so every
            `BOT_PAYMENTS_RECONCILE_HOURS` the two are compared and the
            difference is credited or refunded (`service/stars.py`).
            """
            interval = max(1, int(cfg.payments_reconcile_hours)) * 3600
            await asyncio.sleep(15)   # let polling and the first updates settle
            while True:
                try:
                    stats = await stars.reconcile(alert_service, bot, db, cfg)
                    if any(stats[key] for key in ("credited", "refunded",
                                                  "unmatched")):
                        ev(f"payments ledger: seen={stats['seen']} "
                           f"credited={stats['credited']} "
                           f"refunded={stats['refunded']} "
                           f"unmatched={stats['unmatched']} "
                           f"pages={stats['pages']}")
                except Exception as exc:
                    ev(f"payments ledger: pass failed ({type(exc).__name__})")
                    await alert_service.notify(
                        "payment_issue", fields={"reason": "ledger_error"},
                        dedup_key="payment:ledger",
                        diagnostics=f"сверка с журналом звёзд не удалась: "
                                    f"{type(exc).__name__}: {exc}")
                await asyncio.sleep(interval)

        if cfg.payments_reconcile_hours > 0:
            payments_task = asyncio.create_task(payments_loop())
        else:
            ev("payments ledger: reconciliation disabled "
               "(BOT_PAYMENTS_RECONCILE_HOURS=0)")
        if cfg.backup_git_push and not cfg.backup_dir:
            ev("backup git: enabled but BOT_BACKUP_DIR is empty — nothing to push")
            await alert_service.notify("backup_push_failed",
                                fields={"reason": "BOT_BACKUP_DIR пуст: "
                                                  "выгрузка выключена"},
                                dedup_key="backup:config")
        elif cfg.backup_git_push and not cfg.backup_git_token:
            ev("backup git: enabled but BOT_BACKUP_GIT_TOKEN is empty — "
               "the push will fail")
            await alert_service.notify("backup_push_failed",
                                fields={"reason": "BOT_BACKUP_GIT_TOKEN пуст "
                                                  "(нет токена в chatsum.env)"},
                                dedup_key="backup:config")

        # Start order: polling first, then the scheduler.
        # Both calls are awaited: an unawaited coroutine would leave the
        # scheduler stopped, and no schedule row would ever fire.
        # `close_bot_session=False`: aiogram closes the bot session on its own
        # way out, BEFORE a running summary gets its chance to finish — then the
        # report could not be delivered. The session is closed below, after the
        # drain.
        polling = asyncio.create_task(dp.start_polling(bot,
                                                       close_bot_session=False))

        async def _startup_notice() -> None:
            """One «бот запущен» line into «Сбои запусков» (owner's request).

            Sent only after the polling task has been alive for a minute: a
            process that is up but not receiving is exactly the failure of
            29.11.2026, and a notice about it would be worse than none. That is
            also why the message carries the boot time — after a reboot the
            absence of this line is the signal that the service did not come up.
            """
            await asyncio.sleep(60)
            if polling.done():
                return
            try:
                schedules = len(await db.list_enabled_schedules())
            except Exception:                     # noqa: BLE001
                schedules = 0
            try:
                with open("/proc/uptime", encoding="ascii") as handle:
                    uptime = float(handle.read().split()[0])
            except (OSError, ValueError, IndexError):
                uptime = None
            elapsed = int(round(time.monotonic() - started_monotonic))
            text = startup_notice_text(
                moment=datetime.now(main.MSK), uptime=uptime, elapsed=elapsed,
                readers=len(readers), schedules=schedules,
                campaign=cfg.outreach_enabled,
                updates=start_counters["updates"],
                profile=profile_state["text"])
            try:
                if await ops_channel.send("failures", text):
                    ev("startup notice sent to failures topic")
                    return
            except Exception as exc:              # noqa: BLE001
                ev(f"startup notice failed: {type(exc).__name__}")
            # No ops group configured (or it refused): the owner still needs
            # the confirmation, so the admins' DMs are the fallback.
            for admin_id in sorted(cfg.admin_ids):
                try:
                    await bot.send_message(admin_id, text)
                    ev(f"startup notice sent to admin {admin_id}")
                    return
                except Exception:                 # noqa: BLE001
                    continue
            ev("startup notice not delivered")

        startup_task = asyncio.create_task(_startup_notice())
        try:
            await scheduler.start()
            await polling
        except BaseException:
            polling.cancel()
            try:
                await polling
            except BaseException:
                pass
            raise
    finally:
        # Shutdown order: new work off -> running summaries out -> bot session
        # -> both readers -> core http client -> DB.
        if rag_index_queue is not None:
            try:
                await rag_index_queue.stop()
            except Exception as exc:              # noqa: BLE001
                ev(f"rag queue stop failed: {type(exc).__name__}")
        for task in (letters_task, letters_replies_task, outbox_task,
                     schedule_count_task, rag_queue_task, key_probe_task,
                     profile_task, startup_task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        if backup_task is not None:
            backup_task.cancel()
            try:
                await backup_task
            except BaseException:
                pass
        if membership_task is not None:
            membership_task.cancel()
            try:
                await membership_task
            except BaseException:
                pass
        if payments_task is not None:
            payments_task.cancel()
            try:
                await payments_task
            except BaseException:
                pass
        if shares_task is not None:
            shares_task.cancel()
            try:
                await shares_task
            except BaseException:
                pass
        if outreach_task is not None:
            outreach_task.cancel()
            try:
                await outreach_task
            except BaseException:
                pass
        if presence_task is not None:
            presence_task.cancel()
            try:
                await presence_task
            except BaseException:
                pass
        if scheduler is not None:
            try:
                await scheduler.stop()
            except Exception:
                pass
        # Work in flight is money and minutes already spent: a killed summary
        # leaves the owner with nothing after the start notice, and a killed
        # publication leaves half of the summary in the source chat (the parts
        # go out one by one). So the process waits for BOTH to finish, bounded
        # by `BOT_SHUTDOWN_GRACE_SEC`, which must stay below the unit's
        # `TimeoutStopSec`, or systemd kills the process mid-drain.
        summaries, publications = runner.in_flight_counts(runner_state)
        if summaries or publications:
            waiting = []
            if summaries:
                waiting.append(f"{summaries} running summary(ies)")
            if publications:
                waiting.append(f"{publications} publication(s)")
            ev(f"shutdown: waiting for {' and '.join(waiting)}, "
               f"up to {cfg.shutdown_grace_sec}s")
            left = await runner.wait_for_running(runner_state, cfg.shutdown_grace_sec)
            if left:
                ev(f"shutdown: {left} job(s) still running — "
                   f"time limit reached, interrupting")
            else:
                ev("shutdown: all running summaries finished" if not publications
                   else "shutdown: all running summaries and publications "
                        "finished")
        try:
            await bot.session.close()
        except Exception:
            pass
        if alert_bot is not None:
            try:
                await alert_bot.session.close()
            except Exception:
                pass
        # Every reader that came up: the admin account, each guest slot, each
        # personal one (a personal reader is in `readers` under `u<id>` too).
        for reader in readers.values():
            if reader is None:
                continue
            try:
                await reader.disconnect()
            except Exception:
                pass
        try:
            await core.http_client.aclose()
        except Exception:
            pass
        try:
            if rag_embedder is not None:
                rag_embedder.close()
        except Exception:
            pass
        await db.close()


def main_entry() -> None:
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("\n👋 Остановлено.")


if __name__ == "__main__":
    main_entry()
