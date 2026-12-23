"""Rendering of the summary into Telegram HTML / Telegraph pages (from `main.py`).

Citation links and timestamps, HTML repair and sanitizing, the Markdown→HTML
converter, the table-of-contents builders and the period-info calculator. Pure
text logic; re-exported by `main`.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from core.chunk import format_period_text
from core.config import MSK
from core.text import (plural_days, plural_hours, plural_messages, report_text)

# Скомпилированные регулярные выражения для конвертации Markdown в HTML
MD_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')
MD_ITALIC_RE = re.compile(r'\*(.+?)\*')
MD_LINK_RE = re.compile(r'\[([^\]]+)\]\(([^\)]+)\)')


def public_citation_links(summary_text, chat_id_str, username):
    """A public chat's citation must open for non-members: `t.me/c/...` does
    not (members only), `t.me/<username>/<id>` does; the message id is the same.
    A private chat keeps `t.me/c/...`. Runs AFTER the parsers that read the id
    out of a citation (`enrich_summary_with_timestamps`,
    `ensure_key_ideas_italic`, the chunk dedup): they expect `t.me/c/`. Pure.
    """
    username = str(username or "").strip().lstrip("@")
    chat_id_str = str(chat_id_str or "").strip()
    if not username or not chat_id_str:
        return summary_text
    return re.sub(
        rf'https?://t\.me/c/{re.escape(chat_id_str)}/(\d+)',
        rf'https://t.me/{username}/\1',
        summary_text or '')


def enrich_summary_with_timestamps(summary_text, messages_data, period_start_date=None):
    """Ставит перед первой цитатой каждой темы время этой цитаты (МСК).

    Время берётся по id сообщения из ссылки-цитаты; сообщения вне окна анализа
    (догруженные родители) метку не задают. Тексты без тем возвращаются как
    есть. Чистая функция: разметка снимается и собирается обратно без потерь.

    Тема — блок, начинающийся со строки на 💡. Прежний сплит по «\n💡» терял
    первую тему, если ответ модели начинался сразу с неё (без ведущей пустой
    строки): она попадала в «преамбулу» и оставалась без метки. Теперь делим
    нулевой ширины по началу строки — как `ensure_key_ideas_italic`.
    """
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

    blocks = re.split(r'\n(?=💡)', summary_text)
    if not any(block.startswith('💡') for block in blocks):
        return summary_text
    starts_with_topic = summary_text.startswith('💡')

    enriched = []
    for block in blocks:
        if not block.startswith('💡'):
            enriched.append(block)  # вводная строка периода / подпись бота
            continue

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

        enriched.append(block[:newline_before_link] + timestamp_line
                        + block[newline_before_link:])

    result = '\n'.join(enriched)
    # Пустой первый элемент сплита (текст начинался сразу с темы) при склейке
    # дал бы ведущую пустую строку, которой в исходнике не было, — снимаем.
    if starts_with_topic and result.startswith('\n'):
        result = result[1:]
    return result


# Строка-цитата темы: [Кто](https://t.me/c/...) — единственное, что идёт в теле
# темы после ключевой мысли и метки времени.
CITATION_LINE_RE = re.compile(r'^\[[^\]]+\]\(https?://')


def _italicize_idea(line):
    """Ключевая мысль курсивом: уже размеченную не трогаем, `_..._` → `*...*`."""
    if len(line) > 2 and line[0] == '*' and line[-1] == '*':
        return line  # *курсив* или **жирный** — разметка уже есть
    if len(line) > 2 and line[0] == '_' and line[-1] == '_':
        return f'*{line[1:-1]}*'
    if line[:1] in ('*', '_'):
        return line  # нестандартная, но осмысленная разметка — не ломаем
    return f'*{line}*'


def ensure_key_ideas_italic(summary_text):
    """Ключевая мысль темы — всегда курсивом (шаблон промпта: `*<key idea>*`).

    Модель не обязана соблюдать разметку шаблона: например, glm-5.3-flash
    вернул мысль обычной строкой, и она потеряла курсив сразу во всех форматах
    (rich, HTML-файл, .md, telegra.ph, обычный текст) — разметку читает общий
    конвертер. Ключевая мысль — первая непустая строка темы до первой цитаты
    (строка-метка времени пропускается): если она не размечена, оборачиваем её
    в `*...*`. Чистая.
    """
    text = summary_text or ''
    blocks = re.split(r'\n(?=💡)', text)
    if not any(block.startswith('💡') for block in blocks):
        return text
    fixed = []
    for block in blocks:
        if not block.startswith('💡'):
            fixed.append(block)  # вводная строка периода / подпись бота
            continue
        lines = block.split('\n')
        stop = len(lines)
        for i, line in enumerate(lines):
            if CITATION_LINE_RE.match(line.strip()):
                stop = i
                break
        for i in range(1, stop):
            stripped = lines[i].strip()
            if not stripped or TOPIC_TIME_RE.match(stripped):
                continue
            lines[i] = _italicize_idea(stripped)
            break
        fixed.append('\n'.join(lines))
    result = '\n'.join(fixed)
    # Пустой первый элемент сплита (текст начинался сразу с темы) при склейке
    # дал бы ведущую пустую строку, которой в исходнике не было, — снимаем.
    if (not blocks[0] and result.startswith('\n')
            and not text.startswith('\n')):
        result = result[1:]
    return result


# Разрешенные теги Telegraph (whitelist)
TELEGRAPH_ALLOWED_TAGS = {
    'a', 'aside', 'b', 'blockquote', 'br', 'code', 'em', 'figure', 'figcaption',
    'h3', 'h4', 'hr', 'i', 'iframe', 'img', 'li', 'ol', 'p', 'pre', 's',
    'strong', 'u', 'ul', 'video'
}


def fix_html_nesting(html_content):
    """
    Исправляет вложенность HTML-тегов, обеспечивая правильный порядок закрытия.
    Использует стек для отслеживания открытых тегов.
    
    Args:
        html_content: HTML строка
    
    Returns:
        HTML строка с исправленной вложенностью
    """
    if not html_content:
        return html_content
    
    # Паттерн для поиска HTML тегов (открывающих и закрывающих)
    tag_pattern = re.compile(r'<(/?)(\w+)[^>]*>')
    
    # Void-элементы не требуют закрывающего тега и не должны попадать в стек
    VOID_ELEMENTS = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
    
    # Стек для отслеживания открытых тегов
    open_tags = []
    result_parts = []
    last_end = 0
    
    for match in tag_pattern.finditer(html_content):
        # Добавляем текст перед тегом
        result_parts.append(html_content[last_end:match.start()])
        
        closing_slash = match.group(1)  # '/' для закрывающего тега, '' для открывающего
        tag_name = match.group(2).lower()  # имя тега
        
        if closing_slash:  # Закрывающий тег
            # Void-элементы не должны были попасть в стек — пропускаем их закрывающий тег
            if tag_name in VOID_ELEMENTS:
                pass
            elif open_tags and open_tags[-1] == tag_name:
                open_tags.pop()
                result_parts.append(match.group(0))  # Оставляем тег как есть
            elif tag_name in open_tags:
                # Несовпадение порядка (напр. <a>...<i></a>): закрываем
                # висящие внутренние теги на месте, чтобы поломка осталась
                # локальной и не глотала весь документ до конца.
                while open_tags and open_tags[-1] != tag_name:
                    result_parts.append(f'</{open_tags.pop()}>')
                open_tags.pop()
                result_parts.append(match.group(0))
            else:
                # Закрытие без открытия — выкидываем stray-тег
                pass
        else:  # Открывающий тег
            result_parts.append(match.group(0))  # Оставляем тег как есть
            if tag_name not in VOID_ELEMENTS:
                open_tags.append(tag_name)
        
        last_end = match.end()
    
    # Добавляем оставшийся текст после последнего тега
    result_parts.append(html_content[last_end:])
    
    # Закрываем все незакрытые теги в обратном порядке (void-элементов в стеке нет)
    while open_tags:
        tag_name = open_tags.pop()
        result_parts.append(f'</{tag_name}>')
    
    return ''.join(result_parts)


def sanitize_html_for_telegraph(html_content):
    """
    Удаляет HTML-теги, не разрешенные Telegraph API.
    
    Args:
        html_content: HTML строка
    
    Returns:
        HTML строка только с разрешенными тегами
    """
    if not html_content:
        return html_content
    
    # Паттерн для поиска HTML тегов
    tag_pattern = re.compile(r'<(/?)(\w+)[^>]*>')
    
    def replace_tag(match):
        closing = match.group(1)  # '/' или ''
        tag = match.group(2).lower()  # имя тега
        
        if tag in TELEGRAPH_ALLOWED_TAGS:
            return match.group(0)  # Оставляем тег как есть
        else:
            return ''  # Удаляем неразрешенный тег
    
    return tag_pattern.sub(replace_tag, html_content)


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


def _ru_message_word(n: int) -> str:
    """«сообщение» in the right number form — the core's texts are Russian."""
    value = abs(int(n)) % 100
    if 11 <= value <= 14:
        return "сообщений"
    value %= 10
    if value == 1:
        return "сообщение"
    if 2 <= value <= 4:
        return "сообщения"
    return "сообщений"


