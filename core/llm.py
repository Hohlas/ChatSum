"""LLM clients, API-key health and provider requests (from `main.py`, step 5).

The provider clients and their HTTP client, the key lists and rotation, the
per-key health state (dry keys, quarantine, probes) and the request paths that
retry, rotate and report a refused key. Depends on `core.generation` for the
model/provider names; nothing here is imported by `core.generation` at module
level. Re-exported by `main`, so callers are unchanged.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import inspect
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx
from openai import AsyncOpenAI, AuthenticationError, APIStatusError

from core.config import (ALLOWED_LLM_PROVIDERS,
                         DEFAULT_LLM_REQUEST_DEADLINE_SEC, PROVIDER_BASE_URL)
from core.errors import *  # noqa: F401,F403
from core.errors import (_affordable_output_tokens, _is_connection_error,
                         _is_timeout_text, _log_response_headers)
from core.generation import (get_model_generation_config,
                             provider_display_name, resolve_role_model)


def load_api_keys(base_name):
    """Список ключей провайдера из окружения (файл секретов / env).

    Общий загрузчик для OpenAI-совместимых шлюзов (openrouter, nvidia,
    opencode, tokenharbor) — аналог списка Google. Поддерживает
    BASE, BASE1, BASE2, ... (любое количество) и сводный BASE+S (ключи
    через запятую, точку с запятой, пробелы или переносы строк — без
    потолка). Порядок: primary → indexed (численно) → bundle, дубликаты
    режутся с сохранением порядка.

    Нужен для ротации по 429: у бесплатных ключей Token Harbor свой
    недельный запас, и переход на следующий ключ продлевает работу.
    Чистая логика, исключений не бросает.
    """
    keys = []

    primary_key = os.getenv(base_name, '').strip()
    if primary_key:
        keys.append(primary_key)

    indexed_keys = []
    pattern = re.compile(re.escape(base_name) + r'(\d+)$')
    for env_key, env_value in os.environ.items():
        m = pattern.fullmatch(env_key)
        if m:
            value = env_value.strip()
            if value:
                indexed_keys.append((int(m.group(1)), value))

    indexed_keys.sort(key=lambda item: item[0])
    keys.extend([value for _, value in indexed_keys])

    bundle = os.getenv(base_name + 'S', '')
    if bundle:
        keys.extend([k for k in re.split(r'[\s,;]+', bundle) if k.strip()])

    # Убираем дубликаты с сохранением порядка
    unique_keys = []
    seen = set()
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique_keys.append(key)

    return unique_keys


# Базовые имена env-переменных OpenAI-совместимых провайдеров.
# Google грузится тем же загрузчиком с базой GOOGLE_API_KEY (см. ниже).
LLM_KEY_ENV_BASE = {
    'openrouter': 'OPENROUTER_API_KEY',
    'nvidia': 'NVIDIA_API_KEY',
    'opencode': 'OPENCODE_GO_API_KEY',
    'tokenharbor': 'TOKENHARBOR_API_KEY',
}


def load_google_api_keys():
    """Список Google API ключей (GOOGLE_API_KEY, GOOGLE_API_KEY1..N,
    сводный GOOGLE_API_KEYS) — через общий load_api_keys."""
    return load_api_keys('GOOGLE_API_KEY')


def mask_api_key(api_key):
    if not api_key:
        return 'пустой'
    if len(api_key) <= 12:
        return api_key
    return f"{api_key[:8]}...{api_key[-6:]}"


def _check_llm_key_chars(core):
    """Проверяет ASCII у ключей активного провайдера (иначе exit).

    Google и OpenAI-совместимые шлюзы: проверяем ВСЕ ключи круга — у шлюзов
    ключей может быть несколько (ротация по 429), и битый второй ключ должен
    ловиться на старте, а не 401 посреди анализа. Одиночная переменная —
    фолбэк, если список пуст (старые конфиги/тесты).
    Имя историческое-обёртка _check_google_key_chars оставлена ниже.
    """
    if core.llm_provider in LLM_KEY_ENV_BASE:
        label = provider_display_name(core)
        single_keys = {
            'openrouter': core.openrouter_api_key,
            'nvidia': core.nvidia_api_key,
            'opencode': core.opencode_api_key,
            'tokenharbor': core.tokenharbor_api_key,
        }
        keys = core.llm_api_keys.get(core.llm_provider) or []
        if not keys:
            keys = [single_keys.get(core.llm_provider, '')]
        print(f"🔑 Проверка ключей {label}: {len(keys)}")
        for idx, key in enumerate(keys, 1):
            print(f"   • Ключ {idx}: {mask_api_key(key)} (длина {len(key)} символов)")
            try:
                (key or '').encode('ascii')
            except UnicodeEncodeError:
                print("     ❌ ОШИБКА: API-ключ содержит недопустимые символы!")
                print("     Проверьте файл секретов на наличие невидимых символов")
                raise SystemExit(1)
        print("     ✅ API-ключи корректные (ASCII)")
        return
    _check_google_key_chars(core)


def _check_google_key_chars(core):
    """Проверяет, что все Google API ключи содержат только ASCII (иначе exit)."""
    print(f"🔑 Проверка ключей Google AI Studio:")
    for idx, api_key in enumerate(core.google_api_keys, 1):
        print(f"   • Ключ {idx}: {mask_api_key(api_key)} (длина {len(api_key)} символов)")
        try:
            api_key.encode('ascii')
            print("     ✅ API-ключ корректный (ASCII)")
        except UnicodeEncodeError:
            print("     ❌ ОШИБКА: API-ключ содержит недопустимые символы!")
            print("     Проверьте файл секретов на наличие невидимых символов")
            raise SystemExit(1)

    print(f"   🔁 Всего ключей: {len(core.google_api_keys)}")
    print(f"   🔑 Стартовый активный ключ: {mask_api_key(core.google_api_keys[0] if core.google_api_keys else core.google_api_key)}")


QUOTA_BACKOFF_BASE_SEC = 10 * 60
QUOTA_BACKOFF_MAX_SEC = 24 * 3600

# provider -> {fingerprint: {'until': epoch, 'basis': 'provider'|'backoff',
#                            'level': int, 'since': epoch, 'last_at': epoch}}
# Инициализируется вместе с остальным состоянием объекта в `core.config`.

# A provider with every key quarantined gets ONE probe at a time. Without this
# gate five concurrent summaries would probe the same exhausted allowance five
# times and produce five alerts. The value is a lease: a probe that dies on a
# non-key error must not block the provider forever.
KEY_PROBE_LEASE_SEC = 15 * 60
KEY_PROBE_TICK_SEC = 60


def _key_state(core, provider, key):
    """The stored state of one key, or None when it is healthy."""
    fingerprint = _key_fingerprint(key)
    state = (core.key_state.get(provider) or {}).get(fingerprint)
    if not state:
        return None
    # A provider-named mark lives in both maps; clearing DRY_KEYS is the old
    # way to reset a test/tool, so do not resurrect a stale known mark.
    if state.get('basis') == 'provider' and not (
            (core.dry_keys.get(provider) or {}).get(fingerprint)):
        return None
    return state


def _probe_in_flight(core, provider, now=None):
    """True while another request is already probing this provider's keys."""
    now = time.time() if now is None else float(now)
    until = core.key_probing.get(provider)
    if not until:
        return False
    if until > now:
        return True
    core.key_probing.pop(provider, None)
    return False

# The key and client bound to the current task (one summary). Concurrent
# summaries must not share the process-wide key cursor: task A selects key 1,
# task B selects key 2, and A must still call the model with key 1.
# (scope, provider, raw key, index, client) or None. `scope` is 'summary' for
# a key chosen by `select_api_key_for_new_summary` and 'direct' for a short
# caller that only needs one live key for one request.
_REQUEST_KEY = contextvars.ContextVar('chatsum_llm_request_key', default=None)

