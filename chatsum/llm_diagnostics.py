"""LLM API error classification and diagnostics (pure).

No mutable process state: callers pass error objects/strings.
"""
import re

from openai import APIConnectionError, APIStatusError


def extract_api_error_message(error):
    """
    Извлекает поле error.message из ответа API, если оно доступно.
    Возвращает короткий человекочитаемый текст для логов и Telegram.
    """
    response = getattr(error, 'response', None)
    if response is None:
        return str(error)

    try:
        payload = response.json()
    except Exception:
        payload = None

    if isinstance(payload, list) and payload:
        first_item = payload[0]
        if isinstance(first_item, dict):
            payload = first_item

    if isinstance(payload, dict):
        error_obj = payload.get('error')
        if isinstance(error_obj, dict):
            message = error_obj.get('message')
            if isinstance(message, str) and message.strip():
                return message.strip()

    text = getattr(response, 'text', None)
    if isinstance(text, str) and text.strip():
        return text.strip()

    return str(error)


def is_quota_exceeded_error(error_message):
    """
    Проверяет, что ошибка связана с исчерпанием квоты/запаса запросов.

    Кроме google-шаблонов ловим шаблоны OpenAI-совместимых шлюзов
    (OpenRouter, Token Harbor и т.п.): у них 429 «запас на период
    исчерпан» приходит другими словами. Без этих строк сухой 429 шлюза
    уходил в ветку «временный сбой» и трижды долбил тот же исчерпанный
    ключ (живой случай 2026-11-08: free_tier_limit_reached Token Harbor,
    три повтора 10с+20с на ключ × 5 попыток внешнего цикла).

    Минутный лимит (rate limit) сюда намеренно НЕ входит: там повтор
    на том же ключе лечит, идёт старым путём. Чистая логика.
    """
    if not error_message:
        return False

    error_lower = error_message.lower()
    return (
        'quota exceeded' in error_lower
        or 'resource_exhausted' in error_lower
        or 'generaterequestsperdayperprojectpermodel-freetier' in error_lower
        # OpenAI-совместимые шлюзы: исчерпан запас, повтор не поможет.
        or 'insufficient_quota' in error_lower
        or 'exceeded your current quota' in error_lower
        or 'free allowance' in error_lower
        or 'free_tier_limit_reached' in error_lower
    )


def _affordable_output_tokens(error_message):
    """Сколько токенов ответа ещё тянет баланс — из текста 402 OpenRouter.

    'You requested up to 65536 tokens, but can only afford 30741' → 30741.
    Не нашлось — None. Чистая логика, исключений не бросает.
    """
    if not error_message:
        return None
    m = re.search(r'can only afford\s+([\d,]+)', str(error_message), re.IGNORECASE)
    if not m:
        return None
    try:
        return int(m.group(1).replace(',', ''))
    except (TypeError, ValueError):
        return None


def is_payment_required_error(error_message):
    """Нехватка денег у провайдера (402), а не квота и не сбой сервера.

    OpenRouter резервирует под запрос вход + потолок ответа и отвечает 402,
    когда баланс резерв не покрывает: «This request requires more credits, or
    fewer max_tokens...». Повтор того же запроса при этом не помогает
    (док. OpenRouter, «Handling 402 errors»): лечится деньгами или меньшим
    потолком ответа. Чистая логика, исключений не бросает.
    """
    if not error_message:
        return False
    low = str(error_message).lower()
    return ('requires more credits' in low
            or 'can only afford' in low
            or 'insufficient credits' in low
            or 'payment_required' in low)


def _retry_to_seconds(raw):
    """'24445s' / '25s' / '1m30s' / '17h1m40.17s' → секунды (int). Мусор → None."""
    try:
        text = str(raw).strip().rstrip('.').lower()
    except Exception:
        return None
    m = re.fullmatch(r'(?:(\d+)h)?(?:(\d+)m)?([\d.]+)?s', text)
    if not m or not any(m.groups()):
        return None
    try:
        total = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 \
            + float(m.group(3) or 0)
    except (TypeError, ValueError):
        return None
    return int(total) if total >= 0 else None


