"""Per-model generation parameters and the model-choice/config logic.

The single place that derives context/output limits, reasoning effort and chunk
size for a model and provider, plus the pure model-selection helpers (provider
names, the role and reserve slots, the /model menus) and the MODEL_CONFIG.txt
reader, writer and active-model persistence. Re-exported by `main`, so callers
are unchanged.

Reading MODEL_CONFIG.txt does not touch the provider clients: rebuilding them
is a separate call (`core.llm.rebuild_clients()`), made by the caller.
"""

from __future__ import annotations

import os
import re
import time

from core.config import (ALLOWED_LLM_PROVIDERS, ALLOWED_REASONING_EFFORTS,
                         DEFAULT_CHUNK_MAX_CHARS,
                         DEFAULT_LLM_REQUEST_DEADLINE_SEC, MODEL_CONFIG_FILE,
                         PROVIDER_DISPLAY, chunk_overlap_for)
from core.files import update_env_value


def _rebuild_clients_after_reload(core):
    """Rebuild the provider clients after a model-config reload.

    `core.llm` imports this module for the model/provider names, so the import
    stays inside the call (no import cycle). A failed rebuild must not break
    the reload itself.
    """
    try:
        from core import llm as _llm
        _llm.rebuild_clients(core)
    except Exception:
        pass


def get_model_generation_config(core, model_name, provider=None):
    """
    Возвращает параметры генерации и чанкования для выбранной модели.

    Параметры берутся из MODEL_CONFIG.txt отдельно на провайдер
    (GEMINI_* / OPENROUTER_* / NVIDIA_*); env — только запасной вариант.
    provider=None → активный LLM_PROVIDER. Эта функция лишь подбирает
    безопасные дефолты и точечные overrides.
    """
    active_provider = provider or core.llm_provider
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
        _effort, _chunk, _prefix = core.reasoning_effort['openrouter'], core.chunk_max_chars['openrouter'], 'OPENROUTER'
    elif active_provider == 'nvidia':
        _effort, _chunk, _prefix = core.reasoning_effort['nvidia'], core.chunk_max_chars['nvidia'], 'NVIDIA'
    elif active_provider == 'opencode':
        _effort, _chunk, _prefix = core.reasoning_effort['opencode'], core.chunk_max_chars['opencode'], 'OPENCODE'
    elif active_provider == 'tokenharbor':
        _effort, _chunk, _prefix = core.reasoning_effort['tokenharbor'], core.chunk_max_chars['tokenharbor'], 'TOKENHARBOR'
    else:
        _effort, _chunk, _prefix = core.reasoning_effort['google'], core.chunk_max_chars['google'], 'GEMINI'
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


# Абсолютный предел на ОДИН запрос к модели (имя историческое: запрос идёт
# активному провайдеру). Тайм-аут httpx (600с у http_client ниже) — предел на
# одно ЧТЕНИЕ из сокета, и он сбрасывается на каждом принятом байте. Инцидент
# 16.11.2026 (tokenharbor, deepseek-v4.1-flash:free): шлюз два часа присылал по
# 30–40 байт служебных «капель», запрос не таймаутился, прогон расписания 06:05
# висел до перезапуска сервиса — заказчик не получил ни отчёта, ни ошибки, а
# замок владельца держал остальные расписания. Общего предела у httpx нет
# (только connect/read/write/pool — см. httpx/_config.py), поэтому срок ставит
# asyncio.wait_for: по истечении запрос отменяется целиком, часть помечается
# ошибкой и идёт обычным путём (добой, отчёт с пометкой о неполноте).
# 600с по замерам журнала: самый долгий законный запрос наблюдался ~300–350с
# (максимум одночастевого прогона 347с вместе со сбором сообщений, доставкой и
# HTML; на часть в двухчастевых прогонах до 1180 сообщений — 212–294с; формула
# оценки обещает 230с части максимального размера). То есть 600с — запас 1,7× к
# худшему наблюдению, и он же равен тайм-ауту чтения httpx: ответ, который молчит
# дольше, и так считается мёртвым, а законный ответ в это не упирается.
# Настраивается ключом LLM_REQUEST_DEADLINE_SEC в MODEL_CONFIG.txt: шлюзы
# терпят разное, и подбирать это удобнее без правки кода.


def normalize_llm_provider(value):
    """'Google ' → 'google'; мусор → None (вызыватель решает фолбэк). Чистая."""
    try:
        v = str(value or '').strip().lower()
    except Exception:
        return None
    return v if v in ALLOWED_LLM_PROVIDERS else None


def provider_temperature(core, provider=None):
    """Активная температура по провайдеру. Чистая (читает глобалы)."""
    p = provider or core.llm_provider
    if p == 'openrouter':
        return core.temperature['openrouter']
    if p == 'nvidia':
        return core.temperature['nvidia']
    if p == 'opencode':
        return core.temperature['opencode']
    if p == 'tokenharbor':
        return core.temperature['tokenharbor']
    return core.temperature['google']


def provider_display_name(core, provider=None):
    """Человекочитаемое имя провайдера для логов/TG. Чистая."""
    return PROVIDER_DISPLAY.get(provider or core.llm_provider, str(provider or core.llm_provider))


