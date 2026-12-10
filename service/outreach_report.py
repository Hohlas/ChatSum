"""Report and manual-list formatting for the outreach campaign.

Extracted from `service.outreach` (step 5): pure formatting of the daily
re-join report, the manual work list and the chat links. The campaign loop
imports these names back, so callers are unchanged.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Optional

from service import probe
from service.htmlsafe import escape_html


JOINED_REPORT_PAGE = 3000
GONE_WORDS = {
    "rejected": "отбракован",
    "blocked": "снят с публикации",
    "left": "нас выставили",
    "dropped": "убран из плана",
    "detached": "отвязан от аккаунта",
    "failed": "сбой вступления",
}
VERDICT_WORDS = {
    probe.VERDICT_CONVERSATION: "разговор",
    probe.VERDICT_BOARD: "доска объявлений",
    probe.VERDICT_FOREIGN: "чужой язык",
    probe.VERDICT_UNCLEAR: "неясно",
}


def message_link(username: Optional[str], chat_id: int, message_id: int) -> str:
    """A link to one message: `t.me/<name>/<id>` or the members-only form.

    A private supergroup has only `t.me/c/<digits>/<id>`, which opens for its
    members; a basic group has no message links at all (empty).
    """
    name = str(username or "").strip().lstrip("@")
    raw = str(chat_id)
    if not message_id:
        return ""
    if name:
        return f"https://t.me/{name}/{int(message_id)}"
    if raw.startswith("-100"):
        return f"https://t.me/c/{raw[4:]}/{int(message_id)}"
    return ""


def reply_line(title: str, chat_link: str, reply_link: str, text: str) -> str:
    """One reply as the owner asked: `chat: comment`, the NAME opens the comment.

    The clickable part is the chat's name, and it opens the reply message
    itself; the visible text stays `название чата: текст комментария`
    (corrected by the owner, 23.11.2026). Without a reply link the name falls
    back to the published post.
    """
    name = escape_html(title or "чат")
    link = reply_link or chat_link
    head = f'<a href="{link}">{name}</a>' if link else name
    body = escape_html(text) if text else "<i>без текста</i>"
    return f"{head}: {body}"




def _report_note_parts(note: str) -> list:
    """The stored probe note split into the lines the daily report shows.

    The Ukrainian share is dropped: the verdict «чужой язык» is the only thing
    the number could change, and 173 rows probed before 30.11.2026 still carry
    it in the base — the report must not repeat what probe.describe stopped
    writing on that date. Matching by prefix loses no other number.
    """
    return [part.strip() for part in str(note or "").split(",")
            if part.strip() and not part.strip().startswith("украинских")]


def joined_block(row) -> str:
    """One served chat as a collapsed block: the title is the tap target."""
    title = escape_html(row["title"] or row["ref"] or "-")
    body = []
    if row["username"]:
        body.append(f"<p>@{escape_html(row['username'])}</p>")
    note = str(row["probe_note"] or "").strip()
    if note.startswith("модель:"):
        body.append(f"<p>{escape_html(note)}</p>")
    elif note:
        # The metrics live in the base as ONE comma-separated line; the owner
        # asked for one number per line.
        body.extend(f"<p>{escape_html(part)}</p>"
                    for part in _report_note_parts(note))
    word = VERDICT_WORDS.get(str(row["probe_verdict"] or ""))
    if word:
        body.append(f"<p>вердикт: {word}</p>")
    if not body:
        body.append("<p>данных проверки нет</p>")
    return ("<details><summary>" + title + "</summary>\n"
            + "\n".join(body) + "\n</details>")


def _row_value(row, key, default=None):
    """One column of a `sqlite3.Row` or of a plain dict, never a KeyError."""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _chat_name(row) -> str:
    """`@username`, else the title, else the plan reference."""
    username = str(_row_value(row, "username", "") or "").strip()
    if username:
        return "@" + username
    return str(_row_value(row, "title", "") or _row_value(row, "ref", "") or "-")


def _probe_snapshot(all_rows) -> dict:
    """What the delivered report said about every target.

    The name is kept too: a chat that left the served set may also leave the
    plan, and the next delta must still be able to name it.
    """
    return {str(row["ref"]): {
        "state": str(row["join_state"] or ""),
        "verdict": str(row["probe_verdict"] or ""),
        "note": str(row["probe_note"] or ""),
        "title": str(_row_value(row, "title", "") or ""),
        "username": str(_row_value(row, "username", "") or ""),
    } for row in all_rows}


def report_plan(all_rows, previous: dict) -> dict:
    """What the daily report has to say, given the last delivered snapshot.

    `new` also covers a chat that came back after a refusal: the previous
    report did not call it served, so it is news again. `gone` is every chat
    the previous report called served and that no longer is — that is where a
    refusal, a kick or a removed plan row surfaces without reading the base.
    """
    current = {str(row["ref"]): row for row in all_rows}
    served = [row for row in all_rows
              if str(row["join_state"] or "") == "joined"]
    new, changed = [], []
    for row in served:
        was = previous.get(str(row["ref"]))
        if not was or was.get("state") != "joined":
            new.append(row)
        elif (str(row["probe_verdict"] or "") != str(was.get("verdict") or "")
              or str(row["probe_note"] or "") != str(was.get("note") or "")):
            changed.append(row)
    gone = []
    for ref, was in previous.items():
        if was.get("state") != "joined":
            continue
        row = current.get(ref)
        if row is not None and str(row["join_state"] or "") == "joined":
            continue
        if row is None:
            row = {"ref": ref, "title": was.get("title") or "",
                   "username": was.get("username") or "",
                   "join_state": "dropped", "last_join_error": ""}
        gone.append(row)
    gone.sort(key=lambda row: str(row["ref"]))
    return {"served": served, "new": new, "changed": changed, "gone": gone}


def _gone_line(row) -> str:
    state = str(_row_value(row, "join_state", "") or "")
    word = GONE_WORDS.get(state, state or "не публикуем")
    return (f"• {escape_html(_chat_name(row))} "
            f"({escape_html(str(_row_value(row, 'ref', '') or ''))}) — "
            f"{escape_html(word)}")


def joined_report_messages(rows, previous=None, full=True) -> tuple:
    """`(rich messages, plain text)` for the daily re-check.

    `full` is the weekly overview: every served chat, one collapsed block each.
    Every other day the report is the change set — new chats, chats whose
    verdict or numbers moved, and the chats that left — plus the running total.
    That keeps the message size flat however many chats the campaign serves
    (owner's choice, 30.11.2026); the whole served set is still in the CSV
    report and comes back in full once a week.
    """
    plan = report_plan(rows, previous or {})
    served_count = len(plan["served"])
    if full:
        header = ("🧹 <b>Перепроверка вступивших чатов.</b>\n"
                  f"Публикуем в {served_count}. Цифры и вердикт — "
                  "на момент проверки чата.")
        shown = plan["served"]
        extra = []
    else:
        header = ("🧹 <b>Перепроверка вступивших чатов. Изменения.</b>\n"
                  f"Публикуем в {served_count}. Новых: {len(plan['new'])}, "
                  f"изменилось: {len(plan['changed'])}, "
                  f"вышли: {len(plan['gone'])}.")
        shown = plan["new"] + plan["changed"]
        extra = [_gone_line(row) for row in plan["gone"]]
    pieces = [joined_block(row) for row in shown] + extra
    if not pieces:
        pieces = ["Изменений нет."]
    chunks, current, size = [], [], 0
    for piece in pieces:
        if current and size + len(piece) > JOINED_REPORT_PAGE:
            chunks.append(current)
            current, size = [], 0
        current.append(piece)
        size += len(piece)
    if current:
        chunks.append(current)
    rich = []
    for index, chunk in enumerate(chunks):
        head = (header if index == 0 else
                "🧹 <b>Перепроверка вступивших чатов (продолжение).</b>")
        rich.append(head + "\n" + "\n".join(chunk))
    plain = [header]
    for row in shown:
        name = _chat_name(row)
        line = "• " + escape_html(name)
        if _row_value(row, "title", ""):
            line += f" — {escape_html(str(row['title']))}"
        if _row_value(row, "probe_note", ""):
            cleaned = ", ".join(_report_note_parts(row["probe_note"]))
            if cleaned:
                line += ": " + escape_html(cleaned[:200])
        plain.append(line)
    plain.extend(extra)
    return rich, "\n".join(plain)


