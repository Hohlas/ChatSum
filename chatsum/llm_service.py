"""LLM provider/model semantics, MODEL_CONFIG.txt handling, provider clients
and key rotation, and the request loop (step 4d-2).

Every function takes the application object (`self`, a ChatSumBot) as its
first argument; main.py imports them and binds each onto ChatSumBot
(`ChatSumBot.<name> = <name>`), so they run as instance methods. Nothing here
imports main.py: shared helpers come from chatsum.constants / textutil /
llm_diagnostics / llm_keys.
"""
import asyncio
import os
import time

from openai import APIStatusError, AsyncOpenAI, AuthenticationError

from chatsum import llm_keys
from chatsum.chunking import chunk_overlap_for
from chatsum.constants import (
    ACTIVE_SECTION_HEADER,
    ACTIVE_SECTION_TITLE,
    ALLOWED_LLM_PROVIDERS,
    ALLOWED_REASONING_EFFORTS,
    DEFAULT_CHUNK_MAX_CHARS,
    LLM_KEY_ENV_BASE,
    MODEL_CHOICES,
    MODEL_COMMAND_RE,
    MODEL_KEYS,
    PROVIDER_BASE_URL,
    PROVIDER_BLOCK_HEADERS,
    PROVIDER_DISPLAY,
    REASONING_CHOICES,
)
from chatsum.llm_diagnostics import (
    _affordable_output_tokens,
    _is_connection_error,
    _is_timeout_text,
    _log_response_headers,
    extract_api_error_message,
    is_quota_rate_limit,
    is_server_overloaded,
    is_transient_server_error,
    should_rotate_key_for_error,
)
from chatsum.textutil import _format_pause_sec, mask_api_key


# Имя ключа effort в MODEL_CONFIG.txt на провайдера — для подписей в TG:
# владелец видит не только значение, но и где его править.
REASONING_EFFORT_KEYS = {
    'google': 'GEMINI_REASONING_EFFORT',
    'openrouter': 'OPENROUTER_REASONING_EFFORT',
    'nvidia': 'NVIDIA_REASONING_EFFORT',
    'opencode': 'OPENCODE_REASONING_EFFORT',
    'tokenharbor': 'TOKENHARBOR_REASONING_EFFORT',
}


def normalize_llm_provider(value):
    """'Google ' → 'google'; мусор → None (вызыватель решает фолбэк). Чистая."""
    try:
        v = str(value or '').strip().lower()
    except Exception:
        return None
    return v if v in ALLOWED_LLM_PROVIDERS else None


def _live_key(line):
    """Имя ключа у живой строки ('KEY=значение' → 'KEY'); иначе None.

    Живая = непустая и не комментарий. Чистая.
    """
    s = line.strip()
    if not s or s.startswith('#') or '=' not in s:
        return None
    return s.split('=', 1)[0].strip().upper()


def _model_from_lines(lines, provider):
    """Значение <ПРЕФИКС>_MODEL= из строк файла (первое вхождение) или ''.

    Первое вхождение — это копия в блоке: она всегда выше хвостовой. Чистая.
    """
    key = MODEL_KEYS.get(provider)
    if key is None:
        return ''
    for line in lines:
        if _live_key(line) == key:
            return line.split('=', 1)[1].split('#', 1)[0].strip()
    return ''


def _insert_into_provider_block(lines, provider, model_line):
    """Вставляет строку модели первой живой строкой блока провайдера.

    Блок ищется по заголовку из PROVIDER_BLOCK_HEADERS. Возвращает False,
    если заголовка нет: тогда вызыватель дописывает строку в конец файла
    (поведение до этой правки). Меняет lines на месте; файл не читает.
    """
    anchor = PROVIDER_BLOCK_HEADERS.get(provider)
    if anchor is None:
        return False
    header_idx = None
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith('#') and anchor in s:
            header_idx = i
            break
    if header_idx is None:
        return False
    for i in range(header_idx + 1, len(lines)):
        s = lines[i].strip()
        if not s:
            continue
        if s.startswith('#'):
            if '═══' in s:
                # Дошли до следующего блока: у этого живых строк нет.
                lines.insert(i, model_line)
                return True
            continue
        lines.insert(i, model_line)
        return True
    lines.append(model_line)
    return True


def _write_active_section(lines, provider, model):
    """Переписывает хвостовой раздел «АКТИВНАЯ МОДЕЛЬ» целиком.

    Внутри остаются ровно две живые строки: LLM_PROVIDER=<provider> и
    <ПРЕФИКС>_MODEL=<model>. Живые строки прежнего содержимого (в том числе
    копия модели прошлого провайдера) удаляются, а комментарии-пояснения
    раздела сохраняются: они документация, а не данные. Строка LLM_PROVIDER
    должна остаться в файле одна, поэтому чистится по всему файлу, а не
    только внутри раздела (PROVIDER / ACTIVE_PROVIDER — наследие). Заголовка
    раздела нет — дописываем его, файл самолечится. Меняет lines на месте;
    файл не читает.
    """
    legacy = ('LLM_PROVIDER', 'PROVIDER', 'ACTIVE_PROVIDER')
    lines[:] = [l for l in lines if _live_key(l) not in legacy]
    start = None
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith('#') and ACTIVE_SECTION_HEADER in s:
            start = i
            break
    if start is None:
        while lines and lines[-1].strip() == '':
            lines.pop()
        if lines:
            lines.append('')
        lines.append(ACTIVE_SECTION_TITLE)
        start = len(lines) - 1
    tail = lines[start + 1:]
    if any(l.strip().startswith('#') and '═══' in l for l in tail):
        # Внутри раздела оказался чужой блок (правка руками). Не рискуем его
        # потерей: пару пишем в самый конец файла, раздел не трогаем.
        while lines and lines[-1].strip() == '':
            lines.pop()
    else:
        kept_tail = [l for l in tail if _live_key(l) is None]
        while kept_tail and kept_tail[-1].strip() == '':
            kept_tail.pop()
        lines[start + 1:] = kept_tail
    lines.append('')
    lines.append(f'LLM_PROVIDER={provider}')
    lines.append('')
    lines.append(f'{MODEL_KEYS[provider]}={model}')


async def _safe_notify(notify, text):
    if notify is None or not text:
        return
    try:
        await notify(text)
    except Exception as e:
        print(f"⚠️ notify не ушёл: {e}")


def create_google_client(self, api_key):
    return self.create_llm_client('google', api_key)


def create_llm_client(self, provider, api_key):
    """OpenAI-совместимый клиент под провайдер. api_key может быть пустым
    (клиент создастся, запрос упадёт честной 401 — валидация ловит раньше).

    max_retries=0: повторы библиотеки отключены осознанно (сессия 27) —
    повторяет только наш код (паузы 10/20с, смена ключа) и внешний цикл
    (inbox «Попытка N/5» / due «провал N»). Иначе слои умножались: до 12
    наших вызовов × 3 попытки библиотеки.

    OpenCode Go дополнительно требует x-opencode-session (иначе 400
    MissingSessionID) и просит клиента называть себя своим user-agent —
    оба заголовка шлём через default_headers.
    """
    default_headers = None
    if provider == 'opencode':
        default_headers = {
            'x-opencode-session': self.OPENCODE_SESSION_ID,
            'user-agent': 'ChatSumBot/1.0 (+https://github.com/Hohlas/ChatSum)',
        }
    return AsyncOpenAI(
        api_key=api_key or 'missing-key',
        base_url=PROVIDER_BASE_URL.get(provider, PROVIDER_BASE_URL['google']),
        http_client=self.http_client,
        max_retries=0,
        default_headers=default_headers,
    )


def provider_display_name(self, provider=None):
    """Человекочитаемое имя провайдера для логов/TG. Чистая."""
    return PROVIDER_DISPLAY.get(provider or self.LLM_PROVIDER, str(provider or self.LLM_PROVIDER))