# Выбор модели для команды /model: (провайдер, модель, подпись). Порядок —
# это порядок цифр в сообщении. Верхние три — рабочий набор владельца: Qwen
# через подписку OpenRouter, DeepSeek через подписку OpenCode Go, Gemini.
# Четвёртая — GLM-5.3-Flash на той же подписке OpenCode Go (тот же ключ и
# тот же шлюз, меняется только имя модели). Пятая — DeepSeek V4.1 Flash Free
# через шлюз Token Harbor. Остальные модели провайдеров
# остаются доступны через /set_model.
MODEL_CHOICES = (
    ('openrouter', 'qwen/qwen3.8-flash', 'Qwen 3.8 Flash'),
    ('opencode', 'deepseek-v4.1-flash', 'DeepSeek V4.1 Flash'),
    ('google', 'gemini-3.6-flash', 'Gemini 3.6 Flash'),
    ('opencode', 'glm-5.3-flash', 'GLM-5.3-Flash'),
    ('tokenharbor', 'deepseek-v4.1-flash:free', 'DeepSeek V4.1 Flash Free'),
)

# Сколько ждём номер после списка /model. Ожидание живёт в памяти процесса:
# перезапуск его сбрасывает, ничего страшного.
MODEL_CHOICE_TTL_SEC = 300

# Уровни reasoning в порядке номеров меню. Кортеж, а не set: порядок цифр
# должен быть стабильным между сообщениями и запусками.
REASONING_CHOICES = ('none', 'low', 'medium', 'high')
REASONING_LABELS = {
    'none': 'без рассуждений',
    'low': 'низкий',
    'medium': 'средний',
    'high': 'высокий',
}


def format_model_menu(core, current_provider=None, current_model=None):
    """Нумерованный список моделей для /model. Чистая (читает два глобала)."""
    cp = current_provider or core.llm_provider
    cm = core.current_model if current_model is None else current_model
    lines = ['🤖 **Выберите модель для анализа**', '']
    for number, (provider, model, label) in enumerate(MODEL_CHOICES, 1):
        mark = ' ✅' if provider == cp and model == cm else ''
        lines.append(f'{number}. {label} — {provider_display_name(core, provider)}{mark}')
    lines += [
        '',
        f'Отправьте номер (1–{len(MODEL_CHOICES)}) в этот чат '
        f'в течение {MODEL_CHOICE_TTL_SEC // 60} минут.',
        f'Сейчас: `{cm or "не задана"}` ({provider_display_name(core, cp)}).',
    ]
    return '\n'.join(lines)


def format_reasoning_menu(core, provider=None, model=None):
    """Нумерованный список уровней reasoning для выбранной модели. Чистая.

    Текущее значение берётся у провайдера модели: в MODEL_CONFIG.txt
    reasoning задаётся на провайдера (одна строка <ПРЕФИКС>_REASONING_EFFORT),
    а не на каждое имя модели. Отмеченное ✅ и есть «прежнее значение»,
    которое останется, если номер не отправлять.
    """
    prov = provider or core.llm_provider
    current = str(provider_reasoning_effort(core, prov) or '').strip().lower()
    shown_model = model if model is not None else core.current_model
    lines = ['🧠 **Выберите уровень рассуждений**', '']
    lines.append(f'Модель: `{shown_model or "не задана"}` '
                 f'({provider_display_name(core, prov)})')
    lines.append('')
    for number, effort in enumerate(REASONING_CHOICES, 1):
        mark = ' ✅' if effort == current else ''
        lines.append(f'{number}. {effort} — {REASONING_LABELS[effort]}{mark}')
    lines += [
        '',
        f'Сейчас: {reasoning_display(core, prov)}',
        f'Отправьте номер (1–{len(REASONING_CHOICES)}) в этот чат '
        f'в течение {MODEL_CHOICE_TTL_SEC // 60} минут.',
        'Если не отправлять — останется текущее значение.',
    ]
    return '\n'.join(lines)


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


# Команда выбора модели: '/model', псевдоним '/models' и их голые формы в теме
# результатов. Необязательное число после слова — номер из списка.
MODEL_COMMAND_RE = re.compile(r'^/?(?:model|models)(?:\s+(\d+))?\s*$', re.IGNORECASE)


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


# --- MODEL_CONFIG.txt: где что лежит -------------------------------------
# Строка модели активного провайдера живёт в файле дважды: в блоке своего
# провайдера (какая модель у него вообще) и в хвостовом разделе «АКТИВНАЯ
# МОДЕЛЬ» (что выбрано сейчас; читается последней, поэтому она и решает).
# Обе копии пишет один код ниже и держит их одинаковыми. Блоки ищутся по
# заголовкам, а не по номерам строк: номера меняются от любой правки руками.
PROVIDER_BLOCK_HEADERS = {
    'google': '═══ GOOGLE',
    'openrouter': '═══ OPENROUTER',
    'opencode': '═══ OPENCODE',
    'nvidia': '═══ NVIDIA',
    'tokenharbor': '═══ TOKENHARBOR',
}
ACTIVE_SECTION_HEADER = '═══ АКТИВНАЯ МОДЕЛЬ'
ACTIVE_SECTION_TITLE = '# ═══ АКТИВНАЯ МОДЕЛЬ (строки пишет бот командой /model) ═══'
MODEL_KEYS = {'google': 'GEMINI_MODEL', 'openrouter': 'OPENROUTER_MODEL',
              'nvidia': 'NVIDIA_MODEL', 'opencode': 'OPENCODE_MODEL',
              'tokenharbor': 'TOKENHARBOR_MODEL'}