# Краткая диагностика в канал: create_summary и execute_* шлют сюда
# однострочники о ходе (чанк начат/готов/ошибка, 503-сон, добой),
# run_analysis подставляет отправку в топик RESULTS_DESTINATION.
# notify=None — тишина, поведение не меняется. Best-effort: неуспех
# отправки анализ не роняет никогда.
async def _safe_notify(notify, text, kind=None, missing=None):
    """Одна строка прогресса в канал вызывателя; никогда не бросает.

    `kind` помечает сообщение для вызывателей, которые разные классы рисуют
    по-разному (бот-сервис вешает под пометку о квоте кнопку пополнения).
    `missing` — сколько сообщений не хватает до запроса: сервис кладёт это
    число на кнопку пополнения. Notify, принимающий только текст, вызывается
    без этих параметров — старые вызыватели (tools/test_bot.py) не ломаются.
    """
    if notify is None or not text:
        return
    try:
        if kind and _accepts_kind(notify):
            if missing is not None and _accepts_param(notify, "missing"):
                await notify(text, kind=kind, missing=missing)
            else:
                await notify(text, kind=kind)
        else:
            await notify(text)
    except Exception as e:
        print(f"⚠️ notify не ушёл: {e}")


def _accepts_kind(notify) -> bool:
    """Принимает ли notify необязательный `kind` (совместимость шва)."""
    return _accepts_param(notify, "kind")


def _accepts_param(notify, name: str) -> bool:
    """Принимает ли notify необязательный именованный параметр (шов)."""
    try:
        params = inspect.signature(notify).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind is p.VAR_KEYWORD for p in params.values())


async def _report_key_recovery(core, provider, key, index, count, model=''):
    """A previously unavailable key answered: persist the cleared state."""
    if core.key_event_hook is None:
        return
    try:
        await core.key_event_hook({'provider': provider, 'key': mask_api_key(key),
                              'fingerprint': _key_fingerprint(key),
                              'index': index, 'count': count,
                              'reason': 'recovered', 'model': str(model or ''),
                              'error': '', 'dry': dry_key_stats(core, provider),
                              'notify': False})
    except Exception as e:
        print(f"⚠️  хук восстановления ключа не сработал: {e}")


async def _report_key_event(core, provider, key, index, count, reason, error='',
                            model='', retry_after=None, error_obj=None):
    """Отказ одного ключа API: подробности в журнал, краткое — в хук сервиса.

    Решение 26.11.2026 (владелец): у бесплатных уровней запас считается на
    ключ (Token Harbor прямо говорит «shared allowance … for this minute»),
    поэтому каждое новое саммари берёт следующий ключ по кругу. Отказ одного
    ключа при этом не ошибка прогона — запрос уходит на следующий. Чтобы
    разбор «почему отказал» не требовал живой отладки, полный ответ API и
    позиция ключа пишутся в журнал, а сервис (если поставил `KEY_EVENT_HOOK`)
    шлёт админу одну короткую строку. Хук необязателен: без него меняется
    только лог. Никогда не бросает — отказ ключа не должен ронять запрос.

    A key with no named reset is quarantined with a doubling pause. A failed
    probe of that key updates the pause and is saved, but does not send the
    same alert again: only the first refusal of an outage is news.
    `reason`: 'quota' | 'auth' | 'transient'.
    """
    text = ' '.join(str(error or '').split())
    masked = mask_api_key(key)
    fingerprint = _key_fingerprint(key)
    redacted = '[redacted]'
    # The provider's wording may echo the key ("Incorrect API key ..."):
    # never store it, neither in the error text nor in the raw body. Short
    # test keys are left alone so replacing one letter cannot mangle the text.
    secret_key = str(key or '') if len(str(key or '')) > 12 else ''
    if secret_key:
        text = text.replace(secret_key, redacted)
    # Headers and status travel with the event so the service can write the
    # provider's raw answer into the journal (28.11.2026: the journal kept
    # only 300 chars of the alert, so the body looked empty).
    status = getattr(error_obj, 'status_code', None) if error_obj else None
    headers = _response_headers_text(error_obj) if error_obj else ''
    raw_body = ''
    if error_obj is not None:
        try:
            response = getattr(error_obj, 'response', None)
            raw_body = getattr(response, 'text', '') or ''
        except Exception:
            raw_body = ''
        if not raw_body:
            raw_body = str(error_obj)
        # The body may echo the key ("Incorrect API key ..."): never store it.
        if secret_key:
            raw_body = raw_body.replace(secret_key, redacted)
        raw_body = raw_body[:4000]
    # A named rolling period beats the short Retry-After: the header speaks
    # for the rate window, the body for the weekly allowance (see
    # `_named_weekly_reset`). Everywhere else the header stays first-hand.
    named_period = _named_weekly_reset(text) if reason == 'quota' else None
    until = ((named_period or retry_after or _reset_time_from_error(text))
             if reason == 'quota' else None)
    previous_state = _key_state(core, provider, key)
    previous_until = _key_unavailable_until(core, provider, key)
    repeated = False
    if reason == 'quota':
        if until:
            repeated = bool(
                previous_state and previous_state.get('basis') == 'provider'
                and float(until) <= float(previous_until) + 1)
            _mark_key_dry(core, provider, key, until)
            print(f"   🔑 Ключ {masked} сух до {_format_utc(until)}")
        elif provider in core.llm_api_keys:
            repeated = bool(
                previous_state and previous_state.get('basis') == 'backoff')
            _mark_key_backoff(core, provider, key)
            state = _key_state(core, provider, key) or {}
            print(f"   🔑 Ключ {masked} в карантине до "
                  f"{_format_utc(state.get('until'))} "
                  f"(шаг {int(state.get('level') or 0) + 1})")
    new_state = _key_state(core, provider, key)
    if reason == 'quota':
        core.key_probing.pop(provider, None)

    def signature(state):
        if not state:
            return None
        return (state.get('basis'), int(float(state.get('until') or 0)),
                int(state.get('level') or 0))

    changed = signature(previous_state) != signature(new_state)
    stats = dry_key_stats(core, provider)
    print(f"   🔑 Отказ ключа {provider} {masked} ({index}/{count}), "
          f"причина: {reason}: {_short_err(text, 500)}"
          + (f"; сухих {stats['count']}/{stats['total']}"
             f", ближайший вернётся {stats['next']}" if stats['count'] else ''))
    if repeated:
        print(f"   🔕 Повторное уведомление по ключу {masked} подавлено: "
              f"ключ уже недоступен до {_format_utc(previous_until)}")
    if core.key_event_hook is None or (repeated and not changed):
        return
    try:
        await core.key_event_hook({'provider': provider, 'key': masked,
                              'fingerprint': fingerprint,
                              'index': index, 'count': count,
                              'reason': reason, 'model': str(model or ''),
                              'error': text[:2000], 'dry': stats,
                              'notify': not repeated,
                              'basis': (new_state or {}).get('basis'),
                              'backoff_until': (new_state or {}).get('until'),
                              'status': status, 'headers': headers,
                              'response': raw_body})
    except Exception as e:
        print(f"⚠️  хук отказа ключа не сработал: {e}")


def _format_pause_sec(sec):
    sec = int(sec)
    if sec >= 60 and sec % 60 == 0:
        return f"{sec // 60} мин"
    return f"{sec}с"


def _short_err(text, limit=140):
    s = str(text or "").split("\n")[0].strip()
    return s[:limit] + ("…" if len(s) > limit else "")


class LLMRequestTimeout(Exception):
    """Запрос к модели не уложился в LLM_REQUEST_DEADLINE_SEC.

    Отдельный тип нужен, чтобы повторы этого сбоя НЕ делались: причина —
    сервер, который молчит или «капает» байтами, и третья попытка его не
    оживит. Поэтому сбой не попадает ни в одну retry-ветку `execute_*`
    (ни по тексту, ни по типу).
    """


async def _llm_request_with_deadline(core, client, params):
    """Запрос к модели с абсолютным пределом времени (см. LLM_REQUEST_DEADLINE_SEC).

    `asyncio.wait_for` отменяет запрос вместе с соединением: сторожить чтение
    по байтам бесполезно (httpx.read сбрасывается на каждом принятом байте —
    «капающий» шлюз держит запрос вечно). Любой сбой запроса, кроме срока,
    уходит наверх как был: разбор и повторы остаются за вызывателем.
    """
    try:
        return await asyncio.wait_for(client.chat.completions.create(**params),
                                      timeout=core.llm_request_deadline_sec)
    except (asyncio.TimeoutError, TimeoutError):
        raise LLMRequestTimeout(
            f"нет ответа от модели за {core.llm_request_deadline_sec} с") from None


