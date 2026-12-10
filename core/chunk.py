"""Chunking of the collected messages (from `main.py`, step 5).

Splitting a long chat into overlapping parts, the fair split of the last two,
the size/time estimates and the optimized JSON structure fed to the model.
Re-exported by `main`, so callers are unchanged.
"""

from __future__ import annotations

from datetime import datetime

from core.config import (ANALYSIS_PROMPT, CHUNK_GEN_DIVISOR,
                         CHUNK_GEN_DIVISOR_PLAIN, CHUNK_GEN_FLOOR_SEC,
                         CHUNK_GEN_FLOOR_SEC_PLAIN, CHUNK_MAX_CHARS,
                         CHUNK_OVERLAP_CHARS, MSK, REBALANCE_MIN_SHARE)
from core.text import (plural_days, plural_hours, plural_messages,
                       safe_str)


def format_period_text(period_hours, lang='ru'):
    """Форматирует длительность периода с правильными склонениями.

    Мельче суток — часы («5 часов»), сутки и больше — округление до дней
    («за 2 дня»). Дробные дни не показываем: «1 день 16 часов» читается
    длинно, а точные границы окна всё равно стоят рядом с этим текстом
    (см. строку статистики: «с 14.11 07:06 по 15.11 04:19»). Округление —
    до ближайшего дня: 25 ч → 1 день, 36 ч → 2 дня, 60 ч → 3 дня.
    """
    if period_hours is None:
        return ""
    if lang != 'ru':
        # Язык чата меняет только слова; числа и порядок те же.
        if period_hours < 24:
            hour = 'hour' if period_hours == 1 else 'hours'
            return f"{period_hours} {hour}"
        days = (period_hours + 12) // 24
        return f"{days} {'day' if days == 1 else 'days'}"
    if period_hours < 24:
        return f"{period_hours} {plural_hours(period_hours)}"
    period_days = (period_hours + 12) // 24
    return f"{period_days} {plural_days(period_days)}"


def format_timedelta_short(delta):
    """Форматирует timedelta для командного статуса: 2d, 12h или 1d6h."""
    total_seconds = int(delta.total_seconds())
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600

    if days and hours:
        return f"{days}d{hours}h"
    if days:
        return f"{days}d"
    return f"{hours}h"


def build_processed_label(count, range_start=None, range_end=None, time_range_start=None, time_range_end=None):
    """
    Формирует подпись для статистики.
    Для явных диапазонов показывает исходный диапазон команды, а не только число после фильтрации.
    """
    if range_start and range_end:
        return f"{range_start}-{range_end} сообщений"
    if time_range_start and time_range_end:
        return f"{format_timedelta_short(time_range_start)}-{format_timedelta_short(time_range_end)} назад ({count} {plural_messages(count)})"
    return f"{count} {plural_messages(count)}"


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


def estimate_message_json_size(message):
    """
    Оценивает размер сообщения в JSON представлении.
    
    Args:
        message: Словарь с полями message_id, sender, text, reply_to
    
    Returns:
        Примерный размер в символах JSON-строки
    """
    # Базовая структура: {"id":X,"s":"...","t":"...","r":X}
    # +10% на экранирование кавычек и спецсимволов
    base_size = 25  # {"id":,"s":"","t":""}
    id_size = len(str(message.get('message_id', 0)))
    sender_size = int(len(message.get('sender', '')) * 1.1)  # +10% на Unicode
    text_size = int(len(message.get('text', '')) * 1.1)      # +10% на экранирование
    reply_size = 15 if message.get('reply_to') else 0       # ,"r":X
    
    return base_size + id_size + sender_size + text_size + reply_size


def estimate_messages_size(messages):
    """Суммарная оценка размера списка сообщений в символах."""
    return sum(estimate_message_json_size(m) for m in messages)


def take_overlap_tail(messages, overlap_chars):
    """Хвост сообщений (в исходном порядке), покрывающий >= overlap_chars."""
    picked = []
    size = 0
    for msg in reversed(messages):
        picked.append(msg)
        size += estimate_message_json_size(msg)
        if size >= overlap_chars:
            break
    picked.reverse()
    return picked