# Single owner registry of keys read from MODEL_CONFIG.txt (one owner = this
# core/generation layer; service settings live in SERVICE_SETTING_KEYS and
# core environment names in core.config.CORE_ENV_KEYS).
MODEL_CONFIG_KEYS = frozenset({
    'LLM_PROVIDER', 'PROVIDER', 'ACTIVE_PROVIDER',
    'ADMIN_LLM_PROVIDER', 'ADMIN_MODEL',
    'GUEST_LLM_PROVIDER', 'GUEST_MODEL',
    'LLM_RESERVE_PROVIDER', 'LLM_RESERVE_MODEL',
    'MODEL', 'TEMPERATURE', 'REASONING_EFFORT', 'CHUNK_MAX_CHARS',
    'GEMINI_MODEL', 'GEMINI_TEMPERATURE', 'GEMINI_REASONING_EFFORT',
    'GEMINI_CHUNK_MAX_CHARS',
    'OPENROUTER_MODEL', 'OPENROUTER_TEMPERATURE',
    'OPENROUTER_REASONING_EFFORT', 'OPENROUTER_CHUNK_MAX_CHARS',
    'NVIDIA_MODEL', 'NVIDIA_TEMPERATURE', 'NVIDIA_REASONING_EFFORT',
    'NVIDIA_CHUNK_MAX_CHARS',
    'OPENCODE_MODEL', 'OPENCODE_TEMPERATURE', 'OPENCODE_REASONING_EFFORT',
    'OPENCODE_CHUNK_MAX_CHARS',
    'TOKENHARBOR_MODEL', 'TOKENHARBOR_TEMPERATURE',
    'TOKENHARBOR_REASONING_EFFORT', 'TOKENHARBOR_CHUNK_MAX_CHARS',
    'LLM_CHUNK_PARALLEL', 'LLM_CHUNK_DELAY_SEC', 'LLM_REQUEST_DEADLINE_SEC',
    'USE_REASONING', 'USE_HTML_EXPORT',
    'RAG_EMBEDDING_MODEL', 'RAG_EMBEDDING_REVISION',
    'RAG_EMBEDDING_ONNX_VARIANT', 'RAG_EMBEDDING_DIM',
    'RAG_EMBEDDING_MAX_TOKENS', 'RAG_EMBEDDING_QUERY_PREFIX',
    'RAG_EMBEDDING_PASSAGE_PREFIX', 'RAG_EMBEDDING_POOLING',
    'RAG_EMBEDDING_NORMALIZE', 'RAG_CHUNKER_VERSION',
})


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


def _provider_runtime_model(core, provider):
    """Модель провайдера из рантайм-глобалов (запасной вариант). Чистая."""
    return {
        'google': core.default_model['google'],
        'openrouter': core.default_model['openrouter'],
        'nvidia': core.default_model['nvidia'],
        'opencode': core.default_model['opencode'],
        'tokenharbor': core.default_model['tokenharbor'],
    }.get(provider, '')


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
    lines[:] = [line for line in lines if _live_key(line) not in legacy]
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
    if any(line.strip().startswith('#') and '═══' in line for line in tail):
        # Внутри раздела оказался чужой блок (правка руками). Не рискуем его
        # потерей: пару пишем в самый конец файла, раздел не трогаем.
        while lines and lines[-1].strip() == '':
            lines.pop()
    else:
        kept_tail = [line for line in tail if _live_key(line) is None]
        while kept_tail and kept_tail[-1].strip() == '':
            kept_tail.pop()
        lines[start + 1:] = kept_tail
    lines.append('')
    lines.append(f'LLM_PROVIDER={provider}')
    lines.append('')
    lines.append(f'{MODEL_KEYS[provider]}={model}')


def _persist_llm_provider(core, filename, provider):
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
        model = _model_from_lines(lines, provider) or _provider_runtime_model(core, provider)
        _write_active_section(lines, provider, model)
        with open(filename, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
        return True
    except Exception as e:
        print(f"⚠️ Не удалось записать LLM_PROVIDER в {filename}: {e}")
        return False


def apply_model_selection(core, provider, model=None):
    """Ставит провайдера (и при желании его модель), сохраняет в MODEL_CONFIG.txt.

    Вызывать под config_lock. Возвращает модель, которая стала активной.
    """
    _persist_llm_provider(core, MODEL_CONFIG_FILE, provider)
    core.llm_provider = provider
    if model:
        save_model_config(core, MODEL_CONFIG_FILE, model, core.use_reasoning,
                          core.use_html_export, provider=provider)
    (core.current_model, core.use_reasoning,
     core.use_html_export) = load_model_config(core, MODEL_CONFIG_FILE)
    _rebuild_clients_after_reload(core)
    return core.current_model


def apply_role_model_selection(core, role, provider, model):
    """Ставит слот роли (глобалы + MODEL_CONFIG.txt), возвращает (provider, model).

    Вызывать под config_lock. Файл важнее env: update_env_value пишет
    последнюю строку, парсер берёт последнюю. Явная запись значений.
    """
    if role not in ('admin', 'guest'):
        raise ValueError(f"unknown role {role!r}")
    if provider not in ALLOWED_LLM_PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}")
    model = str(model or '').strip()
    if not model:
        raise ValueError("empty model")
    _provider_key = 'ADMIN_LLM_PROVIDER' if role == 'admin' else 'GUEST_LLM_PROVIDER'
    _model_key = 'ADMIN_MODEL' if role == 'admin' else 'GUEST_MODEL'
    ok1 = update_env_value(MODEL_CONFIG_FILE, _provider_key, provider)
    ok2 = update_env_value(MODEL_CONFIG_FILE, _model_key, model)
    if not (ok1 and ok2):
        return None
    if role == 'admin':
        core.admin_llm_provider, core.admin_model = provider, model
    else:
        core.guest_llm_provider, core.guest_model = provider, model
    return provider, model