async def execute_gemini_request(core, request_params, notify=None, provider=None):
    """
    Выполняет запрос к LLM активного провайдера (имя историческое: тесты
    и вызыватели используют execute_gemini_request).
    google: retry при временных сбоях + ротация ключей при квоте/доступе.
    openrouter/nvidia/opencode/tokenharbor: the request starts on the key
    bound to this summary, or on the next live key; 429 rotates to the next
    live key and never retries a key already marked dry.
    provider: шов stage-2 §2.3 — роль может идти своим провайдером
    параллельно с активным. None — активный LLM_PROVIDER.
    notify: async fn(text) — краткая диагностика в канал (503-сон,
    проигрыш круга). None — тишина.
    """
    active_provider = provider or core.llm_provider
    if active_provider in ('openrouter', 'nvidia', 'opencode', 'tokenharbor'):
        scope = _request_key_scope(active_provider)
        direct = scope != 'summary'
        try:
            return await _execute_single_key_request(core,
                request_params, provider=active_provider, notify=notify,
                key_scope='summary' if not direct else 'direct')
        finally:
            # A short caller's key lives for one request only: the next probe
            # asks again and gets the next live key, not the first one forever.
            if direct:
                _clear_request_key(active_provider)
    last_error = None
    attempts = max(1, len(core.google_api_keys))
    max_retries_per_key = 3
    server_rotations = 0

    for attempt_idx in range(attempts):
        for retry in range(max_retries_per_key):
            try:
                t0 = time.monotonic()
                return await _llm_request_with_deadline(core,
                    get_provider_llm_client(core, 'google'), request_params)
            except Exception as e:
                last_error = e
                error_str = str(e)
                elapsed = time.monotonic() - t0
                print(f"   ⏱️ Попытка: ключ {core.current_google_key_index + 1}/{max(1, len(core.google_api_keys))}, "
                      f"повтор {retry + 1}/{max_retries_per_key}, {type(e).__name__}, {elapsed:.0f}с: {error_str}")

                # Квота/доступ (429): плоская ротация — один удар в ключ,
                # сразу следующий, без повторов и сна. Сухой ключ от повторов
                # не мокреет; 503/таймауты/обрывы идут ниже старым путём с повторами.
                if is_quota_rate_limit(e):
                    if attempt_idx < attempts - 1:
                        await _report_key_event(core,
                            'google', get_current_google_api_key(core),
                            core.current_google_key_index + 1, len(core.google_api_keys),
                            'quota', extract_api_error_message(e),
                            request_params.get('model'),
                            retry_after=_retry_after_from_error(e),
                            error_obj=e)
                        rotate_google_api_key(core, "квота исчерпана, сразу следующий ключ")
                    break

                # 503/UNAVAILABLE: сервер перегружен — пауза
                # SERVER_OVERLOAD_PAUSE_SEC на ТОМ ЖЕ ключе и сразу выход
                # наружу. Без обхода ключей: шторм общий
                # на бэкенд, соседний ключ упрётся в ту же стену, а 503-запрос,
                # вероятно, уже засчитан в дневной лимит. Повтор сделает
                # внешний цикл (inbox «Попытка N/5» / due «провал N»).
                if is_server_overloaded(error_str):
                    _log_response_headers(e)
                    pause_txt = _format_pause_sec(SERVER_OVERLOAD_PAUSE_SEC)
                    print(f"   ⏳ Сервер перегружен, ждём {pause_txt}...")
                    await _safe_notify(
                        notify,
                        f"⏳ 503 от {provider_display_name(core, active_provider)} "
                        f"(ключ {core.current_google_key_index + 1}/"
                        f"{max(1, len(core.google_api_keys))}): жду {pause_txt} — "
                        f"дальше добой/повтор")
                    await asyncio.sleep(SERVER_OVERLOAD_PAUSE_SEC)
                    raise

                # Отказ фильтра содержимого (Gemini отвечает 400 с пометкой
                # safety): тот же запрос проходит со второй попытки, ответа
                # не было и токенов не списано — короткий повтор дешёв.
                if is_content_refusal(error_str) and retry < max_retries_per_key - 1:
                    delay = CONTENT_REFUSAL_PAUSE_SEC * (retry + 1)
                    print(f"   🚧 Фильтр провайдера отклонил запрос, повтор "
                          f"через {delay}с (попытка {retry + 2}/"
                          f"{max_retries_per_key}): {error_str[:200]}")
                    await _safe_notify(
                        notify,
                        f"🚧 Фильтр {provider_display_name(core, active_provider)} отклонил запрос: "
                        f"повтор через {delay}с "
                        f"(попытка {retry + 2}/{max_retries_per_key})")
                    await asyncio.sleep(delay)
                    continue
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
                        and server_rotations < MAX_SERVER_ROTATIONS):
                    server_rotations += 1
                    await _report_key_event(core,
                        'google', get_current_google_api_key(core),
                        core.current_google_key_index + 1, len(core.google_api_keys),
                        'transient', error_str, request_params.get('model'),
                        error_obj=e)
                    rotate_google_api_key(core, "сервер перегружен/таймаут/обрыв, пробуем следующий ключ")
                    break  # выходим из retry-цикла, пробуем следующий ключ

                # Ошибки аутентификации — ротация ключа
                if isinstance(e, AuthenticationError):
                    api_message = extract_api_error_message(e)
                    if attempt_idx < attempts - 1 and should_rotate_key_for_error(api_message):
                        await _report_key_event(core,
                            'google', get_current_google_api_key(core),
                            core.current_google_key_index + 1, len(core.google_api_keys),
                            'auth', api_message, request_params.get('model'),
                            error_obj=e)
                        rotate_google_api_key(core, "ключ недоступен или невалиден, пробуем следующий")
                        break  # выходим из retry-цикла, пробуем следующий ключ
                    raise

                # Ошибки статуса API (квоты, доступ) — ротация ключа
                if isinstance(e, APIStatusError):
                    api_message = extract_api_error_message(e)
                    if attempt_idx < attempts - 1 and should_rotate_key_for_error(api_message):
                        await _report_key_event(core,
                            'google', get_current_google_api_key(core),
                            core.current_google_key_index + 1, len(core.google_api_keys),
                            'auth', api_message, request_params.get('model'),
                            error_obj=e)
                        rotate_google_api_key(core, "квота/доступ исчерпаны, пробуем следующий ключ")
                        break  # выходим из retry-цикла, пробуем следующий ключ
                    raise

                raise

    if last_error:
        # Круг проигран (все ключи отказали): пауза — только здесь,
        # не при каждой ротации. Дальше ошибку несёт вызыватель
        # (чанк-цикл гасит остальные чанки, due уходит в skip на 10 мин).
        await _safe_notify(notify, "⛔ Все ключи ответили сбоем — дальше добой/повтор")
        await asyncio.sleep(FULL_CIRCLE_FAIL_PAUSE_SEC)
        raise last_error


