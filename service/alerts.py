"""Automatic admin alerts: the operator learns about a user's problem himself.

Why: the journal (`events`) already records truncation, failed publications and
model errors, but nobody looks at it in time. Here those events become a DM to
every id in `Config.admin_ids` (the same route as `/paysupport`), so the admin
does not depend on the user writing first.

Classes (`BOT_ALERT_KINDS`, groups): `truncation` (the summary was capped to
fewer messages than asked), `publish` (the source-chat copy did not go out),
`llm` (the provider rejected the key / ran out of quota), `crash` (the core
raised), `startup` (a model slot has no working key at boot), `backup` (the CSV
copy did not reach GitHub), `signup` (a new user registered), `payment`
(Telegram Stars were received and the message budget credited) and `join` (the
shared guest reader could not be brought into a chat — the account every guest
depends on).

Anti-noise: a per-key cooldown (`BOT_ALERT_MIN_INTERVAL`), the key being the
class plus the subject (`llm:tokenharbor`, `publish:7733`,
`truncation:7733`). Suppressed alerts are counted and reported in the next
message, so one dead key cannot flood the admin with hundreds of DMs.

Delivery: plain text on purpose — error texts carry `<`, `&` and quotes, and a
diagnostic must arrive verbatim. Short line plus the diagnostics in the same
message; a `.txt` attachment only when it does not fit into one message. The
chat's address, when the caller knows it (`fields["link"]`), is printed as a
bare URL under the title: Telegram makes it clickable, and the operator opens
the chat before reading anything else.

Never raises: an alert must not break the user's run, so every failure is
logged (`ev`) and swallowed.
"""

from __future__ import annotations

import os
import tempfile
import time

from aiogram.types import FSInputFile

from service import i18n, ops
from service.log import ev

# Telegram's hard limit is 4096 characters; keep a margin for the header.
TELEGRAM_MESSAGE_LIMIT = 4000

# Fallback language of an alert. The recipient's Telegram locale is unknown in a
# background task (a scheduled run, boot), and the operator of this bot is
# Russian; a language picked by hand in «Настройки» always wins.
ALERT_LANG_FALLBACK = "ru"

# Final kind -> i18n keys. The `llm` class is split by what actually broke, so
# the title alone tells the admin whether to replace a key or just wait.
KIND_TITLES = {
    "truncation": "alert.kind_truncation",
    "publish_failed": "alert.kind_publish_failed",
    "publish_unavailable": "alert.kind_publish_unavailable",
    "llm_auth": "alert.kind_llm_auth",
    "llm_quota": "alert.kind_llm_quota",
    "llm_transient": "alert.kind_llm_transient",
    "llm_other": "alert.kind_llm_other",
    "llm_reserve": "alert.kind_llm_reserve",
    "crash": "alert.kind_crash",
    "startup": "alert.kind_startup",
    "backup_push_failed": "alert.kind_backup_push_failed",
    "signup": "alert.kind_signup",
    "payment": "alert.kind_payment",
    "payment_issue": "alert.kind_payment_issue",
    "publish_forbidden": "alert.kind_publish_forbidden",
    "publish_account_restricted": "alert.kind_publish_account",
    "publish_removed": "alert.kind_publish_removed",
    "join_failed": "alert.kind_join_failed",
    "join_account": "alert.kind_join_account",
    "guest_joined": "alert.kind_guest_joined",
    "guest_pending": "alert.kind_guest_pending",
    "test": "alert.kind_test",
}

# Kinds whose message must stay a single screen. The fields already carry the
# chat, the account, the class and the reason, and the diagnostics repeat them
# with a `chat_id`/`source` tail the owner never reads (his request, 30.11.2026:
# «сократи до следующего вида»). For `signup` the label already names the user
# and the body gives the budget, so the diagnostics only repeated the id,
# username, plan and budget (owner's rule, 07.12.2026). The diagnostics are
# still written to the journal by `notify`, so nothing is lost.
NO_DIAGNOSTICS = frozenset({"publish_forbidden", "signup"})

