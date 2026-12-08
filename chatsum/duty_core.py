"""Pure duty logic: state merge/prune, due rules, leadership decisions.

No network and no module-level mutable state; env thresholds mirror
run_once.py so defaults stay identical.
"""
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .constants import MSK


@dataclass
class DutyState:
    """Per-run in-memory duty state, threaded explicitly through the watch.

    Holds the liveness beacon id/text and the work-progress marker that used
    to be module globals in run_once (`_liveness_msg_id`, `_liveness_next_utc`,
    `_last_work_utc`). One instance is created per watch/run and passed to the
    functions that touch it, so no module-level mutable state exists.
    """
    liveness_msg_id: object = None
    liveness_next_utc: object = None
    last_work_utc: object = None

STATE_RETENTION_DAYS = 3
LEADER_STALE_SEC = 300
PROMOTE_CONFIRM_READS = 2
DUE_FAIL_THRESHOLD = 3
DUE_FAIL_SKIP_SEC = 600
MAX_DUE_PER_ITERATION = 1
LIVENESS_PREFIX = 'heartbeat '
LLM_KEY_CURSOR_STATE_FIELD = 'llm_key_cursor'
try:
    GAP_WARN_SEC = int((os.getenv('GAP_WARN_SEC', '') or '').strip() or 240)
except ValueError:
    GAP_WARN_SEC = 240
try:
    WORK_STALE_SEC = int((os.getenv('WORK_STALE_SEC', '') or '').strip() or 900)
except ValueError:
    WORK_STALE_SEC = 900


def load_state(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault('completed', {})
            return data
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"⚠️ Не удалось прочитать state {path}: {e}")
    return {'last_run_utc': None, 'completed': {}}


def save_state(path, state):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def prune_state(state):
    """Оставляет в completed только записи за последние ~3 суток (МСК).

    Счётчики inbox_attempts/due_fails тоже стареют: записи старше 3 суток
    выкидываем, иначе state вечно пухнет от удалённых команд.
    """
    completed = state.setdefault('completed', {})
    if completed:
        cutoff = (datetime.now(MSK).date() - timedelta(days=STATE_RETENTION_DAYS)).isoformat()
        state['completed'] = {k: v for k, v in completed.items() if v >= cutoff}
    cutoff_utc = _utc_str(_utc_now() - timedelta(days=STATE_RETENTION_DAYS))
    for field, ts_key in (('inbox_attempts', 'ts'), ('due_fails', 'first_utc')):
        counters = state.get(field)
        if not isinstance(counters, dict):
            continue
        state[field] = {k: v for k, v in counters.items()
                        if not isinstance(v, dict) or str(v.get(ts_key) or '') >= cutoff_utc}


def task_key(entry):
    """Ключ dedup-таска: chat_id|HH:MM|period[suffixes]."""
    period = entry['period']
    if entry.get('post_to_source'):
        period += '+'
    if entry.get('post_as_telegram'):
        period += '-'
    return f"{entry['chat_id']}|{entry['hour']:02d}:{entry['minute']:02d}|{period}"


def _utc_now():
    return datetime.now(timezone.utc)