def _short_retry_delay(raw):
    """Секунды/смешанный формат → '45s' / '1m' / '6h47m'. Best-effort."""
    secs = _retry_to_seconds(raw)
    if secs is None:
        try:
            return str(raw)[:16]
        except Exception:
            return ''
    if secs < 90:
        return f"{secs}s"
    mins = secs // 60
    if mins < 90:
        return f"{mins}m"
    return f"{mins // 60}h{mins % 60:02d}m"


def _retry_from_message(message):
    """Вытаскивает 'Please retry in 17h1m40s' из текста ошибки → '17h01m'."""
    if not message or not isinstance(message, str):
        return ''
    m = re.search(r'retry in\s+((?:\d+h)?(?:\d+m)?[\d.]+s)',
                    message, re.IGNORECASE)
    if not m:
        return ''
    return _short_retry_delay(m.group(1))


def _log_response_headers(error, tag='API'):
    """Best-effort дамп ВСЕХ заголовков ответа Google в лог (разбор ошибок).

    Квоту не тратит — заголовки уже получены вместе с ошибкой. Нужно, чтобы
    понять, присылает ли Google служебные заголовки (Retry-After и пр.).
    Исключений не бросает.
    """
    try:
        response = getattr(error, 'response', None)
        headers = getattr(response, 'headers', None)
        if not headers:
            print(f"   🧾 {tag}: заголовки ответа недоступны")
            return
        try:
            pairs = [f"{k}={v}" for k, v in headers.items()]
        except Exception:
            pairs = []
        print(f"   🧾 {tag}: заголовки ответа: "
              + (', '.join(pairs) if pairs else 'нет'))
    except Exception:
        pass


def format_api_error_diagnostic(error, tag='API'):
    """Дословный текст ошибки Google для Telegram — копия ответа источника.

    Ничего своего не сочиняем: берём error.message из тела ответа как есть
    (401/402/403/400/500/502/503/504 и пр.), иначе response.text. Нет ни того
    ни другого — '' (не подменяем repr исключения). Заодно дампит ВСЕ заголовки
    ответа в лог (`_log_response_headers`). Best-effort, исключений не бросает.
    """
    try:
        _log_response_headers(error, tag)
        response = getattr(error, 'response', None)
        if response is None:
            return ''
        try:
            payload = response.json()
        except Exception:
            payload = None
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            payload = payload[0]
        if isinstance(payload, dict):
            err = payload.get('error')
            if isinstance(err, dict):
                message = err.get('message')
                if isinstance(message, str) and message.strip():
                    return message.strip()
        text = getattr(response, 'text', None)
        if isinstance(text, str) and text.strip():
            return text.strip()
        return ''
    except Exception:
        return ''


def format_server_overload_diagnostic(error):
    """503/UNAVAILABLE: дословный текст ответа Google (тег лога '503')."""
    return format_api_error_diagnostic(error, '503')


def format_quota_diagnostic(error):
    """Короткая диагностика квоты из тела 429 для логов и Telegram.

    Возвращает строку вида "HTTP 429 · GenerateRequestsPerDayPerProjectPerModel
    · retry 6h47m" — видно, КАКАЯ квота (дневная/поминутная) и когда сброс.
    Вытащить нечего — ''. Best-effort, исключений не бросает. Чистая логика.
    """
    try:
        response = getattr(error, 'response', None)
        if response is None:
            return ''
        try:
            payload = response.json()
        except Exception:
            return ''
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            payload = payload[0]
        if not isinstance(payload, dict):
            return ''
        err = payload.get('error') or {}
        if not isinstance(err, dict):
            return ''
        quota_id, retry, message = '', '', ''
        for d in err.get('details') or []:
            if not isinstance(d, dict):
                continue
            for v in d.get('violations') or []:
                if isinstance(v, dict) and v.get('quotaId') and not quota_id:
                    quota_id = str(v['quotaId']).replace('-FreeTier', '')
            if d.get('retryDelay') and not retry:
                retry = _short_retry_delay(d['retryDelay'])
        raw_message = err.get('message')
        if isinstance(raw_message, str):
            message = raw_message
        if not retry:
            # RetryInfo структурой приходит не всегда; в живом 429 время
            # сброса лежит прямо в тексте ('Please retry in 17h1m40s').
            retry = _retry_from_message(message)
        code = getattr(error, 'status_code', None) or 'HTTP ?'
        if isinstance(code, int):
            code = f"HTTP {code}"
        parts = [str(code)]
        if quota_id:
            parts.append(quota_id)
        if retry:
            parts.append(f"retry {retry}")
        return ' · '.join(parts) if len(parts) > 1 else ''
    except Exception:
        return ''


