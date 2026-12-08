"""Message collection and filtering (Telegram reads + noise/exclusion).

The core is pure with respect to process state: Telegram client and the
user lists are passed explicitly by the caller (main.py wrappers).
"""
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from .constants import MIN_MESSAGE_LENGTH, NOISE_PATTERNS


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


def optimize_messages(messages_data, chat_id_str, excluded_users, priority_users):
    """
    Оптимизирует список сообщений для экономии токенов API
    
    Args:
        messages_data: Список сообщений
        chat_id_str: ID чата в формате строки (для ссылок)
    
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
    excluded_lc = {u.casefold() for u in excluded_users}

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
    if priority_users:
        print(f"\n🔍 Проверка приоритетных пользователей:")
        # Оптимизация: используем Counter для O(n) вместо O(n*m)
        sender_counts = Counter(msg['sender'] for msg in optimized)
        for priority_user in priority_users:
            if priority_user in unique_senders:
                count = sender_counts.get(priority_user, 0)
                print(f"   ✅ {priority_user}: найдено {count} сообщений")
            else:
                print(f"   ⚠️  {priority_user}: НЕ найден в сообщениях")
    
    return optimized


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


async def collect_messages(client, chat_id, hours=None, days=None, limit=None, range_start=None, range_end=None, time_range_start=None, time_range_end=None):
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
    
    Returns:
        Кортеж (список сообщений, chat_id_str для ссылок, period_start_date)
        period_start_date - дата первого сообщения исходного периода (до догрузки родительских)
    """
    # Получаем информацию о чате для формирования ссылок
    chat = await client.get_entity(chat_id)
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

        async for message in client.iter_messages(chat_id):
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

                # Добавляем информацию об ответе на сообщение (если есть)
                reply_to = None
                if message.reply_to and hasattr(message.reply_to, 'reply_to_msg_id'):
                    reply_to = message.reply_to.reply_to_msg_id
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
        async for message in client.iter_messages(chat_id):
            if not message.text:
                continue

            text_position += 1
            if text_position < range_start:
                continue
            if text_position > range_end:
                break

            sender = await message.get_sender()
            sender_name = get_sender_name(sender)

            # Добавляем информацию об ответе на сообщение (если есть)
            reply_to = None
            if message.reply_to and hasattr(message.reply_to, 'reply_to_msg_id'):
                reply_to = message.reply_to.reply_to_msg_id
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
        async for message in client.iter_messages(chat_id):
            if count >= limit:
                break
            if message.text:
                sender = await message.get_sender()
                sender_name = get_sender_name(sender)
                
                # Добавляем информацию об ответе на сообщение (если есть)
                reply_to = None
                if message.reply_to and hasattr(message.reply_to, 'reply_to_msg_id'):
                    reply_to = message.reply_to.reply_to_msg_id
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
        
        async for message in client.iter_messages(chat_id):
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
                
                # Добавляем информацию об ответе на сообщение (если есть)
                reply_to = None
                if message.reply_to and hasattr(message.reply_to, 'reply_to_msg_id'):
                    reply_to = message.reply_to.reply_to_msg_id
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
            missing_messages = await client.get_messages(chat_id, ids=missing_ids_limited)
            
            # Обрабатываем догруженные сообщения
            for msg in missing_messages:
                if msg and msg.text and not isinstance(msg, list):
                    sender = await msg.get_sender()
                    sender_name = get_sender_name(sender)
                    
                    # Проверяем есть ли у догруженного сообщения свой reply_to
                    reply_to = None
                    if msg.reply_to and hasattr(msg.reply_to, 'reply_to_msg_id'):
                        reply_to = msg.reply_to.reply_to_msg_id
                    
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
