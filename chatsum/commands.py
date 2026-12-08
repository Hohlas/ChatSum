"""Owner/admin command handlers for the VPS runtime (step 4d).

Every handler takes the application object (`self`, a ChatSumBot) as its first
argument; app.py binds them onto ChatSumBot. Nothing here imports main.py:
parse helpers come from chatsum.llm_service, config IO from chatsum.config_api,
topic helpers from chatsum.topics, schedule helpers from chatsum.schedule.
"""
import os
import re
import time

from dotenv import load_dotenv

from chatsum.config_api import (
    _is_actions_mode,
    load_google_api_keys,
    load_prompt_from_file,
    load_users_from_file,
    save_users_to_file,
)
from chatsum.constants import (
    ALLOWED_LLM_PROVIDERS,
    MIN_MESSAGE_LENGTH,
    MODEL_CHOICES,
    MODEL_CHOICE_TTL_SEC,
    NOISE_PATTERNS,
    REASONING_CHOICES,
    REASONING_LABELS,
)
from chatsum.llm_service import (
    model_choice_is_active,
    normalize_llm_provider,
    parse_model_choice,
    parse_model_command,
    parse_reasoning_choice,
)
from chatsum.telegram_bootstrap import _safe_delete_event
from chatsum.textutil import parse_chat_command_args
from chatsum.topics import reply_topic_id


TOPIC_COMMAND_RE = re.compile(
    r'^(?:sum|copy)(?=[\d+\-]|\s|$)'
    r'|^models?(?=\s+\d+\s*$|$)'
    r'|^(?:sch|sch_list)$'
    r'|^unsch(?=\s|$)'
    r'|^\d{1,2}:\d{2}\s+(?:/?(?:sum|copy)|\d)',
    re.IGNORECASE)

TOPIC_COMMAND_PUBLIC_RE = re.compile(
    r'^(?:sum|copy)(?=[\d+\-]|\s|$)'
    r'|^(?:sch|sch_list)$'
    r'|^unsch(?=\s|$)'
    r'|^\d{1,2}:\d{2}\s+(?:/?(?:sum|copy)|\d)',
    re.IGNORECASE)

TOPIC_SCHED_RE = re.compile(r'^(\d{1,2}):(\d{2})\s+(.+)$')


