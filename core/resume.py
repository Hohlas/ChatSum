"""Partial-summary resume cache (from `main.py`, step 5).

Fingerprints of chunks, the in-memory cache of successful parts of a failed
attempt and the reuse of previously collected messages. Re-exported by `main`.
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timedelta, timezone

from core.config import RESUME_CACHE_MAX_ENTRIES, RESUME_CACHE_TTL_SEC


def _chunk_fingerprint(chunk_messages):
    """Отпечаток чанка для кэша досчёта: кортеж message_id по порядку.

    Без отпечатка (нет id) — None: такой чанк не кэшируем и не переиспользуем.
    Чистая логика.
    """
    try:
        fp = tuple(m.get('message_id') for m in chunk_messages)
    except AttributeError:
        return None
    if not fp or any(mid is None for mid in fp):
        return None
    return fp


def _resume_cache_prune(core, now=None):
    """Выкинуть протухшие записи и ужать до потолка (по старшинству ts)."""
    now = now if now is not None else time.monotonic()
    stale = [k for k, e in core.resume_cache.items()
             if not isinstance(e, dict) or now - e.get('ts', 0) > RESUME_CACHE_TTL_SEC]
    for k in stale:
        core.resume_cache.pop(k, None)
    while len(core.resume_cache) > RESUME_CACHE_MAX_ENTRIES:
        oldest = min(core.resume_cache, key=lambda k: core.resume_cache[k].get('ts', 0))
        core.resume_cache.pop(oldest, None)


def resume_cache_lookup(core, resume_key, chunks):
    """Найти переиспользуемые чанки: {позиция: (text, usage)} по отпечатку.

    Позиция — порядковый номер чанка в текущем списке. Нет ключа/записи —
    пусто. Чистая логика (чтение; TTL чистится на записи).
    """
    if not resume_key or not chunks:
        return {}
    entry = core.resume_cache.get(resume_key)
    if not isinstance(entry, dict):
        return {}
    items = entry.get('items')
    if not isinstance(items, dict):
        return {}
    found = {}
    for pos, (chunk_messages, _s, _e) in enumerate(chunks):
        fp = _chunk_fingerprint(chunk_messages)
        if fp is None:
            continue
        hit = items.get(fp)
        if (isinstance(hit, dict) and isinstance(hit.get('text'), str)
                and hit['text'].strip()):
            found[pos] = (hit['text'], hit.get('usage') or {})
    return found


def resume_cache_store(core, resume_key, chunks, texts_by_pos, usages_by_pos):
    """Положить удачные чанки попытки в кэш (позиция -> текст/токены)."""
    if not resume_key:
        return
    now = time.monotonic()
    _resume_cache_prune(core, now)
    entry = core.resume_cache.get(resume_key)
    if not isinstance(entry, dict) or not isinstance(entry.get('items'), dict):
        entry = {'ts': now, 'items': {}}
        core.resume_cache[resume_key] = entry
    entry['ts'] = now
    for pos, text in (texts_by_pos or {}).items():
        if pos < 0 or pos >= len(chunks):
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        fp = _chunk_fingerprint(chunks[pos][0])
        if fp is None:
            continue
        usage = (usages_by_pos or {}).get(pos) or {}
        entry['items'][fp] = {
            'text': text,
            'usage': {k: usage.get(k, 0) for k in
                      ('prompt_tokens', 'completion_tokens', 'thinking_tokens', 'total_tokens')},
        }
    _resume_cache_prune(core, now)


def resume_cache_drop(core, resume_key):
    """Убрать запись досчёта (успех/тотальный провал — хранить нечего)."""
    if resume_key:
        core.resume_cache.pop(resume_key, None)


def resume_cache_store_messages(core, resume_key, messages_data, chat_id_str,
                                period_start_date):
    """Запомнить собранные сообщения команды для повторов (тот же JSON).

    Повторная попытка не грузит сообщения из Telegram заново, а берёт их
    отсюда. Без сообщений (пусто) — не храним. Чистая механика записи.
    """
    if not resume_key or not messages_data:
        return
    now = time.monotonic()
    _resume_cache_prune(core, now)
    entry = core.resume_cache.get(resume_key)
    if not isinstance(entry, dict):
        entry = {'ts': now, 'items': {}}
        core.resume_cache[resume_key] = entry
    entry['ts'] = now
    entry['messages'] = {
        'messages_data': messages_data,
        'chat_id_str': chat_id_str,
        'period_start_date': period_start_date,
    }
    _resume_cache_prune(core, now)


def resume_cache_take_messages(core, resume_key):
    """Забрать собранные сообщения прошлой попытки той же команды.

    Возвращает (messages_data, chat_id_str, period_start_date) или None
    (нет записи / битая). Запись не удаляет: повторов может быть несколько,
    чистка — на терминальных исходах. Чтение, без сети.
    """
    if not resume_key:
        return None
    entry = core.resume_cache.get(resume_key)
    if not isinstance(entry, dict):
        return None
    stored = entry.get('messages')
    if not isinstance(stored, dict):
        return None
    messages_data = stored.get('messages_data')
    if not messages_data or not isinstance(messages_data, list):
        return None
    return (messages_data, stored.get('chat_id_str'),
            stored.get('period_start_date'))


def _reuse_apply_request(messages_data, *, hours=None, days=None, limit=None):
    """Cut a REUSED read to the CURRENT request (see `run_analysis.trim_reused`).

    The read was collected for an earlier request; the caller only reuses it
    when the new request is a subset of it (`runner._reusable_read`). A count
    wants the newest N — a tail slice, since the order is oldest→newest. A
    period wants the messages inside its window — filtered by date (the stored
    dates are naive UTC, as `collect_messages` writes them). Anything else is
    left untouched: the caller never asks for it.
    """
    if not messages_data:
        return messages_data
    if limit:
        return messages_data[-int(limit):]
    hours = int(hours or 0)
    days = int(days or 0)
    if not hours and not days:
        return messages_data
    boundary = datetime.now(timezone.utc) - timedelta(days=days, hours=hours)
    kept = []
    for message in messages_data:
        raw = message.get('date') if isinstance(message, dict) else None
        try:
            stamp = datetime.strptime(raw or '', '%Y-%m-%d %H:%M:%S')
        except (TypeError, ValueError):
            kept.append(message)          # unparseable: keep rather than drop
            continue
        if stamp.replace(tzinfo=timezone.utc) >= boundary:
            kept.append(message)
    return kept
