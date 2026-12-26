"""Text backup of the service DB: a restorable state snapshot + event archive.

Why this exists: the SQLite file is *not* tracked in git (it is live binary
state, and it carries personal data), while the owner wants a restorable copy in
git as a disaster-recovery backup. So the DB is exported to plain CSV:

    backup/state/<table>.csv        full STATE snapshot, rewritten only when
                                    changed
    backup/state/summaries_payload.csv
                                    summaries.pub_payload, kept apart so the
                                    summary rows stay readable
    backup/events/YYYY-MM.csv       journal: rows are only ever added (the file
                                    is rewritten atomically from its own rows
                                    plus the new ones)

`state/` is the restore source (see `tools/backup_state.py restore`) and holds
*state*, not history: every table that the running service needs after a move
to a new server, including the chat pins (`chats.reader`, `chats.topic_id`,
`chats.topic_title`, `chats.left_at`), the campaign tables (`outreach_*`), the
publication health (`publications`, `publish_state`, `account_state`) and the
guest add records. Diagnostic tables (`ui_nav`, the screen trail) and the event
archive are NOT part of the snapshot: the owner does not need the logs to move
the bot, and `events/` is already the long-term archive.

The snapshot deliberately carries live invite links (`pending_invites`,
`guest_joins.ref`, `outreach_targets.invite_link`): the owner's decision of
2026-12-01 was "full fidelity, including invites". That makes the backup — and
its git history — as sensitive as the private chats it opens; it must stay in
the private repository and never be published.

NULL is an empty CSV field in both directions: this codebase stores absent
values as NULL, never as an empty string.

The export runs on a consistent read snapshot (one transaction, WAL), so a
payment that lands mid-export cannot produce a half-visible row.

Offsite copy (`git_commit_push`): when the owner switches it on, the same run
commits `backup/` and pushes the branch. The commit takes only the backup paths
(`git commit --only`), so the owner's staged work and uncommitted code stay out
of it, and nothing is ever pulled — a diverged branch is reported, not merged.
"""

from __future__ import annotations

import csv
import io
import os
import sqlite3
import subprocess
from collections import defaultdict

from service.db import SCHEMA
from service.db_common import (SQLITE_BUSY_TIMEOUT_MS,
                               SQLITE_BUSY_TIMEOUT_SEC)
from service.db_schema import (RAG_FTS_TRIGGERS_SCHEMA,
                               RAG_CLEANUP_SCHEMA, RAG_FTS_TABLE_SQL,
                               fts5_available,
                               fts_ddl_needs_prefix_migration)

STATE_SUBDIR = "state"
EVENTS_SUBDIR = "events"