async def handle_show_excluded_command(self, event):
    """Показывает список исключенных пользователей"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /show_excluded | Чат: {chat_name}")
    text = f"📝 **Исключенные пользователи** ({len(self.EXCLUDED_USERS)}):\n\n"
    if self.EXCLUDED_USERS:
        for i, user in enumerate(self.EXCLUDED_USERS, 1):
            text += f"{i}. {user}\n"
    else:
        text += "Список пуст"

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_show_priority_command(self, event):
    """Показывает список приоритетных пользователей"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /show_priority | Чат: {chat_name}")
    text = f"⭐ **Приоритетные пользователи** ({len(self.PRIORITY_USERS)}):\n\n"
    if self.PRIORITY_USERS:
        for i, user in enumerate(self.PRIORITY_USERS, 1):
            text += f"{i}. {user}\n"
    else:
        text += "Список пуст"

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_show_prompt_command(self, event):
    """Показывает текущий промпт"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /show_prompt | Чат: {chat_name}")
    prompt_preview = self.ANALYSIS_PROMPT[:1000] + "..." if len(self.ANALYSIS_PROMPT) > 1000 else self.ANALYSIS_PROMPT
    text = f"📄 **Текущий промпт** ({len(self.ANALYSIS_PROMPT)} символов):\n\n{prompt_preview}\n\n"
    text += f"💡 Полный промпт в файле: {self.PROMPT_FILE}"

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_add_excluded_command(self, event):
    """Добавляет пользователя в список исключенных"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    username = event.pattern_match.group(1).strip()
    print(f"\n📥 Команда: /add_excluded {username} | Чат: {chat_name}")

    async with self.config_lock:
        if username in self.EXCLUDED_USERS:
            text = f"⚠️ Пользователь **{username}** уже в списке исключенных"
        else:
            self.EXCLUDED_USERS.append(username)
            if save_users_to_file(self.EXCLUDED_USERS_FILE, self.EXCLUDED_USERS):
                text = f"✅ Пользователь **{username}** добавлен в исключенные\n\nТекущий список ({len(self.EXCLUDED_USERS)}): {', '.join(self.EXCLUDED_USERS)}"
            else:
                self.EXCLUDED_USERS.remove(username)  # Откатываем изменение
                text = f"❌ Ошибка при сохранении в файл"

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_remove_excluded_command(self, event):
    """Удаляет пользователя из списка исключенных"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    username = event.pattern_match.group(1).strip()
    print(f"\n📥 Команда: /remove_excluded {username} | Чат: {chat_name}")

    async with self.config_lock:
        if username not in self.EXCLUDED_USERS:
            text = f"⚠️ Пользователь **{username}** не найден в списке исключенных"
        else:
            self.EXCLUDED_USERS.remove(username)
            if save_users_to_file(self.EXCLUDED_USERS_FILE, self.EXCLUDED_USERS):
                text = f"✅ Пользователь **{username}** удален из исключенных\n\nТекущий список ({len(self.EXCLUDED_USERS)}): {', '.join(self.EXCLUDED_USERS) if self.EXCLUDED_USERS else 'Пуст'}"
            else:
                self.EXCLUDED_USERS.append(username)  # Откатываем изменение
                text = f"❌ Ошибка при сохранении в файл"

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_add_priority_command(self, event):
    """Добавляет пользователя в список приоритетных"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    username = event.pattern_match.group(1).strip()
    print(f"\n📥 Команда: /add_priority {username} | Чат: {chat_name}")

    async with self.config_lock:
        if username in self.PRIORITY_USERS:
            text = f"⚠️ Пользователь **{username}** уже в списке приоритетных"
        else:
            self.PRIORITY_USERS.append(username)
            if save_users_to_file(self.PRIORITY_USERS_FILE, self.PRIORITY_USERS):
                text = f"✅ Пользователь **{username}** добавлен в приоритетные\n\nТекущий список ({len(self.PRIORITY_USERS)}): {', '.join(self.PRIORITY_USERS)}"
            else:
                self.PRIORITY_USERS.remove(username)  # Откатываем изменение
                text = f"❌ Ошибка при сохранении в файл"

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_remove_priority_command(self, event):
    """Удаляет пользователя из списка приоритетных"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    username = event.pattern_match.group(1).strip()
    print(f"\n📥 Команда: /remove_priority {username} | Чат: {chat_name}")

    async with self.config_lock:
        if username not in self.PRIORITY_USERS:
            text = f"⚠️ Пользователь **{username}** не найден в списке приоритетных"
        else:
            self.PRIORITY_USERS.remove(username)
            if save_users_to_file(self.PRIORITY_USERS_FILE, self.PRIORITY_USERS):
                text = f"✅ Пользователь **{username}** удален из приоритетных\n\nТекущий список ({len(self.PRIORITY_USERS)}): {', '.join(self.PRIORITY_USERS) if self.PRIORITY_USERS else 'Пуст'}"
            else:
                self.PRIORITY_USERS.append(username)  # Откатываем изменение
                text = f"❌ Ошибка при сохранении в файл"

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def _model_choice_reply(self, chat_id, text, reply_to=None):
    await self.telegram_client.send_message(chat_id, text, reply_to=reply_to)


async def _deny_topic_command(self, event):
    """Короткий отказ в правах в ту же тему/группу (best-effort)."""
    topic_id = reply_topic_id(getattr(event, 'message', None))
    try:
        await self.telegram_client.send_message(
            self.RESULTS_DESTINATION,
            "🚫 Нет прав: команды в этой группе выполняют только администраторы.",
            reply_to=topic_id)
    except Exception as e:
        print(f"⚠️ Не удалось отправить отказ в правах: {e}")


async def sender_is_results_admin(self, sender_id):
    """True, если отправитель — админ/создатель группы результатов.

    Отказ при сомнении («fail-closed»): 'me', пустой id или ошибка запроса →
    False (чужие команды не выполняем и не удаляем). Успешный ответ кэшируем
    на RESULTS_ADMIN_CACHE_SEC, чтобы не звать get_permissions на каждой
    команде; ошибку НЕ кэшируем — временная помеха не должна «заморозить»
    отказ настоящему админу.
    """
    if self.RESULTS_DESTINATION == 'me' or not sender_id:
        return False
    now = time.monotonic()
    cached = self._RESULTS_ADMIN_CACHE.get(sender_id)
    if cached and now - cached[1] < self.RESULTS_ADMIN_CACHE_SEC:
        return cached[0]
    try:
        perms = await self.telegram_client.get_permissions(self.RESULTS_DESTINATION, sender_id)
    except Exception as e:
        print(f"⚠️ Не удалось проверить права отправителя {sender_id}: {e}")
        return False
    is_admin = bool(getattr(perms, 'is_admin', False)
                    or getattr(perms, 'is_creator', False))
    self._RESULTS_ADMIN_CACHE[sender_id] = (is_admin, now)
    return is_admin


async def handle_help_command(self, event):
    """Обработчик команды /help - показывает справку по командам"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /help | Чат: {chat_name}")
    help_text = """
📖 **Справка по командам бота**

**📥 Где отправлять команды:**
• в любом чате — со слешем: `/sum 1d`
• в теме чата в группе результатов — без слеша: `sum1d-`, `copy 3h`, `22:33 sum1d`, `sch`, `unsch`, `model` (источник — чат, чьё название совпадает с названием темы; `model` работает в любой теме группы, включая General)

**📊 Основные команды:**

`/sum` - анализ и выжимка чата (с AI)
Примеры:
  • `/sum` - за последние 24 часа
  • `/sum 3h` - за последние 3 часа
  • `/sum 2d` - за последние 2 дня
  • `/sum 45` - последние 45 сообщений
  • `/sum 100` - последние 100 сообщений
  • `/sum 600-800` - сообщения с 600-го по 800-е от конца
  • `/sum 2d-3d` - сообщения от 3 до 2 дней назад
  • `/sum 1d+` - анализ + публикация в исходном чате
  • `/sum 1d-` - анализ + публикация как Telegram-сообщение в канал (вместо Telegraph)
  • `/sum1d+` - пробел после команды не обязателен
  • `/sum1d-` - суффиксы можно комбинировать: `1d+-`

`/copy` - экспорт без анализа (для ручной обработки)
Примеры:
  • `/copy 3h` - экспорт за 3 часа
  • `/copy 50` - экспорт 50 сообщений
  • `/copy 600-800` - экспорт сообщений с 600-го по 800-е от конца
  • `/copy 2d-3d` - экспорт сообщений от 3 до 2 дней назад
  • Результат: JSON файл + текст для Google AI Studio

`/help` - показать эту справку

**⚙️ Управление конфигурацией:**

`/config` - показать текущую конфигурацию
`/show_excluded` - список исключенных пользователей
`/show_priority` - список приоритетных пользователей
`/show_prompt` - показать текущий промпт
`/show_model` - показать настройки модели AI

`/add_excluded username` - добавить в исключенные
`/remove_excluded username` - убрать из исключенных
`/add_priority username` - добавить в приоритетные
`/remove_priority username` - убрать из приоритетных
`/set_model model_name` - сменить модель AI (активного провайдера)
`/set_provider google|openrouter|nvidia|opencode|tokenharbor` - сменить провайдера
`/model` или `/models` - выбрать модель и reasoning по номеру из списка

`/reload_config` - перезагрузить из файлов

**📅 Расписание автоматического саммари:**

`/sch 09:00 1d` - запланировать саммари на 09:00 МСК каждый день
`/sch 21:30 12h` - запланировать на 21:30 МСК, период 12 часов
`/sch 09:00 1d+` - `+` публикует результат и в исходный чат
`/sch 09:00 1d-` - `-` вместо Telegraph публикует как Telegram-сообщение в канал
`/sch_list` - показать текущее расписание
`/unsch` - удалить текущий чат из расписания

**🤖 Модели AI (Google Gemini через API):**
• Модель задается в `MODEL_CONFIG.txt` или через `/set_model`
• Список моделей доступен в Google AI Studio

**Как это работает:**

**`/sum` (с AI анализом):**
1. Собирает сообщения (по времени или количеству)
2. Фильтрует шум и исключенных пользователей
3. Отправляет в Google Gemini (модель из конфигурации)
4. Получает структурированную выжимку по темам
5. Отправляет результат в ваш канал
6. Если добавить суффикс `+` (например `/sum 1d+`), результат также публикуется в исходном чате
7. Если добавить суффикс `-` (например `/sum 1d-`), вместо Telegraph результат публикуется как Telegram-сообщение в канал

**`/copy` (без AI, только экспорт):**
1. Собирает и фильтрует сообщения
2. Создает JSON файл с метаданными
3. Отправляет вам для ручного анализа
4. Удобно для копирования в Google AI Studio вручную

**🔍 Что анализируется:**
• Основные темы обсуждений (включая микро-дискуссии)
• Аргументы участников с сохранением терминологии
• Время начала каждой темы
• Итоговые тенденции и выводы
• Ссылки на первые реплики каждого участника

**🎯 Оптимизация:**
• Автоматически исключаются указанные пользователи
• Фильтруется технический флуд (+, ок, лол и т.п.)
• Удаляются бессодержательные сообщения
• Приоритет участникам: Zinur, Restyle Pon, Lex, ProMint, Sergey

**📁 Организация:**
• Для каждого чата автоматически создается отдельная тема в канале
• Все анализы группируются по источнику

**🔒 Приватность:**
• Ваша команда автоматически удаляется из чата
• Результаты отправляются в ваш приватный канал/Избранное
• Никто в чате не узнает, что вы делали анализ

**Примечание:** Бот реагирует только на ваши собственные команды (исходящие сообщения).
"""
    await event.delete()
    topic_id = await self.command_home_topic(event, chat_name)

    await self.telegram_client.send_message(self.RESULTS_DESTINATION, help_text, reply_to=topic_id)