# Kinds about ONE chat whose head is the chat itself: the name as a link line
# («Авторы Литрес — Спроси Литрес (https://t.me/authors_of_litres)») replaces
# both the «🔗 <url>» line and the «Чат:» line, and the account line names the
# publishing account in place of the owner (owner's format, 30.11.2026).
LINKED_CHAT_KINDS = frozenset({"publish_forbidden"})

# Final kind -> body template key (shared by the cases of one class).
KIND_BODIES = {
    "truncation": "alert.body_truncation",
    "publish_failed": "alert.body_publish",
    "publish_unavailable": "alert.body_publish_unavailable",
    "llm_auth": "alert.body_llm",
    "llm_quota": "alert.body_llm",
    "llm_transient": "alert.body_llm",
    "llm_other": "alert.body_llm",
    "llm_reserve": "alert.body_llm_reserve",
    "crash": "alert.body_crash",
    "startup": "alert.body_startup",
    "backup_push_failed": "alert.body_backup_push_failed",
    "signup": "alert.body_signup",
    "payment": "alert.body_payment",
    "payment_issue": "alert.body_payment_issue",
    "publish_forbidden": "alert.body_publish_forbidden",
    "publish_account_restricted": "alert.body_publish_account",
    "publish_removed": "alert.body_publish_removed",
    "join_failed": "alert.body_join_failed",
    "join_account": "alert.body_join_account",
    "guest_joined": "alert.body_guest_joined",
    "guest_pending": "alert.body_guest_pending",
    "test": "alert.body_test",
}

# Final kind -> the group the config switch `BOT_ALERT_KINDS` speaks about.
KIND_GROUPS = {
    "truncation": "truncation",
    "publish_failed": "publish",
    "publish_unavailable": "publish",
    "llm_auth": "llm",
    "llm_quota": "llm",
    "llm_transient": "llm",
    "llm_other": "llm",
    "llm_reserve": "llm",
    "crash": "crash",
    "startup": "startup",
    "backup_push_failed": "backup",
    "signup": "signup",
    "payment": "payment",
    "payment_issue": "payment",
    "publish_forbidden": "publish",
    "publish_account_restricted": "publish",
    "publish_removed": "publish",
    # The shared guest reader could not be brought into a chat. Not a chat's
    # reaction to us but the account's own ability to work: a class of its own,
    # so it can be switched off without losing the publication signals.
    "join_failed": "join",
    # Telegram restricted the account itself (spam reports): no join of it may
    # go ahead until the restriction is lifted.
    "join_account": "join",
    # A guest connected a chat, or is waiting for the chat's admins to approve
    # his request: the onboarding funnel the owner watches as it happens. Its
    # own group, so the funnel news can be switched off without losing the join
    # failures.
    "guest_joined": "guests",
    "guest_pending": "guests",
}

# Placeholders of every body template, so a missing field renders as '?'
# instead of crashing the alert (the body must never be the reason a signal is
# lost). Keep in sync with the i18n templates.
BODY_DEFAULTS = {
    "alert.body_truncation": {"kept": "?", "requested": "?", "period": "?",
                              "origin": "?", "left": "?"},
    "alert.body_publish": {"chat": "?", "reason": "?"},
    "alert.body_publish_unavailable": {"chat": "?", "reader": "?"},
    "alert.body_publish_forbidden": {"chat": "?", "reader": "?", "class": "?",
                                     "reason": "?"},
    "alert.body_publish_account": {"reader": "?", "class": "?", "until": "?"},
    "alert.body_publish_removed": {"chat": "?", "streak": "?"},
    "alert.body_join_failed": {"chat": "?", "reader": "?", "reason": "?",
                               "by": "?"},
    "alert.body_join_account": {"reader": "?", "until": "?"},
    "alert.body_guest_joined": {"who": "?", "chat": "?", "reader": "?"},
    "alert.body_guest_pending": {"who": "?", "chat": "?", "reader": "?"},
    "alert.body_llm": {"provider": "?", "model": "?"},
    "alert.body_llm_reserve": {"provider": "?", "model": "?",
                               "from_provider": "?"},
    "alert.body_crash": {"chat": "?", "period": "?"},
    "alert.body_startup": {"slots": "?"},
    "alert.body_backup_push_failed": {"reason": "?"},
    "alert.body_signup": {"budget": "?"},
    "alert.body_payment": {"messages": "?", "stars": "?", "budget": "?"},
    "alert.body_payment_issue": {"reason": "?", "stars": "?",
                                 "messages": "?", "charge": "?"},
    "alert.body_test": {},
}

