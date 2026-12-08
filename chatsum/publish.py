"""Telegraph/HTML publishing and Telegram delivery (network + files).

Telegram client and destination chat are passed explicitly by wrappers
in main.py; no module-level process state.
"""
import asyncio
import json
import os
import re
from datetime import datetime

from telegraph import Telegraph
from telegraph.exceptions import RetryAfterError

from .constants import MSK
from .publish_format import (
    _split_telegram_html,
    _truncate_html_safe,
    build_html_report_body,
    convert_markdown_to_html,
    telegraph_path,
    telegraph_payload_size,
)
from .textutil import source_chat_greeting, trim_text_for_telegram


def save_analysis(messages_data, summary):
    """Сохраняет результаты анализа в JSON файл
    
    Returns:
        str: Имя созданного файла или None в случае ошибки
    """
    result = {
        'timestamp': datetime.now(MSK).isoformat(),
        'messages_count': len(messages_data),
        'messages': messages_data,
        'summary': summary
    }
    
    filename = f"analysis_{datetime.now(MSK).strftime('%Y%m%d_%H%M%S')}.json"
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print(f"💾 Результаты сохранены в {filename}")
        return filename
    except Exception as e:
        print(f"❌ Ошибка сохранения анализа: {e}")
        return None


async def create_telegraph_account(author_name="ChatSumBot"):
    """
    Создает аккаунт Telegraph для переиспользования при множественных публикациях.
    Это позволяет избежать превышения лимитов API при создании нескольких статей.
    
    Args:
        author_name: Имя автора для аккаунта
    
    Returns:
        Экземпляр Telegraph с access_token или None при ошибке
    """
    try:
        telegraph = Telegraph()
        account = await asyncio.to_thread(telegraph.create_account, short_name=author_name)
        telegraph_client = Telegraph(access_token=account['access_token'])
        print(f"✅ Telegraph аккаунт создан: {author_name}")
        return telegraph_client
    except Exception as e:
        print(f"❌ Ошибка создания аккаунта Telegraph: {e}")
        import traceback
        traceback.print_exc()
        return None


async def edit_telegraph_page(page_url, title, content, author_name="ChatSumBot",
                              telegraph_client=None, max_retries=3):
    """Правит содержимое уже опубликованной страницы.

    Нужно для ссылки «вперёд»: адрес следующей части появляется только после
    её публикации. Правка доступна лишь аккаунту-автору, поэтому клиент
    обязателен — тот же, что создавал страницу.

    Returns:
        True — страница обновлена, False — правка не удалась.
    """
    path = telegraph_path(page_url)
    if not path or telegraph_client is None:
        print(f"⚠️  Некуда/нечем править страницу: {page_url}")
        return False

    retry_count = 0
    base_delay = 3
    while retry_count <= max_retries:
        try:
            html_content = convert_markdown_to_html(content)
            await asyncio.to_thread(
                telegraph_client.edit_page,
                path=path,
                title=title,
                html_content=html_content,
                author_name=author_name
            )
            return True
        except RetryAfterError:
            retry_count += 1
            if retry_count > max_retries:
                print(f"❌ Превышено количество попыток ({max_retries}) при правке {page_url}")
                return False
            wait_time = base_delay * retry_count
            print(f"⚠️  Flood control на правке. Попытка {retry_count}/{max_retries}. "
                  f"Ожидание {wait_time} сек...")
            await asyncio.sleep(wait_time)
        except Exception as e:
            print(f"⚠️  Не удалось обновить страницу {page_url}: {e}")
            return False

    return False


class TelegraphContentTooBig(Exception):
    """API отверг страницу по размеру (CONTENT_TOO_BIG)."""