async def _command_source(self, event, ctx=None):
    """Источник команды расписания: (chat_id, chat_display, chat_log, home_topic).

    Приоритет — тема группы результатов (название темы = название чата),
    иначе чат, в котором отправлена команда. home_topic None — ответ уйдёт
    в тему чата-источника.
    """
    if ctx is None:
        ctx = await self.topic_command_context(event)
    if ctx is not None:
        chat_id, display, home_topic = ctx
        return chat_id, display, f"{display} (тема)", home_topic
    chat = await event.get_chat()
    title = chat.title if hasattr(chat, 'title') else None
    return (event.chat_id, title or "чата", title or "Private", None)


async def handle_sch_list_command(self, event):
    """Показывает текущее расписание."""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /sch_list | Чат: {chat_name}")

    await event.delete()
    await self.telegram_client.send_message(
        self.RESULTS_DESTINATION,
        await self._schedule_list_text(),
        reply_to=await self.command_home_topic(event, chat_name)
    )


async def _dispatch_topic_command(self, event):
    """Общее тело команд из темы: владелец и чужие администраторы.

        Ветки `model`/`models` здесь нет — она живёт только у владельца
        (handle_topic_command). Источник — чат по названию темы; ответ — в ту же
        тему. Команда удаляется после отработки (см. _safe_delete_event).
        """
    ctx = await self.topic_command_context(event)
    if ctx is None:
        if self.is_results_topic_message(event):
            await self._drop_topic_command(
                event, "❌ В этой теме нет чата с таким названием — команда удалена.")
        return
    source_chat_id, source_name, home_topic = ctx
    text = (event.raw_text or '').strip()
    print(f"\n📥 Команда из темы: {text} | Тема: {source_name} ({source_chat_id})")

    if text.lower() in ('sch', 'sch_list'):
        await _safe_delete_event(event)
        await self.telegram_client.send_message(
            self.RESULTS_DESTINATION, await self._schedule_list_text(), reply_to=home_topic)
        return

    if re.match(r'^unsch(\s|$)', text, re.IGNORECASE):
        _, msg = await self._schedule_remove_chat(source_chat_id, source_name)
        await _safe_delete_event(event)
        await self.telegram_client.send_message(self.RESULTS_DESTINATION, msg, reply_to=home_topic)
        return

    m = TOPIC_SCHED_RE.match(text)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour > 23 or minute > 59:
            await _safe_delete_event(event)
            await self.telegram_client.send_message(
                self.RESULTS_DESTINATION,
                "⚠️ Время должно быть в диапазоне 00:00–23:59.",
                reply_to=home_topic)
            return
        _, msg = await self._schedule_add_slot(
            source_chat_id, source_name, hour, minute, m.group(3).strip())
        await _safe_delete_event(event)
        await self.telegram_client.send_message(self.RESULTS_DESTINATION, msg, reply_to=home_topic)
        return

    parsed = parse_chat_command_args(text)
    if parsed is None:
        return
    await self.process_chat_command(event, use_ai=parsed['use_ai'], topic_ctx=ctx)


