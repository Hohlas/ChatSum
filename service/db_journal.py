"""Usage counters, events, screen trail, token usage and admin aggregates (mixin for `service.db.Database`).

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


class JournalQueries:
    # ── usage ──────────────────────────────────────────────────────────────
    async def get_usage(self, tg_user_id: int, day: str) -> int:
        cur = await self._db.execute(
            "SELECT summaries FROM usage WHERE tg_user_id = ? AND day = ?",
            (int(tg_user_id), day))
        row = await cur.fetchone()
        return int(row["summaries"]) if row else 0

    async def increment_usage(self, tg_user_id: int, day: str, amount: int = 1) -> None:
        await self._db.execute(
            """
            INSERT INTO usage (tg_user_id, day, summaries) VALUES (?, ?, ?)
            ON CONFLICT(tg_user_id, day) DO UPDATE SET
                summaries = usage.summaries + excluded.summaries
            """,
            (int(tg_user_id), day, int(amount)),
        )
        await self._db.commit()

    async def get_total_usage(self, day: str) -> int:
        cur = await self._db.execute(
            "SELECT COALESCE(SUM(summaries), 0) AS n FROM usage WHERE day = ?",
            (day,))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def get_usage_total(self, day: Optional[str] = None) -> int:
        if day is None:
            cur = await self._db.execute(
                "SELECT COALESCE(SUM(summaries), 0) AS n FROM usage")
        else:
            cur = await self._db.execute(
                "SELECT COALESCE(SUM(summaries), 0) AS n FROM usage WHERE day = ?",
                (day,))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    # ── events (journal / входы / аудит) ───────────────────────────────────
    async def log_event(self, tg_user_id: Optional[int], kind: str,
                        detail: Optional[str] = None,
                        now: Optional[str] = None) -> None:
        await self._db.execute(
            "INSERT INTO events (ts, tg_user_id, kind, detail) VALUES (?, ?, ?, ?)",
            (now or _utcnow_iso(), tg_user_id, kind, detail),
        )
        await self._db.commit()

    async def list_events(self, limit: int = 30, offset: int = 0,
                          tg_user_id: Optional[int] = None) -> list:
        if tg_user_id is None:
            cur = await self._db.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ? OFFSET ?",
                (int(limit), int(offset)))
        else:
            cur = await self._db.execute(
                "SELECT * FROM events WHERE tg_user_id = ? "
                "ORDER BY id DESC LIMIT ? OFFSET ?",
                (int(tg_user_id), int(limit), int(offset)))
        return await cur.fetchall()

    async def count_events(self, tg_user_id: Optional[int] = None) -> int:
        if tg_user_id is None:
            cur = await self._db.execute("SELECT COUNT(*) AS n FROM events")
        else:
            cur = await self._db.execute(
                "SELECT COUNT(*) AS n FROM events WHERE tg_user_id = ?",
                (int(tg_user_id),))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def count_events_of_kind(self, kind: str, day: Optional[str] = None) -> int:
        if day is None:
            cur = await self._db.execute(
                "SELECT COUNT(*) AS n FROM events WHERE kind = ?", (kind,))
        else:
            cur = await self._db.execute(
                "SELECT COUNT(*) AS n FROM events "
                "WHERE kind = ? AND substr(ts, 1, 10) = ?", (kind, day))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def prune_events(self, cutoff_iso: str) -> int:
        """Deletes events older than cutoff (retention). Returns deleted count."""
        cur = await self._db.execute(
            "DELETE FROM events WHERE ts < ?", (cutoff_iso,))
        await self._db.commit()
        return cur.rowcount

    # ── screen trail (admin card: «🧭 Экраны») ─────────────────────────────
    async def log_nav(self, tg_user_id: int, screen: str,
                      now: Optional[str] = None) -> None:
        """Counts one press of a screen button (upsert: one row per screen)."""
        stamp = now or _utcnow_iso()
        await self._db.execute(
            """
            INSERT INTO ui_nav (tg_user_id, screen, hits, first_ts, last_ts)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(tg_user_id, screen) DO UPDATE SET
                hits    = ui_nav.hits + 1,
                last_ts = excluded.last_ts
            """,
            (int(tg_user_id), screen, stamp, stamp),
        )
        await self._db.commit()

    async def list_nav(self, tg_user_id: int, limit: int = 40) -> list:
        """Screens the user pressed, in the order he first reached them."""
        cur = await self._db.execute(
            "SELECT * FROM ui_nav WHERE tg_user_id = ? "
            "ORDER BY first_ts, screen LIMIT ?",
            (int(tg_user_id), int(limit)))
        return await cur.fetchall()

    async def prune_nav(self, cutoff_iso: str) -> int:
        """Deletes trail rows untouched since cutoff. Returns deleted count."""
        cur = await self._db.execute(
            "DELETE FROM ui_nav WHERE last_ts < ?", (cutoff_iso,))
        await self._db.commit()
        return cur.rowcount

    # ── token usage ────────────────────────────────────────────────────────
    async def add_token_usage(self, tg_user_id: int, day: str,
                              prompt_tokens: int = 0, completion_tokens: int = 0,
                              total_tokens: int = 0, runs: int = 0,
                              errors: int = 0) -> None:
        await self._db.execute(
            """
            INSERT INTO token_usage
                (tg_user_id, day, runs, prompt_tokens, completion_tokens,
                 total_tokens, errors)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tg_user_id, day) DO UPDATE SET
                runs = token_usage.runs + excluded.runs,
                prompt_tokens = token_usage.prompt_tokens + excluded.prompt_tokens,
                completion_tokens = token_usage.completion_tokens + excluded.completion_tokens,
                total_tokens = token_usage.total_tokens + excluded.total_tokens,
                errors = token_usage.errors + excluded.errors
            """,
            (int(tg_user_id), day, int(runs), int(prompt_tokens),
             int(completion_tokens), int(total_tokens), int(errors)),
        )
        await self._db.commit()

    async def get_token_usage(self, tg_user_id: Optional[int] = None,
                              day: Optional[str] = None) -> dict:
        """Aggregated token counters (optionally one user / one day)."""
        where, params = [], []
        if tg_user_id is not None:
            where.append("tg_user_id = ?")
            params.append(int(tg_user_id))
        if day is not None:
            where.append("day = ?")
            params.append(day)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        cur = await self._db.execute(
            "SELECT COALESCE(SUM(runs),0) AS runs, "
            "COALESCE(SUM(prompt_tokens),0) AS prompt_tokens, "
            "COALESCE(SUM(completion_tokens),0) AS completion_tokens, "
            "COALESCE(SUM(total_tokens),0) AS total_tokens, "
            "COALESCE(SUM(errors),0) AS errors FROM token_usage" + clause,
            tuple(params))
        row = await cur.fetchone()
        return dict(row) if row else {
            "runs": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "errors": 0}

    # ── aggregates for the admin panel ─────────────────────────────────────
    async def count_users(self, filters: str = "") -> int:
        cur = await self._db.execute(
            "SELECT COUNT(*) AS n FROM users u WHERE 1=1"
            + _user_filter_sql(filters))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def list_users_with_stats(self, day: str, limit: int = 10,
                                    offset: int = 0,
                                    order: str = DEFAULT_USER_ORDER,
                                    filters: str = "") -> list:
        """One page of users with their totals, ordered by `order`.

        `order` is a key of `USER_ORDERS`, `filters` a string of `USER_FILTERS`
        codes (never raw SQL); an unknown value falls back to the default so a
        stale button cannot break the screen.
        """
        order_by = USER_ORDERS.get(order, USER_ORDERS[DEFAULT_USER_ORDER])
        cur = await self._db.execute(
            """
            SELECT u.*,
              (SELECT COALESCE(SUM(summaries),0) FROM usage
                 WHERE tg_user_id = u.tg_user_id) AS summaries_total,
              (SELECT COALESCE(SUM(summaries),0) FROM usage
                 WHERE tg_user_id = u.tg_user_id AND day = ?) AS summaries_today,
              (SELECT COALESCE(SUM(total_tokens),0) FROM token_usage
                 WHERE tg_user_id = u.tg_user_id) AS tokens_total,
              (SELECT COALESCE(SUM(total_tokens),0) FROM token_usage
                 WHERE tg_user_id = u.tg_user_id AND day = ?) AS tokens_today,
              (SELECT COALESCE(SUM(runs),0) FROM token_usage
                 WHERE tg_user_id = u.tg_user_id) AS runs_total,
              (SELECT COALESCE(SUM(CASE WHEN status = 'paid' THEN stars END),0)
                 FROM payments WHERE tg_user_id = u.tg_user_id) AS stars_paid,
              (SELECT COUNT(*) FROM events
                 WHERE tg_user_id = u.tg_user_id AND kind = 'start') AS logins,
              (SELECT MAX(ts) FROM events
                 WHERE tg_user_id = u.tg_user_id) AS last_seen
            FROM users u
            WHERE 1=1""" + _user_filter_sql(filters) + """
            ORDER BY """ + order_by + """
            LIMIT ? OFFSET ?
            """,
            (day, day, int(limit), int(offset)))
        return await cur.fetchall()

    async def search_users(self, query: str, limit: int = 10) -> list:
        """Users whose @username (or exact id) matches `query`, best first.

        The panel shows ten rows a page, so finding one person among hundreds
        was a paging exercise (owner's complaint, 29.11.2026). A substring of
        the username is what the owner usually remembers; the numeric id works
        when it is known exactly. An exact hit is listed first.
        """
        text = str(query or "").strip().lstrip("@").lower()
        if not text:
            return []
        cur = await self._db.execute(
            "SELECT tg_user_id, username, plan, is_admin FROM users "
            "WHERE LOWER(COALESCE(username, '')) LIKE ? "
            "   OR CAST(tg_user_id AS TEXT) = ? "
            "ORDER BY (LOWER(COALESCE(username, '')) = ? "
            "          OR CAST(tg_user_id AS TEXT) = ?) DESC, "
            "         LOWER(COALESCE(username, '')), tg_user_id "
            "LIMIT ?",
            (f"%{text}%", text, text, text, int(limit)))
        return await cur.fetchall()

    async def get_user_stats(self, tg_user_id: int, day: str) -> dict:
        cur = await self._db.execute(
            """
            SELECT
              (SELECT COALESCE(SUM(summaries),0) FROM usage
                 WHERE tg_user_id = ?) AS summaries_total,
              (SELECT COALESCE(SUM(summaries),0) FROM usage
                 WHERE tg_user_id = ? AND day = ?) AS summaries_today,
              (SELECT COALESCE(SUM(total_tokens),0) FROM token_usage
                 WHERE tg_user_id = ?) AS tokens_total,
              (SELECT COUNT(*) FROM events
                 WHERE tg_user_id = ?) AS events_total,
              (SELECT COUNT(*) FROM events
                 WHERE tg_user_id = ? AND kind = 'start') AS logins,
              (SELECT MIN(ts) FROM events
                 WHERE tg_user_id = ?) AS first_seen,
              (SELECT MAX(ts) FROM events
                 WHERE tg_user_id = ?) AS last_seen,
              (SELECT kind FROM events
                 WHERE tg_user_id = ? ORDER BY id DESC LIMIT 1) AS last_kind
            """,
            (int(tg_user_id), int(tg_user_id), day, int(tg_user_id),
             int(tg_user_id), int(tg_user_id), int(tg_user_id), int(tg_user_id),
             int(tg_user_id)))
        row = await cur.fetchone()
        return dict(row) if row else {}

    async def count_start_only_users(self) -> int:
        """Users who pressed `/start` and nothing else (onboarding drop-off).

        Counted: a non-blocked, non-admin user with a `start` event and no other
        kind. `register` and `alert` do not count as an action (the bot writes
        both), so the number answers «вошёл и ни одной кнопки не нажал». A user
        with no events at all (added by the admin, never opened the bot) is a
        different case and is left out, and so is a blocked plan: such an
        account cannot use the bot anymore and only inflates the funnel.

        The SILENCE of the funnel: the two starters who did act are counted by
        `count_start_cancel_users` (left the connect screen) and by the ordinary
        counters. A cancel press is an action only since 11.12.2026 — before, a
        reply-key press wrote no journal row and both cases looked alike here.
        """
        cur = await self._db.execute(
            """
            SELECT COUNT(*) AS n FROM users u
            WHERE NOT u.is_admin AND u.plan != 'blocked'
              AND EXISTS (SELECT 1 FROM events e
                            WHERE e.tg_user_id = u.tg_user_id
                              AND e.kind = 'start')
              AND NOT EXISTS (SELECT 1 FROM events e
                                WHERE e.tg_user_id = u.tg_user_id
                                  AND e.kind NOT IN ('start', 'register', 'alert'))
            """)
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def count_start_cancel_users(self) -> int:
        """Users who left the connect screen and did nothing else (a refusal).

        The counterpart of `count_start_only_users`: that one counts SILENCE
        («нажал /start и всё»), this one the REFUSAL («нажал /start, увидел
        подключение чата и вышел по «❌ Отмена»»). Both are users who never got
        past onboarding; the difference is whether the person acted at all, and
        it is what the owner asked to see separately (11.12.2026) — the two
        used to be one number, because a reply-key press left no journal row.

        The cancel is the `add_chat` row with `state=cancelled` (written by
        `ui.on_cancel_reply` when the press left the add form, not by a stray
        word typed in the menu). Anything else — a connected chat, a typed
        reference, a summary — takes the user out of this count, so it stays a
        measure of the funnel and not of a single tap.
        """
        cur = await self._db.execute(
            """
            SELECT COUNT(*) AS n FROM users u
            WHERE NOT u.is_admin AND u.plan != 'blocked'
              AND EXISTS (SELECT 1 FROM events e
                            WHERE e.tg_user_id = u.tg_user_id
                              AND e.kind = 'start')
              AND EXISTS (SELECT 1 FROM events e
                            WHERE e.tg_user_id = u.tg_user_id
                              AND e.kind = 'add_chat'
                              AND e.detail LIKE '%state=cancelled%')
              AND NOT EXISTS (SELECT 1 FROM events e
                                WHERE e.tg_user_id = u.tg_user_id
                                  AND e.kind NOT IN ('start', 'register', 'alert')
                                  AND NOT (e.kind = 'add_chat'
                                           AND e.detail LIKE '%state=cancelled%'))
            """)
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def delete_invite(self, code: str) -> bool:
        cur = await self._db.execute("DELETE FROM invites WHERE code = ?", (code,))
        await self._db.commit()
        return cur.rowcount > 0

