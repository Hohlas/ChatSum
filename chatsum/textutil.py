"""Pure text/formatting/parsing helpers: no I/O and no runtime state."""
import re
from datetime import datetime, timedelta

from .constants import MSK


def mask_api_key(api_key):
    if not api_key:
        return 'пустой'
    if len(api_key) <= 12:
        return api_key
    return f"{api_key[:8]}...{api_key[-6:]}"


def _format_pause_sec(sec):
    sec = int(sec)
    if sec >= 60 and sec % 60 == 0:
        return f"{sec // 60} мин"
    return f"{sec}с"


def _short_err(text, limit=140):
    s = str(text or "").split("\n")[0].strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def trim_text_for_telegram(text, max_length=3500):
    """
    Ограничивает длину текста для безопасной отправки в Telegram.
    """
    if not text or len(text) <= max_length:
        return text

    return text[:max_length - 20].rstrip() + "\n... [обрезано]"


def safe_str(value):
    """Безопасное преобразование в строку с обработкой кириллицы"""
    if value is None:
        return ''
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='ignore')
    return str(value)


def plural_days(n):
    """Правильная форма слова 'день' для числа n: 1 день, 2 дня, 6 дней."""
    if 11 <= n % 100 <= 19:
        return "дней"
    last_digit = n % 10
    if last_digit == 1:
        return "день"
    if 2 <= last_digit <= 4:
        return "дня"
    return "дней"


def plural_hours(n):
    """Правильная форма слова 'час' для числа n: 1 час, 2 часа, 6 часов."""
    if 11 <= n % 100 <= 19:
        return "часов"
    last_digit = n % 10
    if last_digit == 1:
        return "час"
    if 2 <= last_digit <= 4:
        return "часа"
    return "часов"


def source_chat_greeting():
    """Приветствие для публикации в исходном чате (по времени суток МСК)."""
    current_hour = datetime.now(MSK).hour
    if current_hour < 12:
        return "Доброе утро ☕"
    if current_hour < 18:
        return "Добрый день ☕"
    return "Добрый вечер ☕"


def plural_messages(n):
    """Правильная форма слова 'сообщение' для числа n."""
    if 11 <= n % 100 <= 19:
        return "сообщений"
    last_digit = n % 10
    if last_digit == 1:
        return "сообщение"
    if 2 <= last_digit <= 4:
        return "сообщения"
    return "сообщений"


def plural_stages(n):
    """Правильная форма слова 'этап' для числа n: 1 этап, 2 этапа, 5 этапов."""
    if 11 <= n % 100 <= 19:
        return "этапов"
    last_digit = n % 10
    if last_digit == 1:
        return "этап"
    if 2 <= last_digit <= 4:
        return "этапа"
    return "этапов"


def format_period_text(period_hours):
    """Форматирует длительность периода с правильными склонениями."""
    if period_hours is None:
        return ""
    if period_hours < 24:
        return f"{period_hours} {plural_hours(period_hours)}"
    period_days = period_hours // 24
    remaining_hours = period_hours % 24
    if remaining_hours > 0:
        return f"{period_days} {plural_days(period_days)} {remaining_hours} {plural_hours(remaining_hours)}"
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


def telegraph_slug(title):
    """Слаг якоря так, как его соберёт фронтенд telegra.ph.

    Экранирование (& < >) — то же, что делает convert_markdown_to_html до
    разметки, пробелы — в дефисы. Проверено живым тестом на кириллице,
    эмодзи, «ёлочках», скобках, слеше, амперсанде и дублях.
    """
    escaped = title.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    return '💡-' + escaped.replace(' ', '-')


def _escape_attr(value):
    # Текст ноды хранится с лишним слоем экранирования, а атрибут — без
    # него, поэтому слаг в href экранируем ещё раз: stored href == stored id.
    return (value.replace('&', '&amp;').replace('"', '&quot;')
            .replace('<', '&lt;').replace('>', '&gt;'))


def _escape_html_text(value):
    """Текст для вставки в HTML (без кавычек-атрибутов)."""
    return (value.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))


def _parse_suffixes(value):
    post_to_source = False
    post_as_telegram = False
    clean = value
    while clean and clean[-1] in ('+', '-'):
        if clean[-1] == '+':
            post_to_source = True
        else:
            post_as_telegram = True
        clean = clean[:-1]
    return clean, post_to_source, post_as_telegram


def parse_chat_command_args(text):
    """Чистый парсер команд sum/copy (общий для VPS-хендлеров и inbox-опроса run_once.py).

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