async def _run_model_command(self, event, raw_number=''):
    """Общий путь команды выбора модели: `/model(s) [N]` и голая форма в теме.

        Список уходит туда же, где спросили (в тему форума — в эту тему), номер
        ждём следующим сообщением в том же чате. `raw_number` — уже разобранный
        текст номера ('' — номера нет).
        """
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /model {raw_number} | Чат: {chat_name}")
    # Отвечаем там же, где спросили: в теме форума — в эту тему, иначе в чат.
    topic = reply_topic_id(event)
    await event.delete()

    # Новая команда /model отменяет незавершённый выбор reasoning прошлой
    # модели: иначе следующая цифра попала бы в старый список.
    self._REASONING_CHOICE_PENDING = {
        'chat_id': None, 'provider': None, 'model': None, 'expires_at': 0.0,
    }

    if raw_number:
        number = parse_model_choice(raw_number)
        if number is None:
            await self._model_choice_reply(
                event.chat_id,
                f'⚠️ Номер должен быть от 1 до {len(MODEL_CHOICES)}. '
                f'Список — командой `/model`.',
                reply_to=topic)
            return
        self._MODEL_CHOICE_PENDING = {'chat_id': None, 'expires_at': 0.0}
        await self.apply_model_choice_by_number(number, event.chat_id, reply_to=topic)
        return

    self._MODEL_CHOICE_PENDING = {
        'chat_id': event.chat_id,
        'expires_at': time.monotonic() + MODEL_CHOICE_TTL_SEC,
    }
    await self._model_choice_reply(event.chat_id, self.format_model_menu(), reply_to=topic)


async def apply_model_choice_by_number(self, number, chat_id, reply_to=None):
    """Применяет выбор из MODEL_CHOICES и отвечает в тот же чат.

        Сразу после подтверждения показывает список reasoning для выбранной
        модели и ждёт номер: без ответа прежний reasoning не меняется.
        Возвращает True, если выбор применён: вызыватель решает, удалять ли
        сообщение с номером.
        """
    provider, model, label = MODEL_CHOICES[number - 1]
    async with self.config_lock:
        old_provider, old_model = self.LLM_PROVIDER, self.CURRENT_MODEL
        new_model = self.apply_model_selection(provider, model)
    text = (
        f'✅ Модель изменена: **{label}** ({self.provider_display_name(provider)})\n\n'
        f'Было: `{old_model}` ({self.provider_display_name(old_provider)})\n'
        f'Стало: `{new_model}` ({self.provider_display_name()})\n'
        f'Reasoning: {self.reasoning_display()}\n'
        f'Ключ: {self.get_active_llm_key_masked()}\n\n'
        f'Изменения вступят в силу для следующего анализа.'
    )
    await self._model_choice_reply(chat_id, text, reply_to=reply_to)
    self._REASONING_CHOICE_PENDING = {
        'chat_id': chat_id,
        'provider': provider,
        'model': new_model,
        'expires_at': time.monotonic() + MODEL_CHOICE_TTL_SEC,
    }
    await self._model_choice_reply(
        chat_id, self.format_reasoning_menu(provider, new_model), reply_to=reply_to)
    return True


async def apply_reasoning_choice_by_number(self, number, chat_id, reply_to=None):
    """Применяет уровень reasoning из REASONING_CHOICES и отвечает в чат.

        Уровень пишется в блок провайдера выбранной модели. Если номер не
        прислали, эта функция не вызывается и прежнее значение остаётся.
        """
    pending = self._REASONING_CHOICE_PENDING or {}
    provider = pending.get('provider') or self.LLM_PROVIDER
    model = pending.get('model') or self.CURRENT_MODEL
    effort = REASONING_CHOICES[number - 1]
    before = str(self.provider_reasoning_effort(provider) or '').strip().lower()
    async with self.config_lock:
        ok = self.save_reasoning_effort(self.MODEL_CONFIG_FILE, provider, effort)
    if ok:
        text = (
            f'✅ Reasoning изменён ({self.provider_display_name(provider)}): '
            f'**{before or "не задан"}** → **{effort}**\n\n'
            f'Модель: `{model}`\n'
            f'Reasoning: {self.reasoning_display(provider)}\n'
            f'Сохранено в `{self.MODEL_CONFIG_FILE}`. '
            f'Изменения вступят в силу для следующего анализа.'
        )
    else:
        text = f'❌ Не удалось сохранить reasoning в `{self.MODEL_CONFIG_FILE}`'
    self._REASONING_CHOICE_PENDING = {
        'chat_id': None, 'provider': None, 'model': None, 'expires_at': 0.0,
    }
    await self._model_choice_reply(chat_id, text, reply_to=reply_to)
    return bool(ok)


def format_model_menu(self, current_provider=None, current_model=None):
    """Нумерованный список моделей для /model. Чистая (читает два глобала)."""
    cp = current_provider or self.LLM_PROVIDER
    cm = self.CURRENT_MODEL if current_model is None else current_model
    lines = ['🤖 **Выберите модель для анализа**', '']
    for number, (provider, model, label) in enumerate(MODEL_CHOICES, 1):
        mark = ' ✅' if provider == cp and model == cm else ''
        lines.append(f'{number}. {label} — {self.provider_display_name(provider)}{mark}')
    lines += [
        '',
        f'Отправьте номер (1–{len(MODEL_CHOICES)}) в этот чат '
        f'в течение {MODEL_CHOICE_TTL_SEC // 60} минут.',
        f'Сейчас: `{cm or "не задана"}` ({self.provider_display_name(cp)}).',
    ]
    return '\n'.join(lines)


def format_reasoning_menu(self, provider=None, model=None):
    """Нумерованный список уровней reasoning для выбранной модели. Чистая.

        Текущее значение берётся у провайдера модели: в MODEL_CONFIG.txt
        reasoning задаётся на провайдера (одна строка <ПРЕФИКС>_REASONING_EFFORT),
        а не на каждое имя модели. Отмеченное ✅ и есть «прежнее значение»,
        которое останется, если номер не отправлять.
        """
    prov = provider or self.LLM_PROVIDER
    current = str(self.provider_reasoning_effort(prov) or '').strip().lower()
    shown_model = model if model is not None else self.CURRENT_MODEL
    lines = ['🧠 **Выберите уровень рассуждений**', '']
    lines.append(f'Модель: `{shown_model or "не задана"}` '
                 f'({self.provider_display_name(prov)})')
    lines.append('')
    for number, effort in enumerate(REASONING_CHOICES, 1):
        mark = ' ✅' if effort == current else ''
        lines.append(f'{number}. {effort} — {REASONING_LABELS[effort]}{mark}')
    lines += [
        '',
        f'Сейчас: {self.reasoning_display(prov)}',
        f'Отправьте номер (1–{len(REASONING_CHOICES)}) в этот чат '
        f'в течение {MODEL_CHOICE_TTL_SEC // 60} минут.',
        'Если не отправлять — останется текущее значение.',
    ]
    return '\n'.join(lines)