# Canonical, restore-order table/column map. It is deliberately explicit (not
# PRAGMA-driven): the DB may carry legacy columns that the current schema no
# longer creates (`users.trial_until`, `prefs.publish_source`), and they must
# not break a restore into a fresh DB. Columns absent on either side are
# skipped; the export only reads what exists, the restore only writes what the
# target has.
TABLE_COLUMNS = {
    "users": ("tg_user_id", "username", "display_name", "plan", "msg_limit",
              "msg_used", "pub_used", "is_admin", "sample_seen",
              "has_summary", "created_at"),
    "invites": ("code", "created_by", "max_uses", "uses", "expires_at",
                "created_at"),
    # `reader` and the topic columns are the chat's pins: without them a
    # restored bot would read every chat with the owner's account and forget
    # which forum thread a digest belongs to.
    "chats": ("id", "owner_id", "chat_id", "username", "campaign",
              "publish_source", "reader", "seen_summary_id", "topic_id",
              "topic_title", "left_at", "added_at"),
    # `attempts`/`next_check_at`/`pending_since` are the join-request watcher:
    # a restored bot must not restart a two-day wait from zero.
    "memberships": ("reader", "chat_id", "username", "title", "join_state",
                    "joined_at", "attempts", "next_check_at", "pending_since"),
    "filters": ("owner_id", "chat_id", "kind", "value"),
    "schedules": ("id", "owner_id", "chat_id", "username", "title", "hhmm",
                  "period", "days", "min_messages", "last_count_at", "enabled"),
    "prefs": ("tg_user_id", "last_period", "delivery", "language",
              "pinned_msg_id", "updated_at"),
    # Runtime switches (the outreach pause): state, and cheap to carry.
    "settings": ("key", "value", "updated_at"),
    "payments": ("id", "tg_user_id", "messages", "stars", "payload",
                 "telegram_payment_charge_id", "provider_payment_charge_id",
                 "status", "created_at", "refunded_at"),
    # `messages` is the charge a share refund is computed from; without it a
    # restored pending refund would pay nothing.
    "summaries": ("id", "owner_id", "chat_id", "created_at", "period", "links",
                  "file_path", "messages"),
    # One row per paid refund, with the proof message and the delayed check.
    # Without this a restore would forget that a summary was already refunded
    # and the same refund could be claimed again.
    "share_bonus": ("id", "ts", "tg_user_id", "summary_id", "chat_id", "source",
                    "amount", "detail", "msg_id", "refunded", "state",
                    "recheck_at", "checked_at"),
    "usage": ("tg_user_id", "day", "summaries"),
    "token_usage": ("tg_user_id", "day", "runs", "prompt_tokens",
                    "completion_tokens", "total_tokens", "errors"),
    # ── campaign state ──────────────────────────────────────────────────────
    # The plan file is the spec, the DB is what happened. A restore without
    # these rows would re-join chats the campaign has already touched.
    "outreach_campaigns": ("campaign", "owner_id", "plan_hash", "source",
                           "enabled", "applied_at", "updated_at"),
    "outreach_targets": ("id", "campaign", "owner_id", "reader", "ref",
                         "chat_id", "username", "title", "language", "cluster",
                         "interval_hours", "period", "first_period",
                         "max_messages", "publish", "publish_format",
                         "join_mode", "priority", "spec_hash", "topics",
                         "topic_id", "topic_title", "topic_state",
                         "topic_none_since", "probe_verdict", "probe_note",
                         "join_state", "join_attempts", "last_join_error",
                         "joined_at", "left_at", "first_post", "posts_ok",
                         "posts_failed", "posts_skipped", "last_skip_at",
                         "last_skip_note", "verify_attempts", "last_post_at",
                         "consent", "consent_at", "admin_contact",
                         "contacts_at", "fit_score", "fit_note", "fit_at",
                         "gate_bot", "invite_link", "mutes", "last_error_class",
                         "next_run_at", "created_at", "updated_at"),
    "outreach_contacts": ("id", "owner_id", "chat_ref", "username", "title",
                          "role", "status", "account", "note", "referred_to",
                          "attempts", "last_out_at", "last_out_id",
                          "last_in_at", "last_in_id", "next_at", "created_at",
                          "updated_at"),
    "outreach_letters": ("id", "contact_id", "owner_id", "account", "body",
                         "status", "attempts", "notified_at", "purpose",
                         "due_at", "sent_at", "message_id", "error",
                         "created_at", "updated_at"),
    # ── publication health ──────────────────────────────────────────────────
    # Failure streaks, the chat's `blocked`/`removing` flag and an account
    # pause are state: without them the restored bot immediately repeats a
    # post into a chat that refused or deleted the previous one.
    "publications": ("id", "ts", "owner_id", "chat_id", "reader", "route",
                     "ok", "error_class", "detail", "msg_ids", "removed_at",
                     "replies_checked_at"),
    "publication_replies": ("id", "publication_id", "chat_id", "message_id",
                            "ts"),
    "publish_state": ("owner_id", "chat_id", "state", "fail_streak",
                      "last_class", "last_ok_at", "last_attempt_at",
                      "updated_at"),
    "account_state": ("reader", "state", "reason", "until", "updated_at"),
    # ── guest adds (live invite links — see the module docstring) ───────────
    "guest_joins": ("id", "owner_id", "reader", "ref", "chat_id", "username",
                    "title", "state", "reason", "via", "created_at",
                    "updated_at"),
    "pending_invites": ("id", "owner_id", "reader", "invite_hash", "title",
                        "attempts", "next_check_at", "created_at", "via"),
}
# summaries.pub_payload lives in its own file (see the module docstring).
PAYLOAD_TABLE = "summaries_payload"
PAYLOAD_COLUMNS = ("id", "pub_payload")
EVENT_COLUMNS = ("id", "ts", "tg_user_id", "kind", "detail")

