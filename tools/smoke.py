#!/usr/bin/env python3
"""Smoke checks for the ChatSum service.

Modes:
  offline (default)  startup + backup/restore + fake end-to-end; safe for CI,
                     no network, no real secrets or production DB.
  startup            build config/core, open DB, build UI router, scheduler.
  backup             CSV export -> restore round-trip in a temp directory.
  e2e                one summary through UI wrapper -> runner -> publisher seam
                     -> summary history, with a fake model and fake publisher.
  live               read-only post-deploy check on the real host: config,
                     SQLite integrity, Bot API getMe, reader sessions, local
                     RAG model/embedding, optional systemd/log check.

Usage:
  ./venv/bin/python tools/smoke.py
  ./venv/bin/python tools/smoke.py startup
  ./venv/bin/python tools/smoke.py live [--service chatsum-bot-service]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class Smoke:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: list[str] = []
        self.skipped = 0

    def check(self, name: str, condition, detail="") -> None:
        if condition:
            print(f"PASS  {name}")
            self.passed += 1
            return
        print(f"FAIL  {name}" + (f" :: {detail}" if detail != "" else ""))
        self.failed.append(name)

    def skip(self, name: str, why: str = "") -> None:
        print(f"SKIP  {name}" + (f" ({why})" if why else ""))
        self.skipped += 1


def _offline_env(db_path: str = "", *, seed_os: bool = True) -> dict:
    env = {
        "TELEGRAM_API_ID": "123456",
        "TELEGRAM_API_HASH": "smoke-api-hash",
        "GOOGLE_API_KEY": "dummy-key-for-smoke",
        "GEMINI_MODEL": "smoke-model",
        "TOKENHARBOR_API_KEY": "dummy-key-for-smoke",
        "TOKENHARBOR_MODEL": "smoke-model",
        "BOT_API_TOKEN": "123456:smoke-token",
        "ADMIN_TELEGRAM_SESSION": "smoke-admin-session",
        "GUEST_TELEGRAM_SESSION": "smoke-guest-session",
        "BOT_ADMIN_IDS": "1",
        "BOT_BACKUP_DIR": "",
        "BOT_RAG_ENABLED": "0",
        "BOT_OUTREACH_ENABLED": "0",
        "BOT_PAYMENTS_ENABLED": "0",
    }
    if db_path:
        env["BOT_DB_PATH"] = db_path
    if seed_os:
        # main.new_core() reads provider keys from the process environment;
        # these are fake values used only by offline smoke checks.
        os.environ.update(env)
    return env


def _build_in_process_env() -> None:
    # Importing main/service is safe once the offline placeholder env is set.
    _offline_env(seed_os=True)


async def smoke_startup(s: Smoke) -> None:
    _build_in_process_env()
    import bot_service
    from aiogram import Dispatcher
    from aiogram.fsm.storage.memory import MemoryStorage
    from service import (alerts, bootstrap, engine, inline_publish, ops,
                         outreach, publish, runner)
    from service import ui as ui_module
    from service.db import Database
    from service.errors import install_error_handler
    from service.scheduler import ScheduleRunner

    work = tempfile.mkdtemp(prefix="chatsum-smoke-startup-")
    try:
        db_path = os.path.join(work, "smoke.db")
        env = _offline_env(db_path)
        model_config = str(REPO_ROOT / "MODEL_CONFIG.txt")
        try:
            cfg, core = bootstrap.build_runtime(
                env=env, settings_file="", model_config_file=model_config)
        except BaseException as exc:
            s.check("startup: config and core build", False, f"{type(exc).__name__}: {exc}")
            return
        s.check(
            "startup: config and core build",
            cfg.db_path == db_path and hasattr(core, "current_model"),
        )
        s.check(
            "startup: entry point is importable",
            callable(getattr(bot_service, "prepare_environment", None))
            and callable(getattr(bot_service, "main_entry", None)),
        )

        db = await Database(db_path).connect()
        try:
            await db.upsert_user(1, "smoke", signup_messages=100)
            row = await db.get_user(1)
            s.check(
                "startup: database opens and stores state",
                row is not None and int(row["tg_user_id"]) == 1,
            )

            class _Bot:
                async def send_message(self, *args, **kwargs):
                    return None

                async def send_document(self, *args, **kwargs):
                    return None

                async def delete_message(self, *args, **kwargs):
                    return True

            bot = _Bot()
            ops_channel = ops.OpsChannel(bot, cfg, db)
            alert_service = alerts.AlertService(bot, cfg, db, ops_channel)
            publish_cache = publish.PublishCache()
            inline_cache = inline_publish.InlineCache()
            engine_state = engine.EngineState()
            ui_state = ui_module.UiState()
            outreach_state = outreach.CampaignState()
            runner_state = runner.RunnerState()
            scheduler = ScheduleRunner(
                core, ops_channel, cfg, db, bot, {},
                publish_cache=publish_cache,
                alert_service=alert_service,
                runner_state=runner_state,
                inline_cache=inline_cache,
            )
            await scheduler.start()
            s.check("startup: scheduler starts", bool(scheduler.scheduler.running))
            try:
                router = ui_module.build_router(
                    cfg, db, {}, scheduler=scheduler,
                    ui_state=ui_state, core=core, engine_state=engine_state,
                    ops_channel=ops_channel, publish_cache=publish_cache,
                    outreach_state=outreach_state,
                    alert_service=alert_service,
                    runner_state=runner_state,
                    inline_cache=inline_cache,
                )
                dp = Dispatcher(storage=MemoryStorage())
                dp.include_router(router)
                install_error_handler(dp, db)
                handlers = (len(router.message.handlers)
                            + len(router.callback_query.handlers))
                s.check(
                    "startup: UI router builds and registers handlers",
                    handlers > 20,
                    f"handlers={handlers}",
                )
            finally:
                await scheduler.stop()
            s.check(
                "startup: scheduler stops",
                not scheduler.scheduler.running,
            )
        finally:
            await db.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def smoke_backup(s: Smoke) -> None:
    from service import backup
    from service.db import SCHEMA

    work = tempfile.mkdtemp(prefix="chatsum-smoke-backup-")
    try:
        src = os.path.join(work, "src.db")
        out = os.path.join(work, "backup")
        dst = os.path.join(work, "dst.db")
        con = sqlite3.connect(src)
        con.executescript(SCHEMA)
        con.execute(
            "INSERT INTO users (tg_user_id, username, plan, msg_limit, "
            "msg_used, pub_used, is_admin, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (1, "smoke", "quota", 100, 40, 1, 0,
             "2026-11-01T00:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO chats (owner_id, chat_id, username, reader, "
            "added_at) VALUES (?,?,?,?,?)",
            (1, -1001, "smoke_chat", "guest", "2026-11-01T00:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO events (ts, tg_user_id, kind, detail) "
            "VALUES (?,?,?,?)",
            ("2026-11-01T05:00:00+00:00", 1, "register", "plan=quota"),
        )
        con.execute(
            "INSERT INTO summaries (owner_id, chat_id, created_at, period) "
            "VALUES (?,?,?,?)",
            (1, -1001, "2026-11-04T00:00:00+00:00", "3h"),
        )
        con.commit()
        con.close()

        try:
            stats = backup.export(src, out)
        except BaseException as exc:
            s.check("backup: export", False, f"{type(exc).__name__}: {exc}")
            return
        s.check(
            "backup: export writes state and events",
            "users" in stats["state_changed"]
            and "summaries" in stats["state_changed"]
            and stats["events_added"] == 1,
            stats,
        )
        second = backup.export(src, out)
        s.check(
            "backup: repeated export is idempotent",
            second["state_changed"] == [] and second["events_added"] == 0,
            second,
        )
        try:
            counts = backup.restore(out, dst)
        except BaseException as exc:
            s.check("backup: restore", False, f"{type(exc).__name__}: {exc}")
            return
        restored = sqlite3.connect(dst)
        try:
            integrity = restored.execute("PRAGMA integrity_check").fetchone()[0]
            users = restored.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            chats = restored.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            events = restored.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            restored.close()
        s.check(
            "backup: restore returns counts and good integrity",
            counts.get("users") == 1 and counts.get("chats") == 1
            and counts.get("events") == 1
            and users == 1 and chats == 1 and events == 1
            and integrity == "ok",
            (counts, users, chats, events, integrity),
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def smoke_e2e(s: Smoke) -> None:
    _build_in_process_env()
    import main as bot
    from service import (alerts, bootstrap, engine, inline_publish, ops,
                         publish, runner, ui_summary)
    from service.db import Database
    from service.scheduler import ScheduleRunner

    work = tempfile.mkdtemp(prefix="chatsum-smoke-e2e-")
    original_run = bot.run_analysis
    original_publisher = runner.BotApiPublisher
    try:
        db_path = os.path.join(work, "smoke.db")
        env = _offline_env(db_path)
        cfg, core = bootstrap.build_runtime(
            env=env, settings_file="",
            model_config_file=str(REPO_ROOT / "MODEL_CONFIG.txt"))

        class _Bot:
            async def send_message(self, *args, **kwargs):
                return None

            async def send_document(self, *args, **kwargs):
                return None

            async def delete_message(self, *args, **kwargs):
                return True

        class _Msg:
            def __init__(self):
                self.sent = []
                self.markups = []

            async def answer(self, text=None, **kwargs):
                self.sent.append(text)
                self.markups.append(kwargs.get("reply_markup"))

        class _State:
            def __init__(self):
                self.data = {}

            async def get_data(self):
                return dict(self.data)

            async def update_data(self, **kwargs):
                self.data.update(kwargs)

            async def clear(self):
                self.data.clear()

        class _User:
            def __init__(self, uid):
                self.id = uid
                self.username = "smoke"

        class _FakePublisher:
            def __init__(self, bot_obj, chat_id, thread_id=None):
                self.chat_id = chat_id
                self.thread_id = thread_id
                self.artifacts = []
                self.history_files = []
                self.document_file_ids = []
                self.source_file = None
                self.rich_parts = []
                self.rich_source = None
                self.delivered = []

            async def send_rich(self, html, **kwargs):
                self.delivered.append(html)
                self.rich_parts.append(html)

        publisher_instances = []

        def _fake_publisher(bot_obj, chat_id, thread_id=None):
            inst = _FakePublisher(bot_obj, chat_id, thread_id)
            publisher_instances.append(inst)
            return inst

        runner.BotApiPublisher = _fake_publisher

        async def fake_run_analysis(**kwargs):
            publisher = kwargs["publisher"]
            sink = kwargs["usage_sink"]
            meta = kwargs.get("report_meta")
            await publisher.send_rich("<p>smoke summary</p>")
            sink.update({
                "messages": 3,
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "model": "smoke-model",
            })
            if meta is not None:
                meta["chat_lang"] = "ru"
            return True

        bot.run_analysis = fake_run_analysis
        db = await Database(db_path).connect()
        try:
            await db.upsert_user(1, "smoke_admin", is_admin=True,
                                 signup_messages=100)
            await db.add_chat(1, -1001, "smoke_chat", reader="admin")
            await db.upsert_membership(
                "admin", -1001, username="smoke_chat",
                title="Smoke chat", join_state="joined")
            row_id = (await db.list_chats(1, "admin"))[0]["id"]
            chat_row = await db.get_chat_for_owner_reader(row_id, 1, "admin")
            await db.add_schedule(1, -1001, "09:00", "24h",
                                  username="smoke_chat", title="Smoke chat")

            fake_bot = _Bot()
            ops_channel = ops.OpsChannel(fake_bot, cfg, db)
            alert_service = alerts.AlertService(fake_bot, cfg, db, ops_channel)
            publish_cache = publish.PublishCache()
            inline_cache = inline_publish.InlineCache()
            runner_state = runner.RunnerState()
            scheduler = ScheduleRunner(
                core, ops_channel, cfg, db, fake_bot, {},
                publish_cache=publish_cache,
                alert_service=alert_service,
                runner_state=runner_state,
                inline_cache=inline_cache,
            )
            await scheduler.start()
            try:
                jobs = [job for job in scheduler.scheduler.get_jobs()
                        if job.id.startswith("sched:")]
                s.check("e2e: schedule row becomes a scheduler job",
                        len(jobs) == 1, [job.id for job in jobs])
            finally:
                await scheduler.stop()

            parsed = bot.parse_chat_command_args("sum 100")
            target = _Msg()
            state = _State()
            ok = await ui_summary._run_summary(
                core, ops_channel, alert_service, runner_state, target,
                fake_bot, db, cfg, {"admin": object()},
                _User(1), chat_row, parsed, state=state,
                publish_cache=publish_cache, inline_cache=inline_cache,
            )
            s.check("e2e: summary completes through UI runner", ok is True, ok)
            delivered = publisher_instances and publisher_instances[-1].delivered
            s.check("e2e: fake publisher receives the summary",
                    bool(delivered) and "<p>smoke summary</p>" in delivered,
                    delivered)
            summaries = await db.list_summaries(1, -1001)
            payload = summaries[0]["pub_payload"] if summaries else ""
            s.check("e2e: summary history is stored with publisher payload",
                    len(summaries) == 1
                    and "smoke summary" in (payload or "")
                    and int(summaries[0]["messages"] or 0) == 3,
                    summaries)
            user = await db.get_user(1)
            s.check("e2e: quota accounting is recorded",
                    int(user["msg_used"]) == 3, dict(user))
            events = [e["kind"] for e in await db.list_events(20, 0,
                                                              tg_user_id=1)]
            s.check("e2e: run is journaled",
                    "summary_start" in events and "summary_done" in events,
                    events)
        finally:
            await db.close()
    finally:
        bot.run_analysis = original_run
        runner.BotApiPublisher = original_publisher
        shutil.rmtree(work, ignore_errors=True)


async def smoke_live(s: Smoke, service_name: str = "", since: str = "10 minutes ago") -> None:
    from env_bootstrap import load_env_file_once
    load_env_file_once()
    from service import bootstrap

    try:
        cfg, core = bootstrap.build_runtime()
    except BaseException as exc:
        s.check("live: config and core build", False,
                f"{type(exc).__name__}: {exc}")
        return
    s.check("live: config and core build", hasattr(core, "current_model"))

    db_path = Path(cfg.db_path or "bot_service.db")
    if not db_path.is_absolute():
        db_path = REPO_ROOT / db_path
    if not db_path.is_file():
        s.check("live: database file exists", False, str(db_path))
    else:
        try:
            uri = f"file:{db_path}?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=10)
            try:
                integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
                has_users = con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='users'").fetchone()
            finally:
                con.close()
            s.check("live: database integrity is ok and schema is present",
                    integrity == "ok" and has_users is not None,
                    (integrity, has_users))
        except BaseException as exc:
            s.check("live: database integrity is ok and schema is present",
                    False, f"{type(exc).__name__}: {exc}")

    from aiogram import Bot
    bot = Bot(cfg.bot_api_token)
    try:
        try:
            me = await asyncio.wait_for(bot.get_me(), timeout=30)
            s.check("live: Bot API getMe works",
                    bool(getattr(me, "id", 0)) and bool(me.username))
        except BaseException as exc:
            s.check("live: Bot API getMe works", False,
                    f"{type(exc).__name__}: {exc}")
    finally:
        await bot.session.close()

    from telethon import TelegramClient
    from telethon.sessions import StringSession
    sessions = [("admin", cfg.admin_session)]
    for slot, session in (cfg.guest_sessions or ((1, cfg.guest_session),)):
        sessions.append((f"guest slot {slot}", session))
    seen_ids = {}
    for label, session in sessions:
        client = TelegramClient(
            StringSession(session), core.api_id, core.api_hash)
        try:
            await asyncio.wait_for(client.connect(), timeout=30)
            authorized = await asyncio.wait_for(
                client.is_user_authorized(), timeout=30)
            if authorized:
                me = await asyncio.wait_for(client.get_me(), timeout=30)
                uid = int(getattr(me, "id", 0) or 0)
                duplicate = uid in seen_ids if uid else False
                seen_ids.setdefault(uid, label)
                s.check(
                    f"live: reader session {label} is authorized",
                    authorized and uid > 0 and not duplicate,
                    f"authorized={authorized} duplicate={duplicate}",
                )
            else:
                s.check(f"live: reader session {label} is authorized", False)
        except BaseException as exc:
            s.check(f"live: reader session {label} is authorized", False,
                    f"{type(exc).__name__}: {exc}")
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    if cfg.rag_enabled:
        try:
            from core.embeddings import (EmbeddingError, LocalEmbedder,
                                         profile_from_core)
            from tools.rag_model import ensure_model
            profile = profile_from_core(core)
            model_dir = str(cfg.rag_model_dir)
            ensure_model(profile, model_dir, verify_only=True)
            s.check("live: RAG model manifest is valid", True)
            embedder = LocalEmbedder(profile, model_dir, threads=1,
                                     batch_size=2)
            try:
                query = await embedder.embed_query("когда выйдет релиз?")
                passages = await embedder.embed_passages([
                    "Релиз выйдет в пятницу после обеда.",
                    "Обсуждали рецепт борща и покупку продуктов.",
                ])
                import numpy as np
                query_vec = np.asarray(query.vectors[0], dtype=np.float32)
                scores = [
                    float(np.dot(query_vec, np.asarray(v, dtype=np.float32)))
                    for v in passages.vectors
                ]
                s.check(
                    "live: RAG embedding produces a relevant ranking",
                    len(query.vectors[0]) == profile.dimension
                    and scores[0] > scores[1],
                    scores,
                )
            finally:
                embedder.close()
        except BaseException as exc:
            s.check("live: RAG model is usable", False,
                    f"{type(exc).__name__}: {exc}")
    else:
        s.skip("live: RAG model smoke", "BOT_RAG_ENABLED is off")

    if service_name:
        try:
            active = subprocess.run(
                ["systemctl", "is-active", "--quiet", service_name],
                timeout=10, check=False)
            s.check("live: systemd service is active",
                    active.returncode == 0, f"returncode={active.returncode}")
            log = subprocess.run(
                ["journalctl", "-u", service_name, "--since", since,
                 "-n", "200", "--no-pager"],
                capture_output=True, text=True, timeout=10, check=False)
            recent = log.stdout or ""
            s.check("live: recent service log has no traceback",
                    "Traceback (most recent call last)" not in recent)
        except FileNotFoundError:
            s.skip("live: systemd/log check", "systemctl/journalctl not found")
        except BaseException as exc:
            s.check("live: systemd/log check", False,
                    f"{type(exc).__name__}: {exc}")


async def _run_offline(s: Smoke) -> None:
    await smoke_startup(s)
    smoke_backup(s)
    await smoke_e2e(s)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", nargs="?", default="offline",
        choices=("offline", "startup", "backup", "e2e", "live"))
    parser.add_argument(
        "--service", default="",
        help="systemd unit name for the live log/service check")
    parser.add_argument(
        "--since", default="10 minutes ago",
        help="journalctl --since window for the live log check")
    args = parser.parse_args(argv)

    s = Smoke()
    if args.mode == "offline":
        asyncio.run(_run_offline(s))
    elif args.mode == "startup":
        asyncio.run(smoke_startup(s))
    elif args.mode == "backup":
        smoke_backup(s)
    elif args.mode == "e2e":
        asyncio.run(smoke_e2e(s))
    elif args.mode == "live":
        asyncio.run(smoke_live(s, service_name=args.service, since=args.since))

    print()
    if s.failed:
        print(f"SMOKE FAILED: {len(s.failed)} check(s): {s.failed}")
        return 1
    print(f"SMOKE OK: passed={s.passed} skipped={s.skipped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
