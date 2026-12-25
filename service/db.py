"""SQLite state for the bot service (aiosqlite).

The DB is the source of truth for per-user state (plan §5). All writes are
upserts. Day keys are MSK strings (see service.quota.day_key).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiosqlite

from service.log import ev

from service.db_common import (DELIVERY_FORMATS, DEFAULT_DELIVERY,  # noqa: F401
                               USER_ORDERS, DEFAULT_USER_ORDER, USER_FILTERS,
                               SQLITE_BUSY_TIMEOUT_MS, SQLITE_BUSY_TIMEOUT_SEC,
                               _user_filter_sql, _utcnow_iso, _msknow_iso,
                               EVENT_DETAIL_MAX)
from service.db_schema import (SCHEMA, RAG_FTS_SCHEMA, RAG_FTS_TABLE_SQL,  # noqa: F401  (re-export facade)
                               RAG_FTS_TRIGGERS_SCHEMA, RAG_CLEANUP_SCHEMA,
                               fts_ddl_needs_prefix_migration)
from service.db_users import UsersQueries
from service.db_payments import PaymentsQueries
from service.db_invites import InvitesQueries
from service.db_chats import ChatQueries
from service.db_summaries import SummaryQueries
from service.db_publications import PublicationQueries
from service.db_share import ShareQueries
from service.db_prefs import PrefsQueries
from service.db_memberships import MembershipQueries
from service.db_schedules import ScheduleQueries
from service.db_journal import JournalQueries
from service.db_settings import SettingsQueries
from service.db_outreach import OutreachQueries
from service.db_rag import RagQueries


class Database(UsersQueries, PaymentsQueries, InvitesQueries, ChatQueries, SummaryQueries, PublicationQueries, ShareQueries, PrefsQueries, MembershipQueries, ScheduleQueries, JournalQueries, SettingsQueries, OutreachQueries, RagQueries):
    def __init__(self, path: str = "bot_service.db"):
        self.path = path
        self._db: Optional[aiosqlite.Connection] = None
        self.rag_fts_enabled: bool = False

    # ── lifecycle ──────────────────────────────────────────────────────────
    async def connect(self) -> "Database":
        self._db = await aiosqlite.connect(
            self.path, timeout=SQLITE_BUSY_TIMEOUT_SEC)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute(
            f"PRAGMA busy_timeout = {int(SQLITE_BUSY_TIMEOUT_MS)}")
        await self._migrate_legacy_schema()
        await self._db.executescript(SCHEMA)
        # FTS5 is optional at the SQLite build level: the base schema never
        # creates a virtual table, so a build without FTS5 still starts. Only
        # the FTS table and its cleanup triggers (or the no-FTS cleanup
        # triggers) are added after probing support.
        self.rag_fts_enabled = await self._probe_fts5()
        # Recreate cleanup triggers every connect: a DB first opened on a
        # no-FTS SQLite build must not keep the no-FTS trigger body after a
        # later move to an FTS-enabled build (and vice versa).
        await self._db.executescript(
            "DROP TRIGGER IF EXISTS rag_chats_delete;"
            "DROP TRIGGER IF EXISTS rag_chats_topic_update;")
        if self.rag_fts_enabled:
            # Create the virtual table only when absent; repeated connects
            # must not execute CREATE VIRTUAL TABLE / rebuild the FTS index.
            cur = await self._db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' "
                "AND name='rag_chunks_fts'")
            row = await cur.fetchone()
            if row is None:
                await self._db.execute(RAG_FTS_TABLE_SQL)
            await self._migrate_rag_fts_prefix()
            await self._db.executescript(RAG_FTS_TRIGGERS_SCHEMA)
        else:
            await self._db.executescript(RAG_CLEANUP_SCHEMA)
        await self._db.commit()
        return self

    async def _migrate_rag_fts_prefix(self) -> None:
        """Rebuild an old FTS table without prefix indexes, idempotently."""
        cur = await self._db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='rag_chunks_fts'")
        row = await cur.fetchone()
        if row is None or not fts_ddl_needs_prefix_migration(row[0]):
            return
        await self._db.execute("BEGIN")
        try:
            await self._db.execute("DROP TABLE rag_chunks_fts")
            await self._db.execute(RAG_FTS_TABLE_SQL)
            await self._db.execute(
                "INSERT INTO rag_chunks_fts(rowid, text) "
                "SELECT id, text FROM rag_chunks")
            await self._db.commit()
        except Exception:
            await self._db.rollback()
            raise

    async def _probe_fts5(self) -> bool:
        try:
            cur = await self._db.execute(
                "SELECT sqlite_compileoption_used('ENABLE_FTS5')")
            row = await cur.fetchone()
            if row and int(row[0] or 0):
                return True
        except Exception:
            pass
        try:
            await self._db.execute(
                "CREATE VIRTUAL TABLE temp.__rag_fts5_probe USING fts5(x)")
            await self._db.execute("DROP TABLE temp.__rag_fts5_probe")
            return True
        except Exception:
            try:
                await self._db.execute(
                    "DROP TABLE IF EXISTS temp.__rag_fts5_probe")
            except Exception:
                pass
            return False

    async def _table_columns(self, name: str) -> Optional[set]:
        """Column names of a table, or None if the table does not exist."""
        cur = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
        if await cur.fetchone() is None:
            return None
        cur = await self._db.execute(f"PRAGMA table_info({name})")
        return {row[1] for row in await cur.fetchall()}

    async def _table_pk(self, name: str) -> set:
        cur = await self._db.execute(f"PRAGMA table_info({name})")
        return {row[1] for row in await cur.fetchall() if row[5]}

    async def _migrate_legacy_schema(self) -> None:
        """Drop legacy chat tables keyed by username (stage-1 / stage-2).

        Stage-1 stored membership inside `chats` (columns chat_id/join_state);
        stage-2 keyed `chats`/`memberships`/`schedules` by username. The service
        now addresses chats by Telegram chat_id (public and private alike), so
        both old shapes are dropped and users re-add their chats once. There is
        no production data yet.
        """
        cols = await self._table_columns("chats")
        if cols is not None and ("chat_id" not in cols or "join_state" in cols):
            print("⚠️  chats: старая схема — пересоздаю под ключ chat_id")
            await self._db.execute("DROP TABLE chats")
        if "username" in await self._table_pk("memberships"):
            print("⚠️  memberships: старая схема — пересоздаю под ключ chat_id")
            await self._db.execute("DROP TABLE memberships")
        scol = await self._table_columns("schedules")
        if scol is not None and "chat_id" not in scol:
            print("⚠️  schedules: старая схема — пересоздаю под ключ chat_id")
            await self._db.execute("DROP TABLE schedules")
        # `filters` became per-chat (each chat keeps its own excluded/priority
        # lists). Legacy rows were per user and applied to every chat, so the
        # table is rebuilt keyed by chat and each legacy row is copied to every
        # chat that user had — nothing changes until a list is edited.
        fcols = await self._table_columns("filters")
        if fcols is not None and "chat_id" not in fcols:
            print("⚠️  filters: добавляю chat_id — списки становятся початовыми")
            await self._db.execute(
                "CREATE TABLE filters_new ("
                " owner_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,"
                " kind TEXT NOT NULL, value TEXT NOT NULL,"
                " PRIMARY KEY (owner_id, chat_id, kind, value))")
            if await self._table_columns("chats") is not None:
                await self._db.execute(
                    "INSERT OR IGNORE INTO filters_new (owner_id, chat_id, kind, value) "
                    "SELECT f.owner_id, c.chat_id, f.kind, f.value "
                    "FROM filters f JOIN chats c ON c.owner_id = f.owner_id")
            await self._db.execute("DROP TABLE filters")
            await self._db.execute("ALTER TABLE filters_new RENAME TO filters")
        # `prefs` gained the delivery format after it was first shipped: an
        # existing table is extended in place (no data to migrate).
        prefs_cols = await self._table_columns("prefs")
        if prefs_cols is not None:
            if "delivery" not in prefs_cols:
                print("⚠️  prefs: добавляю колонку delivery")
                await self._db.execute("ALTER TABLE prefs ADD COLUMN delivery TEXT")
            # `prefs` gained the manual UI language too (the /language switch);
            # NULL means "not chosen by hand" — the Telegram language decides.
            if "language" not in prefs_cols:
                print("⚠️  prefs: добавляю колонку language")
                await self._db.execute("ALTER TABLE prefs ADD COLUMN language TEXT")
            if "pinned_msg_id" not in prefs_cols:
                print("⚠️  prefs: добавляю колонку pinned_msg_id")
                await self._db.execute(
                    "ALTER TABLE prefs ADD COLUMN pinned_msg_id INTEGER")
        # `share_bonus` gained the delayed re-check after it was first shipped:
        # the proof message and the amount actually returned are remembered, so
        # the refund can be voided if the copy disappears. Old rows stay
        # 'kept' — no re-check was promised when they were paid.
        bonus_cols = await self._table_columns("share_bonus")
        if bonus_cols is not None:
            for column, ddl in (
                    ("msg_id", "ALTER TABLE share_bonus ADD COLUMN msg_id INTEGER"),
                    ("refunded", "ALTER TABLE share_bonus ADD COLUMN refunded INTEGER"),
                    ("state", "ALTER TABLE share_bonus ADD COLUMN state TEXT "
                              "NOT NULL DEFAULT 'kept'"),
                    ("recheck_at", "ALTER TABLE share_bonus ADD COLUMN recheck_at TEXT"),
                    ("checked_at", "ALTER TABLE share_bonus ADD COLUMN checked_at TEXT")):
                if column not in bonus_cols:
                    print(f"⚠️  share_bonus: добавляю колонку {column}")
                    await self._db.execute(ddl)
        # `schedules` gained the weekdays and the «few new messages» condition
        # after it was first shipped; an existing table is extended in place.
        # NULL in both means the old behaviour: every day, no condition.
        # Re-read: the legacy check above may have dropped the table.
        schd_cols = await self._table_columns("schedules")
        if schd_cols is not None:
            if "days" not in schd_cols:
                print("⚠️  schedules: добавляю колонку days")
                await self._db.execute("ALTER TABLE schedules ADD COLUMN days TEXT")
            if "min_messages" not in schd_cols:
                print("⚠️  schedules: добавляю колонку min_messages")
                await self._db.execute(
                    "ALTER TABLE schedules ADD COLUMN min_messages INTEGER")
            # When the threshold was last counted (`scheduler.count_check`):
            # the work queue of the «no time, by threshold» schedules is read
            # by it, so the oldest check goes first.
            if "last_count_at" not in schd_cols:
                print("⚠️  schedules: добавляю колонку last_count_at")
                await self._db.execute(
                    "ALTER TABLE schedules ADD COLUMN last_count_at TEXT")
        # `publications` gained the «replies looked at» clock when the campaign
        # started reporting replies to its digests into the ops «Письма» topic
        # (23.11.2026). NULL means «never looked», so the first pass covers the
        # week's publications once.
        pubc = await self._table_columns("publications")
        if pubc is not None and "replies_checked_at" not in pubc:
            print("⚠️  publications: добавляю колонку replies_checked_at")
            await self._db.execute(
                "ALTER TABLE publications ADD COLUMN replies_checked_at TEXT")
        # `chats` gained the per-chat publish switch after it was first
        # shipped; an existing table is extended in place (default off).
        # Re-read: the legacy check above may have dropped the table.
        colc = await self._table_columns("chats")
        if colc is not None and "publish_source" not in colc:
            print("⚠️  chats: добавляю колонку publish_source")
            await self._db.execute(
                "ALTER TABLE chats ADD COLUMN publish_source INTEGER NOT NULL DEFAULT 0")
        # `chats` gained the per-chat READER account after the pool appeared:
        # one user's chats may be served by different accounts. An old row keeps
        # '' — «the owner's own reader», which is what it meant — and
        # `backfill_chat_readers` pins that meaning during the next startup.
        colc = await self._table_columns("chats")
        if colc is not None and "reader" not in colc:
            print("⚠️  chats: добавляю колонку reader")
            await self._db.execute(
                "ALTER TABLE chats ADD COLUMN reader TEXT NOT NULL DEFAULT ''")
        # `chats` gained the «last opened summary» marker (the 🔥 badge) after
        # it was first shipped; extend in place and backfill it with the
        # current newest summary, so the upgrade itself does not mark all
        # existing summaries as unread.
        colc = await self._table_columns("chats")
        if colc is not None and "seen_summary_id" not in colc:
            print("⚠️  chats: добавляю колонку seen_summary_id")
            await self._db.execute(
                "ALTER TABLE chats ADD COLUMN seen_summary_id INTEGER NOT NULL DEFAULT 0")
            if await self._table_columns("summaries") is not None:
                await self._db.execute(
                    "UPDATE chats SET seen_summary_id = COALESCE("
                    "  (SELECT MAX(s.id) FROM summaries s "
                    "   WHERE s.owner_id = chats.owner_id "
                    "     AND s.chat_id = chats.chat_id), 0)")
        # `chats` gained the forum topic (22.11.2026): a forum holds separate
        # conversations, and a digest of the mixed feed mixes them. NULL in both
        # columns keeps the old meaning — the whole chat.
        colc = await self._table_columns("chats")
        if colc is not None:
            for column, ddl in (("topic_id", "INTEGER"),
                                ("topic_title", "TEXT"),
                                ("left_at", "TEXT")):
                if column not in colc:
                    print(f"⚠️  chats: добавляю колонку {column}")
                    await self._db.execute(
                        f"ALTER TABLE chats ADD COLUMN {column} {ddl}")
        # `outreach_targets` gained the content probe's verdict after the first
        # campaign was already running; extend in place (NULL = never probed).
        tcols = await self._table_columns("outreach_targets")
        if tcols is not None:
            # The reader ACCOUNT that serves this target (campaign accounts are
            # several now, READERS.txt). An empty value means "the campaign
            # owner's account", which is what every row written before the pool
            # means — so the upgrade changes nothing by itself.
            if "reader" not in tcols:
                print("⚠️  outreach_targets: добавляю колонку reader")
                await self._db.execute(
                    "ALTER TABLE outreach_targets ADD COLUMN reader TEXT NOT NULL DEFAULT ''")
            for column in ("probe_verdict", "probe_note"):
                if column not in tcols:
                    print(f"⚠️  outreach_targets: добавляю колонку {column}")
                    await self._db.execute(
                        f"ALTER TABLE outreach_targets ADD COLUMN {column} TEXT")
            # Forums: the setting, the chosen topic and its last state. An
            # existing target starts with `topics = 1`, which is exactly the
            # decided default (docs/chat_select.md); no row is rewritten.
            for column, ddl in (
                    ("topics", "INTEGER NOT NULL DEFAULT 1"),
                    ("topic_id", "INTEGER"),
                    ("topic_title", "TEXT"),
                    ("topic_state", "TEXT"),
                    # A forum with no live topic waits two days before it is
                    # refused and left (owner's rule, 1.12.2026): the column is
                    # the start of that wait.
                    ("topic_none_since", "TEXT"),
                    # Leaving a refused chat became a step of its own on
                    # 17.11.2026: the account gives the subscription slot back
                    # instead of holding chats it will never serve.
                    ("left_at", "TEXT"),
                    # The campaign's minimum owed its own counter: a skip is
                    # neither a post nor a failure, and without it a quiet chat
                    # is indistinguishable from a broken one.
                    ("posts_skipped", "INTEGER NOT NULL DEFAULT 0"),
                    ("last_skip_at", "TEXT"),
                    ("last_skip_note", "TEXT"),
                    # A chat the account cannot even FIND is retried a few
                    # times before it is called dead: the counter is what turns
                    # «our lookup failed» into «the chat is gone».
                    ("verify_attempts", "INTEGER NOT NULL DEFAULT 0"),
                    # Consent and contacts (18.11.2026): the campaign stopped
                    # treating «the admin has not objected» as consent.
                    ("consent", "TEXT"),
                    ("consent_at", "TEXT"),
                    ("admin_contact", "TEXT"),
                    ("contacts_at", "TEXT"),
                    ("fit_score", "INTEGER"),
                    ("fit_note", "TEXT"),
                    ("fit_at", "TEXT"),
                    ("gate_bot", "TEXT"),
                    ("invite_link", "TEXT"),
                    # How many times the chat's anti-spam bot reported our
                    # account as spam; the SECOND is a permanent stop
                    # (owner's rule, 3.12.2026), so the counter must outlive
                    # the reason the row carries.
                    ("mutes", "INTEGER NOT NULL DEFAULT 0")):
                if column not in tcols:
                    print(f"⚠️  outreach_targets: добавляю колонку {column}")
                    await self._db.execute(
                        f"ALTER TABLE outreach_targets ADD COLUMN {column} {ddl}")

        # `outreach_letters` gained the review stamp when the owner asked to
        # read every letter before it leaves his account (20.11.2026).
        lcols = await self._table_columns("outreach_letters")
        if lcols is not None and "notified_at" not in lcols:
            print("⚠️  outreach_letters: добавляю колонку notified_at")
            await self._db.execute(
                "ALTER TABLE outreach_letters ADD COLUMN notified_at TEXT")
        # «return» / «deal»: the campaign stopped writing cold first-touch
        # letters to chats that publish fine (21.11.2026). An existing letter
        # was written under the old rule, and its default is the safe one.
        if lcols is not None and "purpose" not in lcols:
            print("⚠️  outreach_letters: добавляю колонку purpose")
            await self._db.execute(
                "ALTER TABLE outreach_letters ADD COLUMN purpose TEXT "
                "NOT NULL DEFAULT 'return'")

        # `chats` gained the outreach campaign mark (docs/chat_select.md) after it was
        # first shipped; extend in place. NULL means "an ordinary chat", so an
        # existing row is unchanged and the personal list shows exactly what it
        # showed before.
        colc = await self._table_columns("chats")
        if colc is not None and "campaign" not in colc:
            print("⚠️  chats: добавляю колонку campaign")
            await self._db.execute("ALTER TABLE chats ADD COLUMN campaign TEXT")
        # `summaries` gained the «Опубликовать» payload after it was first
        # shipped («Опубликовать» posts the finished summary into its source
        # chat on demand). Old rows keep NULL: their summary can no longer be
        # published from the button, the history still works.
        scols = await self._table_columns("summaries")
        if scols is not None and "pub_payload" not in scols:
            print("⚠️  summaries: добавляю колонку pub_payload")
            await self._db.execute(
                "ALTER TABLE summaries ADD COLUMN pub_payload TEXT")
        # `messages` — the charge of the run: the share refund returns half of
        # it. Old rows keep NULL: a summary made before this column has no
        # base for a refund, and crediting a guess would be worse.
        if scols is not None and "messages" not in scols:
            print("⚠️  summaries: добавляю колонку messages")
            await self._db.execute(
                "ALTER TABLE summaries ADD COLUMN messages INTEGER")
        # `users` switched from a day-based trial to a message quota: an
        # existing table is extended in place and old 'trial' rows become
        # 'quota' with an empty budget (access is granted explicitly).
        ucols = await self._table_columns("users")
        if ucols is not None and "msg_limit" not in ucols:
            print("⚠️  users: добавляю квоту сообщений (msg_limit/msg_used/pub_used)")
            await self._db.execute(
                "ALTER TABLE users ADD COLUMN msg_limit INTEGER NOT NULL DEFAULT 0")
            await self._db.execute(
                "ALTER TABLE users ADD COLUMN msg_used INTEGER NOT NULL DEFAULT 0")
            await self._db.execute(
                "ALTER TABLE users ADD COLUMN pub_used INTEGER NOT NULL DEFAULT 0")
            await self._db.execute(
                "UPDATE users SET plan = 'quota' WHERE plan = 'trial'")
        # «Образец саммари» opened: the second door into the full menu. A column
        # and not an event lookup, because every menu render asks this question.
        if ucols is not None and "sample_seen" not in ucols:
            print("⚠️  users: добавляю колонку sample_seen")
            await self._db.execute(
                "ALTER TABLE users ADD COLUMN sample_seen INTEGER NOT NULL DEFAULT 0")
        # The human name Telegram gives: a guest without an @username used to be
        # named by his numeric id in «Гости» and the alerts (07.12.2026).
        if ucols is not None and "display_name" not in ucols:
            print("⚠️  users: добавляю колонку display_name")
            await self._db.execute(
                "ALTER TABLE users ADD COLUMN display_name TEXT")
        if ucols is not None and "has_summary" not in ucols:
            print("⚠️  users: добавляю колонку has_summary")
            await self._db.execute(
                "ALTER TABLE users ADD COLUMN has_summary INTEGER NOT NULL DEFAULT 0")
            if await self._table_columns("summaries") is not None:
                await self._db.execute(
                    "UPDATE users SET has_summary = 1 WHERE tg_user_id IN "
                    "(SELECT DISTINCT owner_id FROM summaries)")
        # RAG freshness reconciliation state (Task 6A): idempotent migration.
        rcols = await self._table_columns("rag_chat_state")
        if rcols is not None:
            for column, ddl in (
                    ("last_sync_at", "ALTER TABLE rag_chat_state ADD COLUMN last_sync_at TEXT"),
                    ("sync_failures", "ALTER TABLE rag_chat_state ADD COLUMN sync_failures INTEGER NOT NULL DEFAULT 0"),
                    ("last_sync_error", "ALTER TABLE rag_chat_state ADD COLUMN last_sync_error TEXT")):
                if column not in rcols:
                    print(f"⚠️  rag_chat_state: добавляю колонку {column}")
                    await self._db.execute(ddl)
            await self._db.execute(
                "UPDATE rag_chat_state SET last_sync_at = last_indexed_at "
                "WHERE last_sync_at IS NULL AND last_indexed_at IS NOT NULL")
            if "archive_uid" not in rcols:
                print("⚠️  rag_chat_state: добавляю колонку archive_uid")
                await self._db.execute(
                    "ALTER TABLE rag_chat_state ADD COLUMN archive_uid TEXT")
            cur = await self._db.execute(
                "SELECT owner_id, chat_id FROM rag_chat_state "
                "WHERE archive_uid IS NULL OR archive_uid = ''")
            for row in await cur.fetchall():
                await self._db.execute(
                    "UPDATE rag_chat_state SET archive_uid = ? "
                    "WHERE owner_id = ? AND chat_id = ?",
                    (uuid.uuid4().hex, int(row["owner_id"]),
                     int(row["chat_id"])))
        # `memberships` gained the re-check schedule for pending join requests
        # (the chat's admins approve inside Telegram, so the service looks again
        # with a growing delay). Existing rows start as «due right away».
        mcols = await self._table_columns("memberships")
        if mcols is not None and "attempts" not in mcols:
            print("⚠️  memberships: добавляю attempts / next_check_at / pending_since")
            await self._db.execute(
                "ALTER TABLE memberships ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            await self._db.execute(
                "ALTER TABLE memberships ADD COLUMN next_check_at TEXT")
            await self._db.execute(
                "ALTER TABLE memberships ADD COLUMN pending_since TEXT")
        elif mcols is not None and "pending_since" not in mcols:
            print("⚠️  memberships: добавляю pending_since")
            await self._db.execute(
                "ALTER TABLE memberships ADD COLUMN pending_since TEXT")

        # «Who connected this chat» (22.11.2026): the admin panel's «чат для
        # гостей» now leaves the same work-list row as a guest's own add, and a
        # pending invite from the panel must not put the chat into the presser's
        # personal list when it is approved. Existing rows are a guest's add.
        gcols = await self._table_columns("guest_joins")
        if gcols is not None and "via" not in gcols:
            print("⚠️  guest_joins: добавляю колонку via")
            await self._db.execute("ALTER TABLE guest_joins ADD COLUMN via TEXT")
        pcols = await self._table_columns("pending_invites")
        if pcols is not None and "via" not in pcols:
            print("⚠️  pending_invites: добавляю колонку via")
            await self._db.execute(
                "ALTER TABLE pending_invites ADD COLUMN via TEXT")
        if pcols is not None and "title" not in pcols:
            print("⚠️  pending_invites: добавляю колонку title")
            await self._db.execute(
                "ALTER TABLE pending_invites ADD COLUMN title TEXT")

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

