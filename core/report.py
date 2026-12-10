"""Building and delivering the report (from `main.py`, step 5).

The footer/signature helpers, the HTML body and the rich-report builder, the
report file paths, the emit primitives over the publisher seam and the Telegram
delivery paths (single message, parts, files, rich). Re-exported by `main`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re

from core.errors import trim_text_for_telegram
from core.render import (HTML_REPORT_TOPICS_HEADER, TOPIC_TIME_RE,
                         _carries_window, _parse_suffixes, _split_telegram_html,
                         _strip_topic_title, _truncate_html_safe,
                         convert_markdown_to_html, extract_toc_entries)
from core.text import report_text, source_chat_greeting


def _escape_html_text(value):
    """Текст для вставки в HTML (без кавычек-атрибутов)."""
    return (value.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))


def _escape_html_attr(value):
    """Текст для вставки в HTML-атрибут: кавычка тоже экранируется.

    Имя чата приходит из Telegram как есть и может содержать «"» (а заголовок
    отчёта попадает в атрибут content тега meta) — без этого атрибут разорвётся.
    """
    return _escape_html_text(value).replace('"', '&quot;')


def build_html_report_body(markdown_content,
                           topics_header=HTML_REPORT_TOPICS_HEADER):
    """Тело локального HTML-отчёта: каждая тема свёрнута под своим заголовком.

    В отличие от страницы telegra.ph (там спойлеров нет — в белом списке
    тегов API нет details/summary), файл отдаётся браузеру целиком, поэтому
    список тем заменён на <details>: на странице видны только заголовки,
    текст темы раскрывается кликом. Заголовок спойлера — только название
    темы; строка времени остаётся в теле, над цитатами (как в rich и на
    telegra.ph).

    Текст вне тем (подпись бота) остаётся обычной вёрсткой. `topics_header`
    приходит готовым (с окном анализа, см. `topics_header_html`) и печатается
    даже при одной теме, если несёт окно.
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
    # Одна тема — заголовок не нужен; исключение — заголовок с окном анализа.
    header_pending = topics_total >= 2 or _carries_window(topics_header)
    out = []
    for kind, markdown in items:
        if kind == 'text':
            html = convert_markdown_to_html(markdown.strip())
            if html.strip():
                out.append(html)
            continue

        entries = extract_toc_entries(markdown)
        title = (entries[0][0] if entries
                 else _strip_topic_title(markdown.split('\n')[0].strip()))
        if header_pending:
            out.append(topics_header)
            header_pending = False

        body_lines = markdown.split('\n')[1:]
        summary = f'<b>{_escape_html_text(title)}</b>'
        out.append(
            f'<details><summary>{summary}</summary>'
            f'<div class="spoiler-body">{convert_markdown_to_html(chr(10).join(body_lines).strip())}</div>'
            f'</details>'
        )
    return ''.join(out)


# Подпись бота в готовых отчётах (источник: Telegram-публикация в исходный
# чат, .md-файл, .html-файл, страница telegra.ph и статистика). Ссылка ведёт
# на самого бота, а не на репозиторий.
# Это ЕДИНАЯ точка правки подписи: @username и адрес задаются здесь и
# расходятся по всем форматам. Меняете здесь — меняется везде.
# Бот сервиса (id 1000000000) — при смене BOT_API_TOKEN подпись меняется
# вместе с ним: другой токен = другой бот, и ссылка обязана вести на него.
BOT_USERNAME = "@ChatSummariBot"
BOT_LINK = "https://t.me/ChatSummariBot"

# Одна подпись — две формы, и это не косметика.
#
# Вне Telegram (@-упоминание некликабельно в .md/.html и на telegra.ph) нужна
# настоящая ссылка — её даёт `bot_footer_markdown`.
#
# В Telegram ссылка не нужна: сервер сам превращает `@username` в упоминание
# (messageEntityMention, ядро: core.telegram.org/api/entities), и в сообщении
# не остаётся ни строки `t.me/...`, ни сущности-ссылки. Это и есть причина
# отдельной формы `bot_footer_mention`: бот-ссылка в чужом чате — то, на что
# реагируют фильтры ссылок у антиспам-ботов, а упоминание — обычная речь.
#
# `telegram_signature` — единственная конверсия между формами: она применяется
# там, где отчёт уходит в Telegram (`_emit_rich`, `_send_telegram_*`,
# `build_summary_stats_message`), и больше нигде. Файлы и telegra.ph всегда
# получают `bot_footer_markdown`.
_FOOTER_LINK_MD = f"[{BOT_USERNAME}]({BOT_LINK})"