def should_rotate_key_for_error(error_message):
    """
    Ошибки, при которых есть смысл переключить API key и повторить запрос.
    """
    if not error_message:
        return False

    error_lower = error_message.lower()
    return (
        is_quota_exceeded_error(error_message)
        or 'invalid api key' in error_lower
        or 'api key not valid' in error_lower
        or 'permission denied' in error_lower
        or 'access denied' in error_lower
    )


def _is_timeout_text(error_str):
    """Превышение ожидания: ловит и 'timeout', и 'timed out'.

    Библиотека приходит с текстом 'Request timed out.' (через пробел) —
    слитная проверка 'timeout' его не видит, и повтор не срабатывает.
    """
    if not error_str:
        return False
    lowered = error_str.lower()
    return 'timeout' in lowered or 'timed out' in lowered


def _is_connection_error(error):
    """Обрыв соединения: ловля по типу, а не по тексту.

    Текст беден и нестабилен ('Connection error.'), а тип точен:
    библиотека заворачивает httpx.ReadError/ConnectError в
    APIConnectionError (см. прод-след 10.10: обрыв на чтении заголовков).
    Обрыв до ответа лимит почти surely не тратит — повтор и смена ключа
    здесь дешевле, чем при 503.
    """
    try:
        return isinstance(error, APIConnectionError)
    except Exception:
        return False


def is_transient_server_error(error_str):
    """Транзиентный сбой сервера (перегрузка/таймаут), а не квота/доступ.

    Такие ошибки гасятся ретраями на том же ключе, а после их исчерпания —
    ротацией на следующий ключ (другой бакет квоты/бэкенд). 429 сюда
    намеренно НЕ входит: rate-limit обрабатывается штатным путём
    (same-key ретраи → quota-stop в чанковом цикле).
    """
    if not error_str:
        return False
    if 'unavailable' in error_str.lower() or _is_timeout_text(error_str):
        return True
    return re.search(r'\b(500|502|503|504)\b', error_str) is not None


def is_quota_rate_limit(error):
    """429-квота/доступ: повтор в тот же ключ бессмыслен — только ротация.

    Сухой ключ от повторов не мокреет, а сон 10с/20с растягивал круг
    (9 ключей × 30с сна ≈ 5 мин пустого ожидания). 503/таймауты сюда
    НЕ входят: там повтор лечит (наблюдалось в проде), они идут старым
    путём с повторами. Чистая логика, исключений не бросает.
    """
    if not isinstance(error, APIStatusError):
        return False
    try:
        return is_quota_exceeded_error(extract_api_error_message(error))
    except Exception:
        return False


def is_server_overloaded(error_str):
    """503/UNAVAILABLE: бэкенд перегружен — ждать тот же ключ, не обходить.

    500/502/504 и таймауты сюда намеренно НЕ входят: 500/502/504 — обычно
    секундные всплески (их лечат короткие повторы 10/20с), таймаут вообще
    неоднозначен (часто клиент/сеть, а не бэкенд). А 503/UNAVAILABLE — явное
    «сервер перегружен, зайдите позже»: ждать — буквально то, о чём просят.
    Чистая логика.
    """
    if not error_str:
        return False
    if 'UNAVAILABLE' in error_str:
        return True
    return re.search(r'\b503\b', error_str) is not None