# Events after which the offsite copy is pushed AT ONCE, without waiting for
# `BOT_BACKUP_GIT_INTERVAL_MIN`. The criterion is not "any change" (a summary
# only burns budget, and losing that is cheap) but "money or access changed":
# a payment, a grant, a refund, an invoice, an invite, a plan change. Losing
# those costs the owner or the user real money, while losing counters costs a
# few recalculated messages.
#
# A new event kind that touches the `payments`, `invites` or `users.plan` rows
# belongs here; leaving it out only delays the copy (the interval still fires),
# it does not lose it.
IMPORTANT_EVENT_KINDS = frozenset((
    "register",                       # a budget was granted to a new user
    "topup_paid", "topup_granted", "topup_refunded",
    "payment_invoice", "payment_rejected", "payment_support_request",
    "invite_created", "invite_redeemed", "invite_rejected",
    "admin_action",                   # plan, grant, invite revoke, model slot
))

# One line per row, LF endings: git diffs stay readable and the files open in
# Excel as well (Excel accepts LF). utf-8-sig (BOM) makes Excel pick UTF-8.
_LINETERMINATOR = "\n"


class BackupError(RuntimeError):
    """The backup/restore cannot continue (bad input, unsafe target)."""


# ── export ────────────────────────────────────────────────────────────────

def _table_columns(con: sqlite3.Connection, table: str) -> list:
    return [row[1] for row in con.execute(f"PRAGMA table_info({table})")]


def _connect_read(path: str) -> sqlite3.Connection:
    """Read-only connection when possible, plain one otherwise.

    Read-only is a discipline, not a hard requirement: under WAL a read-only
    connection needs a readable `-shm`, which is not guaranteed for a copy
    opened on another machine. The fallback never writes anything either.
    """
    try:
        con = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro",
                              uri=True, timeout=SQLITE_BUSY_TIMEOUT_SEC)
        con.execute(f"PRAGMA busy_timeout = {int(SQLITE_BUSY_TIMEOUT_MS)}")
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return con
    except sqlite3.Error:
        con = sqlite3.connect(path, timeout=SQLITE_BUSY_TIMEOUT_SEC)
        con.execute(f"PRAGMA busy_timeout = {int(SQLITE_BUSY_TIMEOUT_MS)}")
        return con


def _csv_text(header, rows) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator=_LINETERMINATOR)
    writer.writerow(header)
    writer.writerows([["" if value is None else value for value in row]
                      for row in rows])
    return buffer.getvalue()


def _write_file(path: str, text: str) -> None:
    """Writes through a temp file and `os.replace` (atomic, no half-written CSV).

    It also keeps the export working when the file belongs to another user:
    replacing needs write access to the directory, not to the file.
    """
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as handle:
        handle.write(text)
    os.replace(tmp, path)


def _write_if_changed(path: str, header, rows) -> bool:
    """Writes the file only when its content differs (git stays quiet)."""
    text = _csv_text(header, rows)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8-sig", newline="") as handle:
                if handle.read() == text:
                    return False
        except OSError:
            pass
    _write_file(path, text)
    return True


def _archived_event_id(events_dir: str) -> int:
    """Largest event id already present in the monthly archive (0 if none)."""
    if not os.path.isdir(events_dir):
        return 0
    max_id = 0
    for name in sorted(os.listdir(events_dir)):
        if not name.endswith(".csv"):
            continue
        try:
            with open(os.path.join(events_dir, name), encoding="utf-8-sig",
                      newline="") as handle:
                for row in csv.DictReader(handle):
                    try:
                        max_id = max(max_id, int(row.get("id") or 0))
                    except (TypeError, ValueError):
                        continue
        except OSError:
            continue
    return max_id


def _read_event_rows(path: str) -> list:
    """Rows (without the header) of one monthly archive file."""
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
    except OSError:
        return []
    return [row for row in rows[1:] if row]  # rows[0] is the header


