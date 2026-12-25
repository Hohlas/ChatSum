"""Message collection and noise filtering (from `main.py`, step 5).

Reading a period from Telegram (the reader seam), the forum-topic helpers and
the pure noise/sender/filter logic. Re-exported by `main`, so callers are
unchanged.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone


# Конфигурация фильтрации сообщений
MIN_MESSAGE_LENGTH = 3  # Минимальная длина сообщения (символов)
NOISE_PATTERNS = [
    r'^[\+\-\*]+$',  # +, -, *, ++, --
    r'^(ок|ok|лол|lol|хаха|haha|да|yes|нет|no)$',  # Односложные ответы
    r'^[\.\!\?]+$',  # Только знаки препинания
    r'^[👍👎👌✅❌🔥💪🎉😂😅]+$',  # Только эмодзи
]


def is_noise_message(text):
    """
    Проверяет, является ли сообщение бессодержательным (шум/флуд)
    
    Args:
        text: Текст сообщения
    
    Returns:
        True если сообщение - шум, False если содержательное
    """
    if not text or len(text.strip()) < MIN_MESSAGE_LENGTH:
        return True
    
    text_clean = text.strip().lower()
    
    # Проверяем по паттернам
    for pattern in NOISE_PATTERNS:
        if re.match(pattern, text_clean, re.IGNORECASE):
            return True
    
    return False


def get_sender_name(sender) -> str:
    """
    Извлекает имя отправителя из объекта sender.
    
    Args:
        sender: Объект отправителя от Telegram API
    
    Returns:
        Имя отправителя в виде строки
    """
    if sender is None:
        return "Unknown"
    
    if hasattr(sender, 'first_name'):
        name = sender.first_name or ""
        if hasattr(sender, 'last_name') and sender.last_name:
            name += f" {sender.last_name}"
        return name.strip() or "Unknown"
    
    if hasattr(sender, 'title'):
        return sender.title or "Unknown"
    
    return "Unknown"


def optimize_messages(core, messages_data, chat_id_str, excluded_users=None,
                      priority_users=None):
    """
    Оптимизирует список сообщений для экономии токенов API
    
    Args:
        messages_data: Список сообщений
        chat_id_str: ID чата в формате строки (для ссылок)
        excluded_users: Исключённые отправители одного пользователя (шов stage-2
            §2.2). None — модульный EXCLUDED_USERS (файл).
        priority_users: Приоритетные отправители (для диагностики). None —
            модульный PRIORITY_USERS (файл).
    
    Returns:
        Оптимизированный список сообщений
    """
    print(f"🔄 Оптимизация {len(messages_data)} сообщений...")
    
    optimized = []
    excluded_count = 0
    noise_count = 0
    
    # Собираем уникальные имена отправителей для диагностики
    unique_senders = set()

    # ID сообщений, на которые есть ссылки (поле reply_to): их храним
    # как контекст даже при срабатывании фильтров, иначе r повиснет.
    referenced_ids = set()
    for msg in messages_data:
        parent_id = msg.get('reply_to')
        if parent_id is not None:
            referenced_ids.add(parent_id)

    # Исключённые — по нижнему регистру: Telegram может отдать имя
    # в другом регистре, чем записано в файле.
    active_excluded = core.excluded_users if excluded_users is None else excluded_users
    excluded_lc = {u.casefold() for u in active_excluded}

    for msg in messages_data:
        sender = msg.get('sender')
        unique_senders.add(sender)

        # Родитель чужой цепочки — только контекст, фильтры не применяем.
        # На него есть «r»-ссылка: без текста родителя цепочка рвётся,
        # а висячий r оставляет цитату без источника. Исключённые родители
        # тоже остаются — только если на них отвечают; без ответов они
        # вылетают ниже, их тексты в анализ не попадают.
        if msg.get('message_id') in referenced_ids:
            msg['chat_id'] = chat_id_str
            optimized.append(msg)
            continue

        # Исключённые без ответов вылетают: их тексты не должны попадать
        # в анализ как «контекст» и цитироваться в саммари (кейс CALISTA).
        if sender and sender.casefold() in excluded_lc:
            excluded_count += 1
            continue

        # Фильтруем бессодержательные сообщения
        if is_noise_message(msg['text']):
            noise_count += 1
            continue
        
        # Добавляем chat_id для создания ссылок
        msg['chat_id'] = chat_id_str
        
        optimized.append(msg)
    
    print(f"✅ Оптимизация завершена:")
    print(f"   • Исходно: {len(messages_data)} сообщений")
    print(f"   • Исключено пользователей: {excluded_count}")
    print(f"   • Удалено шума/флуда: {noise_count}")
    print(f"   • Итого для анализа: {len(optimized)} сообщений")
    print(f"   • Экономия: {len(messages_data) - len(optimized)} сообщений ({round((len(messages_data) - len(optimized)) / len(messages_data) * 100, 1)}%)")
    
    # Диагностика приоритетных пользователей
    active_priority = core.priority_users if priority_users is None else priority_users
    if active_priority:
        print(f"\n🔍 Проверка приоритетных пользователей:")
        # Оптимизация: используем Counter для O(n) вместо O(n*m)
        sender_counts = Counter(msg['sender'] for msg in optimized)
        for priority_user in active_priority:
            if priority_user in unique_senders:
                count = sender_counts.get(priority_user, 0)
                print(f"   ✅ {priority_user}: найдено {count} сообщений")
            else:
                print(f"   ⚠️  {priority_user}: НЕ найден в сообщениях")
    
    return optimized


def filter_user_stats(core, messages_data, excluded_users=None, priority_users=None):
    """Сколько имён из фильтров реально встретилось среди авторов чата.

    Владелец заводит эти списки, чтобы влиять на состав саммари; статистика
    показывает, сработали ли они на этот раз (приоритетное имя, которого не
    было, или исключённый автор, которого пришлось выбросить). Сравнение без
    учёта регистра — как в `optimize_messages`. Возвращает
    `(приоритетных найдено, исключённых найдено)`. Чистая.
    """
    senders = {(msg.get('sender') or '').casefold() for msg in messages_data}
    senders.discard('')
    active_priority = core.priority_users if priority_users is None else priority_users
    active_excluded = core.excluded_users if excluded_users is None else excluded_users
    priority_found = sum(1 for name in active_priority
                         if (name or '').casefold() in senders)
    excluded_found = sum(1 for name in active_excluded
                         if (name or '').casefold() in senders)
    return priority_found, excluded_found


def count_messages_with_urls(messages_data):
    """
    Counts unique external URLs in messages.

    Excludes internal Telegram links (t.me, telegram.me) such as
    message citations (https://t.me/c/...), and deduplicates repeats,
    so the header stat reflects external addresses, not message links.

    Args:
        messages_data: Список сообщений

    Returns:
        Кортеж (количество уникальных внешних URL, список примеров)
    """
    url_pattern = re.compile(r'https?://[^\s<>\]\)"\']+')
    host_pattern = re.compile(r'https?://([^/\s:?#]+)', re.IGNORECASE)
    internal_hosts = ('t.me', 'telegram.me', 'telegram.dog')
    seen = {}
    examples = []

    for msg in messages_data:
        text = msg.get('text', '') or ''
        for raw in url_pattern.findall(text):
            # Strip trailing punctuation captured from prose/markdown
            url = raw.rstrip('.,;:!?)]}"*_~>')
            url = url.rstrip("'")
            if not url:
                continue
            host_match = host_pattern.match(url)
            host = host_match.group(1).lower() if host_match else ''
            if host == '' or host in internal_hosts or host.endswith('.t.me'):
                continue
            # Normalize host case for dedup; path stays as-is
            key = host_match.group(0).lower() + url[host_match.end(0):] if host_match else url
            # Trailing slash does not make a new address
            norm_key = key.rstrip('/')
            if norm_key not in seen:
                seen[norm_key] = url
                examples.append({
                    'sender': msg.get('sender'),
                    'message_id': msg.get('message_id'),
                    'url': url,
                    'text': text[:100]  # Первые 100 символов
                })

    return len(seen), examples


def _message_sort_key(msg):
    """Ключ хронологического порядка: дата, затем ID (сообщения в одну секунду)."""
    return (msg.get('date', ''), msg.get('message_id', 0))


def _iter_source(reader, chat_id, forum_topic_id=None, scan=None, max_id=None):
    """Messages of the chat, or of ONE forum topic, newest first.

    A forum's feed mixes unrelated threads, so a digest built from it would
    join discussions that never met. For a topic the newest messages are read
    explicitly (see `forum_topic_messages`): `messages.getReplies` starts at
    the topic's ROOT — the service message that created it — while every mode
    below assumes a newest-first feed and stops at the first old message.
    """
    if forum_topic_id:
        async def _from_topic():
            for message in await forum_topic_messages(
                    reader, chat_id, forum_topic_id, scan, max_id=max_id):
                yield message
        return _from_topic()
    return reader.iter_messages(chat_id)


async def probe_top_id(core, chat_id, client=None, forum_topic_id=None):
    """The newest message id of a chat (or of ONE forum topic), or None.

    One request at most: the newest message only — the cheap «did anything new
    appear since that read?» check the runner makes before reusing a kept read
    (`runner._read_is_current_safe`). None when the chat has no readable
    messages.
    Errors are left to the caller: an unreadable chat means «do not reuse», not
    «reuse a copy that may be short».
    """
    reader = client if client is not None else core.telegram_client
    async for message in _iter_source(reader, chat_id, forum_topic_id):
        return message.id
    return None


# How far back a topic read looks. A campaign caps a post at `max_messages`
# (200 in the pilot), so the newest 500 of a thread are more than enough; the
# ceiling keeps one thread from costing an unbounded number of requests.
TOPIC_READ_LIMIT = 500


async def forum_topic_messages(client, chat_id, topic_id, limit=None, *,
                               max_id=None):
    """The newest `limit` messages of a forum topic, newest first.

    `max_id` is exclusive and is used for a single-message probe older than
    the already collected newest page.

    `iter_messages(reply_to=...)` sends `messages.getReplies`, the method made
    for a thread. Its pagination is NOT the chat feed's: a NEGATIVE `add_offset`
    (the «last N» idiom of `getHistory`) returns an EMPTY page here — measured
    live on 17.11 — so the thread is read as the server hands it, sorted by id.
    The one-line diagnostic names ids and dates only, never text.
    `GetForumTopicsByID` adds the thread's LAST message id and date, which is
    what explains an empty window: a «liveliest» topic can still have been
    silent for days.
    """
    from telethon.tl.functions.messages import GetForumTopicsByIDRequest

    entity = await client.get_entity(chat_id)
    peer = await client.get_input_entity(entity)
    want = max(1, min(int(limit or TOPIC_READ_LIMIT), TOPIC_READ_LIMIT))

    anchor, last_date = 0, None
    try:
        info = await client(GetForumTopicsByIDRequest(
            peer=peer, topics=[int(topic_id)]))
        topics = list(getattr(info, "topics", None) or [])
        if topics:
            anchor = int(getattr(topics[0], "top_message", 0) or 0)
        dates = {int(m.id): getattr(m, "date", None)
                 for m in (getattr(info, "messages", None) or [])}
        last_date = dates.get(anchor)
    except Exception as exc:
        print(f"🧵 forum topic info failed id={topic_id}: {type(exc).__name__}")

    rows = []
    kwargs = {}
    if max_id is not None:
        kwargs['max_id'] = int(max_id)
    async for message in client.iter_messages(chat_id, reply_to=int(topic_id),
                                              limit=want, **kwargs):
        rows.append(message)
    rows.sort(key=lambda item: item.id, reverse=True)
    if rows:
        print(f"🧵 topic {topic_id} top={anchor} last={last_date} "
              f"rows={len(rows)} newest={rows[0].id}@{rows[0].date} "
              f"oldest={rows[-1].id}@{rows[-1].date}")
    else:
        print(f"🧵 topic {topic_id} top={anchor} last={last_date} rows=0")
    return rows[:want]


def _reply_parent(message):
    """The message id this one answers, or None when it answers nothing.

    Every message inside a forum topic carries a reply header pointing at the
    topic's root (`forum_topic=True`, `reply_to_msg_id` = topic id). That is a
    reference to the thread, not an answer: counting it would make every
    message of a topic look like a reply — and would pull the topic's service
    message as a «parent». A real answer inside a topic carries
    `reply_to_top_id` (the topic) next to `reply_to_msg_id` (the answered
    message). Outside topics the header is unchanged.
    """
    header = getattr(message, "reply_to", None)
    if not header:
        return None
    value = getattr(header, "reply_to_msg_id", None)
    if not value:
        return None
    if getattr(header, "forum_topic", False):
        top = getattr(header, "reply_to_top_id", None)
        if top is None or value == top:
            return None
    return value


async def count_period_messages(core, chat_id, hours=None, days=None, client=None,
                                forum_topic_id=None, cap=20, scan=200):
    """How many TEXT messages a time period holds, up to `cap`; None if unknown.

    This is the cheap pre-flight for a quiet chat: a manual «12h»/«1d» run asks
    the user before spending tokens when the period holds very little. It reads
    only the newest `scan` messages, not the whole period, and it counts exactly
    what `collect_messages` keeps (`message.text`).

    None means «cannot tell»: no reader, a failed request, or the scan ended
    before the period start. The caller must then proceed — a guard that cannot
    measure must not block a run.
    """
    reader = client if client is not None else core.telegram_client
    if reader is None or not hasattr(reader, "get_messages"):
        return None
    days_value = float(days or 0)
    hours_value = float(hours or 0)
    if days_value <= 0 and hours_value <= 0:
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_value,
                                                   hours=hours_value)
    want = max(1, int(cap or 0))
    limit = max(int(scan or 0), want)
    try:
        if forum_topic_id:
            messages = await forum_topic_messages(
                reader, chat_id, forum_topic_id, limit)
        else:
            messages = await reader.get_messages(chat_id, limit=limit)
        rows = list(messages or ())
    except Exception as exc:
        print(f"⚠️ period count failed chat_id={chat_id}: "
              f"{type(exc).__name__}")
        return None
    count = 0
    for message in rows:
        msg_date = getattr(message, "date", None)
        if msg_date is None:
            continue
        if msg_date.tzinfo is None:
            msg_date = msg_date.replace(tzinfo=timezone.utc)
        else:
            msg_date = msg_date.astimezone(timezone.utc)
        if msg_date < cutoff:
            return count
        if getattr(message, "text", None):
            count += 1
            if count >= want:
                return count
    if len(rows) >= limit:
        # The window ended before the period start: the count is not exact.
        return None
    return count


async def collect_messages(core, chat_id, hours=None, days=None, limit=None, range_start=None, range_end=None, time_range_start=None, time_range_end=None, client=None, forum_topic_id=None):
    """
    Собирает сообщения из чата с догрузкой родительских сообщений для контекста
    
    Args:
        chat_id: ID чата для анализа
        hours: Количество часов назад (опционально)
        days: Количество дней назад (опционально)
        limit: Количество последних сообщений (опционально)
        range_start: Номер первого сообщения от конца, включительно (опционально)
        range_end: Номер последнего сообщения от конца, включительно (опционально)
        time_range_start: Ближняя граница диапазона времени от текущего момента (опционально)
        time_range_end: Дальняя граница диапазона времени от текущего момента (опционально)
        client: Telethon-клиент для чтения (шов stage-2: в процессе два аккаунта-
            читателя). None — модульный telegram_client (прежнее поведение).
        forum_topic_id: ID темы форума (id корневого сообщения темы). Задан —
            читается только эта тема, а не общая лента (см. _iter_source).
    
    Returns:
        Кортеж (список сообщений, chat_id_str для ссылок, period_start_date)
        period_start_date - дата первого сообщения исходного периода (до догрузки родительских)
    """
    # Шов читателя: явный клиент приоритетнее глобала (задание от другой роли
    # не должно переписывать модульный глобал — это гонка при конкурентности).
    reader = client if client is not None else core.telegram_client
    # Получаем информацию о чате для формирования ссылок
    chat = await reader.get_entity(chat_id)
    # Преобразуем chat_id в формат для ссылок (убираем -100 префикс)
    chat_id_str = str(chat_id).replace('-100', '')
    
    messages_data = []
    loaded_ids = set()  # Отслеживаем загруженные ID
    reply_to_ids = set()  # Отслеживаем ID на которые есть ответы
    
    if time_range_start and time_range_end:
        # Режим: диапазон по времени от текущего момента.
        # Например 2d-3d означает сообщения старше 2 дней, но новее 3 дней.
        print(f"🔄 Загрузка сообщений за диапазон {time_range_start}-{time_range_end} назад...")
        now_utc = datetime.now(timezone.utc)
        newer_than = now_utc - time_range_end
        older_than = now_utc - time_range_start

        async for message in _iter_source(reader, chat_id, forum_topic_id):
            msg_date = message.date
            if msg_date.tzinfo is None:
                msg_date = msg_date.replace(tzinfo=timezone.utc)
            elif msg_date.tzinfo != timezone.utc:
                msg_date = msg_date.astimezone(timezone.utc)

            if msg_date < newer_than:
                break
            if msg_date > older_than:
                continue

            if message.text:
                sender = await message.get_sender()
                sender_name = get_sender_name(sender)

                # Ответ на сообщение; ссылка на корень темы ответом не считается.
                reply_to = _reply_parent(message)
                if reply_to:
                    reply_to_ids.add(reply_to)

                loaded_ids.add(message.id)
                messages_data.append({
                    'sender': sender_name,
                    'text': message.text,
                    'date': message.date.strftime('%Y-%m-%d %H:%M:%S'),
                    'message_id': message.id,
                    'reply_to': reply_to
                })
    elif range_start and range_end:
        # Режим: диапазон текстовых сообщений от конца чата.
        # Например 600-800 означает сообщения с 600-го по 800-е от newest к oldest.
        print(f"🔄 Загрузка сообщений диапазона {range_start}-{range_end} от конца...")
        text_position = 0
        async for message in _iter_source(reader, chat_id, forum_topic_id,
                                          scan=max(int(range_end or 0),
                                                   TOPIC_READ_LIMIT)):
            if not message.text:
                continue

            text_position += 1
            if text_position < range_start:
                continue
            if text_position > range_end:
                break

            sender = await message.get_sender()
            sender_name = get_sender_name(sender)

            # Ответ на сообщение; ссылка на корень темы ответом не считается.
            reply_to = _reply_parent(message)
            if reply_to:
                reply_to_ids.add(reply_to)

            loaded_ids.add(message.id)
            messages_data.append({
                'sender': sender_name,
                'text': message.text,
                'date': message.date.strftime('%Y-%m-%d %H:%M:%S'),
                'message_id': message.id,
                'reply_to': reply_to
            })
    elif limit:
        # Режим: последние N сообщений
        print(f"🔄 Загрузка последних {limit} сообщений...")
        count = 0
        async for message in _iter_source(reader, chat_id, forum_topic_id,
                                          scan=int(limit)):
            if count >= limit:
                break
            if message.text:
                sender = await message.get_sender()
                sender_name = get_sender_name(sender)
                
                # Ответ на сообщение; ссылка на корень темы ответом не считается.
                reply_to = _reply_parent(message)
                if reply_to:
                    reply_to_ids.add(reply_to)
                
                loaded_ids.add(message.id)
                messages_data.append({
                    'sender': sender_name,
                    'text': message.text,
                    'date': message.date.strftime('%Y-%m-%d %H:%M:%S'),
                    'message_id': message.id,
                    'reply_to': reply_to
                })
                count += 1
    else:
        # Режим: за период времени
        hours = hours or 0
        days = days or 0
        if hours == 0 and days == 0:
            hours = 24  # По умолчанию 24 часа
        
        print(f"🔄 Загрузка сообщений за последние {days} дней и {hours} часов...")
        # Используем UTC для сравнения с message.date (Telegram API возвращает UTC)
        time_limit = datetime.now(timezone.utc) - timedelta(days=days, hours=hours)
        
        async for message in _iter_source(reader, chat_id, forum_topic_id):
            # Прерываем, если достигли временного предела
            # Приводим message.date к UTC, если он не имеет timezone
            msg_date = message.date
            if msg_date.tzinfo is None:
                # Если message.date без timezone, считаем его UTC
                msg_date = msg_date.replace(tzinfo=timezone.utc)
            elif msg_date.tzinfo != timezone.utc:
                # Если message.date с другим timezone, конвертируем в UTC
                msg_date = msg_date.astimezone(timezone.utc)
            
            if msg_date < time_limit:
                break
            
            if message.text:
                sender = await message.get_sender()
                sender_name = get_sender_name(sender)
                
                # Ответ на сообщение; ссылка на корень темы ответом не считается.
                reply_to = _reply_parent(message)
                if reply_to:
                    reply_to_ids.add(reply_to)
                
                loaded_ids.add(message.id)
                messages_data.append({
                    'sender': sender_name,
                    'text': message.text,
                    'date': message.date.strftime('%Y-%m-%d %H:%M:%S'),
                    'message_id': message.id,
                    'reply_to': reply_to
                })
    
    # Сортируем по времени (от старых к новым), при равной дате — по ID
    messages_data.sort(key=_message_sort_key)
    
    # Проверяем, есть ли сообщения перед доступом к messages_data[0]
    if not messages_data:
        print("⚠️ Нет текстовых сообщений за указанный период")
        return [], chat_id_str, ''
    
    # Сохраняем дату первого сообщения исходного периода (ДО догрузки родительских)
    period_start_date = messages_data[0].get('date', '')
    initial_messages_count = len(messages_data)
    
    print(f"✅ Загружено {len(messages_data)} сообщений")
    
    # Догружаем недостающие родительские сообщения для контекста
    missing_ids = reply_to_ids - loaded_ids
    if missing_ids:
        # Ограничиваем до 50 сообщений
        missing_ids_limited = sorted(missing_ids)[:50]
        print(f"🔄 Догрузка {len(missing_ids_limited)} родительских сообщений для контекста...")
        
        try:
            missing_messages = await reader.get_messages(chat_id, ids=missing_ids_limited)
            
            # Обрабатываем догруженные сообщения
            for msg in missing_messages:
                if msg and msg.text and not isinstance(msg, list):
                    sender = await msg.get_sender()
                    sender_name = get_sender_name(sender)
                    
                    # Проверяем есть ли у догруженного сообщения свой reply_to
                    reply_to = _reply_parent(msg)
                    
                    messages_data.append({
                        'sender': sender_name,
                        'text': msg.text,
                        'date': msg.date.strftime('%Y-%m-%d %H:%M:%S'),
                        'message_id': msg.id,
                        'reply_to': reply_to
                    })
                    loaded_ids.add(msg.id)
            
            # Пересортировываем с учетом догруженных
            messages_data.sort(key=_message_sort_key)
            print(f"✅ Догружено {len([m for m in missing_messages if m and m.text])} родительских сообщений")
            
        except Exception as e:
            print(f"⚠️  Не удалось загрузить некоторые родительские сообщения: {e}")
    
    return messages_data, chat_id_str, period_start_date


# ── RAG archive collector ───────────────────────────────────────────────────
# Dedicated collector for the RAG archive: unlike `collect_messages` it keeps
# structured sender ids/permalinks, supports a `min_id` cursor for incremental
# reads and never auto-loads reply parents (context expansion reads neighbours
# from `rag_messages`, so an incremental batch stays deterministic).

def message_permalink(chat_id, username, message_id, topic_id=None) -> str:
    """Public t.me link to a message; channel/private link without username."""
    mid = int(message_id)
    if username:
        url = f"https://t.me/{str(username).lstrip('@')}/{mid}"
    else:
        raw = str(int(chat_id))
        if raw.startswith("-100"):
            raw = raw[4:]
        elif raw.startswith("-"):
            raw = raw[1:]
        url = f"https://t.me/c/{raw}/{mid}"
    if topic_id:
        url += f"?thread={int(topic_id)}"
    return url


def _archive_text(message) -> str:
    text = getattr(message, "text", None)
    if not text:
        text = getattr(message, "message", None)
    if not text or not isinstance(text, str):
        return ""
    return text.strip()


def archive_message_text(message) -> str:
    """Public single-source text extraction for archive hashing/sync."""
    return _archive_text(message)


async def collect_archive_messages(core, chat_id, *, min_id=None, hours=None,
                                   days=None, limit=None, range_start=None,
                                   range_end=None, time_range_start=None,
                                   time_range_end=None, client=None,
                                   forum_topic_id=None, topic_id=None,
                                   oldest_first=False, max_id=None,
                                   excluded_users=None):
    """Collect normalized archive messages (oldest -> newest).

    Reads through the same reader/`_iter_source` seam as the summary collector
    (one live Telegram session per account, `TOPIC_READ_LIMIT` for a forum
    topic). Returns structured dicts with message_id, sent_at, sender_id,
    sender_name, text, reply_to, permalink, topic_id and chat_id.

    Optional `excluded_users` drops matching senders before applying `limit`,
    so an older-page probe with `limit=1` can skip excluded messages and find
    the next indexable one.
    """
    import asyncio
    from telethon import errors as tg_errors

    reader = client if client is not None else core.telegram_client
    entity = await reader.get_entity(chat_id)
    username = getattr(entity, "username", None)
    topic_id = forum_topic_id if topic_id is None else topic_id
    chat_id_str = str(chat_id).replace("-100", "")
    now = datetime.now(timezone.utc)
    cutoff = None
    if time_range_start and time_range_end:
        newer_than = now - time_range_end
        older_than = now - time_range_start
    else:
        newer_than = older_than = None
    if newer_than is None and (hours or days):
        cutoff = now - timedelta(days=float(days or 0),
                                 hours=float(hours or 0))
    cursor_min = int(min_id or 0)
    max_count = int(limit) if limit else None
    excluded = {str(name).strip().casefold()
                for name in (excluded_users or ())
                if str(name).strip()}

    collected = []
    seen_ids = set()
    sender_cache = {}
    attempts = 0
    while True:
        attempts += 1
        try:
            scan = None
            if range_start and range_end:
                scan = max(int(range_end or 0), TOPIC_READ_LIMIT)
            text_position = 0
            count = 0
            # Incremental reads walk oldest -> newest so a limit cannot skip
            # messages between the old cursor and the newest window. Forum
            # topics use their bounded newest-first source and the hard cap.
            if oldest_first and not forum_topic_id and min_id:
                source = reader.iter_messages(
                    chat_id, reverse=True, min_id=cursor_min)
            elif max_id is not None:
                if forum_topic_id:
                    source = _iter_source(
                        reader, chat_id, forum_topic_id, scan=scan,
                        max_id=int(max_id))
                else:
                    source = reader.iter_messages(chat_id, max_id=int(max_id))
            else:
                source = _iter_source(reader, chat_id, forum_topic_id,
                                      scan=scan)
            async for message in source:
                msg_id = int(getattr(message, "id", 0) or 0)
                if msg_id in seen_ids:
                    continue
                msg_date = getattr(message, "date", None)
                if msg_date is None:
                    continue
                if msg_date.tzinfo is None:
                    msg_date = msg_date.replace(tzinfo=timezone.utc)
                else:
                    msg_date = msg_date.astimezone(timezone.utc)
                if cursor_min and msg_id <= cursor_min:
                    if oldest_first:
                        continue
                    break
                if newer_than is not None:
                    if msg_date < newer_than:
                        if oldest_first:
                            continue
                        break
                    if msg_date > older_than:
                        if oldest_first:
                            break
                        continue
                if cutoff is not None and msg_date < cutoff:
                    if oldest_first:
                        continue
                    break
                text = _archive_text(message)
                if not text:
                    continue
                if range_start and range_end:
                    text_position += 1
                    if text_position < int(range_start):
                        continue
                    if text_position > int(range_end):
                        break
                sender_id = getattr(message, "sender_id", None)
                if sender_id is not None:
                    sender_id = int(sender_id)
                    if sender_id in sender_cache:
                        sender_name = sender_cache[sender_id]
                    else:
                        sender = None
                        try:
                            sender = await message.get_sender()
                        except Exception:
                            sender = None
                        sender_name = get_sender_name(sender)
                        if sender is not None and getattr(sender, "id", None):
                            sender_id = int(sender.id)
                        sender_cache[sender_id] = sender_name
                else:
                    sender = None
                    try:
                        sender = await message.get_sender()
                    except Exception:
                        sender = None
                    sender_name = get_sender_name(sender)
                    sender_id = getattr(sender, "id", None)
                if sender_name and sender_name.strip().casefold() in excluded:
                    continue
                reply_to = _reply_parent(message)
                row = {
                    "message_id": msg_id,
                    "topic_id": None if topic_id is None else int(topic_id),
                    "sent_at": msg_date.strftime("%Y-%m-%d %H:%M:%S"),
                    "sender_id": sender_id,
                    "sender_name": sender_name,
                    "text": text,
                    "reply_to": reply_to,
                    "permalink": message_permalink(chat_id, username, msg_id,
                                                   topic_id),
                    "chat_id": chat_id_str,
                }
                collected.append(row)
                seen_ids.add(msg_id)
                count += 1
                if max_count is not None and len(collected) >= max_count:
                    break
            break
        except tg_errors.FloodWaitError as exc:
            wait = max(0, int(getattr(exc, "seconds", 0) or 0))
            if attempts >= 3:
                raise
            await asyncio.sleep(wait)
            continue
    collected.sort(key=lambda row: (row.get("sent_at") or "",
                                    int(row.get("message_id") or 0)))
    return collected