def _truncate_html_safe(html, limit=4000, suffix="\n\n⚠️ Сообщение обрезано из-за лимита Telegram"):
    if len(html) <= limit:
        return html
    cut = limit - len(suffix)
    truncated = html[:cut]
    truncated = re.sub(r'<[^>]*$', '', truncated)
    for tag in ('a', 'i', 'b'):
        if tag == 'a':
            open_n = truncated.count('<a ') - truncated.count('</a>')
            close = '</a>'
        else:
            open_n = truncated.count(f'<{tag}>') - truncated.count(f'</{tag}>')
            close = f'</{tag}>'
        if open_n > 0:
            truncated += close * open_n
    return truncated + suffix


def split_telegram_html(html, header_len=0, limit=4000):
    """Public Telegram-safe splitter: lines first, then hard-split overflow.

    A line longer than the limit is cut into pieces of at most `limit` chars
    instead of being dropped; callers that send HTML keep the SafeBot fallback
    for a cut tag (see service.htmlsafe).
    """
    chunks = _split_telegram_html(html, header_len, limit=limit)
    result = []
    for chunk in chunks:
        if len(chunk) <= limit:
            result.append(chunk)
        else:
            for start in range(0, len(chunk), limit):
                result.append(chunk[start:start + limit])
    return result or [""]