# Разделитель блоков отчёта: подпись отделяется им же (`telegram_signature`
# ищет последнее вхождение — подпись всегда закрывает текст).
_FOOTER_SEPARATOR = "\n---\n"


def bot_footer_markdown(lang: str) -> str:
    """Подпись бота для отчёта на языке самого отчёта (см. REPORT_TEXT).

    Форма со ссылкой: .md- и .html-файлы, страница telegra.ph. Пояснение при
    тексте («создано ботом») отвечает читателю, откуда взялся текст: без
    него голая ссылка на @username ничего не говорит тому, кто впервые видит
    саммари. Сам файл скачивают и читают в браузере или просмотрщике — там
    упоминание не кликабельно, поэтому ссылка обязательна.

    Пояснение — курсивом и со строчной буквы, ссылка обычным начертанием:
    подпись стоит последней и читается как сноска, а не как заголовок саммари,
    а кликабельный @username не должен сливаться с курсивом. Разметка задаётся
    здесь, а не в тексте ключа: файл, telegra.ph и Telegram получают одну и ту
    же сноску.
    """
    return (f"{_FOOTER_SEPARATOR}*{report_text(lang, 'footer')}* "
            f"{_FOOTER_LINK_MD} \n")


def bot_footer_mention(lang: str) -> str:
    """Та же подпись, но для Telegram: голый `@username`, без ссылки.

    Сервер Telegram сам создаёт упоминание из `@username` в тексте, поэтому
    кликабельность сохраняется, а URL в сообщении не появляется вовсе.
    Курсив тот же, что в файловой форме (`*…*` -> `<i>`).
    """
    return (f"{_FOOTER_SEPARATOR}*{report_text(lang, 'footer')}* "
            f"{BOT_USERNAME} \n")


def is_bot_signature(line: str) -> bool:
    """True, если строка — подпись бота (в любой из двух форм).

    Нужна тем, кто ищет подпись в готовой разметке: `build_rich_report_html`
    ставит перед ней блок статистики. Проверять только `BOT_LINK` нельзя:
    после перехода на упоминание подписи в Telegram-сообщении ссылки нет.
    """
    return bool(line) and (BOT_LINK in line or BOT_USERNAME in line)


def telegram_signature(text: str) -> str:
    """Переводит подпись отчёта в Telegram-форму (голое упоминание).

    Меняется только подпись, и только если она действительно закрывает текст:
    блок подписи всегда последний и собирается `bot_footer_markdown`. Цитата в
    статье, где случайно оказалась такая же разметка, остаётся как есть — иначе
    мы переписывали бы чужой текст.
    """
    if not text:
        return text
    index = text.rfind(_FOOTER_LINK_MD)
    if index < 0:
        return text
    tail = text[index + len(_FOOTER_LINK_MD):]
    if tail.strip():  # подпись не последний блок — это чужой текст, не подпись
        return text
    return text[:index] + BOT_USERNAME + tail


# Отчёты, которые остаются на диске: «История саммари» хранит путь к файлу,
# поэтому имя обязано быть уникальным. Уникальность держит счётчик в
# `report_path` (_2, _3), а не метка времени: имя файла человек видит в чате
# как имя документа, и дата с временем там только мешают.
REPORTS_DIR = 'html_reports'


def report_path(title, extension, directory=None) -> str:
    """Путь нового отчёта: <папка>/<заголовок>.<ext>, при совпадении _2, _3.

    `directory` нужен запасным файлам доставки: они кладутся в рабочую папку,
    а не в `html_reports` (см. `run_analysis`).
    """
    directory = REPORTS_DIR if directory is None else directory
    if directory:
        os.makedirs(directory, exist_ok=True)
    base = report_name(title)
    path = os.path.join(directory, f"{base}.{extension}") if directory \
        else f"{base}.{extension}"
    counter = 2
    while os.path.exists(path):
        path = (os.path.join(directory, f"{base}_{counter}.{extension}")
                if directory else f"{base}_{counter}.{extension}")
        counter += 1
    return path


