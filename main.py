import os
import asyncio
import random
import re
import time
from openai import AuthenticationError, APIStatusError
import json
from types import SimpleNamespace
from datetime import datetime, timedelta

# Скомпилированные регулярные выражения Markdown→HTML — в core.render.

from core.errors import *  # noqa: F401,F403
from core.errors import _is_connection_error, _is_timeout_text  # noqa: F401
from core.config import *  # noqa: F401,F403
from core.files import *  # noqa: F401,F403
from core.text import *  # noqa: F401,F403
from core.collect import *  # noqa: F401,F403
from core.chunk import *  # noqa: F401,F403
from core.summary import *  # noqa: F401,F403
from core.summary import _empty_response_error, _first_choice_text  # noqa: F401
from core.render import *  # noqa: F401,F403
from core.render import _parse_suffixes, _split_telegram_html  # noqa: F401
from core.telegraph import *  # noqa: F401,F403
from core.report import *  # noqa: F401,F403
from core.report import _emit, _emit_file, _emit_rich  # noqa: F401
from core.resume import *  # noqa: F401,F403
from core.resume import _reuse_apply_request  # noqa: F401
from core.generation import *  # noqa: F401,F403
from core.llm import *  # noqa: F401,F403
from core.llm import (  # noqa: F401
    _REQUEST_KEY, _check_llm_key_chars, _clear_request_key, _ensure_request_key,
    _format_pause_sec, _format_utc, _key_dry_until, _key_due_for_probe,
    _key_fingerprint, _key_state, _llm_request_with_deadline, _mark_key_backoff,
    _mark_key_dry, _mark_key_live, _named_weekly_reset, _report_key_event,
    _reset_time_from_error, _response_headers_text, _retry_after_from_error,
    _safe_notify, _short_err)
from core.commands import *  # noqa: F401,F403


# Блокировка для синхронизации доступа к глобальным конфигурационным переменным

# Московское время (MSK) — в core.config (re-exported).


# Секреты сервиса. Единственный источник — файл /etc/chatsum/chatsum.env
# (владелец chatsum:chatsum, права 600). В бою его подаёт systemd через
# EnvironmentFile=; чтение файла — дело ТОЧКИ ВХОДА (`bot_service.py`,
# инструменты) и делается там до импорта этого модуля (`load_dotenv(...,
# override=False)` — фолбэк для ручного запуска). Импорт main секретов не
# читает, конфиг не проверяет и процесс не завершает.
# Путь переопределяется переменной CHATSUM_ENV_FILE.
# Внутри репозитория файла с секретами нет и быть не должно.
ENV_FILE = os.environ.get('CHATSUM_ENV_FILE', '/etc/chatsum/chatsum.env')


def validate_config():
    """
    Проверяет, что конфигурация заполнена реальными значениями, а не заглушками.

    Stage-2: TELEGRAM_PHONE не проверяется — телефоны больше не runtime-
    настройка, а вход одноразового генератора строковых сессий
    (tools/gen_reserve_session.py).
    """
    api_id = os.getenv('TELEGRAM_API_ID', '')
    api_hash = os.getenv('TELEGRAM_API_HASH', '')
    llm_model = (
        os.getenv('GEMINI_MODEL', '').strip()
        or os.getenv('OPENROUTER_MODEL', '').strip()
        or os.getenv('NVIDIA_MODEL', '').strip()
        or os.getenv('OPENCODE_MODEL', '').strip()
        or os.getenv('TOKENHARBOR_MODEL', '').strip()
        or os.getenv('MODEL', '').strip()
    )
    if not llm_model:
        # Model lives in MODEL_CONFIG.txt (env is fallback only). Accept a
        # file value here too, so *_MODEL moving out of the secrets file does
        # not fail validation.
        # The secrets file holds only keys; MODEL/TEMPERATURE/REASONING_EFFORT/
        # CHUNK_MAX_CHARS live per-provider in MODEL_CONFIG.txt
        # (GEMINI_* / OPENROUTER_* / NVIDIA_* / OPENCODE_* / TOKENHARBOR_*).
        try:
            cfg_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), 'MODEL_CONFIG.txt')
            with open(cfg_path, 'r', encoding='utf-8') as fh:
                for raw in fh.read().splitlines():
                    s = raw.strip()
                    if not s or s.startswith('#') or '=' not in s:
                        continue
                    k, v = s.split('=', 1)
                    if k.strip().upper() in ('MODEL', 'GEMINI_MODEL',
                                             'OPENROUTER_MODEL', 'NVIDIA_MODEL',
                                             'OPENCODE_MODEL', 'TOKENHARBOR_MODEL'):
                        v = v.split('#', 1)[0].strip()
                        if v:
                            llm_model = v
                            break
        except OSError:
            pass
    
    # Список заглушек, которые могут быть в шаблоне
    placeholders = [
        'ваш_api_id', 'ваш_api_hash', 'ваш_google_ключ', 'ваша_gemini_модель',
        'your_api_id', 'your_api_hash', 'your_google_key', 'your_gemini_model',
        'ваш_telegram_api_id', 'ваш_telegram_api_hash'
    ]
    
    errors = []
    
    # Проверка TELEGRAM_API_ID
    if not api_id or api_id in placeholders:
        errors.append("TELEGRAM_API_ID не заполнен или содержит заглушку")
    else:
        try:
            int(api_id)  # Проверяем, что это число
        except ValueError:
            errors.append(f"TELEGRAM_API_ID должен быть числом, получено: {api_id}")
    
    # Проверка TELEGRAM_API_HASH
    if not api_hash or api_hash in placeholders:
        errors.append("TELEGRAM_API_HASH не заполнен или содержит заглушку")
    
    # Проверка LLM-ключей: годится любой провайдер. Ключей может быть
    # несколько на провайдера (ротация по 429) — берём весь список
    # (BASE, BASE<N>, BASE+S), как это делает бот на старте.
    # Файл секретов хранит только ключи; параметры модели — в MODEL_CONFIG.txt.
    valid_keys = [k for base in ('GOOGLE_API_KEY', 'OPENROUTER_API_KEY',
                                 'NVIDIA_API_KEY', 'OPENCODE_GO_API_KEY',
                                 'TOKENHARBOR_API_KEY')
                  for k in load_api_keys(base) if k and k not in placeholders]
    if not valid_keys:
        errors.append("Не найден ни один валидный ключ: GOOGLE_API_KEY(N/KEYS) / OPENROUTER_API_KEY / NVIDIA_API_KEY / OPENCODE_GO_API_KEY / TOKENHARBOR_API_KEY")
    
    # Проверка модели (любой провайдер)
    if not llm_model or llm_model in placeholders:
        errors.append("Модель не задана: нужен GEMINI_MODEL / OPENROUTER_MODEL / NVIDIA_MODEL / OPENCODE_MODEL / TOKENHARBOR_MODEL (в MODEL_CONFIG.txt)")
    
    return errors


def _config_errors_or_exit():
    """При невалидной конфигурации печатает инструкцию и завершает процесс.

    Единственный вызывающий — load_env_config(): импорт модуля проверку не
    делает, поэтому тесты и инструменты импортируют main.py без секретов.
    """
    config_errors = validate_config()
    if not config_errors:
        return
    print(f"\n❌ Ошибки конфигурации в файле секретов ({ENV_FILE}):")

    for error in config_errors:
        print(f"   • {error}")

    print("\n📝 Инструкция:")
    print(f"   1. Откройте файл секретов {ENV_FILE}")
    print("   2. Замените все значения-заглушки на ваши реальные API ключи")
    print("   3. Перезапустите бота")
    print("\n💡 Где получить ключи:")
    print("   • Telegram API: https://my.telegram.org/auth")
    print("   • Google AI Studio: https://aistudio.google.com")
    raise SystemExit(1)


def load_env_config(core):
    """Явная проверка конфигурации. Вызывается точками входа (bot_service.py
    перед connect читателей, инструменты) — импорт модуля валидацию не делает."""
    _config_errors_or_exit()
    _check_llm_key_chars(core)


def new_core():
    """Свежий объект конфигурации ядра, готовый к работе (точка сборки).

    Читает списки фильтров, состояние LLM (ключи, позиции ротации, HTTP-клиент)
    и MODEL_CONFIG.txt, собирает клиентов провайдеров. Один экземпляр на
    процесс: состояние ротации ключей и активной модели должно быть общим.
    """
    core = build_core_config()
    core.excluded_users = load_users_from_file(EXCLUDED_USERS_FILE)
    core.priority_users = load_users_from_file(PRIORITY_USERS_FILE)
    # Одна живая сессия на аккаунт (stage-2): сервис строит клиентов-читателей
    # сам (bot_service.py). Там, где шов не получил явный client, читатель
    # берётся из объекта — сервис и тесты подставляют своих.
    core.telegram_client = None
    init_llm_state(core)
    (core.current_model, core.use_reasoning,
     core.use_html_export) = load_model_config(core, MODEL_CONFIG_FILE)
    rebuild_clients(core)
    return core

# Предел на весь прогон анализа: оценка времени × запас, но не меньше пола.
# Запас покрывает штатные повторы (10/20с), паузы при 503 и добой битых
# частей; пол держит предел выше срока одного запроса, чтобы зависшая часть
# становилась ошибкой части (с отчётом и пометкой), а не рвала прогон целиком.
# Считается в run_analysis по фактическим чанкам; внешняя страховка на случай,
# если предел не сработал, — в бот-сервисе (BOT_SUMMARY_TIMEOUT_SEC).
RUN_DEADLINE_FACTOR = 3.0
RUN_DEADLINE_MIN_SEC = 1200