def _append_events(events_dir: str, rows) -> int:
    """Adds new events to `YYYY-MM.csv` files; returns the rows written.

    A month file is rewritten (atomically) from its own rows plus the new ones,
    deduplicated by event id: it is still append-only in content, but the write
    does not depend on the file's owner and is crash-safe.
    """
    by_month = defaultdict(list)
    for row in rows:
        month = (row[1] or "")[:7] or "unknown"  # row[1] is `ts`
        by_month[month].append(row)
    written = 0
    for month in sorted(by_month):
        path = os.path.join(events_dir, f"{month}.csv")
        existing = _read_event_rows(path)
        known = {row[0] for row in existing if row}  # id is the first column
        fresh = [row for row in by_month[month] if str(row[0]) not in known]
        if not fresh:
            continue
        _write_file(path, _csv_text(EVENT_COLUMNS, existing + fresh))
        written += len(fresh)
    return written


def export(db_path: str, out_dir: str) -> dict:
    """Writes the CSV backup; returns {state_changed, events_added, out, ...}.

    `db_path` is read in one transaction (consistent snapshot). Files whose
    content did not change are left untouched.

    `important_events` (kinds, sorted) are the new events that cost money or
    access when lost (see `IMPORTANT_EVENT_KINDS`); the caller pushes the copy
    at once for those instead of waiting for its interval.
    """
    if not os.path.isfile(db_path):
        raise BackupError(f"database not found: {db_path}")
    state_dir = os.path.join(out_dir, STATE_SUBDIR)
    events_dir = os.path.join(out_dir, EVENTS_SUBDIR)
    os.makedirs(state_dir, exist_ok=True)
    os.makedirs(events_dir, exist_ok=True)

    changed = []
    con = _connect_read(db_path)
    try:
        con.execute("BEGIN")  # one consistent snapshot for every table
        snapshots = {}
        for table, columns in TABLE_COLUMNS.items():
            present = [column for column in columns
                       if column in _table_columns(con, table)]
            if not present:
                continue
            snapshots[table] = (present, con.execute(
                f"SELECT {', '.join(present)} FROM {table} ORDER BY 1, 2"
            ).fetchall())
        payload_rows = []
        if "pub_payload" in _table_columns(con, "summaries"):
            payload_rows = con.execute(
                "SELECT id, pub_payload FROM summaries "
                "WHERE pub_payload IS NOT NULL ORDER BY id").fetchall()
        last_event_id = _archived_event_id(events_dir)
        new_events = con.execute(
            "SELECT id, ts, tg_user_id, kind, detail FROM events "
            "WHERE id > ? ORDER BY id", (last_event_id,)).fetchall()
        con.commit()
    finally:
        con.close()

    for table, (columns, rows) in snapshots.items():
        if _write_if_changed(os.path.join(state_dir, f"{table}.csv"),
                             columns, rows):
            changed.append(table)
    if _write_if_changed(os.path.join(state_dir, f"{PAYLOAD_TABLE}.csv"),
                         PAYLOAD_COLUMNS, payload_rows):
        changed.append(PAYLOAD_TABLE)
    events_added = _append_events(events_dir, new_events)
    important = sorted({row[3] for row in new_events
                        if row[3] in IMPORTANT_EVENT_KINDS})
    return {"state_changed": changed, "events_added": events_added,
            "important_events": important, "out": out_dir}


# ── restore ───────────────────────────────────────────────────────────────

def _read_csv(path: str):
    """(header, rows) with empty fields mapped back to NULL."""
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return [], []
        rows = [[None if value == "" else value for value in row]
                for row in reader if row]
    return header, rows


def _is_empty(con: sqlite3.Connection) -> bool:
    tables = list(TABLE_COLUMNS) + ["events", "ui_nav", "rag_chat_state",
                                    "rag_messages", "rag_rebuild_messages",
                                    "rag_chunks", "rag_chunks_fts"]
    for table in tables:
        try:
            if con.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                return False
        except sqlite3.Error:
            continue
    return True