def _split_telegram_html(html, header_len, limit=4000):
    lines = html.split('\n')
    chunks = []
    cur = []
    cur_len = header_len
    for line in lines:
        need = len(line) + (1 if cur else 0)
        if cur and cur_len + need > limit:
            chunks.append('\n'.join(cur))
            cur = [line]
            cur_len = header_len + len(line)
        else:
            cur.append(line)
            cur_len += need
    if cur:
        chunks.append('\n'.join(cur))
    return chunks


def _preprocess_for_telegram(content):
    content = re.sub(r'(?<!\n)(- \*\d{2}\.\d{2} \d{2}:\d{2}\* -)', r'\n\1', content)
    parts = re.split(r'(?=\[[^\]]+\]\(https://t\.me/)', content)
    return '\n'.join(p.strip() for p in parts if p.strip())


# Кликабельное содержание для telegra.ph (проверено живым тестом 2026-10-07):
# фронтенд telegra.ph сам дописывает каждому <h3> id-якорь вида
# "текст-заголовка-через-дефисы", а API хранит только href/src. Поэтому
# ссылки <a href="#слаг"> прыгают к разделам, если слаг повторяет правило
# фронтенда один в один: пробелы -> дефисы поверх экранированного текста.


def extract_topic_titles(markdown_text):
    """Заголовки топиков из Markdown-саммари (строки на 💡) чистым текстом.

    Чистка — через _strip_topic_title, общую с веткой <h3>, иначе слаг
    разойдётся с якорем.
    """
    return [title for title, _ in extract_toc_entries(markdown_text)]


# Строка-метка, которую enrich_summary_with_timestamps вставляет в каждый
# топик перед первой цитатой: время первой цитаты топика.
TOPIC_TIME_RE = re.compile(r'^-\s*\*(\d{2}\.\d{2})\s+(\d{2}:\d{2})\*\s*-$')


