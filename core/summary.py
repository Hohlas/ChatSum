"""Summary post-processing (from `main.py`, step 5).

Validation and cleanup of the model's answer, splitting into parts, coverage and
topic ranking/deduplication. Pure text logic; re-exported by `main`.
"""

from __future__ import annotations

import json
import math
import re


def _first_choice_text(response):
    """Безопасно достаёт текст первого choice: choices=None/[] или
    message/content=None (так отвечают некоторые провайдеры вместо
    текста) → None. Исключений не бросает."""
    try:
        choices = getattr(response, 'choices', None)
        if not choices:
            return None
        return getattr(choices[0].message, 'content', None)
    except Exception:
        return None


def _empty_response_error(model, response=None, suffix=''):
    """Текст ошибки пустого ответа; при finish_reason=length — подсказка.

    length + пустой content означает, что модель потратила весь потолок
    ответа на рассуждения: reasoning_effort съедает max_completion_tokens,
    и на текст ничего не остаётся. Без подсказки владелец видит только
    «нет текста» и не знает причины. Чистая; response может быть None.
    """
    finish = None
    try:
        if response is not None and response.choices:
            finish = getattr(response.choices[0], 'finish_reason', None)
    except Exception:
        finish = None
    hint = ''
    if finish == 'length':
        hint = (' — модель потратила весь потолок ответа на рассуждения; '
                'уменьшите reasoning (low/medium) или период анализа')
    return f"❌ Пустой ответ модели {model} (нет текста{hint}){suffix}"


def is_valid_summary(text):
    """
    Проверяет, что ответ содержит саммари, а не сырой JSON.
    
    Args:
        text: Текст ответа от API
    
    Returns:
        True если ответ валидный (содержит текстовое саммари), False если это JSON
    """
    if not text:
        return False
    
    text_stripped = text.strip()
    
    # Пытаемся распарсить как JSON
    if text_stripped.startswith('{'):
        try:
            json.loads(text_stripped)
            return False  # Это валидный JSON - значит саммари нет
        except json.JSONDecodeError:
            pass  # Не валидный JSON, значит это текст
    
    # Проверка на markdown code block с JSON
    if text_stripped.startswith('```json') or text_stripped.startswith('```'):
        lines = text_stripped.split('\n')
        if len(lines) > 1:
            content = '\n'.join(lines[1:]).strip()
            if content.startswith('{'):
                try:
                    json.loads(content)
                    return False
                except json.JSONDecodeError:
                    pass
    
    return True


def clean_summary_response(text):
    """
    Очищает ответ от markdown code blocks и конвертирует JSON в читаемый текст.
    Используется как финальная защита, когда AI всё равно возвращает JSON.
    
    Args:
        text: Текст ответа от API (возможно с markdown code blocks и JSON)
    
    Returns:
        Очищенный текстовый саммари
    """
    if not text:
        return text
    
    text_stripped = text.strip()
    
    # Извлекаем содержимое из markdown code block
    if text_stripped.startswith('```'):
        lines = text_stripped.split('\n')
        # Убираем первую строку (```json или ```)
        if len(lines) > 1:
            content_lines = []
            for i, line in enumerate(lines[1:], 1):
                # Нашли закрывающий ```
                if line.strip() == '```':
                    content_lines = lines[1:i]
                    break
            if content_lines:
                text_stripped = '\n'.join(content_lines).strip()
    
    # Пробуем распарсить как JSON и сконвертировать в текст
    if text_stripped.startswith('{'):
        try:
            data = json.loads(text_stripped)
            # Конвертируем JSON структуру в читаемый текст
            parts = []
            
            # Если есть topic и summary на верхнем уровне
            if isinstance(data, dict):
                if 'topic' in data and 'summary' in data:
                    parts.append(f"💡 {data['topic']}")
                    parts.append("")
                    parts.append(data['summary'])
                    if 'messages' in data and isinstance(data['messages'], list):
                        parts.append("")
                        parts.append("**Сообщения:**")
                        for msg in data['messages']:
                            if isinstance(msg, dict):
                                author = msg.get('author', 'Unknown')
                                text = msg.get('text', '')
                                parts.append(f"- **{author}**: {text[:200]}{'...' if len(text) > 200 else ''}")
                else:
                    # Другая структура JSON - просто форматируем ключ-значение
                    for key, value in data.items():
                        if isinstance(value, str):
                            parts.append(f"**{key}**: {value}")
                        elif isinstance(value, list) and len(value) > 0:
                            parts.append(f"**{key}**:")
                            for item in value[:5]:  # Ограничиваем 5 элементами
                                if isinstance(item, dict):
                                    item_text = ', '.join(f"{k}: {v}" for k, v in list(item.items())[:2])
                                    parts.append(f"  - {item_text}")
                        else:
                            parts.append(f"**{key}**: {str(value)[:100]}")
            
            return '\n'.join(parts) if parts else text_stripped
        except json.JSONDecodeError:
            pass  # Не валидный JSON, возвращаем как есть
    
    return text_stripped