async def handle_config_command(self, event):
    """Показывает текущую конфигурацию"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /config | Чат: {chat_name}")
    export_mode = "HTML файлы 📄" if self.USE_HTML_EXPORT else "Telegraph 🌐"
    config_text = f"""
    ⚙️ **Текущая конфигурация бота**

    **🤖 Модель AI:**
    • Провайдер: `{self.LLM_PROVIDER}`
    • Текущая модель: `{self.CURRENT_MODEL}`
    • Reasoning: {'Включен' if self.USE_REASONING else 'Выключен'}
    • Экспорт результатов: {export_mode}

    **📝 Исключенные пользователи** ({len(self.EXCLUDED_USERS)}):
    {', '.join(self.EXCLUDED_USERS) if self.EXCLUDED_USERS else 'Нет'}

    **⭐ Приоритетные пользователи** ({len(self.PRIORITY_USERS)}):
    {', '.join(self.PRIORITY_USERS) if self.PRIORITY_USERS else 'Нет'}

    **🎯 Настройки фильтрации:**
    • Минимальная длина сообщения: {MIN_MESSAGE_LENGTH} символов
    • Паттернов шума: {len(NOISE_PATTERNS)}

    **📄 Файлы конфигурации:**
    • {self.EXCLUDED_USERS_FILE}
    • {self.PRIORITY_USERS_FILE}
    • {self.PROMPT_FILE}
    • {self.MODEL_CONFIG_FILE}

    **Команды управления:**

    **Просмотр:**
    `/show_excluded` - показать исключенных пользователей
    `/show_priority` - показать приоритетных пользователей
    `/show_prompt` - показать текущий промпт
    `/show_model` - показать настройки модели AI

    **Редактирование:**
    `/add_excluded username` - добавить в исключенные
    `/remove_excluded username` - убрать из исключенных
    `/add_priority username` - добавить в приоритетные
    `/remove_priority username` - убрать из приоритетных
    `/set_model model_name` - сменить модель AI (активного провайдера)
    `/set_provider google|openrouter|nvidia|opencode|tokenharbor` - сменить провайдера
    `/model` или `/models` - выбрать модель и reasoning по номеру из списка

    **Обновление:**
    `/reload_config` - перезагрузить конфигурацию из файлов

    💡 Можно также редактировать файлы напрямую на сервере
    """
    await event.delete()

    topic_id = await self.get_or_create_topic(chat_name)

    await self.telegram_client.send_message(self.RESULTS_DESTINATION, config_text, reply_to=topic_id)


async def handle_copy_command(self, event):
    """
        Обработчик команды /copy для экспорта без AI

        Примеры:
        /copy 3h - экспорт за 3 часа
        /copy 45 - экспорт 45 сообщений
        /copy 600-800 - экспорт сообщений с 600-го по 800-е от конца
        /copy 2d-3d - экспорт сообщений от 3 до 2 дней назад
        """
    await self.process_chat_command(event, use_ai=False)


async def handle_model_choice_number(self, event):
    """Номер из списка /model, затем — из списка reasoning.

        Оба шага живут в одном обработчике осознанно: reasoning спрашивается сразу
        после выбора модели, и отдельный обработчик на тот же шаблон перехватил бы
        ту же самую цифру, которой только что выбрали модель. Любые другие цифры
        бот не трогает.
        """

    if model_choice_is_active(self._REASONING_CHOICE_PENDING, event.chat_id):
        number = parse_reasoning_choice(event.raw_text)
        if number is None:
            return
        chat = await event.get_chat()
        chat_name = chat.title if hasattr(chat, 'title') else "Private"
        print(f"\n📥 Выбор reasoning по номеру: {number} | Чат: {chat_name}")
        topic = reply_topic_id(event)
        await self.apply_reasoning_choice_by_number(
            number, event.chat_id, reply_to=topic)
        await event.delete()
        return

    if not model_choice_is_active(self._MODEL_CHOICE_PENDING, event.chat_id):
        return
    number = parse_model_choice(event.raw_text)
    if number is None:
        return
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Выбор модели по номеру: {number} | Чат: {chat_name}")
    topic = reply_topic_id(event)
    self._MODEL_CHOICE_PENDING = {'chat_id': None, 'expires_at': 0.0}
    await self.apply_model_choice_by_number(number, event.chat_id, reply_to=topic)
    await event.delete()


async def handle_model_command(self, event):
    """`/model` и его псевдоним `/models`: список моделей с номерами.

        `/model 2` (и `/models 2`) выбирает сразу, без ожидания. Номер ждём
        следующим сообщением в том же чате: он должен быть рядом со списком.
        """
    await self._run_model_command(event, (event.pattern_match.group(1) or '').strip())


async def handle_reload_config_command(self, event):
    """Перезагружает конфигурацию из файлов"""

    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /reload_config | Чат: {chat_name}")

    async with self.config_lock:
        load_dotenv('private.txt', override=True)
        # Env — только запасной вариант и только ключи + Telegram;
        # MODEL/TEMPERATURE/REASONING_EFFORT/CHUNK_MAX_CHARS живут
        # в MODEL_CONFIG.txt отдельно на провайдер.
        self.LLM_PROVIDER = normalize_llm_provider(os.getenv('LLM_PROVIDER', self.LLM_PROVIDER)) or self.LLM_PROVIDER
        self.GEMINI_DEFAULT_MODEL = os.getenv('GEMINI_MODEL', self.GEMINI_DEFAULT_MODEL).strip() or self.GEMINI_DEFAULT_MODEL
        _gm = os.getenv('MODEL', '').strip()
        if _gm and not os.getenv('GEMINI_MODEL', '').strip():
            self.GEMINI_DEFAULT_MODEL = _gm
        self.OPENROUTER_DEFAULT_MODEL = os.getenv('OPENROUTER_MODEL', self.OPENROUTER_DEFAULT_MODEL).strip() or self.OPENROUTER_DEFAULT_MODEL
        self.NVIDIA_DEFAULT_MODEL = os.getenv('NVIDIA_MODEL', self.NVIDIA_DEFAULT_MODEL).strip() or self.NVIDIA_DEFAULT_MODEL
        self.OPENCODE_DEFAULT_MODEL = os.getenv('OPENCODE_MODEL', self.OPENCODE_DEFAULT_MODEL).strip() or self.OPENCODE_DEFAULT_MODEL
        self.TOKENHARBOR_DEFAULT_MODEL = os.getenv('TOKENHARBOR_MODEL', self.TOKENHARBOR_DEFAULT_MODEL).strip() or self.TOKENHARBOR_DEFAULT_MODEL
        self.GEMINI_REASONING_EFFORT = os.getenv('GEMINI_REASONING_EFFORT', self.GEMINI_REASONING_EFFORT).strip().lower() or self.GEMINI_REASONING_EFFORT
        self.OPENROUTER_REASONING_EFFORT = os.getenv('OPENROUTER_REASONING_EFFORT', self.OPENROUTER_REASONING_EFFORT).strip().lower() or self.OPENROUTER_REASONING_EFFORT
        self.NVIDIA_REASONING_EFFORT = os.getenv('NVIDIA_REASONING_EFFORT', self.NVIDIA_REASONING_EFFORT).strip().lower() or self.NVIDIA_REASONING_EFFORT
        self.OPENCODE_REASONING_EFFORT = os.getenv('OPENCODE_REASONING_EFFORT', self.OPENCODE_REASONING_EFFORT).strip().lower() or self.OPENCODE_REASONING_EFFORT
        self.TOKENHARBOR_REASONING_EFFORT = os.getenv('TOKENHARBOR_REASONING_EFFORT', self.TOKENHARBOR_REASONING_EFFORT).strip().lower() or self.TOKENHARBOR_REASONING_EFFORT
        self.GEMINI_CHUNK_MAX_CHARS = os.getenv('GEMINI_CHUNK_MAX_CHARS', self.GEMINI_CHUNK_MAX_CHARS).strip() or self.GEMINI_CHUNK_MAX_CHARS
        self.OPENROUTER_CHUNK_MAX_CHARS = os.getenv('OPENROUTER_CHUNK_MAX_CHARS', self.OPENROUTER_CHUNK_MAX_CHARS).strip() or self.OPENROUTER_CHUNK_MAX_CHARS
        self.NVIDIA_CHUNK_MAX_CHARS = os.getenv('NVIDIA_CHUNK_MAX_CHARS', self.NVIDIA_CHUNK_MAX_CHARS).strip() or self.NVIDIA_CHUNK_MAX_CHARS
        self.OPENCODE_CHUNK_MAX_CHARS = os.getenv('OPENCODE_CHUNK_MAX_CHARS', self.OPENCODE_CHUNK_MAX_CHARS).strip() or self.OPENCODE_CHUNK_MAX_CHARS
        self.TOKENHARBOR_CHUNK_MAX_CHARS = os.getenv('TOKENHARBOR_CHUNK_MAX_CHARS', self.TOKENHARBOR_CHUNK_MAX_CHARS).strip() or self.TOKENHARBOR_CHUNK_MAX_CHARS
        for _prefix in ('GEMINI', 'OPENROUTER', 'NVIDIA', 'OPENCODE', 'TOKENHARBOR'):
            _raw = os.getenv(f'{_prefix}_TEMPERATURE', '').strip()
            if _raw:
                try:
                    _val = float(_raw)
                except ValueError:
                    _val = None
                if _val is not None:
                    setattr(self, f'{_prefix}_TEMPERATURE_STR', _raw)
                    setattr(self, f'{_prefix}_TEMPERATURE', _val)
        self.OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY', self.OPENROUTER_API_KEY).strip() or self.OPENROUTER_API_KEY
        self.NVIDIA_API_KEY = os.getenv('NVIDIA_API_KEY', self.NVIDIA_API_KEY).strip() or self.NVIDIA_API_KEY
        self.OPENCODE_API_KEY = os.getenv('OPENCODE_GO_API_KEY', self.OPENCODE_API_KEY).strip() or self.OPENCODE_API_KEY
        self.TOKENHARBOR_API_KEY = os.getenv('TOKENHARBOR_API_KEY', self.TOKENHARBOR_API_KEY).strip() or self.TOKENHARBOR_API_KEY
        self.GOOGLE_API_KEYS = load_google_api_keys()
        self.google_analysis_counter = 0
        if self.GOOGLE_API_KEYS:
            self.set_google_api_key_index(0)
        self.EXCLUDED_USERS = load_users_from_file(self.EXCLUDED_USERS_FILE)
        self.PRIORITY_USERS = load_users_from_file(self.PRIORITY_USERS_FILE)
        self.ANALYSIS_PROMPT = load_prompt_from_file(self.PROMPT_FILE)
        self.CURRENT_MODEL, self.USE_REASONING, self.USE_HTML_EXPORT = self.load_model_config(self.MODEL_CONFIG_FILE)
        self._rebuild_llm_clients()

    self.reload_schedule()
    text = f"""
    ✅ **Конфигурация перезагружена из файлов**

    📝 Исключенные пользователи: {len(self.EXCLUDED_USERS)}
    ⭐ Приоритетные пользователи: {len(self.PRIORITY_USERS)}
    📄 Промпт: {len(self.ANALYSIS_PROMPT)} символов
    🤖 Провайдер: {self.LLM_PROVIDER} ({self.provider_display_name()}), модель: {self.CURRENT_MODEL}
    🔑 Ключи: Google {len(self.GOOGLE_API_KEYS)}, OpenRouter {len(self.LLM_API_KEYS.get('openrouter') or [])}, NVIDIA {len(self.LLM_API_KEYS.get('nvidia') or [])}, TokenHarbor {len(self.LLM_API_KEYS.get('tokenharbor') or [])}

    💡 Используйте `/config` для просмотра деталей
    """

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_sch_command(self, event):
    """Добавляет текущий чат в расписание: /sch 09:00 1d или /sch 09:00 1d+"""
    if _is_actions_mode():
        return  # в Actions расписание пишется инбокс-командой 'HH:MM sum...' + git push
    ctx = await self.topic_command_context(event)
    if ctx is None and self.is_results_topic_message(event):
        await self._drop_topic_command(
            event, "❌ В этой теме нет чата с таким названием — команда удалена.")
        return
    chat_id, chat_name_display, chat_name, home_topic = await self._command_source(event, ctx)
    print(f"\n📥 Команда: /sch | Чат: {chat_name}")

    async def reply(text):
        await self.telegram_client.send_message(
            self.RESULTS_DESTINATION, text,
            reply_to=home_topic or await self.get_or_create_topic(chat_name))

    parts = event.raw_text.split()
    if len(parts) < 3:
        await event.delete()
        await reply(
            "⚠️ **Формат:** `/sch 09:00 1d` или `/sch 09:00 1d+` или `/sch 09:00 1d-`\n"
            "`+` — публикация и в исходный чат\n"
            "`-` — вместо Telegraph — сообщение в канал"
        )
        return

    time_str = parts[1]
    period_raw = parts[2].lower()

    time_match = re.fullmatch(r'(\d{1,2}):(\d{2})', time_str)
    if not time_match:
        await event.delete()
        await reply(f"⚠️ Неверный формат времени: `{time_str}`. Используйте `HH:MM`.")
        return

    hour = int(time_match.group(1))
    minute = int(time_match.group(2))
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        await event.delete()
        await reply("⚠️ Время должно быть в диапазоне 00:00–23:59.")
        return

    await event.delete()
    _, confirm_msg = await self._schedule_add_slot(
        chat_id, chat_name_display, hour, minute, period_raw)
    await reply(confirm_msg)


async def handle_set_model_command(self, event):
    """Устанавливает модель активного провайдера для анализа"""

    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    model = event.pattern_match.group(1).strip()
    print(f"\n📥 Команда: /set_model {model} | Чат: {chat_name} | Провайдер: {self.LLM_PROVIDER}")

    # Валидируем название модели
    if not model:
        text = f"⚠️ Не указано название модели.\n\nПример: `/set_model {self.CURRENT_MODEL}`"
    else:
        async with self.config_lock:
            old_model = self.CURRENT_MODEL

            if self.save_model_config(self.MODEL_CONFIG_FILE, model, self.USE_REASONING, self.USE_HTML_EXPORT):
                text = f"✅ Модель изменена ({self.LLM_PROVIDER}): **{old_model}** → **{model}**\n\n"
                text += f"Reasoning: {self.reasoning_display()}\n"
                text += "Изменения вступят в силу для следующего анализа.\n"
                text += f"Модель сохранена в `{self.MODEL_CONFIG_FILE}`.\n"
                text += "Используйте `/show_model` для просмотра деталей."
            else:
                text = f"❌ Ошибка при сохранении модели в {self.MODEL_CONFIG_FILE}"

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_set_provider_command(self, event):
    """Переключает LLM-провайдера: /set_provider google|openrouter|nvidia|opencode|tokenharbor"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    provider = (event.pattern_match.group(1) or '').strip().lower()
    print(f"\n📥 Команда: /set_provider {provider} | Чат: {chat_name}")
    norm = normalize_llm_provider(provider)
    if not norm:
        text = (f"⚠️ Неизвестный провайдер `{provider}`.\n\n"
                f"Допустимые: {', '.join(f'`{p}`' for p in ALLOWED_LLM_PROVIDERS)}.\n"
                f"Пример: `/set_provider openrouter`")
    else:
        async with self.config_lock:
            old = self.LLM_PROVIDER
            self.apply_model_selection(norm)
            text = (f"✅ Провайдер изменён: **{old}** → **{norm}** ({self.provider_display_name()})\n\n"
                    f"Модель: `{self.CURRENT_MODEL}`\n"
                    f"Reasoning: {self.reasoning_display()}\n"
                    f"Ключ: {self.get_active_llm_key_masked()}\n"
                    f"Используйте `/show_model` для просмотра деталей.")

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_show_model_command(self, event):
    """Показывает текущую настройку модели"""
    chat = await event.get_chat()
    chat_name = chat.title if hasattr(chat, 'title') else "Private"
    print(f"\n📥 Команда: /show_model | Чат: {chat_name}")
    export_mode = "HTML файлы 📄" if self.USE_HTML_EXPORT else "Telegraph 🌐"
    _efforts = {'google': self.GEMINI_REASONING_EFFORT, 'openrouter': self.OPENROUTER_REASONING_EFFORT,
                'nvidia': self.NVIDIA_REASONING_EFFORT, 'opencode': self.OPENCODE_REASONING_EFFORT,
                'tokenharbor': self.TOKENHARBOR_REASONING_EFFORT}
    _temps = {'google': self.GEMINI_TEMPERATURE_STR, 'openrouter': self.OPENROUTER_TEMPERATURE_STR,
              'nvidia': self.NVIDIA_TEMPERATURE_STR, 'opencode': self.OPENCODE_TEMPERATURE_STR,
              'tokenharbor': self.TOKENHARBOR_TEMPERATURE_STR}
    _chunks = {'google': self.GEMINI_CHUNK_MAX_CHARS, 'openrouter': self.OPENROUTER_CHUNK_MAX_CHARS,
               'nvidia': self.NVIDIA_CHUNK_MAX_CHARS, 'opencode': self.OPENCODE_CHUNK_MAX_CHARS,
               'tokenharbor': self.TOKENHARBOR_CHUNK_MAX_CHARS}
    _models = {'google': self.GEMINI_DEFAULT_MODEL, 'openrouter': self.OPENROUTER_DEFAULT_MODEL,
               'nvidia': self.NVIDIA_DEFAULT_MODEL, 'opencode': self.OPENCODE_DEFAULT_MODEL,
               'tokenharbor': self.TOKENHARBOR_DEFAULT_MODEL}
    text = f"""
    🤖 **Текущая модель для анализа**

    **Провайдер:** `{self.LLM_PROVIDER}` ({self.provider_display_name()})
    **Модель:** `{self.CURRENT_MODEL}`
    **Reasoning:** {'Включен ✅' if self.USE_REASONING else 'Выключен ❌'}
    **Экспорт результатов:** {export_mode}

    **Параметры активного провайдера:**
    • TEMPERATURE={_temps.get(self.LLM_PROVIDER, '?')}
    • REASONING_EFFORT={_efforts.get(self.LLM_PROVIDER, '?') or 'не задан'}
    • CHUNK_MAX_CHARS={_chunks.get(self.LLM_PROVIDER, '?') or 'не задан'}

    **Модели по провайдерам ({self.MODEL_CONFIG_FILE}):**
    • google: `{_models['google'] or 'не задана'}`
    • openrouter: `{_models['openrouter'] or 'не задана'}`
    • nvidia: `{_models['nvidia'] or 'не задана'}`
    • opencode: `{_models['opencode'] or 'не задана'}`
    • tokenharbor: `{_models['tokenharbor'] or 'не задана'}`
    Выбор по номеру: `/model`. Точечно: `/set_provider {'|'.join(ALLOWED_LLM_PROVIDERS)}`, модель: `/set_model имя`.
    Параметры (MODEL/TEMPERATURE/REASONING_EFFORT/CHUNK_MAX_CHARS) — только в {self.MODEL_CONFIG_FILE}, ключи — только в private.txt.
    """

    await event.delete()
    topic_id = await self.get_or_create_topic(chat_name)
    await self.telegram_client.send_message(self.RESULTS_DESTINATION, text, reply_to=topic_id)