def provider_reasoning_effort(self, provider=None):
    """reasoning_effort провайдера из конфига ('' — не задан). Чистая.

    Значения читаются в момент вызова: после /reload_config и смены модели
    глобалы уже новые, поэтому подпись всегда показывает текущее состояние.
    """
    prov = provider or self.LLM_PROVIDER
    return {
        'google': self.GEMINI_REASONING_EFFORT,
        'openrouter': self.OPENROUTER_REASONING_EFFORT,
        'nvidia': self.NVIDIA_REASONING_EFFORT,
        'opencode': self.OPENCODE_REASONING_EFFORT,
        'tokenharbor': self.TOKENHARBOR_REASONING_EFFORT,
    }.get(prov, '')


def provider_temperature(self, provider=None):
    """Активная температура по провайдеру. Чистая (читает глобалы)."""
    p = provider or self.LLM_PROVIDER
    if p == 'openrouter':
        return self.OPENROUTER_TEMPERATURE
    if p == 'nvidia':
        return self.NVIDIA_TEMPERATURE
    if p == 'opencode':
        return self.OPENCODE_TEMPERATURE
    if p == 'tokenharbor':
        return self.TOKENHARBOR_TEMPERATURE
    return self.GEMINI_TEMPERATURE


def reasoning_display(self, provider=None):
    """Текущий reasoning для подписи в TG: 'low (OPENCODE_REASONING_EFFORT)'.

    Параметр не задан → 'не задан → дефолт модели' (тогда шлюз решает сам).
    Чистая.
    """
    prov = provider or self.LLM_PROVIDER
    effort = str(self.provider_reasoning_effort(prov) or '').strip().lower()
    if not effort:
        return 'не задан → дефолт модели'
    key = REASONING_EFFORT_KEYS.get(prov)
    return f'{effort} ({key})' if key else effort


def model_display_label(self, model=None, effort=None):
    """'model effort' для подписи в TG; пусто → показываем только модель.

    effort=None → reasoning активного провайдера. 'none' показываем явно,
    чтобы выбор владельца был виден в шапке. Чистая.
    """
    name = (model if model is not None else self.CURRENT_MODEL) or ''
    name = str(name).strip()
    if effort is None:
        effort = self.provider_reasoning_effort()
    eff = (effort or '')
    eff = str(eff).strip().lower()
    if eff:
        return f"{name} {eff}".strip()
    return name