def split_summary_into_parts(summary_text):
    """
    Разбирает объединённый саммари на отдельные части для публикации в Telegraph.
    
    Args:
        summary_text: Полный текст саммари (может содержать несколько частей)
    
    Returns:
        Список кортежей: (part_title, part_content, start_idx, end_idx)
        Если саммари не содержит частей, возвращает [(None, summary_text, None, None)]
    """
    # Проверяем, содержит ли саммари несколько частей
    # Формат: "ЧАСТЬ N (сообщения X-Y):"
    if "═══════════════════════════════════════" not in summary_text or "ЧАСТЬ " not in summary_text:
        # Обычный саммари без чанков
        return [(None, summary_text, None, None)]
    
    parts = []
    
    # Ищем все части с помощью регулярного выражения
    # Паттерн: разделитель + ЧАСТЬ N (сообщения X-Y): + разделитель + контент
    pattern = r'═+\nЧАСТЬ (\d+) \(сообщения (\d+)-(\d+)\):.*?\n═+\n(.*?)(?=\n═+\nЧАСТЬ |\Z)'
    
    matches = re.findall(pattern, summary_text, re.DOTALL)
    
    if not matches:
        # Не удалось распарсить - возвращаем как есть
        return [(None, summary_text, None, None)]
    
    for match in matches:
        part_num = int(match[0])
        start_idx = int(match[1])
        end_idx = int(match[2])
        content = match[3].strip()
        
        part_title = f"Часть {part_num}"
        parts.append((part_title, content, start_idx, end_idx))
    
    return parts


def covered_messages(chunk_detail):
    """Сколько разных сообщений попало в отчёт — по итогам частей.

    `chunk_detail` — тройки (start_idx, end_idx, is_error) в порядке частей;
    границы включительные. Части нарезаны с перехлестом (CHUNK_OVERLAP_CHARS),
    поэтому диапазоны соседей пересекаются: считаем объединение диапазонов
    удачных частей, а не сумму их длин — иначе перехлест посчитан дважды.
    Живой случай 2026-11-16 (RU_CHP Обсуждение, 12 часов): 908 сообщений в
    запросе, части 1-465 (удача) и 443-908 (отказ провайдера) — в отчёт вошли
    465, а списывалось 908.

    Зачем это ядру: квоту бот-сервиса платит читатель отчёта, и платить за
    часть, которой в отчёте нет, нечестно. Ядро только сообщает факт
    (`usage_sink['covered_messages']`), решение о списании — за вызывателем
    (service/runner.py, `charged_messages`).

    Чистая логика: ничего не читает, не бросает исключений. Пустой список даёт
    0, а отсутствие ключа в sink отличает «не сообщено» от «не покрыто».
    """
    kept = sorted((int(start), int(end)) for start, end, is_err in chunk_detail
                  if not is_err)
    total = 0
    open_start = open_end = None
    for start, end in kept:
        if open_end is None or start > open_end + 1:
            if open_end is not None:
                total += open_end - open_start + 1
            open_start, open_end = start, end
        else:
            open_end = max(open_end, end)
    if open_end is not None:
        total += open_end - open_start + 1
    return total