def apply_reserve_model_selection(core, provider, model):
    """Ставит общую резервную модель (глобалы + MODEL_CONFIG.txt).

    Пустая модель или неизвестный провайдер — ValueError: резерв, который
    молча указывает в никуда, хуже его отсутствия. Вызывать под config_lock.
    Возвращает (provider, model) или None, если файл записать не удалось.
    """
    prov = str(provider or '').strip().lower()
    if prov not in ALLOWED_LLM_PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}")
    mdl = str(model or '').strip()
    if not mdl:
        raise ValueError("empty model")
    ok1 = update_env_value(MODEL_CONFIG_FILE, 'LLM_RESERVE_PROVIDER', prov)
    ok2 = update_env_value(MODEL_CONFIG_FILE, 'LLM_RESERVE_MODEL', mdl)
    if not (ok1 and ok2):
        return None
    core.reserve_provider, core.reserve_model = prov, mdl
    return prov, mdl


def clear_reserve_model_selection(core):
    """Выключает резерв: пишет пустые строки (парсер понимает их как «нет»)."""
    ok1 = update_env_value(MODEL_CONFIG_FILE, 'LLM_RESERVE_PROVIDER', '')
    ok2 = update_env_value(MODEL_CONFIG_FILE, 'LLM_RESERVE_MODEL', '')
    if not (ok1 and ok2):
        return False
    core.reserve_provider, core.reserve_model = '', ''
    return True


def resolve_role_model(core, role=None, provider=None, model=None):
    """Слот модели для запроса: (provider, model, reasoning_effort, chunk_max_chars).

    Приоритет: явные provider/model вызывателя → слот роли → активные глобалы
    (None-роль = прежнее поведение). Ошибка роли — ValueError: тихий фолбэк
    админского запроса на гостевой слот опаснее честного падения.
    Provider-параметры (temperature/reasoning/chunk) берутся от фактического
    провайдера — get_model_generation_config сам знает их глобалы.
    """
    if role == 'admin':
        slot_provider, slot_model = core.admin_llm_provider, core.admin_model
    elif role == 'guest':
        slot_provider, slot_model = core.guest_llm_provider, core.guest_model
    elif role is None:
        slot_provider, slot_model = core.llm_provider, core.current_model
    else:
        raise ValueError(f"unknown role {role!r}")
    prov = provider or slot_provider or core.llm_provider
    if prov not in ALLOWED_LLM_PROVIDERS:
        prov = 'google'
    mdl = model or slot_model or core.current_model
    model_config = get_model_generation_config(core, mdl, prov)
    return prov, mdl, model_config['reasoning_effort'], model_config['chunk_max_chars']