# Reason codes carried by `fields` (payment issues, mostly) and their wording.
# A code without an entry is printed verbatim, so an unmapped one is visible
# rather than swallowed.
REASON_LABELS = {
    "payload": "alert.reason_payload",
    "blocked_refunded": "alert.reason_blocked_refunded",
    "blocked_refund_failed": "alert.reason_blocked_refund_failed",
    "refund_seen": "alert.reason_refund_seen",
    "ledger_unmatched": "alert.reason_ledger_unmatched",
    "ledger_truncated": "alert.reason_ledger_truncated",
    "ledger_error": "alert.reason_ledger_error",
}


# Kinds about a chat's reaction to our publishing. Their home is the ops
# group's «Сбои запусков» topic (`BOT_OPS_CHAT_ID`), not the alert channel: the
# owner asked for one copy of a failed publication, and that is the class he
# reads there. With no ops group configured the old route applies unchanged.
OPS_KINDS = frozenset({"publish_failed", "publish_unavailable",
                       "publish_forbidden", "publish_account_restricted",
                       "publish_removed"})
OPS_TOPIC = "failures"


class AlertService:
    """Sends the admin alerts and keeps the anti-noise state (in memory)."""

    def __init__(self, bot, cfg, db, ops_channel):
        self._bot = bot
        self._cfg = cfg
        self._db = db
        self._ops = ops_channel
        self._last_sent: dict = {}    # dedup key -> monotonic timestamp
        self._suppressed: dict = {}   # dedup key -> suppressed count

    # ── decisions ────────────────────────────────────────────────────────

    def enabled(self, kind: str) -> bool:
        """True when alerts are on and this kind's group is switched on."""
        if not self._cfg.alerts_enabled:
            return False
        return KIND_GROUPS.get(kind) in (self._cfg.alert_kinds or ())

    def _window(self) -> float:
        return max(0.0, float(self._cfg.alert_min_interval or 0))

    def _take_slot(self, dedup_key: str):
        """(allowed, suppressed): the cooldown gate; counts what it drops."""
        window = self._window()
        now = time.monotonic()
        last = self._last_sent.get(dedup_key)
        if last is not None and window > 0 and now - last < window:
            self._suppressed[dedup_key] = self._suppressed.get(dedup_key, 0) + 1
            return False, 0
        suppressed = self._suppressed.pop(dedup_key, 0)
        self._last_sent[dedup_key] = now
        return True, suppressed

    # ── rendering ────────────────────────────────────────────────────────

    async def _lang_for(self, chat_id) -> str:
        try:
            stored = await self._db.get_language(chat_id)
        except Exception:
            stored = None
        return i18n.normalize(stored) or ALERT_LANG_FALLBACK

    def _targets(self) -> list:
        """Where the alerts go: one channel, or a DM per admin.

        `BOT_ALERT_CHAT_ID` wins (a channel/group the bot is an admin of) —
        one place for the whole team; otherwise every admin gets a DM.
        """
        if self._cfg.alert_chat_id:
            return [self._cfg.alert_chat_id]
        return sorted(self._cfg.admin_ids)

    def _compose(self, kind, lang, user_label, fields, suppressed):
        """The short line (without the diagnostics)."""
        fields = fields or {}
        lines = [f"🔔 {i18n.text(lang, KIND_TITLES[kind])}"]
        # The chat's address sits right under the title: a failure notice is
        # read in order to open the chat and see what is wrong, so the way
        # there belongs to the head of the message. A bare URL on purpose —
        # Telegram links it in plain text, while HTML would put the diagnostics
        # (error texts with `<`, `&`) at risk of a parse failure.
        link = str(fields.get("link") or "").strip()
        if kind in LINKED_CHAT_KINDS:
            name = str(fields.get("chat") or "").strip()
            if name and link:
                lines.append(f"{name} ({link})")
            elif name or link:
                lines.append(name or link)
        elif link:
            lines.append(f"🔗 {link}")
        if user_label and kind not in LINKED_CHAT_KINDS:
            lines.append(i18n.text(lang, "alert.who", user=user_label))
        body_key = KIND_BODIES[kind]
        values = dict(BODY_DEFAULTS.get(body_key, {}))
        values.update(fields)
        # `origin` is a code ('ui'/'schedule'), not free text: localize it.
        if values.get("origin") in ("ui", "schedule"):
            values["origin"] = i18n.text(lang, f"alert.origin_{values['origin']}")
        # `reason` is a code when we produced it (payment issues) and free text
        # when it is an exception message: localize only what we know.
        reason_key = REASON_LABELS.get(values.get("reason"))
        if reason_key:
            values["reason"] = i18n.text(lang, reason_key)
        lines.append(i18n.text(lang, body_key, **values))
        if suppressed:
            lines.append(i18n.text(lang, "alert.suppressed", count=suppressed,
                                   minutes=int(self._window() // 60)))
        return "\n".join(lines)

    # ── delivery ─────────────────────────────────────────────────────────

    async def _send_text(self, chat_id: int, text: str) -> None:
        await self._bot.send_message(chat_id, text, parse_mode=None)

    async def _send_file(self, chat_id: int, text: str, caption: str) -> None:
        handle, path = tempfile.mkstemp(prefix="chatsum_alert_", suffix=".txt")
        os.close(handle)
        try:
            with open(path, "w", encoding="utf-8") as file:
                file.write(text)
            await self._bot.send_document(chat_id, FSInputFile(path),
                                          caption=caption[:1024],
                                          parse_mode=None)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def _render(self, kind, lang, user_label, fields, diagnostics,
                suppressed):
        """`(short, head)`: the one-line summary and that plus diagnostics."""
        short = self._compose(kind, lang, user_label, fields, suppressed)
        if not diagnostics or kind in NO_DIAGNOSTICS:
            return short, short
        head = (short + "\n\n" + i18n.text(lang, "alert.diag_header")
                + "\n" + diagnostics)
        return short, head

    async def _deliver(self, target, kind, user_label, fields,
                       diagnostics, suppressed) -> None:
        """One target: the short line plus diagnostics (a file when too long)."""
        lang = await self._lang_for(target)
        short, head = self._render(kind, lang, user_label, fields,
                                   diagnostics, suppressed)
        if len(head) <= TELEGRAM_MESSAGE_LIMIT:
            await self._send_text(target, head)
            return
        await self._send_text(target, short)
        await self._send_file(
            target, diagnostics or head,
            i18n.text(lang, "alert.file_caption",
                      title=i18n.text(lang, KIND_TITLES[kind])))

    async def _deliver_ops(self, kind, user_label, fields,
                           diagnostics, suppressed) -> bool:
        """The same message, but into the ops topic; False = not delivered."""
        admin = sorted(self._cfg.admin_ids)
        lang = await self._lang_for(admin[0] if admin else 0)
        short, head = self._render(kind, lang, user_label, fields,
                                   diagnostics, suppressed)
        if len(head) <= TELEGRAM_MESSAGE_LIMIT:
            return await self._ops.send(OPS_TOPIC, head)
        if not await self._ops.send(OPS_TOPIC, short):
            return False
        handle, path = tempfile.mkstemp(prefix="chatsum_alert_", suffix=".txt")
        os.close(handle)
        try:
            with open(path, "w", encoding="utf-8") as file:
                file.write(diagnostics or head)
            return await self._ops.send_document(
                OPS_TOPIC, path,
                i18n.text(lang, "alert.file_caption",
                          title=i18n.text(lang, KIND_TITLES[kind])))
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    async def notify(self, kind: str, *, user_id=None, user_label=None,
                     fields=None, diagnostics: str = "",
                     dedup_key=None) -> bool:
        """One alert to every admin; False when disabled, throttled or failed.

        `fields` are the body placeholders (chat, numbers, provider, error...),
        `diagnostics` is the long part (error texts, traceback) kept verbatim.
        """
        try:
            if not self.enabled(kind):
                return False
            allowed, suppressed = self._take_slot(dedup_key or kind)
            if not allowed:
                return False
            sent, failed = 0, []
            to_ops = kind in OPS_KINDS and self._ops.enabled()
            if to_ops:
                try:
                    if await self._deliver_ops(kind, user_label, fields or {},
                                               diagnostics, suppressed):
                        sent = 1
                    else:
                        failed.append(f"ops:{OPS_TOPIC}")
                except Exception as exc:
                    failed.append(f"ops:{type(exc).__name__}")
                    ev(f"alert to ops/{OPS_TOPIC} failed kind={kind}: "
                       f"{type(exc).__name__}")
            # One copy normally; the alert channel is the fallback when the ops
            # group is unreachable, because zero copies is worse than two.
            if not to_ops or not sent:
                for target in self._targets():
                    try:
                        await self._deliver(target, kind, user_label,
                                            fields or {}, diagnostics,
                                            suppressed)
                        sent += 1
                    except Exception as exc:
                        # One unreachable target must not mute the others.
                        failed.append(f"{target}:{type(exc).__name__}")
                        ev(f"alert to {target} failed kind={kind}: "
                           f"{type(exc).__name__}")
            await self._journal(kind, user_id, dedup_key, fields, diagnostics,
                                failed)
            ev(f"alert sent kind={kind} user_id={user_id} "
               f"key={dedup_key or kind} suppressed={suppressed} "
               f"targets={sent}/{sent + len(failed)}")
            return sent > 0
        except Exception as exc:  # an alert must never break the caller
            ev(f"alert failed kind={kind}: {type(exc).__name__}: {exc}")
            return False

    async def send_test(self, requested_by=None) -> bool:
        """One test message (admin panel «🔔 Проверить оповещения»).

        Ignores the class filter (`BOT_ALERT_KINDS`) and the cooldown on
        purpose: the point is to verify the destination — the channel id is
        right, the bot was added there with post rights, the dedicated token
        works. Returns False when nothing could be delivered.
        """
        try:
            sent, failed = 0, []
            for target in self._targets():
                try:
                    await self._deliver(
                        target, "test", None, {},
                        _diagnostics_block(target, requested_by), 0)
                    sent += 1
                except Exception as exc:
                    failed.append(f"{target}:{type(exc).__name__}")
                    ev(f"alert test to {target} failed: {type(exc).__name__}")
            await self._journal("test", requested_by, "test", None,
                                _diagnostics_block(None, requested_by), failed)
            ev(f"alert test sent targets={sent}/{sent + len(failed)}")
            return sent > 0
        except Exception as exc:
            ev(f"alert test failed: {type(exc).__name__}: {exc}")
            return False

    async def _journal(self, kind, user_id, dedup_key, fields, diagnostics,
                       failed=None) -> None:
        detail = kind
        if fields:
            pairs = " ".join(f"{name}={value}" for name, value in
                             sorted(fields.items()) if name != "api_key")
            if pairs:
                detail = f"{kind} {pairs}"
        if dedup_key:
            detail += f" key={dedup_key}"
        if failed:
            detail += f" failed={','.join(failed)}"
        if diagnostics:
            detail += f" | {diagnostics[:300]}"
        try:
            await self._db.log_event(user_id, "alert", detail)
        except Exception as exc:
            ev(f"journal write failed kind=alert: {exc}")


def _diagnostics_block(target, requested_by) -> str:
    """Body of a test alert: where it went and who asked for it."""
    lines = []
    if target is not None:
        lines.append(f"target: {target}")
    if requested_by is not None:
        lines.append(f"requested by: {requested_by}")
    return "\n".join(lines)


__all__ = ["AlertService", "KIND_GROUPS", "TELEGRAM_MESSAGE_LIMIT"]