def _strip_topic_title(line_stripped):
    """Чистый текст заголовка топика из строки на 💡.

    Разметка снимается теми же выражениями и в том же порядке, что в ветке
    <h3> у convert_markdown_to_html, — иначе слаг разойдётся с якорем.
    Единая точка для extract_toc_entries и id у <h3>.
    """
    title = line_stripped[1:].strip()
    title = MD_BOLD_RE.sub(r'\1', title)
    title = MD_ITALIC_RE.sub(r'\1', title)
    return title.strip()


def extract_toc_entries(markdown_text):
    """Пары (заголовок, ЧЧ:ММ) для содержания: время — из строки-метки
    топика (первая цитата), без метки — None (пункт без времени)."""
    entries = []
    for line in (markdown_text or '').split('\n'):
        stripped = line.strip()
        if stripped.startswith('💡'):
            title = _strip_topic_title(stripped)
            if title:
                entries.append([title, None])
            continue
        m = TOPIC_TIME_RE.match(stripped)
        if m and entries and entries[-1][1] is None:
            entries[-1][1] = m.group(2)
    return [(title, when) for title, when in entries]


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


# Заголовок раздела тем: он же несёт окно анализа («Темы по популярности за
# 3 часа»). Определён ДО сборщиков разметки: они берут его значением по
# умолчанию, а модуль читается сверху вниз.
# Заголовок блока тем в локальном HTML-отчёте: под ним не список-оглавление,
# а спойлеры с текстом тем (см. build_html_report_body).
HTML_REPORT_TOPICS_HEADER = '<h4>Темы по популярности</h4>'


def window_words(period_text: str) -> tuple:
    """(«последний»/«последние», текст окна) для заголовка раздела тем.

    Согласование нужно только в единственном числе, и цифра там лишняя:
    говорят «за последний час» и «за последний день», а не «за последний 1 час».
    Всё остальное — 2–4 часа, 5+ часов, составное «1 день 12 часов» — берёт
    множественное: «за последние 2 часа», «за последние 7 дней», «за последние
    1 день 12 часов».

    Составные числительные на «один» (21 час, 31 день) формально тоже требуют
    единственного числа, но «за последний 21 час» читается хуже, чем «за
    последние 21 час»; выбираем второе. Числа склоняет `format_period_text`
    (он же округляет сутки и больше до целых дней), а составную строку вроде
    «1 день 12 часов» функция всё равно разбирает по тому же правилу. Чистая.
    """
    units = (period_text or '').split()
    if len(units) == 2 and units[0] == '1':
        return 'последний', units[1]
    return 'последние', period_text or ''


def topics_header_text(lang: str, period_text: str = '') -> str:
    """Заголовок раздела тем, с окном анализа: «Темы по популярности за последние 3 часа».

    Окно живёт именно здесь, а не отдельной строкой: соседняя строка
    «создано ботом …» + «За 3 часа» читалась как «бот собирал саммари три
    часа». Привязанное к разделу, окно читается однозначно. Чистая.
    """
    base = report_text(lang, 'topics_header')
    if not period_text:
        return base
    adjective, text = window_words(period_text)
    return f"{base} {report_text(lang, 'topics_window', text=text, adj=adjective)}"


def topics_header_html(lang: str, period_text: str = '') -> str:
    """Тот же заголовок как HTML-тег для отчёта (см. `topics_header_text`)."""
    return f"<h4>{topics_header_text(lang, period_text)}</h4>"


def _carries_window(topics_header: str) -> bool:
    """True, когда заголовок несёт окно анализа (то есть заодно и окно отчёта).

    Заголовок с окном печатается и при одной теме: тогда он — единственное
    место, где видно окно анализа.
    """
    return bool(topics_header) and topics_header != HTML_REPORT_TOPICS_HEADER


