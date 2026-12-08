"""Forum-topic helpers for the results group (step 4d).

Runtime helpers take the application object (`self`, a ChatSumBot) as their
first argument; app.py binds them onto ChatSumBot. `reply_topic_id` is pure.
Nothing here imports main.py.
"""
import random


async def get_or_create_topic(self, chat_name):
    """
    Находит или создает тему в канале по названию чата
    
    Args:
        chat_name: Название чата-источника
    
    Returns:
        ID темы (topic_id) или None если канал не поддерживает темы
    """
    if self.RESULTS_DESTINATION == 'me':
        # Избранное не поддерживает темы
        return None
    
    try:
        # Получаем информацию о канале
        channel = await self.telegram_client.get_entity(self.RESULTS_DESTINATION)
        
        # Проверяем, является ли канал форумом
        if not hasattr(channel, 'forum') or not channel.forum:
            return None
        
        # Ищем существующую тему с таким названием
        from telethon.tl.functions.channels import GetForumTopicsRequest
        try:
            result = await self.telegram_client(GetForumTopicsRequest(
                channel=channel,
                offset_date=0,
                offset_id=0,
                offset_topic=0,
                limit=100
            ))
            
            # Ищем тему по названию
            for topic in result.topics:
                if hasattr(topic, 'title') and topic.title == chat_name:
                    print(f"✅ Найдена существующая тема: {chat_name} (ID: {topic.id})")
                    return topic.id
        except Exception as e:
            print(f"⚠️  Ошибка при поиске тем: {e}")
        
        # Если тема не найдена - создаём новую
        from telethon.tl.functions.channels import CreateForumTopicRequest
        try:
            result = await self.telegram_client(CreateForumTopicRequest(
                channel=channel,
                title=chat_name,
                random_id=random.randrange(-2**63, 2**63)
            ))
            
            # Получаем ID созданной темы из ответа
            topic_id = None
            if hasattr(result, 'updates') and result.updates:
                if hasattr(result.updates[0], 'id'):
                    topic_id = result.updates[0].id
                else:
                    print(f"⚠️ Неожиданная струкция updates: {type(result.updates[0])}")
            print(f"✅ Создана новая тема: {chat_name} (ID: {topic_id})")
            return topic_id
        except Exception as e:
            print(f"❌ Ошибка при создании темы: {e}")
            return None
            
    except Exception as e:
        print(f"❌ Ошибка при работе с темами: {e}")
        return None


def reply_topic_id(message):
    """id темы форума из заголовка ответа или None (General/обычный чат).

    У Telethon.Message нет готового поля «id темы»: корень темы лежит в
    reply_to (forum_topic=True, reply_to_msg_id). Ответ внутри темы может
    нести reply_to_top_id — он и есть id темы.
    """
    reply = getattr(message, 'reply_to', None)
    if reply is None or not getattr(reply, 'forum_topic', False):
        return None
    return (getattr(reply, 'reply_to_top_id', None)
            or getattr(reply, 'reply_to_msg_id', None))


async def fetch_results_topic_titles(self):
    """{topic_id: title} тем группы результатов (пусто, если это не форум)."""
    if self.RESULTS_DESTINATION == 'me':
        return {}
    try:
        channel = await self.telegram_client.get_entity(self.RESULTS_DESTINATION)
        if not getattr(channel, 'forum', False):
            return {}
        from telethon.tl.functions.channels import GetForumTopicsRequest
        result = await self.telegram_client(GetForumTopicsRequest(
            channel=channel, offset_date=0, offset_id=0, offset_topic=0, limit=100))
        return {t.id: t.title for t in getattr(result, 'topics', [])
                if getattr(t, 'id', None) and getattr(t, 'title', None)}
    except Exception as e:
        print(f"⚠️ Не удалось получить темы группы результатов: {e}")
        return {}


async def resolve_topic_chat(self, topic_id):
    """(chat_id, название) чата-источника по теме: название темы = название чата.

    None — темы нет или чат с таким названием не найден. Точное совпадение
    важнее регистронезависимого; при нескольких чатах с одним названием берём
    первый и пишем предупреждение в лог (как inbox в run_once.py).
    """
    title = (await self.fetch_results_topic_titles()).get(topic_id)
    if not title:
        return None
    from telethon.utils import get_peer_id
    exact, loose = [], []
    try:
        async for dialog in self.telegram_client.iter_dialogs():
            entity = getattr(dialog, 'entity', None)
            if entity is None:
                continue
            name = getattr(entity, 'title', None)
            if not name:
                first = getattr(entity, 'first_name', None)
                if not first:
                    continue
                name = first + (f" {entity.last_name}"
                                if getattr(entity, 'last_name', None) else "")
            if name != title and name.casefold() != title.casefold():
                continue
            try:
                peer_id = get_peer_id(entity)
            except Exception:
                continue  # сущность без id (не должно быть в проде) — пропускаем
            if name == title:
                exact.append((peer_id, name))
            else:
                loose.append((peer_id, name))
    except Exception as e:
        print(f"⚠️ Не удалось прочитать список чатов для темы {topic_id}: {e}")
        return None
    found = exact or loose
    if not found:
        return None
    if len(found) > 1:
        print(f"⚠️ Название '{title}' есть у нескольких чатов — беру первый")
    return found[0]


def is_results_topic_message(self, event):
    """Сообщение отправлено в тему группы результатов (не General)."""
    if self.RESULTS_DESTINATION == 'me':
        return False
    if getattr(event, 'chat_id', None) != self.RESULTS_DESTINATION:
        return False
    topic_id = reply_topic_id(getattr(event, 'message', None))
    return bool(topic_id) and topic_id != 1


async def topic_command_context(self, event):
    """(chat_id, chat_name, topic_id), если команда пришла из темы результатов.

    None — сообщение не в теме группы результатов либо тему не удалось
    сопоставить с чатом; вызыватель отличает эти случаи через
    is_results_topic_message().
    """
    if not self.is_results_topic_message(event):
        return None
    topic_id = reply_topic_id(event.message)
    resolved = await self.resolve_topic_chat(topic_id)
    if resolved is None:
        return None
    chat_id, title = resolved
    if chat_id == self.RESULTS_DESTINATION:
        return None
    return chat_id, title, topic_id


async def command_home_topic(self, event, fallback_name):
    """Куда отвечать на команду: в тему, откуда пришла, иначе — в тему
    чата-источника. None — сообщение в General группы результатов."""
    if (self.RESULTS_DESTINATION != 'me'
            and getattr(event, 'chat_id', None) == self.RESULTS_DESTINATION):
        return reply_topic_id(getattr(event, 'message', None))
    return await self.get_or_create_topic(fallback_name)


async def _drop_topic_command(self, event, text):
    """Неопознанная команда из темы: удалить и объяснить в той же теме."""
    topic_id = reply_topic_id(event.message)
    try:
        await event.delete()
    except Exception as e:
        print(f"⚠️ Не удалось удалить команду из темы: {e}")
    try:
        await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)
    except Exception as e:
        print(f"⚠️ Не удалось отправить диагностику в тему: {e}")