def markdown_for_viewers(text) -> str:
    """Markdown-файл-отчёт в том виде, в каком его отрисует markdown-читалка.

    Сырое саммари написано «строка = реплика», а markdown соседние строки
    без пустой между ними склеивает в один абзац (мягкий перенос) — из-за
    этого цитаты шли сплошной простынёй, заголовок темы слипался с кратким
    описанием, строка времени становилась пунктом списка, а `---` перед
    подписью бота (сразу после последней цитаты) делала из неё заголовок
    setext. Здесь: строка времени темы выводится курсивом без маркера
    списка (как в Telegram и telegra.ph), вокруг `---` гарантируется пустая
    строка, остальные мягкие переносы становятся жёсткими (два пробела в
    конце строки). Чистая.
    """
    lines = []
    for line in (text or '').split('\n'):
        m = TOPIC_TIME_RE.match(line.strip())
        lines.append(f'*— {m.group(1)} {m.group(2)} —*' if m else line)

    spaced = []
    for i, line in enumerate(lines):
        if line.strip() == '---':
            if spaced and spaced[-1].strip():
                spaced.append('')
            spaced.append('---')
            if i + 1 < len(lines) and lines[i + 1].strip():
                spaced.append('')
            continue
        spaced.append(line)

    out = []
    for i, line in enumerate(spaced):
        nxt = spaced[i + 1] if i + 1 < len(spaced) else ''
        if line.strip() and nxt.strip():
            line = line.rstrip() + '  '
        out.append(line)
    return '\n'.join(out)


def save_markdown_report(title, content) -> str:
    """Сохраняет .md-отчёт (формат доставки md); возвращает путь к файлу."""
    path = report_path(title, 'md')
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(markdown_for_viewers(content))
    print(f"✅ MD отчет создан: {path}")
    return path


def report_name(title) -> str:
    """Имя отчёта без папки и расширения: очищенный заголовок, до 50 символов.

    Метки времени здесь нет: имя документа человек читает в чате, а дату и
    окно анализа видно внутри самого отчёта. Уникальность обеспечивает
    `report_path` счётчиком при совпадении имени. Чистая.
    """
    safe = re.sub(r'[^\w\s-]', '', title or '').strip()
    safe = re.sub(r'[\s_]+', '_', safe).strip('_')[:50]
    return safe or 'Саммари'


def stats_caption(title) -> str:
    """Строка-заголовок блока статистики: эмодзи, без жирного.

    Отличается от заголовков тем (жирные, с заглавной) и от строки времени
    темы («- *09.11 23:03* -»): тире по бокам сделало бы её похожей на время,
    поэтому метку даёт эмодзи, а сама строка идёт строчными и курсивом
    (решение владельца, 26.11.2026).
    """
    text = (title or '').strip()
    return f'📊 {text}' if text else ''


def build_rich_stats_html(stats_lines, title) -> str:
    """Спойлер со статистикой чата — внизу rich-страницы.

    Цифры уже посчитаны вызывателем и приходят готовыми строками на языке чата
    (см. `run_analysis`). Каждая строка — отдельный абзац; экранируем, потому
    что в подписи модели и времени может встретиться `<` или `&`. Пустой
    список — пустая строка: спойлер без содержимого не нужен.

    Заголовок спойлера — курсив с эмодзи (см. `stats_caption`), без жирного:
    заголовки тем и название саммари жирные, и свёрнутая строка статистики не
    должна читаться как ещё одна тема.
    """
    lines = [line for line in (stats_lines or []) if line and line.strip()]
    if not lines:
        return ''
    body = '\n'.join(f'<p>{_escape_html_text(line)}</p>' for line in lines)
    caption = stats_caption(title)
    return (f'<details><summary><i>{_escape_html_text(caption)}</i></summary>\n'
            f'{body}\n</details>')