def build_toc_html(entries, topics_header=HTML_REPORT_TOPICS_HEADER):
    """Блок содержания из пар (заголовок, ЧЧ:ММ). Только разрешённые API
    теги (h4/ol/li/a). Меньше 2 топиков — пустая строка (содержание не
    нужно). Нумерация — средствами списка; время первой цитаты топика
    дописывается в конец пункта через дефис. Без метки времени пункт идёт
    голым заголовком. Дубли заголовков получают одинаковый href (якоря у
    фронтенда тоже одинаковые) — обе ссылки ведут на первое вхождение.

    `topics_header` с окном анализа печатается и при одной теме: списка не
    будет, но окно отчёта читатель должен увидеть.
    """
    norm = []
    for e in (entries or []):
        if isinstance(e, (list, tuple)):
            t = e[0] if len(e) > 0 else ''
            when = e[1] if len(e) > 1 else None
        else:
            t, when = e, None
        if t:
            norm.append((t, when))
    if len(norm) < 2:
        return topics_header if _carries_window(topics_header) else ''
    parts = [topics_header, '<ol>']
    for t, when in norm:
        href = _escape_attr('#' + telegraph_slug(t))
        text = t.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        item = f'<b>{text}</b>'
        if when:
            item = f'{item} - {when}'
        parts.append(f'<li><a href="{href}">{item}</a></li>')
    parts.append('</ol>')
    parts.append('<hr>')
    return ''.join(parts)


# Плейсхолдеры ссылок: [текст](url) вырезаются ДО обработки **жирного** и
# *курсива*, иначе * внутри текста ссылки (ник со звездой, пометка модели)
# спаривается с * в другой строке абзаца — курсив рвёт скобки ссылки и
# получается кривая вложенность <a>...<i></a>, глотающая весь документ
# (инцидент 08.10: часть 2, блок Ketkes, ник «Head (Mr.D)*»).
_LINK_PH_OPEN = '\ue000'
_LINK_PH_CLOSE = '\ue001'


def _protect_links(text):
    """Вырезает Markdown-ссылки в плейсхолдеры. Возвращает (текст, ссылки)."""
    links = []

    def _repl(match):
        links.append((match.group(1), match.group(2)))
        return f'{_LINK_PH_OPEN}{len(links) - 1}{_LINK_PH_CLOSE}'

    return MD_LINK_RE.sub(_repl, text), links


def _restore_links(text, links):
    """Возвращает ссылки из плейсхолдеров готовыми <a>-тегами."""
    for idx, (link_text, link_url) in enumerate(links):
        text = text.replace(
            f'{_LINK_PH_OPEN}{idx}{_LINK_PH_CLOSE}',
            f'<a href="{link_url}">{link_text}</a>')
    return text


def _apply_inline_md(text):
    """Жирный/курсив поверх текста, ссылки при этом неприкосновенны."""
    text, links = _protect_links(text)
    text = MD_BOLD_RE.sub(r'<b>\1</b>', text)
    text = MD_ITALIC_RE.sub(r'<i>\1</i>', text)
    return _restore_links(text, links)


