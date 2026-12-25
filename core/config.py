"""Core configuration: providers, the `CoreConfig` object and its one reader.

`build_core_config()` is the single place that reads the core settings from the
environment and creates the process state (locks, caches, hooks). Who owns the
instance is the entry point (`main.new_core()`); nothing here is a module
global. `MODEL_CONFIG.txt` is read separately (`load_model_config`), because it
overrides the environment and can change at runtime. Lifted out of `main.py`
(step 5) and re-exported by it, so callers are unchanged.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass, field
from datetime import timedelta, timezone


# --- Ядро: конфигурация из окружения ---------------------------------------
# Единственное место чтения настроек ядра из окружения — build_core_config().
# Секреты приходят переменными окружения (их подаёт systemd через
# EnvironmentFile= либо точка входа читает файл секретов; см. комментарий у
# ENV_FILE). Всё прочитанное из окружения живёт в одном объекте CoreConfig.
# Модульные имена ниже — постоянные величины ядра: геометрия частей, политика
# повторов, адреса и таблицы провайдеров, MSK, текст промпта. Часть из них
# служит значением по умолчанию для полей CoreConfig (например,
# DEFAULT_LLM_REQUEST_DEADLINE_SEC), остальные модули `core.*` импортируют
# напрямую (core.chunk, core.llm, core.render). Переходного «совместимого
# слоя» здесь нет: настроек, которые жили бы и в объекте, и под именем модуля
# как два источника, тоже нет.
#
# MODEL_CONFIG.txt читается отдельно (load_model_config): он перекрывает
# окружение и меняется в рантайме (команда /model).

ALLOWED_LLM_PROVIDERS = ('google', 'openrouter', 'nvidia', 'opencode', 'tokenharbor')
ALLOWED_REASONING_EFFORTS = {'none', 'low', 'medium', 'high'}
# Абсолютный предел на один запрос к модели: без него шлюз, который «капает»
# байтами, держит запрос вечно. Настраивается LLM_REQUEST_DEADLINE_SEC.
DEFAULT_LLM_REQUEST_DEADLINE_SEC = 600
PROVIDER_BASE_URL = {
    'google': 'https://generativelanguage.googleapis.com/v1beta/openai/',
    'openrouter': 'https://openrouter.ai/api/v1',
    'nvidia': 'https://integrate.api.nvidia.com/v1',
    'opencode': 'https://opencode.ai/inference/go/openai/v1',
    'tokenharbor': 'https://tokenharbor.ai/v1',
}
PROVIDER_DISPLAY = {
    'google': 'Google Gemini',
    'openrouter': 'OpenRouter',
    'nvidia': 'NVIDIA',
    'opencode': 'OpenCode Go',
    'tokenharbor': 'Token Harbor',
}


from core.config_parse import lenient_int

# Explicit registries of environment names owned by the core layer. Model
# profile names live in core/generation.py::MODEL_CONFIG_KEYS (env is only a
# fallback for them; the file wins).
CORE_LLM_KEY_BASES = (
    'GOOGLE_API_KEY', 'OPENROUTER_API_KEY', 'NVIDIA_API_KEY',
    'OPENCODE_GO_API_KEY', 'TOKENHARBOR_API_KEY',
)
CORE_MODEL_ENV_KEYS = (
    'GEMINI_MODEL', 'OPENROUTER_MODEL', 'NVIDIA_MODEL', 'OPENCODE_MODEL',
    'TOKENHARBOR_MODEL', 'MODEL',
)
_PROVIDER_PREFIXES = ('GEMINI', 'OPENROUTER', 'NVIDIA', 'OPENCODE', 'TOKENHARBOR')
_PROVIDER_PARAM_SUFFIXES = (
    'MODEL', 'TEMPERATURE', 'REASONING_EFFORT', 'CHUNK_MAX_CHARS',
)
CORE_ENV_KEYS = frozenset({
    'TELEGRAM_API_ID', 'TELEGRAM_API_HASH', 'TELEGRAM_PHONE',
    'TELEGRAM_GROUP_ID',
    'LLM_PROVIDER', 'ADMIN_LLM_PROVIDER', 'ADMIN_MODEL',
    'GUEST_LLM_PROVIDER', 'GUEST_MODEL',
    'LLM_RESERVE_PROVIDER', 'LLM_RESERVE_MODEL',
    'RAG_EMBEDDING_MODEL', 'RAG_EMBEDDING_REVISION',
    'RAG_EMBEDDING_ONNX_VARIANT', 'RAG_EMBEDDING_DIM',
    'RAG_EMBEDDING_MAX_TOKENS', 'RAG_EMBEDDING_QUERY_PREFIX',
    'RAG_EMBEDDING_PASSAGE_PREFIX', 'RAG_EMBEDDING_POOLING',
    'RAG_EMBEDDING_NORMALIZE', 'RAG_CHUNKER_VERSION',
} | set(CORE_LLM_KEY_BASES) | set(CORE_MODEL_ENV_KEYS)
    | {f'{prefix}_{suffix}' for prefix in _PROVIDER_PREFIXES
       for suffix in _PROVIDER_PARAM_SUFFIXES})


@dataclass
class CoreConfig:
    """Настройки ядра, прочитанные из окружения (плюс значения по умолчанию).

    Рантайм-состояния здесь нет (списки ключей, позиции ротации, клиенты) —
    только то, что раньше было набором модульных переменных из env. Слоты
    ролей (stage-2): админ и гости читают разными провайдерами/моделями;
    параметры провайдера (temperature / reasoning_effort / chunk_max_chars) —
    свойство провайдера, а не роли.
    """
    api_id: object = None
    api_hash: object = None
    phone: object = None
    results_destination: object = 'me'
    google_api_key: str = ''
    openrouter_api_key: str = ''
    nvidia_api_key: str = ''
    opencode_api_key: str = ''
    tokenharbor_api_key: str = ''
    llm_provider: str = 'google'
    admin_llm_provider: str = ''
    admin_model: str = ''
    guest_llm_provider: str = ''
    guest_model: str = ''
    reserve_provider: str = ''
    reserve_model: str = ''
    opencode_session_id: str = ''
    default_model: dict = field(default_factory=dict)     # provider -> model
    reasoning_effort: dict = field(default_factory=dict)  # provider -> effort
    chunk_max_chars: dict = field(default_factory=dict)   # provider -> str
    temperature_str: dict = field(default_factory=dict)   # provider -> str
    temperature: dict = field(default_factory=dict)       # provider -> float
    current_model: str = ''
    use_reasoning: bool = False
    use_html_export: bool = True
    http_client: object = None
    clients: dict = field(default_factory=dict)           # provider -> client
    # Ключи и позиции ротации: состояние, которое меняется в рантайме (429,
    # выбор ключа на новое саммари, восстановление курсора из state).
    google_api_keys: list = field(default_factory=list)
    llm_api_keys: dict = field(default_factory=dict)       # provider -> [keys]
    current_google_key_index: int = 0
    google_analysis_counter: int = 0
    current_llm_key_index: dict = field(default_factory=dict)
    llm_key_cursor: dict = field(default_factory=dict)
    # Здоровье ключей: сухие ключи (до какого момента), причина/источник,
    # и аренда проверки ключа (один пробник на провайдера).
    dry_keys: dict = field(default_factory=dict)
    key_state: dict = field(default_factory=dict)
    key_probing: dict = field(default_factory=dict)
    # Глобальные списки фильтров (файлы) и кэш досчёта частичных сводок.
    excluded_users: list = field(default_factory=list)
    priority_users: list = field(default_factory=list)
    resume_cache: dict = field(default_factory=dict)
    # Рантайм-обвязка ядра: сериализация правок конфига, хук смены ключа,
    # хук прогресса, клиент-читатель по умолчанию и настройки частей.
    config_lock: object = None
    key_event_hook: object = None
    progress_hook: object = None
    telegram_client: object = None
    chunk_parallel: int = 1
    chunk_delay_seconds: float = 0.0
    llm_request_deadline_sec: float = 0.0
    # Local ONNX embedding profile for RAG (`MODEL_CONFIG.txt`, env fallback).
    # The model identity, variant, dimension, token limit and text prefixes
    # belong to the model, not to retrieval code; the configured values are
    # folded into the embedding fingerprint stored with each index generation.
    rag_embedding_model: str = 'intfloat/multilingual-e5-small'
    rag_embedding_revision: str = '614241f622f53c4eeff9890bdc4f31cfecc418b3'
    rag_embedding_onnx_variant: str = 'model.onnx'
    rag_embedding_dim: int = 384
    rag_embedding_max_tokens: int = 512
    rag_embedding_query_prefix: str = 'query:'
    rag_embedding_passage_prefix: str = 'passage:'
    rag_embedding_pooling: str = 'mean'
    rag_embedding_normalize: bool = True
    rag_chunker_version: str = '1'


def build_core_config(env=None):
    """Прочитать настройки ядра из окружения (единственное место чтения).

    `env` по умолчанию — os.environ; можно передать явно (тесты). К моменту
    вызова секреты уже в окружении: их загружает точка входа.
    """
    source = os.environ if env is None else env

    def get(name, default=''):
        return (source.get(name, default) or '').strip()

    cfg = CoreConfig()
    cfg.api_id = lenient_int(source, 'TELEGRAM_API_ID')
    cfg.api_hash = source.get('TELEGRAM_API_HASH')
    cfg.phone = source.get('TELEGRAM_PHONE')

    # ID канала для результатов (если не указан — «Избранное»).
    destination = source.get('TELEGRAM_GROUP_ID', 'me')
    if destination != 'me':
        try:
            destination = int(destination)
        except ValueError:
            print(f"⚠️  Неверный формат TELEGRAM_GROUP_ID: {destination}")
            print("   Использую 'Избранное' вместо канала")
            destination = 'me'
    cfg.results_destination = destination

    # Ключи LLM-провайдеров (только окружение/файл секретов).
    # OpenCode Go — подписка opencode.ai, ключ называется OPENCODE_GO_API_KEY.
    # Token Harbor: основной TOKENHARBOR_API_KEY + TOKENHARBOR_API_KEY1..N +
    # сводный TOKENHARBOR_API_KEYS — список собирает load_api_keys (ротация 429).
    cfg.google_api_key = get('GOOGLE_API_KEY')
    cfg.openrouter_api_key = get('OPENROUTER_API_KEY')
    cfg.nvidia_api_key = get('NVIDIA_API_KEY')
    cfg.opencode_api_key = get('OPENCODE_GO_API_KEY')
    cfg.tokenharbor_api_key = get('TOKENHARBOR_API_KEY')

    provider = get('LLM_PROVIDER', 'google').lower() or 'google'
    if provider not in ALLOWED_LLM_PROVIDERS:
        print(f"⚠️ Неверное значение LLM_PROVIDER={provider}, использую google")
        provider = 'google'
    cfg.llm_provider = provider

    # Слоты ролей и общая резервная модель (env как запасной вариант: файл
    # важнее, его читает load_model_config).
    cfg.admin_llm_provider = get('ADMIN_LLM_PROVIDER').lower()
    cfg.admin_model = get('ADMIN_MODEL')
    cfg.guest_llm_provider = get('GUEST_LLM_PROVIDER').lower()
    cfg.guest_model = get('GUEST_MODEL')
    cfg.reserve_provider = get('LLM_RESERVE_PROVIDER').lower()
    cfg.reserve_model = get('LLM_RESERVE_MODEL')

    # RAG embedding profile (env fallback; MODEL_CONFIG.txt wins).
    cfg.rag_embedding_model = get('RAG_EMBEDDING_MODEL') or cfg.rag_embedding_model
    cfg.rag_embedding_revision = get('RAG_EMBEDDING_REVISION') or cfg.rag_embedding_revision
    cfg.rag_embedding_onnx_variant = get('RAG_EMBEDDING_ONNX_VARIANT') or cfg.rag_embedding_onnx_variant
    _rag_dim = lenient_int(source, 'RAG_EMBEDDING_DIM')
    if _rag_dim and _rag_dim > 0:
        cfg.rag_embedding_dim = _rag_dim
    _rag_max = lenient_int(source, 'RAG_EMBEDDING_MAX_TOKENS')
    if _rag_max and _rag_max > 0:
        cfg.rag_embedding_max_tokens = _rag_max
    if 'RAG_EMBEDDING_QUERY_PREFIX' in source:
        cfg.rag_embedding_query_prefix = get('RAG_EMBEDDING_QUERY_PREFIX')
    if 'RAG_EMBEDDING_PASSAGE_PREFIX' in source:
        cfg.rag_embedding_passage_prefix = get('RAG_EMBEDDING_PASSAGE_PREFIX')
    cfg.rag_embedding_pooling = (get('RAG_EMBEDDING_POOLING') or cfg.rag_embedding_pooling).lower()
    cfg.rag_embedding_normalize = get('RAG_EMBEDDING_NORMALIZE', '1').lower() not in (
        '0', 'false', 'no', 'off', 'нет')
    cfg.rag_chunker_version = get('RAG_CHUNKER_VERSION') or cfg.rag_chunker_version

    # OpenCode Go требует заголовок x-opencode-session на каждом запросе: без
    # него шлюз отвечает 400 MissingSessionID. Один id на процесс.
    cfg.opencode_session_id = str(uuid.uuid4())

    cfg.default_model = {
        'google': get('GEMINI_MODEL'),
        'openrouter': get('OPENROUTER_MODEL'),
        'nvidia': get('NVIDIA_MODEL'),
        'opencode': get('OPENCODE_MODEL'),
        'tokenharbor': get('TOKENHARBOR_MODEL'),
    }
    if not cfg.default_model['google']:
        cfg.default_model['google'] = get('MODEL')

    cfg.reasoning_effort = {
        'google': get('GEMINI_REASONING_EFFORT').lower(),
        'openrouter': get('OPENROUTER_REASONING_EFFORT').lower(),
        'nvidia': get('NVIDIA_REASONING_EFFORT').lower(),
        'opencode': get('OPENCODE_REASONING_EFFORT').lower(),
        'tokenharbor': get('TOKENHARBOR_REASONING_EFFORT').lower(),
    }
    cfg.chunk_max_chars = {
        'google': get('GEMINI_CHUNK_MAX_CHARS'),
        'openrouter': get('OPENROUTER_CHUNK_MAX_CHARS'),
        'nvidia': get('NVIDIA_CHUNK_MAX_CHARS'),
        'opencode': get('OPENCODE_CHUNK_MAX_CHARS'),
        'tokenharbor': get('TOKENHARBOR_CHUNK_MAX_CHARS'),
    }
    cfg.temperature_str = {
        'google': get('GEMINI_TEMPERATURE', '0'),
        'openrouter': get('OPENROUTER_TEMPERATURE', '0'),
        'nvidia': get('NVIDIA_TEMPERATURE', '0'),
        'opencode': get('OPENCODE_TEMPERATURE', '0'),
        'tokenharbor': get('TOKENHARBOR_TEMPERATURE', '0'),
    }
    _temperature_env = {
        'google': 'GEMINI_TEMPERATURE',
        'openrouter': 'OPENROUTER_TEMPERATURE',
        'nvidia': 'NVIDIA_TEMPERATURE',
        'opencode': 'OPENCODE_TEMPERATURE',
        'tokenharbor': 'TOKENHARBOR_TEMPERATURE',
    }
    cfg.temperature = {}
    for _prov, _raw in cfg.temperature_str.items():
        try:
            cfg.temperature[_prov] = float(_raw)
        except ValueError:
            print(f"⚠️ Неверное значение {_temperature_env[_prov]}={_raw}, использую 0")
            cfg.temperature[_prov] = 0.0

    # Состояние процесса, которое раньше создавалось при импорте модулей ядра.
    # Один объект на процесс: замок правок конфигурации, кэш досчёта, хуки,
    # здоровье ключей (см. пояснения у констант ниже).
    cfg.config_lock = asyncio.Lock()
    cfg.llm_request_deadline_sec = DEFAULT_LLM_REQUEST_DEADLINE_SEC
    cfg.chunk_delay_seconds = 0.0
    cfg.chunk_parallel = 1
    cfg.resume_cache = {}
    cfg.progress_hook = None
    cfg.key_event_hook = None
    cfg.dry_keys = {}
    cfg.key_state = {}
    cfg.key_probing = {}
    return cfg


# Пути к конфигурационным файлам
EXCLUDED_USERS_FILE = 'EXCLUDED_USERS.txt'
PRIORITY_USERS_FILE = 'PRIORITY_USERS.txt'
PROMPT_FILE = 'PROMPT.txt'
MODEL_CONFIG_FILE = 'MODEL_CONFIG.txt'
SCHEDULE_FILE = 'SCHEDULE.txt'

# Московское время (UTC+3) — для отображения и планировщика
MSK = timezone(timedelta(hours=3))

# Базовая конфигурация разбиения на чанки (по символам)
# Используется как fallback для моделей без специальных настроек.
DEFAULT_CHUNK_MAX_CHARS = 60000
# Перехлёст задаётся в абсолютных символах, а не долей от лимита: объём
# контекста, нужный чтобы не разорвать связный разговор на границе, не
# зависит от размера чанка. ~3000 символов ≈ десятки коротких сообщений.
DEFAULT_CHUNK_OVERLAP_CHARS = 3000
# Потолок: перехлёст не должен занимать больше четверти чанка, иначе
# на маленьких лимитах он съедает полезный объём.
DEFAULT_CHUNK_OVERLAP_MAX_RATIO = 0.25
# Порог ровности двух последних чанков: если меньший делит их общий размер
# хуже чем 60/40, хвост пересобирается примерно пополам. Грубее некуда:
# точный порог вроде 55/45 чаще упирался бы в охранное условие (половины
# с перехлёстом не влезают в лимит) и оставлял исходное деление.
REBALANCE_MIN_SHARE = 0.40
CHUNK_MAX_CHARS = DEFAULT_CHUNK_MAX_CHARS


def chunk_overlap_for(max_chars):
    """Абсолютный перехлёст с относительным потолком от размера чанка."""
    return min(DEFAULT_CHUNK_OVERLAP_CHARS, int(max_chars * DEFAULT_CHUNK_OVERLAP_MAX_RATIO))


CHUNK_OVERLAP_CHARS = chunk_overlap_for(DEFAULT_CHUNK_MAX_CHARS)
# Стоимость одной части для оценки времени ожидания (`estimate_total_ai_processing_seconds`).
# Подобрано по журналу сервиса 14.11.2026: 28 последовательных прогонов,
# thinking=medium, DeepSeek V4.1 Flash на бесплатном шлюзе, от 10 до 1077
# сообщений. Смысл пары: часть стоит не меньше `*_FLOOR` секунд и прибавляет
# секунду на каждые `*_DIVISOR` знаков запроса.
CHUNK_GEN_FLOOR_SEC = 30       # thinking: минимум секунд на часть
CHUNK_GEN_DIVISOR = 500        # thinking: знаков запроса на секунду
CHUNK_GEN_FLOOR_SEC_PLAIN = 11   # без thinking: прежнее соотношение 45/120,
CHUNK_GEN_DIVISOR_PLAIN = 1250   # собственных замеров на этот режим нет
# Пауза между запросами к модели, когда части идут по одной
# (`LLM_CHUNK_DELAY_SEC` в MODEL_CONFIG.txt, по умолчанию 0). Ноль — считаем
# части подряд: платному шлюзу пауза не нужна. Бесплатные уровни считают
# запросы в минуту, и залп частей подряд выжигает лимит — им пауза нужна
# (например 10 секунд). При `CHUNK_PARALLEL > 1` пауза не применяется вовсе:
# её роль играет сам потолок одновременных запросов.
# Сколько частей одного длинного чата считать одновременно. 1 — по одной:
# бесплатные уровни считают запросы в минуту, и залп из трёх запросов выжигает
# запас быстрее, чем обещают. Платный шлюз с подпиской и параллельными
# запросами (OpenCode GO) держит больше — значение задаётся строкой
# LLM_CHUNK_PARALLEL в MODEL_CONFIG.txt.
CHUNK_REDRIVE_PAUSE_SEC = 15   # Пауза перед добоем битых чанков (вариант C): всплеск
# перегрузки обычно секундный; одна попытка, только genuine-ошибки, без стоп-флагов.

# Кэш досчёта частичных сводок: удачные чанки прошлой попытки переиспользуются,
# повторная попытка досчитывает только битые (не платим заново за готовое,
# меньше шансов снова упереться в шторм 503). Ключ — resume_key вызывателя
# ('inbox:<msg_id>' / 'due:<task_key>:<date_key>'), внутри — по отпечатку чанка
# (кортеж message_id). Повтор обрабатывает ТЕ ЖЕ собранные сообщения (тот же
# JSON, без повторной загрузки из Telegram): messages_data лежат в той же
# записи. Только память процесса: промах (рестарт, смена лидера) — обычное
# выполнение с нуля, правильность от кэша не зависит. Живёт запись только пока
# идёт борьба: успех/финал/тотальный провал удаляют её явно (см. run_analysis
# и провалом вызывателя), TTL и потолок — лишь страховка от бесхозных остатков
# (например, слот в долгой тишине скипа). Числа ниже — предложение, владелец
# правит осознанно.
RESUME_CACHE_TTL_SEC = 3 * 3600  # страховка для долгих штормов в тишине скипов
RESUME_CACHE_MAX_ENTRIES = 10    # потолок записей (сообщения + тексты чанков)

# Хук маркера прогресса: дежурный вызыватель ставит сюда колбэк, create_summary
# дёргает его между чанками. Без колбэка остаётся None — поведение не меняется.

# Хук состояния ключа API: сервис ставит сюда async-колбэк и получает краткое
# событие «ключ N/M отказал/восстановился, причина, ответ API». Отказ даёт
# одно сообщение админам, восстановление только сохраняет очищенное состояние.
# Ядро само пишет подробности в журнал; без хука (tools/test_bot.py) меняется
# только лог. Колбэк не обязателен и не бросает.

# Сухие ключи API: провайдер сам называет момент, когда запас вернётся
# (Token Harbor — «next rolling 7-day period starts on …»), поэтому ключ
# пропускается ровно до этого момента, а не «до перезапуска» и не на глазок.
# Ключ карты — необратимый отпечаток ключа (sha256, 12 символов): значение
# ключа нигде не хранится и не уезжает в резервную копию.
# provider -> {отпечаток: epoch UTC}. Kept as the flat "unavailable until"
# map (and as the old backup format); key_state (`core.llm`) carries the reason
# and the backoff step of a key whose provider named no reset moment.

# Повторы анализа в режимах без внешнего цикла (VPS-команда, VPS-планировщик,
# ручной --due): столько же попыток и та же пауза, что у inbox-дежурства.
# Числа — предложение, владелец правит осознанно.
RETRY_MAX_ATTEMPTS = 5
RETRY_PAUSE_SEC = 30

# Текст общего промпта анализа (читается из PROMPT.txt при импорте).
from core.files import load_prompt_from_file  # noqa: E402

ANALYSIS_PROMPT = load_prompt_from_file(PROMPT_FILE)