def build_rich_report_html(markdown_content, stats_html='',
                           topics_header=HTML_REPORT_TOPICS_HEADER) -> str:
    """HTML для rich-сообщения: каждая тема свёрнута под своим заголовком.

    Та же структура, что в HTML-отчёте (<details>/<summary>), но теги только
    из белого списка rich-сообщений Bot API: <details>, <summary>, <h1..h6>,
    <p>, <ul>/<li>, <b>/<i>, <a>, <br>. Обёртка <div> отчёта здесь
    недопустима, поэтому тело темы идёт в <details> напрямую. Каждый блок —
    отдельная строка: publisher режет длинный текст по строкам, и части
    остаются корректной вёрсткой.

    В отличие от HTML-отчёта, строка времени темы (`- *09.11 23:03* -`)
    остаётся в теле, над цитатами: так же выглядят telegra.ph и обычный
    текст, а заголовок темы — только её название, без времени.

    Перед списком тем идёт заголовок «Темы по популярности» (тот же
    HTML_REPORT_TOPICS_HEADER, что в файловом отчёте) и только если тем две
    и больше: одна тема в заголовке не нуждается. `topics_header` приходит
    готовым (с окном анализа — см. `topics_header_html`) и печатается даже при
    одной теме, если несёт окно.

    `stats_html` — готовый спойлер со статистикой (см. build_rich_stats_html).
    Он идёт последним блоком тела, но перед подписью бота: сноска закрывает
    саммари во всех форматах, поэтому цифры встают перед ней.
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
    # Одна тема — заголовок не нужен; исключение — заголовок с окном анализа:
    # тогда он единственное место, где окно видно.
    header_pending = topics_total >= 2 or _carries_window(topics_header)
    out = []
    for kind, markdown in items:
        body_md = markdown.strip()
        if kind == 'topic':
            entries = extract_toc_entries(markdown)
            title = entries[0][0] if entries else _strip_topic_title(
                markdown.split('\n')[0].strip())
            # Тело темы — всё, кроме строки-заголовка (она уходит в
            # <summary>); строка времени остаётся над цитатами.
            body_md = '\n'.join(markdown.split('\n')[1:]).strip()
            summary = f'<b>{_escape_html_text(title)}</b>'
        body = _rich_html(convert_markdown_to_html(body_md))
        if not body.strip():
            continue
        if kind == 'topic':
            if header_pending:
                out.append(topics_header)
                header_pending = False
            out.append(f'<details><summary>{summary}</summary>{body}</details>')
        else:
            out.append(body.strip())
    if stats_html:
        # Цифры идут последним блоком тела, но перед подписью бота: сноска
        # закрывает саммари в любой сборке.
        position = (len(out) - 1 if out and is_bot_signature(out[-1])
                    else len(out))
        out.insert(position, stats_html)
    return '\n'.join(out)


def _rich_html(html: str) -> str:
    """Приводит вывод конвертера к тегам, которые принимает rich-сообщение.

    Разрыв строки внутри абзаца становится границей абзаца: каждая строка
    сообщения читается отдельным блоком, а не плотным списком через `<br>`.
    Это выбор вида (владелец попросил строки между абзацами), а не обход
    ограничения: `<br>` внутри `<p>` сервер разбирает и текст не теряет —
    проверено 13.11.2026 на `<p>до<br>после</p>` (вернулось всё).
    """
    def split_lines(match):
        return re.sub(r"<br\s*/?>", "</p>\n<p>", match.group(0))

    html = re.sub(r"<p[^>]*>.*?</p>", split_lines, html, flags=re.S)
    return html.replace('<hr>', '<hr/>').replace('<hr />', '<hr/>')


def create_html_report(title, content, author_name="Chat Summary",
                       topics_header=HTML_REPORT_TOPICS_HEADER):
    """
    Создает локальный HTML отчет со стилями в духе Telegraph
    
    Args:
        title: Заголовок отчета
        content: Содержимое отчета (Markdown текст)
        author_name: Имя автора (опционально)
    
    Returns:
        Путь к созданному HTML файлу или None при ошибке
    """
    try:
        # Создаем папку для HTML отчетов, если её нет
        reports_dir = REPORTS_DIR
        if not os.path.exists(reports_dir):
            os.makedirs(reports_dir)
            print(f"📁 Создана папка {reports_dir}/")
        
        # Тело отчёта: темы свёрнуты под спойлерами, обычная вёрстка — для
        # текста вне тем (вводная строка периода, подпись бота).
        html_body = build_html_report_body(content, topics_header)
        
        # Имя чата и подпись автора приходят из Telegram как есть: заголовок
        # экранируется как текст, автор — как значение атрибута, иначе «<» или
        # «"» в названии чата ломают вёрстку отчёта.
        page_title = _escape_html_text(title or '')
        page_author = _escape_html_attr(author_name or '')
        
        # Создаем полноценный HTML документ со стилями в стиле Telegraph
        html_template = f'''<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="author" content="{page_author}">
    <title>{page_title}</title>
    <style>
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}
        
        body {{
            font-family: 'Georgia', 'Times New Roman', serif;
            font-size: 18px;
            line-height: 1.6;
            color: #222;
            background-color: #f4f4f4;
            padding: 20px;
        }}
        
        .container {{
            max-width: 680px;
            margin: 0 auto;
            background-color: #fff;
            padding: 40px 50px;
            box-shadow: 0 1px 3px rgba(0,0,0,0.1);
        }}
        
        h1 {{
            font-size: 32px;
            font-weight: bold;
            margin-bottom: 30px;
            line-height: 1.3;
        }}
        
        h3 {{
            font-size: 22px;
            font-weight: bold;
            margin-top: 30px;
            margin-bottom: 15px;
            line-height: 1.3;
        }}
        
        h4 {{
            font-size: 20px;
            font-weight: bold;
            margin-top: 30px;
            margin-bottom: 15px;
            line-height: 1.3;
        }}
        
        /* Спойлер темы: виден только заголовок, текст раскрывается кликом */
        details {{
            border-bottom: 1px solid #eee;
        }}
        
        details:first-of-type {{
            border-top: 1px solid #eee;
        }}
        
        summary {{
            cursor: pointer;
            padding: 12px 0;
            font-size: 20px;
            line-height: 1.3;
            list-style: none;
        }}
        
        summary::-webkit-details-marker {{
            display: none;
        }}
        
        summary::before {{
            content: '▸';
            display: inline-block;
            width: 22px;
            color: #999;
        }}
        
        details[open] summary::before {{
            content: '▾';
        }}
        
        summary:hover {{
            color: #3390ec;
        }}
        
        .spoiler-body {{
            padding: 0 0 15px 22px;
        }}
        
        p {{
            margin-bottom: 15px;
        }}
        
        a {{
            color: #3390ec;
            text-decoration: none;
        }}
        
        a:hover {{
            text-decoration: underline;
        }}
        
        b, strong {{
            font-weight: bold;
        }}
        
        i, em {{
            font-style: italic;
        }}
        
        ul {{
            margin-left: 20px;
            margin-bottom: 15px;
        }}
        
        li {{
            margin-bottom: 8px;
        }}
        
        hr {{
            border: none;
            border-top: 1px solid #ddd;
            margin: 30px 0;
        }}
        
        .footer {{
            margin-top: 40px;
            padding-top: 20px;
            border-top: 1px solid #eee;
            font-size: 14px;
            color: #888;
            text-align: center;
        }}
        
        @media (max-width: 768px) {{
            body {{
                padding: 10px;
            }}
            
            .container {{
                padding: 25px 20px;
            }}
            
            h1 {{
                font-size: 26px;
            }}
            
            h3 {{
                font-size: 20px;
            }}
            
            body {{
                font-size: 16px;
            }}
        }}
        
        /* Темная тема - автоматически применяется если в системе включен темный режим */
        @media (prefers-color-scheme: dark) {{
            body {{
                color: #e4e4e4;
                background-color: #1a1a1a;
            }}
            
            .container {{
                background-color: #2d2d2d;
                box-shadow: 0 1px 3px rgba(0,0,0,0.3);
            }}
            
            a {{
                color: #6ab7ff;
            }}
            
            hr {{
                border-top: 1px solid #444;
            }}
            
            details, details:first-of-type {{
                border-color: #3a3a3a;
            }}
            
            summary::before {{
                color: #777;
            }}
            
            .footer {{
                border-top: 1px solid #3a3a3a;
                color: #999;
            }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>{page_title}</h1>
        {html_body}
    </div>
</body>
</html>'''
        
        # Имя файла: короткая метка времени + счётчик при совпадении минуты
        filename = report_path(title, 'html')
        
        # Сохраняем файл
        with open(filename, 'w', encoding='utf-8') as f:
            f.write(html_template)
        
        print(f"✅ HTML отчет создан: {filename}")
        return filename
        
    except Exception as e:
        print(f"❌ Ошибка при создании HTML отчета: {e}")
        import traceback
        traceback.print_exc()
        return None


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


async def _emit(core, publisher, destination, text, *, parse_mode="html", reply_to=None,
                reply_markup=None):
    """Единая точка отправки текста из run_analysis (additive delivery seam).

    publisher=None — прежнее поведение: Telethon-клиент шлёт в destination.
    publisher — duck-typed объект Bot API (send_text). Ничего в core не меняет,
    пока не передан. `reply_markup` (inline-клавиатура бота) отдаётся дальше
    только publisher-у: у Telethon-клиента понятия кнопок нет.
    """
    if publisher is not None:
        await publisher.send_text(text, parse_mode=parse_mode,
                                  reply_markup=reply_markup)
    else:
        await core.telegram_client.send_message(
            destination, text, parse_mode=parse_mode, reply_to=reply_to)


async def _emit_file(core, publisher, destination, path, *, caption=None, reply_to=None,
                     reply_markup=None):
    """Единая точка отправки файла из run_analysis (см. _emit)."""
    if publisher is not None:
        await publisher.send_document(path, caption=caption,
                                      reply_markup=reply_markup)
    else:
        await core.telegram_client.send_file(
            destination, path, caption=caption, reply_to=reply_to)


async def _emit_rich(core, publisher, text, destination, label=None, reply_markup=None,
                      part_label=None, stats_lines=None, stats_title='',
                      topics_header=HTML_REPORT_TOPICS_HEADER):
    """Текст саммари как rich message (Bot API 10.2+); fallback — обычный текст.

    Вёрстка — как в HTML-отчёте: каждая тема свёрнута в <details>. `label` —
    название саммари (например, «Саммари чата «Чат»»): с ним publisher
    прячет всё сообщение под общий спойлер, и в чате виден один заголовок.
    Если метод недоступен клиенту или API — отправляем саммари обычным текстом.
    `reply_markup` садится на последнюю часть (см. BotApiPublisher.send_rich).

    `stats_lines` — строки статистики чата (уже на языке чата, см.
    `run_analysis`): в rich-виде они уходят нижним спойлером в личку
    (build_rich_stats_html), а при сбое rich — обычным текстом под саммари,
    чтобы цифры не пропали. В исходный чат этот блок не попадает: копия для
    чата собирается из тела БЕЗ статистики (`source_html`), поэтому ни
    публикация, ни «Отправить в чат» её не несут (решение 26.11.2026).
    """
    if publisher is not None and hasattr(publisher, 'send_rich'):
        body = telegram_signature(text)
        stats_html = build_rich_stats_html(stats_lines, stats_title)
        try:
            await publisher.send_rich(
                build_rich_report_html(body, stats_html, topics_header),
                # Копия для чужого чата: то же тело без служебного блока.
                source_html=(build_rich_report_html(body, '', topics_header)
                             if stats_html else None),
                label=label, part_label=part_label, reply_markup=reply_markup)
            return
        except Exception as exc:
            print(f"⚠️  Rich-сообщение не ушло ({type(exc).__name__}), "
                  f"отправляю обычным текстом")
            # До сбоя часть rich-сообщений могла уйти: в исходный чат их
            # публиковать нельзя — там окажется обрывок саммари, поэтому
            # «публиковать в исходном чате» использует .md-отчёт.
            if hasattr(publisher, 'rich_parts'):
                publisher.rich_parts = []
            # Одиночная копия для чата живёт по тому же правилу: она собрана из
            # тех же частей, и после сбоя публиковать её нельзя.
            if hasattr(publisher, 'rich_source'):
                publisher.rich_source = None
    fallback = convert_markdown_to_html(
        telegram_signature(text), for_telegram=True)
    # Статистика в обычном тексте: спойлер здесь не раскроется, поэтому те же
    # строки идут абзацем под саммари. Текст уходит в личку владельцу; в
    # исходный чат он не публикуется (после сбоя rich публикация берёт .md).
    plain_stats = [line for line in (stats_lines or []) if line and line.strip()]
    if plain_stats:
        caption = stats_caption(stats_title)
        fallback += ('\n\n<i>' + _escape_html_text(caption) + '</i>\n'
                     + '\n'.join(_escape_html_text(line)
                                 for line in plain_stats))
    await _emit(core, publisher, destination, fallback, reply_markup=reply_markup)


def inject_topics_header(content: str, header_text: str) -> str:
    """Ставит строку-заголовок раздела тем перед первым топиком (markdown).

    Нужна форматам, у которых нет сборщика разметки: .md-файл — это текст, а
    заголовок (вместе с окном анализа) рисуют `build_*` только для rich, .html
    и telegra.ph. Пустой `header_text` — текст не меняется. Чистая.
    """
    if not header_text:
        return content
    lines = (content or '').split('\n')
    for index, line in enumerate(lines):
        if line.lstrip().startswith('💡'):
            lines.insert(index, f'#### {header_text}\n')
            break
    return '\n'.join(lines)


async def deliver_report(core, delivery, publisher, title, content, stats_message,
                         destination, post_to_source=False, reply_markup=None,
                         part_label=None, rich_stats=None,
                         topics_header=HTML_REPORT_TOPICS_HEADER,
                         plain_topics_header=''):
    """Отдаёт готовое саммари способом, отличным от telegra.ph.

    md / html — файл отчёта (остаётся на диске: «История саммари» хранит путь
    к нему и умеет отправить его повторно); rich — текст прямо в чате, а на
    диске для истории остаётся HTML-копия отчёта.
    `post_to_source` (для rich) дополнительно готовит .md-отчёт — запасной путь
    для публикации в исходном чате, если rich-сообщения от пользовательского
    аккаунта не пройдут (нужен Premium); файл создаём только когда публикация
    действительно нужна.
    `reply_markup` — кнопки бота под готовым саммари: их несёт само сообщение
    с отчётом (последняя часть rich или файл).
    У md / html статистика уходит отдельным сообщением, как и при публикации в
    Telegraph. У rich цифры прячутся в нижний спойлер страницы, а отдельным
    сообщением идут только предупреждения (`rich_stats['warnings']`): под
    двумя спойлерами (саммари + статистика) их никто не увидит.
    `rich_stats` — {'lines': [...], 'title': '...', 'warnings': '...'} на языке
    чата; None — статистики нет.
    """
    if delivery in ('md', 'html'):
        # .md — текст без сборщика разметки: заголовок разделов (с окном
        # анализа) вставляем в сам текст; .html собирает build_html_report_body.
        if delivery == 'md':
            content = inject_topics_header(content, plain_topics_header)
        path = (save_markdown_report(title, content) if delivery == 'md'
                else create_html_report(title, content,
                                        topics_header=topics_header))
        await _emit(core, publisher, destination, stats_message)
        if path:
            await _emit_file(core, publisher, destination, path, caption=f"📄 {title}",
                             reply_markup=reply_markup)
        else:
            await _emit(core, publisher, destination,
                        "⚠️ Не удалось сохранить файл отчёта.")
        return
    rich_stats = rich_stats or {}
    if rich_stats.get('warnings'):
        await _emit(core, publisher, destination, rich_stats['warnings'])
    await _emit_rich(core, publisher, content, destination, label=title,
                     reply_markup=reply_markup, part_label=part_label,
                     stats_lines=rich_stats.get('lines'),
                     stats_title=rich_stats.get('title', ''),
                     topics_header=rich_stats.get(
                         'topics_header', HTML_REPORT_TOPICS_HEADER))
    # «📣 Публиковать в исходном чате» у rich публикует сами rich-сообщения
    # (runner берёт их из publisher.rich_parts и постит от читательского
    # аккаунта). Файл нужен как запасной путь: пользовательский аккаунт может
    # быть не Premium, и тогда сервер откажет — в чат уйдёт .md-отчёт.
    # Готовим его только когда публикация включена: копия для истории ниже
    # создаётся всегда.
    if post_to_source:
        try:
            md_path = save_markdown_report(
                title, inject_topics_header(content, plain_topics_header))
        except Exception as exc:
            print(f"⚠️  Не удалось сохранить .md-отчёт: {type(exc).__name__}")
        else:
            if hasattr(publisher, 'note_source_file'):
                publisher.note_source_file(md_path)
    # Текст уже в чате, но отчёт остаётся на диске: «История саммари» хранит
    # путь к нему и может отдать его повторно (в чат копию не отправляем).
    # Копия — HTML-файл: он открывается браузером без markdown-читалки и
    # рисует вёрстку (спойлеры тем, переносы строк) сам.
    try:
        saved = create_html_report(title, content, topics_header=topics_header)
    except Exception as exc:
        print(f"⚠️  Не удалось сохранить копию отчёта: {type(exc).__name__}")
        return
    if saved and hasattr(publisher, 'note_file'):
        publisher.note_file(saved)


async def send_summary_message(core, telegram_client, text, topic_id, post_to_source=False,
                               source_chat_id=None, publisher=None, reply_markup=None,
                               lang='ru'):
    """
    Отправляет итоговое сообщение в RESULTS_DESTINATION и (опционально) в исходный чат.
    
    Args:
        telegram_client: Клиент Telethon
        text: Готовый текст сообщения (HTML)
        topic_id: ID темы для ответа в RESULTS_DESTINATION
        post_to_source: дублировать ли сообщение в исходный чат
        source_chat_id: ID исходного чата (используется при post_to_source=True)
        publisher: Bot API publisher (seam). Если задан — шлём в его DM и
            не дублируем в исходный чат (в bot-UI stage 1 опция не выставляется).
        reply_markup: кнопки бота под итоговым сообщением (только для publisher).
        lang: язык чата — приветствие в исходном чате идёт на нём
            (см. detect_chat_lang), а не на языке интерфейса заказчика.
    """
    if publisher is not None:
        await publisher.send_text(text, reply_markup=reply_markup)
        return

    await telegram_client.send_message(
        core.results_destination,
        text,
        parse_mode='html',
        reply_to=topic_id
    )

    if post_to_source and source_chat_id is not None:
        try:
            await telegram_client.send_message(
                source_chat_id,
                f"{source_chat_greeting(lang)}\n{text}",
                parse_mode='html'
            )
        except Exception as e:
            print(f"⚠️  Не удалось отправить результат в исходный чат: {e}")


def build_summary_stats_message(stats_message, header=""):
    """Добавляет заголовок, подпись бота и обрезает итоговое сообщение.

    Сообщение всегда уходит в Telegram, поэтому подпись — в форме упоминания
    (см. `bot_footer_mention`): исходный чат при публикации берёт rich-части, а
    не это сообщение, но лишняя ссылка в статистике не нужна и там.
    """
    if not stats_message.endswith('\n'):
        stats_message += '\n'
    body = (f'<i>{stats_message}'
            f'{BOT_USERNAME}</i>')
    return trim_text_for_telegram(header + body)


async def _send_telegram_summary_parts(core, chat_name, chat_id, topic_id, parts, bot_footer, post_to_source, publisher=None):
    for part_idx, (_, part_content, _, _) in enumerate(parts, 1):
        part_html = convert_markdown_to_html(
            telegram_signature(part_content + bot_footer),
            for_telegram=True)
        header = f"📄 <b>Саммари чата «{chat_name}»</b> — Часть {part_idx}\n"
        full = header + part_html
        if len(full) > 4000:
            chunks = _split_telegram_html(part_html, len(header), limit=4000)
            for ci, ch in enumerate(chunks, 1):
                ch_header = header if ci == 1 else f"📄 <b>Саммари чата «{chat_name}»</b> — Часть {part_idx} ({ci}/{len(chunks)})\n"
                msg = ch_header + ch
                if len(msg) > 4000:
                    msg = ch_header + _truncate_html_safe(ch, limit=4000 - len(ch_header))
                await _emit(core, publisher, core.results_destination, msg, reply_to=topic_id)
                if post_to_source and publisher is None:
                    try:
                        await core.telegram_client.send_message(chat_id, f"{source_chat_greeting()}\n{msg}", parse_mode='html')
                    except Exception as e:
                        print(f"⚠️  Не удалось отправить в исходный чат: {e}")
                if ci < len(chunks) or part_idx < len(parts):
                    await asyncio.sleep(1)
        else:
            await _emit(core, publisher, core.results_destination, full, reply_to=topic_id)
            if post_to_source and publisher is None:
                try:
                    await core.telegram_client.send_message(chat_id, f"{source_chat_greeting()}\n{full}", parse_mode='html')
                except Exception as e:
                    print(f"⚠️  Не удалось отправить в исходный чат: {e}")
            if part_idx < len(parts):
                await asyncio.sleep(1)
        print(f"   ✅ Часть {part_idx} отправлена как Telegram-сообщение")


async def _send_telegram_single(core, chat_name, chat_id, topic_id, full_content, post_to_source, publisher=None):
    content_html = convert_markdown_to_html(
        telegram_signature(full_content), for_telegram=True)
    header = f"📄 <b>Саммари чата «{chat_name}»</b>\n"
    full = header + content_html
    if len(full) <= 4000:
        await _emit(core, publisher, core.results_destination, full, reply_to=topic_id)
        if post_to_source and publisher is None:
            try:
                await core.telegram_client.send_message(chat_id, f"{source_chat_greeting()}\n{full}", parse_mode='html')
            except Exception as e:
                print(f"⚠️  Не удалось отправить в исходный чат: {e}")
        print("✅ Саммари отправлено как Telegram-сообщение")
        return
    chunks = _split_telegram_html(content_html, len(header), limit=4000)
    for ci, ch in enumerate(chunks, 1):
        ch_header = header if ci == 1 else f"📄 <b>Саммари чата «{chat_name}»</b> (продолжение {ci}/{len(chunks)})\n"
        msg = ch_header + ch
        if len(msg) > 4000:
            msg = ch_header + _truncate_html_safe(ch, limit=4000 - len(ch_header))
        await _emit(core, publisher, core.results_destination, msg, reply_to=topic_id)
        if post_to_source and publisher is None:
            try:
                await core.telegram_client.send_message(chat_id, f"{source_chat_greeting()}\n{msg}", parse_mode='html')
            except Exception as e:
                print(f"⚠️  Не удалось отправить в исходный чат: {e}")
        if ci < len(chunks):
            await asyncio.sleep(1)
    print(f"✅ Саммари отправлено как Telegram-сообщение ({len(chunks)} частей)")