def _utc_str(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_utc(raw):
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def new_leader_doc(run_id):
    now = _utc_str(_utc_now())
    return {'run_id': run_id, 'ready': False,
            'heartbeat_utc': now, 'watch_started_utc': now}


def leader_is_live(doc, now=None):
    """Свежий ли heartbeat (мёртвых лидеров игнорируем)."""
    if not isinstance(doc, dict):
        return False
    hb = _parse_utc(doc.get('heartbeat_utc'))
    if hb is None:
        return False
    now = now or _utc_now()
    return (now - hb).total_seconds() < LEADER_STALE_SEC


def leader_should_yield(mine, remote, now=None):
    """Уступить ли лидерство чужому флагу (чистая логика, тестируется).

    Уступаем только живому ГОТОВОМУ более новому лидеру. Своему run_id,
    мёртвому и ещё стартующему (ready=false) — не уступаем: стартущий
    никого не вытесняет, пока не поднимется. Равные watch_started
    (старт в одну секунду) решает больший run_id — иначе уступят оба
    и дежурство останется без лидера до следующего тика.
    """
    if not isinstance(remote, dict):
        return False
    if remote.get('run_id') == (mine or {}).get('run_id'):
        return False
    if not leader_is_live(remote, now):
        return False
    if not remote.get('ready'):
        return False
    rs = str(remote.get('watch_started_utc') or '')
    ms = str((mine or {}).get('watch_started_utc') or '')
    if rs != ms:
        return rs >= ms
    return str(remote.get('run_id') or '') > str((mine or {}).get('run_id') or '')


def startup_should_yield(mine, remote, now=None):
    """Уступить ли подъём конкуренту ДО подключения Telegram.

    Чистая логика, тестируется. От leader_should_yield отличается одним:
    готовность НЕ требуется — стартующая заявка (ready=false, но свежий
    heartbeat) тоже конкурент. Порядок тот же («новее побеждает»:
    watch_started_utc, при равенстве — больший run_id), поэтому все
    одновременно стартующие выбирают одного победителя и подключается
    ровно один. Протухший/retiring/чужой-флаг-отсутствует — не конкурент.
    """
    if not isinstance(remote, dict):
        return False
    if remote.get('run_id') == (mine or {}).get('run_id'):
        return False
    if remote.get('retiring'):
        return False
    if not leader_is_live(remote, now):
        return False
    rs = str(remote.get('watch_started_utc') or '')
    ms = str((mine or {}).get('watch_started_utc') or '')
    if rs != ms:
        return rs >= ms
    return str(remote.get('run_id') or '') > str((mine or {}).get('run_id') or '')


def duty_gap_info(last_hb_utc, now=None, threshold_sec=GAP_WARN_SEC):
    """Самодиагностика пропусков: (gap_sec|None, warn: bool).

    last_hb_utc — последний чужой heartbeat (ISO/None/мусор). Возвращает
    зазор в секундах и флаг варнинга (строго больше порога). Базы нет,
    мусор, зазор в будущем/отрицательный — (None, False): молчим.
    """
    hb = _parse_utc(last_hb_utc)
    if hb is None:
        return None, False
    now = now or _utc_now()
    gap = (now - hb).total_seconds()
    if gap <= 0:
        return None, False
    return int(gap), gap > threshold_sec


def format_gap_warning(gap_sec, last_hb_iso):
    """Короткий текст варнинга о пропуске: две строки, время — МСК.

    Чистая логика, тестируется. Мусор на входе — сырая строка как есть.
    """
    mins = gap_sec // 60
    hb = _parse_utc(last_hb_iso)
    stamp = hb.astimezone(MSK).strftime('%Y-%m-%d %H:%M:%S') if hb else last_hb_iso
    return f"⚠️ Дежурство прерывалось на {mins} мин.\nПоследний heartbeat {stamp}"


def format_liveness_text(now=None, next_utc=None):
    """Текст маяка дежурства: время + ожидаемый конец вахты, всё МСК.

    Чистая логика, тестируется. Без next_utc — одна строка (старт лидера,
    конец вахты ещё не посчитан). next_utc — ISO UTC или aware datetime.
    """
    dt = now or _utc_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    lines = [f"heartbeat {dt.astimezone(MSK).strftime('%d.%m %H:%M')}"]
    nxt = _parse_utc(next_utc) if isinstance(next_utc, str) else next_utc
    if nxt is not None:
        if nxt.tzinfo is None:
            nxt = nxt.replace(tzinfo=timezone.utc)
        lines.append(f"next leader: {nxt.astimezone(MSK).strftime('%d.%m %H:%M')}")
    return '\n'.join(lines)


def is_liveness_text(text):
    """Свой ли это маяк (по префиксу). Для inbox безвреден и так:
    parse_chat_command_args вернёт None → 'skip', сообщение не трогаем."""
    return isinstance(text, str) and text.startswith(LIVENESS_PREFIX)


def work_is_wedged(work_doc, leader_doc, now=None, threshold_sec=WORK_STALE_SEC):
    """Завис ли лидер: heartbeat свеж, а прогресса нет дольше порога.

    Чистая логика, тестируется. True — только если маркер есть, принадлежит
    ТЕКУЩЕМУ лидеру и протух. Нет маркера (старый код) / чужой run_id /
    мусор / будущее — False: по отсутствию данных никого не свергаем.
    """
    if not isinstance(work_doc, dict) or not isinstance(leader_doc, dict):
        return False
    if work_doc.get('run_id') != leader_doc.get('run_id'):
        return False
    age = now_or_age(work_doc.get('last_work_utc'), now)
    if age is None:
        return False
    return age > threshold_sec


def now_or_age(raw, now=None):
    """Возраст метки в секундах; мусор/будущее → None."""
    ts = _parse_utc(raw)
    if ts is None:
        return None
    age = ((now or _utc_now()) - ts).total_seconds()
    return age if age > 0 else None


def leader_watch_seconds(watch_remaining, watch_seconds):
    """Сколько секунд ведёт лидер: остаток своего вотча или полный вотч.

    Чистая логика, тестируется. Свежий лидер (remaining=None) берёт полный
    вотч; promoted standby наследует остаток собственного дедлайна (сессия 13):
    иначе свежий полный вотч переживает джоб и ротация идёт через килл.
    Остаток ≤0 — сразу retiring (но через одну полезную итерацию: цикл
    проверяет дедлайн после inbox+due, а не до).
    """
    if watch_remaining is None:
        return watch_seconds
    return max(0.0, watch_remaining)


def standby_should_promote(remote, consec_stale_reads, now=None,
                           required=PROMOTE_CONFIRM_READS):
    """Пора ли standby забирать лидерство (чистая логика, тестируется).

    Да — если флага нет вообще, лидер объявил retiring (уходит на дедлайне)
    или heartbeat протух подряд `required` чтений (защита от одиночного
    сбоя сети: один протухший GET ещё не смерть).
    """
    if not isinstance(remote, dict):
        return True
    if remote.get('retiring'):
        return True
    if not leader_is_live(remote, now):
        return consec_stale_reads >= required
    return False


def merge_completed(local_completed, remote_completed):
    """Объединение dedup-карт: побеждает свежая дата (строки ISO сравнимы)."""
    merged = dict(remote_completed or {})
    for k, v in (local_completed or {}).items():
        if k not in merged or str(v) >= str(merged[k]):
            merged[k] = v
    return merged


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def merge_counters(local_counters, remote_counters):
    """Объединение счётчиков {key: {'n': int, ...}}: побеждает большее n.

    Монотонность важна для pull-merge перед финальным save: запись поверх
    свежей ветки обязана быть надмножеством, иначе Persist затёр бы прогресс
    лидера (баг «молчаливый standby перетирает state»).
    """
    merged = {k: dict(v) if isinstance(v, dict) else {'n': v}
              for k, v in (remote_counters or {}).items()}
    for k, v in (local_counters or {}).items():
        v = dict(v) if isinstance(v, dict) else {'n': v}
        cur = merged.get(k)
        cur_n = cur.get('n', 0) if isinstance(cur, dict) else 0
        try:
            new_n = int(v.get('n', 0))
        except (TypeError, ValueError):
            new_n = 0
        if k not in merged or new_n >= cur_n:
            merged[k] = v
    return merged


def merge_key_cursors(local_cursors, remote_cursors):
    """max по каждому провайдеру — монотонность ротации ключей шлюзов.

    Как у google_key_cursor: гонка двух лидеров не должна откатывать
    счётчик, иначе сухие ключи долбятся по второму кругу.
    """
    merged = {}
    for source in (remote_cursors, local_cursors):
        if not isinstance(source, dict):
            continue
        for provider, value in source.items():
            try:
                v = int(value)
            except (TypeError, ValueError):
                continue
            if v >= 0 and v > merged.get(provider, -1):
                merged[provider] = v
    return merged


def merge_states(local, remote):
    """Union двух state-словарей в пользу свежих/больших значений (pure)."""
    merged = dict(local or {})
    remote = remote or {}
    merged['completed'] = merge_completed(_as_dict((local or {}).get('completed')),
                                          _as_dict(remote.get('completed')))
    merged['inbox_attempts'] = merge_counters(_as_dict((local or {}).get('inbox_attempts')),
                                              _as_dict(remote.get('inbox_attempts')))
    merged['due_fails'] = merge_counters(_as_dict((local or {}).get('due_fails')),
                                         _as_dict(remote.get('due_fails')))
    if str(remote.get('last_run_utc') or '') > str(merged.get('last_run_utc') or ''):
        merged['last_run_utc'] = remote['last_run_utc']
    # Курсор ротации ключей: побеждает большее значение (иначе гонка двух
    # лидеров откатывала бы счётчик и ключи ходили бы по кругу повторно).
    try:
        merged['google_key_cursor'] = max(int(merged.get('google_key_cursor', 0) or 0),
                                         int(remote.get('google_key_cursor', 0) or 0))
    except (TypeError, ValueError):
        pass
    llm_cursors = merge_key_cursors(_as_dict((local or {}).get(LLM_KEY_CURSOR_STATE_FIELD)),
                                   _as_dict(remote.get(LLM_KEY_CURSOR_STATE_FIELD)))
    if llm_cursors:
        merged[LLM_KEY_CURSOR_STATE_FIELD] = llm_cursors
    return merged


def due_max_tasks(iteration, drain_all=False):
    """Сколько due-задач брать за итерацию дежурного цикла.

    По умолчанию MAX_DUE_PER_ITERATION=1: догон расписания не должен хоронить
    inbox (инцидент 4). Ручной старт с --drain-all берёт в ПЕРВОЙ итерации всё
    накопившееся — это осознанный догон по требованию владельца (ручной режим
    дежурства: между прогонами слоты копятся сутками). Шторма тут нет по
    построению: compute_due отдаёт на ключ ровно одно наступление (последнее),
    то есть потолок — число строк SCHEDULE.txt. Со второй итерации кап
    возвращается: дальше идёт обычное дежурство, а не догон.
    """
    if drain_all and iteration == 1:
        return None
    return MAX_DUE_PER_ITERATION


def compute_due(entries, now_msk_naive, completed=None):
    """Возвращает [(entry, occurrence_naive_msk, date_key)] для необработанных.

    now_msk_naive — текущее время МСК (naive). occurrence — последнее
    наступление HH:MM не позже now; date_key — его МСК-дата.
    Слот due, если в completed нет отметки именно за эту дату наступления.
    Глобального окна/лага НЕТ осознанно: опоздание на 5 часов или сутки
    всё равно догоняется одним разом (период считается на момент
    выполнения, повторный прогон свежих данных безвреден). Больше одного
    наступления на ключ за ран не бывает — «шторма повторов» нет.
    """
    now = now_msk_naive.replace(second=0, microsecond=0)
    completed = completed or {}
    due = []
    for entry in entries:
        slot = now.replace(hour=entry['hour'], minute=entry['minute'])
        occurrence = slot if slot <= now else slot - timedelta(days=1)
        date_key = occurrence.strftime('%Y-%m-%d')
        if completed.get(task_key(entry)) != date_key:
            due.append((entry, occurrence, date_key))
    return due


def due_fail_record(due_fails, key, now=None):
    """Записать провал due-ключа; вернуть обновлённую запись {n, first_utc, last_utc}.

    Возобновляемый скип (сессия 22): окно DUE_FAIL_SKIP_SEC от последнего
    провала истекло — начинаем новый эпизод (n=1, свежий first_utc), иначе
    серия продолжается (n+1, first_utc kept, last_utc=now). Без этого first_utc
    замерзал навсегда и после первого окна повторы шли каждые ~8 мин
    до упора (ночь 05→06.10: 46 провалов). Чистая логика, тестируется.
    """
    now = now or _utc_now()
    rec = (due_fails or {}).get(key)
    if not isinstance(rec, dict):
        rec = {}
    last = _parse_utc(rec.get('last_utc') or rec.get('first_utc'))
    if last is None or (now - last).total_seconds() >= DUE_FAIL_SKIP_SEC:
        stamp = _utc_str(now)
        return {'n': 1, 'first_utc': stamp, 'last_utc': stamp}
    try:
        n = int(rec.get('n', 0)) + 1
    except (TypeError, ValueError):
        n = 1
    return {'n': n, 'first_utc': rec.get('first_utc'), 'last_utc': _utc_str(now)}


def due_skip_info(due_fails, key, now=None):
    """Пропустить ли due-ключ: 3+ подряд провалов и не прошло 10 мин с последнего.

    Окно меряется от last_utc (fallback на first_utc для старых записей) —
    пара к due_fail_record: каждый новый эпизод снова даёт 3 попытки + 10 мин
    тишины вместо повторов каждые ~8 мин. Без этого постоянно падающий чат
    жёг бы Gemini каждые 30 сек весь 5-часовой ран. Успех сбрасывает счётчик
    (см. run_due_once). Чистая логика.
    """
    rec = (due_fails or {}).get(key)
    if not isinstance(rec, dict):
        return False
    try:
        n = int(rec.get('n', 0))
    except (TypeError, ValueError):
        return False
    if n < DUE_FAIL_THRESHOLD:
        return False
    last = _parse_utc(rec.get('last_utc') or rec.get('first_utc'))
    if last is None:
        return False
    now = now or _utc_now()
    return (now - last).total_seconds() < DUE_FAIL_SKIP_SEC
