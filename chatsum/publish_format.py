"""Markdown→HTML, Telegraph page formatting and HTML report bodies (pure).

No network, no process state: byte/page payload sizing and markup only.
"""
import json
import re

from telegraph.utils import html_to_nodes

from .constants import MD_BOLD_RE, MD_ITALIC_RE, MD_LINK_RE
from .textutil import _escape_attr, _escape_html_text, telegraph_slug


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


def build_toc_html(entries):
    """Блок содержания из пар (заголовок, ЧЧ:ММ). Только разрешённые API
    теги (h4/ol/li/a). Меньше 2 топиков — пустая строка (содержание не
    нужно). Нумерация — средствами списка; время первой цитаты топика
    дописывается в конец пункта через дефис. Без метки времени пункт идёт
    голым заголовком. Дубли заголовков получают одинаковый href (якоря у
    фронтенда тоже одинаковые) — обе ссылки ведут на первое вхождение.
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
        return ''
    parts = ['<h4>Темы по популярности</h4>', '<ol>']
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


def convert_markdown_to_html(content, for_telegram=False):
    """
    Конвертирует Markdown текст в HTML.
    Общая функция для publish_to_telegraph, create_html_report и Telegram-сообщений.
    
    Args:
        content: Markdown текст
        for_telegram: True — генерировать Telegram-совместимый HTML (без <p>, <h3>, <ul>)
    
    Returns:
        HTML текст
    """
    if for_telegram:
        content = _preprocess_for_telegram(content)
    # Содержание для Telegraph: заголовки читаем из сырого Markdown (до
    # экранирования ниже), вставляем перед первым топиком. Telegram-ветка —
    # без содержания (лимит длины сообщений).
    toc_html = '' if for_telegram else build_toc_html(extract_toc_entries(content))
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


def build_part_page_content(part_content, footer, prev_part=None, next_part=None):
    """Markdown одной части публикации со ссылками на соседние части.

    prev_part / next_part — пары (номер части, url) или None. Ссылка «назад»
    идёт в начало страницы, «вперёд» — в конец, перед подписью бота: так
    последовательное чтение не требует возврата к списку ссылок. Ссылки —
    жирным заглавными и отдельным абзацем (пустая строка с обеих сторон),
    иначе теряются в тексте.
    """
    top = f'**[← ЧАСТЬ {prev_part[0]}]({prev_part[1]})**\n\n' if prev_part else ''
    bottom = f'\n\n**[ЧАСТЬ {next_part[0]} →]({next_part[1]})**\n' if next_part else ''
    return f'{top}{part_content}{bottom}{footer}'


def telegraph_path(page_url):
    """Path страницы из её адреса: в API это всё, что после домена."""
    return (page_url or '').rstrip('/').rsplit('/', 1)[-1]


# Предел API — 65536 байт нагрузки (замер 2026-11-07: 65512 принято, 65541 нет).
# Берём 60000: запас на ссылки «назад/вперёд» и на состав узлов.
MAX_TELEGRAPH_PAYLOAD = 60000


# Сколько раз переразбивать весь набор, если API всё же сказал CONTENT_TOO_BIG.
MAX_TELEGRAPH_RESPLITS = 2


def telegraph_payload_size(html_content):
    """Размер нагрузки, которую реально видит API Telegraph.

    Библиотека не отправляет HTML: create_page превращает его в дерево узлов
    (html_to_nodes) и шлёт JSON'ом (json_dumps, ensure_ascii=False). Ошибка
    CONTENT_TOO_BIG считается по этой нагрузке, а не по байтам HTML — живой
    замер 2026-11-07: 65512 байт принято, 65541 отклонено (предел 64 КиБ).
    На саммари с обилием ссылок JSON примерно в 1.3 раза больше HTML, поэтому
    измерение по HTML занижает размер и часть уходит за предел незамеченной.

    Args:
        html_content: HTML уже после convert_markdown_to_html

    Returns:
        Размер JSON-нагрузки в байтах UTF-8.
    """
    try:
        nodes = html_to_nodes(html_content)
    except Exception as e:
        # Формат не по зубам парсеру библиотеки: публикация всё равно упадёт
        # в publish_to_telegraph, но делитель должен видеть «большой» размер.
        print(f"⚠️  Не удалось посчитать нагрузку Telegraph: {e}")
        return len(html_content.encode('utf-8')) * 2
    payload = json.dumps(nodes, ensure_ascii=False, separators=(',', ':'))
    return len(payload.encode('utf-8'))


# Заголовок блока тем в локальном HTML-отчёте: под ним не список-оглавление,
# а спойлеры с текстом тем (см. build_html_report_body).
HTML_REPORT_TOPICS_HEADER = '<h4>Темы по популярности</h4>'


def build_html_report_body(markdown_content):
    """Тело локального HTML-отчёта: каждая тема свёрнута под своим заголовком.

    В отличие от страницы telegra.ph (там спойлеров нет — в белом списке
    тегов API нет details/summary), файл отдаётся браузеру целиком, поэтому
    список тем заменён на <details>: на странице видны только заголовки,
    текст темы раскрывается кликом. Время первой цитаты темы переезжает из
    тела в строку заголовка, чтобы не дублироваться.

    Текст вне тем (вводная строка периода, подпись бота) остаётся обычной
    вёрсткой: до и после спойлеров соответственно.
    """
    blocks = (markdown_content or '').split('\n---\n')
    items = []  # ('text', markdown) | ('topic', markdown темы)
    for block in blocks:
        if not block.strip():
            continue
        if '💡' not in block:
            items.append(('text', block))
            continue
        pieces = re.split(r'^💡', block, flags=re.MULTILINE)
        if pieces[0].strip():
            items.append(('text', pieces[0]))
        for piece in pieces[1:]:
            items.append(('topic', '💡' + piece))

    topics_total = sum(1 for kind, _ in items if kind == 'topic')
    header_pending = topics_total >= 2  # одна тема — заголовок не нужен
    out = []
    for kind, markdown in items:
        if kind == 'text':
            html = convert_markdown_to_html(markdown.strip())
            if html.strip():
                out.append(html)
            continue

        entries = extract_toc_entries(markdown)
        title, when = entries[0] if entries else (_strip_topic_title(markdown.split('\n')[0].strip()), None)
        if header_pending:
            out.append(HTML_REPORT_TOPICS_HEADER)
            header_pending = False

        body_lines = markdown.split('\n')[1:]
        kept = [line for line in body_lines if not TOPIC_TIME_RE.match(line.strip())]
        summary = f'<b>{_escape_html_text(title)}</b>'
        if when:
            summary += f' - {when}'
        out.append(
            f'<details><summary>{summary}</summary>'
            f'<div class="spoiler-body">{convert_markdown_to_html(chr(10).join(kept).strip())}</div>'
            f'</details>'
        )
    return ''.join(out)


def source_post_allowed(post_to_source, api_errors, unpublished_parts=0):
    """Инвариант: в исходный чат — только полностью успешное саммари.

    Отчёты с ошибками API и частично/полностью неопубликованные части живут
    только в группе (RESULTS_DESTINATION). Чистая.
    """
    if not post_to_source:
        return False
    if api_errors:  # непустой список ошибок или True
        return False
    if (unpublished_parts or 0) > 0:
        return False
    return True