def rebalance_last_two_chunks(chunks, messages_data, max_chars, overlap_chars):
    """Выравнивает последние два чанка, если они различаются сильнее 60/40.

    Первые чанки не трогаются. Если меньший из двух последних делит их общий
    размер хуже чем REBALANCE_MIN_SHARE, последние два чанка пересобираются
    из общего хвоста сообщений примерно поровну (с сохранением перехлёста).
    Возвращает исходный список, если выравнивание неприменимо или нарушает
    max_chars.
    """
    if len(chunks) < 2:
        return chunks
    first_size = estimate_messages_size(chunks[-2][0])
    last_size = estimate_messages_size(chunks[-1][0])
    pair_total = first_size + last_size
    if pair_total == 0 or min(first_size, last_size) / pair_total >= REBALANCE_MIN_SHARE:
        return chunks

    tail_start = chunks[-2][1] - 1  # 0-based начало предпоследнего чанка
    tail = messages_data[tail_start:]
    if len(tail) < 2:
        return chunks

    total = estimate_messages_size(tail)
    target = (total + overlap_chars) // 2

    first = []
    acc = 0
    for msg in tail:
        if first and acc >= target:
            break
        first.append(msg)
        acc += estimate_message_json_size(msg)

    boundary = len(first)
    if boundary >= len(tail):
        return chunks

    overlap_msgs = take_overlap_tail(first, overlap_chars)
    second = overlap_msgs + tail[boundary:]

    if estimate_messages_size(first) > max_chars or estimate_messages_size(second) > max_chars:
        return chunks

    second_start = tail_start + boundary - len(overlap_msgs)
    new_first = (first, tail_start + 1, tail_start + boundary)
    new_second = (second, second_start + 1, len(messages_data))
    return chunks[:-2] + [new_first, new_second]


def split_messages_by_chars(messages_data, max_chars=CHUNK_MAX_CHARS, overlap_chars=CHUNK_OVERLAP_CHARS):
    """
    Разбивает список сообщений на чанки по количеству символов с перехлестом.
    
    Args:
        messages_data: Список сообщений
        max_chars: Максимальное количество символов в одном чанке
        overlap_chars: Минимальное количество символов для перехлеста
    
    Returns:
        Список кортежей: (chunk_messages, start_index, end_index)
        где start_index и end_index - индексы в исходном списке (1-based для отображения)
    
    Пример:
        - Чанк 1: [0:500] → сообщения 1-500 (≈85k символов)
        - Чанк 2: [450:950] → сообщения 451-950 (перехлёст 50 сообщений)
    """
    chunks = []
    current_chunk = []
    current_size = 0
    chunk_start_index = 0
    
    for idx, msg in enumerate(messages_data):
        msg_size = estimate_message_json_size(msg)
        
        # Если сообщение превышает лимит одного чанка - обрезаем текст
        if msg_size > max_chars:
            # Обрезаем текст сообщения до максимально допустимого размера
            msg = msg.copy()
            max_text_size = max_chars - 50  # оставляем место для остальных полей
            if len(msg.get('text', '')) > max_text_size:
                msg['text'] = msg['text'][:max_text_size] + '... [обрезано]'
            msg_size = estimate_message_json_size(msg)
        
        # Проверяем, влезет ли в текущий чанк
        if current_size + msg_size > max_chars and current_chunk:
            # Сохраняем текущий чанк
            chunks.append((current_chunk, chunk_start_index + 1, idx))
            
            # Рассчитываем перехлёст
            overlap_messages = []
            overlap_size = 0
            
            # Идём с конца текущего чанка назад
            for prev_msg in reversed(current_chunk):
                prev_size = estimate_message_json_size(prev_msg)
                
                overlap_messages.append(prev_msg)
                overlap_size += prev_size
                if overlap_size >= overlap_chars:
                    break
            
            # Разворачиваем список (быстрее чем insert(0) в цикле)
            overlap_messages.reverse()
            
            # Начинаем новый чанк с перехлёста
            current_chunk = overlap_messages + [msg]
            current_size = overlap_size + msg_size
            chunk_start_index = idx - len(overlap_messages)
        else:
            current_chunk.append(msg)
            current_size += msg_size
    
    # Добавляем последний чанк
    if current_chunk:
        chunks.append((current_chunk, chunk_start_index + 1, len(messages_data)))

    # Два последних чанка не должны различаться сильнее 60/40.
    return rebalance_last_two_chunks(chunks, messages_data, max_chars, overlap_chars)