def dedupe_topics_across_chunks(chunk_summaries):
    """Removes duplicate topics that appear because adjacent chunks overlap.

    One control per adjacent pair of chunks (chunks - 1 checks in total),
    at most one duplicate removed per pair. A topic is a duplicate if its
    non-empty set of citation ids is a subset of the previous chunk's
    accepted ids; the later copy is dropped, the earlier one is kept.

    Args:
        chunk_summaries: list of (start_idx, end_idx, text, is_error)

    Returns:
        New list with duplicated topic blocks removed from later chunks.
    """
    if len(chunk_summaries) < 2:
        return chunk_summaries

    def _citation_ids(block):
        return {int(x) for x in re.findall(r'https://t\.me/c/\d+/(\d+)', block)}

    result = []
    prev_ids = set()
    for pos, (start_idx, end_idx, text, is_error) in enumerate(chunk_summaries):
        if is_error:
            result.append((start_idx, end_idx, text, is_error))
            prev_ids = set()
            continue

        # text теоретически может быть None (пустой ответ модели лечится
        # выше ошибкой чанка, но защита дешёвая — анализ ронять нельзя).
        kept = []
        removed = False
        for block in (text or '').split('\n---\n'):
            ids = _citation_ids(block)
            if pos > 0 and not removed and ids and ids <= prev_ids:
                removed = True
                continue
            kept.append(block)

        result.append((start_idx, end_idx, '\n---\n'.join(kept), is_error))
        prev_ids = set()
        for block in kept:
            prev_ids |= _citation_ids(block)

    return result


def build_message_lookup(chunks):
    """Flattens chunk messages into {id: {'sender', 'text', 'reply_to'}}.

    Chunks overlap, so one id may appear twice with identical content —
    last write wins. Pure, no network.
    """
    lookup = {}
    for chunk_messages, _, _ in chunks:
        for msg in chunk_messages:
            mid = msg.get('message_id')
            if mid is None:
                continue
            lookup[mid] = {
                'sender': msg.get('sender', ''),
                'text': msg.get('text', '') or '',
                'reply_to': msg.get('reply_to'),
            }
    return lookup


def topic_importance_score(citation_ids, messages_by_id):
    """Deterministic importance of one summary topic block.

    Seeds are the message ids cited in the block. The topic set is the
    seeds plus their direct parents (via reply_to) plus direct replies
    to the seeds — one hop on the reply graph, no transitive expansion.

    score = (1 + ln(1 + U_replies)) * (1 + V) * (1 + ln(1 + U_part))
    where U_replies is unique repliers, U_part unique authors,
    V = sum over authors of ln(1 + words by that author).
    Per-author log compression replaces a tunable per-author cap: one
    verbose author collapses into a single logarithm instead of
    inflating the whole topic volume. No noise filtering here —
    filtering already happened upstream.
    """
    seeds = {i for i in citation_ids if i in messages_by_id}
    if not seeds:
        return 0.0
    topic_ids = set(seeds)
    for sid in seeds:
        parent = messages_by_id[sid].get('reply_to')
        if parent in messages_by_id:
            topic_ids.add(parent)
    for mid, msg in messages_by_id.items():
        if msg.get('reply_to') in seeds:
            topic_ids.add(mid)
    repliers = {messages_by_id[mid].get('sender', '')
                for mid in topic_ids - seeds
                if messages_by_id[mid].get('reply_to') in seeds}
    words_by_author = {}
    for mid in topic_ids:
        msg = messages_by_id[mid]
        words = len(str(msg.get('text', '')).split())
        author = msg.get('sender', '')
        words_by_author[author] = words_by_author.get(author, 0) + words
    volume = sum(math.log1p(w) for w in words_by_author.values())
    return ((1.0 + math.log1p(len(repliers)))
            * (1.0 + volume)
            * (1.0 + math.log1p(len(words_by_author))))


def rank_topic_blocks(blocks, messages_by_id):
    """Stable descending sort of topic blocks by importance.

    Blocks without resolvable citations score 0 and sink to the end
    keeping their relative order. Pure.
    """
    scored = [(topic_importance_score(
        {int(x) for x in re.findall(r'https://t\.me/c/\d+/(\d+)', block)},
        messages_by_id), pos, block)
        for pos, block in enumerate(blocks)]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [block for _, _, block in scored]


def sort_topics_in_summary_text(summary_text, messages_by_id):
    """Reorders topic blocks inside one summary text by importance.

    Split/join separator is '\\n---\\n' (same as the Telegraph export
    below). Texts with fewer than 2 non-empty blocks or without any
    citation are returned unchanged. Pure.
    """
    if not summary_text or not isinstance(summary_text, str):
        return summary_text
    fragments = [b for b in summary_text.split('\n---\n') if b.strip()]
    if len(fragments) < 2:
        return summary_text
    if not re.search(r'https://t\.me/c/\d+/\d+', summary_text):
        return summary_text
    return '\n---\n'.join(rank_topic_blocks(fragments, messages_by_id))