async def get_or_create_topic(chat_name, *, core):
    """
    Находит или создает тему в канале по названию чата
    
    Args:
        chat_name: Название чата-источника
    
    Returns:
        ID темы (topic_id) или None если канал не поддерживает темы
    """
    if core.results_destination == 'me':
        # Избранное не поддерживает темы
        return None
    
    try:
        # Получаем информацию о канале
        channel = await core.telegram_client.get_entity(core.results_destination)
        
        # Проверяем, является ли канал форумом
        if not hasattr(channel, 'forum') or not channel.forum:
            return None
        
        # Ищем существующую тему с таким названием
        from telethon.tl.functions.channels import GetForumTopicsRequest
        try:
            result = await core.telegram_client(GetForumTopicsRequest(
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
            result = await core.telegram_client(CreateForumTopicRequest(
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


async def _analyze_chunk(chunk_idx, num_chunks, chunk_messages, start_idx, end_idx,
                         ctx, notify, *, core):
    """Одна часть длинного чата: запрос в модель, проверка, разбор ошибки.

    Возвращает словарь:
      `text`     — текст части (у ошибки — текст ошибки, он идёт в отчёт);
      `is_error` — часть не дала саммари;
      `usage`    — токены этого запроса (итог и кэш досчёта);
      `error`    — строка для `total_usage['errors']` (у успеха None);
      `stop`     — `'quota'` / `'overload'` / `'payment'`, если отправлять
                   остальные части бессмысленно. Решает вызывающий: в
                   параллельном режиме уже отправленные запросы не отменяются.
      `deadline` — часть упала по сроку запроса (LLM_REQUEST_DEADLINE_SEC).
                   Тоже решает вызывающий: такие части НЕ добиваются (сервер,
                   провисевший весь срок, за вторую попытку не ответит), а
                   остальные части идут как обычно.

    Почему отдельной функцией: части одного чата можно считать одновременно
    (`CHUNK_PARALLEL`), и тело «отправить — проверить — разобрать ошибку»
    должно вызываться из пула задач, а не из тела цикла. `ctx` — параметры
    прогона (модель, потолки, провайдер, chat_id_str, max_chars, системный
    промпт): их много, и пятнадцать аргументов ради одной части — лишний шум.
    """
    def result(text, is_error=False, usage=None, error=None, stop=None,
               deadline=False):
        return {'text': text, 'is_error': is_error, 'usage': usage or {},
                'error': error, 'stop': stop, 'deadline': deadline}

    chunk_size = len(chunk_messages)
    print(f"\n📦 Обработка чанка {chunk_idx} из {num_chunks} "
          f"({chunk_size} сообщений: {start_idx}-{end_idx})")

    # Формируем JSON для текущего чанка
    optimized_structure = build_optimized_json_structure(chunk_messages, ctx.chat_id_str)
    messages_json = json.dumps(optimized_structure, ensure_ascii=False)

    # Примечание: Размер чанка уже проверен в split_messages_by_chars()
    # Эта проверка здесь на всякий случай
    if len(messages_json) > ctx.max_chars:
        print(f"   ⚠️  Чанк слишком большой ({len(messages_json)} символов), используем ограничение")

    user_content = safe_str(f'Данные сообщений для анализа (JSON):\n\n{messages_json}')

    # Санитизация: удаляем NULL bytes которые могут быть проблемой
    user_content = user_content.replace('\x00', '')

    request_params = {
        'model': ctx.actual_model,
        'messages': [
            {'role': 'system', 'content': ctx.system_content},
            {'role': 'user', 'content': user_content}
        ],
        'temperature': ctx.active_temperature,
        'max_completion_tokens': ctx.output_max_tokens
    }

    if ctx.reasoning_effort is not None:
        request_params['reasoning_effort'] = ctx.reasoning_effort

    total_chars = len(ctx.system_content) + len(user_content)
    print(f"   📊 Размер запроса: {total_chars:,} символов")

    # Отправляем запрос
    try:
        response = await execute_gemini_request(core, request_params,
                                                notify=notify,
                                                provider=ctx.request_provider)

        chunk_summary = _first_choice_text(response)

        # Проверяем, что ответ содержит саммари, а не JSON
        if not is_valid_summary(chunk_summary):
            print(f"   ⚠️  Ответ содержит JSON вместо текста, повторяем с усиленным промптом...")
            # Диагностика (шаг 1 лечения JSON-ответов): сохраняем сырой первый
            # ответ, чтобы видеть реальную форму ответа модели. Только непустой
            # текст: для пустоты есть своя ветка ниже, файл со строкой 'None'
            # диагностической ценности не имеет. Папка html_reports/ в
            # .gitignore — наружу не утечёт.
            if chunk_summary and str(chunk_summary).strip():
                try:
                    dbg_dir = 'html_reports'
                    if not os.path.exists(dbg_dir):
                        os.makedirs(dbg_dir)
                    dbg_name = (f"debug_raw_{ctx.chat_id_str}_chunk{chunk_idx}_"
                                f"{start_idx}-{end_idx}_"
                                f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
                    dbg_path = os.path.join(dbg_dir, dbg_name)
                    with open(dbg_path, 'w', encoding='utf-8') as dbg_f:
                        dbg_f.write(f"model={ctx.actual_model} chunk={chunk_idx} "
                                    f"messages={start_idx}-{end_idx}\n\n")
                        dbg_f.write(str(chunk_summary))
                    print(f"   🔍 Сырой ответ сохранён: {dbg_path}")
                except Exception as dbg_err:
                    print(f"   ⚠️  Не удалось сохранить сырой ответ: {dbg_err}")
            # Добавляем усиленную инструкцию в промпт
            enhanced_system = ctx.system_content + "\n\nВАЖНО: Верни ТОЛЬКО текстовое саммари в виде обычного текста. НЕ возвращай JSON, НЕ используй кодовые блоки ```json. Пиши непосредственно текст."
            request_params['messages'] = [
                {'role': 'system', 'content': enhanced_system},
                {'role': 'user', 'content': user_content}
            ]

            # Retry с усиленным промптом
            retry_valid_count = 0
            max_valid_retries = 2
            validation_passed = False
            while retry_valid_count <= max_valid_retries:
                try:
                    response = await execute_gemini_request(core, 
                        request_params, notify=notify,
                        provider=ctx.request_provider)
                    chunk_summary = _first_choice_text(response)
                    if is_valid_summary(chunk_summary):
                        print(f"   ✅ Валидация пройдена после retry {retry_valid_count}")
                        validation_passed = True
                        break
                    retry_valid_count += 1
                    print(f"   ⚠️  Повторная попытка валидации {retry_valid_count}/{max_valid_retries}...")
                except Exception as retry_valid_error:
                    print(f"   ⚠️  Ошибка при retry: {retry_valid_error}")
                    break

            # Если валидация так и не прошла - применяем очистку
            if not validation_passed:
                print(f"   ⚠️  Все retry исчерпаны, применяем очистку ответа...")
                chunk_summary = clean_summary_response(chunk_summary)
                print(f"   ✅ Ответ очищен и сконвертирован в текст")

        # Пустой ответ (content=None: модель вернула только служебные токены
        # или пустой choice) — это ошибка чанка, а не успех: иначе None упадёт
        # ниже в dedupe/join и убьёт весь анализ после всех успешных чанков.
        if not chunk_summary or not str(chunk_summary).strip():
            error_msg = _empty_response_error(
                ctx.actual_model, response,
                f" (чанк {chunk_idx}, сообщения {start_idx}-{end_idx})")
            print(f"   {error_msg}")
            await _safe_notify(
                notify,
                f"📦 Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")
            return result(error_msg, is_error=True, error=error_msg)

        print(f"   ✅ Чанк {chunk_idx} обработан успешно")

        # Собираем статистику токенов этой части
        chunk_usage = {'prompt_tokens': 0, 'completion_tokens': 0,
                       'thinking_tokens': 0, 'total_tokens': 0}
        if hasattr(response, 'usage'):
            usage = response.usage
            prompt_tokens = usage.prompt_tokens if hasattr(usage, 'prompt_tokens') else 0
            completion_tokens = usage.completion_tokens if hasattr(usage, 'completion_tokens') else 0
            chunk_total = usage.total_tokens if hasattr(usage, 'total_tokens') else 0
            # total_tokens включает мышление, completion_tokens — нет.
            thinking_tokens = max(0, chunk_total - prompt_tokens - completion_tokens)
            chunk_usage = {'prompt_tokens': prompt_tokens,
                           'completion_tokens': completion_tokens,
                           'thinking_tokens': thinking_tokens,
                           'total_tokens': chunk_total}
            print(
                f"   📊 Токены чанка {chunk_idx}: промпт {prompt_tokens:,} + "
                f"ответ {completion_tokens:,} + мышление {thinking_tokens:,} = "
                f"{chunk_total:,}"
            )
        return result(chunk_summary, usage=chunk_usage)

    except LLMRequestTimeout:
        # Срок запроса истёк (см. LLM_REQUEST_DEADLINE_SEC): сервер молчит или
        # «капает» байтами. Повторов здесь нет осознанно — часть становится
        # ошибкой, остальные части идут обычным путём, отчёт уходит с пометкой
        # о неполноте. `deadline=True` — сигнал вызывающему не добивать эту
        # часть: сервер, провисевший весь срок, за вторую попытку не ответит,
        # а вторая попытка — это ещё столько же минут ожидания и токенов.
        error_msg = (f"❌ Модель не ответила за {core.llm_request_deadline_sec} с "
                     f"(часть {chunk_idx}, сообщения {start_idx}-{end_idx})")
        print(f"   {error_msg}")
        await _safe_notify(
            notify,
            f"⏱️ Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")
        return result(error_msg, is_error=True, error=error_msg, deadline=True)

    except AuthenticationError as e:
        api_message = extract_api_error_message(e)
        # Дословный текст Google, если он есть; шаблон — фолбэк.
        text = format_api_error_diagnostic(e)
        error_msg = (f"❌ {text}" if text
                     else f"❌ Ошибка доступа к API: {api_message}")
        print(f"   {error_msg}")
        await _safe_notify(
            notify,
            f"📦 Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")
        return result(error_msg, is_error=True, error=error_msg)

    except APIStatusError as e:
        status_code = getattr(e, 'status_code', 'неизвестен')
        api_message = extract_api_error_message(e)
        if is_payment_required_error(api_message) or status_code == 402:
            text = format_api_error_diagnostic(e, 'HTTP 402')
            error_msg = (f"❌ Баланс {ctx.provider_label} не покрывает резерв "
                         f"под ответ: {text}" if text
                         else f"❌ Баланс {ctx.provider_label} не покрывает "
                              f"резерв под ответ (HTTP 402).")
        elif status_code == 429:
            diag = format_quota_diagnostic(e)
            error_msg = (f"❌ Ошибка API ({diag})" if diag
                         else f"❌ Ошибка API (HTTP {status_code}): {api_message}")
        else:
            # Дословный текст Google, если он есть; шаблон — фолбэк.
            tag = ('503' if is_server_overloaded(api_message)
                   else f'HTTP {status_code}')
            text = format_api_error_diagnostic(e, tag)
            error_msg = (f"❌ {text}" if text
                         else f"❌ Ошибка API (HTTP {status_code}): {api_message}")
        print(f"   {error_msg}")
        await _safe_notify(
            notify,
            f"📦 Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")

        # Стоп-флаг возвращаем наверх: остальные части отправлять бессмысленно.
        stop = None
        if status_code == 402 or is_payment_required_error(api_message):
            stop = 'payment'
            print("   ⛔ Обработка следующих чанков остановлена: баланс "
                  "провайдера не покрывает резерв под ответ")
        elif is_quota_exceeded_error(api_message):
            stop = 'quota'
            print("   ⛔ Обработка следующих чанков остановлена: исчерпана квота API")
        elif is_server_overloaded(api_message):
            # Затяжной 503 (пауза SERVER_OVERLOAD_PAUSE_SEC на чанке не
            # помогла): остальные чанки упрутся в тот же шторм — не ждём на
            # каждый, гасим сразу.
            stop = 'overload'
            print("   ⛔ Обработка следующих чанков остановлена: затяжная перегрузка сервера")
        return result(error_msg, is_error=True, error=error_msg, stop=stop)

    except Exception as e:
        error_msg = f"❌ Ошибка: {type(e).__name__}: {e}"
        print(f"   {error_msg}")
        await _safe_notify(
            notify,
            f"📦 Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")
        return result(error_msg, is_error=True, error=error_msg)


async def create_summary(chunks, chat_id_str, model=None, use_reasoning=False,
                         resume_key=None, detail=None, notify=None,
                         provider=None, priority_users=None, *, core):
    """
    Создает выжимку из сообщений с помощью LLM активного провайдера.
    Использует предварительно разбитые на чанки сообщения.

    Args:
        chunks: Список кортежей (chunk_messages, start_index, end_index)
        chat_id_str: ID чата для ссылок
        model: Название модели (например, значение из MODEL_CONFIG.txt). Если None, используется CURRENT_MODEL
        use_reasoning: Использовать ли reasoning режим (для моделей с поддержкой)
        resume_key: Ключ досчёта (кэш удачных чанков прошлой попытки той же
            команды). Удачные чанки с тем же отпечатком сообщений в API не
            ходят. None — обычный полный расчёт.
        detail: Список, куда допишутся тройки (start_idx, end_idx, is_error)
            по чанкам в порядке их обработки (для решения «успех/частично»
            и маркировки пропущенных диапазонов). None — не собирать.
        notify: async fn(text) — краткая диагностика в канал (ход чанков,
            503-сон, добой). None — тишина.
        provider: LLM-провайдер этого запроса (шов stage-2 §2.3: админ и
            гости могут одновременно работать разными провайдерами). None —
            активный LLM_PROVIDER (прежнее поведение).
        priority_users: Приоритетные отправители одного пользователя (шов
            stage-2 §2.2). None — модульный PRIORITY_USERS (файл).

    Returns:
        Кортеж (текст выжимки, информация об использовании токенов)
    """
    if not chunks:
        return "❌ Нет сообщений для анализа за указанный период (все отфильтровано)", None
    if provider is not None and provider not in ALLOWED_LLM_PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}")

    # Используем переданную модель или модель активного провайдера
    actual_model = model or core.current_model
    # Шов провайдера: у роли свой провайдер, у него — свои параметры.
    request_provider = provider or core.llm_provider
    if not actual_model:
        return "❌ Модель не задана: проверьте MODEL_CONFIG.txt (GEMINI/OPENROUTER/NVIDIA/OPENCODE/TOKENHARBOR_MODEL)", None
    model_config = get_model_generation_config(core, actual_model, request_provider)
    output_max_tokens = model_config['output_max_tokens']
    reasoning_effort = model_config['reasoning_effort']
    chunk_max_chars = model_config['chunk_max_chars']
    chunk_overlap_chars = model_config['chunk_overlap_chars']
    active_temperature = provider_temperature(core, request_provider)
    provider_label = provider_display_name(core, request_provider)

    total_messages = sum(len(c[0]) for c in chunks)
    num_chunks = len(chunks)

    print(f"🤖 Отправка {total_messages} сообщений в {provider_label} для анализа...")
    if use_reasoning:
        print(f"   🧠 Reasoning включен (thinking: {reasoning_effort or 'дефолт модели'}), модель: {actual_model}")
    else:
        print(f"   ⚡ Reasoning выключен (thinking: none), модель: {actual_model}")
    
    max_tokens = model_config['context_limit_tokens']
    max_chars = int(max_tokens * 2.5 * 0.8)  # Для кириллицы с запасом 20%

    print(f"   🤖 Модель: {actual_model}")
    print(f"   📊 Лимит контекста: {max_tokens:,} токенов ({max_chars:,} символов для кириллицы)")
    print(f"   ✍️ Лимит генерации ответа: {output_max_tokens:,} токенов")
    if reasoning_effort:
        print(f"   🧠 Thinking: {reasoning_effort}")
    print(f"   📦 Лимит входа на чанк: {chunk_max_chars:,} символов")
    
    # Подготовка промпта с приоритетными пользователями
    # Извлекаем уникальные имена отправителей из всех чанков
    actual_senders = set()
    for chunk_messages, _, _ in chunks:
        for msg in chunk_messages:
            actual_senders.add(msg.get('sender', ''))
    
    # Фильтруем приоритетных — оставляем только тех, кто есть в сообщениях.
    # Шов stage-2: список конкретного пользователя, None — файл.
    active_priority_users = (
        core.priority_users if priority_users is None else priority_users)
    relevant_priority_users = [user for user in active_priority_users if user in actual_senders]
    
    prompt_with_priority = ANALYSIS_PROMPT
    if relevant_priority_users:
        priority_list = ', '.join(relevant_priority_users)
        prompt_with_priority = prompt_with_priority.replace('{PRIORITY_USERS}', priority_list)
        skipped = len(active_priority_users) - len(relevant_priority_users)
        if skipped > 0:
            print(f"   👥 Приоритетные пользователи: {priority_list} (скрыто {skipped} отсутствующих в чате)")
        else:
            print(f"   👥 Приоритетные пользователи: {priority_list}")
    else:
        if active_priority_users:
            prompt_with_priority = prompt_with_priority.replace('{PRIORITY_USERS}', 'priority users (none present in this chat)')
            print(f"   👥 Приоритетные пользователи: нет в текущем чате (из {len(active_priority_users)} заданных)")
        else:
            prompt_with_priority = prompt_with_priority.replace('{PRIORITY_USERS}', 'priority users (none set)')
            print(f"   👥 Приоритетные пользователи: не заданы")
    system_content = safe_str(prompt_with_priority)
    
    # Проверяем, нужно ли разбивать на чанки
    if num_chunks > 1:
        # ═══════════════════════════════════════════════════════════════
        # РЕЖИМ ЧАНКОВ: работаем с переданными чанками
        # ═══════════════════════════════════════════════════════════════
        print(f"📦 Разбиение на {num_chunks} чанков (по символам, max={chunk_max_chars}, перехлест={chunk_overlap_chars})")
        
        chunk_summaries = []  # Список кортежей: (start_idx, end_idx, summary_text, is_error)
        total_usage = {
            'prompt_tokens': 0,
            'completion_tokens': 0,
            'thinking_tokens': 0,
            'total_tokens': 0,
            'errors': []
        }
        errors_count = 0
        # Досчёт: удачные чанки прошлой попытки той же команды (по отпечатку
        # message_id; сдвинувшиеся не совпадут и посчитаются заново).
        resumed = resume_cache_lookup(core, resume_key, chunks)
        fresh_texts = {}   # позиция чанка -> текст (для кэша досчёта)
        fresh_usages = {}  # позиция чанка -> токены (для кэша досчёта)
        if resumed:
            print(f"♻️ Досчёт: {len(resumed)} из {num_chunks} чанков уже готовы (кэш), "
                  f"досчитываем остальные")
            await _safe_notify(
                notify,
                f"♻️ Досчёт: {len(resumed)} из {num_chunks} ч. уже готовы — "
                f"считаю остальные")
        
        # ── части одного чата: по одной или параллельно ─────────────────────
        # `CHUNK_PARALLEL` (LLM_CHUNK_PARALLEL в MODEL_CONFIG.txt) — сколько
        # частей одновременно. 1 — по одной: бесплатные уровни считают запросы
        # в минуту, и залп выжигает запас быстрее, чем обещают. Платный шлюз с
        # параллельными запросами (OpenCode GO) считает три части сразу, и
        # длинный чат ждём не втрое дольше, а примерно как одну часть.
        parallel = max(1, int(core.chunk_parallel or 1))
        ctx = SimpleNamespace(
            chat_id_str=chat_id_str, max_chars=max_chars,
            system_content=system_content, actual_model=actual_model,
            output_max_tokens=output_max_tokens,
            reasoning_effort=reasoning_effort,
            active_temperature=active_temperature,
            request_provider=request_provider, provider_label=provider_label)
        results = {}         # позиция части -> результат `_analyze_chunk`
        stop_reason = None   # 'quota' | 'overload' | 'payment' — остальное пропускаем
        deadline_failed = set()  # позиции частей, упавших по сроку запроса
        pending = [pos for pos in range(num_chunks) if pos not in resumed]

        async def run_chunk(pos):
            """Одна часть под пулом: маркер прогресса, стоп-флаги, результат."""
            nonlocal stop_reason
            # Маркер прогресса для дежурства: честная длинная работа доказывает,
            # что жива, между чанками (сессия 12). Best-effort, ран не роняет.
            if core.progress_hook is not None:
                try:
                    core.progress_hook()
                except Exception:
                    pass
            if stop_reason is not None:
                return
            chunk_messages, start_idx, end_idx = chunks[pos]
            found = await _analyze_chunk(pos + 1, num_chunks, chunk_messages,
                                         start_idx, end_idx, ctx, notify, core=core)
            results[pos] = found
            if found['stop'] and stop_reason is None:
                stop_reason = found['stop']

        if parallel <= 1:
            # Пауза между частями нужна только бесплатным уровням (запросы в
            # минуту); её значение — LLM_CHUNK_DELAY_SEC, по умолчанию 0.
            delay = max(0.0, float(core.chunk_delay_seconds or 0))
            for n, pos in enumerate(pending):
                await run_chunk(pos)
                if delay > 0 and n < len(pending) - 1:
                    print(f"   ⏳ Пауза {delay:g} секунд перед следующим чанком...")
                    await asyncio.sleep(delay)
        else:
            print(f"⚡ Части считаются параллельно: до {parallel} запросов одновременно")
            gate = asyncio.Semaphore(parallel)

            async def run_limited(pos):
                async with gate:
                    await run_chunk(pos)

            await asyncio.gather(*(run_limited(pos) for pos in pending))

        # ── сборка результата в порядке частей ────────────────────────────
        # Порядок здесь не косметика: `detail`, кэш досчёта, добой битых частей
        # и склейка тем ходят по позициям частей, а не по порядку завершения
        # запросов (в параллельном режиме он произвольный).
        for pos, (chunk_messages, start_idx, end_idx) in enumerate(chunks):
            if pos in resumed:
                # Готово в прошлой попытке: в API не ходим, токены приплюсовываем.
                cached_text, cached_usage = resumed[pos]
                print(f"\n♻️ Чанк {pos + 1} из {num_chunks} взят из кэша "
                      f"(сообщения {start_idx}-{end_idx}, без запроса к API)")
                for _k in ('prompt_tokens', 'completion_tokens',
                           'thinking_tokens', 'total_tokens'):
                    total_usage[_k] += (cached_usage or {}).get(_k, 0)
                chunk_summaries.append((start_idx, end_idx, cached_text, False))
                continue

            found = results.get(pos)
            if found is None:
                # Часть не отправлялась: обработка остановлена стоп-флагом.
                if stop_reason == 'payment':
                    reason = (f"нехватки денег на {provider_label}: резерв под "
                              f"потолок ответа не покрыт балансом")
                    reason_short = "нет денег на API"
                elif stop_reason == 'quota':
                    reason = "исчерпания квоты API"
                    reason_short = "квота API"
                else:
                    reason = (f"затяжной перегрузки сервера ({provider_label}, "
                              f"{_format_pause_sec(SERVER_OVERLOAD_PAUSE_SEC)} "
                              f"ожидания не помогли)")
                    reason_short = "перегрузка сервера"
                skipped_msg = f"⚠️ Чанк пропущен: обработка остановлена после {reason}"
                chunk_summaries.append((start_idx, end_idx, skipped_msg, True))
                errors_count += 1
                await _safe_notify(
                    notify,
                    f"📦 Чанк {pos + 1}/{num_chunks} — пропуск "
                    f"(остановка: {reason_short})")
                continue

            for _k in ('prompt_tokens', 'completion_tokens',
                       'thinking_tokens', 'total_tokens'):
                total_usage[_k] += (found['usage'] or {}).get(_k, 0)
            if found['is_error']:
                errors_count += 1
                if found.get('deadline'):
                    deadline_failed.add(pos)
                if found['error']:
                    total_usage['errors'].append(found['error'])
            else:
                fresh_texts[pos] = found['text']
                fresh_usages[pos] = found['usage']
            chunk_summaries.append((start_idx, end_idx, found['text'],
                                    found['is_error']))

        # Добой битых чанков (вариант C): секундный всплеск перегрузки к этому
        # моменту обычно проходит — по одной попытке после короткой паузы.
        # Каждый чанк добивается отдельно однопроходным режимом (рекурсия
        # всегда в 1 чанк, повтора внутри повтора нет). Добиваем только
        # genuine-ошибки API (текст с ❌; пропуски после стоп-флагов не трогаем)
        # и только без стоп-флагов: квоту, нехватку денег и затяжной шторм
        # паузой не лечат, а каждый 503 жжёт дневной лимит.
        # Срок запроса — не тот сбой, который лечит добой: часть, провисевшую
        # весь срок, не добиваем (см. `deadline` в `_analyze_chunk`). Остальные
        # ошибки — как раньше: одна попытка после паузы.
        if deadline_failed:
            stuck = ', '.join(str(pos + 1) for pos in sorted(deadline_failed))
            print(f"   ⏱️ Срок исчерпан у частей: {stuck} — добоя для них нет")
            await _safe_notify(
                notify,
                f"⏱️ Без добоя: части {stuck} не ответили за "
                f"{core.llm_request_deadline_sec} с")
        failed_for_redrive = [
            i for i, (_, _, text, is_err) in enumerate(chunk_summaries)
            if is_err and isinstance(text, str) and text.startswith('❌')
            and i not in deadline_failed
        ]
        if failed_for_redrive and stop_reason is None:
            print(f"\n🔁 Добой {len(failed_for_redrive)} битых чанков "
                  f"(пауза {CHUNK_REDRIVE_PAUSE_SEC}с, по одному)...")
            await _safe_notify(
                notify,
                f"🔁 Добой {len(failed_for_redrive)} бит. ч. "
                f"(пауза {CHUNK_REDRIVE_PAUSE_SEC}с)…")
            if core.progress_hook is not None:
                try:
                    core.progress_hook()
                except Exception:
                    pass
            await asyncio.sleep(CHUNK_REDRIVE_PAUSE_SEC)
            for n, list_idx in enumerate(failed_for_redrive):
                start_idx, end_idx, old_error, _ = chunk_summaries[list_idx]
                chunk_messages = next(
                    (c[0] for c in chunks if c[1] == start_idx and c[2] == end_idx), None)
                if chunk_messages is None:
                    print(f"   ⚠️ Добой пропущен: чанк {start_idx}-{end_idx} не найден")
                    continue
                if n > 0 and core.chunk_delay_seconds:
                    await asyncio.sleep(core.chunk_delay_seconds)
                print(f"\n📦 Добой чанка (сообщения {start_idx}-{end_idx})")
                healed, healed_usage = await create_summary(
                    [(chunk_messages, start_idx, end_idx)],
                    chat_id_str, model=model, use_reasoning=use_reasoning,
                    notify=notify, core=core
                )
                if healed and not healed.startswith('❌'):
                    chunk_summaries[list_idx] = (start_idx, end_idx, healed, False)
                    errors_count -= 1
                    try:
                        total_usage['errors'].remove(old_error)
                    except ValueError:
                        pass
                    if healed_usage:
                        total_usage['prompt_tokens'] += healed_usage.get('prompt_tokens', 0)
                        total_usage['completion_tokens'] += healed_usage.get('completion_tokens', 0)
                        total_usage['thinking_tokens'] += healed_usage.get('thinking_tokens', 0)
                        total_usage['total_tokens'] += healed_usage.get('total_tokens', 0)
                        fresh_usages[list_idx] = {
                            k: healed_usage.get(k, 0) for k in
                            ('prompt_tokens', 'completion_tokens',
                             'thinking_tokens', 'total_tokens')}
                    else:
                        fresh_usages[list_idx] = {'prompt_tokens': 0, 'completion_tokens': 0,
                                                  'thinking_tokens': 0, 'total_tokens': 0}
                    fresh_texts[list_idx] = healed
                    print(f"   ✅ Добой удался: чанк {start_idx}-{end_idx} досчитан")
                    await _safe_notify(
                        notify, f"✅ Добой: чанк {start_idx}-{end_idx} досчитан")
                else:
                    print(f"   ⚠️ Добой не помог, оставляем ошибку чанка {start_idx}-{end_idx}")
                    await _safe_notify(
                        notify, f"⚠️ Добой не помог: чанк {start_idx}-{end_idx}")
        
        # ═══════════════════════════════════════════════════════════════
        # Объединение саммари всех чанков
        # ═══════════════════════════════════════════════════════════════
        print(f"\n✅ Обработано {num_chunks} чанков")
        print(
            f"   📊 Токены (итог): промпт {total_usage['prompt_tokens']:,} + "
            f"ответ {total_usage['completion_tokens']:,} + "
            f"мышление {total_usage['thinking_tokens']:,} = "
            f"{total_usage['total_tokens']:,}"
        )
        if errors_count > 0:
            print(f"   ⚠️  Ошибок при обработке: {errors_count}")
        
        # Дедупликация тем, задвоенных перехлёстом соседних чанков
        # (один контроль на пару чанков, не более одного удаления на пару).
        chunk_summaries = dedupe_topics_across_chunks(chunk_summaries)

        # Глобальная сортировка тем по важности ПОСЛЕ склейки: границы
        # чанков — техническая нарезка под вход модели, а не смысловая
        # граница, поэтому темы всех неошибочных частей складываются
        # в один список и упорядочиваются один раз по полному множеству
        # сообщений. Ошибочные части — не темы, идут следом без изменений.
        lookup_all = build_message_lookup(chunks)
        topic_fragments = []
        error_sections = []
        for start_idx, end_idx, summary_text, is_error in chunk_summaries:
            if is_error:
                error_sections.append((start_idx, end_idx, summary_text))
            elif summary_text and str(summary_text).strip():
                topic_fragments.extend(
                    b for b in str(summary_text).split('\n---\n') if b.strip())

        # Формируем объединенный текст
        combined_parts = []
        combined_parts.append(f"📊 Обработано {total_messages} сообщений в {num_chunks} частях")
        if errors_count > 0:
            combined_parts.append(f"⚠️ Внимание: {errors_count} из {num_chunks} частей обработаны с ошибками")
        combined_parts.append("")

        if topic_fragments:
            combined_parts.append(
                '\n---\n'.join(rank_topic_blocks(topic_fragments, lookup_all)))
            combined_parts.append("")

        for err_idx, (start_idx, end_idx, summary_text) in enumerate(error_sections, 1):
            combined_parts.append("═══════════════════════════════════════")
            combined_parts.append(f"ЧАСТЬ {err_idx} (сообщения {start_idx}-{end_idx}): ⚠️ ОШИБКА")
            combined_parts.append("═══════════════════════════════════════")
            combined_parts.append(summary_text)
            combined_parts.append("")

        combined_summary = "\n".join(combined_parts)

        # Досчёт: кладём удачные чанки попытки в кэш (следующий повтор той же
        # команды возьмёт их без запросов). Промах кэша позже — полный пересчёт.
        if resume_key:
            resume_cache_store(core, resume_key, chunks, fresh_texts, fresh_usages)
        if detail is not None:
            detail.extend((s, e, bool(err)) for s, e, _t, err in chunk_summaries)

        return combined_summary, total_usage
    
    # ═══════════════════════════════════════════════════════════════════
    # ОБЫЧНЫЙ РЕЖИМ: все сообщения в одном запросе
    # ═══════════════════════════════════════════════════════════════════
    
    chunk_messages, start_idx, end_idx = chunks[0]
    
    # Формируем JSON
    optimized_structure = build_optimized_json_structure(chunk_messages, chat_id_str)
    messages_json = json.dumps(optimized_structure, ensure_ascii=False)
    
    # Проверяем размер и при необходимости ограничиваем
    if len(messages_json) > max_chars:
        print(f"⚠️  Данных слишком много ({len(messages_json)} символов)")
        print(f"   Максимум для модели {actual_model}: {max_chars} символов")
        
        # Защита от деления на ноль и слишком маленьких данных
        if len(messages_json) < 100:
            print("⚠️ Слишком мало данных для анализа")
            return "❌ Недостаточно данных для анализа", None
        
        ratio = max_chars / len(messages_json)
        limit = int(total_messages * ratio * 0.95)
        
        print(f"   📌 Решение: Берем последние {limit} сообщений (самые актуальные)")
        print(f"   ⚠️  ПОТЕРЯ ДАННЫХ: {total_messages - limit} старых сообщений не попадут в анализ")
        print(f"   💡 Рекомендация: уменьшите период анализа (например /analyze 12h вместо 24h)")
        
        chunk_messages_limited = chunk_messages[-limit:]
        optimized_structure = build_optimized_json_structure(chunk_messages_limited, chat_id_str)
        messages_json = json.dumps(optimized_structure, ensure_ascii=False)
    
    try:
        user_content = safe_str(f'Данные сообщений для анализа (JSON):\n\n{messages_json}')
        
        # Санитизация: удаляем NULL bytes которые могут быть проблемой
        user_content = user_content.replace('\x00', '')
        
        request_params = {
            'model': actual_model,
            'messages': [
                {'role': 'system', 'content': system_content},
                {'role': 'user', 'content': user_content}
            ],
            'temperature': active_temperature,
            'max_completion_tokens': output_max_tokens
        }

        if reasoning_effort is not None:
            request_params['reasoning_effort'] = reasoning_effort

        total_chars = len(system_content) + len(user_content)
        print(f"   📊 Размер запроса: {total_chars:,} символов")
        
        estimated_time = max(30, total_chars // 500)
        if estimated_time > 60:
            print(f"   ⏱️  Ожидаемое время обработки: ~{estimated_time} сек")
            print(f"   ⏳ Пожалуйста, подождите...")
        
        # Отправляем запрос
        response = await execute_gemini_request(core, request_params, notify=notify,
                                                provider=request_provider)
        summary = _first_choice_text(response)
        
        # Проверяем, что ответ содержит саммари, а не JSON
        if not is_valid_summary(summary):
            print("   ⚠️  Ответ содержит JSON вместо текста, применяем очистку...")
            summary = clean_summary_response(summary)
            print("   ✅ Ответ очищен и сконвертирован в текст")

        # Пустой ответ (content=None) — честная ошибка, а не успех:
        # иначе None упадёт у вызывателя на .startswith/.
        if not summary or not str(summary).strip():
            return (_empty_response_error(actual_model, response), None)

        # Порядок тем по важности (тот же ранкер, что и в многочанковом
        # пути; здесь множество сообщений — единственный чанк).
        summary = sort_topics_in_summary_text(
            summary, build_message_lookup([(chunk_messages, start_idx, end_idx)]))

        print("✅ Выжимка успешно создана")
        
        # Собираем статистику использования токенов
        usage_info = None
        if hasattr(response, 'usage'):
            usage = response.usage
            prompt_tokens = usage.prompt_tokens if hasattr(usage, 'prompt_tokens') else 0
            completion_tokens = usage.completion_tokens if hasattr(usage, 'completion_tokens') else 0
            total_tokens = usage.total_tokens if hasattr(usage, 'total_tokens') else 0
            usage_info = {
                'prompt_tokens': prompt_tokens,
                'completion_tokens': completion_tokens,
                # total_tokens включает мышление, completion_tokens — нет.
                'thinking_tokens': max(0, total_tokens - prompt_tokens - completion_tokens),
                'total_tokens': total_tokens
            }
            print(f"   📊 Использовано токенов:")
            print(f"      Промпт: {usage_info['prompt_tokens']}")
            print(f"      Ответ: {usage_info['completion_tokens']}")
            print(f"      Мышление: {usage_info['thinking_tokens']}")
            print(f"      Всего: {usage_info['total_tokens']}")
        
        return summary, usage_info
        
    except AuthenticationError as e:
        # Дословный текст Google, если он есть; шаблон — только фолбэк.
        text = format_api_error_diagnostic(e)
        error_msg = (f"❌ {text}" if text
                     else "❌ Ошибка доступа к Google AI Studio: "
                          "ключ недействителен или доступ ограничен.")
        print(error_msg)
        print(f"   Модель: {actual_model}")
        print(f"   Размер данных: {len(messages_json)} символов")
        print(f"   Тип ошибки: {type(e).__name__}")
        
        # Подробный traceback для отладки
        import traceback
        print("   Подробная трассировка:")
        traceback.print_exc()
        
        return error_msg, None
    except APIStatusError as e:
        status_code = getattr(e, 'status_code', None)
        if status_code == 401:
            error_msg = "❌ Ошибка доступа к Google AI Studio: ключ недействителен или доступ ограничен."
        elif status_code == 402:
            # OpenRouter: резерв под вход + потолок ответа больше баланса.
            # Шаблон «оплата Google» тут врал: провайдер может быть любой.
            text = format_api_error_diagnostic(e, 'HTTP 402')
            error_msg = (f"❌ Баланс {provider_label} не покрывает резерв "
                         f"под ответ: {text}" if text
                         else f"❌ Баланс {provider_label} не покрывает "
                              f"резерв под ответ (HTTP 402).")
        else:
            code_text = status_code if status_code is not None else "неизвестен"
            if status_code == 429:
                # Какая квота и когда сброс — прямо в текст для топика:
                # иначе дневной и поминутный 429 неразличимы.
                diag = format_quota_diagnostic(e)
                error_msg = (f"❌ Ошибка Google AI Studio ({diag})." if diag
                             else f"❌ Ошибка Google AI Studio (HTTP {code_text}).")
            else:
                # Все прочие статусы: дословный текст ответа Google, если он
                # есть; шаблон — только фолбэк (единый путь с 503).
                tag = '503' if is_server_overloaded(str(e)) else f'HTTP {code_text}'
                text = format_api_error_diagnostic(e, tag)
                error_msg = (f"❌ {text}" if text
                             else f"❌ Ошибка Google AI Studio (HTTP {code_text}).")
        
        print(error_msg)
        print(f"   Модель: {actual_model}")
        print(f"   Размер данных: {len(messages_json)} символов")
        print(f"   Тип ошибки: {type(e).__name__}")
        if status_code is not None:
            print(f"   HTTP статус: {status_code}")
        
        # Подробный traceback для отладки
        import traceback
        print("   Подробная трассировка:")
        traceback.print_exc()
        
        return error_msg, None
    except Exception as e:
        error_msg = f"❌ Ошибка при создании саммари ({type(e).__name__}): {e}"
        print(error_msg)
        print(f"   Модель: {actual_model}")
        print(f"   Размер данных: {len(messages_json)} символов")
        print(f"   Тип ошибки: {type(e).__name__}")

        # Подробный traceback для отладки (в stdout: в журнале Actions
        # виден целиком, в отличие от stderr-варианта print_exc).
        import traceback
        print("   Подробная трассировка:")
        print(traceback.format_exc())

        return error_msg, None
async def run_analysis_retried(resume_key=None, attempts=RETRY_MAX_ATTEMPTS,
                               pause_sec=RETRY_PAUSE_SEC, final_note=None,
                               progress_cb=None, **kwargs):
    """Анализ с повторами и досчётом для режимов без внешнего цикла.

    VPS-команда, VPS-планировщик, ручной --due: повтор той же задачи берёт
    готовые чанки и собранные сообщения из кэша досчёта (тот же resume_key
    на все попытки), в API ходят только битые. Последняя попытка публикует
    что есть (полное или честно помеченное частичное).

    Args:
        resume_key: Ключ досчёта; None — разовый сгенерированный на серию.
        attempts: Попыток всего (включая первую).
        pause_sec: Пауза между попытками.
        final_note: Строка в статистику финальной публикации частичного.
        progress_cb: async fn(n, attempts) перед попытками 2+ (заметки в чат).
        kwargs: Аргументы run_analysis.

    Returns:
        True — только полный успех. Иначе False (частичное опубликовано
        финалом либо тотальный провал).
    """
    key = resume_key or f"adhoc:{time.monotonic_ns()}"
    for n in range(1, attempts + 1):
        last = (n == attempts)
        if n > 1:
            print(f"🔁 Попытка {n}/{attempts} (досчёт по кэшу, ключ {key})")
            if progress_cb is not None:
                try:
                    await progress_cb(n, attempts)
                except Exception:
                    pass
        call_kw = dict(kwargs)
        if last and final_note and not call_kw.get('extra_stats_line'):
            call_kw['extra_stats_line'] = final_note
        try:
            ok = await run_analysis(
                resume_key=key,
                hold_partial=not last,
                **call_kw)
        except Exception as e:
            ok = False
            print(f"❌ Попытка {n}/{attempts} упала исключением: {e}")
        if ok is True:
            return True
        if not last:
            await asyncio.sleep(pause_sec)
    return False


async def run_analysis(chat_id, chat_name, username=None, hours=None, days=None,
                       limit=None,
                       range_start=None, range_end=None, time_range_start=None,
                       time_range_end=None, use_ai=True, post_to_source=False, post_as_telegram=False, scheduled=False,
                         resume_key=None, hold_partial=False, extra_stats_line=None,
                         notify=None, topic_id=None, publisher=None, usage_sink=None,
                         report_meta=None,
                         client=None, excluded_users=None, priority_users=None,
                         role=None, provider=None, model=None, delivery='telegraph',
                         max_messages=None, reply_markup=None,
                         truncation_markup=None, forum_topic_id=None,
                         min_messages=None, warn_few=False,
                         truncation_text=None, hold_truncation=False,
                         trim_reused=False, empty_text=None, *, core):
    """
    Ядро анализа: выполняет сбор сообщений, AI анализ и публикацию.

    Args:
        chat_id: ID чата
        chat_name: Имя чата (для отображения)
        username: Публичное @имя чата (без @), если оно есть. По нему цитаты
            переписываются в t.me/<username>/<id> — публичная ссылка, которая
            открывается у несостоящих в чате. Для приватного чата None.
        hours, days, limit, range_start, range_end, time_range_start, time_range_end: параметры сбора
        use_ai: True для /sum, False для /copy
        post_to_source: публиковать ли результат в исходном чате
        scheduled: True при вызове из планировщика
        resume_key: Ключ досчёта частичных сводок (см. create_summary).
            Повторная попытка той же команды досчитывает только битые чанки.
        hold_partial: Не публиковать частичный результат (с ошибками чанков),
            а вернуть маркер {'held_partial': True, ...} для повтора вызывателем.
            Полный успех и тотальный провал идут как раньше. Без hold частичное
            публикуется сразу и считается успехом (старое поведение VPS).
        extra_stats_line: Дополнительная строка в блок статистики (например,
            пометка об исчерпании попыток при финальной публикации частичного).
        notify: async fn(text) — краткая диагностика в канал (ход чанков,
            503-сон, добой). None — построится отправка в топик
            RESULTS_DESTINATION.
        topic_id: ID темы уже найден вызывателем (inbox резолвит её для
            стартового уведомления). None — найти здесь. Избавляет от
            повторного запроса к API и дубля 'Найдена существующая тема'.
        delivery: способ отдачи готового отчёта (шов stage-2): 'telegraph'
            (публикация в telegra.ph + ссылка), 'rich' (текст в чате как rich
            message), 'html' / 'md' (файл отчёта). Не 'telegraph' публикацию
            в telegra.ph пропускает: отчёт уходит выбранным способом.
        publisher: необязательный Bot API publisher (additive seam). Если задан,
            все исходящие сообщения идут через него в личку пользователю, темы
            не создаются, в RESULTS_DESTINATION ничего не уходит. None —
            прежнее поведение байт-в-байт.
        reply_markup: необязательная inline-клавиатура (aiogram) для кнопок
            под готовым саммари; садится на итоговое сообщение формата
            (последняя часть rich / файл отчёта / сообщение со ссылкой).
            Учитывается только вместе с `publisher`.
        usage_sink: необязательный dict, в который кладётся usage_info
            (prompt/completion/thinking/total_tokens, errors) + 'model' +
            'messages' (число сообщений, ушедших в модель после фильтрации) +
            'covered_messages' (сколько из них вошло в отчёт: части с ошибками
            не считаются, см. covered_messages). Additive: вызыватели, которым
            нужен расход токенов (бот-сервис), передают словарь; при None
            поведение не меняется. Возвращаемое значение НЕ меняется — его тип
            читает бот-сервис.
        report_meta: необязательный dict, куда кладётся язык обвязки отчёта
            ('chat_lang', см. detect_chat_lang). Он нужен бот-сервису:
            публикация в исходный чат идёт с шапкой на языке чата, а язык
            видит только ядро (оно читает сообщения). Additive: при None
            ничего не собирается.
        client: Telethon-клиент для чтения (шов stage-2 §2.1: два аккаунта-
            читателя, задания разных ролей идут параллельно). Передаётся из
            сервиса явным параметром; None — модульный telegram_client.
        excluded_users / priority_users: списки имён отправителей конкретного
            пользователя (шов stage-2 §2.2). None — модульные глобалы
            EXCLUDED_USERS / PRIORITY_USERS (файлы).
        role: 'admin' | 'guest' | None (шов stage-2 §2.3). Вместе с явными
            provider/model выбирает слот модели и параметры провайдера;
            None — активный глобальный провайдер (прежнее поведение).
        max_messages: необязательный потолок числа сообщений (шов квоты
            бот-сервиса). Если за период собрано больше, оставляются последние
            `max_messages` (порядок — от старых к новым), а в статистику и в
            прогресс уходит пометка об урезании. None — без потолка.
        truncation_markup: необязательная клавиатура (aiogram) под пометкой о
            квоте — сообщение notify с `kind='truncation'`. Ставится только
            publisher-у: у Telethon-пути кнопок нет. None — без кнопки.
        truncation_text: необязательная функция (requested, kept) -> строка —
            ОДИН текст пометки об урезании. Живёт у вызывателя, потому что
            только он знает язык пользователя и держит ту же фразу на своём
            экране-подтверждении (бот-сервис: ключ `sum.truncate`). None —
            пометка не отправляется: вызыватель уже спросил сам (счётчик
            периода на экране) и второй раз повторять не нужно.
        hold_truncation: True — не резать и не считать, а ОСТАНОВИТЬСЯ перед
            моделью, отдав вызывателю числа (`usage_sink['hold_truncation']`):
            собранного больше остатка, пусть человек сам решит — отменить,
            взять другой период или продолжить с последними N. Собранные
            сообщения остаются в кэше досчёта (`resume_key`) для «продолжить».
            Ничего не списывается и токены не тратятся. False — прежнее
            поведение (урезать и идти дальше).
        trim_reused: True — взять из кэша досчёта не «как есть», а обрезать
            под ТЕКУЩИЙ запрос (`_reuse_apply_request`): чтение было собрано
            под прошлый, более широкий запрос, и под новый его достаточно
            обрезать, а не читать чат заново. Вызыватель (runner) включает это
            только когда новый запрос — подмножество прочитанного. False —
            прежнее поведение (кэш берётся как есть).
        forum_topic_id: необязательный ID темы форума (id корневого сообщения
            темы). Задан — читается только эта тема, а не смешанная лента
            (шов бота-сервиса для форумов). None — прежнее поведение.
        min_messages: необязательный аварийный минимум сообщений для дайджеста.
            Если бюджет урезал собранные сообщения ниже него — модель не
            вызывается, а `usage_sink['too_few']` получает {'kept','requested'};
            вызыватель сам говорит пользователю, сколько сообщений не хватает.
            Пользователю про сам минимум не сообщается.
        warn_few: предупредить в канал, если за период в чате меньше
            `min_messages` сообщений при ДОСТАТОЧНОМ бюджете (тихий чат).
            Дайджест при этом делается: нехватки нет, решает пользователь.
        empty_text: необязательный текст, который заменяет стандартное «не
            найдено сообщений», когда за период не собрано НИ ОДНОГО текстового
            сообщения. Шов бот-сервиса: он знает язык пользователя и говорит
            факт — чат подключён, но за период сообщений нет. None — прежняя
            строка.

    Returns:
        True — полный успех (опубликовано); False — провал (повторяемо);
        dict с held_partial — частичное при hold_partial (повторяемо,
        не опубликовано); dict с published_partial — частичное, опубликованное
        с маркировкой (финалы без внешнего цикла; тоже не успех).
    """
    try:
        # Тему мог уже найти вызыватель (inbox резолвит её для стартового
        # уведомления) — повторный запрос к API и дубль в логе не нужны.
        # Bot API publisher не имеет тем: topic_id не нужен вовсе.
        if publisher is not None:
            topic_id = None
        elif topic_id is None:
            topic_id = await get_or_create_topic(chat_name, core=core)

        # Диагностика в канал: по умолчанию — в тот же топик, куда уйдёт
        # итог. Никогда не роняет анализ (ошибки отправки гасятся внутри).
        if notify is None:
            if publisher is not None:
                async def notify(text, kind=None, missing=None):
                    try:
                        # `truncation_markup` may be a keyboard or a factory
                        # taking the shortfall, so the top-up button can name
                        # how many messages are missing (02.12.2026).
                        markup = None
                        if kind == "truncation":
                            markup = (truncation_markup(missing)
                                      if callable(truncation_markup)
                                      else truncation_markup)
                        await publisher.send_text(
                            text, parse_mode=None, reply_markup=markup)
                    except Exception as e:
                        print(f"⚠️ Прогресс в Bot API не ушёл: {e}")
            else:
                # Telethon-путь (снятые режимы): кнопок у сообщения нет,
                # `kind` принимается ради общего шва и игнорируется.
                async def notify(text, kind=None, missing=None):
                    try:
                        await core.telegram_client.send_message(
                            core.results_destination, text, reply_to=topic_id)
                    except Exception as e:
                        print(f"⚠️ Прогресс в канал не ушёл: {e}")
        
        if scheduled:
            action = "анализ" if use_ai else "экспорт"
            status_msg = f"🔄 Запланированный {action} чата '{chat_name}'..."
            await _emit(core, publisher, core.results_destination, status_msg, reply_to=topic_id)
        # Собираем сообщения. Повтор той же команды (тот же resume_key) берёт
        # ТОТ ЖЕ собранный JSON из кэша досчёта, а не грузит заново: иначе в
        # живом чате нарезка чанков сдвинется и готовое не переиспользуется.
        reused = resume_cache_take_messages(core, resume_key)
        if reused is not None:
            messages_data, chat_id_str, period_start_date = reused
            if trim_reused:
                # Collected for an EARLIER, WIDER request: cut it to THIS one
                # instead of walking the chat's history again. The caller only
                # asks for this when the new request is a subset of the read
                # (`runner._reusable_read`), so the cut is exact within it.
                before = len(messages_data)
                messages_data = _reuse_apply_request(
                    messages_data, hours=hours, days=days, limit=limit)
                if messages_data:
                    period_start_date = messages_data[0].get(
                        'date', period_start_date)
                print(f"♻️ Досчёт: {len(messages_data)} из {before} сообщений "
                      f"переиспользованы под новый запрос (без загрузки)")
            else:
                print(f"♻️ Досчёт: {len(messages_data)} сообщений взяты из "
                      f"прошлой попытки (без повторной загрузки)")
        else:
            messages_data, chat_id_str, period_start_date = await collect_messages(core, 
                chat_id,
                hours=hours,
                days=days,
                limit=limit,
                range_start=range_start,
                range_end=range_end,
                time_range_start=time_range_start,
                time_range_end=time_range_end,
                client=client,
                forum_topic_id=forum_topic_id
            )
            resume_cache_store_messages(core, resume_key, messages_data, chat_id_str,
                                        period_start_date)
        
        if not messages_data:
            await _emit(core, 
                publisher, core.results_destination,
                empty_text or (
                    f"❌ За указанный период не найдено сообщений в чате "
                    f"'{chat_name}'"),
                reply_to=topic_id,
                reply_markup=reply_markup
            )
            # Штатная ситуация, а не сбой: задание «отработано» (отчёт уже отправлен),
            # повтор в пределах окна бессмыслен. True — штатный исход (отчёт отправлен).
            return True

        # Шов квоты: остаток лимита сообщений (бот-сервис). Если за период
        # сообщений больше, чем осталось, оставляем последние N (сортировка —
        # от старых к новым), чтобы саммари уложилось в оплаченную квоту.
        if max_messages is not None and 0 < int(max_messages) < len(messages_data):
            requested = len(messages_data)
            kept = int(max_messages)
            # Ниже аварийного минимума дайджест не делаем: почти пустой отчёт
            # бесполезен, а вызов модели стоит денег. Пользователю об этом
            # минимуме НЕ сообщаем — сервис скажет только, сколько сообщений
            # не хватает до его запроса (правило владельца, 02.12.2026).
            if min_messages and kept < int(min_messages):
                # `truncated` ставим и при отказе: владелец хочет получать
                # тревогу «саммари урезано» и о таком случае (02.12.2026).
                if usage_sink is not None:
                    usage_sink['truncated'] = {'kept': kept,
                                               'requested': requested}
                    usage_sink['too_few'] = {'kept': kept,
                                             'requested': requested}
                return False
            # Придержать: НЕ тратить токены, пока человек не решил (отменить /
            # взять другой период / продолжить с последними N). Собранные
            # сообщения остаются в кэше досчёта (`resume_key`), поэтому
            # «продолжить» достраивает на уже прочитанном, без второго чтения.
            # Числа уходят вызывателю, вопрос рисует он (`hold_truncation`).
            if hold_truncation:
                if usage_sink is not None:
                    usage_sink['hold_truncation'] = {
                        'kept': kept, 'requested': requested,
                        # The newest id of what was read: the caller's «is this
                        # copy still complete?» check (a cheaper proof than a
                        # time bound, see runner._read_is_current_safe).
                        'top_id': (messages_data[-1].get('message_id')
                                   if messages_data else None)}
                return False
            messages_data = messages_data[-kept:]
            period_start_date = messages_data[0].get('date', period_start_date)
            print(f"✂️ Квота: саммари урезано до {kept} "
                  f"из {requested} сообщений")
            # `truncated` ставим и при отказе: владелец хочет получать тревогу
            # «саммари урезано» и о таком случае (решение 02.12.2026).
            if usage_sink is not None:
                usage_sink['truncated'] = {'kept': kept, 'requested': requested}
            if truncation_text is not None:
                # The ONE notice of the cut: the caller owns the wording (its
                # own screen asks with the same sentence), the core owns the
                # numbers and the moment — right after the read, before the
                # model, so the note reaches the user ahead of the digest.
                await _safe_notify(
                    notify, truncation_text(requested, kept),
                    kind="truncation",
                    missing=max(0, requested - kept))
        elif (warn_few and min_messages
              and 0 < len(messages_data) < int(min_messages)):
            # Тихий чат, а не урезанный бюджет: запрос не превышен, делать
            # дайджест не мешаем. Но человек мог не заметить, что за период
            # всего несколько сообщений, — предупреждаем (02.12.2026).
            if usage_sink is not None:
                usage_sink['few_in_chat'] = len(messages_data)
            await _safe_notify(
                notify,
                f"⚠️ За указанный период в чате мало сообщений "
                f"(всего {len(messages_data)}). Саммари будет коротким.")

        if use_ai:
            # Шов stage-2 §2.3: слот модели роли (или активные глобалы)
            # один раз, все решения ниже идут от фактического провайдера.
            # Резерв (общий для ролей): если у провайдера слота не осталось
            # живых ключей, саммари уходит на настроенную резервную модель —
            # лучше чужая модель, чем пустой ответ гостю.
            (active_provider, active_model, active_effort,
             _active_chunk, switched_from) = resolve_model_with_reserve(core, 
                role, provider, model)
            if switched_from:
                print(f"🚑 Резерв: у {switched_from} нет живых ключей — "
                      f"считаю на {provider_display_name(core, active_provider)} "
                      f"({active_model})")
                if usage_sink is not None:
                    usage_sink['reserve'] = {'from': switched_from,
                                             'provider': active_provider,
                                             'model': active_model}
            # Ключ на это саммари — следующий по кругу (см.
            # select_api_key_for_new_summary): одновременные саммари разных
            # пользователей расходятся по разным ключам, а не делят один.
            chosen_key = select_api_key_for_new_summary(core, active_provider)
            if active_provider != 'google':
                print(f"🔑 Провайдер{'а роли' if role else ''}: "
                      f"{provider_display_name(core, active_provider)} "
                      f"(ключ {chosen_key or get_active_llm_key_masked(core, active_provider)})")
        
        # Оптимизируем сообщения (фильтруем шум). Шов §2.2: списки конкретного
        # пользователя; None — модульные файлы EXCLUDED/PRIORITY_USERS.
        optimized_messages = optimize_messages(core, 
            messages_data, chat_id_str,
            excluded_users=excluded_users, priority_users=priority_users)

        # Шов учёта: число сообщений, реально ушедших в модель (квота в
        # сообщениях у бот-сервиса). Additive: тип возврата не меняется.
        if usage_sink is not None:
            usage_sink['messages'] = len(optimized_messages)

        # Язык обвязки отчёта: по нему строятся шапка, служебные строки и
        # подписи частей (шапка уходит и в исходный чат — см. report_text).
        # Здесь это ПРЕДВАРИТЕЛЬНАЯ оценка — на случай раннего выхода (сбой,
        # пустая выборка), когда готового саммари ещё нет. Итоговое значение
        # берётся из самого саммари (см. ниже, после генерации): текст — то,
        # что читает человек, и обвязка обязана совпадать с ним.
        report_lang = detect_chat_lang(
            msg.get('text') or msg.get('t') or '' for msg in optimized_messages)
        if report_meta is not None:
            report_meta['chat_lang'] = report_lang
        
        # Подсчитываем уникальные внешние URL (без t.me)
        url_count, url_messages = count_messages_with_urls(optimized_messages)
        if url_count > 0:
            print(f"\n📎 Найдено внешних URL: {url_count}")
        
        # Разбиваем сообщения на чанки заранее (используется и для предупреждения, и для анализа)
        # Используем разбиение по символам вместо количества сообщений
        summary_model = active_model if use_ai else None
        model_config = get_model_generation_config(core, 
            summary_model, provider=active_provider) if summary_model else {
            'chunk_max_chars': CHUNK_MAX_CHARS,
            'chunk_overlap_chars': CHUNK_OVERLAP_CHARS,
        }
        chunks = split_messages_by_chars(
            optimized_messages,
            max_chars=model_config['chunk_max_chars'],
            overlap_chars=model_config['chunk_overlap_chars']
        )
        num_chunks = len(chunks)

        # Предупреждение о больших запросах (особенно для AI анализа).
        # Первая попытка всегда предупреждает. Повторы досчёта (готовые
        # чанки уже лежат в кэше) и финальная сборка частичного — нет:
        # там оценка времени не про новые запросы.
        resumed_ready = resume_cache_lookup(core, resume_key, chunks)
        # Оценка полного времени (AI + паузы + публикация) считается всегда,
        # когда есть AI-анализ: она же — база предела прогона (см. run_limit_sec
        # ниже). Печать предупреждения — отдельно: на досчёте из кэша она не про
        # новые запросы.
        wait_time_seconds = 0
        if use_ai:
            wait_time_seconds = estimate_total_ai_processing_seconds(core, 
                chunks,
                use_ai=use_ai,
                use_html_export=core.use_html_export,
                thinking=core.use_reasoning
            )
        if use_ai and not resumed_ready:
            if wait_time_seconds > 0:
                minutes, seconds = divmod(wait_time_seconds, 60)
                if minutes:
                    eta = f"примерно {minutes} мин" + (f" {seconds} сек" if seconds else "")
                else:
                    eta = f"примерно {seconds} сек"
            else:
                eta = "несколько минут"

            if num_chunks > 1:
                await _emit(core, 
                    publisher, core.results_destination,
                    f"⚠️ Большой объем сообщений ({len(messages_data)}). "
                    f"Будет выполняться в {num_chunks} {plural_stages(num_chunks)}, "
                    f"обработка займёт {eta}.\n",
                    reply_to=topic_id
                )
            else:
                await _emit(core, 
                    publisher, core.results_destination,
                    f"📊 Начинаю анализ чата «{chat_name}»: {len(messages_data)} "
                    f"сообщений, обработка займёт {eta}.",
                    reply_to=topic_id
                )
        
        if not optimized_messages:
            await _emit(core, 
                publisher, core.results_destination,
                f"⚠️ После фильтрации не осталось сообщений.\n"
                f"Загружено: {len(messages_data)}, все отфильтрованы.",
                reply_to=topic_id,
                reply_markup=reply_markup
            )
            # Штатная ситуация: slot отработан (отчёт отправлен), повторять не нужно.
            return True
        
        # Ветвление: с AI или без
        missing_ranges = []  # диапазоны чанков с ошибками (только /sum)
        if use_ai:
            # Предел на весь прогон — страховка от «застрял, но молчит»:
            # оценка времени × запас на повторы, 503-паузы и добой, с полом.
            # Пол выше срока одного запроса (LLM_REQUEST_DEADLINE_SEC)
            # намеренно: тогда зависшая часть успевает стать ошибкой части
            # (отчёт с пометкой о неполноте), а не обрывает прогон целиком.
            # Внешняя страховка того же смысла живёт в бот-сервисе
            # (BOT_SUMMARY_TIMEOUT_SEC): сюда доходит, только если предел ниже.
            run_limit_sec = max(RUN_DEADLINE_MIN_SEC,
                                RUN_DEADLINE_FACTOR * wait_time_seconds)
            # Режим /sum - анализ с AI
            chunk_detail = []
            try:
                summary, usage_info = await asyncio.wait_for(
                    create_summary(
                        chunks, chat_id_str, model=active_model,
                        use_reasoning=core.use_reasoning, resume_key=resume_key,
                        detail=chunk_detail, notify=notify,
                        provider=active_provider, priority_users=priority_users, core=core),
                    timeout=run_limit_sec)
            except (asyncio.TimeoutError, TimeoutError):
                limit_txt = _format_pause_sec(run_limit_sec)
                print(f"⏱️ Предел прогона исчерпан ({limit_txt}) — прерываю")
                await _emit(core, 
                    publisher, core.results_destination,
                    f"⏱️ Анализ прерван: превышен предел времени ({limit_txt}). "
                    f"Попробуйте меньший период.",
                    reply_to=topic_id
                )
                resume_cache_drop(core, resume_key)
                return False
            # Additive sink: отдаём фактический расход наружу (бот-сервис),
            # не меняя тип возвращаемого значения (его читает бот-сервис).
            if usage_sink is not None:
                if usage_info:
                    usage_sink.update(usage_info)
                usage_sink['model'] = active_model
                usage_sink['provider'] = active_provider
            missing_ranges = [(s, e) for s, e, is_err in chunk_detail if is_err]
            # Шов учёта (квота в сообщениях у бот-сервиса): сколько из ушедших
            # в модель сообщений реально вошло в отчёт. Часть части может быть
            # потеряна — отказ провайдера, свой срок, стоп-флаг — и платить за
            # неё нечестно (живой случай 2026-11-16: 908 в запросе, отчёт по
            # 465, списано 908). Ключ появляется только когда части вообще
            # считались: при одной части и на пути без AI весь запрос либо
            # удачен целиком, либо прогон возвращает ошибку и не списывается.
            if usage_sink is not None and chunk_detail:
                usage_sink['covered_messages'] = covered_messages(chunk_detail)

            # Проверяем, что summary не является сообщением об ошибке
            if summary.startswith('❌'):
                # Если получили ошибку, отправляем её пользователю и выходим
                if _is_timeout_text(summary):
                    hint = ("⚠️ Модель думала дольше предела ожидания (600 с). "
                            "Повтор идёт сам по внешнему циклу.")
                elif ('connection error' in summary.lower()
                        or 'APIConnectionError' in summary):
                    hint = ("⚠️ Соединение с моделью оборвалось. "
                            "Повтор идёт сам по внешнему циклу.")
                else:
                    hint = ("⚠️ Анализ прерван. Попробуйте позже "
                            "или уменьшите количество сообщений.")
                await _emit(core, 
                    publisher, core.results_destination,
                    f"{summary}\n\n{hint}",
                    reply_to=topic_id
                )
                resume_cache_drop(core, resume_key)
                return False

            if missing_ranges and hold_partial:
                # Частичное при досчёте: не публикуем и не засчитываем успех —
                # вызыватель повторит команду, взяв готовые чанки из кэша.
                print(f"   ⏳ Частично: {len(missing_ranges)} из {len(chunk_detail)} "
                      f"частей с ошибками — держим для досчёта "
                      f"(resume_key={resume_key})")
                return {'held_partial': True, 'errors': len(missing_ranges)}
            resume_cache_drop(core, resume_key)
            
            summary = enrich_summary_with_timestamps(summary, optimized_messages, period_start_date)
            # Шаблон держит ключевую мысль темы курсивом, но модель может её не
            # разметить; доводим разметку до шаблона — иначе курсив теряется во
            # всех форматах сразу (rich, HTML, .md, telegra.ph).
            summary = ensure_key_ideas_italic(summary)
            # Публичные ссылки: t.me/c/... открывается только участникам;
            # t.me/<username>/<id> — всем. После разборов, которые читают id
            # из ссылки (метки времени, курсив, дедуп).
            summary = public_citation_links(summary, chat_id_str, username)

            # Итоговый язык обвязки — язык готового саммари. Модель уже решила,
            # на каком языке писать (PROMPT.txt: «dominant language of the chat
            # messages»), и обвязка должна совпадать с текстом, который читает
            # человек. Счёт по выборке сообщений ошибался на коротких окнах:
            # одно длинное англоязычное сообщение перевешивало десяток
            # коротких русских, и заголовок выходил английским при русском
            # тексте (проверено на чате «Startech Сообщество», 19.11).
            report_lang = detect_chat_lang([summary])
            if report_meta is not None:
                report_meta['chat_lang'] = report_lang

            # Подсчитываем количество тем (по разделителю "---")
            # Темы разделяются строкой "---" на отдельной строке
            # Количество тем = количество разделителей + 1 (если есть хотя бы одна тема)
            separator_count = summary.count('\n---\n')
            topics_count = separator_count + 1 if separator_count > 0 or summary.strip() else 0
            
            # Вычисляем информацию о периоде (перед формированием статистики)
            period_info, period_start_time, period_end_time, period_start_dt, period_end_dt = calculate_period_info(
                messages_data, optimized_messages, period_start_date, label="анализа"
            )

            # Окно отчёта. Если период задан временем («3 часа», «2 дня»), в
            # шапке и статистике стоит именно он: читатель видит то, что
            # заказывал, а не то, как повезло с активностью чата. Мера по
            # собранным сообщениям давала окно короче (запрошены 6 часов, а
            # первое сообщение — 3 часа назад). Догруженные родительские
            # сообщения (те, на которые отвечают) в окно не входят вовсе: их
            # даты старше окна и отбрасываются в `calculate_period_info` и
            # `enrich_summary_with_timestamps`. У периодов-счётчиков («300»,
            # «600-800») и диапазонов от конца чата заданного окна нет — там
            # остаётся мера по сообщениям.
            requested_hours = None
            if not (limit or range_start or time_range_start) and (hours or days):
                requested_hours = max(
                    1, round(float(hours or 0) + 24 * float(days or 0)))
            if requested_hours:
                reference = datetime.now(MSK)
                period_start_dt = reference - timedelta(hours=requested_hours)
                period_end_dt = reference
                period_start_time = period_start_dt.strftime('%d.%m %H:%M')
                period_end_time = period_end_dt.strftime('%d.%m %H:%M')
                period_text = format_period_text(requested_hours, report_lang)
            else:
                period_text = ""
                if period_start_dt and period_end_dt:
                    delta = period_end_dt - period_start_dt
                    period_hours = abs(round(delta.total_seconds() / 3600))
                    period_text = format_period_text(period_hours, report_lang)
            
            # Добавляем информацию о токенах и стоимости
            prompt_tokens = None
            completion_tokens = None
            total_tokens = None
            total_cost = None
            
            if usage_info:
                prompt_tokens = usage_info['prompt_tokens']
                completion_tokens = usage_info['completion_tokens']
                total_tokens = usage_info['total_tokens']
                
                # Стоимость не рассчитываем без явных тарифов
                total_cost = None
            
            # Статистика чата (язык чата: цифры уходят и в личку заказчику, и
            # в исходный чат при публикации). Строки собираются один раз:
            # stats_message — для md/html/telegraph, а rich прячет те же цифры
            # в нижний спойлер страницы (см. deliver_report, rich_stats).
            msg_count = len(optimized_messages)
            stats_lines = [f"• {msg_count} "
                           f"{messages_word(report_lang, msg_count)}"]
            if topics_count > 0:
                stats_lines[0] += (f", {topics_count} "
                                   f"{report_text(report_lang, 'topics')}")
            if url_count > 0:
                stats_lines[0] += f", {url_count} URL"
            participants_count = len({msg.get('sender')
                                      for msg in optimized_messages
                                      if msg.get('sender')})
            if participants_count:
                stats_lines.append(report_text(
                    report_lang, 'participants', count=participants_count,
                    word=participants_word(report_lang, participants_count)))
            if period_text and period_start_time and period_end_time:
                stats_lines.append(report_text(
                    report_lang, 'period', text=period_text,
                    start=period_start_time, end=period_end_time))
            model_label = model_display_label(core, model=active_model,
                                              effort=active_effort)
            if usage_info and total_tokens:
                stats_lines.append("• " + report_text(
                    report_lang, 'tokens', label=model_label,
                    tokens=total_tokens))
                if prompt_tokens is not None and completion_tokens is not None:
                    stats_lines.append(report_text(
                        report_lang, 'tokens_split', prompt=prompt_tokens,
                        completion=completion_tokens))
            else:
                stats_lines.append(report_text(
                    report_lang, 'model', label=model_label))
            priority_found, excluded_found = filter_user_stats(core, 
                messages_data, excluded_users, priority_users)
            if priority_found or excluded_found:
                stats_lines.append(report_text(
                    report_lang, 'filters', priority=priority_found,
                    excluded=excluded_found))

            # Предупреждения (ошибки API, неполнота, пометка о досчёте) — то,
            # что владелец обязан увидеть, не раскрывая спойлеров: у rich они
            # уходят отдельным сообщением, у остальных форматов — под цифрами.
            warning_lines = []
            if usage_info and usage_info.get('errors'):
                warning_lines.append(report_text(report_lang, 'api_errors'))
                warning_lines.extend(
                    f"• {trim_text_for_telegram(error_text, max_length=500)}"
                    for error_text in usage_info['errors'][:3])
                if len(usage_info['errors']) > 3:
                    warning_lines.append(report_text(
                        report_lang, 'more_errors',
                        count=len(usage_info['errors']) - 3))
            if missing_ranges:
                # Честная маркировка неполноты: какие диапазоны не вошли.
                ranges_txt = ", ".join(f"{s}–{e}" for s, e in missing_ranges)
                warning_lines.append(report_text(
                    report_lang, 'incomplete', ranges=ranges_txt))
            if extra_stats_line:
                warning_lines.append(extra_stats_line)
            warnings_message = "\n".join(warning_lines)
            stats_message = "\n".join(stats_lines) + "\n"
            if warnings_message:
                stats_message += "\n" + warnings_message + "\n"
            # Шапка раздела тем вместе с окном анализа («Темы по популярности за
            # 3 часа»): окно живёт там, а не отдельной строкой — рядом с
            # подписью бота «За 3 часа» читалось как «бот собирал саммари три
            # часа». Точные даты и время идут в статистике (ключ 'period').
            board_header_text = topics_header_text(report_lang, period_text)
            board_header = f"<h4>{board_header_text}</h4>"
            rich_stats = {
                'lines': stats_lines,
                'title': report_text(report_lang, 'stats_title'),
                'warnings': warnings_message,
                'topics_header': board_header,
            }

            # Инвариант source_post_allowed: отчёт с ошибками API — только
            # в группу, в исходный чат уходит лишь полностью успешное саммари.
            has_api_errors = bool(usage_info and usage_info.get('errors'))
            if post_to_source and not source_post_allowed(post_to_source, has_api_errors):
                post_to_source = False
                print("⚠️  Саммари содержит ошибки API — дублирование в исходный чат отключено")
            
            # Убираем разделители чанков Gemini из саммари
            clean_summary = re.sub(r'📊 Обработано \d+ сообщений в \d+ частях\n\n?', '', summary)
            clean_summary = re.sub(r'⚠️ Внимание: \d+ из \d+ частей обработаны с ошибками\n\n?', '', clean_summary)
            clean_summary = re.sub(r'═+\nЧАСТЬ \d+ \(сообщения \d+-\d+\):.*?\n═+\n', '', clean_summary)

            # Шапка отчёта — окно анализа словами («За 3 часа»), и оно живёт в
            # заголовке раздела тем (см. `board_header` выше).
            full_content = clean_summary
            # Закомментировано: статистика токенов в конце статьи Telegraph
            # if usage_info and prompt_tokens is not None:
            #     full_content += f"\n\n---\n\n"
            #     full_content += f"📊 **Использовано токенов:**\n"
            #     full_content += f"• Промпт: {prompt_tokens:,}\n"
            #     full_content += f"• Ответ: {completion_tokens:,}\n"
            #     full_content += f"• Всего: {total_tokens:,}\n"
            #     full_content += f"💰 Стоимость: ${total_cost:.4f}\n"
            
            # Подпись бота — в конец содержимого, на языке отчёта (язык чата):
            # её несут и Telegraph, и .md/.html, и rich-сообщение в личке.
            bot_footer = bot_footer_markdown(report_lang)
            full_content += bot_footer
            
            def _split_content(items, separator, footer, max_size):
                res = []
                cur = []
                for item in items:
                    test = separator.join(cur + [item]) + footer
                    if telegraph_payload_size(convert_markdown_to_html(test)) > max_size and cur:
                        res.append(separator.join(cur))
                        cur = [item]
                    else:
                        cur.append(item)
                if cur:
                    res.append(separator.join(cur))
                return res

            article_title = report_title(report_lang, chat_name)

            if delivery != 'telegraph':
                # Свой формат отчёта: telegra.ph не задействован вовсе.
                await deliver_report(core, delivery, publisher, article_title,
                                     full_content, stats_message,
                                     core.results_destination,
                                     post_to_source=post_to_source,
                                     reply_markup=reply_markup,
                                     part_label=report_text(report_lang,
                                                            'part_of'),
                                     rich_stats=rich_stats,
                                     topics_header=board_header,
                                     plain_topics_header=board_header_text)
                print("✅ Анализ с AI успешно завершён")
                return True

            # Делим очищенный саммари на темы для публикации в Telegraph.
            # Меряем не байты HTML: библиотека шлёт JSON дерева узлов
            # (create_page → html_to_nodes → json_dumps), и CONTENT_TOO_BIG
            # считается по этой нагрузке (см. telegraph_payload_size).
            topics = [t.strip() for t in clean_summary.split('\n---\n') if t.strip()]

            def _split_into_parts(payload_limit):
                """Части по темам; крупная часть дробится по абзацам, затем по строкам."""
                result = []
                for part in _split_content(topics, '\n---\n', bot_footer, payload_limit):
                    if telegraph_payload_size(convert_markdown_to_html(part + bot_footer)) > payload_limit:
                        sub_topics = [p.strip() for p in part.split('\n\n') if p.strip()]
                        for sp in _split_content(sub_topics, '\n\n', bot_footer, payload_limit):
                            if telegraph_payload_size(convert_markdown_to_html(sp + bot_footer)) > payload_limit:
                                lines = [l for l in sp.split('\n') if l.strip()]
                                result.extend(_split_content(lines, '\n', bot_footer, payload_limit))
                            else:
                                result.append(sp)
                    else:
                        result.append(part)
                return result

            def _summary_parts_from(parts_list):
                if len(parts_list) > 1:
                    return [(f"{report_text(report_lang, 'part')} {i + 1}",
                             content, None, None)
                            for i, content in enumerate(parts_list)]
                return [(None, parts_list[0] if parts_list else clean_summary, None, None)]

            parts = _split_into_parts(MAX_TELEGRAPH_PAYLOAD)
            summary_parts = _summary_parts_from(parts)
            
            if len(summary_parts) > 1:
                if post_as_telegram:
                    print(f"📝 Публикация {len(summary_parts)} частей как Telegram-сообщений...")
                    # await _send_telegram_summary_parts(chat_name, chat_id, topic_id, summary_parts, bot_footer, post_to_source)
                    await send_summary_message(core, core.telegram_client, build_summary_stats_message(stats_message, f"📄 {report_title(report_lang, f'<b>{chat_name}</b>')} ({len(summary_parts)} {report_text(report_lang, 'parts')})\n\n"), topic_id, post_to_source=post_to_source, source_chat_id=chat_id, publisher=publisher, reply_markup=reply_markup, lang=report_lang)
                    if core.use_html_export:
                        html_file = create_html_report(article_title, full_content, author_name=report_text(report_lang, 'author'), topics_header=board_header)
                        if html_file:
                            await _emit_file(core, 
                                publisher, core.results_destination,
                                html_file,
                                reply_to=topic_id
                            )
                            print(f"✅ HTML отчет отправлен в Telegram")
                else:
                    # ═══════════════════════════════════════════════════════════════
                    # РЕЖИМ НЕСКОЛЬКИХ ЧАСТЕЙ: публикуем каждую часть отдельно в Telegraph
                    # ═══════════════════════════════════════════════════════════════
                    print(f"📝 Публикация {len(summary_parts)} частей в Telegraph...")
                    
                    # Создаем один аккаунт Telegraph для всех публикаций (избегаем flood control)
                    telegraph_client = await create_telegraph_account(report_text(report_lang, 'author'))
                    
                    article_urls = []
                    published_pages = []
                    current_limit = MAX_TELEGRAPH_PAYLOAD

                    async def _publish_parts(parts_to_publish):
                        """Публикует части по порядку.

                        Returns:
                            (article_urls, published_pages, too_big): too_big —
                            API отверг часть по размеру, набор надо переразбить.
                        """
                        urls, pages = [], []
                        for part_idx, (part_title, part_content, start_idx, end_idx) in enumerate(parts_to_publish, 1):
                            # Ссылка «назад» известна сразу (предыдущая часть уже
                            # опубликована); «вперёд» — только после публикации
                            # следующей, её дописываем вторым проходом.
                            prev_page = pages[-1] if pages else None
                            prev_part = (prev_page['num'], prev_page['url']) if prev_page else None
                            part_with_footer = build_part_page_content(
                                part_content, bot_footer, prev_part=prev_part)
                            part_article_title = (f"{report_title(report_lang, chat_name)} - "
                                                  f"{report_text(report_lang, 'part')} {part_idx}")

                            try:
                                part_url = await publish_to_telegraph(
                                    part_article_title,
                                    part_with_footer,
                                    author_name=report_text(report_lang, 'author'),
                                    telegraph_client=telegraph_client,
                                    raise_too_big=True,
                                    topics_header=board_header,
                                )
                            except TelegraphContentTooBig:
                                # Дальше публиковать нет смысла — набор будет
                                # переразбит целиком (см. цикл ниже).
                                print(f"   ❌ Часть {part_idx} отклонена API: CONTENT_TOO_BIG")
                                urls.append((part_title, None))
                                return urls, pages, True

                            if part_url:
                                urls.append((part_title, part_url))
                                pages.append({
                                    'num': part_idx,
                                    'url': part_url,
                                    'title': part_article_title,
                                    'body': part_content,
                                    'prev': prev_part,
                                })
                                print(f"   ✅ Часть {part_idx}: {part_url}")
                            else:
                                print(f"   ❌ Не удалось опубликовать часть {part_idx}")
                                urls.append((part_title, None))

                            # Пауза между публикациями (кроме последней части)
                            if part_idx < len(parts_to_publish):
                                print(f"   ⏳ Пауза 4 секунды перед следующей публикацией...")
                                await asyncio.sleep(4)
                        return urls, pages, False

                    for resplit in range(MAX_TELEGRAPH_RESPLITS + 1):
                        article_urls, published_pages, too_big = await _publish_parts(summary_parts)
                        if not too_big or resplit == MAX_TELEGRAPH_RESPLITS:
                            break
                        # API отверг часть по размеру, хотя наш замер был в норме:
                        # делим ВЕСЬ текст на N+1 частей (порог уменьшается
                        # пропорционально), а не только ту часть, на которой
                        # сработала ошибка. Страницы, созданные в этой попытке,
                        # остаются без ссылок — удалять их API не умеет.
                        target_count = len(summary_parts) + 1
                        current_limit = int(current_limit * len(summary_parts) / target_count)
                        print(f"⚠️  Переразбиваю весь текст на {target_count} частей "
                              f"(порог {current_limit} байт нагрузки)...")
                        summary_parts = _summary_parts_from(_split_into_parts(current_limit))
                    
                    # Второй проход: ссылка «вперёд» на каждой части, кроме
                    # последней опубликованной. Правка содержимого — единственный
                    # способ: адреса следующей части до её создания не существует.
                    for pos, page in enumerate(published_pages[:-1]):
                        if pos:
                            # Та же пауза, что и между публикациями.
                            await asyncio.sleep(4)
                        next_page = published_pages[pos + 1]
                        edited = await edit_telegraph_page(
                            page['url'],
                            page['title'],
                            build_part_page_content(
                                page['body'],
                                bot_footer,
                                prev_part=page['prev'],
                                next_part=(next_page['num'], next_page['url'])
                            ),
                            telegraph_client=telegraph_client,
                            topics_header=board_header,
                        )
                        if edited:
                            print(f"   🔗 Часть {page['num']}: добавлена ссылка на часть {next_page['num']}")
                        else:
                            print(f"   ⚠️  Часть {page['num']}: ссылка на часть {next_page['num']} не добавлена")
                    
                    # Формируем сообщение со ссылками на все части
                    if any(url for _, url in article_urls):
                        header = f"📄 {report_title(report_lang, f'<b>{chat_name}</b>')}\n"
                        # header += f"📊 Обработано в {len(summary_parts)} частях:\n\n"
                        
                        for part_title, part_url in article_urls:
                            if part_url:
                                header += f"• <a href=\"{part_url}\"><u>{part_title}</u></a>\n\n"
                            else:
                                header += (f"• {part_title} "
                                           f"({report_text(report_lang, 'pub_failed')})\n")
                        
                        header += "\n"
                        stats_message = build_summary_stats_message(stats_message, header)

                        # Не все части опубликованы — в исходный чат не дублируем.
                        unpublished = sum(1 for _, url in article_urls if not url)
                        if post_to_source and not source_post_allowed(post_to_source, False, unpublished):
                            post_to_source = False
                            print(f"⚠️  {unpublished} из {len(article_urls)} частей не опубликованы — дублирование в исходный чат отключено")

                        # Отправляем сообщение с ссылками (в destination и при необходимости в исходный чат)
                        await send_summary_message(core, 
                            core.telegram_client,
                            stats_message,
                            topic_id,
                            post_to_source=post_to_source,
                            source_chat_id=chat_id,
                            publisher=publisher,
                            reply_markup=reply_markup
                        )

                        # Если USE_HTML_EXPORT=true, создаем ОБЩИЙ HTML файл со всеми частями
                        if core.use_html_export:
                            html_file = create_html_report(article_title, full_content, author_name=report_text(report_lang, 'author'), topics_header=board_header)
                            
                            if html_file:
                                await _emit_file(core, 
                                    publisher, core.results_destination,
                                    html_file,
                                    reply_to=topic_id
                                )
                                print(f"✅ Общий HTML отчет отправлен в Telegram")
                            else:
                                await _emit(core, 
                                    publisher, core.results_destination,
                                    "⚠️ Не удалось создать HTML отчет",
                                    reply_to=topic_id
                                )
                    else:
                        # Все публикации провалились - сохраняем в файл
                        stats_message += f"\n⚠️ Не удалось опубликовать в Telegraph. Сохраняю в файл..."
                        filename = report_path(f"analysis {chat_name}", 'md',
                                               directory='.')
                        with open(filename, 'w', encoding='utf-8') as f:
                            f.write(markdown_for_viewers(full_content))
                        
                        await _emit_file(core, 
                            publisher, core.results_destination,
                            filename,
                            caption=report_text(
                                report_lang, 'full_caption',
                                chat_name=chat_name, topics=topics_count,
                                messages=len(optimized_messages)),
                            reply_to=topic_id
                        )
                        os.remove(filename)
                        
                        # Все публикации провалились — отчёт о сбое только в группу.
                        await send_summary_message(core, 
                            core.telegram_client,
                            build_summary_stats_message(stats_message),
                            topic_id,
                            post_to_source=False,
                            source_chat_id=chat_id,
                            publisher=publisher,
                            reply_markup=reply_markup
                        )
                
            else:
                if post_as_telegram:
                    # await _send_telegram_single(chat_name, chat_id, topic_id, full_content, post_to_source)
                    await send_summary_message(core, core.telegram_client, build_summary_stats_message(stats_message, f"📄 {report_title(report_lang, f'<b>{chat_name}</b>')}\n\n"), topic_id, post_to_source=post_to_source, source_chat_id=chat_id, publisher=publisher, reply_markup=reply_markup, lang=report_lang)
                    if core.use_html_export:
                        html_file = create_html_report(article_title, full_content, author_name=report_text(report_lang, 'author'), topics_header=board_header)
                        if html_file:
                            await _emit_file(core, 
                                publisher, core.results_destination,
                                html_file,
                                reply_to=topic_id
                            )
                            print(f"✅ HTML отчет отправлен в Telegram")
                else:
                    # ═══════════════════════════════════════════════════════════════
                    # ОБЫЧНЫЙ РЕЖИМ: одна публикация в Telegraph
                    # ═══════════════════════════════════════════════════════════════
                    single_article_title = article_title

                    article_url = await publish_to_telegraph(single_article_title, full_content, author_name=report_text(report_lang, 'author'), topics_header=board_header)
                    
                    if article_url:
                        # Вставляем заголовок с саммари в начало сообщения
                        header = f"📄 <a href=\"{article_url}\"><u>{report_title(report_lang, f'<b>{chat_name}</b>')}</u></a>\n\n"
                        stats_message = build_summary_stats_message(stats_message, header)

                        # отправляем сообщение с статистикой и ссылкой на Telegraph (в destination и при необходимости в исходный чат)
                        await send_summary_message(core, 
                            core.telegram_client,
                            stats_message,
                            topic_id,
                            post_to_source=post_to_source,
                            source_chat_id=chat_id,
                            publisher=publisher,
                            reply_markup=reply_markup
                        )

                        # Если USE_HTML_EXPORT=true, дополнительно создаем и отправляем HTML файл
                        if core.use_html_export:
                            html_file = create_html_report(single_article_title, full_content, author_name=report_text(report_lang, 'author'), topics_header=board_header)
                            
                            if html_file:
                                #  отправляем HTML файл отдельным сообщением
                                await _emit_file(core, 
                                    publisher, core.results_destination,
                                    html_file,
                                    reply_to=topic_id
                                )
                                print(f"✅ HTML отчет отправлен в Telegram")
                            else:
                                # Если не удалось создать HTML, отправляем просто статистику
                                await _emit(core, 
                                    publisher, core.results_destination,
                                    stats_message + "\n⚠️ Не удалось создать HTML отчет",
                                    reply_to=topic_id
                                )
                        

                    else:
                        # Если не удалось опубликовать в Telegraph, сохраняем в файл как запасной вариант
                        stats_message += f"\n⚠️ Не удалось опубликовать в Telegraph. Сохраняю в файл..."
                        filename = report_path(f"analysis {chat_name}", 'md',
                                               directory='.')
                        with open(filename, 'w', encoding='utf-8') as f:
                            f.write(markdown_for_viewers(full_content))
                        
                        await _emit_file(core, 
                            publisher, core.results_destination,
                            filename,
                            caption=report_text(
                                report_lang, 'full_caption',
                                chat_name=chat_name, topics=topics_count,
                                messages=len(optimized_messages)),
                            reply_to=topic_id
                        )
                        os.remove(filename)
                        
                        # Публикация провалилась — отчёт о сбое только в группу.
                        await send_summary_message(core, 
                            core.telegram_client,
                            build_summary_stats_message(stats_message),
                            topic_id,
                            post_to_source=False,
                            source_chat_id=chat_id,
                            publisher=publisher,
                            reply_markup=reply_markup
                        )
            
            print("✅ Анализ с AI успешно завершён")
        else:
            processed_label = build_processed_label(
                len(optimized_messages),
                range_start=range_start,
                range_end=range_end,
                time_range_start=time_range_start,
                time_range_end=time_range_end
            )

            # Режим /copy - экспорт без AI
            # Используем общую функцию для формирования структуры (такая же как в /sum)
            export_data = build_optimized_json_structure(
                optimized_messages,
                chat_id_str,
                chat_name=chat_name,
                total_messages=len(messages_data),
                filtered_messages=len(optimized_messages)
            )
            
            # Вычисляем информацию о периоде
            period_info, period_start_time, period_end_time, period_start_dt, period_end_dt = calculate_period_info(
                messages_data, optimized_messages, period_start_date, label="экспорта"
            )
            
            # Создаем JSON строку (компактный формат для внешнего анализа)
            json_export = json.dumps(export_data, ensure_ascii=False)
            
            # Сохраняем в файл
            filename = f"export_{chat_name.replace(' ', '_')}_{datetime.now(MSK).strftime('%Y%m%d_%H%M%S')}.json"
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(json_export)
            
            # Вычисляем длительность для caption
            period_text = ""
            if period_start_dt and period_end_dt:
                delta = period_end_dt - period_start_dt
                period_hours = abs(round(delta.total_seconds() / 3600))
                period_text = format_period_text(period_hours)
            
            # Формируем caption в компактном формате
            caption = f"📋 Экспорт завершен\n\n"
            caption += f"• Обработано: {processed_label}\n"
            if period_text and period_start_time and period_end_time:
                caption += f"• За {period_text} (с {period_start_time} по {period_end_time})\n"
            caption += f"\n💡 Готово для копирования в Google AI Studio!\n"
            caption += f"📊 Формат: JSON v2.0 (s/t/r)"
            
            # Отправляем файл
            await _emit_file(core, 
                publisher, core.results_destination,
                filename,
                caption=caption,
                reply_to=topic_id
            )
            
            # Удаляем временный файл
            os.remove(filename)
            
            print(f"✅ Экспорт завершен: {len(optimized_messages)} сообщений")

        if missing_ranges:
            # Опубликованное частичное — не успех: вызыватели с проверкой
            # `is True` пойдут в повтор/провал, а не в зачёт.
            return {'published_partial': True, 'errors': len(missing_ranges)}
        return True

    except Exception as e:
        error_msg = f"❌ Ошибка при выполнении анализа: {e}"
        print(error_msg)
        import traceback
        traceback.print_exc()

        # Bot API publisher: тем нет, в RESULTS_DESTINATION не пишем.
        if publisher is not None:
            try:
                await publisher.send_text(error_msg)
            except Exception:
                pass
            return False

        try:
            topic_id = await get_or_create_topic(chat_name, core=core)
            await core.telegram_client.send_message(core.results_destination, error_msg, reply_to=topic_id)
        except:
            await core.telegram_client.send_message(core.results_destination, error_msg)
        return False