def estimate_chunk_request_chars(chunk_messages):
    """
    Грубая оценка размера одного AI-запроса в символах.
    Нужна только для пользовательской оценки времени ожидания.
    """
    messages_chars = sum(estimate_message_json_size(msg) for msg in chunk_messages)
    prompt_chars = len(ANALYSIS_PROMPT) if ANALYSIS_PROMPT else 0
    # Запас на JSON-обертку, system/user роли и служебные поля.
    overhead_chars = 2500
    return prompt_chars + messages_chars + overhead_chars


def estimate_total_ai_processing_seconds(core, chunks, use_ai=True, use_html_export=True,
                                           thinking=False):
    """
    Оценка полного времени анализа: AI-обработка чанков + паузы + публикация.

    Калибровка 14.11.2026 по журналу сервиса (28 последовательных прогонов,
    thinking=medium, DeepSeek V4.1 Flash на бесплатном шлюзе, от 10 до 1077
    сообщений): полное время прогона (`summary done ... time=Ns`) сравнивалось
    с тем, что даёт эта формула. До калибровки средняя ошибка была 163% при
    смещении +139% — формула обещала в 2,4 раза больше факта, а на мелких чатах
    до 9 раз (160 с против 16). После — средняя ошибка 30%, смещение -8%: скорее
    чуть меньше факта, чем больше.

    Часть стоит `CHUNK_GEN_FLOOR_SEC` плюс `request_chars / CHUNK_GEN_DIVISOR`;
    отдельного бюджета на повторы нет — прогоны с ротацией ключей (07:00:00 —
    две, 10:29:03 — четыре) уложились в ту же оценку.

    Разброс при одном размере входа большой и в формулу не влезает: 65 405 знаков
    дали 236 с, а 68 394 — 341 с; 92 390 — 347 с, 91 761 — 227 с. Ошибка порядка
    30% — это шум данных, а не недоработка формулы.

    Параллельный режим (`CHUNK_PARALLEL`) считается ниже отдельно: части идут
    одновременно, ожидание — самая долгая из них. Своей калибровки у него пока
    нет (замер 14.11: три части, факт 230 с против 206 с по этой формуле).
    Загрузка истории из Telegram и доставка отчёта отдельно не считаются — они
    уже сидят в коэффициентах, подобранных по полному времени прогона.
    """
    if not use_ai or not chunks:
        return 0

    gen_floor = CHUNK_GEN_FLOOR_SEC if thinking else CHUNK_GEN_FLOOR_SEC_PLAIN
    gen_divisor = CHUNK_GEN_DIVISOR if thinking else CHUNK_GEN_DIVISOR_PLAIN
    per_chunk = [max(gen_floor, estimate_chunk_request_chars(msgs) / gen_divisor)
                 for msgs, _, _ in chunks]

    # При `CHUNK_PARALLEL > 1` части считаются одновременно, и ожидание — это
    # самая долгая часть, а не сумма. Ниже суммы, делённой на потолок, оно быть
    # не может (части не бесплатные), поэтому берём максимум из двух оценок:
    # так на неравных частях (одна большая, две мелкие) оценка не занижается.
    parallel = max(1, min(int(core.chunk_parallel or 1), len(per_chunk)))
    ai_seconds = max(max(per_chunk), sum(per_chunk) / parallel)

    # Пауза между частями бывает только в последовательном режиме: в
    # параллельном её роль играет сам потолок.
    chunk_pause_seconds = (max(0, len(chunks) - 1) * core.chunk_delay_seconds
                           if parallel <= 1 else 0)
    publish_pause_seconds = max(0, len(chunks) - 1) * 4
    publish_overhead_seconds = 10 if use_html_export else 5

    total = (ai_seconds + chunk_pause_seconds + publish_pause_seconds
             + publish_overhead_seconds)
    # Целое: вызыватель делит на 60 и печатает «примерно N мин M сек».
    return int(round(total))
