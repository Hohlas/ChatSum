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
# Resolved lazily so loading the env file after import still works.
_DEFAULT_ENV_FILE = '/etc/chatsum/chatsum.env'


def env_file_path() -> str:
    return os.environ.get('CHATSUM_ENV_FILE') or _DEFAULT_ENV_FILE


def __getattr__(name):
    if name == 'ENV_FILE':
        return env_file_path()
    raise AttributeError(name)


def _env_api_keys(source, base_name):
    """Environment key list for one provider (BASE, BASE<N>, BASE+S)."""
    keys = []
    primary = (source.get(base_name) or '').strip()
    if primary:
        keys.append(primary)
    pattern = re.compile(re.escape(base_name) + r'(\d+)$')
    indexed = []
    for env_key, env_value in source.items():
        match = pattern.fullmatch(str(env_key))
        if match:
            value = (env_value or '').strip()
            if value:
                indexed.append((int(match.group(1)), value))
    indexed.sort(key=lambda item: item[0])
    keys.extend(value for _, value in indexed)
    bundle = source.get(base_name + 'S') or ''
    keys.extend(part for part in re.split(r'[\s,;]+', bundle) if part.strip())
    return keys


def validate_config(env=None, model_config_file=None, *, core=None):
    """
    Проверяет, что конфигурация заполнена реальными значениями, а не заглушками.

    Stage-2: TELEGRAM_PHONE не проверяется — телефоны больше не runtime-
    настройка, а вход одноразового генератора строковых сессий
    (tools/gen_reserve_session.py). Reads the core registry
    `CORE_ENV_KEYS`/`CORE_MODEL_ENV_KEYS`/`CORE_LLM_KEY_BASES`.
    `core` may carry an already-loaded `current_model`, so bootstrap does not
    open MODEL_CONFIG.txt a second time.
    """
    source = os.environ if env is None else env

    def get(name):
        return (source.get(name) or '').strip()

    api_id = get('TELEGRAM_API_ID')
    api_hash = get('TELEGRAM_API_HASH')
    llm_model = ''
    if core is not None:
        llm_model = str(getattr(core, 'current_model', '') or '').strip()
    if not llm_model:
        for name in CORE_MODEL_ENV_KEYS:
            value = get(name)
            if value:
                llm_model = value
                break
    if not llm_model:
        # Model lives in MODEL_CONFIG.txt (env is fallback only). Accept a
        # file value here too, so *_MODEL moving out of the secrets file does
        # not fail validation.
        try:
            path = model_config_file or MODEL_CONFIG_FILE
            if not os.path.isabs(path):
                path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
            with open(path, 'r', encoding='utf-8') as fh:
                for raw in fh.read().splitlines():
                    s = raw.strip()
                    if not s or s.startswith('#') or '=' not in s:
                        continue
                    k, v = s.split('=', 1)
                    if k.strip().upper() in CORE_MODEL_ENV_KEYS:
                        v = v.split('#', 1)[0].strip()
                        if v:
                            llm_model = v
                            break
        except OSError:
            pass

    placeholders = [
        'ваш_api_id', 'ваш_api_hash', 'ваш_google_ключ', 'ваша_gemini_модель',
        'your_api_id', 'your_api_hash', 'your_google_key', 'your_gemini_model',
        'ваш_telegram_api_id', 'ваш_telegram_api_hash'
    ]
    errors = []
    if not api_id or api_id in placeholders:
        errors.append("TELEGRAM_API_ID не заполнен или содержит заглушку")
    else:
        try:
            int(api_id)
        except ValueError:
            errors.append(f"TELEGRAM_API_ID должен быть числом, получено: {api_id}")
    if not api_hash or api_hash in placeholders:
        errors.append("TELEGRAM_API_HASH не заполнен или содержит заглушку")
    valid_keys = [k for base in CORE_LLM_KEY_BASES
                  for k in _env_api_keys(source, base)
                  if k and k not in placeholders]
    if not valid_keys:
        errors.append("Не найден ни один валидный ключ: GOOGLE_API_KEY(N/KEYS) / OPENROUTER_API_KEY / NVIDIA_API_KEY / OPENCODE_GO_API_KEY / TOKENHARBOR_API_KEY")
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
    env_file = env_file_path()
    print(f"\n❌ Ошибки конфигурации в файле секретов ({env_file}):")

    for error in config_errors:
        print(f"   • {error}")

    print("\n📝 Инструкция:")
    print(f"   1. Откройте файл секретов {env_file}")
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


def new_core(model_config_file=None):
    """Свежий объект конфигурации ядра, готовый к работе (точка сборки).

    Читает списки фильтров, состояние LLM (ключи, позиции ротации, HTTP-клиент)
    и MODEL_CONFIG.txt, собирает клиентов провайдеров. Один экземпляр на
    процесс: состояние ротации ключей и активной модели должно быть общим.
    `model_config_file` defaults to MODEL_CONFIG_FILE (compatibility seam).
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
     core.use_html_export) = load_model_config(
         core, model_config_file or MODEL_CONFIG_FILE)
    rebuild_clients(core)
    return core


# Run layer (Task 10 split): chunk analysis, summary creation and the full
# analysis run live in core.run_summary; main stays the public facade and
# re-exports them (including the seams tools/tests patch on main.*).
from core.run_summary import (  # noqa: F401
    RUN_DEADLINE_FACTOR, RUN_DEADLINE_MIN_SEC, _analyze_chunk,
    create_summary, get_or_create_topic, run_analysis, run_analysis_retried,
)
