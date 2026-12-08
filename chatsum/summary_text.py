"""Pure summary post-processing: response cleanup, topics, timestamps.

No network and no mutable process state; callers pass data explicitly.
"""
import json
import math
import re
from datetime import datetime, timezone

from .constants import MSK
from .textutil import format_period_text, plural_messages, safe_str


def build_optimized_json_structure(messages_data, chat_id_str, chat_name=None, total_messages=None, filtered_messages=None):
    """
    Формирует оптимизированную JSON структуру для экспорта/анализа
    
    Единая функция для /sum и /copy - устраняет дублирование кода.
    
    Args:
        messages_data: Плоский список сообщений (после фильтрации)
        chat_id_str: ID чата для ссылок
        chat_name: Название чата (опционально, для экспорта)
        total_messages: Общее количество сообщений (опционально, для экспорта)
        filtered_messages: Количество отфильтрованных сообщений (опционально, для экспорта)

    Returns:
        Словарь с оптимизированной структурой: {'metadata': {...}, 'messages': [...]}
    """
    # Преобразуем плоский список сообщений с переименованием полей
    # sender → s, text → t, message_id → id, reply_to → r
    # Поле date исключаем из финального JSON
    flat_messages = []
    for msg in messages_data:
        flat_msg = {
            'id': msg['message_id'],
            's': msg['sender'],
            't': msg['text']
        }
        # Добавляем reply_to только если оно есть
        if msg.get('reply_to'):
            flat_msg['r'] = msg['reply_to']
        flat_messages.append(flat_msg)
    
    # Формируем metadata
    metadata = {
        'chat_id': safe_str(chat_id_str)
    }
    
    # Дополнительные поля для экспорта (/copy)
    if chat_name is not None:
        metadata['chat_name'] = chat_name
        metadata['export_date'] = datetime.now(MSK).strftime('%Y-%m-%d %H:%M:%S')
    if total_messages is not None:
        metadata['total_messages'] = total_messages
    if filtered_messages is not None:
        metadata['filtered_messages'] = filtered_messages
    
    return {
        'metadata': metadata,
        'messages': flat_messages
    }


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


def enrich_summary_with_timestamps(summary_text, messages_data, period_start_date=None):
    msg_date_map = {}
    for msg in messages_data:
        mid = msg.get('message_id')
        if mid is not None:
            d = msg.get('date', '')
            # Родительские сообщения, догруженные для контекста, старше окна
            # анализа — их даты не должны задавать метку темы и общий диапазон.
            if period_start_date and d and d < period_start_date:
                continue
            msg_date_map[mid] = d

    if not msg_date_map:
        return summary_text

    parts = summary_text.split('\n💡')
    if len(parts) <= 1:
        return summary_text

    enriched = [parts[0]]

    for block in parts[1:]:
        block = '💡' + block

        # Первая ссылка темы может вести на старое родительское сообщение
        # (контекст вне окна) — берём первую ссылку с датой внутри окна.
        link_ids = re.findall(r'https://t\.me/c/\d+/(\d+)', block)
        message_id = None
        date_str = ''
        for lid in link_ids:
            cand = msg_date_map.get(int(lid), '')
            if cand:
                message_id = int(lid)
                date_str = cand
                break
        if message_id is None:
            enriched.append(block)
            continue

        try:
            dt = datetime.strptime(date_str, '%Y-%m-%d %H:%M:%S')
            dt = dt.replace(tzinfo=timezone.utc).astimezone(MSK)
            formatted_date = dt.strftime('%d.%m %H:%M')
        except ValueError:
            enriched.append(block)
            continue

        timestamp_line = f'\n- *{formatted_date}* -\n'

        link_match = re.search(r'https://t\.me/c/\d+/(\d+)', block)
        if not link_match:
            enriched.append(block)
            continue
        link_pos = link_match.start()
        newline_before_link = block.rfind('\n', 0, link_pos)
        if newline_before_link == -1:
            enriched.append(block)
            continue

        enriched_block = block[:newline_before_link] + timestamp_line + block[newline_before_link:]
        enriched.append(enriched_block)

    return '\n💡'.join([enriched[0]] + [b[1:] for b in enriched[1:]])


def extract_summary_time_range(summary_text):
    matches = re.findall(r'^- \*(\d{2}\.\d{2} \d{2}:\d{2})\* -$', summary_text, re.MULTILINE)
    if len(matches) >= 1:
        return matches[0], matches[-1]
    return None, None


def calculate_period_info(messages_data, optimized_messages, period_start_date, label="анализа"):
    """
    Вычисляет информацию о периоде сообщений
    
    Args:
        messages_data: Список всех сообщений (для получения конечной даты)
        optimized_messages: Список отфильтрованных сообщений (для подсчета)
        period_start_date: Дата начала периода в формате 'YYYY-MM-DD HH:MM:SS'
        label: Метка для заголовка ("анализа" или "экспорта")
    
    Returns:
        Tuple (period_info_text, period_start_time, period_end_time, period_start_dt, period_end_dt)
    """
    # Получаем время начала периода
    period_start_time = ""
    period_start_dt = None
    if period_start_date:
        try:
            period_start_dt = datetime.strptime(period_start_date, '%Y-%m-%d %H:%M:%S')
            period_start_dt = period_start_dt.replace(tzinfo=timezone.utc).astimezone(MSK)
            period_start_time = period_start_dt.strftime('%d.%m %H:%M')
        except (ValueError, TypeError):
            period_start_time = period_start_date[:16] if len(period_start_date) >= 16 else period_start_date
    
    if not period_start_time:
        period_start_dt = datetime.now(MSK)
        period_start_time = period_start_dt.strftime('%d.%m %H:%M')
    
    # Получаем дату последнего сообщения (самое свежее)
    period_end_dt = None
    period_end_time = ""
    if messages_data:
        try:
            last_message = max(messages_data, key=lambda x: x.get('date', ''))
            last_date_str = last_message.get('date', '')
            if last_date_str:
                period_end_dt = datetime.strptime(last_date_str, '%Y-%m-%d %H:%M:%S')
                period_end_dt = period_end_dt.replace(tzinfo=timezone.utc).astimezone(MSK)
                period_end_time = period_end_dt.strftime('%d.%m %H:%M')
        except (ValueError, TypeError, KeyError):
            period_end_dt = datetime.now(MSK)
            period_end_time = period_end_dt.strftime('%d.%m %H:%M')
    
    # Вычисляем период в часах
    period_hours = None
    if period_start_dt and period_end_dt:
        delta = period_end_dt - period_start_dt
        # Используем round() для математического округления и abs() для защиты от отрицательных значений
        period_hours = abs(round(delta.total_seconds() / 3600))
    
    # Формируем информацию о периоде
    period_info = ""
    if period_hours is not None:
        msg_count = len(optimized_messages)
        period_info = f"\n\n📅 **Период {label}:**\n"
        period_info += f"• Обработано: {msg_count} {plural_messages(msg_count)}\n"
        period_info += f"• За {format_period_text(period_hours)} (с {period_start_time} по {period_end_time})\n"
    
    return period_info, period_start_time, period_end_time, period_start_dt, period_end_dt