def convert_markdown_to_html(content, for_telegram=False,
                             topics_header=HTML_REPORT_TOPICS_HEADER):
    """
    Конвертирует Markdown текст в HTML.
    Общая функция для publish_to_telegraph, create_html_report и Telegram-сообщений.
    
    Args:
        content: Markdown текст
        for_telegram: True — генерировать Telegram-совместимый HTML (без <p>, <h3>, <ul>)
        topics_header: HTML-заголовок раздела тем (с окном анализа — см.
            `topics_header_html`); в Telegram-ветке содержание не строится
    
    Returns:
        HTML текст
    """
    if for_telegram:
        content = _preprocess_for_telegram(content)
    # Содержание для Telegraph: заголовки читаем из сырого Markdown (до
    # экранирования ниже), вставляем перед первым топиком. Telegram-ветка —
    # без содержания (лимит длины сообщений).
    toc_html = '' if for_telegram else build_toc_html(
        extract_toc_entries(content), topics_header)
    toc_pending = bool(toc_html)
    # Экранируем HTML-спецсимволы, чтобы предотвратить поломку вёрстки
    # из-за ников пользователей с символами < > & (например, sprintf(username, "id%04d", 1<<9))
    content = content.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    lines = content.split('\n')
    html_paragraphs = []
    in_list = False
    current_paragraph = []

    def flush_paragraph():
        nonlocal current_paragraph
        if not current_paragraph:
            return
        separator = '\n' if for_telegram else '<br>'
        para_text = separator.join(current_paragraph)
        para_text = _apply_inline_md(para_text)
        if for_telegram:
            html_paragraphs.append(para_text)
        else:
            html_paragraphs.append(f'<p>{para_text}</p>')
        current_paragraph = []
    
    def flush_list():
        nonlocal in_list
        if in_list:
            if for_telegram:
                pass  # в Telegram просто добавили <br> к each item
            else:
                html_paragraphs.append('</ul>')
            in_list = False
    
    for line in lines:
        line_stripped = line.strip()
        
        # Пустая строка - завершаем текущий параграф
        if not line_stripped:
            flush_paragraph()
            flush_list()
            if for_telegram:
                html_paragraphs.append('\n\n')
            continue
        
        # Разделитель тем
        if line_stripped == '---':
            flush_paragraph()
            flush_list()
            if for_telegram:
                html_paragraphs.append('\n─────────────\n')
            else:
                html_paragraphs.append('<hr>')
            continue
        
        # Заголовок темы (начинается с 💡)
        if line_stripped.startswith('💡'):
            flush_paragraph()
            flush_list()
            if toc_pending:
                html_paragraphs.append(toc_html)
                toc_pending = False
            text = line_stripped
            text = MD_BOLD_RE.sub(r'<b>\1</b>', text)
            text = MD_ITALIC_RE.sub(r'<i>\1</i>', text)
            if for_telegram:
                html_paragraphs.append(f'\n<b>{text}</b>\n')
            else:
                # id-якорь тем же слагом, что ссылки содержания: локальный
                # .html статичен (фронтенда telegra.ph там нет), а API хранит
                # только href/src — на telegra.ph якорь соберётся из текста.
                # Строка уже экранирована выше (до разметки), а содержание
                # читает сырой Markdown — снимаем один слой, иначе слаг
                # получит лишнее экранирование и разойдётся с href.
                anchor = _strip_topic_title(line_stripped)
                anchor = (anchor.replace('&amp;', '&')
                          .replace('&lt;', '<').replace('&gt;', '>'))
                aid = f' id="{_escape_attr(telegraph_slug(anchor))}"' if anchor else ''
                html_paragraphs.append(f'<h3{aid}>{text}</h3>')
            continue
        ts_match = re.match(r'^-\s*\*(\d{2}\.\d{2}\s+\d{2}:\d{2})\*\s*-$', line_stripped)
        if ts_match:
            flush_paragraph()
            flush_list()
            if for_telegram:
                html_paragraphs.append(f'<i>\u2014 {ts_match.group(1)} \u2014</i>\n')
            else:
                html_paragraphs.append(f'<p align="center"><i>\u2014 {ts_match.group(1)} \u2014</i></p>')
            continue

        # Строка с диапазоном времени (центрированный курсив в скобках)
        tr_match = re.match(r'^\*\((\d{2}\.\d{2} \d{2}:\d{2} - \d{2}\.\d{2} \d{2}:\d{2})\)\*$', line_stripped)
        if tr_match:
            flush_paragraph()
            flush_list()
            if for_telegram:
                html_paragraphs.append(f'<i>({tr_match.group(1)})</i>\n')
            else:
                html_paragraphs.append(f'<p align="center"><i>({tr_match.group(1)})</i></p>')
            continue

        # Пункт списка (может быть - или • или *)
        if line_stripped.startswith('- ') or line_stripped.startswith('* ') or line_stripped.startswith('• '):
            flush_paragraph()
            text = line_stripped.lstrip('- *•').strip()
            text = _apply_inline_md(text)
            if for_telegram:
                html_paragraphs.append(f'\u2022 {text}\n')
            else:
                if not in_list:
                    html_paragraphs.append('<ul>')
                    in_list = True
                html_paragraphs.append(f'<li>{text}</li>')
            continue
        
        # Обычная строка - добавляем к текущему параграфу
        if not for_telegram:
            flush_list()
        current_paragraph.append(line_stripped)
    
    # Завершаем последний параграф
    flush_paragraph()
    flush_list()
    
    html_content = ''.join(html_paragraphs)
    
    if for_telegram:
        # Убираем лишние пустые строки (3+ \n → 2 \n = одна пустая строка)
        html_content = re.sub(r'\n{3,}', '\n\n', html_content)
        html_content = html_content.strip()
    else:
        # Исправляем вложенность HTML-тегов (только для Telegraph)
        html_content = fix_html_nesting(html_content)
        # Санитизация: удаляем теги, не разрешенные Telegraph
        html_content = sanitize_html_for_telegraph(html_content)
    
    return html_content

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
