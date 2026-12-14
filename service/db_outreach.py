"""Outreach/campaign queries, as a mixin for `service.db.Database`.

Extracted from the Database facade (step 5): one responsibility — campaign
targets, contacts, letters and join verification. It shares only `self._db`,
the journal writer and `_utcnow_iso`; the facade keeps the public method names.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from service.db_common import _utcnow_iso
from service.log import ev

# States in which a target still takes part in the campaign. `detached`,
# `dropped`, `left` and the verdicts (`rejected`, `blocked`) are already out of
# the rotation and keep their own meaning — a rule-driven detach must not erase
# a verdict that a human still reads in the report.
ROTATING_STATES = ("new", "failed", "pending", "checking", "verify", "gate",
                   "joined")


class OutreachQueries:
    # ── outreach campaigns (docs/chat_select.md, docs/chat_select.md) ─────────────────

    async def upsert_outreach_targets(self, campaign: str, owner_id: int,
                                      rows: list, replace: bool = False) -> dict:
        """Writes a campaign's targets; returns what changed.

        Idempotent by `(campaign, ref)`: a re-import rewrites the plan fields
        and leaves every state field alone (join state, counters, next run) —
        an updated plan must never replay a chat or forget a join. A
        `chat_id`/`username`/`title` already learned is kept when the file
        carries none. With `replace`, targets the file no longer lists are
        deleted, along with their `chats` rows.
        """
        now = _utcnow_iso()
        cur = await self._db.execute(
            "SELECT ref FROM outreach_targets WHERE campaign = ?", (campaign,))
        known = {row["ref"] for row in await cur.fetchall()}
        added = updated = 0
        for row in rows:
            if row["ref"] in known:
                updated += 1
            else:
                added += 1
            await self._db.execute(
                """
                INSERT INTO outreach_targets (
                    campaign, owner_id, ref, chat_id, username, title, language,
                    cluster, interval_hours, period, first_period, max_messages,
                    publish, publish_format, join_mode, priority, spec_hash,
                    topics, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(campaign, ref) DO UPDATE SET
                    owner_id       = excluded.owner_id,
                    chat_id        = COALESCE(outreach_targets.chat_id,
                                              excluded.chat_id),
                    username       = COALESCE(outreach_targets.username,
                                              excluded.username),
                    title          = COALESCE(excluded.title,
                                              outreach_targets.title),
                    language       = COALESCE(excluded.language,
                                              outreach_targets.language),
                    cluster        = COALESCE(excluded.cluster,
                                              outreach_targets.cluster),
                    interval_hours = excluded.interval_hours,
                    period         = excluded.period,
                    first_period   = excluded.first_period,
                    max_messages   = excluded.max_messages,
                    publish        = excluded.publish,
                    publish_format = excluded.publish_format,
                    join_mode      = excluded.join_mode,
                    priority       = excluded.priority,
                    spec_hash      = excluded.spec_hash,
                    topics         = excluded.topics,
                    updated_at     = excluded.updated_at
                """,
                (campaign, int(owner_id), row["ref"], row.get("chat_id"),
                 row.get("username"), row.get("title"), row.get("language"),
                 row.get("cluster"), float(row["interval_hours"]), row["period"],
                 row["first_period"], row.get("max_messages"),
                 1 if row.get("publish", True) else 0,
                 row.get("publish_format", "rich"),
                 row.get("join_mode", "auto"), row.get("priority"),
                 row.get("spec_hash"), int(row.get("topics", 1)), now, now))
        removed = 0
        dropped = 0
        if replace:
            wanted = {row["ref"] for row in rows}
            for ref in known - wanted:
                if await self.drop_outreach_target(campaign, ref):
                    dropped += 1
                else:
                    removed += 1
        await self._db.commit()
        return {"added": added, "updated": updated, "removed": removed,
                "dropped": dropped}

    async def delete_outreach_target(self, campaign: str, ref: str) -> int:
        """Drops one target and its chat row; returns 1 when it existed."""
        cur = await self._db.execute(
            "SELECT owner_id, chat_id FROM outreach_targets "
            "WHERE campaign = ? AND ref = ?", (campaign, ref))
        row = await cur.fetchone()
        if row is None:
            return 0
        await self._db.execute(
            "DELETE FROM outreach_targets WHERE campaign = ? AND ref = ?",
            (campaign, ref))
        if row["chat_id"] is not None:
            # The chat row goes with the target: leaving it behind would keep
            # the chat in the run path for a campaign that ended.
            await self._db.execute(
                "DELETE FROM chats WHERE owner_id = ? AND chat_id = ? "
                "AND campaign = ?",
                (int(row["owner_id"]), int(row["chat_id"]), campaign))
        await self._db.commit()
        return 1

    async def drop_outreach_target(self, campaign: str, ref: str) -> bool:
        """A target the new plan no longer lists: keep it, or delete it.

        A target that was never tried (`new`) is deleted — nothing is lost. One
        that has state is KEPT and marked `dropped`: the owner works through the
        chats that did not work BY HAND, so a failure must never vanish from the
        record just because the next plan omitted it. Returns True when the
        target was kept.
        """
        cur = await self._db.execute(
            "SELECT id, join_state FROM outreach_targets "
            "WHERE campaign = ? AND ref = ?", (campaign, ref))
        row = await cur.fetchone()
        if row is None:
            return False
        if row["join_state"] == "new":
            await self.delete_outreach_target(campaign, ref)
            return False
        await self.mark_outreach_join(row["id"], "dropped",
                                      error="removed from the plan",
                                      count=False)
        return True

    async def link_outreach_target(self, target_id: int, chat_id: int,
                                   username: Optional[str] = None,
                                   title: Optional[str] = None,
                                   publish_source: bool = True) -> None:
        """Attaches a resolved Telegram chat to a target (and to `chats`).

        Called once the reader has resolved the reference, so the run path has
        the row it needs (`publish_source`, the «Назад» button) — with the
        campaign mark, which keeps the chat out of the personal list. A row the
        owner has already claimed by hand (`add_chat` cleared the mark) is not
        re-marked: the mark is only a UI filter, and the campaign addresses the
        chat through `outreach_targets`, so it loses nothing by that.
        """
        cur = await self._db.execute(
            "SELECT campaign, owner_id FROM outreach_targets WHERE id = ?",
            (int(target_id),))
        row = await cur.fetchone()
        if row is None:
            return
        now = _utcnow_iso()
        await self._db.execute(
            "UPDATE outreach_targets SET chat_id = ?, "
            " username = COALESCE(?, username), title = COALESCE(?, title), "
            " updated_at = ? WHERE id = ?",
            (int(chat_id), username, title, now, int(target_id)))
        await self._db.execute(
            "INSERT INTO chats (owner_id, chat_id, username, campaign, "
            "                   publish_source, added_at) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(owner_id, chat_id) DO UPDATE SET "
            "  username = COALESCE(excluded.username, chats.username), "
            "  publish_source = MAX(chats.publish_source, "
            "                       excluded.publish_source)",
            (int(row["owner_id"]), int(chat_id), username, row["campaign"],
             1 if publish_source else 0, now))
        await self._db.commit()

    async def list_outreach_refs(self) -> list:
        """Every chat the campaign has EVER touched, by `ref` and `username`.

        The daily report subtracts this set from the found-chats pool: a row
        already in the plan is not «untried material», whatever its state.
        Every campaign counts — a chat refused by one campaign is not a
        discovery of the next one.
        """
        cur = await self._db.execute(
            "SELECT ref, username FROM outreach_targets")
        return await cur.fetchall()

    async def detach_personal_targets(self, owner_id: int) -> int:
        """Takes the owner's targets out of the campaign for chats he serves himself.

        A manual add already detaches the targets it finds (`add_chat`), and a
        SCHEDULE is the same statement about a chat («это мой чат»). But a
        target created or re-linked AFTER the chat was claimed slipped back in:
        the live case is @example_startup — claimed by hand 17.11.2026,
        refilled into `wave-2` on 1.12, and posting there beside the owner's
        Monday schedule. Only rotating states are touched; a verdict and
        `dropped` keep their meaning. Returns how many targets changed.
        """
        marks = ",".join("?" * len(ROTATING_STATES))
        cur = await self._db.execute(
            "UPDATE outreach_targets SET join_state = 'detached', "
            "  next_run_at = NULL, updated_at = ? "
            "WHERE owner_id = ? AND chat_id IS NOT NULL "
            f"  AND join_state IN ({marks}) "
            "  AND (EXISTS (SELECT 1 FROM schedules s "
            "               WHERE s.owner_id = outreach_targets.owner_id "
            "                 AND s.chat_id = outreach_targets.chat_id) "
            "       OR EXISTS (SELECT 1 FROM chats c "
            "                  WHERE c.owner_id = outreach_targets.owner_id "
            "                    AND c.chat_id = outreach_targets.chat_id "
            "                    AND c.campaign IS NULL))",
            (_utcnow_iso(), int(owner_id), *ROTATING_STATES))
        changed = max(int(cur.rowcount or 0), 0)
        await self._db.commit()
        return changed

    async def personal_chat_refs(self, owner_id: Optional[int] = None) -> list:
        """Names of chats the service already serves personally.

        Scheduled chats and chats claimed by hand (`chats.campaign IS NULL`).
        The pool top-up and the daily pool count subtract them exactly as they
        subtract every campaign chat (`list_outreach_refs`): refilling a
        campaign with them would re-join a chat the owner serves himself, which
        is the overlap `detach_personal_targets` exists to stop.
        """
        if owner_id is None:
            sql = ("SELECT username AS ref, username FROM schedules "
                   "UNION SELECT username AS ref, username FROM chats "
                   "WHERE campaign IS NULL")
            args = ()
        else:
            sql = ("SELECT username AS ref, username FROM schedules "
                   "WHERE owner_id = ? "
                   "UNION SELECT username AS ref, username FROM chats "
                   "WHERE campaign IS NULL AND owner_id = ?")
            args = (int(owner_id), int(owner_id))
        cur = await self._db.execute(sql, args)
        return await cur.fetchall()

    async def list_outreach_targets(self, campaign: Optional[str] = None,
                                    states=None, limit: Optional[int] = None,
                                    owner_id: Optional[int] = None
                                    ) -> list:
        sql = "SELECT * FROM outreach_targets"
        where, args = [], []
        if campaign:
            where.append("campaign = ?")
            args.append(campaign)
        if owner_id:
            where.append("owner_id = ?")
            args.append(int(owner_id))
        if states:
            where.append("join_state IN (%s)" % ",".join("?" * len(states)))
            args.extend(states)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        cur = await self._db.execute(sql, tuple(args))
        return await cur.fetchall()

    async def outreach_target_for_chat(self, chat_id: int,
                                       reader: str = ""):
        """The campaign row that serves this chat, preferably on `reader`.

        Used when a notice names the chat but not the row (`outreach._note_mute`
        marks the chat as muted). With one row per chat — the state the
        campaign keeps now — the `reader` only breaks a tie.
        """
        cur = await self._db.execute(
            "SELECT * FROM outreach_targets WHERE chat_id = ? "
            "ORDER BY CASE WHEN reader = ? THEN 0 ELSE 1 END, id LIMIT 1",
            (int(chat_id), str(reader or "")))
        return await cur.fetchone()

    async def find_outreach_target(self, refs=(), chat_id=None):
        """A campaign target by chat id or by any of the `ref` spellings.

        Used by `tools/handover.py`: the operator types `/@name`, `@Name` or a
        t.me link and the tool must find the same row the plan created.
        """
        if chat_id:
            cur = await self._db.execute(
                "SELECT * FROM outreach_targets WHERE chat_id = ?",
                (int(chat_id),))
            row = await cur.fetchone()
            if row is not None:
                return row
        for ref in refs or ():
            cur = await self._db.execute(
                "SELECT * FROM outreach_targets WHERE ref = ?", (ref,))
            row = await cur.fetchone()
            if row is not None:
                return row
        return None

    async def chat_history(self, chat_id) -> tuple:
        """Which of our accounts are in this chat, and its last publications.

        The evidence a handover decision rests on: a chat that already refused
        several accounts is a hostile chat, and a chat where another account is
        alive is a chat that only this account cannot enter.
        """
        if chat_id is None:
            return [], []
        cur = await self._db.execute(
            "SELECT reader, join_state, joined_at FROM memberships "
            "WHERE chat_id = ? ORDER BY reader", (int(chat_id),))
        memberships = await cur.fetchall()
        cur = await self._db.execute(
            "SELECT ts, ok, route, error_class FROM publications "
            "WHERE chat_id = ? ORDER BY id DESC LIMIT 5", (int(chat_id),))
        publications = await cur.fetchall()
        return memberships, publications

    async def get_outreach_target(self, target_id: int):
        cur = await self._db.execute(
            "SELECT * FROM outreach_targets WHERE id = ?", (int(target_id),))
        return await cur.fetchone()

    async def published_readers(self, chat_id) -> list:
        """Reader keys with at least one successful publication in this chat.

        `tools/dedup_targets.py` needs «who has ever posted here» to decide
        which of two accounts in one chat yields. The row counter (`posts_ok`)
        is the first source; this journal covers rows written before it.
        """
        cur = await self._db.execute(
            "SELECT DISTINCT reader FROM publications "
            "WHERE chat_id = ? AND ok = 1", (int(chat_id),))
        return [str(row["reader"] or "").strip() for row in await cur.fetchall()]

    async def refused_chat_elsewhere(self, target_id: int, chat_id=None,
                                     username: Optional[str] = None):
        """Another row for the SAME chat that records an admin's refusal.

        A refusal is a fact about the CHAT, not about the campaign row that
        heard it. Every pass reads all rows and decides per row (`consent`
        filters the publish queue, the join queue has no such filter), so a
        duplicate row of a refused chat looked like a fresh one: on 2.12.2026
        the campaign account `g2000000003` sent a join request to «Технические
        писатели», where `consent='refused'` had been recorded three weeks
        earlier. This lookup is what the join path asks before it knocks again.

        Matched by `chat_id` when known, else by the lower-cased `username` —
        the plan's `ref` is the only handle an unjoined duplicate has.
        """
        clauses, args = [], [int(target_id)]
        if chat_id is not None:
            clauses.append("chat_id = ?")
            args.append(int(chat_id))
        if username:
            clauses.append("lower(username) = lower(?)")
            args.append(str(username))
        if not clauses:
            return None
        cur = await self._db.execute(
            "SELECT * FROM outreach_targets WHERE id != ? AND ("
            + " OR ".join(clauses) + ") "
            "AND (consent = 'refused' "
            "     OR instr(COALESCE(last_join_error, ''), 'admin_refused') = 1)"
            " ORDER BY id LIMIT 1", tuple(args))
        return await cur.fetchone()

    async def set_target_reader(self, target_id: int, reader: str) -> None:
        """Pins a target to the account that will serve it — and nothing else.

        Used when a NEW chat is handed to an account by the pool
        (`outreach.pick_join_account`): the target has never been joined, so
        unlike a handover (`hand_over_target`) there is no state to reset and no
        attempts to forget. The account is chosen before the join and stays with
        the chat afterwards: a chat that works is never moved on its own.
        """
        await self._db.execute(
            "UPDATE outreach_targets SET reader = ?, updated_at = ? "
            "WHERE id = ? AND coalesce(reader, '') = ''",
            (str(reader or ""), _utcnow_iso(), int(target_id)))
        await self._db.commit()

    async def hand_over_target(self, target_id: int, reader: str) -> None:
        """Moves a target to another account and back into the JOIN queue.

        A handover is a human decision (`tools/handover.py`), never made by the
        campaign: handing a hostile chat to a fresh account is how a second
        account gets burned. The state is reset to `new` because the new account
        is NOT in the chat yet — keeping `joined` would let the run path read
        and post with an account that never entered.

        `new` and not `pending`: the join queue is `db.pending_outreach_joins`,
        which serves `new`/`failed` only, while `pending` means «a request has
        been sent and the admins must answer» (`outreach.promote_pending`).
        A handed-over target in `pending` therefore never reached the queue and
        was closed as `pending_gave_up` — the chat went to the manual list with
        «заявку не одобрили» although nothing had been sent.
        """
        await self._db.execute(
            "UPDATE outreach_targets SET reader = ?, join_state = 'new', "
            "  join_attempts = 0, last_join_error = NULL, next_run_at = NULL, "
            "  left_at = NULL, updated_at = ? WHERE id = ?",
            (reader, _utcnow_iso(), int(target_id)))
        await self._db.commit()

    async def outreach_counts(self, campaign: Optional[str] = None) -> dict:
        """Target counts per campaign and join state (the report's headline)."""
        sql = ("SELECT campaign, join_state, COUNT(*) AS n "
               "FROM outreach_targets")
        args = ()
        if campaign:
            sql += " WHERE campaign = ?"
            args = (campaign,)
        sql += " GROUP BY campaign, join_state"
        cur = await self._db.execute(sql, args)
        counts: dict = {}
        for row in await cur.fetchall():
            counts.setdefault(row["campaign"], {})[row["join_state"]] = int(row["n"])
        return counts

    async def due_outreach_targets(self, now: str, limit: int = 1,
                                   require_consent: bool = False) -> list:
        """Joined targets whose slot has come, the oldest due first.

        `limit=1` is the normal case: the campaign runs ONE summary at a time
        (that is the account's protection, and the model slot's ceiling).

        Consent (`consent`) decides whether a chat may be posted to at all: a
        refusal is honoured always, and with `require_consent` only a chat whose
        admin said yes is served. A refused target is filtered OUT here rather
        than skipped later, so it can never hold the head of the queue.

        The refusal is read from the CHAT, not from this row: a duplicate row
        of a refused chat (`consent='refused'` next to it) is filtered out too.
        The join path closes such duplicates LONG before they could be joined
        (`outreach.refused_chat_elsewhere`), but this queue must not depend on
        that: it is the last place before a stranger's chat gets a digest.
        """
        sql = ("SELECT * FROM outreach_targets t "
               "WHERE t.join_state = 'joined' AND t.next_run_at IS NOT NULL "
               "  AND t.next_run_at <= ? "
               "  AND COALESCE(t.consent, '') != 'refused' "
               "  AND NOT EXISTS (SELECT 1 FROM outreach_targets o "
               "                  WHERE o.id != t.id AND o.chat_id = t.chat_id "
               "                    AND o.consent = 'refused')")
        if require_consent:
            sql += " AND t.consent = 'granted'"
        sql += " ORDER BY t.next_run_at, t.id LIMIT ?"
        cur = await self._db.execute(sql, (now, int(limit)))
        return await cur.fetchall()

    async def mark_outreach_fit(self, target_id: int, score: Optional[int],
                                note: str = "") -> None:
        """Stores the digest-fit score, its reason and the risks seen with it."""
        await self._db.execute(
            "UPDATE outreach_targets SET fit_score = ?, fit_note = ?, "
            "  fit_at = ?, updated_at = ? WHERE id = ?",
            (score, (note or "")[:600], _utcnow_iso(), _utcnow_iso(),
             int(target_id)))
        await self._db.commit()

    async def bump_outreach_mutes(self, target_id: int) -> int:
        """Counts one anti-spam mute notice; returns the new total.

        The rule it feeds (owner's decision, 3.12.2026): the FIRST mute pauses
        the chat until the date the notice names, the SECOND stops it for good —
        a chat whose own anti-spam bot has called us spam twice gets no third
        digest. The counter is separate from `last_join_error`, because that
        reason is cleared when a revived chat is verified and joins again.
        """
        await self._db.execute(
            "UPDATE outreach_targets SET mutes = mutes + 1, updated_at = ? "
            "WHERE id = ?", (_utcnow_iso(), int(target_id)))
        await self._db.commit()
        cur = await self._db.execute(
            "SELECT mutes FROM outreach_targets WHERE id = ?", (int(target_id),))
        row = await cur.fetchone()
        return int(row["mutes"]) if row is not None else 0

    async def outreach_fit_due(self, limit: int = 3) -> list:
        """Joined chats that were never scored for digest fit.

        `fit_at` (not `fit_score`) is the marker: a chat the model could not
        score is an answer too, and must not be asked again on every pass.
        """
        cur = await self._db.execute(
            "SELECT * FROM outreach_targets "
            "WHERE join_state = 'joined' AND fit_at IS NULL "
            "ORDER BY posts_ok DESC, id LIMIT ?", (int(limit),))
        return await cur.fetchall()

    async def outreach_contacts_due(self, limit: int = 3) -> list:
        """Joined chats whose admin list has not been read yet.

        Read once per chat: the list is a step of its own (`contacts_tick`),
        because a chat already past its verification never runs the check again
        — that is how 50 joined chats would otherwise stay without a contact
        for ever. A chat with no admin username is stamped too (an empty answer
        is an answer), so it is not asked again on every pass.
        """
        cur = await self._db.execute(
            "SELECT * FROM outreach_targets "
            "WHERE join_state = 'joined' AND chat_id IS NOT NULL "
            "  AND contacts_at IS NULL "
            "ORDER BY posts_ok DESC, id LIMIT ?", (int(limit),))
        return await cur.fetchall()

    async def set_outreach_contact(self, target_id: int,
                                   admin_contact: Optional[str] = None,
                                   gate_bot: Optional[str] = None) -> None:
        """Records who to ask and which anti-spam bot guards the chat.

        A later look that finds nobody must not erase what an earlier one found
        (admins come and go, and a second call from a cold peer cache sees less
        than the first), so every value is written only when it is non-empty.
        """
        await self._db.execute(
            "UPDATE outreach_targets SET "
            "  admin_contact = COALESCE(NULLIF(?, ''), admin_contact), "
            "  gate_bot = COALESCE(NULLIF(?, ''), gate_bot), "
            "  contacts_at = ?, updated_at = ? WHERE id = ?",
            (admin_contact or "", gate_bot or "", _utcnow_iso(), _utcnow_iso(),
             int(target_id)))
        await self._db.commit()

    async def set_outreach_consent(self, target_id: int, consent: str,
                                   invite_link: Optional[str] = None) -> None:
        """Records the admin's answer: '' asked-not-yet, asked, granted, refused.

        The invite link is the admin's own way in: it is stored next to the
        answer because an invitation is both the proof of consent and the only
        entry into a chat whose gate would otherwise kick the account.
        """
        state = (consent or "").strip().lower()
        if state not in ("", "asked", "granted", "refused"):
            raise ValueError(f"unknown consent state: {consent!r}")
        await self._db.execute(
            "UPDATE outreach_targets SET consent = ?, consent_at = ?, "
            "  invite_link = COALESCE(NULLIF(?, ''), invite_link), "
            "  updated_at = ? WHERE id = ?",
            (state, _utcnow_iso(), invite_link or "", _utcnow_iso(),
             int(target_id)))
        await self._db.commit()

    # ── the negotiation ledger (service/letters.py) ──────────────────────────
    # `admin_contact` above answers «whom to ask» for one chat. These two
    # tables answer the questions the owner actually asks: who did I write to,
    # from which account, what did he answer, who am I still waiting for, and
    # what is the text I am about to send.

    # `refused` is a person's OWN «нет». `avoid` is OUR judgement («do not
    # write: the chat voted against digests, the audience is toxic») — the
    # difference matters, because a refusal is a fact and an estimate is not.
    CONTACT_STATUSES = ("new", "sent", "replied", "referred", "refused",
                        "avoid", "silent", "blocked", "wrong")

    async def upsert_outreach_contact(self, owner_id: int, username: str,
                                      chat_ref: str = "",
                                      title: Optional[str] = None,
                                      role: str = "admin",
                                      status: Optional[str] = None,
                                      account: Optional[str] = None,
                                      note: Optional[str] = None,
                                      referred_to: Optional[str] = None) -> int:
        """Creates or updates the person's card; returns its id.

        The username is stored lower case: Telegram usernames are
        case-insensitive, and `@Example_saver` / `@example_saver` must be one card,
        not two. Empty arguments never erase what is already known — a second
        look at a chat sees less than the first one did.
        """
        name = (username or "").strip()
        if not name:
            raise ValueError("contact username is empty")
        if not name.startswith("@"):
            name = "@" + name
        ref = (chat_ref or "").strip().lower()
        if status is not None and status not in self.CONTACT_STATUSES:
            raise ValueError(f"unknown contact status: {status!r}")
        now = _utcnow_iso()
        await self._db.execute(
            "INSERT INTO outreach_contacts "
            " (owner_id, chat_ref, username, title, role, status, account,"
            "  note, referred_to, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id, username, chat_ref) DO UPDATE SET "
            "  title = COALESCE(NULLIF(?, ''), outreach_contacts.title), "
            "  role = COALESCE(NULLIF(?, ''), outreach_contacts.role), "
            "  status = COALESCE(?, outreach_contacts.status), "
            "  account = COALESCE(NULLIF(?, ''), outreach_contacts.account), "
            "  note = COALESCE(NULLIF(?, ''), outreach_contacts.note), "
            "  referred_to = COALESCE(NULLIF(?, ''), outreach_contacts.referred_to), "
            "  updated_at = ?",
            (int(owner_id), ref, name.lower(), title or "", role or "admin",
             status or "new", account or "guest", note or "", referred_to or "",
             now, now,
             title or "", role or "", status, account or "", note or "",
             referred_to or "", now))
        await self._db.commit()
        cur = await self._db.execute(
            "SELECT id FROM outreach_contacts "
            "WHERE owner_id = ? AND username = ? AND chat_ref = ?",
            (int(owner_id), name.lower(), ref))
        row = await cur.fetchone()
        return int(row["id"])

    async def blocked_outreach_refs(self, owner_id: int) -> set:
        """Campaign chats this account cannot post into (`publish_state`).

        `joined` in `outreach_targets` says the account is a MEMBER; it does not
        say the chat accepts its messages. After the Lols ban (17.11.2026)
        eleven of twenty-three «joined» chats answer `chat_banned` or
        `chat_forbidden`, and asking their admins for permission would be a
        promise the campaign cannot keep. The refs come back lower-case.
        """
        cur = await self._db.execute(
            "SELECT t.ref AS ref FROM outreach_targets t "
            "JOIN publish_state p ON p.chat_id = t.chat_id "
            "  AND p.owner_id = t.owner_id "
            "WHERE t.owner_id = ? AND p.state IN ('blocked', 'removing')",
            (int(owner_id),))
        return {str(row["ref"] or "").lower() for row in await cur.fetchall()}

    async def get_outreach_contact(self, contact_id: int):
        cur = await self._db.execute(
            "SELECT * FROM outreach_contacts WHERE id = ?", (int(contact_id),))
        return await cur.fetchone()

    async def find_outreach_contact(self, owner_id: int, username: str,
                                    chat_ref: str = ""):
        name = (username or "").strip().lower()
        if name and not name.startswith("@"):
            name = "@" + name
        cur = await self._db.execute(
            "SELECT * FROM outreach_contacts "
            "WHERE owner_id = ? AND username = ? AND chat_ref = ?",
            (int(owner_id), name, (chat_ref or "").strip().lower()))
        return await cur.fetchone()

    async def list_outreach_contacts(self, statuses=None,
                                     owner_id: Optional[int] = None) -> list:
        """Cards by state, the ones needing attention first."""
        sql = "SELECT * FROM outreach_contacts"
        where, args = [], []
        if owner_id:
            where.append("owner_id = ?")
            args.append(int(owner_id))
        if statuses:
            where.append("status IN (%s)" % ",".join("?" * len(statuses)))
            args.extend(statuses)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += (" ORDER BY CASE status WHEN 'replied' THEN 0 WHEN 'new' THEN 1 "
                "WHEN 'sent' THEN 2 WHEN 'referred' THEN 3 ELSE 4 END, id")
        cur = await self._db.execute(sql, tuple(args))
        return await cur.fetchall()

    async def contact_counts(self, owner_id: Optional[int] = None) -> dict:
        sql = "SELECT status, COUNT(*) AS n FROM outreach_contacts"
        args = ()
        if owner_id:
            sql += " WHERE owner_id = ?"
            args = (int(owner_id),)
        sql += " GROUP BY status"
        cur = await self._db.execute(sql, args)
        return {row["status"]: int(row["n"]) for row in await cur.fetchall()}

    async def contact_accounts(self, owner_id: Optional[int] = None) -> list:
        """The reader accounts that own a card in the ledger, alphabetically.

        The morning digest is headed by them (`ops.account_text`): its numbers
        cover the whole ledger, and a digest that named one account would lie
        once letters go from more than one.
        """
        sql = "SELECT DISTINCT account FROM outreach_contacts"
        args = ()
        if owner_id:
            sql += " WHERE owner_id = ?"
            args = (int(owner_id),)
        sql += " ORDER BY account"
        cur = await self._db.execute(sql, args)
        return [row["account"] for row in await cur.fetchall() if row["account"]]

    async def set_contact_status(self, contact_id: int, status: str,
                                 note: Optional[str] = None,
                                 referred_to: Optional[str] = None) -> None:
        """Records where the negotiation stands. An unknown word is refused."""
        if status not in self.CONTACT_STATUSES:
            raise ValueError(f"unknown contact status: {status!r}")
        await self._db.execute(
            "UPDATE outreach_contacts SET status = ?, "
            "  note = COALESCE(NULLIF(?, ''), note), "
            "  referred_to = COALESCE(NULLIF(?, ''), referred_to), "
            "  updated_at = ? WHERE id = ?",
            (status, note or "", (referred_to or "").lower(), _utcnow_iso(),
             int(contact_id)))
        await self._db.commit()

    async def mark_contact_out(self, contact_id: int, message_id: Optional[int],
                               attempt: bool = True) -> None:
        """A letter went out: the card waits for an answer from now on."""
        now = _utcnow_iso()
        await self._db.execute(
            "UPDATE outreach_contacts SET status = 'sent', last_out_at = ?, "
            "  last_out_id = COALESCE(?, last_out_id), "
            "  attempts = attempts + ?, updated_at = ? WHERE id = ?",
            (now, message_id, 1 if attempt else 0, now, int(contact_id)))
        await self._db.commit()

    async def mark_contact_in(self, contact_id: int, message_id: Optional[int],
                              status: str = "replied") -> None:
        """He answered: the card moves on and remembers the last answer id."""
        now = _utcnow_iso()
        await self._db.execute(
            "UPDATE outreach_contacts SET status = ?, last_in_at = ?, "
            "  last_in_id = COALESCE(?, last_in_id), updated_at = ? "
            "WHERE id = ?",
            (status, now, message_id, now, int(contact_id)))
        await self._db.commit()

    async def contacts_for_reply_check(self, statuses=("sent", "replied"),
                                       limit: int = 20) -> list:
        """Cards whose answer has to be looked for (our letter went out)."""
        # Newest activity first: a live conversation must not be pushed out of
        # the window by a dozen silent ones (the list is capped).
        sql = ("SELECT * FROM outreach_contacts "
               "WHERE status IN (%s) AND last_out_at IS NOT NULL "
               "ORDER BY COALESCE(last_in_at, last_out_at) DESC LIMIT ?"
               % ",".join("?" * len(statuses)))
        cur = await self._db.execute(sql, (*statuses, int(limit)))
        return await cur.fetchall()

    async def queue_letter(self, owner_id: int, contact_id: int, body: str,
                           account: str = "guest",
                           due_at: Optional[str] = None,
                           status: str = "queued",
                           purpose: str = "return") -> int:
        """Puts one letter into the queue (or keeps it as a `draft`); returns id.

        A draft is not sent: the owner reads it first (`letters.drafts_tick`)
        and his «Отправить» calls `approve_letter`. `purpose` says why the
        letter exists (`return` — ask a chat to take us back, `deal` — a
        placement or partnership offer); the send pass reads it, because a
        cold first-touch letter to a working chat is frozen.
        """
        text = (body or "").strip()
        if not text:
            raise ValueError("letter body is empty")
        if status not in ("queued", "draft"):
            raise ValueError(f"unknown letter state: {status!r}")
        if purpose not in ("return", "deal"):
            raise ValueError(f"unknown letter purpose: {purpose!r}")
        now = _utcnow_iso()
        cur = await self._db.execute(
            "INSERT INTO outreach_letters "
            " (contact_id, owner_id, account, body, status, purpose, due_at,"
            "  created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(contact_id), int(owner_id), account or "guest", text,
             status, purpose, due_at or now, now, now))
        await self._db.commit()
        return int(cur.lastrowid)

    async def get_letter(self, letter_id: int):
        """One letter with the person it is for (None when it is gone)."""
        cur = await self._db.execute(
            "SELECT l.*, c.username AS to_username, c.chat_ref AS to_chat_ref, "
            "  c.title AS to_title "
            "FROM outreach_letters l JOIN outreach_contacts c "
            "  ON c.id = l.contact_id WHERE l.id = ?", (int(letter_id),))
        return await cur.fetchone()

    async def drafts_due(self, limit: int = 3) -> list:
        """Drafts the owner has not been shown yet, the oldest first."""
        cur = await self._db.execute(
            "SELECT l.*, c.username AS to_username, c.chat_ref AS to_chat_ref, "
            "  c.title AS to_title "
            "FROM outreach_letters l JOIN outreach_contacts c "
            "  ON c.id = l.contact_id "
            "WHERE l.status = 'draft' AND l.notified_at IS NULL "
            "ORDER BY l.id LIMIT ?", (int(limit),))
        return await cur.fetchall()

    async def mark_letter_notified(self, letter_id: int) -> None:
        await self._db.execute(
            "UPDATE outreach_letters SET notified_at = ?, updated_at = ? "
            "WHERE id = ?", (_utcnow_iso(), _utcnow_iso(), int(letter_id)))
        await self._db.commit()

    async def update_letter_body(self, letter_id: int, body: str) -> bool:
        """Replaces the text of a DRAFT; a queued or sent letter is final.

        Editing a letter that has already left (or is about to) would make the
        log lie about what the person actually received.
        """
        text = (body or "").strip()
        if not text:
            raise ValueError("letter body is empty")
        cur = await self._db.execute(
            "UPDATE outreach_letters SET body = ?, updated_at = ? "
            "WHERE id = ? AND status = 'draft'",
            (text, _utcnow_iso(), int(letter_id)))
        await self._db.commit()
        return bool(cur.rowcount)

    async def approve_letter(self, letter_id: int) -> bool:
        """The owner approved a draft: it joins the queue. False if not a draft."""
        cur = await self._db.execute(
            "UPDATE outreach_letters SET status = 'queued', due_at = ?, "
            "  updated_at = ? WHERE id = ? AND status = 'draft'",
            (_utcnow_iso(), _utcnow_iso(), int(letter_id)))
        await self._db.commit()
        return bool(cur.rowcount)

    async def next_letter(self, now: str) -> Optional[dict]:
        """The oldest letter whose turn has come, with its contact's card."""
        cur = await self._db.execute(
            "SELECT l.*, c.username AS to_username, c.title AS to_title, "
            "  c.chat_ref AS to_chat_ref, c.status AS contact_status, "
            "  c.attempts AS contact_attempts "
            "FROM outreach_letters l "
            "JOIN outreach_contacts c ON c.id = l.contact_id "
            "WHERE l.status = 'queued' AND COALESCE(l.due_at, l.created_at) <= ? "
            "  AND c.status IN ('new', 'silent') "
            "ORDER BY COALESCE(l.due_at, l.created_at), l.id LIMIT 1",
            (now,))
        return await cur.fetchone()

    async def set_letter_result(self, letter_id: int, status: str,
                                error: Optional[str] = None,
                                message_id: Optional[int] = None,
                                attempt: bool = False,
                                due_at: Optional[str] = None) -> None:
        now = _utcnow_iso()
        await self._db.execute(
            "UPDATE outreach_letters SET status = ?, error = ?, "
            "  message_id = COALESCE(?, message_id), "
            "  sent_at = CASE WHEN ? = 'sent' THEN ? ELSE sent_at END, "
            "  due_at = COALESCE(?, due_at), "
            "  attempts = attempts + ?, updated_at = ? WHERE id = ?",
            (status, error or "", message_id, status, now, due_at,
             1 if attempt else 0, now, int(letter_id)))
        await self._db.commit()

    async def letters_sent_since(self, stamp: str, account: str) -> int:
        cur = await self._db.execute(
            "SELECT COUNT(*) AS n FROM outreach_letters "
            "WHERE account = ? AND status = 'sent' AND sent_at >= ?",
            (account, stamp))
        row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def last_letter_sent_at(self, account: str) -> Optional[str]:
        cur = await self._db.execute(
            "SELECT MAX(sent_at) AS stamp FROM outreach_letters "
            "WHERE account = ? AND status = 'sent'", (account,))
        row = await cur.fetchone()
        return row["stamp"] if row and row["stamp"] else None

    async def letter_counts(self) -> dict:
        cur = await self._db.execute(
            "SELECT status, COUNT(*) AS n FROM outreach_letters GROUP BY status")
        return {row["status"]: int(row["n"]) for row in await cur.fetchall()}

    async def list_letters(self, statuses=("queued",), limit: int = 50) -> list:
        """Letters in the named states, with the person each one is for."""
        sql = ("SELECT l.*, c.username AS to_username, c.chat_ref AS to_chat_ref "
               "FROM outreach_letters l JOIN outreach_contacts c "
               "  ON c.id = l.contact_id "
               "WHERE l.status IN (%s) ORDER BY COALESCE(l.due_at, l.created_at), "
               "l.id LIMIT ?" % ",".join("?" * len(statuses)))
        cur = await self._db.execute(sql, (*statuses, int(limit)))
        return await cur.fetchall()

    async def last_join_stamp(self, reader: str) -> Optional[str]:
        """When this reader account last joined a chat (MSK stamp), or None.

        Used to rebuild the campaign's join pace after a restart: the pace is
        in memory, and without this a restart granted one immediate join —
        two joins a minute apart when it followed a join.
        """
        cur = await self._db.execute(
            "SELECT MAX(joined_at) AS stamp FROM memberships WHERE reader = ?",
            (reader,))
        row = await cur.fetchone()
        return row["stamp"] if row and row["stamp"] else None

    async def pending_outreach_joins(self, now: str, limit: int = 1) -> list:
        """Targets that still need a join, the least-tried first.

        Ordered by `join_attempts` before `id` on purpose: ordered by id alone,
        ONE chat that keeps failing sat at the head and was retried on every
        tick while the rest of the campaign waited behind it. A flaky chat now
        goes to the back of the queue and the others proceed.

        `next_run_at` is the target's own cooldown. A transient failure spends
        no attempt (`join_target`, `count=False`), so attempts alone cannot move
        it out of the head — and a failure that is transient yet persistent then
        held the queue for hours (@example_names, 17.11: seven hours without
        a single join). A cooled-down target is served by no pass until its
        stamp passes; `now` is the campaign's own MSK clock (`outreach.now_stamp`).
        """
        cur = await self._db.execute(
            "SELECT * FROM outreach_targets "
            "WHERE join_mode = 'auto' AND join_state IN ('new', 'failed') "
            "  AND (next_run_at IS NULL OR next_run_at <= ?) "
            "ORDER BY join_attempts, id LIMIT ?", (now, int(limit)))
        return await cur.fetchall()

    async def due_outreach_verifications(self, now: str, limit: int = 5,
                                         block_retry_hours: float = None,
                                         block_errors=()) -> list:
        """Targets whose write permission must be checked.

        `checking` — the join just happened, the first look is pending.
        `verify` — the chat muted us and the target waits (a human may pass its
        anti-spam check), so it is looked at again later.

        A chat that mutes new members answers «forbidden» until the check is
        passed, so neither state is ever posted to. `next_run_at` carries the
        next LOOK, not a post: neither state is picked by `due_outreach_targets`.

        `block_retry_hours` + `block_errors` add a third kind: a chat set aside
        for a reason that CAN change is looked at once a day, so the admin's
        work list empties itself when the owner joins the chat by hand. Those
        come LAST (a fresh join's first check must never wait behind them), and
        `updated_at` — always UTC — is what the age is read from.
        """
        sql = ("SELECT * FROM outreach_targets "
               "WHERE (join_state IN ('checking', 'verify', 'gate') "
               "       AND (next_run_at IS NULL OR next_run_at <= ?))")
        args: list = [now]
        if block_retry_hours and block_errors:
            cutoff = (datetime.now(timezone.utc)
                      - timedelta(hours=float(block_retry_hours)))
            # `instr(...) = 1` is «starts with» without LIKE's wildcards: the
            # reasons carry a suffix («verify_timeout:muted») and one prefix
            # contains an underscore, which LIKE would read as «any character».
            starts = " OR ".join("instr(last_join_error, ?) = 1"
                                 for _ in block_errors)
            # Age is read from `updated_at` ALONE: a blocked row often has no
            # `next_run_at` at all (the request it waited for is gone), and
            # «no stamp means due now» turned such a chat into a permission
            # request on EVERY pass instead of the promised one a day.
            # `left` (the owner walked out himself) is looked at the same way:
            # one cheap question a day, so a chat he re-enters comes back by
            # itself and a chat he left stays quiet.
            sql += (" OR (join_state IN ('blocked', 'left') AND (%s) "
                    "       AND updated_at <= ?)" % starts)
            args.extend(block_errors)
            args.append(cutoff.replace(microsecond=0).isoformat())
        sql += (" ORDER BY CASE WHEN join_state IN ('blocked', 'left') "
                "THEN 1 ELSE 0 END, next_run_at, id LIMIT ?")
        args.append(int(limit))
        cur = await self._db.execute(sql, tuple(args))
        return await cur.fetchall()

    async def mark_outreach_join(self, target_id: int, state: str,
                                 error: Optional[str] = None,
                                 joined_at: Optional[str] = None,
                                 next_run_at: Optional[str] = None,
                                 count: bool = True,
                                 why: Optional[str] = None,
                                 verify_attempts: Optional[int] = None,
                                 now: Optional[str] = None) -> None:
        """Records one join attempt (the counter drives the give-up rule).

        `count=False` is for a state change that is not an attempt: a spent
        daily budget is a fault of the day, and an approval discovered later
        must not make a chat look harder to join than it was.

        `why` names the step that made the change, and EVERY transition is
        written to the file log as `outreach state id=N old->new why=...`. It
        used to be invisible: on 17.11 five working chats turned up `blocked`
        and the log could not say which step had put them in the check queue —
        the state is written from six different places, and only some of them
        announced themselves.

        `verify_attempts` (optional) carries the retry counter of a look that
        could not FIND the chat: 0 resets it after a successful look, and the
        caller counts up while the lookup keeps failing (`ENTITY_*` in
        service/outreach.py).
        """
        stamp = now or _utcnow_iso()
        cur = await self._db.execute(
            "SELECT join_state, owner_id, last_join_error FROM outreach_targets "
            "WHERE id = ?", (int(target_id),))
        row = await cur.fetchone()
        previous = row["join_state"] if row is not None else None
        await self._db.execute(
            "UPDATE outreach_targets SET join_state = ?, "
            " join_attempts = join_attempts + ?, last_join_error = ?, "
            " joined_at = COALESCE(?, joined_at), "
            " next_run_at = COALESCE(?, next_run_at), "
            " verify_attempts = COALESCE(?, verify_attempts), updated_at = ? "
            "WHERE id = ?",
            (state, 1 if count else 0, error, joined_at, next_run_at,
             verify_attempts, stamp, int(target_id)))
        await self._db.commit()
        if previous != state:
            ev(f"outreach state id={target_id} {previous or '-'}->{state} "
               f"why={why or error or '-'}")
            await self._log_verdict(
                int(row["owner_id"]) if row is not None else None,
                previous, state, error, now=stamp,
                was_error=row["last_join_error"] if row is not None else None)

    async def _log_verdict(self, owner_id: Optional[int], previous: Optional[str],
                           state: str, error: Optional[str],
                           now: Optional[str] = None,
                           was_error: Optional[str] = None) -> None:
        """Journals a chat's verdict, so «сколько отказов было вчера» has an answer.

        `outreach_targets` keeps only the LAST state and no timestamp of the
        decision, so a daily report built from it either lies or guesses. One
        row per verdict costs nothing and carries the reason: `join` is a chat
        we could not get into (or whose request nobody approved), `post` is a
        chat that served us and stopped (deleted the digest, forbade posting).
        """
        # `gate` is journaled too: a chat that refused a newcomer is still a
        # chat the campaign did not get into, and the daily report has a word
        # for it («не пускают новичков»). `left` is not a refusal — the owner
        # walked out on purpose.
        if state not in ("blocked", "rejected", "gate"):
            return
        if error and error == was_error:
            # The same verdict on the same reason: an already-set-aside chat is
            # looked at once a day (`outreach.daily_look`), and counting that
            # daily glance as a fresh refusal would inflate every report.
            return
        # A chat that threw a NEWCOMER out is a lost join, not a lost reader,
        # even though the state it came from was `joined` (26.11.2026).
        stage = ("post" if previous == "joined" and state != "gate"
                 else "join")
        detail = f"{stage}:{state}:{(error or '-')[:40]}"
        await self.log_event(owner_id, "outreach_verdict", detail, now=now)

    async def outreach_daily_counts(self, start: str, end: str,
                                    owner_id: int) -> dict:
        """One day's numbers for the «Рассылка» report (`service/daily.py`).

        `start`/`end` bound the span in UTC ISO stamps: every MSK day starts
        three hours before its date, so the caller converts once and the SQL
        stays a plain comparison. Counters (`posts_ok`) hold «всего», never
        «за день» — anything that has a timestamp is counted from it.
        """
        async def one(sql: str, params: tuple) -> int:
            cur = await self._db.execute(sql, params)
            row = await cur.fetchone()
            return int((row[0] if row is not None else 0) or 0)

        joined = await one(
            "SELECT COUNT(*) FROM outreach_targets "
            "WHERE owner_id = ? AND joined_at >= ? AND joined_at < ?",
            (int(owner_id), start, end))
        untried = await one(
            "SELECT COUNT(*) FROM outreach_targets "
            "WHERE owner_id = ? AND join_attempts = 0", (int(owner_id),))
        cur = await self._db.execute(
            "SELECT join_state, COUNT(*) AS n FROM outreach_targets "
            "WHERE owner_id = ? GROUP BY join_state", (int(owner_id),))
        by_state = {row["join_state"]: int(row["n"]) for row in await cur.fetchall()}
        cur = await self._db.execute(
            "SELECT detail, COUNT(*) AS n FROM events "
            "WHERE kind = 'outreach_verdict' AND tg_user_id = ? "
            "AND ts >= ? AND ts < ? GROUP BY detail",
            (int(owner_id), start, end))
        verdicts = {str(row["detail"] or ""): int(row["n"])
                    for row in await cur.fetchall()}
        # Publications are counted for the CAMPAIGN's chats only: the owner's
        # own chats and the guests' go out through the same table, and a
        # campaign report that swallowed them would overstate the campaign.
        campaign_chats = ("SELECT chat_id FROM outreach_targets "
                          "WHERE owner_id = ? AND chat_id IS NOT NULL")
        pub_ok = await one(
            f"SELECT COUNT(*) FROM publications WHERE ok = 1 AND ts >= ? "
            f"AND ts < ? AND chat_id IN ({campaign_chats})",
            (start, end, int(owner_id)))
        pub_fail = await one(
            f"SELECT COUNT(*) FROM publications WHERE ok = 0 AND ts >= ? "
            f"AND ts < ? AND chat_id IN ({campaign_chats})",
            (start, end, int(owner_id)))
        removed = await one(
            f"SELECT COUNT(*) FROM publications WHERE removed_at >= ? "
            f"AND removed_at < ? AND chat_id IN ({campaign_chats})",
            (start, end, int(owner_id)))
        # «Живой» is a publication that ACTUALLY goes out: the chat's state is
        # `ok` and a delivery is on record. A joined chat that never published
        # is potential, not a reader, and the report is about readers.
        live = await one(
            "SELECT COUNT(*) FROM publish_state s WHERE s.state = 'ok' "
            "AND EXISTS (SELECT 1 FROM publications p WHERE p.ok = 1 "
            "AND p.owner_id = s.owner_id AND p.chat_id = s.chat_id)", ())
        removing = await one(
            "SELECT COUNT(*) FROM publish_state WHERE state = 'removing'", ())
        return {"joined": joined, "untried": untried, "by_state": by_state,
                "verdicts": verdicts, "pub_ok": pub_ok, "pub_fail": pub_fail,
                "removed": removed, "live": live, "removing": removing}


    async def mark_outreach_left(self, target_id: int,
                                 error: Optional[str] = None,
                                 left_at: Optional[str] = None) -> None:
        """Records that the account left a refused chat — or failed to leave.

        `left_at` stays NULL while the chat has not let go: leaving is then
        retried on a later pass, never silently forgotten. On success the
        subscription slot is given back, which is the whole point of the step.
        """
        now = _utcnow_iso()
        await self._db.execute(
            "UPDATE outreach_targets SET left_at = COALESCE(?, left_at), "
            " last_join_error = COALESCE(?, last_join_error), updated_at = ? "
            "WHERE id = ?", (left_at, error, now, int(target_id)))
        await self._db.commit()

    async def list_outreach_to_leave(self, limit: int = 1) -> list:
        """Chats the account is still sitting in and must give back.

        Four kinds qualify:

        * a chat the campaign refused on its OWN reason (`probe_verdict` is
          `foreign` or `board`);
        * a forum we are already inside that had no suitable topic for two days
          (`rejected` with `topic_none_since` set): a chat we cannot serve holds
          a subscription slot and a place in the operator's list for ever
          otherwise (owner's rule, 1.12.2026). The stamp is the marker, not
          `last_join_error`: a failed leave rewrites the error, and a retry must
          still know the reason. A forum refused BEFORE the join has no
          membership and no row to leave (`joined_at IS NULL`);
        * a chat that DELETED our digest (`blocked` with `publish_removing`):
          the owner's rule of 22.11.2026 — such a chat is not served again, and
          staying in it only holds a subscription slot. The target stays
          `blocked`; what changes is that we are no longer inside;
        * a chat an admin refused elsewhere (`blocked` with
          `chat_refused_elsewhere`), a duplicate of a chat another account
          already serves (`blocked` with `duplicate_posted_elsewhere`,
          `tools/dedup_targets.py`), or a chat whose anti-spam bot called us
          spam for good (`blocked` with `antispam_stop`, one mute too many):
          the join path closes the row, but the account may already be inside
          or waiting for approval — the request is cancelled and the membership
          given back. Only a row that HAS a membership is touched: a pre-join
          refusal left nothing to give back.

        `left_at IS NULL` is what makes the step retryable.
        """
        cur = await self._db.execute(
            "SELECT * FROM outreach_targets "
            "WHERE left_at IS NULL AND ("
            "  (join_state = 'rejected' AND probe_verdict IN ('foreign', 'board'))"
            "  OR (join_state = 'rejected' AND joined_at IS NOT NULL"
            "      AND topic_none_since IS NOT NULL)"
            "  OR (join_state = 'blocked'"
            "      AND instr(COALESCE(last_join_error, ''), 'publish_removing') = 1)"
            "  OR (join_state = 'blocked' AND chat_id IS NOT NULL"
            "      AND last_join_error IN ('chat_refused_elsewhere',"
            "                             'duplicate_posted_elsewhere',"
            "                             'antispam_stop')"
            "      AND EXISTS (SELECT 1 FROM memberships m"
            "                  WHERE m.chat_id = outreach_targets.chat_id))"
            ") ORDER BY id LIMIT ?", (int(limit),))
        return await cur.fetchall()

    async def mark_outreach_probe(self, target_id: int, verdict: str,
                                  note: Optional[str] = None) -> None:
        """Records what the content probe made of the chat (the report reads it)."""
        await self._db.execute(
            "UPDATE outreach_targets SET probe_verdict = ?, probe_note = ? "
            "WHERE id = ?", (verdict, note, int(target_id)))
        await self._db.commit()

    async def mark_outreach_topic(self, target_id: int,
                                  topic_id: Optional[int],
                                  title: Optional[str] = None,
                                  state: Optional[str] = None) -> None:
        """Remembers the forum topic this target posts into.

        `topic_id` is the id of the topic's root message (what `sendMessage`
        takes as `reply_to`), not `ForumTopic.top_message`. Passing None clears
        the choice — the caller then records why in `state` ('none' for a forum
        with nothing open, 'failed' for a look that must be repeated, 'chat'
        when the entity turned out not to be a forum).
        A missing row is a no-op: a target deleted by a `replace` import must
        not make a running campaign raise.
        """
        await self._db.execute(
            "UPDATE outreach_targets SET topic_id = ?, topic_title = ?, "
            " topic_state = ?, updated_at = ? WHERE id = ?",
            (None if topic_id is None else int(topic_id),
             title if topic_id is not None else None, state, _utcnow_iso(),
             int(target_id)))
        await self._db.commit()

    async def start_topic_none(self, target_id: int, stamp: str) -> None:
        """Stamps the FIRST «no suitable topic» answer, leaving it alone after.

        The wait is measured from the first answer: a repeated look must not
        move the start, or a chat that is scanned every interval would never
        reach the deadline.
        """
        await self._db.execute(
            "UPDATE outreach_targets SET topic_none_since = "
            "COALESCE(topic_none_since, ?) WHERE id = ?",
            (stamp, int(target_id)))
        await self._db.commit()

    async def clear_topic_none(self, target_id: int) -> None:
        """Forgets the wait: a topic was found, the chat is served again."""
        await self._db.execute(
            "UPDATE outreach_targets SET topic_none_since = NULL WHERE id = ?",
            (int(target_id),))
        await self._db.commit()

    async def mark_outreach_post(self, target_id: int, ok: bool,
                                 error_class: Optional[str] = None,
                                 next_run_at: Optional[str] = None) -> None:
        """Records one dispatch: a post sent, or a run that failed.

        `first_post` is cleared only on success — a run that produced nothing
        never spent the showcase window of a chat — and `last_post_at` is the
        stamp of the last PUBLISHED post only. That stamp is the boundary the
        campaign's minimum counts from (`outreach.count_new`): moving it on a
        failure would declare the messages of a run that produced nothing to be
        «already summarised», and a quiet chat would then skip material it never
        covered.
        """
        now = _utcnow_iso()
        await self._db.execute(
            "UPDATE outreach_targets SET "
            " posts_ok = posts_ok + ?, posts_failed = posts_failed + ?, "
            " last_post_at = COALESCE(?, last_post_at), last_error_class = ?, "
            " first_post = CASE WHEN ? = 1 THEN 0 ELSE first_post END, "
            " next_run_at = COALESCE(?, next_run_at), updated_at = ? "
            "WHERE id = ?",
            (1 if ok else 0, 0 if ok else 1, now if ok else None, error_class,
             1 if ok else 0, next_run_at, now, int(target_id)))
        await self._db.commit()

    async def mark_outreach_skip(self, target_id: int,
                                 next_run_at: Optional[str] = None,
                                 error_class: Optional[str] = None,
                                 note: Optional[str] = None) -> None:
        """Records a check that found too little new material to post about.

        Not a failure and not a post: `posts_failed` would make a quiet chat
        look broken, and `posts_ok` would claim a publication that never
        happened. `last_post_at` stays put — it is the boundary the next check
        counts from, and moving it would restart the accumulation. The slot
        moves on, so a quiet chat is looked at again on the next interval
        (`outreach.MIN_NEW_DIVISOR`).

        `error_class` names the reason when the skip was not about volume — a
        finished round whose copy never reached the chat (`publish_too_short`,
        `publish_limit`, …): the round did happen, but there is nothing to
        count as a post (see `outreach.dispatch_target`).
        """
        now = _utcnow_iso()
        await self._db.execute(
            "UPDATE outreach_targets SET posts_skipped = posts_skipped + 1, "
            " last_error_class = COALESCE(?, last_error_class), "
            " last_skip_at = ?, "
            " last_skip_note = COALESCE(NULLIF(?, ''), last_skip_note), "
            " next_run_at = COALESCE(?, next_run_at), updated_at = ? "
            "WHERE id = ?",
            (error_class, now, note or "", next_run_at, now, int(target_id)))
        await self._db.commit()

    # ── personal joins through the bot («Добавить чат») ──────────────────────
    # The admin panel's second work list: a guest's own add is not a campaign
    # target, and `memberships` cannot name the user who asked (it is keyed by
    # the shared ACCOUNT). See the `guest_joins` schema comment.

    async def upsert_guest_join(self, owner_id: int, reader: str, ref: str,
                                state: str, reason: Optional[str] = None,
                                chat_id: Optional[int] = None,
                                username: Optional[str] = None,
                                title: Optional[str] = None,
                                via: str = "guest") -> Optional[str]:
        """Records what one connect attempt did, keyed by (owner, reference).

        `via` says which door the chat came through: «guest» is the bot's own
        «Добавить чат», «panel» is the admin panel's «чат для гостей». Both are
        the owner's work list — the difference is only who is named as the one
        who tried.

        Re-adding the same chat updates the same row: the panel needs the
        current outcome, not a history of attempts. Returns the state the row
        had before this add (None for a new one), so the caller can tell a
        fresh outcome from a repeated press with the same result: a notice
        about a dead end must not repeat on every tap of the same button.
        """
        now = _utcnow_iso()
        cur = await self._db.execute(
            "SELECT state FROM guest_joins WHERE owner_id = ? AND ref = ?",
            (int(owner_id), ref))
        existing = await cur.fetchone()
        previous = existing["state"] if existing is not None else None
        await self._db.execute(
            """
            INSERT INTO guest_joins (owner_id, reader, ref, chat_id, username,
                                     title, state, reason, via, created_at,
                                     updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(owner_id, ref) DO UPDATE SET
                reader   = excluded.reader,
                chat_id  = COALESCE(excluded.chat_id, guest_joins.chat_id),
                username = COALESCE(excluded.username, guest_joins.username),
                title    = COALESCE(excluded.title, guest_joins.title),
                state    = excluded.state,
                reason   = excluded.reason,
                via      = excluded.via,
                updated_at = excluded.updated_at
            """,
            (int(owner_id), reader, ref, chat_id, username, title, state,
             reason, via or "guest", now, now))
        await self._db.commit()
        return previous

    async def guest_join_owners(self, reader: str, chat_id: int) -> list:
        """Owner ids of the connect attempts that name this chat and account.

        A chat connected for guests through the panel has no `chats` row at
        all, so `list_chat_owners` knows nobody: the news «approved» / «gave
        up» would go nowhere. This is the fallback the membership watcher uses
        (`service/membership.py`).
        """
        cur = await self._db.execute(
            "SELECT DISTINCT owner_id FROM guest_joins "
            "WHERE reader = ? AND chat_id = ?", (reader, int(chat_id)))
        return [int(row["owner_id"]) for row in await cur.fetchall()]

    async def list_guest_joins(self, states=None) -> list:
        """Personal adds, newest first; `states` filters what the caller shows."""
        sql = "SELECT * FROM guest_joins"
        args: tuple = ()
        if states:
            sql += " WHERE state IN (%s)" % ",".join("?" * len(states))
            args = tuple(states)
        sql += " ORDER BY updated_at DESC, id DESC"
        cur = await self._db.execute(sql, args)
        return await cur.fetchall()

    async def guest_join_counts(self) -> dict:
        """How many personal adds ended each way (the panel's note line)."""
        cur = await self._db.execute(
            "SELECT state, COUNT(*) AS n FROM guest_joins GROUP BY state")
        return {row["state"]: int(row["n"]) for row in await cur.fetchall()}

    async def list_failed_guest_joins(self, reader: Optional[str] = None,
                                      chat_id: Optional[int] = None) -> list:
        """Failed personal adds a participation check can still settle.

        `chat_id IS NOT NULL`: an invite whose id never arrived is followed
        through `pending_invites`, not here. Without arguments this is the whole
        retry queue, oldest first — the order the re-checks became due in
        (`service/membership.py::_watch_failed`). With `reader` + `chat_id` it
        is every attempt that named one chat, whatever the reason: once the
        account is inside, all of them are successes.
        """
        where = ["state = 'failed'", "chat_id IS NOT NULL"]
        args: list = []
        if reader is not None:
            where.append("reader = ?")
            args.append(reader)
        if chat_id is not None:
            where.append("chat_id = ?")
            args.append(int(chat_id))
        cur = await self._db.execute(
            "SELECT * FROM guest_joins WHERE " + " AND ".join(where)
            + " ORDER BY updated_at ASC, id ASC", tuple(args))
        return await cur.fetchall()

    async def settle_guest_joins(self, state: str,
                                 reason: Optional[str] = None,
                                 reader: Optional[str] = None,
                                 chat_id: Optional[int] = None,
                                 owner_id: Optional[int] = None,
                                 ref: Optional[str] = None) -> int:
        """Settles waiting personal adds that a later answer belongs to.

        Two shapes, because the watcher holds different keys: an approval found
        through the membership knows the CHAT (`reader` + `chat_id`), while an
        invite request hides the chat until it is let in, so the owner and the
        reference (`+hash`) are all there is. Only rows still `pending` move —
        an add that already has an outcome never changes it. Returns how many.
        """
        where = ["state = 'pending'"]
        args: list = []
        for column, value in (("reader", reader), ("chat_id", chat_id),
                              ("owner_id", owner_id), ("ref", ref)):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(int(value) if column in ("chat_id", "owner_id")
                            else value)
        now = _utcnow_iso()
        cur = await self._db.execute(
            f"UPDATE guest_joins SET state = ?, reason = ?, updated_at = ? "
            f"WHERE {' AND '.join(where)}", (state, reason, now, *args))
        await self._db.commit()
        return int(cur.rowcount or 0)

    async def outreach_plan_stamp(self, campaign: str) -> Optional[str]:
        """The plan hash last applied to a campaign, from its own rows.

        Stored on the target rows instead of a side file: a campaign whose rows
        are gone (or whose DB was restored) must re-apply its plan, not believe
        a stale file hash. All targets of one campaign are written from one
        plan, so one row carries the stamp.
        """
        cur = await self._db.execute(
            "SELECT plan_hash FROM outreach_campaigns WHERE campaign = ?",
            (campaign,))
        row = await cur.fetchone()
        return row["plan_hash"] if row and row["plan_hash"] else None

    async def save_outreach_campaign(self, campaign: str, owner_id: int,
                                     plan_hash: str,
                                     source: str = "") -> None:
        """Records the plan applied to a campaign (the re-import marker)."""
        now = _utcnow_iso()
        await self._db.execute(
            "INSERT INTO outreach_campaigns "
            "  (campaign, owner_id, plan_hash, source, updated_at) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT(campaign) DO UPDATE SET "
            "  owner_id = excluded.owner_id, plan_hash = excluded.plan_hash, "
            "  source = excluded.source, applied_at = excluded.updated_at, "
            "  updated_at = excluded.updated_at",
            (campaign, int(owner_id), plan_hash, source, now))
        await self._db.commit()

    async def list_outreach_campaigns(self) -> list:
        cur = await self._db.execute(
            "SELECT * FROM outreach_campaigns ORDER BY campaign")
        return await cur.fetchall()

    async def set_outreach_enabled(self, campaign: str, enabled: bool) -> None:
        """A campaign's own flag, for a per-campaign pause later.

        The RUNNING switch is `outreach_paused` in the `settings` table (the
        panel's «⏸ Рассылка»): it must work with no plan applied and no restart,
        which a row that only exists after an import cannot promise.
        """
        await self._db.execute(
            "UPDATE outreach_campaigns SET enabled = ?, updated_at = ? "
            "WHERE campaign = ?",
            (1 if enabled else 0, _utcnow_iso(), campaign))
        await self._db.commit()