async def handle_sum_command(self, event):
    """
        Обработчик команды /sum для анализа чата с AI

        Примеры:
        /sum 3h - анализ за 3 часа
        /sum 45 - анализ 45 сообщений
        /sum 600-800 - анализ сообщений с 600-го по 800-е от конца
        /sum 2d-3d - анализ сообщений от 3 до 2 дней назад
        """
    await self.process_chat_command(event, use_ai=True)


async def handle_topic_command(self, event):
    """Команда из темы группы результатов в режиме VPS (без ведущего '/').

        Только сообщения владельца (outgoing=True — «отправлено с этого аккаунта»).
        Срабатывает на сообщения в группе результатов; в остальных чатах команды
        пишутся со слешем. Источник анализа/расписания — чат, название которого
        совпадает с названием темы. Исключение — `model`/`models`: выбор модели не
        зависит от чата-источника, поэтому работает в любой теме группы
        результатов, включая General.
        """
    if _is_actions_mode():
        return
    # Голая команда модели: до сопоставления темы с чатом — иначе General и
    # темы без чата отвечали бы «нет чата с таким названием».
    if (self.RESULTS_DESTINATION != 'me'
            and getattr(event, 'chat_id', None) == self.RESULTS_DESTINATION):
        parsed_model = parse_model_command(event.raw_text)
        if parsed_model is not None:
            number = parsed_model['number']
            await self._run_model_command(
                event, '' if number is None else str(number))
            return
    await self._dispatch_topic_command(event)