async def _execute_single_key_request(core, request_params, notify=None, provider=None,
                                      key_scope='direct'):
    """Запрос для openrouter/nvidia/opencode/tokenharbor.

    The request starts on the key bound to this task or on the next live key.
    A key already marked dry is never called: it would be a guaranteed 429 and
    a duplicate admin alert. 503/UNAVAILABLE — пауза SERVER_OVERLOAD_PAUSE_SEC
    и выход наружу (повтор делает внешний цикл). 429-квота — сразу следующий
    живой ключ, без повторов и сна; если живых больше нет — наружу.
    500/502/504 и таймауты — короткие повторы на том же ключе. Провайдер с
    одним ключом ведёт себя как раньше.
    provider: шов stage-2 §2.3 — роль может идти своим провайдером. None —
    активный LLM_PROVIDER.
    notify: async fn(text) — краткая диагностика в канал (503-сон).
    None — тишина.
    """
    max_retries = 3
    provider = provider or core.llm_provider
    keys = core.llm_api_keys.get(provider) or []
    last_error = None
    binding = _ensure_request_key(core, provider, key_scope)
    if binding is None:
        if keys:
            raise RuntimeError(
                f"{provider}: все API-ключи сухи — запрос не отправлен")
        # No key configured: keep the old honest 401 path.
        key, key_index = get_current_llm_api_key(core, provider), 0
        client = get_provider_llm_client(core, provider)
    else:
        _provider, key, key_index, client, _probe = binding

    seen = set()
    while True:
        fingerprint = _key_fingerprint(key)
        if fingerprint in seen:
            break
        seen.add(fingerprint)
        # Медленные бесплатные модели отвечают минутами: короткий общий
        # таймаут приводил бы к повторам всего тяжёлого запроса заново.
        # The client belongs to THIS key and task, so a concurrent summary
        # rotating the process-wide client cannot steal the key mid-request.
        try:
            request_client = client.with_options(timeout=600.0)
        except Exception:
            request_client = client
        # Копия параметров: при 402 «can only afford N» потолок ответа
        # ужимается здесь, а dict вызывателя (он переиспользует его для
        # повтора с усиленным промптом) должен остаться нетронутым.
        # На каждый ключ — своя копия (после ротации ужим не наследуется).
        params = dict(request_params)
        cap_clamped = False
        rotated = False
        for retry in range(max_retries):
            try:
                t0 = time.monotonic()
                response = await _llm_request_with_deadline(core,
                    request_client, params)
                was_unavailable = _key_state(core, provider, key) is not None
                _mark_key_live(core, provider, key)
                if was_unavailable:
                    await _report_key_recovery(core,
                        provider, key, key_index + 1, max(1, len(keys)),
                        params.get('model'))
                return response
            except Exception as e:
                last_error = e
                error_str = str(e)
                elapsed = time.monotonic() - t0
                if is_quota_rate_limit(e):
                    # Квота: ключ сухой. Отмечаем его и идём на следующий
                    # живой; отказ последнего живого ключа тоже отмечается,
                    # иначе после перезапуска он снова получит запрос.
                    await _report_key_event(core,
                        provider, key, key_index + 1, max(1, len(keys)),
                        'quota', extract_api_error_message(e),
                        params.get('model'),
                        retry_after=_retry_after_from_error(e),
                        error_obj=e)
                    next_index = _next_live_key_index(core, provider, key_index)
                    if next_index is None:
                        raise
                    next_binding = _bind_provider_key(core, provider, next_index,
                                                      key_scope)
                    if next_binding is None:
                        raise
                    _provider, key, key_index, client = next_binding
                    rotated = True
                    break
                if is_server_overloaded(error_str):
                    _log_response_headers(e, provider_display_name(core))
                    pause_txt = _format_pause_sec(SERVER_OVERLOAD_PAUSE_SEC)
                    print(f"   ⏳ Сервер перегружен, ждём {pause_txt}...")
                    await _safe_notify(
                        notify,
                        f"⏳ 503 от {provider_display_name(core, provider)}: жду {pause_txt} — "
                        f"дальше добой/повтор")
                    await asyncio.sleep(SERVER_OVERLOAD_PAUSE_SEC)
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
                    new_cap = max(MIN_AFFORDABLE_OUTPUT_TOKENS,
                                  int(affordable * 0.9))
                    if new_cap < current_cap:
                        print(f"   💸 402: баланса хватает на {affordable:,} "
                              f"токенов ответа — ужимаю потолок "
                              f"{current_cap:,} → {new_cap:,} и повторяю")
                        await _safe_notify(
                            notify,
                            f"💸 {provider_display_name(core, provider)}: баланса хватает на "
                            f"{affordable:,} токенов ответа — ужимаю потолок "
                            f"до {new_cap:,}")
                        params['max_completion_tokens'] = new_cap
                        cap_clamped = True
                        continue
                # Отказ фильтра содержимого: не приговор тексту и не ошибка
                # формата — тот же запрос проходит со второй попытки
                # (23.11.2026). Ответа не было, токенов не списано, поэтому
                # короткий повтор почти бесплатен; дальше — как раньше наружу.
                if is_content_refusal(error_str) and retry < max_retries - 1:
                    delay = CONTENT_REFUSAL_PAUSE_SEC * (retry + 1)
                    print(f"   🚧 Фильтр провайдера отклонил запрос, повтор "
                          f"через {delay}с (попытка {retry + 2}/"
                          f"{max_retries}), {type(e).__name__}: {error_str[:200]}")
                    await _safe_notify(
                        notify,
                        f"🚧 Фильтр {provider_display_name(core, provider)} отклонил "
                        f"запрос: повтор через {delay}с "
                        f"(попытка {retry + 2}/{max_retries})")
                    await asyncio.sleep(delay)
                    continue
                is_retryable = any(
                    code in error_str for code in ('503', '429', 'UNAVAILABLE', 'RESOURCE_EXHAUSTED')
                ) or _is_timeout_text(error_str) or _is_connection_error(e)
                if is_retryable and retry < max_retries - 1:
                    delay = (retry + 1) * 10
                    # Причина сбоя — в журнале сразу (класс ошибки, время
                    # попытки, текст): иначе она видна только после того,
                    # как не выручат все три попытки (инцидент 18.11.2026:
                    # разбор по одному «Временный сбой» без подробностей).
                    print(f"   ⚠️  Временный сбой, повтор через {delay}с "
                          f"(попытка {retry + 2}/{max_retries}), "
                          f"{type(e).__name__}, {elapsed:.0f}с: {error_str}")
                    # Видимая строка: молчание в личке между «Начинаю анализ»
                    # и отчётом читается как пропавшее задание (инцидент
                    # 16.11.2026: повтор ушёл в лог, заказчик ждал два часа).
                    # Класс ошибки — коротко, текст туда не тянем: он
                    # многострочный и человеку не нужен.
                    await _safe_notify(
                        notify,
                        f"⚠️ Модель не ответила ({provider_display_name(core, provider)}, "
                        f"{type(e).__name__}): "
                        f"повтор через {delay}с "
                        f"(попытка {retry + 2}/{max_retries})")
                    await asyncio.sleep(delay)
                    continue
                raise
        if rotated:
            continue
        break
    if last_error:
        raise last_error
    raise RuntimeError(f"{provider}: запрос не выполнен — нет живого ключа")


def init_llm_state(core):
    """Создать состояние LLM в объекте конфигурации (вызывает точка входа).

    Списки ключей и позиции ротации читаются из окружения, HTTP-клиент —
    один на процесс и живёт до остановки сервиса.
    """
    core.google_api_keys = load_google_api_keys()
    core.current_google_key_index = 0
    core.google_analysis_counter = 0

    # Ключи OpenAI-совместимых провайдеров: список + позиция ротации.
    core.llm_api_keys = {provider: load_api_keys(base)
                         for provider, base in LLM_KEY_ENV_BASE.items()}
    core.current_llm_key_index = {provider: 0 for provider in LLM_KEY_ENV_BASE}
    # Монотонный счётчик ротации (персистится в state, как
    # google_analysis_counter): новый ран стартует с живого ключа, а не
    # возвращается к сухим.
    core.llm_key_cursor = {provider: 0 for provider in LLM_KEY_ENV_BASE}

    # Асинхронный HTTP-клиент с настройками таймаута и лимитов соединений.
    # 600с: модели с обдумыванием отвечают минутами (непоточный запрос ждёт
    # полный ответ); 180с рвало такие запросы на полуслове (сессия 27).
    # local_address="0.0.0.0" (сессия 29) — принудительный выход по IPv4: у
    # сервера есть и IPv6-адрес, httpx предпочитает его, а Gemini API отвечает
    # на этот IPv6 «400 FAILED_PRECONDITION: User location is not supported»;
    # те же запросы по IPv4 проходят. Лимиты передаются транспорту: при явном
    # transport аргумент limits у AsyncClient не применяется.
    if getattr(core, 'http_client', None) is None:
        core.http_client = httpx.AsyncClient(
            timeout=600.0,
            transport=httpx.AsyncHTTPTransport(
                local_address="0.0.0.0",
                limits=httpx.Limits(
                    max_keepalive_connections=5,
                    max_connections=10
                ),
            ),
        )
    return core


def create_google_client(core, api_key):
    return create_llm_client(core, 'google', api_key)


def create_llm_client(core, provider, api_key):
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
            'x-opencode-session': core.opencode_session_id,
            'user-agent': 'ChatSumBot/1.0 (+https://github.com/Ownerreader/ChatSum)',
        }
    return AsyncOpenAI(
        api_key=api_key or 'missing-key',
        base_url=PROVIDER_BASE_URL.get(provider, PROVIDER_BASE_URL['google']),
        http_client=core.http_client,
        max_retries=0,
        default_headers=default_headers,
    )


