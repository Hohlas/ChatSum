"""Publications into the source chat and delivery health (mixin for `service.db.Database`).

Extracted from the Database facade (step 5): one group of queries. It shares
`self._db` and the small helpers in `service.db_common`; the public method names
are unchanged and the facade inherits them.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiosqlite

from service.db_common import (DELIVERY_FORMATS, DEFAULT_DELIVERY, USER_ORDERS,
                               DEFAULT_USER_ORDER, USER_FILTERS, _user_filter_sql,
                               _utcnow_iso, _msknow_iso, EVENT_DETAIL_MAX)
from service.log import ev


class PublicationQueries:
    # ── publications into the source chat (delivery health) ────────────────
    async def add_publication(self, owner_id: int, chat_id: int, reader: str,
                              ok: bool, *, route: Optional[str] = None,
                              error_class: Optional[str] = None,
                              detail: Optional[str] = None,
                              msg_ids=None, now: Optional[str] = None) -> int:
        """Records one publication attempt; returns its row id.

        `msg_ids` are the ids Telegram returned, kept so the NEXT publication
        can read them back and notice a silent deletion (`removed_at`).
        """
        ids = ",".join(str(int(value)) for value in (msg_ids or ()))
        cur = await self._db.execute(
            "INSERT INTO publications (ts, owner_id, chat_id, reader, route, ok, "
            "error_class, detail, msg_ids) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now or _utcnow_iso(), int(owner_id), int(chat_id), reader, route,
             1 if ok else 0, error_class, detail, ids or None))
        await self._db.commit()
        return int(cur.lastrowid)

    async def mark_publication_removed(self, pub_id: int,
                                       now: Optional[str] = None) -> None:
        """Stamps «this post was deleted after it went out» on an old attempt."""
        await self._db.execute(
            "UPDATE publications SET removed_at = COALESCE(removed_at, ?) "
            "WHERE id = ?", (now or _utcnow_iso(), int(pub_id)))
        await self._db.commit()

    async def last_delivered_publication(self, owner_id: int,
                                         chat_id: int) -> Optional[aiosqlite.Row]:
        """The newest successful post into this chat (its ids get read back)."""
        cur = await self._db.execute(
            "SELECT * FROM publications WHERE owner_id = ? AND chat_id = ? "
            "AND ok = 1 AND msg_ids IS NOT NULL ORDER BY id DESC LIMIT 1",
            (int(owner_id), int(chat_id)))
        return await cur.fetchone()

    async def publication_msg_ids(self, owner_id: int, chat_id: int) -> set:
        """Ids of the messages the SERVICE published into this chat.

        The share check (`ui._verify_forward`) must not take our own post for
        the owner's share. Both shapes of a share — an inline send and a forward
        from the bot — are exactly what our publication looks like: the sender
        is the account that published (the owner's own account among them) and
        the bot id sits in `via_bot_id` (the reserve inline route) or in
        `fwd_from`. Without this set the 50% refund fires for a post the owner
        did not make (found live, 24.11.2026).
        """
        cur = await self._db.execute(
            "SELECT msg_ids FROM publications WHERE owner_id = ? AND chat_id = ? "
            "AND msg_ids IS NOT NULL", (int(owner_id), int(chat_id)))
        ids = set()
        for row in await cur.fetchall():
            for value in str(row["msg_ids"] or "").split(","):
                value = value.strip()
                if value.isdigit():
                    ids.add(int(value))
        return ids

    async def publications_to_watch(self, since: str, before: str,
                                    limit: int = 2,
                                    until: Optional[str] = None) -> list:
        """Successful posts whose replies are due to be looked at.

        `since` bounds the age (a week of digests), `before` is the clock: a
        publication whose `replies_checked_at` is older is due, NULL is «never
        looked». `until` (optional) caps the age too, so the caller can split
        «fresh» posts from old ones and give them different intervals. Removed
        posts are skipped — their thread belongs to the past.
        """
        sql = ("SELECT * FROM publications WHERE ok = 1 "
               "AND removed_at IS NULL AND msg_ids IS NOT NULL "
               "AND msg_ids != '' AND ts >= ? "
               "AND (replies_checked_at IS NULL OR replies_checked_at <= ?) ")
        args = [since, before]
        if until is not None:
            sql += "AND ts < ? "
            args.append(until)
        sql += "ORDER BY ts DESC LIMIT ?"
        args.append(int(limit))
        cur = await self._db.execute(sql, tuple(args))
        return await cur.fetchall()

    async def mark_publication_replies_checked(self, pub_id: int,
                                               at: Optional[str] = None) -> None:
        await self._db.execute(
            "UPDATE publications SET replies_checked_at = ? WHERE id = ?",
            (at or _utcnow_iso(), int(pub_id)))
        await self._db.commit()

    async def close_publication_replies(self, pub_id: int) -> None:
        """Stops watching one post's thread for good.

        `replies_checked_at` is the only due-clock of the reply watch, and the
        watch window is a week (`outreach.REPLIES_MAX_AGE_DAYS`): a stamp eight
        days ahead makes the row never due again, and the age filter drops it
        anyway. Used when the account is not in the chat any more and the thread
        cannot be read at all (`outreach.replies_tick`).
        """
        stamp = (datetime.now(timezone.utc) + timedelta(days=8)).replace(
            microsecond=0).isoformat()
        await self._db.execute(
            "UPDATE publications SET replies_checked_at = ? WHERE id = ?",
            (stamp, int(pub_id)))
        await self._db.commit()

    async def add_publication_reply(self, publication_id: int, chat_id: int,
                                    message_id: int) -> bool:
        """Records a reply as reported; False when it was already known."""
        cur = await self._db.execute(
            "INSERT OR IGNORE INTO publication_replies "
            "(publication_id, chat_id, message_id, ts) VALUES (?,?,?,?)",
            (int(publication_id), int(chat_id), int(message_id),
             _utcnow_iso()))
        await self._db.commit()
        return cur.rowcount > 0

    async def get_publish_state(self, owner_id: int,
                                chat_id: int) -> Optional[aiosqlite.Row]:
        cur = await self._db.execute(
            "SELECT * FROM publish_state WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        return await cur.fetchone()

    async def save_publish_state(self, owner_id: int, chat_id: int,
                                 state: str, streak: int,
                                 last_class: Optional[str] = None,
                                 ok: bool = False,
                                 now: Optional[str] = None) -> None:
        """Writes the chat's publication health after one attempt.

        The caller decides the state: a restricted ACCOUNT says nothing about
        the chat, so it passes the state that was there (`publish.decide`).
        """
        stamp = now or _utcnow_iso()
        await self._db.execute(
            """
            INSERT INTO publish_state
                (owner_id, chat_id, state, fail_streak, last_class,
                 last_ok_at, last_attempt_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(owner_id, chat_id) DO UPDATE SET
                state           = excluded.state,
                fail_streak     = excluded.fail_streak,
                last_class      = COALESCE(excluded.last_class,
                                           publish_state.last_class),
                last_ok_at      = COALESCE(excluded.last_ok_at,
                                           publish_state.last_ok_at),
                last_attempt_at = excluded.last_attempt_at,
                updated_at      = excluded.updated_at
            """,
            (int(owner_id), int(chat_id), state or "ok", int(streak),
             last_class, stamp if ok else None, stamp, stamp))
        await self._db.commit()

    async def reset_publish_state(self, owner_id: int, chat_id: int) -> None:
        """Clears the flag: the owner says he fixed the chat or the account."""
        await self._db.execute(
            "DELETE FROM publish_state WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)))
        await self._db.commit()

    async def publish_overview(self, owner_id: int, reader: str,
                               limit: int = 12) -> list:
        """Chats with publication enabled, with their health and last attempt."""
        cur = await self._db.execute(
            """
            SELECT c.owner_id, c.chat_id, c.username, m.title,
                   COALESCE(s.state, 'ok') AS state,
                   COALESCE(s.fail_streak, 0) AS fail_streak,
                   s.last_class, s.last_ok_at, s.last_attempt_at,
                   p.route AS last_route, p.ok AS last_ok,
                   p.error_class AS last_error, p.ts AS last_ts,
                   (SELECT r.removed_at FROM publications r
                     WHERE r.owner_id = c.owner_id
                       AND r.chat_id = c.chat_id AND r.ok = 1
                     ORDER BY r.id DESC LIMIT 1) AS last_removed
            FROM chats c
            LEFT JOIN memberships m
              ON m.chat_id = c.chat_id AND m.reader = ?
            LEFT JOIN publish_state s
              ON s.owner_id = c.owner_id AND s.chat_id = c.chat_id
            LEFT JOIN publications p
              ON p.id = (SELECT MAX(pid.id) FROM publications pid
                          WHERE pid.owner_id = c.owner_id
                            AND pid.chat_id = c.chat_id)
            WHERE c.publish_source = 1 AND c.owner_id = ?
            ORDER BY COALESCE(s.last_attempt_at, '') DESC, c.chat_id
            LIMIT ?
            """,
            (reader, int(owner_id), int(limit)))
        return await cur.fetchall()

    async def publication_stats(self, day: str,
                                owner_id: Optional[int] = None) -> dict:
        """Today's attempts: sent / failed / removed, and the failures by class."""
        clause = " WHERE substr(ts, 1, 10) = ?"
        params = [day]
        if owner_id is not None:
            clause += " AND owner_id = ?"
            params.append(int(owner_id))
        cur = await self._db.execute(
            "SELECT COUNT(*) AS attempts, "
            "COALESCE(SUM(ok), 0) AS sent, "
            "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failed, "
            "COALESCE(SUM(CASE WHEN removed_at IS NOT NULL THEN 1 ELSE 0 END), 0)"
            "  AS removed"
            " FROM publications" + clause, tuple(params))
        row = await cur.fetchone() or {}
        stats = {key: int(row[key] or 0) for key in
                 ("attempts", "sent", "failed", "removed")}
        cur = await self._db.execute(
            "SELECT error_class, COUNT(*) AS n FROM publications"
            + clause + " AND ok = 0 GROUP BY error_class ORDER BY n DESC",
            tuple(params))
        stats["classes"] = [(r["error_class"], int(r["n"]))
                            for r in await cur.fetchall()]
        return stats

    async def get_account_state(self, reader: str) -> Optional[aiosqlite.Row]:
        cur = await self._db.execute(
            "SELECT * FROM account_state WHERE reader = ?", (reader,))
        return await cur.fetchone()

    async def set_account_state(self, reader: str, reason: str, until: str,
                                state: str = "restricted",
                                now: Optional[str] = None) -> None:
        """Pauses every publication from this account until `until`."""
        await self._db.execute(
            "INSERT INTO account_state (reader, state, reason, until, updated_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(reader) DO UPDATE SET "
            "state = excluded.state, reason = excluded.reason, "
            "until = excluded.until, updated_at = excluded.updated_at",
            (reader, state, reason, until, now or _utcnow_iso()))
        await self._db.commit()

    async def clear_account_state(self, reader: str) -> None:
        await self._db.execute(
            "DELETE FROM account_state WHERE reader = ?", (reader,))
        await self._db.commit()