def load_model_config(core, filename):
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
      ADMIN_LLM_PROVIDER / ADMIN_MODEL — слот админской модели (stage-2)
      GUEST_LLM_PROVIDER / GUEST_MODEL — слот гостевой модели (stage-2)
      MODEL / TEMPERATURE / REASONING_EFFORT / CHUNK_MAX_CHARS — общее
        переопределение для активного провайдера (обратная совместимость).
      LLM_CHUNK_PARALLEL / LLM_CHUNK_DELAY_SEC — части одного чата: сколько
        считать одновременно и какая пауза между ними.
      LLM_REQUEST_DEADLINE_SEC — абсолютный предел на один запрос к модели.
      USE_REASONING / USE_HTML_EXPORT — наследие, kept.
    Файл секретов хранит только ключи (GOOGLE*/OPENROUTER/NVIDIA/OPENCODE_GO/TOKENHARBOR + Telegram).

    Args:
        filename: Путь к файлу с конфигурацией модели

    Returns:
        Кортеж (model_name, use_reasoning, use_html_export) для активного провайдера.
    """
    # Части одного чата — рантайм-настройка, не часть слоя генерации (остаётся
    # на модульных именах до шага 4).

    def _finish(model, reasoning, html):
        """Записать итог в объект конфигурации (один путь записи)."""
        core.current_model = model
        core.use_reasoning = reasoning
        core.use_html_export = html
        return model, reasoning, html

    # Активная модель = модель активного провайдера (фолбэк — env).
    _active_model_fallback = {
        'google': core.default_model['google'],
        'openrouter': core.default_model['openrouter'],
        'nvidia': core.default_model['nvidia'],
        'opencode': core.default_model['opencode'],
        'tokenharbor': core.default_model['tokenharbor'],
    }.get(core.llm_provider, core.default_model['google'])
    default_model = _active_model_fallback
    default_reasoning = False
    default_html_export = True  # По умолчанию используем HTML

    if not os.path.exists(filename):
        # Не выводим предупреждение, если модель уже задана в окружении
        if not (core.default_model['google'] or core.default_model['openrouter']
                or core.default_model['nvidia'] or core.default_model['opencode']
                or core.default_model['tokenharbor']):
            print(f"⚠️  Файл {filename} не найден и модель не задана")
        return _finish(default_model, default_reasoning, default_html_export)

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
                elif key in ('ADMIN_LLM_PROVIDER', 'GUEST_LLM_PROVIDER',
                             'ADMIN_MODEL', 'GUEST_MODEL'):
                    # Слоты ролей (stage-2): провайдер — с нормализацией позже,
                    # модель — как есть. Только непустые значения (сброс слота
                    # делается удалением строки из файла или списанием пустой,
                    # как у остальных параметров).
                    if value:
                        new_value = (value.strip().lower()
                                     if key.endswith('_PROVIDER') else value.strip())
                        prev_value = seen_values.get(key)
                        if prev_value is not None and prev_value != new_value:
                            print(f"⚠️  Дубликат ключа {key} в {filename}: "
                                  f"'{prev_value}' перекрыт '{new_value}' — "
                                  f"действует последняя строка")
                        seen_values[key] = new_value
                        vals[key] = new_value
                elif key in ('MODEL', 'GEMINI_MODEL', 'OPENROUTER_MODEL', 'NVIDIA_MODEL', 'OPENCODE_MODEL',
                             'TOKENHARBOR_MODEL',
                             'TEMPERATURE', 'GEMINI_TEMPERATURE', 'OPENROUTER_TEMPERATURE', 'NVIDIA_TEMPERATURE',
                             'OPENCODE_TEMPERATURE', 'TOKENHARBOR_TEMPERATURE',
                             'REASONING_EFFORT', 'GEMINI_REASONING_EFFORT',
                             'OPENROUTER_REASONING_EFFORT', 'NVIDIA_REASONING_EFFORT',
                             'OPENCODE_REASONING_EFFORT', 'TOKENHARBOR_REASONING_EFFORT',
                             'CHUNK_MAX_CHARS', 'GEMINI_CHUNK_MAX_CHARS',
                             'OPENROUTER_CHUNK_MAX_CHARS', 'NVIDIA_CHUNK_MAX_CHARS',
                             'OPENCODE_CHUNK_MAX_CHARS', 'TOKENHARBOR_CHUNK_MAX_CHARS',
                             'LLM_CHUNK_PARALLEL', 'LLM_CHUNK_DELAY_SEC',
                             'LLM_REQUEST_DEADLINE_SEC',
                             'RAG_EMBEDDING_MODEL', 'RAG_EMBEDDING_REVISION',
                             'RAG_EMBEDDING_ONNX_VARIANT', 'RAG_EMBEDDING_DIM',
                             'RAG_EMBEDDING_MAX_TOKENS',
                             'RAG_EMBEDDING_QUERY_PREFIX',
                             'RAG_EMBEDDING_PASSAGE_PREFIX',
                             'RAG_EMBEDDING_POOLING', 'RAG_EMBEDDING_NORMALIZE',
                             'RAG_CHUNKER_VERSION'):
                    is_prefix = key.endswith('_PREFIX')
                    if value or is_prefix:
                        lowered = ('REASONING' in key
                                   or key in ('RAG_EMBEDDING_POOLING',
                                              'RAG_EMBEDDING_NORMALIZE'))
                        new_value = (value.strip().lower() if lowered
                                     else value.strip())
                        prev_value = seen_values.get(key)
                        if prev_value is not None and prev_value != new_value:
                            print(f"⚠️  Дубликат ключа {key} в {filename}: "
                                  f"'{prev_value}' перекрыт '{new_value}' — "
                                  f"действует последняя строка")
                        seen_values[key] = new_value
                        vals[key] = new_value
                        if not key.startswith('RAG_'):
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
                core.temperature_str['google'] = raw
                core.temperature['google'] = parsed
            elif prefix == 'OPENROUTER':
                core.temperature_str['openrouter'] = raw
                core.temperature['openrouter'] = parsed
            elif prefix == 'NVIDIA':
                core.temperature_str['nvidia'] = raw
                core.temperature['nvidia'] = parsed
            elif prefix == 'OPENCODE':
                core.temperature_str['opencode'] = raw
                core.temperature['opencode'] = parsed
            elif prefix == 'TOKENHARBOR':
                core.temperature_str['tokenharbor'] = raw
                core.temperature['tokenharbor'] = parsed

        # Провайдер: файл важнее env.
        if file_provider:
            norm = normalize_llm_provider(file_provider)
            if norm:
                core.llm_provider = norm
            else:
                print(
                    f"⚠️  Неверное значение LLM_PROVIDER={file_provider} in {filename}. "
                    f"Допустимые: {', '.join(ALLOWED_LLM_PROVIDERS)}. Оставляю {core.llm_provider}."
                )
        # Слоты ролей (файл важнее env). Провайдер валидируем нормализацией:
        # ошибка — держим прежнее значение и предупрежаем, как у LLM_PROVIDER.
        slot_provider_values = {
            'ADMIN_LLM_PROVIDER': 'ADMIN_LLM_PROVIDER',
            'GUEST_LLM_PROVIDER': 'GUEST_LLM_PROVIDER',
        }
        for slot_key, slot_global in slot_provider_values.items():
            raw = vals.get(slot_key)
            if not raw:
                continue
            norm = normalize_llm_provider(raw)
            if norm:
                if slot_global == 'ADMIN_LLM_PROVIDER':
                    core.admin_llm_provider = norm
                else:
                    core.guest_llm_provider = norm
            else:
                print(
                    f"⚠️  Неверное значение {slot_key}={raw} in {filename}. "
                    f"Допустимые: {', '.join(ALLOWED_LLM_PROVIDERS)}. "
                    f"Оставляю прежний слот."
                )
        if vals.get('ADMIN_MODEL'):
            core.admin_model = vals['ADMIN_MODEL']
        if vals.get('GUEST_MODEL'):
            core.guest_model = vals['GUEST_MODEL']
        # Общая резервная модель: пустая строка — осознанное выключение
        # (кнопка «Выключить резерв» пишет именно пустые значения), поэтому
        # смотрим на присутствие ключа, а не на непустое значение.
        if 'LLM_RESERVE_PROVIDER' in seen_keys:
            raw = vals.get('LLM_RESERVE_PROVIDER', '')
            norm = normalize_llm_provider(raw) if raw else ''
            if raw and not norm:
                print(
                    f"⚠️  Неверное значение LLM_RESERVE_PROVIDER={raw} in "
                    f"{filename}. Допустимые: "
                    f"{', '.join(ALLOWED_LLM_PROVIDERS)}. Резерв выключен.")
                core.reserve_provider = ''
            else:
                core.reserve_provider = norm or ''
        if 'LLM_RESERVE_MODEL' in seen_keys:
            core.reserve_model = vals.get('LLM_RESERVE_MODEL', '') or ''
        # Модели по провайдерам (файл важнее env).
        if vals.get('GEMINI_MODEL'):
            core.default_model['google'] = vals['GEMINI_MODEL']
        if vals.get('OPENROUTER_MODEL'):
            core.default_model['openrouter'] = vals['OPENROUTER_MODEL']
        if vals.get('NVIDIA_MODEL'):
            core.default_model['nvidia'] = vals['NVIDIA_MODEL']
        if vals.get('OPENCODE_MODEL'):
            core.default_model['opencode'] = vals['OPENCODE_MODEL']
        if vals.get('TOKENHARBOR_MODEL'):
            core.default_model['tokenharbor'] = vals['TOKENHARBOR_MODEL']
        # Параметры по провайдерам.
        # Effort — по присутствию ключа: пустое значение сбрасывает в ''
        # (дефолт модели, параметр не отправляем). Остальные — по значению.
        if 'GEMINI_REASONING_EFFORT' in seen_keys:
            core.reasoning_effort['google'] = vals.get('GEMINI_REASONING_EFFORT', '')
        if vals.get('GEMINI_CHUNK_MAX_CHARS'):
            core.chunk_max_chars['google'] = vals['GEMINI_CHUNK_MAX_CHARS']
        if vals.get('GEMINI_TEMPERATURE'):
            _apply_temp(vals['GEMINI_TEMPERATURE'], 'GEMINI')
        if 'OPENROUTER_REASONING_EFFORT' in seen_keys:
            core.reasoning_effort['openrouter'] = vals.get('OPENROUTER_REASONING_EFFORT', '')
        if vals.get('OPENROUTER_CHUNK_MAX_CHARS'):
            core.chunk_max_chars['openrouter'] = vals['OPENROUTER_CHUNK_MAX_CHARS']
        if vals.get('OPENROUTER_TEMPERATURE'):
            _apply_temp(vals['OPENROUTER_TEMPERATURE'], 'OPENROUTER')
        if 'NVIDIA_REASONING_EFFORT' in seen_keys:
            core.reasoning_effort['nvidia'] = vals.get('NVIDIA_REASONING_EFFORT', '')
        if vals.get('NVIDIA_CHUNK_MAX_CHARS'):
            core.chunk_max_chars['nvidia'] = vals['NVIDIA_CHUNK_MAX_CHARS']
        if vals.get('NVIDIA_TEMPERATURE'):
            _apply_temp(vals['NVIDIA_TEMPERATURE'], 'NVIDIA')
        if 'OPENCODE_REASONING_EFFORT' in seen_keys:
            core.reasoning_effort['opencode'] = vals.get('OPENCODE_REASONING_EFFORT', '')
        if vals.get('OPENCODE_CHUNK_MAX_CHARS'):
            core.chunk_max_chars['opencode'] = vals['OPENCODE_CHUNK_MAX_CHARS']
        if vals.get('OPENCODE_TEMPERATURE'):
            _apply_temp(vals['OPENCODE_TEMPERATURE'], 'OPENCODE')
        if 'TOKENHARBOR_REASONING_EFFORT' in seen_keys:
            core.reasoning_effort['tokenharbor'] = vals.get('TOKENHARBOR_REASONING_EFFORT', '')
        if vals.get('TOKENHARBOR_CHUNK_MAX_CHARS'):
            core.chunk_max_chars['tokenharbor'] = vals['TOKENHARBOR_CHUNK_MAX_CHARS']
        if vals.get('TOKENHARBOR_TEMPERATURE'):
            _apply_temp(vals['TOKENHARBOR_TEMPERATURE'], 'TOKENHARBOR')
        # Параллельность частей одного длинного чата (см. `CHUNK_PARALLEL`).
        # Не число или ноль — остаёмся на одной части: лучше медленнее, чем
        # неизвестный потолок параллельных запросов у провайдера.
        if vals.get('LLM_CHUNK_PARALLEL'):
            try:
                core.chunk_parallel = max(1, int(vals['LLM_CHUNK_PARALLEL']))
            except ValueError:
                core.chunk_parallel = 1
                print(f"⚠️  Неверное значение LLM_CHUNK_PARALLEL: "
                      f"{vals['LLM_CHUNK_PARALLEL']}. Ожидается целое число > 0. "
                      f"Части считаются по одной.")
        # Пауза между частями, когда они идут по одной (см. `CHUNK_DELAY_SECONDS`).
        # Ноль — законное значение (части подряд), поэтому проверяем наличие
        # ключа, а не его истинность.
        if 'LLM_CHUNK_DELAY_SEC' in vals:
            raw_delay = vals['LLM_CHUNK_DELAY_SEC']
            try:
                core.chunk_delay_seconds = max(0.0, float(raw_delay))
            except (TypeError, ValueError):
                core.chunk_delay_seconds = 0.0
                print(f"⚠️  Неверное значение LLM_CHUNK_DELAY_SEC: {raw_delay}. "
                      f"Ожидается число секунд >= 0. Паузы между частями нет.")
        # Абсолютный предел на один запрос к модели (см. `LLM_REQUEST_DEADLINE_SEC`).
        # Ноль и мусор — не законные значения: предел существует ровно для того,
        # чтобы запрос не висел вечно, поэтому при непонятном значении остаёмся
        # на дефолте, а не выключаем защиту.
        if 'LLM_REQUEST_DEADLINE_SEC' in vals:
            raw_deadline = vals['LLM_REQUEST_DEADLINE_SEC']
            try:
                parsed_deadline = float(raw_deadline)
            except (TypeError, ValueError):
                parsed_deadline = 0.0
            if parsed_deadline > 0:
                core.llm_request_deadline_sec = parsed_deadline
            else:
                core.llm_request_deadline_sec = DEFAULT_LLM_REQUEST_DEADLINE_SEC
                print(f"⚠️  Неверное значение LLM_REQUEST_DEADLINE_SEC: "
                      f"{raw_deadline}. Ожидается число секунд > 0. "
                      f"Остаётся {DEFAULT_LLM_REQUEST_DEADLINE_SEC:g}с.")
        # RAG embedding profile (MODEL_CONFIG.txt section). Bad values keep the
        # previous value and warn; an empty prefix is valid (models without
        # instructions, e.g. the MiniLM comparison profile).
        for key, attr, allow_empty in (
                ('RAG_EMBEDDING_MODEL', 'rag_embedding_model', False),
                ('RAG_EMBEDDING_REVISION', 'rag_embedding_revision', False),
                ('RAG_EMBEDDING_ONNX_VARIANT', 'rag_embedding_onnx_variant', False),
                ('RAG_EMBEDDING_QUERY_PREFIX', 'rag_embedding_query_prefix', True),
                ('RAG_EMBEDDING_PASSAGE_PREFIX', 'rag_embedding_passage_prefix', True),
                ('RAG_EMBEDDING_POOLING', 'rag_embedding_pooling', False),
                ('RAG_CHUNKER_VERSION', 'rag_chunker_version', False)):
            if key not in seen_keys:
                continue
            value = vals.get(key, '')
            if value or allow_empty:
                setattr(core, attr, value)
            else:
                print(f"⚠️  Пустое значение {key} in {filename}; "
                      f"оставляю {getattr(core, attr)!r}")
        for key, attr in (('RAG_EMBEDDING_DIM', 'rag_embedding_dim'),
                          ('RAG_EMBEDDING_MAX_TOKENS', 'rag_embedding_max_tokens')):
            if key in seen_keys:
                try:
                    parsed_dim = int(vals.get(key, ''))
                except (TypeError, ValueError):
                    parsed_dim = 0
                if parsed_dim > 0:
                    setattr(core, attr, parsed_dim)
                else:
                    print(f"⚠️  Неверное значение {key}={vals.get(key)!r} "
                          f"in {filename}; оставляю {getattr(core, attr)}")
        if 'RAG_EMBEDDING_NORMALIZE' in seen_keys:
            core.rag_embedding_normalize = vals.get(
                'RAG_EMBEDDING_NORMALIZE', '1').lower() not in (
                    '0', 'false', 'no', 'off', 'нет')
        if core.rag_embedding_pooling not in ('mean', 'cls'):
            print(f"⚠️  Неверное значение RAG_EMBEDDING_POOLING="
                  f"{core.rag_embedding_pooling!r}; использую mean")
            core.rag_embedding_pooling = 'mean'
        # Общее переопределение для активного провайдера (обратная совместимость).
        if vals.get('MODEL'):
            if core.llm_provider == 'openrouter':
                core.default_model['openrouter'] = vals['MODEL']
            elif core.llm_provider == 'nvidia':
                core.default_model['nvidia'] = vals['MODEL']
            elif core.llm_provider == 'opencode':
                core.default_model['opencode'] = vals['MODEL']
            elif core.llm_provider == 'tokenharbor':
                core.default_model['tokenharbor'] = vals['MODEL']
            else:
                core.default_model['google'] = vals['MODEL']
        if file_effort_generic:
            if core.llm_provider == 'openrouter':
                core.reasoning_effort['openrouter'] = file_effort_generic
            elif core.llm_provider == 'nvidia':
                core.reasoning_effort['nvidia'] = file_effort_generic
            elif core.llm_provider == 'opencode':
                core.reasoning_effort['opencode'] = file_effort_generic
            elif core.llm_provider == 'tokenharbor':
                core.reasoning_effort['tokenharbor'] = file_effort_generic
            else:
                core.reasoning_effort['google'] = file_effort_generic
        if file_chunk_generic:
            if core.llm_provider == 'openrouter':
                core.chunk_max_chars['openrouter'] = file_chunk_generic
            elif core.llm_provider == 'nvidia':
                core.chunk_max_chars['nvidia'] = file_chunk_generic
            elif core.llm_provider == 'opencode':
                core.chunk_max_chars['opencode'] = file_chunk_generic
            elif core.llm_provider == 'tokenharbor':
                core.chunk_max_chars['tokenharbor'] = file_chunk_generic
            else:
                core.chunk_max_chars['google'] = file_chunk_generic
        if file_temp_generic is not None:
            _apply_temp(file_temp_generic, {'google': 'GEMINI', 'openrouter': 'OPENROUTER',
                                            'nvidia': 'NVIDIA', 'opencode': 'OPENCODE',
                                            'tokenharbor': 'TOKENHARBOR'}[core.llm_provider])

        # Активная модель + флаг reasoning активного провайдера.
        _active_models = {
            'google': core.default_model['google'],
            'openrouter': core.default_model['openrouter'],
            'nvidia': core.default_model['nvidia'],
            'opencode': core.default_model['opencode'],
            'tokenharbor': core.default_model['tokenharbor'],
        }
        default_model = _active_models.get(core.llm_provider, core.default_model['google'])
        _active_effort = {
            'google': core.reasoning_effort['google'],
            'openrouter': core.reasoning_effort['openrouter'],
            'nvidia': core.reasoning_effort['nvidia'],
            'opencode': core.reasoning_effort['opencode'],
            'tokenharbor': core.reasoning_effort['tokenharbor'],
        }.get(core.llm_provider, '')
        if _active_effort in ALLOWED_REASONING_EFFORTS or _active_effort == 'none':
            if _active_effort:
                use_reasoning = (_active_effort != 'none')

        return _finish(default_model, use_reasoning, use_html_export)
    except Exception as e:
        print(f"❌ Ошибка при чтении {filename}: {e}")
        return _finish(default_model, default_reasoning, default_html_export)


def refresh_model_config(core):
    """Re-read MODEL_CONFIG.txt into runtime globals (best-effort).

    Historical: used by the Actions leader loop; now it backs /reload_config
    style refreshes only. Returns (model, reasoning, html).
    """
    (core.current_model, core.use_reasoning,
     core.use_html_export) = load_model_config(core, MODEL_CONFIG_FILE)
    _rebuild_clients_after_reload(core)
    return core.current_model, core.use_reasoning, core.use_html_export


def save_model_config(core, filename, model, use_reasoning, use_html_export=True, provider=None):
    """Сохраняет модель провайдера в файл (read-modify-write).

    Строка <ПРЕФИКС>_MODEL= пишется на своё место — первой живой строкой
    блока провайдера; остальные строки файла сохраняются. Если провайдер
    активен, хвостовая копия («АКТИВНАЯ МОДЕЛЬ») переписывается на ту же
    модель: копий должно быть ровно две и они обязаны совпадать.
    provider=None → активный LLM_PROVIDER.
    """
    active_provider = provider or core.llm_provider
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
        if active_provider == core.llm_provider:
            _write_active_section(kept, active_provider, model)
        with open(filename, 'w', encoding='utf-8') as f:
            f.write('\n'.join(kept) + '\n')
        # Обновляем активную модель/модель провайдера в объекте конфигурации.
        core.default_model[active_provider] = model
        core.current_model = model
        return True
    except Exception as e:
        print(f"❌ Ошибка при сохранении {filename}: {e}")
        return False


def save_reasoning_effort(core, filename, provider, effort):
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

    core.reasoning_effort[provider] = value
    if provider == core.llm_provider:
        core.use_reasoning = bool(value) and value != 'none'
    return True


# Имя ключа effort в MODEL_CONFIG.txt на провайдера — для подписей в TG:
# владелец видит не только значение, но и где его править.
REASONING_EFFORT_KEYS = {
    'google': 'GEMINI_REASONING_EFFORT',
    'openrouter': 'OPENROUTER_REASONING_EFFORT',
    'nvidia': 'NVIDIA_REASONING_EFFORT',
    'opencode': 'OPENCODE_REASONING_EFFORT',
    'tokenharbor': 'TOKENHARBOR_REASONING_EFFORT',
}


def provider_reasoning_effort(core, provider=None):
    """reasoning_effort провайдера из конфига ('' — не задан). Чистая.

    Значения читаются в момент вызова: после /reload_config и смены модели
    глобалы уже новые, поэтому подпись всегда показывает текущее состояние.
    """
    prov = provider or core.llm_provider
    return {
        'google': core.reasoning_effort['google'],
        'openrouter': core.reasoning_effort['openrouter'],
        'nvidia': core.reasoning_effort['nvidia'],
        'opencode': core.reasoning_effort['opencode'],
        'tokenharbor': core.reasoning_effort['tokenharbor'],
    }.get(prov, '')


def reasoning_display(core, provider=None):
    """Текущий reasoning для подписи в TG: 'low (OPENCODE_REASONING_EFFORT)'.

    Параметр не задан → 'не задан → дефолт модели' (тогда шлюз решает сам).
    Чистая.
    """
    prov = provider or core.llm_provider
    effort = str(provider_reasoning_effort(core, prov) or '').strip().lower()
    if not effort:
        return 'не задан → дефолт модели'
    key = REASONING_EFFORT_KEYS.get(prov)
    return f'{effort} ({key})' if key else effort


def model_display_label(core, model=None, effort=None):
    """'model effort' для подписи в TG; пусто → показываем только модель.

    effort=None → reasoning активного провайдера. 'none' показываем явно,
    чтобы выбор владельца был виден в шапке. Чистая.
    """
    name = (model if model is not None else core.current_model) or ''
    name = str(name).strip()
    if effort is None:
        effort = provider_reasoning_effort(core)
    eff = (effort or '')
    eff = str(eff).strip().lower()
    if eff:
        return f"{name} {eff}".strip()
    return name
