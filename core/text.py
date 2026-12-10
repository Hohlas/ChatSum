"""Small text helpers: plurals, language detection, report wordings.

Pure Russian/English wording helpers lifted out of `main.py` (step 5). They read
only the shipped catalog `REPORT_TEXT`; re-exported by `main`.
"""

from __future__ import annotations

import re
from datetime import datetime

from core.config import MSK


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


# ── Язык обвязки отчёта ────────────────────────────────────────────────────
# Само саммари пишется на языке чата (PROMPT.txt), и обвязка отчёта — шапка,
# служебные строки, подписи частей — идёт за ним: она уходит и в личку
# заказчику, и в исходный чат, где её читают участники чата, а не заказчик.
# Язык интерфейса бота (service/i18n.py) — другая вещь: он принадлежит только
# экранам заказчика.
# Ссылки — не язык: в чате с подборкой ссылок латиница адресов перевесила бы
# русский текст сообщений, и обвязка уехала бы в английский (замерено).
URL_RE = re.compile(r'https?://\S+')


def detect_chat_lang(texts) -> str:
    """'ru', если в сообщениях преобладает кириллица, иначе 'en'.

    Достаточно грубого деления по письменности: языков у бота два, и русскую
    обвязку должен получать только заведомо кириллический чат. Ссылки в счёт не
    идут — это не слова. Неопознанный или ровный чат уходит в английский: та же
    подстраховка, что в i18n. Считаем по сообщениям, а не по готовому саммари:
    текста в них в разы больше, и доля случайной латиницы меньше.
    """
    cyr = lat = 0
    for text in texts or ():
        for ch in URL_RE.sub(' ', text or ''):
            lower = ch.lower()
            if 'а' <= lower <= 'я' or lower == 'ё':
                cyr += 1
            elif 'a' <= lower <= 'z':
                lat += 1
    return 'ru' if cyr > lat else 'en'


REPORT_TEXT = {
    'ru': {
        'title': 'Саммари чата',
        # Название отчёта целиком: та же строка подписывает rich-сообщение в
        # личке, шапку публикации, статистику, страницу telegra.ph и <title>
        # файлового отчёта. Имя чата — как его вернул Telegram.
        'title_named': 'Саммари чата «{name}»',
        'part': 'Часть',
        'parts': 'частей',
        # Подпись части разрезанного rich-саммари (publisher.send_rich): язык
        # берётся у отчёта, а не у интерфейса — отчёт может быть на языке чата.
        'part_of': 'часть {number} из {total}',
        'author': 'Саммари чатов',
        # Пояснение под ссылкой на бота (bot_footer_markdown): читатель видит,
        # что текст сделан не человеком, и находит, где взять такой же.
        # Со строчной буквы и без значка: это сноска, а не заголовок.
        'footer': 'создано ботом',
        'topics': 'Тем',
        # Заголовок раздела тем. В отчёте к нему дописывается окно анализа
        # («Темы по популярности за 3 часа»): отдельная строка «За 3 часа»
        # читалась так, будто бот создавал саммари три часа.
        'topics_header': 'Темы по популярности',
        'topics_window': 'за {adj} {text}',
        'period': '• За {text} с {start} по {end}',
        'tokens': '{label} / {tokens:,} токенов',
        'model': '• Модель: {label}',
        # Нижний спойлер rich-страницы: тот же блок цифр, что и отдельным
        # сообщением для остальных форматов. Со строчной и курсивом — чтобы
        # свёрнутая строка не читалась как ещё один заголовок темы (решение
        # 26.11.2026): заголовки саммари жирные и с заглавной.
        'stats_title': 'статистика саммари',
        'participants': '• {count} {word}',
        'tokens_split': '• Промпт {prompt:,}, ответ {completion:,}',
        'filters': '• Приоритетных: {priority}, исключённых: {excluded}',
        'api_errors': '⚠️ Ошибки API:',
        'more_errors': '• ... и ещё {count}',
        'incomplete': ('⚠️ Неполный результат: не вошли сообщения {ranges} — '
                       'досчёт не удался'),
        'pub_failed': '⚠️ ошибка публикации',
        'full_caption': ("📄 **Полный анализ чата «{chat_name}»**\n\n"
                         'Тем: {topics}\n'
                         'Сообщений проанализировано: {messages}'),
        'greeting_morning': 'Доброе утро ☕',
        'greeting_day': 'Добрый день ☕',
        'greeting_evening': 'Добрый вечер ☕',
    },
    'en': {
        'title': 'Chat summary',
        'title_named': 'Chat summary «{name}»',
        'part': 'Part',
        'parts': 'parts',
        'part_of': 'part {number} of {total}',
        'author': 'Chat Summary',
        # The note before the bot link (bot_footer_markdown): the reader sees
        # the text was not written by a human and finds where to get one.
        'footer': 'created by',
        'topics': 'Topics',
        # The topics section header; the report appends the analysis window
        # («Top topics over the last 3 hours»).
        'topics_header': 'Top topics',
        'topics_window': 'over the last {text}',
        'period': '• For {text} from {start} to {end}',
        'tokens': '{label} / {tokens:,} tokens',
        'model': '• Model: {label}',
        # Bottom spoiler of the rich page: the same numbers other formats get
        # as a separate message. Lower case and italics — a collapsed line must
        # not read as one more topic header (summary headers are bold and
        # capitalised; owner's decision, 26.11.2026).
        'stats_title': 'summary statistics',
        'participants': '• {count} {word}',
        'tokens_split': '• Prompt {prompt:,}, reply {completion:,}',
        'filters': '• Priority: {priority}, excluded: {excluded}',
        'api_errors': '⚠️ API errors:',
        'more_errors': '• ... and {count} more',
        'incomplete': ('⚠️ Incomplete result: messages {ranges} are missing — '
                       'the retry failed'),
        'pub_failed': '⚠️ publication failed',
        'full_caption': ("📄 **Full analysis of chat «{chat_name}»**\n\n"
                         'Topics: {topics}\n'
                         'Messages analysed: {messages}'),
        'greeting_morning': 'Good morning ☕',
        'greeting_day': 'Good afternoon ☕',
        'greeting_evening': 'Good evening ☕',
    },
}