def create_openrouter_client(core, api_key=None):
    return create_llm_client(core, 'openrouter', api_key or get_current_llm_api_key(core, 'openrouter'))


def create_nvidia_client(core, api_key=None):
    return create_llm_client(core, 'nvidia', api_key or get_current_llm_api_key(core, 'nvidia'))


def create_opencode_client(core, api_key=None):
    return create_llm_client(core, 'opencode', api_key or get_current_llm_api_key(core, 'opencode'))


def create_tokenharbor_client(core, api_key=None):
    return create_llm_client(core, 'tokenharbor', api_key or get_current_llm_api_key(core, 'tokenharbor'))


def rebuild_clients(core):
    """Пересоздать клиентов под текущие ключи/провайдер (после reload config)."""
    core.clients = {
        'google': create_google_client(core, get_current_google_api_key(core)),
        'openrouter': create_openrouter_client(core),
        'nvidia': create_nvidia_client(core),
        'opencode': create_opencode_client(core),
        'tokenharbor': create_tokenharbor_client(core),
    }


def get_current_google_api_key(core):
    if not core.google_api_keys:
        return core.google_api_key
    return core.google_api_keys[core.current_google_key_index]


def get_current_llm_api_key(core, provider):
    """Активный ключ OpenAI-совместимого провайдера (по позиции ротации).

    Пустой список (ключ не задан) → '' — create_llm_client упадёт честной
    401, валидация конфига ловит раньше.
    """
    keys = core.llm_api_keys.get(provider) or []
    if not keys:
        return ''
    return keys[core.current_llm_key_index.get(provider, 0) % len(keys)]


def get_provider_llm_client(core, provider):
    """Клиент конкретного провайдера (шов stage-2: роли идут параллельно)."""
    client = core.clients.get(provider)
    if client is not None:
        return client
    return core.clients['google']


def get_active_llm_client(core):
    """Клиент активного провайдера. Google — с ротацией ключей, остальные — одиночные."""
    return get_provider_llm_client(core, core.llm_provider)


def get_active_llm_key_masked(core, provider=None):
    """Маска ключа провайдера для логов (значения не печатаем)."""
    active_provider = provider or core.llm_provider
    if active_provider in LLM_KEY_ENV_BASE:
        return mask_api_key(get_current_llm_api_key(core, active_provider))
    return mask_api_key(get_current_google_api_key(core))


def llm_key_status(core, provider=None):
    """Провайдер и его ключи БЕЗ единого сетевого запроса.

    Возвращает {'provider', 'count', 'masked'}. Нужен сервису на старте: сказать
    владельцу, что слот остался без рабочего ключа (процесс при этом стартует —
    проверка на импорте ловит лишь полное отсутствие ключей и не-ASCII).
    Значение ключа не раскрывается, только маска. Чистая, не бросает.
    """
    prov = (provider or core.llm_provider or 'google').strip().lower()
    if prov in LLM_KEY_ENV_BASE:
        keys = list(core.llm_api_keys.get(prov) or [])
        if not keys:
            single = (os.getenv(LLM_KEY_ENV_BASE[prov]) or '').strip()
            keys = [single] if single else []
    else:
        keys = list(core.google_api_keys) or ([core.google_api_key] if core.google_api_key else [])
    keys = [key for key in keys if key]
    return {'provider': prov, 'count': len(keys),
            'masked': mask_api_key(keys[0]) if keys else ''}


def _rebuild_provider_client(core, provider, api_key):
    """Пересобрать клиент одного OpenAI-совместимого провайдера под ключ."""
    if provider == 'openrouter':
        core.clients['openrouter'] = create_openrouter_client(core, api_key)
    elif provider == 'nvidia':
        core.clients['nvidia'] = create_nvidia_client(core, api_key)
    elif provider == 'opencode':
        core.clients['opencode'] = create_opencode_client(core, api_key)
    elif provider == 'tokenharbor':
        core.clients['tokenharbor'] = create_tokenharbor_client(core, api_key)


def set_llm_api_key_index(core, provider, index):
    """Переключить активный ключ провайдера и пересобрать его клиент."""
    keys = core.llm_api_keys.get(provider) or []
    if not keys:
        return
    core.current_llm_key_index[provider] = index % len(keys)
    _rebuild_provider_client(core, provider, keys[core.current_llm_key_index[provider]])