def get_model_generation_config(self, model_name, provider=None):
    """
    Возвращает параметры генерации и чанкования для выбранной модели.

    Параметры берутся из MODEL_CONFIG.txt отдельно на провайдер
    (GEMINI_* / OPENROUTER_* / NVIDIA_*); env — только запасной вариант.
    provider=None → активный LLM_PROVIDER. Эта функция лишь подбирает
    безопасные дефолты и точечные overrides.
    """
    active_provider = provider or self.LLM_PROVIDER
    if active_provider not in ALLOWED_LLM_PROVIDERS:
        active_provider = 'google'
    config = {
        'context_limit_tokens': 128000,
        'output_max_tokens': 10000,
        'reasoning_effort': None,
        'chunk_max_chars': DEFAULT_CHUNK_MAX_CHARS,
        'chunk_overlap_chars': chunk_overlap_for(DEFAULT_CHUNK_MAX_CHARS),
    }

    if model_name in ('gemini-1.5-flash', 'gemini-1.5-flash-latest'):
        config['context_limit_tokens'] = 128000
    elif model_name in ('gemini-1.5-pro', 'gemini-1.5-pro-latest'):
        config['context_limit_tokens'] = 2000000
    elif model_name in ('gemini-2.0-flash', 'gemini-2.0-flash-lite'):
        config['context_limit_tokens'] = 1048576
    elif model_name in ('gemini-3.6-flash', 'gemini-3.5-flash-lite'):
        config.update({
            'context_limit_tokens': 1048576,
            'output_max_tokens': 65536,
            'chunk_max_chars': 100000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name in ('gemini-3.8-flash', 'gemini-3.8-flash-latest'):
        # gemini-3.8-flash: вход 1 048 576, выход 65 536 — официальные доки
        # (ai.google.dev/gemini-api/docs/models/gemini-3.8-flash, Cloud-доки,
        # model card DeepMind; thinking low/medium/high, дефолт medium).
        config.update({
            'context_limit_tokens': 1048576,
            'output_max_tokens': 65536,
            'chunk_max_chars': 100000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name == 'gemini-2.5-flash':
        config.update({
            'context_limit_tokens': 1048576,
            'output_max_tokens': 65536,
            'chunk_max_chars': 60000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name in ('nvidia/nemotron-3-ultra-550b-a55b:free', 'nvidia/nemotron-3-ultra-550b-a55b'):
        # Nemotron 3 Ultra: контекст до 1M (:free; платный endpoint — 512K),
        # выход до 65536 (:free; платный — 16384). Данные вторичные
        # (страницы модели OpenRouter + доки NVIDIA NIM), но согласуются
        # с живым замером: чанк 41.9K символов дал 17.7K промпт-токенов.
        _free = str(model_name).endswith(':free')
        config.update({
            'context_limit_tokens': 1000000 if _free else 512000,
            'output_max_tokens': 65536 if _free else 16384,
            'chunk_max_chars': 100000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name in ('nvidia/nemotron-3-super-120b-a12b:free', 'nvidia/nemotron-3-super-120b-a12b'):
        # Nemotron 3 Super (:free; платный twin — тот же профиль): контекст
        # 262144, выход до 235929 — каталог OpenRouter (top_provider).
        # Живая проба 2026-10-09: точное 'PROBE_OK' и без effort, и с
        # reasoning_effort=medium; reasoning_effort в supported_parameters.
        config.update({
            'context_limit_tokens': 262144,
            'output_max_tokens': 235929,
            'chunk_max_chars': 100000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name == 'google/gemma-4-31b-it:free':
        # Gemma 4 31B (:free): контекст 262144, выход до 32768 — страница
        # модели OpenRouter (slug строго с '-it', без него 404). Выход tight:
        # наши чанки давали до 25K токенов ответа, поэтому чанк-профиль 60K.
        config.update({
            'context_limit_tokens': 262144,
            'output_max_tokens': 32768,
            'chunk_max_chars': 60000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name in ('qwen/qwen3.8-flash', 'qwen/qwen3.8-flash:free'):
        # Qwen 3.8 Flash: контекст 1 000 000, выход до 131 072. Источники:
        # справка каталога моделей (страница модели OpenRouter лимиты не
        # печатает, там только список полей). Ответ ограничен 30 000, а не
        # половиной потолка: OpenRouter резервирует под запрос вход + потолок
        # ответа по цене выхода ($0.47/1M → 65 536 ≈ $0.031) и при тощем
        # балансе отдаёт 402 «can only afford N tokens» ещё до отправки
        # модели. 30 000 ≈ $0.014 — влезает в резерв, а фактический ответ
        # чанков не превышал ~25K токенов (рассуждения идут из того же
        # бюджета). Если ответ всё же обрежется — лечится меньшим чанком.
        config.update({
            'context_limit_tokens': 1000000,
            'output_max_tokens': 30000,
            'chunk_max_chars': 100000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name in ('deepseek-ai/deepseek-v4.1-flash', 'deepseek-v4.1-flash'):
        # DeepSeek V4.1 Flash через два шлюза: подписку OpenCode Go и NVIDIA NIM.
        # Скрытые рассуждения идут из того же потолка ответа, что и текст.
        # На подписке потолок 32 768: замер 28.10 на чанке 100 тыс. знаков дал
        # 2 114 токена ответа при 1 422 рассуждений, а на счётных задачах
        # рассуждения доходили до 20 685 — при 16 384 ответ обрезался бы
        # (finish_reason=length, пустой текст). У NVIDIA свой шлюз и живого
        # замера рассуждений нет — там остаются осторожные 16 384.
        config.update({
            'context_limit_tokens': 128000,
            'output_max_tokens': 32768 if active_provider == 'opencode' else 16384,
            'chunk_max_chars': 60000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name == 'deepseek-v4.1-flash:free':
        # DeepSeek V4.1 Flash Free через шлюз Token Harbor: контекст 1 048 576
        # (каталог моделей шлюза, поле context_length). Бесплатный уровень
        # тратит общий rolling-запас на 7 дней, дальше шлюз отдаёт 429
        # («Free-tier only — uses your rolling 7-day allowance, then returns a
        # rate-limit error»).
        # Потолок ответа 120 000, а не 32 768: скрытые рассуждения идут из того
        # же бюджета, и на reasoning_effort=high модель тратит его целиком.
        # Живой замер 02.11 на реальном чате (61 330 знаков входа): при
        # потолке 32 768 — finish_reason=length, content пустой, ~99k знаков
        # рассуждений; при 65 536 — нормальный текст (33 349 токенов выхода).
        # 120 000 — запас к замеру; каталог модели заявляет выход до 128 000,
        # и шлюз принимает max_completion_tokens=120000 (живая проверка, 200).
        config.update({
            'context_limit_tokens': 1048576,
            'output_max_tokens': 120000,
            'chunk_max_chars': 60000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif model_name in ('glm-5.3-flash', 'glm-5.3'):
        # GLM-5.3-Flash / GLM-5.3 через подписку OpenCode Go: контекст
        # 1 000 000, выход до 131 072 (каталог моделей OpenCode). Потолок
        # ответа в запросе — 32 768, как у DeepSeek на том же шлюзе: скрытые
        # рассуждения идут из него же. Живой замер 29.10 (GLM-5.3-Flash,
        # reasoning_effort=low): чанк 12 438 знаков = 3 546 токенов входа →
        # 212 токенов ответа, рассуждений 0, 2,4 с. Без reasoning_effort
        # модель думает всегда: на запросе с потолком 32 токена весь потолок
        # ушёл в рассуждения и текст не вернулся (finish_reason=length).
        config.update({
            'context_limit_tokens': 1000000,
            'output_max_tokens': 32768,
            'chunk_max_chars': 100000,
        })
        config['chunk_overlap_chars'] = chunk_overlap_for(config['chunk_max_chars'])
    elif isinstance(model_name, str) and '/' in model_name:
        # Прочие OpenRouter-имена без точечного профиля: безопасный дефолт.
        config.update({
            'context_limit_tokens': 128000,
            'output_max_tokens': 16384,
        })

    if active_provider == 'openrouter':
        _effort, _chunk, _prefix = self.OPENROUTER_REASONING_EFFORT, self.OPENROUTER_CHUNK_MAX_CHARS, 'OPENROUTER'
    elif active_provider == 'nvidia':
        _effort, _chunk, _prefix = self.NVIDIA_REASONING_EFFORT, self.NVIDIA_CHUNK_MAX_CHARS, 'NVIDIA'
    elif active_provider == 'opencode':
        _effort, _chunk, _prefix = self.OPENCODE_REASONING_EFFORT, self.OPENCODE_CHUNK_MAX_CHARS, 'OPENCODE'
    elif active_provider == 'tokenharbor':
        _effort, _chunk, _prefix = self.TOKENHARBOR_REASONING_EFFORT, self.TOKENHARBOR_CHUNK_MAX_CHARS, 'TOKENHARBOR'
    else:
        _effort, _chunk, _prefix = self.GEMINI_REASONING_EFFORT, self.GEMINI_CHUNK_MAX_CHARS, 'GEMINI'
    if _effort in ALLOWED_REASONING_EFFORTS:
        # 'none' тоже отправляем явно: если параметр не передать, модель
        # берёт уровень по умолчанию — тогда 'none' ≠ 'none'.
        config['reasoning_effort'] = _effort
    elif _effort:
        print(
            f"⚠️  Неверное значение {_prefix}_REASONING_EFFORT: {_effort}. "
            f"Допустимые значения: {', '.join(sorted(ALLOWED_REASONING_EFFORTS))}. "
            f"Использую значение по умолчанию для модели."
        )
    # Пусто (не задано) → оставляем None: параметр не шлём, у модели свой дефолт.

    if _chunk:
        try:
            chunk_max_chars = int(_chunk)
            if chunk_max_chars <= 0:
                raise ValueError
            config['chunk_max_chars'] = chunk_max_chars
            config['chunk_overlap_chars'] = chunk_overlap_for(chunk_max_chars)
        except ValueError:
            print(
                f"⚠️  Неверное значение {_prefix}_CHUNK_MAX_CHARS: {_chunk}. "
                f"Ожидается положительное целое число. Использую значение по умолчанию для модели."
            )

    return config


def _provider_runtime_model(self, provider):
    """Модель провайдера из рантайм-глобалов (запасной вариант). Чистая."""
    return {
        'google': self.GEMINI_DEFAULT_MODEL,
        'openrouter': self.OPENROUTER_DEFAULT_MODEL,
        'nvidia': self.NVIDIA_DEFAULT_MODEL,
        'opencode': self.OPENCODE_DEFAULT_MODEL,
        'tokenharbor': self.TOKENHARBOR_DEFAULT_MODEL,
    }.get(provider, '')


def _persist_llm_provider(self, filename, provider):
    """Пишет активного провайдера и повтор его модели в хвост MODEL_CONFIG.txt.

    Модель берётся из блока провайдера (там источник правды по провайдеру),
    а если там пусто — из рантайм-глобала. Остальной файл не трогается.
    """
    if provider not in MODEL_KEYS:
        print(f"⚠️ Неизвестный провайдер {provider!r} — LLM_PROVIDER не записан")
        return False
    try:
        lines = []
        if os.path.exists(filename):
            with open(filename, 'r', encoding='utf-8') as fh:
                lines = fh.read().splitlines()
        model = _model_from_lines(lines, provider) or self._provider_runtime_model(provider)
        _write_active_section(lines, provider, model)
        with open(filename, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
        return True
    except Exception as e:
        print(f"⚠️ Не удалось записать LLM_PROVIDER в {filename}: {e}")
        return False


def apply_model_selection(self, provider, model=None):
    """Ставит провайдера (и при желании его модель), сохраняет в MODEL_CONFIG.txt.

    Вызывать под config_lock. Возвращает модель, которая стала активной.
    """
    self._persist_llm_provider(self.MODEL_CONFIG_FILE, provider)
    self.LLM_PROVIDER = provider
    if model:
        self.save_model_config(self.MODEL_CONFIG_FILE, model, self.USE_REASONING, self.USE_HTML_EXPORT,
                          provider=provider)
    self.CURRENT_MODEL, self.USE_REASONING, self.USE_HTML_EXPORT = self.load_model_config(self.MODEL_CONFIG_FILE)
    return self.CURRENT_MODEL


def load_model_config(self, filename):
    """
    Загружает конфигурацию модели из файла

    Формат MODEL_CONFIG.txt (файл важнее env, env — запасной вариант):
      LLM_PROVIDER=google|openrouter|nvidia (по умолчанию google)
      GEMINI_MODEL / GEMINI_TEMPERATURE / GEMINI_REASONING_EFFORT /
        GEMINI_CHUNK_MAX_CHARS — параметры Google
      OPENROUTER_MODEL / OPENROUTER_TEMPERATURE / OPENROUTER_REASONING_EFFORT /
        OPENROUTER_CHUNK_MAX_CHARS — параметры OpenRouter
      NVIDIA_MODEL / NVIDIA_TEMPERATURE / NVIDIA_REASONING_EFFORT /
        NVIDIA_CHUNK_MAX_CHARS — параметры NVIDIA
      OPENCODE_MODEL / OPENCODE_TEMPERATURE / OPENCODE_REASONING_EFFORT /
        OPENCODE_CHUNK_MAX_CHARS — параметры OpenCode Go
      TOKENHARBOR_MODEL / TOKENHARBOR_TEMPERATURE / TOKENHARBOR_REASONING_EFFORT /
        TOKENHARBOR_CHUNK_MAX_CHARS — параметры Token Harbor
      MODEL / TEMPERATURE / REASONING_EFFORT / CHUNK_MAX_CHARS — общее
        переопределение для активного провайдера (обратная совместимость).
      USE_REASONING / USE_HTML_EXPORT — наследие, kept.
    private.txt хранит только ключи (GOOGLE*/OPENROUTER/NVIDIA/OPENCODE_GO/TOKENHARBOR + Telegram).

    Args:
        filename: Путь к файлу с конфигурацией модели

    Returns:
        Кортеж (model_name, use_reasoning, use_html_export) для активного провайдера.
    """
    # Активная модель = модель активного провайдера (фолбэк — env).
    _active_model_fallback = {
        'google': self.GEMINI_DEFAULT_MODEL,
        'openrouter': self.OPENROUTER_DEFAULT_MODEL,
        'nvidia': self.NVIDIA_DEFAULT_MODEL,
        'opencode': self.OPENCODE_DEFAULT_MODEL,
        'tokenharbor': self.TOKENHARBOR_DEFAULT_MODEL,
    }.get(self.LLM_PROVIDER, self.GEMINI_DEFAULT_MODEL)
    default_model = _active_model_fallback
    default_reasoning = False
    default_html_export = True  # По умолчанию используем HTML

    if not os.path.exists(filename):
        # Не выводим предупреждение, если модель уже задана в private.txt
        if not (self.GEMINI_DEFAULT_MODEL or self.OPENROUTER_DEFAULT_MODEL
                or self.NVIDIA_DEFAULT_MODEL or self.OPENCODE_DEFAULT_MODEL
                or self.TOKENHARBOR_DEFAULT_MODEL):
            print(f"⚠️  Файл {filename} не найден и модель не задана")
        return default_model, default_reasoning, default_html_export

    try:
        with open(filename, 'r', encoding='utf-8') as f:
            content = f.read()

        use_reasoning = default_reasoning
        use_html_export = default_html_export
        file_provider = None
        vals = {}
        # Пустая строка (KEY=) — осознанный сброс в '' (параметр не шлём),
        # а не «не трогать»: иначе medium из прошлого чтения пережил бы
        # очистку и в долгоживущем процессе, и в кроне через env. Отслеживаем
        # присутствие ключа отдельно от непустого значения (только effort).
        seen_keys = set()
        # Значения по ключам для предупреждения о дублях: живая строка модели
        # намеренно лежит в файле дважды (блок + хвост), и если копии
        # разъехались, «последняя побеждает» сработает молча. Не молчим.
        seen_values = {}
        file_effort_generic = None
        file_chunk_generic = None
        file_temp_generic = None

        for line in content.split('\n'):
            line = line.strip()
            if not line or line.startswith('#'):
                continue

            if '=' in line:
                key, value = line.split('=', 1)
                key = key.strip().upper()
                seen_keys.add(key)
                # Strip trailing " # comment" (dotenv-style, same as push script).
                value = value.split('#', 1)[0].strip()

                if key in ('LLM_PROVIDER', 'PROVIDER', 'ACTIVE_PROVIDER'):
                    if value:
                        file_provider = value.strip().lower()
                elif key in ('MODEL', 'GEMINI_MODEL', 'OPENROUTER_MODEL', 'NVIDIA_MODEL', 'OPENCODE_MODEL',
                             'TOKENHARBOR_MODEL',
                             'TEMPERATURE', 'GEMINI_TEMPERATURE', 'OPENROUTER_TEMPERATURE', 'NVIDIA_TEMPERATURE',
                             'OPENCODE_TEMPERATURE', 'TOKENHARBOR_TEMPERATURE',
                             'REASONING_EFFORT', 'GEMINI_REASONING_EFFORT',
                             'OPENROUTER_REASONING_EFFORT', 'NVIDIA_REASONING_EFFORT',
                             'OPENCODE_REASONING_EFFORT', 'TOKENHARBOR_REASONING_EFFORT',
                             'CHUNK_MAX_CHARS', 'GEMINI_CHUNK_MAX_CHARS',
                             'OPENROUTER_CHUNK_MAX_CHARS', 'NVIDIA_CHUNK_MAX_CHARS',
                             'OPENCODE_CHUNK_MAX_CHARS', 'TOKENHARBOR_CHUNK_MAX_CHARS'):
                    if value:
                        new_value = (value.strip().lower() if 'REASONING' in key
                                     else value.strip())
                        prev_value = seen_values.get(key)
                        if prev_value is not None and prev_value != new_value:
                            print(f"⚠️  Дубликат ключа {key} в {filename}: "
                                  f"'{prev_value}' перекрыт '{new_value}' — "
                                  f"действует последняя строка")
                        seen_values[key] = new_value
                        vals[key] = new_value
                        if key == 'REASONING_EFFORT':
                            file_effort_generic = value.strip().lower()
                        elif key == 'CHUNK_MAX_CHARS':
                            file_chunk_generic = value.strip()
                        elif key == 'TEMPERATURE':
                            file_temp_generic = value.strip()
                elif key == 'USE_REASONING':
                    use_reasoning = value.lower() in ('true', 'yes', '1', 'on')
                elif key == 'USE_HTML_EXPORT':
                    use_html_export = value.lower() in ('true', 'yes', '1', 'on')

        def _apply_temp(raw, prefix):
            try:
                parsed = float(raw)
            except (TypeError, ValueError):
                print(
                    f"⚠️  Неверное значение TEMPERATURE={raw} in {filename}. "
                    f"Использую значение по умолчанию для модели."
                )
                return
            if prefix == 'GEMINI':
                self.GEMINI_TEMPERATURE_STR = raw
                self.GEMINI_TEMPERATURE = parsed
            elif prefix == 'OPENROUTER':
                self.OPENROUTER_TEMPERATURE_STR = raw
                self.OPENROUTER_TEMPERATURE = parsed
            elif prefix == 'NVIDIA':
                self.NVIDIA_TEMPERATURE_STR = raw
                self.NVIDIA_TEMPERATURE = parsed
            elif prefix == 'OPENCODE':
                self.OPENCODE_TEMPERATURE_STR = raw
                self.OPENCODE_TEMPERATURE = parsed
            elif prefix == 'TOKENHARBOR':
                self.TOKENHARBOR_TEMPERATURE_STR = raw
                self.TOKENHARBOR_TEMPERATURE = parsed

        # Провайдер: файл важнее env.
        if file_provider:
            norm = normalize_llm_provider(file_provider)
            if norm:
                self.LLM_PROVIDER = norm
            else:
                print(
                    f"⚠️  Неверное значение LLM_PROVIDER={file_provider} in {filename}. "
                    f"Допустимые: {', '.join(ALLOWED_LLM_PROVIDERS)}. Оставляю {self.LLM_PROVIDER}."
                )
        # Модели по провайдерам (файл важнее env).
        if vals.get('GEMINI_MODEL'):
            self.GEMINI_DEFAULT_MODEL = vals['GEMINI_MODEL']
        if vals.get('OPENROUTER_MODEL'):
            self.OPENROUTER_DEFAULT_MODEL = vals['OPENROUTER_MODEL']
        if vals.get('NVIDIA_MODEL'):
            self.NVIDIA_DEFAULT_MODEL = vals['NVIDIA_MODEL']
        if vals.get('OPENCODE_MODEL'):
            self.OPENCODE_DEFAULT_MODEL = vals['OPENCODE_MODEL']
        if vals.get('TOKENHARBOR_MODEL'):
            self.TOKENHARBOR_DEFAULT_MODEL = vals['TOKENHARBOR_MODEL']
        # Параметры по провайдерам.
        # Effort — по присутствию ключа: пустое значение сбрасывает в ''
        # (дефолт модели, параметр не отправляем). Остальные — по значению.
        if 'GEMINI_REASONING_EFFORT' in seen_keys:
            self.GEMINI_REASONING_EFFORT = vals.get('GEMINI_REASONING_EFFORT', '')
        if vals.get('GEMINI_CHUNK_MAX_CHARS'):
            self.GEMINI_CHUNK_MAX_CHARS = vals['GEMINI_CHUNK_MAX_CHARS']
        if vals.get('GEMINI_TEMPERATURE'):
            _apply_temp(vals['GEMINI_TEMPERATURE'], 'GEMINI')
        if 'OPENROUTER_REASONING_EFFORT' in seen_keys:
            self.OPENROUTER_REASONING_EFFORT = vals.get('OPENROUTER_REASONING_EFFORT', '')
        if vals.get('OPENROUTER_CHUNK_MAX_CHARS'):
            self.OPENROUTER_CHUNK_MAX_CHARS = vals['OPENROUTER_CHUNK_MAX_CHARS']
        if vals.get('OPENROUTER_TEMPERATURE'):
            _apply_temp(vals['OPENROUTER_TEMPERATURE'], 'OPENROUTER')
        if 'NVIDIA_REASONING_EFFORT' in seen_keys:
            self.NVIDIA_REASONING_EFFORT = vals.get('NVIDIA_REASONING_EFFORT', '')
        if vals.get('NVIDIA_CHUNK_MAX_CHARS'):
            self.NVIDIA_CHUNK_MAX_CHARS = vals['NVIDIA_CHUNK_MAX_CHARS']
        if vals.get('NVIDIA_TEMPERATURE'):
            _apply_temp(vals['NVIDIA_TEMPERATURE'], 'NVIDIA')
        if 'OPENCODE_REASONING_EFFORT' in seen_keys:
            self.OPENCODE_REASONING_EFFORT = vals.get('OPENCODE_REASONING_EFFORT', '')
        if vals.get('OPENCODE_CHUNK_MAX_CHARS'):
            self.OPENCODE_CHUNK_MAX_CHARS = vals['OPENCODE_CHUNK_MAX_CHARS']
        if vals.get('OPENCODE_TEMPERATURE'):
            _apply_temp(vals['OPENCODE_TEMPERATURE'], 'OPENCODE')
        if 'TOKENHARBOR_REASONING_EFFORT' in seen_keys:
            self.TOKENHARBOR_REASONING_EFFORT = vals.get('TOKENHARBOR_REASONING_EFFORT', '')
        if vals.get('TOKENHARBOR_CHUNK_MAX_CHARS'):
            self.TOKENHARBOR_CHUNK_MAX_CHARS = vals['TOKENHARBOR_CHUNK_MAX_CHARS']
        if vals.get('TOKENHARBOR_TEMPERATURE'):
            _apply_temp(vals['TOKENHARBOR_TEMPERATURE'], 'TOKENHARBOR')
        # Общее переопределение для активного провайдера (обратная совместимость).
        if vals.get('MODEL'):
            if self.LLM_PROVIDER == 'openrouter':
                self.OPENROUTER_DEFAULT_MODEL = vals['MODEL']
            elif self.LLM_PROVIDER == 'nvidia':
                self.NVIDIA_DEFAULT_MODEL = vals['MODEL']
            elif self.LLM_PROVIDER == 'opencode':
                self.OPENCODE_DEFAULT_MODEL = vals['MODEL']
            elif self.LLM_PROVIDER == 'tokenharbor':
                self.TOKENHARBOR_DEFAULT_MODEL = vals['MODEL']
            else:
                self.GEMINI_DEFAULT_MODEL = vals['MODEL']
        if file_effort_generic:
            if self.LLM_PROVIDER == 'openrouter':
                self.OPENROUTER_REASONING_EFFORT = file_effort_generic
            elif self.LLM_PROVIDER == 'nvidia':
                self.NVIDIA_REASONING_EFFORT = file_effort_generic
            elif self.LLM_PROVIDER == 'opencode':
                self.OPENCODE_REASONING_EFFORT = file_effort_generic
            elif self.LLM_PROVIDER == 'tokenharbor':
                self.TOKENHARBOR_REASONING_EFFORT = file_effort_generic
            else:
                self.GEMINI_REASONING_EFFORT = file_effort_generic
        if file_chunk_generic:
            if self.LLM_PROVIDER == 'openrouter':
                self.OPENROUTER_CHUNK_MAX_CHARS = file_chunk_generic
            elif self.LLM_PROVIDER == 'nvidia':
                self.NVIDIA_CHUNK_MAX_CHARS = file_chunk_generic
            elif self.LLM_PROVIDER == 'opencode':
                self.OPENCODE_CHUNK_MAX_CHARS = file_chunk_generic
            elif self.LLM_PROVIDER == 'tokenharbor':
                self.TOKENHARBOR_CHUNK_MAX_CHARS = file_chunk_generic
            else:
                self.GEMINI_CHUNK_MAX_CHARS = file_chunk_generic
        if file_temp_generic is not None:
            _apply_temp(file_temp_generic, {'google': 'GEMINI', 'openrouter': 'OPENROUTER',
                                            'nvidia': 'NVIDIA', 'opencode': 'OPENCODE',
                                            'tokenharbor': 'TOKENHARBOR'}[self.LLM_PROVIDER])

        # Активная модель + флаг reasoning активного провайдера.
        _active_models = {
            'google': self.GEMINI_DEFAULT_MODEL,
            'openrouter': self.OPENROUTER_DEFAULT_MODEL,
            'nvidia': self.NVIDIA_DEFAULT_MODEL,
            'opencode': self.OPENCODE_DEFAULT_MODEL,
            'tokenharbor': self.TOKENHARBOR_DEFAULT_MODEL,
        }
        default_model = _active_models.get(self.LLM_PROVIDER, self.GEMINI_DEFAULT_MODEL)
        _active_effort = {
            'google': self.GEMINI_REASONING_EFFORT,
            'openrouter': self.OPENROUTER_REASONING_EFFORT,
            'nvidia': self.NVIDIA_REASONING_EFFORT,
            'opencode': self.OPENCODE_REASONING_EFFORT,
            'tokenharbor': self.TOKENHARBOR_REASONING_EFFORT,
        }.get(self.LLM_PROVIDER, '')
        if _active_effort in ALLOWED_REASONING_EFFORTS or _active_effort == 'none':
            if _active_effort:
                use_reasoning = (_active_effort != 'none')
        # Клиенты под новый конфиг (если HTTP-слой уже создан).
        try:
            self._rebuild_llm_clients()
        except Exception:
            pass

        return default_model, use_reasoning, use_html_export
    except Exception as e:
        print(f"❌ Ошибка при чтении {filename}: {e}")
        return default_model, default_reasoning, default_html_export


def refresh_model_config(self):
    """Re-read MODEL_CONFIG.txt into runtime globals (best-effort).

    Used by run_once leader loop after fetching fresh file from origin/main,
    and by /reload_config. Returns (model, reasoning, html).
    """
    self.CURRENT_MODEL, self.USE_REASONING, self.USE_HTML_EXPORT = self.load_model_config(self.MODEL_CONFIG_FILE)
    return self.CURRENT_MODEL, self.USE_REASONING, self.USE_HTML_EXPORT


def save_model_config(self, filename, model, use_reasoning, use_html_export=True, provider=None):
    """Сохраняет модель провайдера в файл (read-modify-write).

    Строка <ПРЕФИКС>_MODEL= пишется на своё место — первой живой строкой
    блока провайдера; остальные строки файла сохраняются. Если провайдер
    активен, хвостовая копия («АКТИВНАЯ МОДЕЛЬ») переписывается на ту же
    модель: копий должно быть ровно две и они обязаны совпадать.
    provider=None → активный LLM_PROVIDER.
    """
    active_provider = provider or self.LLM_PROVIDER
    if active_provider not in ALLOWED_LLM_PROVIDERS:
        active_provider = 'google'
    model_key = MODEL_KEYS[active_provider]
    try:
        existing = []
        if os.path.exists(filename):
            with open(filename, 'r', encoding='utf-8') as f:
                existing = f.read().splitlines()
        kept = []
        for line in existing:
            k = _live_key(line)
            if k is not None and (k == model_key
                                  or (k == 'MODEL' and active_provider == 'google')):
                continue
            kept.append(line)
        if not _insert_into_provider_block(kept, active_provider, f'{model_key}={model}'):
            # Заголовка блока нет — файл переписан руками. Прежнее поведение:
            # строка уходит в конец. В лог, чтобы это не прошло незаметно.
            print(f"⚠️  {filename}: блок «{PROVIDER_BLOCK_HEADERS.get(active_provider)}» "
                  f"не найден, {model_key} записан в конец файла")
            if kept and kept[-1].strip() != '':
                kept.append('')
            kept.append(f'{model_key}={model}')
        if active_provider == self.LLM_PROVIDER:
            _write_active_section(kept, active_provider, model)
        with open(filename, 'w', encoding='utf-8') as f:
            f.write('\n'.join(kept) + '\n')
        # Обновляем runtime-глобалы активного провайдера.
        if active_provider == 'openrouter':
            self.OPENROUTER_DEFAULT_MODEL = model
        elif active_provider == 'nvidia':
            self.NVIDIA_DEFAULT_MODEL = model
        elif active_provider == 'opencode':
            self.OPENCODE_DEFAULT_MODEL = model
        elif active_provider == 'tokenharbor':
            self.TOKENHARBOR_DEFAULT_MODEL = model
        else:
            self.GEMINI_DEFAULT_MODEL = model
        self.CURRENT_MODEL = model
        return True
    except Exception as e:
        print(f"❌ Ошибка при сохранении {filename}: {e}")
        return False


def save_reasoning_effort(self, filename, provider, effort):
    """Пишет <ПРЕФИКС>_REASONING_EFFORT=<effort> в блок провайдера.

    Пустая строка — осознанный сброс (дефолт модели): load_model_config
    трактует пустое значение как «параметр не отправлять». Значение не из
    ALLOWED_REASONING_EFFORTS не пишется. Меняет runtime-глобал провайдера;
    USE_REASONING трогаем только у активного провайдера.
    """
    if provider not in MODEL_KEYS:
        print(f"⚠️ Неизвестный провайдер {provider!r} — reasoning не записан")
        return False
    key = REASONING_EFFORT_KEYS.get(provider)
    if not key:
        return False
    value = str(effort or '').strip().lower()
    if value and value not in ALLOWED_REASONING_EFFORTS:
        print(f"⚠️ Неверное значение reasoning {effort!r} для {provider}: "
              f"допустимые {', '.join(REASONING_CHOICES)}")
        return False
    try:
        lines = []
        if os.path.exists(filename):
            with open(filename, 'r', encoding='utf-8') as fh:
                lines = fh.read().splitlines()
        new_line = f'{key}={value}'
        replaced = False
        for i, line in enumerate(lines):
            if _live_key(line) == key:
                lines[i] = new_line
                replaced = True
                break
        if not replaced:
            # Рядом с моделью провайдера: первая живая строка модели — это
            # копия в блоке (хвостовая идёт ниже). Нет модели — первым живым
            # в блоке, как это делает save_model_config.
            model_key = MODEL_KEYS[provider]
            insert_at = None
            for i, line in enumerate(lines):
                if _live_key(line) == model_key:
                    insert_at = i + 1
                    break
            if insert_at is not None:
                lines.insert(insert_at, new_line)
            elif not _insert_into_provider_block(lines, provider, new_line):
                while lines and lines[-1].strip() == '':
                    lines.pop()
                if lines:
                    lines.append('')
                lines.append(new_line)
        with open(filename, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
    except Exception as e:
        print(f"❌ Ошибка при сохранении reasoning в {filename}: {e}")
        return False

    setattr(self, key, value)
    if provider == self.LLM_PROVIDER:
        self.USE_REASONING = bool(value) and value != 'none'
    return True


def create_openrouter_client(self, api_key=None):
    return self.create_llm_client('openrouter', api_key or self.get_current_llm_api_key('openrouter'))


def create_nvidia_client(self, api_key=None):
    return self.create_llm_client('nvidia', api_key or self.get_current_llm_api_key('nvidia'))


def create_opencode_client(self, api_key=None):
    return self.create_llm_client('opencode', api_key or self.get_current_llm_api_key('opencode'))


def create_tokenharbor_client(self, api_key=None):
    return self.create_llm_client('tokenharbor', api_key or self.get_current_llm_api_key('tokenharbor'))


def _rebuild_llm_clients(self):
    """Пересоздать клиентов под текущие ключи/провайдер (после reload config)."""
    self.google_client = self.create_google_client(self.get_current_google_api_key())
    self.openrouter_client = self.create_openrouter_client()
    self.nvidia_client = self.create_nvidia_client()
    self.opencode_client = self.create_opencode_client()
    self.tokenharbor_client = self.create_tokenharbor_client()


def get_current_google_api_key(self):
    if not self.GOOGLE_API_KEYS:
        return self.GOOGLE_API_KEY
    return llm_keys.current_key(self.GOOGLE_API_KEYS, self.current_google_key_index)


def get_current_llm_api_key(self, provider):
    """Активный ключ OpenAI-совместимого провайдера (по позиции ротации).

    Пустой список (ключ не задан) → '' — create_llm_client упадёт честной
    401, валидация конфига ловит раньше.
    """
    keys = self.LLM_API_KEYS.get(provider) or []
    return llm_keys.current_key(keys, self.current_llm_key_index.get(provider, 0))


def get_active_llm_client(self):
    """Клиент активного провайдера. Google — с ротацией ключей, остальные — одиночные."""
    if self.LLM_PROVIDER == 'openrouter':
        return self.openrouter_client
    if self.LLM_PROVIDER == 'nvidia':
        return self.nvidia_client
    if self.LLM_PROVIDER == 'opencode':
        return self.opencode_client
    if self.LLM_PROVIDER == 'tokenharbor':
        return self.tokenharbor_client
    return self.google_client


def get_active_llm_key_masked(self):
    """Маска активного ключа для логов (значений не печатаем)."""
    if self.LLM_PROVIDER in LLM_KEY_ENV_BASE:
        return mask_api_key(self.get_current_llm_api_key(self.LLM_PROVIDER))
    return mask_api_key(self.get_current_google_api_key())


def _rebuild_provider_client(self, provider, api_key):
    """Пересобрать клиент одного OpenAI-совместимого провайдера под ключ."""
    if provider == 'openrouter':
        self.openrouter_client = self.create_openrouter_client(api_key)
    elif provider == 'nvidia':
        self.nvidia_client = self.create_nvidia_client(api_key)
    elif provider == 'opencode':
        self.opencode_client = self.create_opencode_client(api_key)
    elif provider == 'tokenharbor':
        self.tokenharbor_client = self.create_tokenharbor_client(api_key)


def set_llm_api_key_index(self, provider, index):
    """Переключить активный ключ провайдера и пересобрать его клиент."""
    keys = self.LLM_API_KEYS.get(provider) or []
    if not keys:
        return
    self.current_llm_key_index[provider] = llm_keys.normalize_index(index, len(keys))
    self._rebuild_provider_client(provider, keys[self.current_llm_key_index[provider]])


def rotate_llm_api_key(self, provider, reason=None):
    """Следующий ключ провайдера по кругу + сдвиг монотонного курсора.

    Аналог rotate_google_api_key для OpenAI-совместимых шлюзов: при 429
    (запас исчерпан) сухой ключ не мокреет от повторов — сразу следующий.
    """
    keys = self.LLM_API_KEYS.get(provider) or []
    if not keys:
        return None

    self.llm_key_cursor[provider] = self.llm_key_cursor.get(provider, 0) + 1
    self.set_llm_api_key_index(provider, self.current_llm_key_index.get(provider, 0) + 1)
    active_key = self.get_current_llm_api_key(provider)
    if reason:
        print(f"🔄 Переключение {provider} API key: {reason}")
    print(f"   🔑 Активный ключ: {mask_api_key(active_key)} "
          f"({self.current_llm_key_index[provider] + 1}/{len(keys)})")
    return active_key


def get_llm_key_cursor(self, provider):
    """Монотонный счётчик ротации провайдера — персистится между ранами."""
    return self.llm_key_cursor.get(provider, 0)


def set_llm_key_cursor(self, provider, value):
    """Восстановить курсор из state: старт с ключа value % len."""
    keys = self.LLM_API_KEYS.get(provider) or []
    cursor = llm_keys.parse_cursor(value)
    if cursor is None:
        return
    self.llm_key_cursor[provider] = cursor
    if keys:
        self.set_llm_api_key_index(provider, cursor)


def set_google_api_key_index(self, index):
    if not self.GOOGLE_API_KEYS:
        return
    self.current_google_key_index = llm_keys.normalize_index(index, len(self.GOOGLE_API_KEYS))
    self.google_client = self.create_google_client(self.GOOGLE_API_KEYS[self.current_google_key_index])


def rotate_google_api_key(self, reason=None):
    """
    Переключает активный Google API key на следующий по кругу.
    Заодно двигает persistent-счётчик (сессия 8): следующий анализ
    стартует ровно со следующего ключа, а не прыгает назад на уже сухие.
    """
    if not self.GOOGLE_API_KEYS:
        return None

    self.set_google_api_key_index(self.current_google_key_index + 1)
    self.google_analysis_counter += 1
    active_key = self.get_current_google_api_key()
    if reason:
        print(f"🔄 Переключение Google API key: {reason}")
    print(f"   🔑 Активный ключ: {mask_api_key(active_key)} ({self.current_google_key_index + 1}/{len(self.GOOGLE_API_KEYS)})")
    return active_key


def select_google_api_key_for_new_analysis(self):
    """
    Выбирает ключ по кругу для нового запуска /sum.
    Первый анализ использует первый ключ, затем второй, третий и т.д.
    """
    if not self.GOOGLE_API_KEYS:
        return None

    next_index, self.google_analysis_counter = llm_keys.select_new_analysis(
        self.google_analysis_counter, len(self.GOOGLE_API_KEYS))
    self.set_google_api_key_index(next_index)
    active_key = self.get_current_google_api_key()
    print("🔄 Выбор Google API key для нового анализа")
    print(f"   🔑 Активный ключ: {mask_api_key(active_key)} ({self.current_google_key_index + 1}/{len(self.GOOGLE_API_KEYS)})")
    return active_key


def get_google_key_cursor(self):
    """Монотонный счётчик выбора ключей — персистится между ранами (state)."""
    return self.google_analysis_counter


def set_google_key_cursor(self, value):
    """Восстановить счётчик из state: следующий анализ возьмёт cursor % len."""
    v = llm_keys.parse_cursor(value)
    if v is None:
        return
    self.google_analysis_counter = v


async def execute_gemini_request(self, request_params, notify=None):
    """
    Выполняет запрос к LLM активного провайдера (имя историческое: тесты
    и вызыватели используют execute_gemini_request).
    google: retry при временных сбоях + ротация ключей при квоте/доступе.
    openrouter/nvidia/opencode/tokenharbor: один ключ — та же обработка 503/пауз/ретраев,
    но без обхода ключей (attempts=1, rotate не вызывается).
    notify: async fn(text) — краткая диагностика в канал (503-сон,
    проигрыш круга). None — тишина.
    """
    if self.LLM_PROVIDER in ('openrouter', 'nvidia', 'opencode', 'tokenharbor'):
        return await self._execute_single_key_request(request_params)
    last_error = None
    attempts = max(1, len(self.GOOGLE_API_KEYS))
    max_retries_per_key = 3
    server_rotations = 0

    for attempt_idx in range(attempts):
        for retry in range(max_retries_per_key):
            try:
                t0 = time.monotonic()
                return await self.google_client.chat.completions.create(**request_params)
            except Exception as e:
                last_error = e
                error_str = str(e)
                elapsed = time.monotonic() - t0
                print(f"   ⏱️ Попытка: ключ {self.current_google_key_index + 1}/{max(1, len(self.GOOGLE_API_KEYS))}, "
                      f"повтор {retry + 1}/{max_retries_per_key}, {type(e).__name__}, {elapsed:.0f}с: {error_str}")

                # Квота/доступ (429): плоская ротация — один удар в ключ,
                # сразу следующий, без повторов и сна. Сухой ключ от повторов
                # не мокреет; 503/таймауты/обрывы идут ниже старым путём с повторами.
                if is_quota_rate_limit(e):
                    if attempt_idx < attempts - 1:
                        self.rotate_google_api_key("квота исчерпана, сразу следующий ключ")
                    break

                # 503/UNAVAILABLE: сервер перегружен — пауза
                # SERVER_OVERLOAD_PAUSE_SEC на ТОМ ЖЕ ключе и сразу выход
                # наружу. Без обхода ключей: шторм общий
                # на бэкенд, соседний ключ упрётся в ту же стену, а 503-запрос,
                # вероятно, уже засчитан в дневной лимит. Повтор сделает
                # внешний цикл (inbox «Попытка N/5» / due «провал N»).
                if is_server_overloaded(error_str):
                    _log_response_headers(e)
                    pause_txt = _format_pause_sec(self.SERVER_OVERLOAD_PAUSE_SEC)
                    print(f"   ⏳ Сервер перегружен, ждём {pause_txt}...")
                    await _safe_notify(
                        notify,
                        f"⏳ 503 от {self.provider_display_name()} "
                        f"(ключ {self.current_google_key_index + 1}/"
                        f"{max(1, len(self.GOOGLE_API_KEYS))}): жду {pause_txt} — "
                        f"дальше добой/повтор")
                    await asyncio.sleep(self.SERVER_OVERLOAD_PAUSE_SEC)
                    raise

                # Временные сбои сервера — retry с задержкой на том же ключе
                is_retryable = any(
                    code in error_str for code in ('503', '429', 'UNAVAILABLE', 'RESOURCE_EXHAUSTED')
                ) or _is_timeout_text(error_str) or _is_connection_error(e)
                if is_retryable and retry < max_retries_per_key - 1:
                    delay = (retry + 1) * 10
                    print(f"   ⚠️  Временный сбой, повтор через {delay}с (попытка {retry + 2}/{max_retries_per_key})...")
                    await asyncio.sleep(delay)
                    continue

                # Ретраи на том же ключе исчерпаны, а сбой транзиентный
                # (503/таймаут/обрыв, НЕ квота) — пробуем следующий ключ.
                if ((is_transient_server_error(error_str) or _is_connection_error(e))
                        and attempt_idx < attempts - 1
                        and server_rotations < self.MAX_SERVER_ROTATIONS):
                    server_rotations += 1
                    self.rotate_google_api_key("сервер перегружен/таймаут/обрыв, пробуем следующий ключ")
                    break  # выходим из retry-цикла, пробуем следующий ключ

                # Ошибки аутентификации — ротация ключа
                if isinstance(e, AuthenticationError):
                    api_message = extract_api_error_message(e)
                    if attempt_idx < attempts - 1 and should_rotate_key_for_error(api_message):
                        self.rotate_google_api_key("ключ недоступен или невалиден, пробуем следующий")
                        break  # выходим из retry-цикла, пробуем следующий ключ
                    raise

                # Ошибки статуса API (квоты, доступ) — ротация ключа
                if isinstance(e, APIStatusError):
                    api_message = extract_api_error_message(e)
                    if attempt_idx < attempts - 1 and should_rotate_key_for_error(api_message):
                        self.rotate_google_api_key("квота/доступ исчерпаны, пробуем следующий ключ")
                        break  # выходим из retry-цикла, пробуем следующий ключ
                    raise

                raise

    if last_error:
        # Круг проигран (все ключи отказали): пауза — только здесь,
        # не при каждой ротации. Дальше ошибку несёт вызыватель
        # (чанк-цикл гасит остальные чанки, due уходит в skip на 10 мин).
        await _safe_notify(notify, "⛔ Все ключи ответили сбоем — дальше добой/повтор")
        await asyncio.sleep(self.FULL_CIRCLE_FAIL_PAUSE_SEC)
        raise last_error


async def _execute_single_key_request(self, request_params, notify=None):
    """Запрос для openrouter/nvidia/opencode/tokenharbor.

    503/UNAVAILABLE — пауза SERVER_OVERLOAD_PAUSE_SEC и выход наружу
    (повтор делает внешний цикл). 429-квота — сразу следующий ключ, без
    повторов и сна (сухой ключ от повторов не мокреет); если ключ
    последний — наружу. 500/502/504 и таймауты — короткие повторы на том
    же ключе. Провайдер с одним ключом ведёт себя как раньше.
    notify: async fn(text) — краткая диагностика в канал (503-сон).
    None — тишина.
    """
    max_retries = 3
    provider = self.LLM_PROVIDER
    keys = self.LLM_API_KEYS.get(provider) or []
    key_attempts = max(1, len(keys))
    last_error = None

    for key_attempt in range(key_attempts):
        # Медленные бесплатные модели отвечают минутами: короткий общий
        # таймаут приводил бы к повторам всего тяжёлого запроса заново.
        # Клиент берём заново на каждой смене ключа (ротация уже
        # пересобрала глобальный клиент под новый ключ).
        try:
            client = self.get_active_llm_client().with_options(timeout=600.0)
        except Exception:
            client = self.get_active_llm_client()
        # Копия параметров: при 402 «can only afford N» потолок ответа
        # ужимается здесь, а dict вызывателя (он переиспользует его для
        # повтора с усиленным промптом) должен остаться нетронутым.
        # На каждый ключ — своя копия (после ротации ужим не наследуется).
        params = dict(request_params)
        cap_clamped = False
        for retry in range(max_retries):
            try:
                return await client.chat.completions.create(**params)
            except Exception as e:
                last_error = e
                error_str = str(e)
                if is_quota_rate_limit(e):
                    # Квота: ключ сухой. Есть следующий — переключаемся без
                    # сна; это последний ключ — наружу (повтор не поможет).
                    if key_attempt < key_attempts - 1:
                        self.rotate_llm_api_key(provider, "квота исчерпана, сразу следующий ключ")
                        break
                    raise
                if is_server_overloaded(error_str):
                    _log_response_headers(e, self.provider_display_name())
                    pause_txt = _format_pause_sec(self.SERVER_OVERLOAD_PAUSE_SEC)
                    print(f"   ⏳ Сервер перегружен, ждём {pause_txt}...")
                    await _safe_notify(
                        notify,
                        f"⏳ 503 от {self.provider_display_name()}: жду {pause_txt} — "
                        f"дальше добой/повтор")
                    await asyncio.sleep(self.SERVER_OVERLOAD_PAUSE_SEC)
                    raise
                # 402: баланс не покрывает резерв под вход + потолок ответа.
                # Провайдер сам говорит, сколько токенов ответа ещё тянет —
                # ужимаем потолок до этого числа и пробуем ещё раз (один раз:
                # ниже пола не режем, а повтор с тем же потолком бесполезен).
                affordable = _affordable_output_tokens(
                    extract_api_error_message(e))
                current_cap = params.get('max_completion_tokens')
                if (getattr(e, 'status_code', None) == 402 and affordable
                        and not cap_clamped and current_cap):
                    new_cap = max(self.MIN_AFFORDABLE_OUTPUT_TOKENS,
                                  int(affordable * 0.9))
                    if new_cap < current_cap:
                        print(f"   💸 402: баланса хватает на {affordable:,} "
                              f"токенов ответа — ужимаю потолок "
                              f"{current_cap:,} → {new_cap:,} и повторяю")
                        await _safe_notify(
                            notify,
                            f"💸 {self.provider_display_name()}: баланса хватает на "
                            f"{affordable:,} токенов ответа — ужимаю потолок "
                            f"до {new_cap:,}")
                        params['max_completion_tokens'] = new_cap
                        cap_clamped = True
                        continue
                is_retryable = any(
                    code in error_str for code in ('503', '429', 'UNAVAILABLE', 'RESOURCE_EXHAUSTED')
                ) or _is_timeout_text(error_str) or _is_connection_error(e)
                if is_retryable and retry < max_retries - 1:
                    delay = (retry + 1) * 10
                    print(f"   ⚠️  Временный сбой, повтор через {delay}с (попытка {retry + 2}/{max_retries})...")
                    await asyncio.sleep(delay)
                    continue
                raise
    if last_error:
        raise last_error


def _check_google_key_chars(self):
    """Проверяет, что все Google API ключи содержат только ASCII (иначе exit)."""
    print(f"🔑 Проверка ключей Google AI Studio:")
    for idx, api_key in enumerate(self.GOOGLE_API_KEYS, 1):
        print(f"   • Ключ {idx}: {mask_api_key(api_key)} (длина {len(api_key)} символов)")
        try:
            api_key.encode('ascii')
            print("     ✅ API-ключ корректный (ASCII)")
        except UnicodeEncodeError:
            print("     ❌ ОШИБКА: API-ключ содержит недопустимые символы!")
            print("     Проверьте файл private.txt на наличие невидимых символов")
            raise SystemExit(1)

    print(f"   🔁 Всего ключей: {len(self.GOOGLE_API_KEYS)}")
    print(f"   🔑 Стартовый активный ключ: {mask_api_key(self.GOOGLE_API_KEYS[0] if self.GOOGLE_API_KEYS else self.GOOGLE_API_KEY)}")


def _check_llm_key_chars(self):
    """Проверяет ASCII у ключей активного провайдера (иначе exit).

    Google и OpenAI-совместимые шлюзы: проверяем ВСЕ ключи круга — у шлюзов
    ключей может быть несколько (ротация по 429), и битый второй ключ должен
    ловиться на старте, а не 401 посреди анализа. Одиночная переменная —
    фолбэк, если список пуст (старые конфиги/тесты).
    Имя историческое-обёртка _check_google_key_chars оставлена ниже.
    """
    if self.LLM_PROVIDER in LLM_KEY_ENV_BASE:
        label = self.provider_display_name()
        single_keys = {
            'openrouter': self.OPENROUTER_API_KEY,
            'nvidia': self.NVIDIA_API_KEY,
            'opencode': self.OPENCODE_API_KEY,
            'tokenharbor': self.TOKENHARBOR_API_KEY,
        }
        keys = self.LLM_API_KEYS.get(self.LLM_PROVIDER) or []
        if not keys:
            keys = [single_keys.get(self.LLM_PROVIDER, '')]
        print(f"🔑 Проверка ключей {label}: {len(keys)}")
        for idx, key in enumerate(keys, 1):
            print(f"   • Ключ {idx}: {mask_api_key(key)} (длина {len(key)} символов)")
            try:
                (key or '').encode('ascii')
            except UnicodeEncodeError:
                print("     ❌ ОШИБКА: API-ключ содержит недопустимые символы!")
                print("     Проверьте файл private.txt на наличие невидимых символов")
                raise SystemExit(1)
        print("     ✅ API-ключи корректные (ASCII)")
        return
    self._check_google_key_chars()


# ── Model / reasoning selection parsing (moved from main.py, step 4d) ──────
def parse_model_choice(text):
    """'2' → номер из MODEL_CHOICES; иначе None. Чистая."""
    s = str(text or '').strip()
    if not s.isdigit():
        return None
    number = int(s)
    return number if 1 <= number <= len(MODEL_CHOICES) else None


def parse_reasoning_choice(text):
    """'1'..'4' → номер из REASONING_CHOICES; иначе None. Чистая."""
    s = str(text or '').strip()
    if not s.isdigit():
        return None
    number = int(s)
    return number if 1 <= number <= len(REASONING_CHOICES) else None


def parse_model_command(text):
    """'model' / '/models' / 'model 2' → {'number': None|int}; иначе None.

    Чистая. Диапазон номера здесь не проверяется — это делает
    parse_model_choice, чтобы предупреждение о неверном номере жило в одном
    месте. 'model2' и 'modelsx' командой не считаются.
    """
    m = MODEL_COMMAND_RE.match(str(text or '').strip())
    if not m:
        return None
    raw = m.group(1)
    return {'number': int(raw) if raw is not None else None}


def model_choice_is_active(pending, chat_id, now=None):
    """Ждёт ли бот номер именно в этом чате и не истекло ли ожидание. Чистая."""
    if not pending or pending.get('chat_id') is None:
        return False
    if now is None:
        now = time.monotonic()
    return chat_id == pending['chat_id'] and now <= pending['expires_at']