def _ensure_users_has_summary(con: sqlite3.Connection) -> None:
    """Add the derived `users.has_summary` column to an old-schema target.

    `SCHEMA` uses `CREATE TABLE IF NOT EXISTS`, so an existing pre-migration
    database keeps its old `users` table; restore recomputes this flag and
    must not fail on a missing column.
    """
    if "has_summary" not in _table_columns(con, "users"):
        con.execute(
            "ALTER TABLE users ADD COLUMN has_summary INTEGER NOT NULL DEFAULT 0")
        con.commit()


def restore(backup_dir: str, db_path: str, *, force: bool = False) -> dict:
    """Rebuilds the DB from `backup/state/*.csv` and `backup/events/*.csv`.

    The target schema comes from `service.db.SCHEMA`, so this works on a fresh
    machine. Refuses to touch a DB that already holds state unless `force=True`
    (which wipes the state/event tables first, so the result matches the
    snapshot). Returns per-table row counts.
    """
    state_dir = os.path.join(backup_dir, STATE_SUBDIR)
    events_dir = os.path.join(backup_dir, EVENTS_SUBDIR)
    if not os.path.isdir(state_dir):
        raise BackupError(f"no {STATE_SUBDIR}/ directory in {backup_dir}")

    con = sqlite3.connect(db_path, timeout=SQLITE_BUSY_TIMEOUT_SEC)
    con.execute(f"PRAGMA busy_timeout = {int(SQLITE_BUSY_TIMEOUT_MS)}")
    try:
        # Refuse a non-empty target BEFORE any schema/FTS mutation, so a
        # refused restore leaves the existing database logically unchanged.
        if not force and not _is_empty(con):
            raise BackupError(
                f"{db_path} already holds state; pass --force to replace it")
        con.executescript(SCHEMA)
        _ensure_users_has_summary(con)
        has_fts = fts5_available(con)
        con.executescript(
            "DROP TRIGGER IF EXISTS rag_chats_delete;"
            "DROP TRIGGER IF EXISTS rag_chats_topic_update;")
        if has_fts:
            row = con.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' "
                "AND name='rag_chunks_fts'").fetchone()
            if row is None:
                con.execute(RAG_FTS_TABLE_SQL)
            elif fts_ddl_needs_prefix_migration(row[0]):
                con.execute("BEGIN")
                try:
                    con.execute("DROP TABLE rag_chunks_fts")
                    con.execute(RAG_FTS_TABLE_SQL)
                    con.execute(
                        "INSERT INTO rag_chunks_fts(rowid, text) "
                        "SELECT id, text FROM rag_chunks")
                    con.commit()
                except Exception:
                    con.rollback()
                    raise
            con.executescript(RAG_FTS_TRIGGERS_SCHEMA)
        else:
            con.executescript(RAG_CLEANUP_SCHEMA)
        con.execute("BEGIN")
        counts = {}
        if force:
            # RAG archive is rebuildable and NOT in the snapshot. On an
            # existing DB it must be cleared explicitly, otherwise private
            # indexed text and vectors survive a restore that pretends to
            # replace the state.
            if has_fts:
                con.execute("DELETE FROM rag_chunks_fts")
            for table in ("rag_chunks", "rag_messages", "rag_rebuild_messages",
                          "rag_chat_state"):
                con.execute(f"DELETE FROM {table}")
        for table in TABLE_COLUMNS:
            if force:
                con.execute(f"DELETE FROM {table}")
            path = os.path.join(state_dir, f"{table}.csv")
            if not os.path.isfile(path):
                continue
            header, rows = _read_csv(path)
            target = set(_table_columns(con, table))
            columns = [column for column in header if column in target]
            if not columns:
                continue
            indexes = [header.index(column) for column in columns]
            values = [[row[i] if i < len(row) else None for i in indexes]
                      for row in rows]
            placeholders = ", ".join("?" * len(columns))
            con.executemany(
                f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) "
                f"VALUES ({placeholders})", values)
            counts[table] = len(values)

        payload_path = os.path.join(state_dir, f"{PAYLOAD_TABLE}.csv")
        if os.path.isfile(payload_path):
            header, rows = _read_csv(payload_path)
            id_at = header.index("id")
            payload_at = header.index("pub_payload")
            con.executemany(
                "UPDATE summaries SET pub_payload = ? WHERE id = ?",
                [(row[payload_at] if payload_at < len(row) else None,
                  row[id_at]) for row in rows])
            counts[PAYLOAD_TABLE] = len(rows)

        if force:
            con.execute("DELETE FROM events")
        archived = 0
        if os.path.isdir(events_dir):
            for name in sorted(os.listdir(events_dir)):
                if not name.endswith(".csv"):
                    continue
                header, rows = _read_csv(os.path.join(events_dir, name))
                target = set(_table_columns(con, "events"))
                columns = [column for column in header if column in target]
                if not columns:
                    continue
                indexes = [header.index(column) for column in columns]
                values = [[row[i] if i < len(row) else None for i in indexes]
                          for row in rows]
                placeholders = ", ".join("?" * len(columns))
                con.executemany(
                    f"INSERT OR REPLACE INTO events ({', '.join(columns)}) "
                    f"VALUES ({placeholders})", values)
                archived += len(values)
        counts["events"] = archived
        # `users.has_summary` is derived from the restored summaries: this
        # repairs old snapshots that predate the column and any snapshot whose
        # stored flag disagreed with its summary rows.
        con.execute(
            "UPDATE users SET has_summary = CASE WHEN EXISTS ("
            "  SELECT 1 FROM summaries s WHERE s.owner_id = users.tg_user_id"
            ") THEN 1 ELSE 0 END")
        con.commit()
        return counts
    finally:
        con.close()

