"""Parsing of the source bot's `/sum` arguments (from `main.py`, step 5).

Pure parser for the command grammar (periods, ranges, flags). Re-exported by
`main`, so callers are unchanged.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from core.render import _parse_suffixes


def parse_chat_command_args(text):
    """Чистый парсер периодов sum/copy (общий для всех потоков сервиса).

    Принимает текст с ведущим '/' или без ('/sum 100', 'sum100-800', 'copy1d-',
    голая 'sum'/'copy' = дефолт 24h). Возвращает dict с ключами use_ai,
    hours/days/limit/range_start/range_end/time_range_start/time_range_end,
    post_to_source/post_as_telegram — либо None, если это не команда sum/copy.
    """
    parts = text.split()
    if not parts:
        return None

    # Параметры прикреплены к команде без пробела (например /sum2d+, sum100-800).
    # Остаток обязан начинаться с цифры/+/- — иначе это обычное слово
    # ('summary', 'summer', 'copycat' — не команды).
    if len(parts) == 1:
        m = re.match(r'^(/?(?:sum|copy))([\d+\-].*)$', parts[0], re.IGNORECASE)
        if m:
            parts = [m.group(1), m.group(2)]
    else:
        # Склейка в мног part ('sum50 t.me/...'): остаток — строго с цифры,
        # чтобы не зацепить слова ('sum-up 100' — не команда, как раньше).
        m = re.match(r'^(/?(?:sum|copy))(\d.*)$', parts[0], re.IGNORECASE)
        if m:
            parts = [m.group(1), m.group(2)] + parts[1:]

    head = parts[0].lower()
    if head.startswith('/'):
        head = head[1:]
    if head not in ('sum', 'copy'):
        return None
    use_ai = (head == 'sum')

    post_to_source = False
    post_as_telegram = False
    filtered_params = []
    for p in parts[1:]:
        clean, plus, minus = _parse_suffixes(p)
        post_to_source = post_to_source or plus
        post_as_telegram = post_as_telegram or minus
        if clean:
            filtered_params.append(clean)
    params = filtered_params

    hours = None
    days = None
    limit = None
    range_start = None
    range_end = None
    time_range_start = None
    time_range_end = None

    # Форматы: 3h, 2d, 100, 1d 6h, 600-800, 2d-3d, 3-5d, 2-4h
    for param in params:
        param_clean = param.lower().strip()

        time_range_match = re.fullmatch(r'(\d+)([hd])\s*-\s*(\d+)([hd])', param_clean)
        time_range_match2 = re.fullmatch(r'(\d+)\s*-\s*(\d+)([hd])', param_clean)
        range_match = re.fullmatch(r'(\d+)\s*-\s*(\d+)', param_clean)
        if time_range_match:
            start_val = int(time_range_match.group(1))
            start_unit = time_range_match.group(2)
            end_val = int(time_range_match.group(3))
            end_unit = time_range_match.group(4)

            start_delta = timedelta(days=start_val) if start_unit == 'd' else timedelta(hours=start_val)
            end_delta = timedelta(days=end_val) if end_unit == 'd' else timedelta(hours=end_val)

            if start_delta > timedelta(0) and end_delta > start_delta:
                time_range_start = start_delta
                time_range_end = end_delta
                range_start = None
                range_end = None
                limit = None
                hours = None
                days = None
        elif time_range_match2:
            start_val = int(time_range_match2.group(1))
            end_val = int(time_range_match2.group(2))
            unit = time_range_match2.group(3)

            start_delta = timedelta(days=start_val) if unit == 'd' else timedelta(hours=start_val)
            end_delta = timedelta(days=end_val) if unit == 'd' else timedelta(hours=end_val)

            if start_delta > timedelta(0) and end_delta > start_delta:
                time_range_start = start_delta
                time_range_end = end_delta
                range_start = None
                range_end = None
                limit = None
                hours = None
                days = None
        elif range_match:
            start_val = int(range_match.group(1))
            end_val = int(range_match.group(2))
            if start_val > 0 and end_val >= start_val:
                range_start = start_val
                range_end = end_val
                time_range_start = None
                time_range_end = None
                limit = None
                hours = None
                days = None
        elif param_clean.endswith('h') and range_start is None and time_range_start is None:
            # Параметр часов
            hours_val = int(param_clean.replace('h', ''))
            if hours_val > 0:
                hours = hours_val
        elif param_clean.endswith('d') and range_start is None and time_range_start is None:
            # Параметр дней
            days_val = int(param_clean.replace('d', ''))
            if days_val > 0:
                days = days_val
        elif param_clean.isdigit() and range_start is None and time_range_start is None:
            # Это количество сообщений
            limit = int(param_clean)

    # Если ничего не указано, по умолчанию 24 часа
    if hours is None and days is None and limit is None and range_start is None and time_range_start is None:
        hours = 24

    return {
        'use_ai': use_ai,
        'hours': hours,
        'days': days,
        'limit': limit,
        'range_start': range_start,
        'range_end': range_end,
        'time_range_start': time_range_start,
        'time_range_end': time_range_end,
        'post_to_source': post_to_source,
        'post_as_telegram': post_as_telegram,
    }
