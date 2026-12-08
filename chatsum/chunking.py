"""Pure message chunking, size estimation and summary part splitting."""
import re

from .constants import (
    DEFAULT_CHUNK_MAX_CHARS,
    DEFAULT_CHUNK_OVERLAP_CHARS,
    DEFAULT_CHUNK_OVERLAP_MAX_RATIO,
    REBALANCE_MIN_SHARE,
)


def chunk_overlap_for(max_chars):
    """Абсолютный перехлёст с относительным потолком от размера чанка."""
    return min(DEFAULT_CHUNK_OVERLAP_CHARS, int(max_chars * DEFAULT_CHUNK_OVERLAP_MAX_RATIO))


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


def split_messages_by_chars(messages_data, max_chars=DEFAULT_CHUNK_MAX_CHARS,
                              overlap_chars=chunk_overlap_for(DEFAULT_CHUNK_MAX_CHARS)):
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
