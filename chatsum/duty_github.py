"""GitHub state-branch handoff: flags, Contents API, key cursors, work marker.

Owns the seams that talk to the `state` branch (leader/standby/work flags,
state.json pull/push/verify), the local state-file path, the key-rotation
cursors and the live duty heartbeat read. No chatsum module imports run_once
or main; run_once re-exports these names for tests and callers.
"""
import base64
import json
import os
import urllib.error
import urllib.request
import uuid

from .duty_core import (
    _as_dict,
    _parse_utc,
    _utc_now,
    _utc_str,
    merge_states,
    save_state,
)

STATE_DEFAULT = 'state.json'

LEADER_FILE = 'leader.json'
STANDBY_FILE = 'standby.json'
WORK_FILE = 'work.json'         # маркер прогресса {run_id, last_work_utc}

KEY_CURSOR_STATE_FIELD = 'google_key_cursor'
# Курсоры ротации OpenAI-совместимых провайдеров: {'provider': counter}.
LLM_KEY_CURSOR_STATE_FIELD = 'llm_key_cursor'


def state_path():
    return os.getenv('STATE_PATH', STATE_DEFAULT)


def handoff_enabled():
    """Есть ли доступ к API для флага (GITHUB_TOKEN + GITHUB_REPOSITORY)."""
    return bool(os.getenv('GITHUB_TOKEN', '').strip()
                and os.getenv('GITHUB_REPOSITORY', '').strip())


def my_run_id():
    run_id = os.getenv('GITHUB_RUN_ID', '').strip()
    if run_id:
        return f"{run_id}/{os.getenv('GITHUB_RUN_ATTEMPT', '').strip() or '1'}"
    return f"local-{uuid.uuid4().hex[:8]}"


# ──────────────────────────────────────────────
# Курсоры ротации ключей (продолжение в следующем ране)
# ──────────────────────────────────────────────

def restore_llm_key_cursors(bot, state):
    """Продолжить ротацию ключей шлюзов с места прошлого рана.

    Без этого каждый ран стартует с ключа 1 (процесс эфемерный), а у
    бесплатных ключей Token Harbor сух тот, чей недельный запас исчерпан.
    Не роняет: main без хелперов (тестовые фейки) — молча пропускаем.
    """
    cursors = (state or {}).get(LLM_KEY_CURSOR_STATE_FIELD)
    if not isinstance(cursors, dict):
        return
    setter = getattr(bot, 'set_llm_key_cursor', None)
    if not callable(setter):
        return
    for provider, value in cursors.items():
        try:
            setter(provider, value)
        except Exception:
            pass


def store_llm_key_cursors(bot, state):
    """Записать курсоры ротации шлюзов в state (продолжение в след. ране)."""
    getter = getattr(bot, 'get_llm_key_cursor', None)
    providers = getattr(bot, 'LLM_API_KEYS', None)
    if not callable(getter) or not isinstance(providers, dict):
        return state
    cursors = {}
    for provider in providers:
        try:
            cursors[provider] = int(getter(provider))
        except Exception:
            pass
    if cursors:
        state[LLM_KEY_CURSOR_STATE_FIELD] = cursors
    return state


def restore_key_cursor(bot, state):
    """Продолжить ротацию Google-ключей с места прошлого рана.

    Без этого каждый ран стартует с ключа 1 (процесс эфемерный). Не роняет:
    main без курсора (тестовые фейки) — молча пропускаем.
    """
    cursor = 0
    try:
        cursor = int((state or {}).get(KEY_CURSOR_STATE_FIELD, 0) or 0)
    except (TypeError, ValueError):
        cursor = 0
    if cursor < 0:
        cursor = 0
    setter = getattr(bot, 'set_google_key_cursor', None)
    if callable(setter):
        try:
            setter(cursor)
        except Exception:
            pass
    n = len(getattr(bot, 'GOOGLE_API_KEYS', []) or [])
    if n:
        print(f"🔑 Курсор ключей из state: {cursor} → старт с ключа {cursor % n + 1}/{n}")
    restore_llm_key_cursors(bot, state)
    return cursor


def store_key_cursor(bot, state):
    """Записать текущий счётчик ключей в state (продолжение ротации в след. ране)."""
    getter = getattr(bot, 'get_google_key_cursor', None)
    if not callable(getter):
        return state
    try:
        state[KEY_CURSOR_STATE_FIELD] = int(getter())
    except Exception:
        pass
    return store_llm_key_cursors(bot, state)