async def publish_to_telegraph(title, content, author_name="Chat Filter Bot", telegraph_client=None,
                               max_retries=3, raise_too_big=False):
    """
    Публикует статью в Telegraph с обработкой ограничений частоты запросов (flood control).
    
    Args:
        title: Заголовок статьи
        content: Содержимое статьи (Markdown текст)
        author_name: Имя автора (опционально)
        telegraph_client: Существующий клиент Telegraph (для переиспользования аккаунта)
        max_retries: Максимальное количество попыток при flood control (по умолчанию 3)
        raise_too_big: при CONTENT_TOO_BIG бросить TelegraphContentTooBig вместо None —
            вызывающий код умеет переразбить набор частей и повторить
    
    Returns:
        URL опубликованной статьи или None при ошибке
    """
    retry_count = 0
    base_delay = 3  # Базовая задержка из сообщения об ошибке Telegraph
    html_content = ''
    
    while retry_count <= max_retries:
        try:
            # Если клиент не передан, создаем новый аккаунт (старое поведение)
            if telegraph_client is None:
                telegraph = Telegraph()
                account = await asyncio.to_thread(telegraph.create_account, short_name=author_name)
                telegraph = Telegraph(access_token=account['access_token'])
            else:
                telegraph = telegraph_client
            
            # Конвертируем Markdown в HTML (используем общую функцию)
            html_content = convert_markdown_to_html(content)
            
            # Публикуем статью
            response = await asyncio.to_thread(
                telegraph.create_page,
                title=title,
                html_content=html_content,
                author_name=author_name
            )
            
            if response and 'url' in response:
                article_url = response['url']
                print(f"✅ Статья опубликована в Telegraph: {article_url}")
                return article_url
            else:
                print(f"❌ Ошибка при публикации в Telegraph: {response}")
                return None
        
        except RetryAfterError as e:
            retry_count += 1
            if retry_count > max_retries:
                print(f"❌ Превышено количество попыток ({max_retries}) при публикации в Telegraph")
                return None
            
            # Экспоненциальная задержка: 3s, 6s, 9s...
            wait_time = base_delay * retry_count
            print(f"⚠️  Flood control. Попытка {retry_count}/{max_retries}. Ожидание {wait_time} сек...")
            await asyncio.sleep(wait_time)
            
        except Exception as e:
            error_str = str(e)
            print(f"❌ Ошибка при публикации в Telegraph: {error_str}")
            if 'CONTENT_TOO_BIG' in error_str:
                html_size = len(html_content.encode('utf-8'))
                payload_size = telegraph_payload_size(html_content)
                print(f"   📏 HTML: {html_size} байт, нагрузка API: {payload_size} байт "
                      f"(лимит 65536 = 64 КиБ)")
                if raise_too_big:
                    raise TelegraphContentTooBig(error_str) from e
            import traceback
            traceback.print_exc()
            return None
    
    # Если все попытки исчерпаны
    return None


def create_html_report(title, content, author_name="Chat Filter Bot"):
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
        reports_dir = 'html_reports'
        if not os.path.exists(reports_dir):
            os.makedirs(reports_dir)
            print(f"📁 Создана папка {reports_dir}/")
        
        # Тело отчёта: темы свёрнуты под спойлерами, обычная вёрстка — для
        # текста вне тем (вводная строка периода, подпись бота).
        html_body = build_html_report_body(content)
        
        # Создаем полноценный HTML документ со стилями в стиле Telegraph
        html_template = f'''<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="author" content="{author_name}">
    <title>{title}</title>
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
        <h1>{title}</h1>
        {html_body}
        <div class="footer">
            Создано {datetime.now(MSK).strftime('%d.%m.%Y %H:%M')}
        </div>
    </div>
</body>
</html>'''
        
        # Генерируем имя файла
        timestamp = datetime.now(MSK).strftime('%Y%m%d_%H%M%S')
        safe_title = re.sub(r'[^\w\s-]', '', title).strip().replace(' ', '_')[:50]
        filename = f"{reports_dir}/{safe_title}_{timestamp}.html"
        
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


async def send_summary_message(telegram_client, text, topic_id, post_to_source=False, source_chat_id=None,
                          results_destination='me'):
    """
    Отправляет итоговое сообщение в results_destination и (опционально) в исходный чат.
    
    Args:
        telegram_client: Клиент Telethon
        text: Готовый текст сообщения (HTML)
        topic_id: ID темы для ответа в results_destination
        post_to_source: дублировать ли сообщение в исходный чат
        source_chat_id: ID исходного чата (используется при post_to_source=True)
    """
    await telegram_client.send_message(
        results_destination,
        text,
        parse_mode='html',
        reply_to=topic_id
    )

    if post_to_source and source_chat_id is not None:
        try:
            await telegram_client.send_message(
                source_chat_id,
                f"{source_chat_greeting()}\n{text}",
                parse_mode='html'
            )
        except Exception as e:
            print(f"⚠️  Не удалось отправить результат в исходный чат: {e}")