# ── git: commit and push the CSV copy ─────────────────────────────────────

# A commit made by the service is recognisable on purpose: the owner's own
# commits stay his, and a glance at `git log` tells which ones are data.
GIT_AUTHOR_NAME = "ChatSum backup"
GIT_AUTHOR_EMAIL = "backup@chatsum.local"


class GitError(RuntimeError):
    """One git step failed; `str()` is the one-line reason for the admin."""


def _first_line(text: str, limit: int = 300) -> str:
    """First non-empty line of a git message, cut — enough for a journal line."""
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return "no output"


def _git_failure(text: str, limit: int = 300) -> str:
    """The useful part of a failed git push message.

    Git prints `To https://...` first, hiding the actual rejection (token scope,
    protected branch, non-fast-forward) on the next lines from `_first_line`.
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith(("!", "remote:", "fatal:", "error:")):
            return line[:limit]
    return _first_line(text, limit)


def _git(repo: str, args, *, env, timeout: int) -> subprocess.CompletedProcess:
    """Runs one git command; stdin is closed, so no prompt can block the run."""
    try:
        return subprocess.run(["git", "-C", repo, *args], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git {args[0]}: {type(exc).__name__}: {exc}") from exc


def _git_env(token: str = "") -> dict:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"   # asking for a password would hang
    env["GIT_CONFIG_NOSYSTEM"] = "1"   # /etc/gitconfig must not decide this
    env["LC_ALL"] = "C"                # stable, parseable messages
    if token:
        # Read by the credential helper below: the token stays out of argv, so
        # `ps` does not show it.
        env["CHATSUM_GIT_TOKEN"] = token
    return env


def _auth_args(token: str) -> list:
    """`-c` args: drop inherited helpers, then feed the token to git.

    An empty `credential.helper` resets the list, so a helper configured for
    the owner's account cannot answer for the service. The replacement is a
    one-liner git runs through `sh`; it reads the token from the environment.
    """
    args = ["-c", "credential.helper="]
    if token:
        args += ["-c", 'credential.helper=!f() { echo username=x-access-token; '
                        'echo "password=$CHATSUM_GIT_TOKEN"; }; f']
    return args


def push_reason(*, urgent: bool = False, failed: bool = False,
                first: bool = False) -> str:
    """Why this push is happening — the tail of the commit subject.

    The trigger decides: a payment/registration event, the retry after a
    refused attempt, the check right after a start, or the normal cadence.
    The order matters: an urgent event is named as such even when the attempt
    is also the first one or a retry.
    """
    if urgent:
        return "payment or registration event"
    if failed:
        return "retry after a failed push"
    if first:
        return "service start"
    return "scheduled"


def push_due(now: float, last_attempt: float, failed: bool, *,
             interval: float, retry_interval: float,
             urgent: bool = False) -> bool:
    """Is it time to (re)push the copy?

    `urgent` — a payment, a grant or an invite — always wins: that data must
    leave the server at once. Otherwise the normal `interval` applies, except
    after a *refused* attempt: then the next try comes with `retry_interval`
    (the export period). A copy that stopped leaving the server must not wait
    a whole day to be retried.
    """
    if urgent:
        return True
    if last_attempt <= 0.0:
        return True        # a fresh process: try at once
    if failed:
        return now - last_attempt >= retry_interval
    return now - last_attempt >= interval


def git_commit_push(repo_dir: str, out_dir: str, *, message: str,
                    branch: str = "main", token: str = "",
                    timeout: int = 60) -> dict:
    """Commits `out_dir` inside `repo_dir` and pushes `branch` to `origin`.

    Only the backup paths are committed (`git commit --only`): the owner's
    staged work and uncommitted code stay out of the commit and in the working
    tree. Nothing is ever pulled — on a live server a diverged branch is a
    reason to tell the admin, not to merge code under a running process.

    Returns {"committed", "pushed", "ahead", "head", "error"}; `error` is the
    one-line reason a step did not happen (None when everything went through).
    A refused push is normal operation — the commit stays local and goes out on
    a later run — so it is reported, not raised.
    """
    result = {"committed": False, "pushed": False, "ahead": 0,
              "head": None, "error": None}
    repo = os.path.realpath(repo_dir)
    rel = os.path.relpath(os.path.realpath(out_dir), repo)
    env = _git_env(token)
    try:
        if rel == "." or rel.startswith(".."):
            raise GitError(f"backup dir is outside the repo: {out_dir}")
        top = _git(repo, ["rev-parse", "--show-toplevel"], env=env,
                   timeout=timeout)
        if top.returncode != 0:
            raise GitError("not a git checkout: " + _first_line(top.stderr))
        if os.path.realpath(top.stdout.strip()) != repo:
            raise GitError(f"repo root is {top.stdout.strip()}, not {repo}")
        head = _git(repo, ["symbolic-ref", "--short", "HEAD"], env=env,
                    timeout=timeout)
        current = head.stdout.strip() if head.returncode == 0 else "(detached)"
        if current != branch:
            # A commit made on another branch would carry that branch's code
            # into `branch` as soon as it is pushed, so it is skipped instead.
            raise GitError(f"skipped: HEAD is {current}, not {branch}")
        status = _git(repo, ["status", "--porcelain", "--", rel], env=env,
                      timeout=timeout)
        if status.returncode != 0:
            raise GitError("status failed: " + _first_line(status.stderr))
        if status.stdout.strip():
            added = _git(repo, ["add", "--", rel], env=env, timeout=timeout)
            if added.returncode != 0:
                raise GitError("add failed: " + _first_line(added.stderr))
            commit = _git(repo, ["-c", f"user.name={GIT_AUTHOR_NAME}",
                                 "-c", f"user.email={GIT_AUTHOR_EMAIL}",
                                 "commit", "--only", "-m", message, "--", rel],
                          env=env, timeout=timeout)
            if commit.returncode != 0:
                raise GitError("commit failed: "
                               + _first_line(commit.stderr or commit.stdout))
            result["committed"] = True
        sha = _git(repo, ["rev-parse", "--short", "HEAD"], env=env,
                   timeout=timeout)
        if sha.returncode == 0:
            result["head"] = sha.stdout.strip()
        ahead = _git(repo, ["rev-list", "--count", "@{upstream}..HEAD"], env=env,
                     timeout=timeout)
        if ahead.returncode != 0:
            raise GitError("no upstream to compare with: "
                           + _first_line(ahead.stderr))
        result["ahead"] = int(ahead.stdout.strip() or 0)
        if result["ahead"]:
            push = _git(repo, [*_auth_args(token), "push", "origin",
                               f"HEAD:refs/heads/{branch}"], env=env,
                        timeout=timeout)
            if push.returncode != 0:
                raise GitError("push failed: "
                               + _git_failure(push.stderr or push.stdout))
            result["pushed"] = True
            result["ahead"] = 0
    except GitError as exc:
        result["error"] = str(exc)
    return result