_MONTHS = {'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
           'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12}


_RESET_TIME_RE = re.compile(
    r'starts?\s+on\s+(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?\s+'
    r'(\d{4})\s+at\s+(\d{1,2}):(\d{2})\s*UTC', re.I)
_WEEKLY_PERIOD_RE = re.compile(
    r'(?:rolling\s+)?7[-\s]*day\s+period|rolling\s+7[-\s]*day', re.I)


def _reset_time_from_error(text, now=None):
    """Когда ключ заработает снова — по словам самого провайдера (epoch UTC).

    Разбираются формулировки, которые уже приходили живьём:
      Token Harbor: «Your next rolling 7-day period starts on 29 Nov 2026 at
                     06:52 UTC.»
      шлюзы OpenAI: «Please retry in about 30 seconds.»
      Google:       «Please retry in 17h1m40s.»
    Срока в ответе нет — None: время не выдумываем, ключ остаётся в круге.
    Не бросает.
    """
    try:
        raw = str(text or '')
        now = time.time() if now is None else float(now)
        m = _RESET_TIME_RE.search(raw)
        if m:
            day, mon, year, hour, minute = m.groups()
            month = _MONTHS.get(mon.lower())
            if month:
                moment = datetime(int(year), month, int(day), int(hour),
                                  int(minute), tzinfo=timezone.utc)
                return moment.timestamp()
        m = re.search(r'retry\s+in\s+(?:about\s+)?'
                      r'(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*([\d.]+)\s*s',
                      raw, re.I)
        if m:
            return (now + int(m.group(1) or 0) * 3600
                    + int(m.group(2) or 0) * 60 + float(m.group(3)))
    except Exception:
        return None
    return None


def _named_weekly_reset(text):
    """The moment a rolling weekly allowance returns, or None.

    Token Harbor's 429 carries a short `Retry-After` (the minute/rate window,
    about an hour) next to a body sentence naming when the weekly allowance
    comes back (days later). The header must not shorten that named period:
    the key would be retried hourly, refused again, and alert every hour
    (incident 28.11.2026: key 3 alerted six times in one day). Only a body
    that explicitly names a 7-day period outranks the header; any other
    wording keeps the header's precedence. Never raises.
    """
    raw = str(text or '')
    if not _WEEKLY_PERIOD_RE.search(raw) or not _RESET_TIME_RE.search(raw):
        return None
    return _reset_time_from_error(raw)


def _retry_after_from_error(error, now=None):
    """`Retry-After` of a 429 as an epoch, when the server sent one.

    HTTP allows seconds or an HTTP-date. This is a first-hand instruction from
    the provider, so it beats any wording parsed from the body — except a body
    that names a rolling weekly period (see `_named_weekly_reset`).
    """
    now = time.time() if now is None else float(now)
    try:
        headers = getattr(getattr(error, 'response', None), 'headers', None)
        raw = headers.get('retry-after') if headers else None
    except Exception:
        raw = None
    if not raw:
        return None
    text = str(raw).strip()
    try:
        return now + max(0.0, float(text))
    except (TypeError, ValueError):
        pass
    try:
        moment = parsedate_to_datetime(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    except Exception:
        return None


_HEADER_SECRETS = ('authorization', 'proxy-authorization', 'cookie',
                   'set-cookie')


def _response_headers_text(error):
    """Raw response headers as one journal line, without credentials.

    The journal is the place to see what the provider actually sent when a
    key is refused (Retry-After, rate-limit headers, request id) without live
    debugging. Cookie/auth headers are dropped: they never explain a quota.
    Never raises.
    """
    try:
        headers = getattr(getattr(error, 'response', None), 'headers', None)
        if not headers:
            return ''
        pairs = []
        for name, value in headers.items():
            if str(name).lower() in _HEADER_SECRETS:
                continue
            pairs.append(f"{name}: {' '.join(str(value).split())}")
        return '; '.join(pairs)
    except Exception:
        return ''


def _key_fingerprint(key):
    """Короткий необратимый отпечаток ключа: переживает перезапуск, не секрет."""
    return hashlib.sha256(str(key or '').encode('utf-8')).hexdigest()[:12]


def _provider_keys(core, provider):
    """Ключи провайдера в том виде, в каком их видит исполнитель запросов."""
    prov = (provider or '').strip().lower()
    if prov == 'google':
        return list(core.google_api_keys)
    return list(core.llm_api_keys.get(prov) or [])


def _key_unavailable_until(core, provider, key):
    """The stored end of a key's outage, even when that moment has passed."""
    state = _key_state(core, provider, key)
    if state:
        if state.get('basis') == 'provider':
            # The flat map stays the source of the named moment, so a manual
            # expiry (tests, tools) is honoured over a stale state copy.
            raw = (core.dry_keys.get(provider) or {}).get(_key_fingerprint(key))
            try:
                return float(raw or 0)
            except (TypeError, ValueError):
                return 0.0
        try:
            return float(state.get('until') or 0)
        except (TypeError, ValueError):
            return 0.0
    raw = (core.dry_keys.get(provider) or {}).get(_key_fingerprint(key))
    try:
        return float(raw or 0)
    except (TypeError, ValueError):
        return 0.0


def _key_dry_until(core, provider, key, now=None):
    """До какого момента ключ недоступен (epoch UTC); None — рабочий."""
    until = _key_unavailable_until(core, provider, key)
    if not until:
        return None
    now = time.time() if now is None else float(now)
    return until if until > now else None


def _key_available(core, provider, key, now=None):
    """True when a normal request may take this key.

    A provider-named reset expires into a normal key. A quarantine without a
    named reset expires into a PROBE, not into normal rotation: one request
    decides whether the allowance is back.
    """
    now = time.time() if now is None else float(now)
    state = _key_state(core, provider, key)
    if state:
        if state.get('basis') == 'provider' and (
                _key_unavailable_until(core, provider, key) <= now):
            return True
        return False
    return _key_dry_until(core, provider, key, now) is None


def _key_due_for_probe(core, provider, key, now=None):
    """A quarantined key whose pause has expired and may be tried once."""
    state = _key_state(core, provider, key)
    if not state or state.get('basis') != 'backoff':
        return False
    now = time.time() if now is None else float(now)
    return _key_unavailable_until(core, provider, key) <= now


def _mark_key_dry(core, provider, key, until):
    """Запомнить сухой ключ до момента, названного провайдером."""
    if not until:
        return
    now = time.time()
    until = float(until)
    core.dry_keys.setdefault(provider, {})[_key_fingerprint(key)] = until
    core.key_state.setdefault(provider, {})[_key_fingerprint(key)] = {
        'until': until, 'basis': 'provider', 'level': 0,
        'since': now, 'last_at': now}


def _mark_key_backoff(core, provider, key, now=None):
    """Quarantine a key whose 429 named no reset; each failure doubles."""
    now = time.time() if now is None else float(now)
    previous = _key_state(core, provider, key)
    if previous and previous.get('basis') == 'backoff':
        level = int(previous.get('level') or 0) + 1
        since = float(previous.get('since') or now)
    else:
        level = 0
        since = now
    delay = min(QUOTA_BACKOFF_BASE_SEC * (2 ** min(level, 20)),
                QUOTA_BACKOFF_MAX_SEC)
    until = now + delay
    state = {'until': until, 'basis': 'backoff', 'level': level,
             'since': since, 'last_at': now}
    core.dry_keys.setdefault(provider, {})[_key_fingerprint(key)] = until
    core.key_state.setdefault(provider, {})[_key_fingerprint(key)] = state
    return state


def _mark_key_live(core, provider, key):
    """A request succeeded: the key and its whole outage episode are healthy."""
    fingerprint = _key_fingerprint(key)
    (core.dry_keys.get(provider) or {}).pop(fingerprint, None)
    (core.key_state.get(provider) or {}).pop(fingerprint, None)
    core.key_probing.pop(provider, None)


def _format_utc(epoch):
    """Момент в журнал и оповещение: язык не зависит от локали."""
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime(
        '%Y-%m-%d %H:%M UTC')


def _first_live_index(core, provider, keys, start):
    """Первый рабочий ключ от `start` по кругу; все заняты — `start`."""
    if not keys:
        return 0
    n = len(keys)
    now = time.time()
    for step in range(n):
        index = (int(start) + step) % n
        if _key_available(core, provider, keys[index], now):
            return index
    return int(start) % n


def _first_available_index(core, provider, keys, start):
    """Like `_first_live_index`, but None when every key is unavailable."""
    if not keys:
        return None
    n = len(keys)
    now = time.time()
    for step in range(n):
        index = (int(start) + step) % n
        if _key_available(core, provider, keys[index], now):
            return index
    return None


def _next_live_key_index(core, provider, after_index):
    """The next live key after `after_index`, or None when none is live."""
    keys = core.llm_api_keys.get(provider) or []
    if not keys:
        return None
    n = len(keys)
    now = time.time()
    for step in range(1, n + 1):
        index = (int(after_index) + step) % n
        if _key_available(core, provider, keys[index], now):
            return index
    return None


def _due_probe_index(core, provider):
    """The earliest-expired quarantined key, or None when no probe is due."""
    keys = core.llm_api_keys.get(provider) or []
    now = time.time()
    due = []
    for index, key in enumerate(keys):
        if _key_due_for_probe(core, provider, key, now):
            due.append((_key_unavailable_until(core, provider, key), index))
    if not due:
        return None
    due.sort()
    return due[0][1]


def _bound_request_key(core, provider, scope=None):
    """The request key bound to this task, if it is still configured and live."""
    binding = _REQUEST_KEY.get()
    if not binding or binding[1] != provider:
        return None
    if scope is not None and binding[0] != scope:
        return None
    _scope, _provider, key, _index, client = binding
    keys = core.llm_api_keys.get(provider) or []
    if key not in keys or not _key_available(core, provider, key):
        return None
    return provider, key, keys.index(key), client


def _request_key_scope(provider):
    """The scope of this task's binding, even when the bound key went dry."""
    binding = _REQUEST_KEY.get()
    if binding and binding[1] == provider:
        return binding[0]
    return None


def _clear_request_key(provider=None):
    """Forget a DIRECT binding after its one request; keep summary bindings."""
    binding = _REQUEST_KEY.get()
    if binding and (provider is None or binding[1] == provider):
        _REQUEST_KEY.set(None)


def _bind_provider_key(core, provider, index, scope='summary'):
    """Bind one live key and its client to the current task.

    The client is captured here on purpose: another task may rotate the
    process-wide client while this request is still running, and this request
    must keep the key it was given.
    """
    keys = core.llm_api_keys.get(provider) or []
    if not keys:
        return None
    index = int(index) % len(keys)
    set_llm_api_key_index(core, provider, index)
    key = keys[index]
    client = get_provider_llm_client(core, provider)
    _REQUEST_KEY.set((scope, provider, key, index, client))
    return provider, key, index, client


def _ensure_request_key(core, provider, scope='direct'):
    """A live key for this request, even when the caller skipped selection.

    Short callers (`outreach.ask_model`) go straight to the request function.
    They must not spend a request on a key the provider has already declared
    dry: that is one guaranteed 429 and one duplicate admin alert.

    Returns (provider, key, index, client, probe). `probe` is True when every
    key is quarantined and this request is the ONE allowed half-open probe.
    """
    binding = _bound_request_key(core, provider, scope)
    if binding:
        return binding + (False,)
    keys = core.llm_api_keys.get(provider) or []
    if not keys:
        return None
    current = core.current_llm_key_index.get(provider, 0) % len(keys)
    index = _first_available_index(core, provider, keys, current)
    if index is not None:
        bound = _bind_provider_key(core, provider, index, scope)
        return bound + (False,) if bound else None
    if _probe_in_flight(core, provider):
        return None
    probe_index = _due_probe_index(core, provider)
    if probe_index is None:
        return None
    core.key_probing[provider] = time.time() + KEY_PROBE_LEASE_SEC
    bound = _bind_provider_key(core, provider, probe_index, scope)
    if bound is None:
        core.key_probing.pop(provider, None)
        return None
    return bound + (True,)


def dry_key_stats(core, provider, now=None):
    """Сколько ключей провайдера недоступно и когда они вернутся.

    Возвращает {'count', 'total', 'next', 'keys'} — все сроки строками UTC.
    `basis=provider` — точный срок от шлюза, `basis=backoff` — наш карантин.
    Идёт в оповещение админу при каждом отказе по квоте (26.11.2026).
    """
    now = time.time() if now is None else float(now)
    keys = _provider_keys(core, provider)
    dry = []
    for key in keys:
        until = _key_dry_until(core, provider, key, now)
        if until:
            state = _key_state(core, provider, key) or {}
            dry.append((until, mask_api_key(key), _key_fingerprint(key),
                        state.get('basis') or 'provider',
                        state.get('level') or 0))
    dry.sort()
    return {'count': len(dry), 'total': len(keys),
            'next': _format_utc(dry[0][0]) if dry else '',
            'keys': [{'key': masked, 'fingerprint': fingerprint,
                      'until': _format_utc(until),
                      'basis': basis, 'level': level}
                     for until, masked, fingerprint, basis, level in dry]}


def provider_has_live_keys(core, provider):
    """Is there a key a normal request may use, or one due for its probe?

    A quarantined key whose pause has expired counts as usable only when it is
    that single due probe; while a probe is already in flight the provider is
    treated as having no live keys, so other summaries go to the reserve
    instead of piling onto the same exhausted allowance. No keys — no.
    """
    now = time.time()
    if any(_key_available(core, provider, key, now)
           for key in _provider_keys(core, provider)):
        return True
    if _probe_in_flight(core, provider):
        return False
    if _due_probe_index(core, provider) is None:
        return False
    # With a reserve configured the probe is a cheap background request, so
    # user work goes to the reserve meanwhile. Without one the next real
    # summary is the probe: an extra request would only delay the user.
    reserve = reserve_model(core)
    return not (reserve and reserve[0] != provider)


def provider_has_request_now(core, provider):
    """True when one request may start right now: a live key or a due probe."""
    now = time.time()
    if any(_key_available(core, provider, key, now)
           for key in _provider_keys(core, provider)):
        return True
    if _probe_in_flight(core, provider):
        return False
    return _due_probe_index(core, provider) is not None


def next_key_moment(core, provider):
    """When a blocked provider may become usable again, or None.

    With a probe already in flight the lease is the answer; otherwise it is
    the earliest key pause. A provider with a live key has no waiting moment
    and returns None.
    """
    now = time.time()
    moments = []
    if _probe_in_flight(core, provider):
        moments.append(float(core.key_probing.get(provider) or now))
    for key in _provider_keys(core, provider):
        state = _key_state(core, provider, key)
        if state:
            until = _key_unavailable_until(core, provider, key) or now
            moments.append(max(float(until), now))
            continue
        until = _key_dry_until(core, provider, key, now)
        if until:
            moments.append(float(until))
    return min(moments) if moments else None


def model_availability(core, role=None):
    """Can a summary start now, and when is the nearest check if not.

    Returns `(ok, provider, next_epoch, reason)`. `ok` includes the reserve
    when the slot provider is blocked: the run will use the reserve model.
    `reason` is `no_keys` when neither side has a key configured, otherwise
    `unavailable`.
    """
    slot_provider = resolve_role_model(core, role)[0]
    reserve = reserve_model(core)
    providers = [slot_provider]
    if reserve and reserve[0] != slot_provider:
        providers.append(reserve[0])
    for provider in providers:
        if provider_has_request_now(core, provider):
            return True, provider, None, ""
    moments = [moment for moment in
               (next_key_moment(core, provider) for provider in providers)
               if moment]
    if not any(_provider_keys(core, provider) for provider in providers):
        return False, slot_provider, None, "no_keys"
    probing = any(_probe_in_flight(core, provider) for provider in providers)
    return (False, slot_provider, min(moments) if moments else None,
            "probing" if probing else "unavailable")


def has_due_probe(core, provider=None):
    """True when every key is quarantined and one of them is due for a probe.

    A quarantined key is not touched while another key still serves requests:
    the whole point of the pause is to leave it alone until the provider's
    allowance has a chance to return.
    """
    prov = (provider or core.llm_provider or 'google').strip().lower()
    now = time.time()
    if any(_key_available(core, prov, key, now)
           for key in _provider_keys(core, prov)):
        return False
    return (not _probe_in_flight(core, prov)
            and _due_probe_index(core, prov) is not None)


def _probe_model_for(core, provider):
    """A model name to use for the background probe, or '' when unknown."""
    prov = (provider or '').strip().lower()
    reserve = reserve_model(core)
    if reserve and reserve[0] == prov:
        return reserve[1]
    for role in ('admin', 'guest'):
        role_provider, role_model, _effort, _chunk = resolve_role_model(core, role)
        if role_provider == prov and role_model:
            return role_model
    if prov == (core.llm_provider or '').strip().lower():
        return core.current_model
    return ''


async def probe_due_key(core, provider=None):
    """One tiny request to a key whose quarantine has expired.

    The probe is real work for the key but not for a user: a success clears the
    outage, a 429 only moves the pause. No alert is sent for a failed probe.
    """
    prov = (provider or core.llm_provider or 'google').strip().lower()
    if not has_due_probe(core, prov):
        return False
    model = _probe_model_for(core, prov)
    if not model:
        return False
    params = {
        'model': model,
        'messages': [{'role': 'user', 'content': 'ping'}],
        'temperature': 0,
        'max_completion_tokens': 8,
    }
    try:
        await execute_gemini_request(core, params, provider=prov)
        return True
    except Exception as exc:
        print(f"🔕 Проверка ключа {prov} не удалась: {type(exc).__name__}")
        return False


def reserve_model(core):
    """Настроенная ОБЩАЯ резервная модель: (provider, model) или None."""
    prov = (core.reserve_provider or '').strip().lower()
    mdl = (core.reserve_model or '').strip()
    if not prov or not mdl or prov not in ALLOWED_LLM_PROVIDERS:
        return None
    return prov, mdl


def resolve_model_with_reserve(core, role=None, provider=None, model=None):
    """Слот роли с резервом: (provider, model, effort, chunk, switched_from).

    Резерв включается только в одном случае: у выбранного провайдера не
    осталось живых ключей (все сухи до срока, названного шлюзом, или ключей
    нет вовсе), а у резервного живой ключ есть. Явный provider/model
    вызывателя не подменяется — это осознанный выбор инструмента или теста.
    `switched_from` — имя провайдера, которого заменили (None — без резерва).
    """
    prov, mdl, effort, chunk = resolve_role_model(core, role, provider, model)
    if provider or model:
        return prov, mdl, effort, chunk, None
    if provider_has_live_keys(core, prov):
        return prov, mdl, effort, chunk, None
    reserve = reserve_model(core)
    if not reserve or reserve[0] == prov:
        return prov, mdl, effort, chunk, None
    r_prov, r_mdl = reserve
    if not provider_has_live_keys(core, r_prov):
        return prov, mdl, effort, chunk, None
    cfg = get_model_generation_config(core, r_mdl, r_prov)
    return (r_prov, r_mdl, cfg['reasoning_effort'], cfg['chunk_max_chars'],
            prov)


def export_dry_keys(core, now=None):
    """Сухие ключи для сохранения: только отпечатки и сроки, без значений."""
    now = time.time() if now is None else float(now)
    out = {}
    for provider, marks in core.dry_keys.items():
        live = {fp: int(until) for fp, until in marks.items() if until > now}
        if live:
            out[provider] = live
    return out


def import_dry_keys(core, data, now=None):
    """Восстановить сухие ключи после перезапуска.

    Берутся только отпечатки ТЕКУЩИХ ключей (сменили состав ключей — старые
    отметки не применяются к чужим) и только не истёкшие сроки. Вызывается
    один раз на старте, поэтому заменяет карту целиком. Возвращает число
    восстановленных отметок. Не бросает.
    """
    now = time.time() if now is None else float(now)
    restored = {}
    try:
        for provider, marks in (data or {}).items():
            known = {_key_fingerprint(key) for key in _provider_keys(core, provider)}
            keep = {}
            for fp, until in (marks or {}).items():
                try:
                    ts = float(until)
                except (TypeError, ValueError):
                    continue
                if fp in known and ts > now:
                    keep[str(fp)] = ts
            if keep:
                restored[provider] = keep
    except Exception:
        return 0
    core.dry_keys.clear()
    core.key_state.clear()
    core.key_probing.clear()
    for provider, marks in restored.items():
        for fp, until in marks.items():
            core.key_state.setdefault(provider, {})[fp] = {
                'until': until, 'basis': 'provider', 'level': 0,
                'since': now, 'last_at': now}
    core.dry_keys.update(restored)
    return sum(len(marks) for marks in restored.values())


def export_key_backoff(core):
    """Quarantines without a provider-named reset, for the settings table."""
    out = {}
    for provider, states in core.key_state.items():
        known = {_key_fingerprint(key) for key in _provider_keys(core, provider)}
        keep = {}
        for fp, state in states.items():
            if fp not in known or state.get('basis') != 'backoff':
                continue
            keep[str(fp)] = {
                'until': int(float(state.get('until') or 0)),
                'level': int(state.get('level') or 0),
                'since': int(float(state.get('since') or 0)),
                'last_at': int(float(state.get('last_at') or 0)),
            }
        if keep:
            out[provider] = keep
    return out


def import_key_backoff(core, data, now=None):
    """Restore unknown-reset quarantines, including their backoff step.

    An expired quarantine is kept: it means "one probe is due", not "healthy".
    Otherwise a restart would turn the key back into a normal key and reopen
    the very loop this state exists to stop.
    """
    now = time.time() if now is None else float(now)
    restored = 0
    try:
        for provider, states in (data or {}).items():
            known = {_key_fingerprint(key) for key in _provider_keys(core, provider)}
            for fp, raw in (states or {}).items():
                if fp not in known or not isinstance(raw, dict):
                    continue
                try:
                    until = float(raw.get('until') or 0)
                except (TypeError, ValueError):
                    continue
                if not until:
                    continue
                state = {
                    'until': until, 'basis': 'backoff',
                    'level': max(0, int(raw.get('level') or 0)),
                    'since': float(raw.get('since') or now),
                    'last_at': float(raw.get('last_at') or now),
                }
                core.key_state.setdefault(provider, {})[str(fp)] = state
                if until > now:
                    core.dry_keys.setdefault(provider, {})[str(fp)] = until
                else:
                    (core.dry_keys.get(provider) or {}).pop(str(fp), None)
                restored += 1
    except Exception:
        return 0
    return restored


def rotate_llm_api_key(core, provider, reason=None):
    """Следующий рабочий ключ провайдера по кругу + сдвиг курсора.

    Аналог rotate_google_api_key для OpenAI-совместимых шлюзов: при 429
    (запас исчерпан) сухой ключ не мокреет от повторов — сразу следующий.
    Ключи, про которые провайдер сам сказал «сух до такого-то момента», при
    этом пропускаются (см. `_first_live_index`).
    """
    keys = core.llm_api_keys.get(provider) or []
    if not keys:
        return None

    index = _first_live_index(core, provider, keys,
                              core.current_llm_key_index.get(provider, 0) + 1)
    core.llm_key_cursor[provider] = index + 1
    set_llm_api_key_index(core, provider, index)
    active_key = get_current_llm_api_key(core, provider)
    if reason:
        print(f"🔄 Переключение {provider} API key: {reason}")
    print(f"   🔑 Активный ключ: {mask_api_key(active_key)} "
          f"({core.current_llm_key_index[provider] + 1}/{len(keys)})")
    return active_key


def get_llm_key_cursor(core, provider):
    """Монотонный счётчик ротации провайдера — персистится между ранами."""
    return core.llm_key_cursor.get(provider, 0)


def set_llm_key_cursor(core, provider, value):
    """Восстановить курсор из state: старт с ключа value % len."""
    keys = core.llm_api_keys.get(provider) or []
    try:
        cursor = int(value)
    except (TypeError, ValueError):
        return
    if cursor < 0:
        return
    core.llm_key_cursor[provider] = cursor
    if keys:
        set_llm_api_key_index(core, provider, cursor)


def set_google_api_key_index(core, index):
    if not core.google_api_keys:
        return
    core.current_google_key_index = index % len(core.google_api_keys)
    core.clients['google'] = create_google_client(core,
        core.google_api_keys[core.current_google_key_index])


def rotate_google_api_key(core, reason=None):
    """
    Переключает активный Google API key на следующий по кругу.
    Заодно двигает persistent-счётчик (сессия 8): следующий анализ
    стартует ровно со следующего ключа, а не прыгает назад на уже сухие.
    """
    if not core.google_api_keys:
        return None

    set_google_api_key_index(core, _first_live_index(core,
        'google', core.google_api_keys, core.current_google_key_index + 1))
    core.google_analysis_counter += 1
    active_key = get_current_google_api_key(core)
    if reason:
        print(f"🔄 Переключение Google API key: {reason}")
    print(f"   🔑 Активный ключ: {mask_api_key(active_key)} ({core.current_google_key_index + 1}/{len(core.google_api_keys)})")
    return active_key


def select_google_api_key_for_new_analysis(core):
    """
    Выбирает ключ по кругу для нового запуска /sum.
    Первый анализ использует первый ключ, затем второй, третий и т.д.
    """
    if not core.google_api_keys:
        return None

    next_index = _first_live_index(core,
        'google', core.google_api_keys,
        core.google_analysis_counter % len(core.google_api_keys))
    core.google_analysis_counter = next_index + 1
    set_google_api_key_index(core, next_index)
    active_key = get_current_google_api_key(core)
    print("🔄 Выбор Google API key для нового анализа")
    print(f"   🔑 Активный ключ: {mask_api_key(active_key)} ({core.current_google_key_index + 1}/{len(core.google_api_keys)})")
    return active_key


def get_google_key_cursor(core):
    """Монотонный счётчик выбора ключей — персистится между ранами (state)."""
    return core.google_analysis_counter


def set_google_key_cursor(core, value):
    """Восстановить счётчик из state: следующий анализ возьмёт cursor % len."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return
    if v < 0:
        return
    core.google_analysis_counter = v


def select_api_key_for_new_summary(core, provider=None):
    """Ключ API на НОВОЕ саммари: следующий рабочий по кругу, у любого провайдера.

    Зачем (решение 26.11.2026): у бесплатных уровней запас считается на ключ,
    поэтому несколько одновременных саммари должны идти разными ключами, а не
    толпиться на одном. Google так умел и раньше
    (`select_google_api_key_for_new_analysis`), теперь — любой провайдер с
    несколькими ключами.

    Сухие ключи пропускаются до момента, названного провайдером в 429
    (Токен Harbor: «next rolling 7-day period starts on …»). Это не догадка о
    сроке: если провайдер момента не назвал, ключ остаётся в круге.

    Что НЕ меняется: внутри саммари ключ остаётся тем же, пока провайдер его
    не отклонит — тогда срабатывает обычная ротация по 429. Один ключ у
    провайдера — выбор ничего не делает. Недельный запас от выбора по кругу
    не растёт: ключи покупают скорость, а не объём.

    Возвращает маску выбранного ключа; None — ключей нет. Не бросает.
    """
    prov = (provider or core.llm_provider or 'google').strip().lower()
    if prov == 'google':
        if not core.google_api_keys:
            return None
        select_google_api_key_for_new_analysis(core)
        return mask_api_key(get_current_google_api_key(core))
    keys = core.llm_api_keys.get(prov) or []
    if not keys:
        return None
    if len(keys) == 1:
        _bind_provider_key(core, prov, 0)
        return mask_api_key(keys[0])
    cursor = core.llm_key_cursor.get(prov, 0)
    index = _first_live_index(core, prov, keys, cursor % len(keys))
    core.llm_key_cursor[prov] = index + 1
    _bind_provider_key(core, prov, index)
    print(f"🔄 Выбор {prov} API key для нового саммари")
    print(f"   🔑 Активный ключ: {mask_api_key(keys[index])} "
          f"({index + 1}/{len(keys)})")
    return mask_api_key(keys[index])