def build_summary_stats_message(stats_message, header=""):
    """Добавляет заголовок, подпись бота и обрезает итоговое сообщение."""
    if not stats_message.endswith('\n'):
        stats_message += '\n'
    body = f"<i>{stats_message}created by <a href=\"https://github.com/Hohlas/ChatSum\">ChatSumBot</a></i>"
    return trim_text_for_telegram(header + body)


async def _send_telegram_summary_parts(client, results_destination, chat_name, chat_id, topic_id, parts, bot_footer,
                                        post_to_source):
    for part_idx, (_, part_content, _, _) in enumerate(parts, 1):
        part_html = convert_markdown_to_html(part_content + bot_footer, for_telegram=True)
        header = f"📄 <b>Саммари чата: «{chat_name}»</b> — Часть {part_idx}\n"
        full = header + part_html
        if len(full) > 4000:
            chunks = _split_telegram_html(part_html, len(header), limit=4000)
            for ci, ch in enumerate(chunks, 1):
                ch_header = header if ci == 1 else f"📄 <b>Саммари чата: «{chat_name}»</b> — Часть {part_idx} ({ci}/{len(chunks)})\n"
                msg = ch_header + ch
                if len(msg) > 4000:
                    msg = ch_header + _truncate_html_safe(ch, limit=4000 - len(ch_header))
                await client.send_message(results_destination, msg, parse_mode='html', reply_to=topic_id)
                if post_to_source:
                    try:
                        await client.send_message(chat_id, f"{source_chat_greeting()}\n{msg}", parse_mode='html')
                    except Exception as e:
                        print(f"⚠️  Не удалось отправить в исходный чат: {e}")
                if ci < len(chunks) or part_idx < len(parts):
                    await asyncio.sleep(1)
        else:
            await client.send_message(results_destination, full, parse_mode='html', reply_to=topic_id)
            if post_to_source:
                try:
                    await client.send_message(chat_id, f"{source_chat_greeting()}\n{full}", parse_mode='html')
                except Exception as e:
                    print(f"⚠️  Не удалось отправить в исходный чат: {e}")
            if part_idx < len(parts):
                await asyncio.sleep(1)
        print(f"   ✅ Часть {part_idx} отправлена как Telegram-сообщение")


async def _send_telegram_single(client, results_destination, chat_name, chat_id, topic_id, full_content,
                                post_to_source):
    content_html = convert_markdown_to_html(full_content, for_telegram=True)
    header = f"📄 <b>Саммари чата: «{chat_name}»</b>\n"
    full = header + content_html
    if len(full) <= 4000:
        await client.send_message(results_destination, full, parse_mode='html', reply_to=topic_id)
        if post_to_source:
            try:
                await client.send_message(chat_id, f"{source_chat_greeting()}\n{full}", parse_mode='html')
            except Exception as e:
                print(f"⚠️  Не удалось отправить в исходный чат: {e}")
        print("✅ Саммари отправлено как Telegram-сообщение")
        return
    chunks = _split_telegram_html(content_html, len(header), limit=4000)
    for ci, ch in enumerate(chunks, 1):
        ch_header = header if ci == 1 else f"📄 <b>Саммари чата: «{chat_name}»</b> (продолжение {ci}/{len(chunks)})\n"
        msg = ch_header + ch
        if len(msg) > 4000:
            msg = ch_header + _truncate_html_safe(ch, limit=4000 - len(ch_header))
        await client.send_message(results_destination, msg, parse_mode='html', reply_to=topic_id)
        if post_to_source:
            try:
                await client.send_message(chat_id, f"{source_chat_greeting()}\n{msg}", parse_mode='html')
            except Exception as e:
                print(f"⚠️  Не удалось отправить в исходный чат: {e}")
        if ci < len(chunks):
            await asyncio.sleep(1)
    print(f"✅ Саммари отправлено как Telegram-сообщение ({len(chunks)} частей)")