# ──────────────────────────────────────────────
# Дежурство: флаги лидера/standby/work в ветке state (Contents API)
# ──────────────────────────────────────────────

def _gh_contents_url(path, for_write=False):
    api = os.getenv('GITHUB_API_URL', 'https://api.github.com').rstrip('/')
    repo = os.getenv('GITHUB_REPOSITORY', '').strip()
    url = f"{api}/repos/{repo}/contents/{path}"
    return url if for_write else f"{url}?ref=state"


def _gh_headers():
    return {'Authorization': f"Bearer {os.getenv('GITHUB_TOKEN', '').strip()}",
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28'}


def gh_state_file_get(path):
    """Прочитать файл из ветки state. Возвращает (obj|str|None, sha|None).

    404 (нет ветки/файла) и сетевые ошибки — (None, None), вызыватель
    трактует как «флага нет», ран продолжает соло. Ран не роняем никогда.
    """
    req = urllib.request.Request(_gh_contents_url(path), headers=_gh_headers())
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = json.load(r)
    except urllib.error.HTTPError as e:
        if getattr(e, 'code', None) != 404:
            print(f"⚠️ Handoff: GET {path} → HTTP {e.code}")
        return None, None
    except Exception as e:
        print(f"⚠️ Handoff: GET {path} не удался: {e}")
        return None, None
    try:
        raw = base64.b64decode(payload.get('content') or '').decode('utf-8')
    except Exception as e:
        print(f"⚠️ Handoff: {path} не декодируется: {e}")
        return None, None
    if path.endswith('.json'):
        try:
            return json.loads(raw or '{}'), payload.get('sha')
        except Exception:
            return {}, payload.get('sha')
    return raw, payload.get('sha')


def gh_state_file_put(path, text, sha=None, message=None):
    """Записать файл в ветку state. Возвращает True/False (ран не роняет)."""
    body = json.dumps({
        'message': message or f"chatsum: {path} {my_run_id()}",
        'content': base64.b64encode(text.encode('utf-8')).decode(),
        'branch': 'state',
        **({'sha': sha} if sha else {}),
    }).encode()
    req = urllib.request.Request(
        _gh_contents_url(path, for_write=True), data=body,
        headers={**_gh_headers(), 'Content-Type': 'application/json'}, method='PUT')
    try:
        with urllib.request.urlopen(req, timeout=20):
            return True
    except urllib.error.HTTPError as e:
        print(f"⚠️ Handoff: PUT {path} → HTTP {e.code}")
        return False
    except Exception as e:
        print(f"⚠️ Handoff: PUT {path} не удался: {e}")
        return False


def _flag_claim(flag_file, doc, label):
    """Записать свой флаг (last-writer-wins, один ретрай при гонке sha)."""
    _, sha = gh_state_file_get(flag_file)
    doc_text = json.dumps(doc if isinstance(doc, dict) else {}, ensure_ascii=False)
    if gh_state_file_put(flag_file, doc_text, sha,
                         message=f"{label}: {doc.get('run_id') if isinstance(doc, dict) else '?'}"):
        return True
    _, sha2 = gh_state_file_get(flag_file)
    return gh_state_file_put(flag_file, doc_text, sha2,
                             message=f"{label}: "
                             f"{doc.get('run_id') if isinstance(doc, dict) else '?'} (retry)")


def _flag_read(flag_file):
    """Прочитать чужой флаг: (doc|None, sha|None)."""
    doc, sha = gh_state_file_get(flag_file)
    return (doc if isinstance(doc, dict) else None), sha


def leader_read():
    """Прочитать чужой флаг лидера: (doc|None, sha|None)."""
    return _flag_read(LEADER_FILE)


def leader_claim(doc):
    """Записать свой флаг лидера (last-writer-wins, один ретрай при гонке sha)."""
    return _flag_claim(LEADER_FILE, doc, 'leader')


def standby_read():
    """Прочитать чужой флаг standby: (doc|None, sha|None)."""
    return _flag_read(STANDBY_FILE)


def standby_claim(doc):
    """Записать свой флаг standby (last-writer-wins, один ретрай при гонке sha)."""
    return _flag_claim(STANDBY_FILE, doc, 'standby')


def work_read():
    """Прочитать чужой маркер прогресса: (doc|None, sha|None)."""
    return _flag_read(WORK_FILE)


def work_claim(doc):
    """Записать свой маркер прогресса (last-writer-wins, один ретрай при гонке)."""
    return _flag_claim(WORK_FILE, doc, 'work')


def note_work_progress(ds):
    """Отметить прогресс дежурства (дёргается из итераций и между чанками)."""
    ds.last_work_utc = _utc_str(_utc_now())


def push_work_best_effort(ds, run_id):
    """Опубликовать маркер прогресса (best-effort: неуспех ран не роняет)."""
    if ds.last_work_utc is None:
        note_work_progress(ds)
    try:
        work_claim({'run_id': run_id, 'last_work_utc': ds.last_work_utc})
    except Exception as e:
        print(f"⚠️ Не удалось опубликовать маркер прогресса: {e}")


def prev_duty_heartbeat(exclude_run_id):
    """Последний ЧУЖОЙ heartbeat дежурства: (hb_iso|None, run_id|None).

    Берёт свежее из флагов лидера и standby. Свой run_id исключаем:
    иначе standby, принимающий дежурство в том же ране, своими же
    heartbeat'ами замазал бы реальную дыру предшественника.
    """
    best_hb, best_run = None, None
    for reader in (leader_read, standby_read):
        try:
            doc, _ = reader()
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        if doc.get('run_id') == exclude_run_id:
            continue
        hb = _parse_utc(doc.get('heartbeat_utc'))
        if hb is None:
            continue
        if best_hb is None or hb > _parse_utc(best_hb):
            best_hb, best_run = doc.get('heartbeat_utc'), doc.get('run_id')
    return best_hb, best_run


# ──────────────────────────────────────────────
# state.json: pull/push/verify (ветка state)
# ──────────────────────────────────────────────

def _read_local_state_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def pull_state_best_effort(path):
    """Подтянуть state из origin/state в локальный файл (union всего).

    Нужно преемнику при handoff и обязательно перед финальным save:
    запись поверх свежей ветки обязана быть надмножеством, иначе Persist
    затёр бы чужой прогресс (молчаливый standby, уходящий лидер).
    """
    local = _read_local_state_json(path)
    remote, _ = gh_state_file_get(STATE_DEFAULT)
    if not isinstance(remote, dict):
        return
    try:
        save_state(path, merge_states(local, remote))
    except Exception as e:
        print(f"⚠️ Не удалось сохранить state после pull: {e}")


def push_state_best_effort(path):
    """Запушить локальный state в origin/state (merge при гонке sha).

    После успешной записи — проверка чтением: перечитываем ветку и убеждаемся,
    что все локальные completed-ключи на месте (растяжка на случай немой потери
    записи API, как 2026-10-04 утром: 5 ✅ в логе, в ветке осел 1 ключ).
    Не сошлось — один повторный PUT + громкий лог. Ран не роняем никогда.
    """
    local = _read_local_state_json(path)
    if not local:
        return False

    remote, sha = gh_state_file_get(STATE_DEFAULT)
    text = json.dumps(merge_states(local, remote) if isinstance(remote, dict) else local,
                      ensure_ascii=False, indent=2)
    if gh_state_file_put(STATE_DEFAULT, text, sha, message=f"state: {my_run_id()}"):
        return _verify_push(path, local)
    remote2, sha2 = gh_state_file_get(STATE_DEFAULT)  # гонка sha — один ретрай
    text2 = json.dumps(merge_states(local, remote2) if isinstance(remote2, dict) else local,
                       ensure_ascii=False, indent=2)
    if gh_state_file_put(STATE_DEFAULT, text2, sha2, message=f"state: {my_run_id()} (retry)"):
        return _verify_push(path, local)
    return False


def _verify_push(path, local):
    """Сверить ветку с локальным файлом. Возвращает True, если все локальные
    completed-ключи видны в ветке; иначе — повторный PUT и False/True по итогу."""
    want = set((_as_dict(local.get('completed'))).keys())
    if not want:
        return True
    remote, _ = gh_state_file_get(STATE_DEFAULT)
    if isinstance(remote, dict):
        have = set(_as_dict(remote.get('completed')).keys())
        if want <= have:
            return True
        missing = sorted(want - have)
        print(f"🚨 State-push не прижился (нет ключей {missing}) — повторный PUT")
        merged = json.dumps(merge_states(local, remote), ensure_ascii=False, indent=2)
        _, sha = gh_state_file_get(STATE_DEFAULT)
        if gh_state_file_put(STATE_DEFAULT, merged, sha,
                             message=f"state: {my_run_id()} (verify-retry)"):
            return True
        print("🚨 State-push: повтор тоже не подтверждён — метки только локально, "
              "их заберёт финальный Persist шага workflow")
    else:
        print("🚨 State-push: не удалось перечитать ветку для проверки")
    return False
