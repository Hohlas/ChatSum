"""In-memory resume cache for partially completed analyses (step 4d).

Each helper takes the application object (`self`, a ChatSumBot) as its first
argument; app.py binds them onto ChatSumBot. Nothing here imports main.py.
"""
import time

from chatsum.chunking import _chunk_fingerprint
from chatsum.constants import RESUME_CACHE_MAX_ENTRIES, RESUME_CACHE_TTL_SEC


def _resume_cache_prune(self, now=None):
    """Выкинуть протухшие записи и ужать до потолка (по старшинству ts)."""
    now = now if now is not None else time.monotonic()
    stale = [k for k, e in self._resume_cache.items()
             if not isinstance(e, dict) or now - e.get('ts', 0) > RESUME_CACHE_TTL_SEC]
    for k in stale:
        self._resume_cache.pop(k, None)
    while len(self._resume_cache) > RESUME_CACHE_MAX_ENTRIES:
        oldest = min(self._resume_cache, key=lambda k: self._resume_cache[k].get('ts', 0))
        self._resume_cache.pop(oldest, None)


def resume_cache_lookup(self, resume_key, chunks):
    """Найти переиспользуемые чанки: {позиция: (text, usage)} по отпечатку.

    Позиция — порядковый номер чанка в текущем списке. Нет ключа/записи —
    пусто. Чистая логика (чтение; TTL чистится на записи).
    """
    if not resume_key or not chunks:
        return {}
    entry = self._resume_cache.get(resume_key)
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


def resume_cache_store(self, resume_key, chunks, texts_by_pos, usages_by_pos):
    """Положить удачные чанки попытки в кэш (позиция -> текст/токены)."""
    if not resume_key:
        return
    now = time.monotonic()
    self._resume_cache_prune(now)
    entry = self._resume_cache.get(resume_key)
    if not isinstance(entry, dict) or not isinstance(entry.get('items'), dict):
        entry = {'ts': now, 'items': {}}
        self._resume_cache[resume_key] = entry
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
    self._resume_cache_prune(now)


def resume_cache_drop(self, resume_key):
    """Убрать запись досчёта (успех/тотальный провал — хранить нечего)."""
    if resume_key:
        self._resume_cache.pop(resume_key, None)


def resume_cache_store_messages(self, resume_key, messages_data, chat_id_str,
                                period_start_date):
    """Запомнить собранные сообщения команды для повторов (тот же JSON).

    Повторная попытка не грузит сообщения из Telegram заново, а берёт их
    отсюда. Без сообщений (пусто) — не храним. Чистая механика записи.
    """
    if not resume_key or not messages_data:
        return
    now = time.monotonic()
    self._resume_cache_prune(now)
    entry = self._resume_cache.get(resume_key)
    if not isinstance(entry, dict):
        entry = {'ts': now, 'items': {}}
        self._resume_cache[resume_key] = entry
    entry['ts'] = now
    entry['messages'] = {
        'messages_data': messages_data,
        'chat_id_str': chat_id_str,
        'period_start_date': period_start_date,
    }
    self._resume_cache_prune(now)


def resume_cache_take_messages(self, resume_key):
    """Забрать собранные сообщения прошлой попытки той же команды.

    Возвращает (messages_data, chat_id_str, period_start_date) или None
    (нет записи / битая). Запись не удаляет: повторов может быть несколько,
    чистка — на терминальных исходах. Чтение, без сети.
    """
    if not resume_key:
        return None
    entry = self._resume_cache.get(resume_key)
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