def report_text(lang: str, key: str, **fmt) -> str:
    """Строка обвязки отчёта на языке чата (неизвестный язык — английский)."""
    catalog = REPORT_TEXT.get(lang, REPORT_TEXT['en'])
    value = catalog.get(key, REPORT_TEXT['en'].get(key, key))
    return value.format(**fmt) if fmt else value


def report_title(lang: str, name: str) -> str:
    """Название отчёта: раздел отчёта и имя чата в кавычках, без двоеточия.

    ЕДИНАЯ точка: этой строкой подписано rich-сообщение в личке (метка
    спойлера), шапка публикации в исходном чате, сообщение статистики,
    заголовок страницы telegra.ph и <title> файлового отчёта. Имя чата берётся
    как его вернул Telegram — свои кавычки и скобки внутри остаются как есть;
    экранирование делает тот, кто вставляет строку в HTML (create_html_report).
    """
    return report_text(lang, 'title_named', name=name)


def messages_word(lang: str, n: int) -> str:
    """Слово «сообщение/сообщений» на языке чата для числа n."""
    if lang == 'ru':
        return plural_messages(n)
    return 'message' if n % 10 == 1 and n % 100 != 11 else 'messages'


def participants_word(lang: str, n: int) -> str:
    """Слово «участник/участников» на языке чата для числа n."""
    if lang == 'ru':
        return plural_participants(n)
    return 'participant' if n % 10 == 1 and n % 100 != 11 else 'participants'


def source_chat_greeting(lang='ru'):
    """Приветствие для публикации в исходном чате (по времени суток МСК)."""
    current_hour = datetime.now(MSK).hour
    if current_hour < 12:
        key = 'greeting_morning'
    elif current_hour < 18:
        key = 'greeting_day'
    else:
        key = 'greeting_evening'
    return report_text(lang, key)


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


def plural_participants(n):
    """Правильная форма слова 'участник' для числа n."""
    if 11 <= n % 100 <= 19:
        return "участников"
    last_digit = n % 10
    if last_digit == 1:
        return "участник"
    if 2 <= last_digit <= 4:
        return "участника"
    return "участников"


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