async def handle_topic_command_incoming(self, event):
    """Команда из группы результатов от ДРУГОГО администратора (режим VPS).

        Обработчики владельца подписаны на outgoing=True, поэтому чужие сообщения
        им не видны. Здесь слушаем входящие, но берём только группу результатов:
        sum/copy/sch/unsch от администраторов выполняются так же, как у владельца,
        с удалением команды. Не-администратору — короткий отказ в теме.
        `model`/`models` и голое число сюда не доходят (шаблон их не матчит).
        """
    if _is_actions_mode():
        return
    if self.RESULTS_DESTINATION == 'me':
        return
    if getattr(event, 'chat_id', None) != self.RESULTS_DESTINATION:
        return
    if not await self.sender_is_results_admin(getattr(event, 'sender_id', None)):
        await self._deny_topic_command(event)
        return
    await self._dispatch_topic_command(event)


async def handle_unsch_command(self, event):
    """Удаляет текущий чат из расписания."""
    if _is_actions_mode():
        return  # в Actions расписание пишется инбокс-командой 'unsch ...' + git push
    ctx = await self.topic_command_context(event)
    if ctx is None and self.is_results_topic_message(event):
        await self._drop_topic_command(
            event, "❌ В этой теме нет чата с таким названием — команда удалена.")
        return
    chat_id, chat_name_display, chat_name, home_topic = await self._command_source(event, ctx)
    print(f"\n📥 Команда: /unsch | Чат: {chat_name}")

    await event.delete()
    _, msg = await self._schedule_remove_chat(chat_id, chat_name_display)
    await self.telegram_client.send_message(
        self.RESULTS_DESTINATION, msg,
        reply_to=home_topic or await self.get_or_create_topic(chat_name))

