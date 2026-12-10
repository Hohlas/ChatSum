"""Publication snapshot/payload helpers (extracted from `service.runner`).

A snapshot of a finished digest is stored in `summaries.pub_payload` and read
back to publish it, to offer it inline and to measure its size. Pure helpers:
no Telegram, no DB. Re-imported by `service.runner`, so callers are unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace
from typing import Optional


def publication_payload(chat_name: str, lang: str, publisher,
                        forum_topic_id: int = None) -> dict:
    """Что «Опубликовать» постит в исходный чат: снимок доставки этого прогона.

    Публикация может случиться позже прогона (кнопка под готовым саммари), когда
    publisher уже недоступен, — поэтому содержимое переносится в словарь и
    хранится в `summaries.pub_payload`. Формат — тот же, что читает
    `_publish_to_source` через duck-typing: одиночная копия для чата
    (`rich_source`), доставленные части rich-сообщений, ссылки telegra.ph, файлы
    отчёта и запасной .md. К файлам добавляются копии для
    истории: у rich-саммари только они и остаются (rich-сообщения в чате, файла
    доставки нет), и без них публикация с неплатного аккаунта не состоялась бы.
    """
    links, files = _delivered_artifacts(publisher)
    for path in getattr(publisher, "history_files", None) or []:
        if path not in files and os.path.exists(path):
            files.append(path)
    return {
        # Identity of THIS run's snapshot. The «Опубликовать» button may be
        # pressed any number of times, but all of those presses read this one
        # stored snapshot — so the duplicate guard (`PUBLISH_RECENT`) can tell a
        # repeated press from a new run whose text happens to be identical.
        "run_id": os.urandom(8).hex(),
        "chat_name": chat_name,
        "lang": lang or "ru",
        # The forum topic the summary was read from: the «Опубликовать»
        # button may be pressed later, and the copy must go back into the
        # SAME topic rather than into «General» (docs/chat_select.md).
        "forum_topic_id": int(forum_topic_id) if forum_topic_id else None,
        "rich_parts": list(getattr(publisher, "rich_parts", None) or []),
        # The single message the source chat gets (first part, signature moved,
        # no numbering). Stored with the snapshot so a later «Опубликовать»
        # press posts exactly the same one message; an old snapshot has no such
        # key and falls back to its parts.
        "rich_source": getattr(publisher, "rich_source", None),
        "links": links,
        "files": files,
        "source_file": getattr(publisher, "source_file", None),
        # Telegram's ids of the documents delivered (html/md formats): a file
        # has no text, so «📤 Отправить саммари в чат» can only offer the stored file —
        # see `ui._inline_result` and `BotApiPublisher.document_file_ids`.
        "document_file_ids": list(
            getattr(publisher, "document_file_ids", None) or []),
    }


def payload_from_row(row) -> Optional[dict]:
    """`summaries.pub_payload` -> словарь публикации (None, если публиковать нечего).

    Строка без payload (саммари до этой кнопки) и битый JSON одинаково значат
    «опубликовать нечего» — кнопка на такое отвечает коротким объяснением.
    """
    if row is None:
        return None
    try:
        payload = json.loads(row["pub_payload"] or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if not (payload.get("rich_parts") or payload.get("links")
            or payload.get("files") or payload.get("source_file")):
        return None
    return payload


def _payload_publisher(payload: dict):
    """Минимальный publisher-стенд из сохранённого словаря (см. `_publish_*`)."""
    return SimpleNamespace(
        artifacts=[("link", link) for link in payload.get("links") or []]
                  + [("file", path) for path in payload.get("files") or []],
        rich_parts=list(payload.get("rich_parts") or []),
        rich_source=payload.get("rich_source"),
        source_file=payload.get("source_file"),
    )


# Statuses of `publish_to_source` — the caller words the notice.
# Publication from the service account is the OWNER's path (scheduled runs of
# his own chats). A guest's digest goes into a chat from HIS account («📤
# Отправить саммари в чат» / a manual forward and a check), so this path refuses


def _payload_text_bytes(payload: dict) -> int:
    """Bytes of the RICH text that would go into the chat; 0 when not rich.

    Only the rich format is measured, and on purpose: there the summary IS the
    message, so a post made of the shared tail is possible. A telegraph page or
    a file delivery is a short caption with a link — its text is short by design
    and saying so says nothing about the digest behind it, so it is not gated.

    The message measured is the one the chat really gets: the single source copy
    when the snapshot carries it, the delivered parts otherwise (old snapshots).
    Tags are included: Telegram counts bytes of the submitted HTML, and so does
    this.
    """
    source = payload.get("rich_source")
    if source:
        return len(str(source).encode("utf-8"))
    parts = payload.get("rich_parts") or []
    if not parts:
        return 0
    return sum(len(str(part).encode("utf-8")) for part in parts)


def _payload_fingerprint(payload: dict) -> str:
    """Identity of a publication, for the duplicate guard (`PUBLISH_RECENT`).

    A snapshot carries `run_id` (see `publication_payload`), so pressing the
    same button again — which reads the same stored snapshot — is recognised as
    a repeat, while a new run always has a new id and stays publishable even if
    its text came out identical. Snapshots stored before this field existed
    have no id; for them the content itself is the identity.
    """
    run_id = payload.get("run_id")
    if run_id:
        return f"run:{run_id}"
    try:
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""
    return "body:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _delivered_artifacts(publisher) -> tuple:
    """(links, files) — то, что прогон реально отдал владельцу в личку.

    Ссылки telegra.ph и файлы-отчёты. Копии для истории сюда не входят: это не
    доставка, а «История саммари». Файлы, не дожившие до чтения, отбрасываются.
    """
    links, files = [], []
    for kind, value in getattr(publisher, "artifacts", []) or []:
        if kind == "link" and value not in links:
            links.append(value)
        elif kind == "file" and value not in files:
            files.append(value)
    files = [path for path in files if os.path.exists(path)]
    return links, files
