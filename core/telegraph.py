"""Telegraph publishing (from `main.py`, step 5).

Creating the account, building one part's page, editing and measuring pages and
publishing the report to Telegraph. Re-exported by `main`, so callers unchanged.
"""

from __future__ import annotations

import asyncio
import json

from telegraph import Telegraph
from telegraph.exceptions import RetryAfterError
from telegraph.utils import html_to_nodes

from core.render import HTML_REPORT_TOPICS_HEADER, convert_markdown_to_html


async def create_telegraph_account(author_name="Chat Summary"):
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


async def edit_telegraph_page(page_url, title, content, author_name="Chat Summary",
                              telegraph_client=None, max_retries=3,
                              topics_header=HTML_REPORT_TOPICS_HEADER):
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
            html_content = convert_markdown_to_html(content, False, topics_header)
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


async def publish_to_telegraph(title, content, author_name="Chat Summary", telegraph_client=None,
                               max_retries=3, raise_too_big=False,
                               topics_header=HTML_REPORT_TOPICS_HEADER):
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
            html_content = convert_markdown_to_html(content, False, topics_header)
            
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
