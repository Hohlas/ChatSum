"""Модульные тесты чистой логики run_once.py (без сети/Telegram).

Запуск из корня репо:
  ./venv/bin/python tests/test_run_once.py
"""

import asyncio
import json
import os
import re
import sys
from datetime import datetime, timedelta

from telegraph.exceptions import TelegraphException
from telegraph.utils import html_to_nodes

# Тест живёт в tests/, а main.py/run_once.py — в корне репо.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Тесты пишут временные файлы в /tmp/opencode (save_state без makedirs);
# на чистом раннере каталога нет — создаём заранее.
os.makedirs('/tmp/opencode', exist_ok=True)

# main.py на верхнем уровне создаёт TelegramClient, которому нужен
# текущий event loop (Telethon). Обеспечиваем его до импорта.
try:
    asyncio.get_running_loop()
except RuntimeError:
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

import run_once  # noqa: E402
import main as bot  # noqa: E402
import chatsum.analysis as analysis_mod  # noqa: E402
# Owning modules of the monkeypatch seams: internal callers resolve these
# through their module, so tests patch the module that defines them.
import chatsum.duty_core as duty_core  # noqa: E402
import chatsum.duty_github as duty_github  # noqa: E402
import chatsum.duty_liveness as duty_liveness  # noqa: E402
import chatsum.duty_due as duty_due  # noqa: E402
import chatsum.duty_leader as duty_leader  # noqa: E402

# Step 4b/4c: all mutable state (LLM + runtime/config) lives on a ChatSumBot
# instance; module-level pure helpers stay on `bot`.
APP = bot.ChatSumBot.from_env()


def _state_get(name):
    # Every snapshotted name is instance state after step 4c (LLM + config).
    return getattr(APP, name)


def _state_set(name, value):
    setattr(APP, name, value)

FAILURES = []


def check(name, cond, detail=''):
    if cond:
        print(f"PASS: {name}")
    else:
        print(f"FAIL: {name} {detail}")
        FAILURES.append(name)


def make_entries(now, mins_back):
    t = now - timedelta(minutes=mins_back)
    return [{
        'chat_id': -100,
        'hour': t.hour, 'minute': t.minute,
        'period': '1d', 'post_to_source': False, 'post_as_telegram': False,
    }]


def main():
    now = datetime(2026, 10, 2, 6, 52)

    # Per-key метка: слот due, если нет отметки за дату наступления
    due = run_once.compute_due(make_entries(now, 3), now, {})
    check('per-key: слот без отметки — due', len(due) == 1, due)

    # Отметка за сегодняшнюю дату наступления — skip
    e = make_entries(now, 3)[0]
    key = run_once.task_key(e)
    due = run_once.compute_due([e], now, {key: '2026-10-02'})
    check('per-key: слот с отметкой — skip', len(due) == 0, due)

    # Дыра 5 часов: слот now-300min без отметки — всё равно due (догон)
    due = run_once.compute_due(make_entries(now, 300), now, {})
    check('per-key: слот 5-часовой давности — due', len(due) == 1, due)

    # Свежий last_run при НЕвыполненном слоте — всё равно due (дыра 2 закрыта:
    # глобального окна больше нет, решает только персональная метка)
    due = run_once.compute_due(make_entries(now, 300), now, {'other|00:00|1d': '2026-10-02'})
    check('per-key: чужой прогресс не гасит слот', len(due) == 1, due)

    # Полночь МСК: слот 23:58 пред. суток, now=00:03 — ровно 1 срабатывание
    entries = [{
        'chat_id': -100, 'hour': 23, 'minute': 58,
        'period': '1d', 'post_to_source': False, 'post_as_telegram': False,
    }]
    now_mid = datetime(2026, 10, 2, 0, 3)
    due = run_once.compute_due(entries, now_mid, {})
    check('полночь: ровно 1 срабатывание', len(due) == 1, due)
    if due:
        _, occ, dk = due[0]
        check('полночь: date_key = МСК-дата наступления (пред. сутки)',
              dk == '2026-10-01', f'occ={occ} dk={dk}')
    # Ключи заданий из SCHEDULE.txt
    sched = bot.load_schedule(APP.SCHEDULE_FILE)
    keys = {run_once.task_key(e) for e in sched}
    check('SCHEDULE: ключи уникальны', len(keys) == len(sched), keys)

    # state: roundtrip, prune
    path = '/tmp/opencode/test_state.json'
    if os.path.exists(path):
        os.remove(path)
    run_once.save_state(path, {'last_run_utc': None, 'completed': {'k': '2026-10-02'}})
    s = duty_core.load_state(path)
    check('state: roundtrip', s['completed'] == {'k': '2026-10-02'}, s)

    old = (datetime.now(run_once.MSK).date() - timedelta(days=4)).isoformat()
    today = datetime.now(run_once.MSK).date().isoformat()
    run_once.save_state(path, {'last_run_utc': None, 'completed': {'a': old, 'b': today}})
    s2 = duty_core.load_state(path)
    run_once.prune_state(s2)
    check('state: prune удаляет старые (3 суток)',
          'a' not in s2['completed'] and s2['completed'].get('b') == today,
          s2['completed'])

    boundary = (datetime.now(run_once.MSK).date() - timedelta(days=3)).isoformat()
    run_once.save_state(path, {'last_run_utc': None, 'completed': {'edge': boundary}})
    s3 = duty_core.load_state(path)
    run_once.prune_state(s3)
    check('state: prune сохраняет ровно 3 суток (порог включён)',
          s3['completed'].get('edge') == boundary,
          s3['completed'])

    test_parser()
    test_bundle_keys()
    test_extract_link()
    test_watch_args()
    test_inbox_no_poison()
    test_msg_topic_id()
    test_inbox_v2_flows()
    test_inbox_retry_flow()
    test_sched_flows()
    test_key_cursor()
    test_503_holds_key()
    test_connection_error_retries()
    test_openrouter_nemotron_profile()
    test_openrouter_free_profiles()
    test_empty_effort_key_resets_global()
    test_gemini_38_flash_profile()
    test_empty_model_response_is_error()
    test_none_choices_is_error()
    test_raw_answer_dump_on_json()
    test_refresh_runtime_files()
    test_inbox_start_notice_shows_model()
    test_rotate_advances_cursor()
    test_llm_key_rotation()
    test_duty_gap()
    test_work_wedge()
    test_leader_watch_inherit()
    test_timeout_budget()
    test_gap_warning_format()
    test_liveness()
    test_due_fail_renew()
    test_quota_diag()
    test_server_overload_diag()
    test_api_error_diag()
    test_payment_required_402()
    test_model_display_label()
    test_reasoning_effort_config()
    test_flat_rotation()
    test_gateway_quota_429()
    test_collect_order_and_parents()
    test_handoff()
    test_startup_election()
    test_duty()
    test_heartbeat_loop()
    test_tg_dead_watchdog()
    test_due_cap()
    test_due_drain_on_start()
    test_telegraph_toc()
    test_telegraph_link_stars()
    test_telegraph_part_nav()
    test_telegraph_payload_limit()
    test_html_report_spoilers()
    test_dedupe_topics()
    test_rank_topics_by_importance()
    test_chunk_rebalance()
    test_chunk_redrive()
    test_resume_cache()
    test_resume_messages()
    test_analysis_retried_loop()
    test_notify_progress()
    test_big_volume_warning_first_attempt_only()
    test_run_analysis_reuses_passed_topic()
    test_reply_topic_id()
    test_topic_command_re()
    test_topic_command_public_re()
    test_sender_is_results_admin()
    test_safe_delete_event()
    test_topic_command_context()
    test_topic_command_routing()
    test_topic_schedule_helpers()
    test_topic_dispatch()
    test_topic_command_incoming()
    test_topic_model_command()
    test_model_choice_commands()
    test_model_command_flow()

    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED: {FAILURES}")
        return 1
    print("\nALL TESTS PASSED")
    return 0


def test_parser():
    p = bot.parse_chat_command_args
    r = p('sum100')
    check('parse sum100: limit', r is not None and r['limit'] == 100 and r['use_ai'] is True, r)
    r = p('sum 100-800')
    check('parse sum 100-800: range', r is not None and (r['range_start'], r['range_end']) == (100, 800), r)
    r = p('sum12h')
    check('parse sum12h: hours', r is not None and r['hours'] == 12, r)
    r = p('sum1d')
    check('parse sum1d: days', r is not None and r['days'] == 1 and r['use_ai'] is True, r)
    r = p('copy1d')
    check('parse copy1d: use_ai=False', r is not None and r['days'] == 1 and r['use_ai'] is False, r)
    r = p('sum1d+')
    check('parse sum1d+: post_to_source', r is not None and r['post_to_source'] is True, r)
    r = p('sum1d-')
    check('parse sum1d-: post_as_telegram', r is not None and r['post_as_telegram'] is True, r)
    r = p('sum')
    check('parse bare sum: default 24h', r is not None and r['hours'] == 24 and r['use_ai'] is True, r)
    r = p('copy')
    check('parse bare copy: default 24h, no AI', r is not None and r['hours'] == 24 and r['use_ai'] is False, r)
    r = p('/sum 2d-3d')
    check('parse /sum 2d-3d: time_range',
          r is not None and str(r['time_range_start']) == '2 days, 0:00:00'
          and str(r['time_range_end']) == '3 days, 0:00:00', r)
    r = p('/sum 3-5d')
    check('parse /sum 3-5d: time_range',
          r is not None and str(r['time_range_start']) == '3 days, 0:00:00'
          and str(r['time_range_end']) == '5 days, 0:00:00', r)
    r = p('/sum 1d 6h')
    check('parse /sum 1d 6h: multi', r is not None and r['days'] == 1 and r['hours'] == 6, r)
    r = p('SUM 100')
    check('parse case-insensitive', r is not None and r['limit'] == 100, r)
    check('parse non-command -> None', p('hello world') is None, p('hello world'))
    check('parse empty -> None', p('   ') is None)
    # Слова с префиксом sum/copy — не команды (граница слова после склейки)
    for txt in ['summary', 'summer', 'copies', 'copycat', '/summary', '/summer job']:
        check(f'parse word {txt!r} -> None', p(txt) is None, p(txt))
    r = p('sum+')
    check('parse sum+: default + post_to_source',
          r is not None and r['hours'] == 24 and r['post_to_source'] is True, r)
    r = p('sum50 t.me/NodesGuru')
    check('parse sum50 + link: limit держится',
          r is not None and r['limit'] == 50 and r['use_ai'] is True, r)
    check('parse sum-up 100 -> None (не команда)', p('sum-up 100') is None, p('sum-up 100'))
    # VPS-эквивалентность: те же строки со слэшем дают те же результаты
    for txt in ['sum100', 'sum 100-800', 'sum12h', 'copy1d', 'sum1d+', 'sum', 'copy 50']:
        a, b = p(txt), p('/' + txt)
        check(f'parse slash-parity {txt!r}', a == b, (a, b))


def test_bundle_keys():
    """Сводный GOOGLE_API_KEYS: любое число ключей, разделители , ; пробел \n,
    порядок primary → indexed(численно) → bundle, дубликаты режутся."""
    saved = dict(os.environ)
    try:
        for k in list(os.environ):
            if k == 'GOOGLE_API_KEY' or k == 'GOOGLE_API_KEYS' \
                    or re.fullmatch(r'GOOGLE_API_KEY\d+', k):
                del os.environ[k]
        os.environ['GOOGLE_API_KEY'] = 'primary'
        os.environ['GOOGLE_API_KEY10'] = 'k10'
        os.environ['GOOGLE_API_KEY2'] = 'k2'
        os.environ['GOOGLE_API_KEYS'] = 'b1,b2\nb3 ; b1'
        keys = bot.load_google_api_keys()
        check('bundle: порядок + дедуп',
              keys == ['primary', 'k2', 'k10', 'b1', 'b2', 'b3'], keys)
        os.environ['GOOGLE_API_KEYS'] = '  ,, \n '
        keys2 = bot.load_google_api_keys()
        check('bundle: пустой bundle игнорируется',
              keys2 == ['primary', 'k2', 'k10'], keys2)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_extract_link():
    e = run_once.extract_chat_link
    check('link full url', e('sum20 https://t.me/NodesGuru') == ('username', 'NodesGuru'),
          e('sum20 https://t.me/NodesGuru'))
    check('link bare t.me', e('sum t.me/NodesGuru') == ('username', 'NodesGuru'),
          e('sum t.me/NodesGuru'))
    check('link @', e('copy1d @NodesGuru') == ('username', 'NodesGuru'),
          e('copy1d @NodesGuru'))
    check('link c/ with msgid',
          e('sum50 https://t.me/c/1892263845/899001') == ('internal', -1001892263845),
          e('sum50 https://t.me/c/1892263845/899001'))
    check('link c/ with thread',
          e('sum https://t.me/c/1892263845/1?thread=5') == ('internal', -1001892263845),
          e('sum https://t.me/c/1892263845/1?thread=5'))
    check('link joinchat ignored', e('sum https://t.me/joinchat/AAAAbbbb') is None,
          e('sum https://t.me/joinchat/AAAAbbbb'))
    check('link plus ignored', e('sum https://t.me/+AbCdEfGh') is None,
          e('sum https://t.me/+AbCdEfGh'))
    check('link bare word ignored', e('sum hello') is None, e('sum hello'))
    check('link no link', e('sum50') is None, e('sum50'))
    check('link empty', e('') is None, e(''))


def test_watch_args():
    a = run_once.parse_args(['--watch'])
    check('watch defaults', a.watch and a.watch_seconds == 7200 and a.poll_interval == 30, a)
    a = run_once.parse_args(['--watch', '--watch-seconds', '120', '--poll-interval', '10'])
    check('watch custom', a.watch_seconds == 120 and a.poll_interval == 10, a)


def test_inbox_no_poison():
    """Битое 'sum abh' и слово 'summer' не отравляют опрос: валидная
    команда со ссылкой в том же батче выполняется и удаляется."""
    class FakeMsg:
        def __init__(self, id, text):
            self.id = id
            self.text = text
            self.reply_to = None  # General: заголовка ответа нет

    class FakeEntity:
        title = 'SrcChat'

    class FakeClient:
        def __init__(self, msgs):
            self.msgs = msgs
            self.deleted = []

        async def iter_messages(self, dest, limit=None, min_id=None, offset_id=0):
            msgs = self.msgs
            if min_id is not None:
                msgs = [m for m in msgs if m.id > min_id]
            if offset_id:
                msgs = [m for m in msgs if m.id < offset_id]
            if limit is not None:
                msgs = msgs[-int(limit):]
            for m in msgs:
                yield m

        async def get_messages(self, dest, ids=None):
            want = ids if isinstance(ids, (list, tuple)) else [ids]
            found = [m for m in self.msgs if m.id in want]
            if isinstance(ids, (list, tuple)):
                return found
            return found[0] if found else None

        async def get_entity(self, peer_id):
            return FakeEntity()

        async def send_message(self, dest, text, reply_to=None):
            return None

        async def delete_messages(self, dest, ids):
            self.deleted.extend(ids)

    class FakeMain:
        RESULTS_DESTINATION = 'test-inbox'
        parse_chat_command_args = staticmethod(bot.parse_chat_command_args)

        def __init__(self, client):
            self.telegram_client = client
            self.ran = []

        async def get_or_create_topic(self, name):
            return 1

        async def run_analysis(self, **kw):
            self.ran.append(kw)
            return True

    msgs = [
        FakeMsg(1, 'hello'),
        FakeMsg(2, 'sum abh'),
        FakeMsg(3, 'summer'),
        FakeMsg(4, 'sum10 t.me/c/1892263845/50'),
    ]
    client = FakeClient(msgs)
    fake = FakeMain(client)
    new_last_seen, failed = asyncio.get_event_loop().run_until_complete(
        run_once.poll_inbox_once(fake, None, run_once.new_inbox_mem()))
    check('inbox poison: batch consumed', new_last_seen == 4 and failed == 0,
          (new_last_seen, failed))
    check('inbox poison: only valid cmd ran',
          len(fake.ran) == 1 and fake.ran[0]['limit'] == 10 and fake.ran[0]['use_ai'] is True
          and fake.ran[0]['chat_id'] == -1001892263845,
          fake.ran)
    check('inbox poison: only valid cmd deleted', client.deleted == [4], client.deleted)


def _make_inbox_fakes(run_ok=True):
    """Честные фейки inbox (видимость/атрибуты как в проде):

    - iter_messages отдаёт сообщения ВСЕХ топиков (прод: так и есть);
    - заголовок ответа — reply_to (forum_topic/reply_to_msg_id/reply_to_top_id),
      атрибута reply_to_top_id у сообщения НЕТ (как у продового Telethon);
    - GetForumTopics — через вызов клиента;
    - send_message пишет в client.sent для проверки диагностики.
    """
    from types import SimpleNamespace

    class FakeMsg:
        def __init__(self, id, text, top=None, reply_top=None):
            self.id = id
            self.text = text
            # top=7 → сообщение в топике 7; reply_top=7 → ответ НЕ на корень
            # внутри топика 7 (reply_to_msg_id указывает на другое сообщение)
            if top or reply_top:
                self.reply_to = SimpleNamespace(
                    forum_topic=True, reply_to_msg_id=top, reply_to_top_id=reply_top)
            else:
                self.reply_to = None

    class FakeEntity:
        def __init__(self, title):
            self.title = title

    class FakeClient:
        def __init__(self):
            self.msgs = []      # все сообщения канала (iter_messages)
            self.topics = []    # (topic_id, title) — GetForumTopics
            self.deleted = []
            self.sent = []      # (dest, text, reply_to)

        async def __call__(self, request):
            # GetForumTopicsRequest → объект с .topics (id/title)
            return SimpleNamespace(topics=[
                SimpleNamespace(id=tid, title=title)
                for tid, title in self.topics])

        async def iter_messages(self, dest, limit=None, min_id=None, offset_id=0):
            msgs = sorted(self.msgs, key=lambda m: m.id)
            if min_id is not None:
                msgs = [m for m in msgs if m.id > min_id]
            if offset_id:
                msgs = [m for m in msgs if m.id < offset_id]
            if limit is not None:
                msgs = msgs[-int(limit):]
            for m in msgs:
                yield m

        async def get_messages(self, dest, ids=None):
            # Как продовый Telethon: скалярный ids → сообщение или None
            if ids is None:
                return list(self.msgs)
            want = ids if isinstance(ids, (list, tuple)) else [ids]
            found = [m for m in self.msgs if m.id in want]
            if isinstance(ids, (list, tuple)):
                return found
            return found[0] if found else None

        async def get_entity(self, peer):
            return FakeEntity({-1001892263845: 'LinkChat',
                               -100111: 'PairChat'}.get(peer, f'чат {peer}'))

        async def send_message(self, dest, text, reply_to=None):
            self.sent.append((dest, text, reply_to))
            return None

        async def delete_messages(self, dest, ids):
            self.deleted.extend(ids)

    class FakeMain:
        RESULTS_DESTINATION = 'test-inbox'
        parse_chat_command_args = staticmethod(bot.parse_chat_command_args)
        load_schedule = staticmethod(bot.load_schedule)
        save_schedule = staticmethod(bot.save_schedule)
        schedule_period_from_parsed = staticmethod(bot.schedule_period_from_parsed)
        schedule_free_slot = staticmethod(bot.schedule_free_slot)
        _parse_suffixes = staticmethod(bot._parse_suffixes)

        def __init__(self, client, run_ok=True, sched_path=None):
            self.telegram_client = client
            self.ran = []
            self.run_ok = run_ok
            self.SCHEDULE_FILE = sched_path or '/tmp/opencode/test_sched.txt'

        async def get_or_create_topic(self, name):
            return 1

        async def run_analysis(self, **kw):
            self.ran.append(kw)
            return self.run_ok

        async def schedule_listing_text(self):
            return f"LISTING({len(bot.load_schedule(self.SCHEDULE_FILE))})"

    client = FakeClient()
    return FakeMsg, client, FakeMain(client, run_ok=run_ok)


def test_msg_topic_id():
    """msg_topic_id читает заголовок reply_to (у продового Message нет
    атрибута reply_to_top_id — это и убивало топик-команды)."""
    from types import SimpleNamespace as NS

    class M:
        pass

    m = M()
    m.reply_to = None
    check('topic: нет reply_to → None', run_once.msg_topic_id(m) is None)
    m.reply_to = NS(forum_topic=True, reply_to_msg_id=7, reply_to_top_id=None)
    check('topic: корень топика → reply_to_msg_id', run_once.msg_topic_id(m) == 7,
          run_once.msg_topic_id(m))
    m.reply_to = NS(forum_topic=True, reply_to_msg_id=999, reply_to_top_id=7)
    check('topic: ответ не на корень → reply_to_top_id',
          run_once.msg_topic_id(m) == 7, run_once.msg_topic_id(m))
    m.reply_to = NS(forum_topic=False, reply_to_msg_id=7, reply_to_top_id=None)
    check('topic: forum_topic=False → None', run_once.msg_topic_id(m) is None)
    # Честность против прода: у Telethon.Message действительно нет поля
    from telethon.tl.custom.message import Message
    check('topic: у продового Message нет reply_to_top_id',
          not hasattr(Message, 'reply_to_top_id'))


def test_inbox_v2_flows():
    """v2: ссылка в General и sum прямо в топике (включая ответ не на корень)
    выполняются и удаляются; неизвестный топик/вне топика — провал:
    удаление + диагностика с текстом команды."""
    import io
    import contextlib
    FakeMsg, client, fake = _make_inbox_fakes()
    client.msgs = [
        FakeMsg(10, 'sum20 https://t.me/c/1892263845/50'),
        FakeMsg(11, 'sum10', top=7),              # sum прямо в топике 7
        FakeMsg(12, 'sum5', top=9),               # топик есть, чата нет
        FakeMsg(13, 'sum5'),                      # General без ссылки
        FakeMsg(14, 'sum5', top=4033),            # ответ ВНУТРИ General (не топик)
        FakeMsg(15, 'sum5', top=999, reply_top=7),  # ответ не на корень топика 7
        FakeMsg(16, 'sum7 PairChat'),               # General: чат по названию
    ]
    mem = run_once.new_inbox_mem()
    # Предзаполняем кэши (fetch_* — тонкие обёртки Telethon, их гоняет E2E).
    mem['topics'] = {7: 'PairChat', 9: 'Mystery'}
    mem['dialogs'] = {'PairChat': -100111}
    loop = asyncio.get_event_loop()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ls, failed = loop.run_until_complete(run_once.poll_inbox_once(fake, None, mem))
    out = buf.getvalue()
    check('v2: batch consumed', ls == 16 and failed == 3, (ls, failed))
    check('v2: ссылка + 2 топик-команды + имя выполнены', len(fake.ran) == 4, fake.ran)
    by_chat = {kw['chat_id']: kw for kw in fake.ran}
    check('v2: ссылка даёт лимит+чат',
          by_chat.get(-1001892263845, {}).get('limit') == 20, by_chat)
    pair_limits = [kw['limit'] for kw in fake.ran if kw['chat_id'] == -100111]
    check('v2: сум в топике и по названию → чат из диалогов (10, 5, 7)',
          pair_limits == [10, 5, 7], pair_limits)
    check('v2: удалены все командные (успех и провал)',
          client.deleted == [10, 11, 12, 13, 14, 15, 16], client.deleted)
    check('v2: неизвестный топик залогирован',
          out.count('топик 9 не сопоставлен') == 1, out)
    check('v2: вне топика залогировано (13 и 14)',
          out.count('без ссылки') == 2, out)
    # Диагностика: msg12 → топик 9; msg13/14 → General; везде текст команды
    diag12 = [t for (_d, t, r) in client.sent if r == 9 and 'не сопоставлен' in t]
    diag_gen = [t for (_d, t, r) in client.sent
                if r is None and 'не нашёл чат' in t]
    check('v2: диагностика нерезолвленного топика', len(diag12) == 1, client.sent)
    check('v2: диагностика вне топика (13 и 14)', len(diag_gen) == 2, client.sent)
    check('v2: диагностика несёт текст команды',
          diag12 and "Команда: 'sum5'" in diag12[0], diag12)
    check('v2: диагностика говорит про удаление',
          diag12 and 'повтора не будет' in diag12[0], diag12)

    # _log_once: повторный прогон тех же причин — молчит.
    mem2 = run_once.new_inbox_mem()
    mem2['topics'] = {9: 'Mystery'}
    mem2['dialogs'] = {}
    run_once._log_once(mem2, 'topic:9', 'LINE')
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        run_once._log_once(mem2, 'topic:9', 'LINE')
    check('v2: повторный лог подавлен', buf2.getvalue() == '', buf2.getvalue())


def test_inbox_retry_flow():
    """Провал анализа со state: команда живёт до 5 попыток и перечитывается
    уже следующим опросом (last_seen откатывается); успех/исчерпание — удаление."""
    FakeMsg, client, fake = _make_inbox_fakes(run_ok=False)
    client.msgs = [FakeMsg(10, 'sum20 https://t.me/c/1892263845/50')]
    mem = run_once.new_inbox_mem()
    mem['state'] = {}
    loop = asyncio.get_event_loop()
    with _quiet():
        ls1, f1 = loop.run_until_complete(run_once.poll_inbox_once(fake, None, mem))
    check('retry: 1-й провал — не удалена, не failed',
          client.deleted == [] and f1 == 0, (client.deleted, f1))
    check('retry: last_seen откатан ниже команды', ls1 == 9, ls1)
    check('retry: счётчик попыток 1',
          mem['state'].get('inbox_attempts', {}).get('10', {}).get('n') == 1,
          mem['state'].get('inbox_attempts'))
    with _quiet():
        ls2, f2 = loop.run_until_complete(run_once.poll_inbox_once(fake, ls1, mem))
    check('retry: 2-й опрос перечитал команду (не ждём рестарта)',
          len(fake.ran) == 2 and ls2 == 9 and f2 == 0, (len(fake.ran), ls2, f2))
    fake.run_ok = True
    with _quiet():
        ls3, f3 = loop.run_until_complete(run_once.poll_inbox_once(fake, ls2, mem))
    check('retry: успех с 3-й — удалена, счётчик сброшен, last_seen вперёд',
          client.deleted == [10] and mem['state'].get('inbox_attempts') == {}
          and ls3 == 10 and f3 == 0, (client.deleted, ls3, f3))

    # Исчерпание: 5 провалов подряд → удаление + failed
    FakeMsg2, client2, fake2 = _make_inbox_fakes(run_ok=False)
    client2.msgs = [FakeMsg2(20, 'sum20 https://t.me/c/1892263845/50')]
    mem2 = run_once.new_inbox_mem()
    mem2['state'] = {}
    ls = f = None
    with _quiet():
        for _ in range(5):
            ls, f = loop.run_until_complete(run_once.poll_inbox_once(fake2, ls, mem2))
    check('retry: после 5 провалов — удалена и failed',
          client2.deleted == [20] and f == 1 and ls == 20, (client2.deleted, f, ls))


def test_sched_flows():
    """Расписание из General: add (сдвиг занятого слота, дубль, git push),
    sch (публикация), unsch (снятие), битые варианты → провал+удаление."""
    import io
    import contextlib
    FakeMsg, client, fake = _make_inbox_fakes()
    fake.SCHEDULE_FILE = '/tmp/opencode/test_sched_flows.txt'
    pushes = []
    saved_push = duty_due.git_push_schedule
    duty_due.git_push_schedule = lambda msg: (pushes.append(msg), True)[1]
    loop = asyncio.get_event_loop()
    try:
        def seed(rows):
            bot.save_schedule(fake.SCHEDULE_FILE, rows)

        def row(cid, h, m, period, plus=False):
            return {'chat_id': cid, 'hour': h, 'minute': m, 'period': period,
                    'post_to_source': plus, 'post_as_telegram': False}

        # add: слот свободен → запись + пуш + удаление + подтверждение со списком
        seed([row(-100111, 6, 0, '1d')])
        client.msgs = [FakeMsg(50, '22:33 sum1d t.me/c/1892263845/50')]
        mem = run_once.new_inbox_mem()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ls, failed = loop.run_until_complete(
                run_once.poll_inbox_once(fake, None, mem))
        entries = bot.load_schedule(fake.SCHEDULE_FILE)
        check('sched: запись добавлена',
              len(entries) == 2 and entries[-1]['chat_id'] == -1001892263845
              and entries[-1]['hour'] == 22 and entries[-1]['minute'] == 33
              and entries[-1]['period'] == '1d', entries)
        check('sched: запушен', len(pushes) == 1, pushes)
        check('sched: команда удалена', client.deleted == [50], client.deleted)
        confirm = [t for (_d, t, _r) in client.sent if '✅' in t]
        check('sched: подтверждение + список',
              len(confirm) == 1 and 'LISTING(2)' in confirm[0], client.sent)

        # занятый слот → +5 минут; сумма-limit-период тоже принимается
        client.msgs = [FakeMsg(51, '22:33 sum20 https://t.me/c/1892263845/50')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run_until_complete(run_once.poll_inbox_once(fake, None, mem))
        entries = bot.load_schedule(fake.SCHEDULE_FILE)
        check('sched: занятый слот сдвинут на +5',
              len(entries) == 3 and entries[-1]['minute'] == 38
              and entries[-1]['period'] == '20', entries)
        confirm = [t for (_d, t, _r) in client.sent if '✅' in t]
        check('sched: сдвиг показан в подтверждении',
              confirm and '22:33→22:38' in confirm[0], confirm)

        # точный дубль → без записи, инфо-сообщение
        n_before = len(bot.load_schedule(fake.SCHEDULE_FILE))
        client.msgs = [FakeMsg(52, '22:38 sum20 t.me/c/1892263845/50')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run_until_complete(run_once.poll_inbox_once(fake, None, mem))
        check('sched: дубль не добавлен',
              len(bot.load_schedule(fake.SCHEDULE_FILE)) == n_before
              and any('уже есть' in t for (_d, t, _r) in client.sent),
              client.sent)
        check('sched: дубль удалён без пуша', 52 in client.deleted,
              client.deleted)

        # sch → публикация списка, команда удалена, без пуша
        n_push = len(pushes)
        client.msgs = [FakeMsg(53, 'sch')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run_until_complete(run_once.poll_inbox_once(fake, None, mem))
        check('sch: список опубликован',
              any('LISTING' in t for (_d, t, _r) in client.sent)
              and 53 in client.deleted and len(pushes) == n_push, client.sent)

        # sch_list (словами VPS-справки) → та же выдача, без пуша
        n_push = len(pushes)
        client.msgs = [FakeMsg(63, 'sch_list'), FakeMsg(64, '/sch_list')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            ls, failed = loop.run_until_complete(
                run_once.poll_inbox_once(fake, None, mem))
        check('sch_list: список опубликован на обе формы',
              sum('LISTING' in t for (_d, t, _r) in client.sent) == 2
              and failed == 0 and len(pushes) == n_push, client.sent)
        check('sch_list: команды удалены',
              63 in client.deleted and 64 in client.deleted, client.deleted)

        # help → справка опубликована, команда удалена, без пуша и без попыток
        n_push = len(pushes)
        client.msgs = [FakeMsg(59, 'help'), FakeMsg(60, '/help')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            ls, failed = loop.run_until_complete(
                run_once.poll_inbox_once(fake, None, mem))
        check('help: справка опубликована на обе формы',
              sum('Справка (дежурный режим)' in t for (_d, t, _r) in client.sent) == 2
              and failed == 0 and len(pushes) == n_push, client.sent)
        check('help: команды удалены',
              59 in client.deleted and 60 in client.deleted, client.deleted)
        check('help: счётчик попыток не тронут',
              mem.get('state', {}).get('inbox_attempts', {}) == {}, mem.get('state'))

        # help в топике → ответ в тот же топик
        client.msgs = [FakeMsg(61, 'help', top=7)]
        client.sent.clear()
        mem['topics'] = {7: 'PairChat'}
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run_until_complete(run_once.poll_inbox_once(fake, None, mem))
        check('help: в топике отвечает в тот же топик',
              any('Справка (дежурный режим)' in t and r == 7
                  for (_d, t, r) in client.sent)
              and 61 in client.deleted, client.sent)

        # 'helper' — не команда: не трогаем
        client.msgs = [FakeMsg(62, 'helper')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run_until_complete(run_once.poll_inbox_once(fake, None, mem))
        check('help: helper — не команда, висит без ответа',
              62 not in client.deleted and client.sent == [], client.sent)

        # unsch по ссылке → чат убран, пуш
        client.msgs = [FakeMsg(54, 'unsch t.me/c/1892263845/50')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            loop.run_until_complete(run_once.poll_inbox_once(fake, None, mem))
        entries = bot.load_schedule(fake.SCHEDULE_FILE)
        check('unsch: чат убран из расписания',
              all(e['chat_id'] != -1001892263845 for e in entries), entries)
        check('unsch: запушен', len(pushes) == n_push + 1, pushes)

        # битые: copy в расписании / без ссылки в General → провал, удалены
        client.msgs = [FakeMsg(55, '22:00 copy1d t.me/c/1892263845/50'),
                       FakeMsg(56, '22:00 sum1d'),
                       FakeMsg(57, '99:00 sum1d t.me/c/1892263845/50')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            ls, failed = loop.run_until_complete(
                run_once.poll_inbox_once(fake, None, mem))
        check('sched: битые → fail и удалены',
              failed == 3 and all(i in client.deleted for i in (55, 56, 57)),
              (failed, client.deleted))

        # git push провалился → откат файла + fail
        duty_due.git_push_schedule = lambda msg: False
        n_before = len(bot.load_schedule(fake.SCHEDULE_FILE))
        client.msgs = [FakeMsg(58, '07:07 sum1d t.me/c/1892263845/50')]
        client.sent.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            ls, failed = loop.run_until_complete(
                run_once.poll_inbox_once(fake, None, mem))
        check('sched: push-fail → откат и fail',
              failed == 1 and 58 in client.deleted
              and len(bot.load_schedule(fake.SCHEDULE_FILE)) == n_before,
              (failed, client.deleted))
    finally:
        duty_due.git_push_schedule = saved_push
        if os.path.exists(fake.SCHEDULE_FILE):
            os.remove(fake.SCHEDULE_FILE)


def test_key_cursor():
    """Курсор ключей: переживает перезапуск через state, мусор → 0."""
    saved = (APP.google_analysis_counter, APP.current_google_key_index,
             list(APP.GOOGLE_API_KEYS), APP.google_client)
    try:
        APP.GOOGLE_API_KEYS = ['a', 'b', 'c']
        APP.google_analysis_counter = 7
        st = {'completed': {}}
        duty_github.store_key_cursor(APP, st)
        check('cursor: записан в state',
              st.get(run_once.KEY_CURSOR_STATE_FIELD) == 7, st)
        APP.google_analysis_counter = 0
        duty_github.restore_key_cursor(APP, st)
        check('cursor: восстановлен', APP.get_google_key_cursor() == 7,
              APP.get_google_key_cursor())
        # Продолжение ротации: 7 % 3 = 1 → ключ 2/3
        APP.select_google_api_key_for_new_analysis()
        check('cursor: следующий выбор — ключ 2/3',
              APP.current_google_key_index == 1, APP.current_google_key_index)
        # Мусор/отрицательное → 0, не падает
        duty_github.restore_key_cursor(APP, {'google_key_cursor': 'xx'})
        check('cursor: мусор → 0', APP.get_google_key_cursor() == 0)
        duty_github.restore_key_cursor(APP, {'google_key_cursor': -5})
        check('cursor: отрицательный → 0', APP.get_google_key_cursor() == 0)
        # main без хелперов (старые фейки) — молча пропускаем
        class NoCursor:
            GOOGLE_API_KEYS = ['x']
        duty_github.restore_key_cursor(NoCursor(), {'google_key_cursor': 5})
        check('cursor: main без хелперов не падает', True)
    finally:
        (APP.google_analysis_counter, APP.current_google_key_index,
         APP.GOOGLE_API_KEYS, APP.google_client) = saved


def test_503_holds_key():
    """503: один запрос, пауза 60с, выход наружу (внутреннего повтора нет,
    поэтому успех в тесте недостижим). Ключ не меняется. 429 — старый путь."""
    saved = (APP.GOOGLE_API_KEYS, APP.current_google_key_index,
             APP.google_analysis_counter, APP.google_client, bot.asyncio.sleep,
             APP.LLM_PROVIDER)
    saved_set_index = APP.set_google_api_key_index
    sleeps = []
    calls = {'n': 0}

    async def fake_sleep(sec):
        sleeps.append(sec)

    class FakeCompletions:
        async def create(self, **kw):
            calls['n'] += 1
            raise Exception(
                "Error code: 503 - high demand, status UNAVAILABLE")

    class FakeClient:
        chat = type('C', (), {'completions': FakeCompletions()})()

    def fake_set_index(idx):
        APP.current_google_key_index = idx % len(APP.GOOGLE_API_KEYS)

    loop = asyncio.get_event_loop()
    try:
        APP.LLM_PROVIDER = 'google'
        APP.GOOGLE_API_KEYS = ['k1', 'k2', 'k3']
        APP.current_google_key_index = 0
        APP.google_analysis_counter = 0
        bot.asyncio.sleep = fake_sleep
        APP.google_client = FakeClient()
        APP.set_google_api_key_index = fake_set_index

        # 503: один запрос, пауза 60, выход наружу — без повтора на ключе
        try:
            with _quiet():
                loop.run_until_complete(APP.execute_gemini_request({}))
            check('503: должен был raise', False)
        except Exception as e:
            check('503: raise после 1 запроса без обхода',
                  '503' in str(e) and APP.current_google_key_index == 0
                  and calls['n'] == 1,
                  (str(e)[:40], APP.current_google_key_index, calls))
        check('503: пауза 60 с, повтора нет', sleeps == [60], sleeps)
    finally:
        (APP.GOOGLE_API_KEYS, APP.current_google_key_index,
         APP.google_analysis_counter, APP.google_client,
         bot.asyncio.sleep, APP.LLM_PROVIDER) = saved
        APP.set_google_api_key_index = saved_set_index


def test_connection_error_retries():
    """Обрыв соединения: повторы 10/20с на том же ключе, затем смена ключа;
    разовый обрыв лечится повтором. Ловля по типу — текст беден."""
    saved = (APP.GOOGLE_API_KEYS, APP.current_google_key_index,
             APP.google_analysis_counter, APP.google_client, bot.asyncio.sleep,
             APP.LLM_PROVIDER)
    saved_set_index = APP.set_google_api_key_index
    sleeps = []
    calls = {'n': 0}
    mode = {'failures_left': 1}

    async def fake_sleep(sec):
        sleeps.append(sec)

    class FakeCompletions:
        async def create(self, **kw):
            calls['n'] += 1
            if mode['failures_left'] > 0:
                mode['failures_left'] -= 1
                raise bot.APIConnectionError(message="Connection error.",
                                             request=None)
            return "OK"

    class FakeClient:
        chat = type('C', (), {'completions': FakeCompletions()})()

    def fake_set_index(idx):
        APP.current_google_key_index = idx % len(APP.GOOGLE_API_KEYS)

    loop = asyncio.get_event_loop()
    try:
        APP.LLM_PROVIDER = 'google'
        APP.GOOGLE_API_KEYS = ['k1', 'k2', 'k3']
        APP.current_google_key_index = 0
        APP.google_analysis_counter = 0
        bot.asyncio.sleep = fake_sleep
        APP.google_client = FakeClient()
        APP.set_google_api_key_index = fake_set_index

        # Разовый обрыв: повтор через 10с лечит, ключ тот же
        with _quiet():
            res = loop.run_until_complete(APP.execute_gemini_request({}))
        check('обрыв: разовый лечится повтором',
              res == "OK" and calls['n'] == 2, (res, calls))
        check('обрыв: пауза 10с, ключ тот же',
              sleeps == [10] and APP.current_google_key_index == 0,
              (sleeps, APP.current_google_key_index))

        # Глухой обрыв: 3 попытки на ключ, смена ключа, в конце raise
        mode['failures_left'] = 10 ** 9
        calls['n'] = 0
        del sleeps[:]
        try:
            with _quiet():
                loop.run_until_complete(APP.execute_gemini_request({}))
            check('обрыв: должен был raise', False)
        except Exception as e:
            check('обрыв: raise после круга',
                  isinstance(e, bot.APIConnectionError) and calls['n'] == 9,
                  (type(e).__name__, calls))
        check('обрыв: паузы 10/20 на ключ + смена ×2',
              sleeps == [10, 20, 10, 20, 10, 20]
              and APP.current_google_key_index == 2,
              (sleeps, APP.current_google_key_index))
    finally:
        (APP.GOOGLE_API_KEYS, APP.current_google_key_index,
         APP.google_analysis_counter, APP.google_client,
         bot.asyncio.sleep, APP.LLM_PROVIDER) = saved
        APP.set_google_api_key_index = saved_set_index


def test_openrouter_nemotron_profile():
    """Nemotron-3-Ultra (:free): окно 1M, выход 65536, чанк 100K;
    503 на одиночном ключе — пауза 3 мин и выход, без ротации Google."""
    saved_provider = APP.LLM_PROVIDER
    saved_or_effort = APP.OPENROUTER_REASONING_EFFORT
    saved_chunk = APP.OPENROUTER_CHUNK_MAX_CHARS
    saved = (APP.openrouter_client, bot.asyncio.sleep)
    sleeps = []
    calls = {'n': 0}

    async def fake_sleep(sec):
        sleeps.append(sec)

    class FakeCompletions:
        async def create(self, **kw):
            calls['n'] += 1
            raise Exception("Error code: 503 - high demand, status UNAVAILABLE")

    class FakeClient:
        chat = type('C', (), {'completions': FakeCompletions()})()

        def with_options(self, **kw):
            return self

    loop = asyncio.get_event_loop()
    try:
        APP.LLM_PROVIDER = 'openrouter'
        APP.OPENROUTER_REASONING_EFFORT = 'low'
        # Профиль, а не файл: значение из MODEL_CONFIG.txt важнее профиля
        # и ломало бы проверку чанка (как у соседних тестов).
        APP.OPENROUTER_CHUNK_MAX_CHARS = ''
        cfg = APP.get_model_generation_config(
            'nvidia/nemotron-3-ultra-550b-a55b:free', provider='openrouter')
        check('nemotron: окно 1M', cfg['context_limit_tokens'] == 1000000,
              cfg['context_limit_tokens'])
        check('nemotron: выход 65536', cfg['output_max_tokens'] == 65536,
              cfg['output_max_tokens'])
        check('nemotron: чанк 100K', cfg['chunk_max_chars'] == 100000,
              cfg['chunk_max_chars'])
        check('nemotron: effort low', cfg['reasoning_effort'] == 'low',
              cfg['reasoning_effort'])
        cfg_paid = APP.get_model_generation_config(
            'nvidia/nemotron-3-ultra-550b-a55b', provider='openrouter')
        check('nemotron платный: окно 512K',
              cfg_paid['context_limit_tokens'] == 512000,
              cfg_paid['context_limit_tokens'])
        check('nemotron платный: выход 16384',
              cfg_paid['output_max_tokens'] == 16384,
              cfg_paid['output_max_tokens'])
        APP.openrouter_client = FakeClient()
        bot.asyncio.sleep = fake_sleep
        try:
            with _quiet():
                loop.run_until_complete(APP.execute_gemini_request({}))
            check('nemotron 503: должен был raise', False)
        except Exception as e:
            check('nemotron 503: raise после 1 запроса',
                  '503' in str(e) and calls['n'] == 1,
                  (str(e)[:40], calls))
        check('nemotron 503: пауза 60 с', sleeps == [60], sleeps)
    finally:
        APP.LLM_PROVIDER = saved_provider
        APP.OPENROUTER_REASONING_EFFORT = saved_or_effort
        APP.OPENROUTER_CHUNK_MAX_CHARS = saved_chunk
        (APP.openrouter_client, bot.asyncio.sleep) = saved


def test_openrouter_free_profiles():
    """Nemotron 3 Super (:free): окно 262144, выход 235929, чанк 100K;
    Gemma 4 31B (:free): окно 262144, выход 32768, чанк 60K (выход tight).
    Значение OPENROUTER_CHUNK_MAX_CHARS из MODEL_CONFIG.txt важнее профиля."""
    saved_provider = APP.LLM_PROVIDER
    saved_effort = APP.OPENROUTER_REASONING_EFFORT
    saved_chunk = APP.OPENROUTER_CHUNK_MAX_CHARS
    try:
        APP.LLM_PROVIDER = 'openrouter'
        APP.OPENROUTER_REASONING_EFFORT = 'low'
        APP.OPENROUTER_CHUNK_MAX_CHARS = ''
        super120 = APP.get_model_generation_config(
            'nvidia/nemotron-3-super-120b-a12b:free', provider='openrouter')
        check('super free: окно 262144',
              super120['context_limit_tokens'] == 262144,
              super120['context_limit_tokens'])
        check('super free: выход 235929',
              super120['output_max_tokens'] == 235929,
              super120['output_max_tokens'])
        check('super free: чанк 100K', super120['chunk_max_chars'] == 100000,
              super120['chunk_max_chars'])
        check('super free: effort low', super120['reasoning_effort'] == 'low',
              super120['reasoning_effort'])
        gemma = APP.get_model_generation_config(
            'google/gemma-4-31b-it:free', provider='openrouter')
        check('gemma free: окно 262144',
              gemma['context_limit_tokens'] == 262144,
              gemma['context_limit_tokens'])
        check('gemma free: выход 32768',
              gemma['output_max_tokens'] == 32768,
              gemma['output_max_tokens'])
        check('gemma free: чанк 60K', gemma['chunk_max_chars'] == 60000,
              gemma['chunk_max_chars'])
        # Файл важнее профиля.
        APP.OPENROUTER_CHUNK_MAX_CHARS = '100000'
        gemma2 = APP.get_model_generation_config(
            'google/gemma-4-31b-it:free', provider='openrouter')
        check('gemma free: файл 100K бьёт профиль 60K',
              gemma2['chunk_max_chars'] == 100000,
              gemma2['chunk_max_chars'])
    finally:
        APP.LLM_PROVIDER = saved_provider
        APP.OPENROUTER_REASONING_EFFORT = saved_effort
        APP.OPENROUTER_CHUNK_MAX_CHARS = saved_chunk


def test_empty_effort_key_resets_global():
    """Пустой KEY= в файле сбрасывает effort в '' (не хранит прошлое чтение)."""
    path = '/tmp/opencode/test_empty_effort_cfg.txt'
    keys = ('LLM_PROVIDER', 'CURRENT_MODEL', 'USE_REASONING', 'USE_HTML_EXPORT',
            'GEMINI_DEFAULT_MODEL', 'GEMINI_REASONING_EFFORT',
            'OPENROUTER_DEFAULT_MODEL', 'OPENROUTER_REASONING_EFFORT',
            'NVIDIA_DEFAULT_MODEL', 'NVIDIA_REASONING_EFFORT')
    snap = {k: _state_get(k) for k in keys}
    try:
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('LLM_PROVIDER=openrouter\n'
                     'OPENROUTER_MODEL=nvidia/nemotron-3-super-120b-a12b:free\n'
                     'OPENROUTER_REASONING_EFFORT=medium\n')
        with _quiet():
            APP.load_model_config(path)
        check('effort: medium читается',
              APP.OPENROUTER_REASONING_EFFORT == 'medium',
              APP.OPENROUTER_REASONING_EFFORT)
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('LLM_PROVIDER=openrouter\n'
                     'OPENROUTER_MODEL=nvidia/nemotron-3-super-120b-a12b:free\n'
                     'OPENROUTER_REASONING_EFFORT=\n')
        with _quiet():
            APP.load_model_config(path)
        check('effort: пустой KEY= сбрасывает в пусто',
              APP.OPENROUTER_REASONING_EFFORT == '',
              repr(APP.OPENROUTER_REASONING_EFFORT))
        cfg = APP.get_model_generation_config(
            'nvidia/nemotron-3-super-120b-a12b:free', provider='openrouter')
        check('effort: пусто → параметр не шлём (None)',
              cfg['reasoning_effort'] is None, cfg['reasoning_effort'])
    finally:
        for k, v in snap.items():
            _state_set(k, v)
        try:
            os.remove(path)
        except OSError:
            pass


def test_gemini_38_flash_profile():
    """gemini-3.8-flash: окно 1M, выход 65536 (официальные доки)."""
    saved_provider = APP.LLM_PROVIDER
    saved_chunk = APP.GEMINI_CHUNK_MAX_CHARS
    try:
        APP.LLM_PROVIDER = 'google'
        cfg = APP.get_model_generation_config('gemini-3.8-flash')
        check('3.8: окно 1M', cfg['context_limit_tokens'] == 1048576,
              cfg['context_limit_tokens'])
        check('3.8: выход 65536', cfg['output_max_tokens'] == 65536,
              cfg['output_max_tokens'])
        # Профиль даёт 100K, но значение из MODEL_CONFIG.txt важнее.
        APP.GEMINI_CHUNK_MAX_CHARS = ''
        cfg2 = APP.get_model_generation_config('gemini-3.8-flash')
        check('3.8: чанк профиля 100K', cfg2['chunk_max_chars'] == 100000,
              cfg2['chunk_max_chars'])
    finally:
        APP.LLM_PROVIDER = saved_provider
        APP.GEMINI_CHUNK_MAX_CHARS = saved_chunk


def test_empty_model_response_is_error():
    """Пустой content (None) чанка — ошибка чанка (добой), а не успех;
    dedupe с None-текстом не падает."""
    from types import SimpleNamespace
    saved_provider = APP.LLM_PROVIDER
    saved_exec = APP.execute_gemini_request
    saved_redrive = APP.CHUNK_REDRIVE_PAUSE_SEC
    saved_delay = APP.CHUNK_DELAY_SECONDS
    loop = asyncio.get_event_loop()
    try:
        APP.LLM_PROVIDER = 'google'
        APP.CHUNK_REDRIVE_PAUSE_SEC = 0
        APP.CHUNK_DELAY_SECONDS = 0

        class FakeResp:
            def __init__(self, text):
                self.choices = [SimpleNamespace(
                    message=SimpleNamespace(content=text))]
                self.usage = SimpleNamespace(prompt_tokens=10,
                                             completion_tokens=5,
                                             total_tokens=15)

        async def empty_then_ok(params, **kw):
            # Чанк 1: запрос + до 3 retry валидации — пусто (n=1..4),
            # чанк 2 — нормальный текст (n=5), добой чанка 1 (n=6) — текст.
            empty_then_ok.n += 1
            if empty_then_ok.n <= 4:
                return FakeResp(None)
            if empty_then_ok.n == 5:
                return FakeResp('💡 **Два**\nтекст\n\n[U2](https://t.me/c/1/2): суть\n')
            return FakeResp('💡 **T**\nтекст\n\n[U](https://t.me/c/1/1): суть\n')
        empty_then_ok.n = 0
        APP.execute_gemini_request = empty_then_ok
        chunks = [([{'message_id': 1, 'sender': 'U',
                     'date': '2026-10-09 10:00:00', 'text': 'hi'}], 1, 1),
                  ([{'message_id': 2, 'sender': 'U2',
                     'date': '2026-10-09 10:01:00', 'text': 'hi2'}], 2, 2)]
        with _quiet():
            combined, usage = loop.run_until_complete(
                APP.create_summary(chunks, '1', model='gemini-3.8-flash'))
        check('пустой ответ: добой досчитал чанк',
              '💡 **T**' in combined and '💡 **Два**' in combined
              and '❌' not in combined,
              combined[:200])

        async def always_empty(params, **kw):
            return FakeResp(None)
        APP.execute_gemini_request = always_empty
        with _quiet():
            combined2, usage2 = loop.run_until_complete(
                APP.create_summary(chunks, '1', model='gemini-3.8-flash'))
        check('пустой ответ: неубиваемая пустота — ошибки чанков, не падение',
              combined2.count('Пустой ответ модели') == 2
              and len(usage2['errors']) == 2,
              (combined2[:200], usage2['errors']))

        # dedupe напрямую с None-текстом не падает.
        out = bot.dedupe_topics_across_chunks(
            [(1, 1, None, False), (2, 2, '💡 **T**\n[X](https://t.me/c/1/2)', False)])
        check('dedupe: None-текст не роняет', len(out) == 2, out)
    finally:
        APP.LLM_PROVIDER = saved_provider
        APP.execute_gemini_request = saved_exec
        APP.CHUNK_REDRIVE_PAUSE_SEC = saved_redrive
        APP.CHUNK_DELAY_SECONDS = saved_delay


def test_none_choices_is_error():
    """choices=None/[] (провайдер вернул пустой ответ вместо текста) —
    ошибка чанка/запроса, а не TypeError. Регрессия живого случая
    Nemotron через OpenRouter."""
    from types import SimpleNamespace
    saved_provider = APP.LLM_PROVIDER
    saved_exec = APP.execute_gemini_request
    saved_redrive = APP.CHUNK_REDRIVE_PAUSE_SEC
    saved_delay = APP.CHUNK_DELAY_SECONDS
    loop = asyncio.get_event_loop()
    try:
        APP.LLM_PROVIDER = 'google'
        APP.CHUNK_REDRIVE_PAUSE_SEC = 0
        APP.CHUNK_DELAY_SECONDS = 0
        check('helper: choices=None → None',
              bot._first_choice_text(SimpleNamespace(choices=None)) is None, '')
        check('helper: choices=[] → None',
              bot._first_choice_text(SimpleNamespace(choices=[])) is None, '')
        check('helper: content=None → None',
              bot._first_choice_text(SimpleNamespace(
                  choices=[SimpleNamespace(
                      message=SimpleNamespace(content=None))])) is None, '')
        check('helper: обычный ответ достаётся',
              bot._first_choice_text(SimpleNamespace(
                  choices=[SimpleNamespace(
                      message=SimpleNamespace(content=' txt '))])) == ' txt ', '')
        check('helper: length+пустой текст → подсказка про потолок',
              'потолок ответа' in bot._empty_response_error(
                  'm', SimpleNamespace(
                      choices=[SimpleNamespace(finish_reason='length')])), '')
        check('helper: stop+пустой текст → без подсказки',
              'потолок ответа' not in bot._empty_response_error(
                  'm', SimpleNamespace(
                      choices=[SimpleNamespace(finish_reason='stop')])), '')
        check('helper: суффикс чанка дописывается',
              'чанк 2' in bot._empty_response_error(
                  'm', None, ' (чанк 2, сообщения 1-2)'), '')

        def fake_msg(mid, sender):
            return {'message_id': mid, 'sender': sender,
                    'date': '2026-10-09 10:00:00', 'text': f'текст {mid}'}

        class NoChoicesResp:
            choices = None
            usage = SimpleNamespace(prompt_tokens=10,
                                    completion_tokens=5,
                                    total_tokens=15)

        async def no_choices(params, **kw):
            return NoChoicesResp()
        APP.execute_gemini_request = no_choices
        chunks = [([fake_msg(1, 'U1')], 1, 1),
                  ([fake_msg(2, 'U2')], 2, 2)]
        with _quiet():
            combined, usage = loop.run_until_complete(
                APP.create_summary(chunks, '1', model='gemini-3.8-flash'))
        check('choices=None: анализ не падает, оба чанка — ошибки',
              combined.count('Пустой ответ модели') == 2
              and len(usage['errors']) == 2,
              (combined[:200], usage['errors']))

        with _quiet():
            single, _ = loop.run_until_complete(
                APP.create_summary([chunks[0]], '1', model='gemini-3.8-flash'))
        check('choices=None: одиночный путь — ошибка строкой, не падение',
              isinstance(single, str) and single.startswith('❌'),
              (single or '')[:120])
    finally:
        APP.LLM_PROVIDER = saved_provider
        APP.execute_gemini_request = saved_exec
        APP.CHUNK_REDRIVE_PAUSE_SEC = saved_redrive
        APP.CHUNK_DELAY_SECONDS = saved_delay


def test_raw_answer_dump_on_json():
    """JSON-ответ чанка сохраняется в html_reports/debug_raw_* для
    диагностики (шаг 1 лечения), анализ при этом не падает."""
    import glob
    saved_provider = APP.LLM_PROVIDER
    saved_exec = APP.execute_gemini_request
    saved_redrive = APP.CHUNK_REDRIVE_PAUSE_SEC
    saved_delay = APP.CHUNK_DELAY_SECONDS
    loop = asyncio.get_event_loop()
    try:
        APP.LLM_PROVIDER = 'google'
        APP.CHUNK_REDRIVE_PAUSE_SEC = 0
        APP.CHUNK_DELAY_SECONDS = 0
        from types import SimpleNamespace

        class FakeResp:
            def __init__(self, text):
                self.choices = [SimpleNamespace(
                    message=SimpleNamespace(content=text))]
                self.usage = SimpleNamespace(prompt_tokens=10,
                                             completion_tokens=5,
                                             total_tokens=15)

        raw_json = ('{"topic": "T", "summary": "S", '
                    '"messages": [{"author": "U", "text": "hi"}]}')

        async def json_then_ok(params, **kw):
            # Первый запрос чанка — JSON (валидация не проходит),
            # retry с усиленным промптом — нормальный текст.
            json_then_ok.n += 1
            if json_then_ok.n == 1:
                return FakeResp(raw_json)
            return FakeResp('💡 **T**\nтекст\n\n[U](https://t.me/c/1/1): суть\n')
        json_then_ok.n = 0
        APP.execute_gemini_request = json_then_ok
        chunks = [([{'message_id': 1, 'sender': 'U',
                     'date': '2026-10-09 10:00:00', 'text': 'hi'}], 1, 1),
                  ([{'message_id': 2, 'sender': 'U2',
                     'date': '2026-10-09 10:01:00', 'text': 'hi2'}], 2, 2)]
        before = set(glob.glob(os.path.join('html_reports', 'debug_raw_*.txt')))
        with _quiet():
            combined, usage = loop.run_until_complete(
                APP.create_summary(chunks, '1', model='gemini-3.8-flash'))
        dumps = sorted(set(glob.glob(
            os.path.join('html_reports', 'debug_raw_*.txt'))) - before)
        try:
            check('JSON-ответ: сырой текст сохранён в debug_raw_*',
                  len(dumps) == 1 and raw_json in open(
                      dumps[0], encoding='utf-8').read(),
                  dumps)
            check('JSON-ответ: анализ не падает, retry даёт текст',
                  '💡 **T**' in combined and '❌' not in combined
                  and usage['errors'] == [],
                  (combined[:200], usage['errors']))

            # Пустота — не JSON: дамп не пишется, сразу ошибка чанка.
            async def always_none(params, **kw):
                return FakeResp(None)
            APP.execute_gemini_request = always_none
            before2 = set(glob.glob(
                os.path.join('html_reports', 'debug_raw_*.txt')))
            with _quiet():
                combined2, _ = loop.run_until_complete(
                    APP.create_summary(chunks, '1', model='gemini-3.8-flash'))
            dumps2 = sorted(set(glob.glob(
                os.path.join('html_reports', 'debug_raw_*.txt'))) - before2)
            check('Пустой ответ: дамп не пишется, ошибки чанков без падения',
                  dumps2 == [] and combined2.count('Пустой ответ модели') == 2,
                  (dumps2, combined2[:200]))
        finally:
            for p in dumps:
                try:
                    os.remove(p)
                except OSError:
                    pass
    finally:
        APP.LLM_PROVIDER = saved_provider
        APP.execute_gemini_request = saved_exec
        APP.CHUNK_REDRIVE_PAUSE_SEC = saved_redrive
        APP.CHUNK_DELAY_SECONDS = saved_delay


def test_refresh_runtime_files():
    """Обновление настроек перед командой: один fetch, запись только при
    изменении, переключение провайдера применяется, сбой — тихо и на старом."""
    import unittest.mock as mock
    from types import SimpleNamespace

    tmp_sched = '/tmp/opencode/test_sched_refresh.txt'
    tmp_model = '/tmp/opencode/test_model_refresh.txt'
    for p in (tmp_sched, tmp_model):
        if os.path.exists(p):
            os.remove(p)
    with open(tmp_sched, 'w', encoding='utf-8') as fh:
        fh.write('old-schedule\n')
    with open(tmp_model, 'w', encoding='utf-8') as fh:
        fh.write('LLM_PROVIDER=google\nGEMINI_MODEL=gemini-3.8-flash\n')

    fake = SimpleNamespace(SCHEDULE_FILE=tmp_sched,
                           MODEL_CONFIG_FILE=tmp_model,
                           LLM_PROVIDER='google',
                           CURRENT_MODEL='gemini-3.8-flash',
                           USE_REASONING=False, USE_HTML_EXPORT=True)
    applied = {}

    def fake_reload():
        applied['reloaded'] = True
        fake.CURRENT_MODEL = 'nvidia/nemotron-3-ultra-550b-a55b:free'
        fake.LLM_PROVIDER = 'openrouter'
        return fake.CURRENT_MODEL, False, True
    fake.refresh_model_config = fake_reload

    real_open = open
    writes = []

    def counting_open(path, mode='r', *a, **k):
        if 'w' in str(mode) and str(path) in (tmp_sched, tmp_model):
            writes.append(str(path))
        return real_open(path, mode, *a, **k)

    new_sched = 'new-schedule\n'
    new_model = ('LLM_PROVIDER=openrouter\n'
                 'OPENROUTER_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free\n')
    fresh = {'SCHEDULE.txt': new_sched, 'MODEL_CONFIG.txt': new_model}
    with mock.patch('builtins.open', counting_open):
        with _quiet():
            ok = duty_due.refresh_runtime_files_best_effort(fake, fresh)
    check('refresh: изменения применились',
          ok is True and applied.get('reloaded') is True
          and open(tmp_sched, encoding='utf-8').read() == new_sched
          and open(tmp_model, encoding='utf-8').read() == new_model
          and fake.LLM_PROVIDER == 'openrouter',
          (ok, applied))
    check('refresh: оба файла записаны за один проход',
          sorted(writes) == sorted([tmp_sched, tmp_model]), writes)

    # Повтор с тем же текстом — тихо, без перезаписи и перечитывания.
    applied.clear()
    writes.clear()
    with mock.patch('builtins.open', counting_open):
        with _quiet():
            ok2 = duty_due.refresh_runtime_files_best_effort(fake, fresh)
    check('refresh: без изменений — тихо, файл не трогаем',
          ok2 is True and writes == [] and applied == {},
          (ok2, writes))

    # Fetch упал (None) — False, файлы целы.
    with _quiet():
        ok3 = duty_due.refresh_runtime_files_best_effort(
            fake, {'SCHEDULE.txt': None, 'MODEL_CONFIG.txt': None})
    check('refresh: сбой fetch — False, файлы целы',
          ok3 is False
          and open(tmp_sched, encoding='utf-8').read() == new_sched,
          ok3)

    # Хук перед командой: зовёт общий refresh, исключение — False без падения.
    calls = []
    saved = duty_due.refresh_runtime_files_best_effort
    try:
        duty_due.refresh_runtime_files_best_effort = lambda m, fresh=None: (
            calls.append(1) or True)
        check('hook: зовёт refresh и возвращает True',
              duty_due.refresh_before_command(fake, 'Test') is True
              and calls == [1], calls)

        def boom(main, fresh=None):
            raise RuntimeError('net down')
        duty_due.refresh_runtime_files_best_effort = boom
        with _quiet():
            res = duty_due.refresh_before_command(fake, 'Test')
        check('hook: исключение — False, не падает', res is False, res)
    finally:
        duty_due.refresh_runtime_files_best_effort = saved

    # Сквозной тест на реальном main: смена провайдера применяется целиком.
    real_file = APP.MODEL_CONFIG_FILE
    real_sched = APP.SCHEDULE_FILE
    snap = {k: _state_get(k) for k in (
        'LLM_PROVIDER', 'CURRENT_MODEL', 'USE_REASONING', 'USE_HTML_EXPORT',
        'GEMINI_DEFAULT_MODEL', 'GEMINI_TEMPERATURE', 'GEMINI_REASONING_EFFORT',
        'GEMINI_CHUNK_MAX_CHARS', 'OPENROUTER_DEFAULT_MODEL',
        'OPENROUTER_TEMPERATURE', 'OPENROUTER_REASONING_EFFORT',
        'OPENROUTER_CHUNK_MAX_CHARS', 'NVIDIA_DEFAULT_MODEL',
        'NVIDIA_TEMPERATURE', 'NVIDIA_REASONING_EFFORT',
        'NVIDIA_CHUNK_MAX_CHARS')}
    APP.MODEL_CONFIG_FILE = tmp_model
    APP.SCHEDULE_FILE = tmp_sched
    try:
        with open(tmp_model, 'w', encoding='utf-8') as fh:
            fh.write('LLM_PROVIDER=google\nGEMINI_MODEL=gemini-3.8-flash\n')
        with _quiet():
            APP.refresh_model_config()
        # В файле — старый google-текст, во fresh — новый: refresh должен
        # увидеть различие, записать и перечитать.
        with _quiet():
            ok4 = duty_due.refresh_runtime_files_best_effort(
                APP, {'SCHEDULE.txt': 'x\n', 'MODEL_CONFIG.txt': new_model})
        check('refresh: реальный main переключает провайдера целиком',
              ok4 is True and APP.LLM_PROVIDER == 'openrouter'
              and APP.CURRENT_MODEL == 'nvidia/nemotron-3-ultra-550b-a55b:free',
              (ok4, APP.LLM_PROVIDER, APP.CURRENT_MODEL))
    finally:
        APP.MODEL_CONFIG_FILE = real_file
        APP.SCHEDULE_FILE = real_sched
        for k, v in snap.items():
            _state_set(k, v)
        with _quiet():
            APP.refresh_model_config()
    for p in (tmp_sched, tmp_model):
        try:
            os.remove(p)
        except OSError:
            pass


def test_inbox_start_notice_shows_model():
    """Стартовое TG-уведомление inbox-команды содержит строку 'Модель ...'
    (диагностика активного провайдера при переключении LLM_PROVIDER)."""
    class FakeMsg:
        def __init__(self, id, text):
            self.id = id
            self.text = text
            self.reply_to = None

    class FakeEntity:
        title = 'SrcChat'

    class FakeClient:
        def __init__(self, msgs):
            self.msgs = msgs
            self.sent = []
            self.deleted = []

        async def iter_messages(self, dest, limit=None, min_id=None, offset_id=0):
            msgs = self.msgs
            if min_id is not None:
                msgs = [m for m in msgs if m.id > min_id]
            for m in msgs:
                yield m

        async def get_messages(self, dest, ids=None):
            want = ids if isinstance(ids, (list, tuple)) else [ids]
            found = [m for m in self.msgs if m.id in want]
            if isinstance(ids, (list, tuple)):
                return found
            return found[0] if found else None

        async def get_entity(self, peer_id):
            return FakeEntity()

        async def send_message(self, dest, text, reply_to=None):
            self.sent.append(text)
            return None

        async def delete_messages(self, dest, ids):
            self.deleted.extend(ids)

    class FakeMain:
        RESULTS_DESTINATION = 'test-inbox'
        parse_chat_command_args = staticmethod(bot.parse_chat_command_args)
        model_display_label = staticmethod(APP.model_display_label)

        def __init__(self, client):
            self.telegram_client = client

        async def get_or_create_topic(self, name):
            return 1

        async def run_analysis(self, **kw):
            return True

    client = FakeClient([FakeMsg(7, 'sum10 t.me/c/1892263845/50')])
    fake = FakeMain(client)
    asyncio.get_event_loop().run_until_complete(
        run_once.poll_inbox_once(fake, None, run_once.new_inbox_mem()))
    starts = [t for t in client.sent if t.startswith('🔄 Начинаю')]
    check('inbox notice: стартовое сообщение отправлено', len(starts) == 1, client.sent)
    check('inbox notice: есть строка модели',
          bool(starts) and 'Модель ' in starts[0]
          and APP.model_display_label() in starts[0],
          starts)

    # Без хелпера подпись не роняет команду: уведомление с '?', задача выполнена.
    class BareMain(FakeMain):
        model_display_label = None
    client2 = FakeClient([FakeMsg(8, 'sum10 t.me/c/1892263845/50')])
    bare = BareMain(client2)
    res = asyncio.get_event_loop().run_until_complete(
        run_once.poll_inbox_once(bare, None, run_once.new_inbox_mem()))
    check('inbox notice: без хелпера команда выполняется', res == (8, 0), res)
    check('inbox notice: без хелпера подпись-пустышка',
          any('Модель ?' in t for t in client2.sent), client2.sent)


def test_rotate_advances_cursor():
    """Связка счётчика с ротацией: следующий анализ стартует со свежего
    ключа, а не возвращается на пропущенные (сессия 8)."""
    saved = (APP.GOOGLE_API_KEYS, APP.current_google_key_index,
             APP.google_analysis_counter, APP.google_client)
    try:
        APP.GOOGLE_API_KEYS = ['k1', 'k2', 'k3']
        APP.google_analysis_counter = 0
        with _quiet():
            APP.select_google_api_key_for_new_analysis()
        check('связка: select стартует с ключа 1/3',
              APP.current_google_key_index == 0, APP.current_google_key_index)
        with _quiet():
            APP.rotate_google_api_key('сухой ключ')
        check('связка: rotate ушёл на ключ 2/3',
              APP.current_google_key_index == 1, APP.current_google_key_index)
        check('связка: rotate двинул счётчик',
              APP.get_google_key_cursor() == 2, APP.get_google_key_cursor())
        with _quiet():
            APP.select_google_api_key_for_new_analysis()
        check('связка: следующий select — ключ 3/3, не назад',
              APP.current_google_key_index == 2, APP.current_google_key_index)
    finally:
        (APP.GOOGLE_API_KEYS, APP.current_google_key_index,
         APP.google_analysis_counter, APP.google_client) = saved


def test_llm_key_rotation():
    """429 шлюза: сухой ключ → сразу следующий по кругу, без сна; один ключ —
    наружу; курсор переносится в state и не откатывается merge'ем."""
    import httpx
    from openai import RateLimitError
    from types import SimpleNamespace

    # 1. Общий загрузчик ключей: BASE, BASE<N> (числовая сортировка), BASE+S.
    saved_env = dict(os.environ)
    try:
        for k in list(os.environ):
            if k == 'TOKENHARBOR_API_KEY' or k == 'TOKENHARBOR_API_KEYS' \
                    or re.fullmatch(r'TOKENHARBOR_API_KEY\d+', k):
                del os.environ[k]
        os.environ['TOKENHARBOR_API_KEY'] = 'th1'
        os.environ['TOKENHARBOR_API_KEY1'] = 'th1b'
        os.environ['TOKENHARBOR_API_KEY10'] = 'th10'
        os.environ['TOKENHARBOR_API_KEY2'] = 'th2'
        os.environ['TOKENHARBOR_API_KEYS'] = 'b1,b2\nb1'
        keys = bot.load_api_keys('TOKENHARBOR_API_KEY')
        check('llm-ключи: порядок primary→N(с 1)→bundle + дедуп',
              keys == ['th1', 'th1b', 'th2', 'th10', 'b1', 'b2'], keys)
    finally:
        os.environ.clear()
        os.environ.update(saved_env)

    # 2. 429 (запас исчерпан) на первом ключе → ротация и успех на втором.
    payload = {'error': {'message': "You've used this period's free allowance "
                                    "(free_tier_limit_reached)",
                         'type': 'free_tier_limit_reached'}}
    req = httpx.Request('POST', 'https://tokenharbor.ai/v1/chat/completions')
    quota_err = RateLimitError(
        message=f"Error code: 429 - {payload}",
        response=httpx.Response(429, json=payload, request=req), body=payload)

    calls = {'n': 0}

    class _FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=self)

        def with_options(self, **_kw):
            return self

        async def create(self, **_params):
            calls['n'] += 1
            # первый ключ (индекс 0) сухой, второй отдаёт ответ
            if APP.current_llm_key_index['tokenharbor'] == 0:
                raise quota_err
            return {'ok': True}

    saved = (dict(APP.LLM_API_KEYS), dict(APP.current_llm_key_index),
             dict(APP.llm_key_cursor), APP.LLM_PROVIDER,
             APP.get_active_llm_client, APP.tokenharbor_client)
    try:
        APP.LLM_API_KEYS['tokenharbor'] = ['k1', 'k2']
        APP.current_llm_key_index['tokenharbor'] = 0
        APP.llm_key_cursor['tokenharbor'] = 0
        APP.LLM_PROVIDER = 'tokenharbor'
        APP.get_active_llm_client = lambda: _FakeClient()
        with _quiet():
            out = asyncio.get_event_loop().run_until_complete(
                APP._execute_single_key_request({'model': 'deepseek-v4.1-flash:free'}))
        check('llm-ротация: 429 на ключе 1 → успех на ключе 2',
              out == {'ok': True} and calls['n'] == 2, (out, calls['n']))
        check('llm-ротация: курсор и индекс сдвинуты',
              APP.get_llm_key_cursor('tokenharbor') == 1
              and APP.current_llm_key_index['tokenharbor'] == 1,
              (APP.get_llm_key_cursor('tokenharbor'),
               APP.current_llm_key_index['tokenharbor']))

        # 3. Один ключ: 429 уходит наружу без повторов (как раньше).
        APP.LLM_API_KEYS['tokenharbor'] = ['only']
        APP.current_llm_key_index['tokenharbor'] = 0
        calls['n'] = 0
        raised = False
        try:
            with _quiet():
                asyncio.get_event_loop().run_until_complete(
                    APP._execute_single_key_request({'model': 'x'}))
        except RateLimitError:
            raised = True
        check('llm-ротация: один ключ — 429 наружу за 1 запрос',
              raised and calls['n'] == 1, (raised, calls['n']))
    finally:
        (APP.LLM_API_KEYS, APP.current_llm_key_index, APP.llm_key_cursor,
         APP.LLM_PROVIDER, APP.get_active_llm_client,
         APP.tokenharbor_client) = saved

    # 4. Курсор: set/get, перенос через state, merge берёт max.
    saved2 = (dict(APP.LLM_API_KEYS), dict(APP.current_llm_key_index),
              dict(APP.llm_key_cursor), APP.tokenharbor_client)
    try:
        APP.LLM_API_KEYS['tokenharbor'] = ['a', 'b', 'c']
        APP.llm_key_cursor['tokenharbor'] = 0
        APP.set_llm_key_cursor('tokenharbor', 7)
        check('llm-курсор: set 7 при 3 ключах → индекс 1',
              APP.get_llm_key_cursor('tokenharbor') == 7
              and APP.current_llm_key_index['tokenharbor'] == 1,
              (APP.get_llm_key_cursor('tokenharbor'),
               APP.current_llm_key_index['tokenharbor']))
        st = {}
        duty_github.store_key_cursor(APP, st)
        check('llm-курсор: записан в state',
              st.get(run_once.LLM_KEY_CURSOR_STATE_FIELD, {}).get('tokenharbor') == 7,
              st.get(run_once.LLM_KEY_CURSOR_STATE_FIELD))
        APP.llm_key_cursor['tokenharbor'] = 0
        duty_github.restore_key_cursor(APP, st)
        check('llm-курсор: восстановлен',
              APP.get_llm_key_cursor('tokenharbor') == 7,
              APP.get_llm_key_cursor('tokenharbor'))
        merged = run_once.merge_states(
            {'llm_key_cursor': {'tokenharbor': 3, 'openrouter': 5}},
            {'llm_key_cursor': {'tokenharbor': 9}})
        check('llm-курсор: merge берёт max по провайдеру',
              merged.get('llm_key_cursor') == {'tokenharbor': 9, 'openrouter': 5},
              merged.get('llm_key_cursor'))

        class NoCursor:
            LLM_API_KEYS = {}
        duty_github.restore_key_cursor(NoCursor(), {'llm_key_cursor': {'x': 1}})
        check('llm-курсор: main без хелперов не падает', True)
    finally:
        (APP.LLM_API_KEYS, APP.current_llm_key_index, APP.llm_key_cursor,
         APP.tokenharbor_client) = saved2


def test_duty_gap():
    """Самодиагностика пропусков: варнинг строго за порогом, мусор молчит."""
    from datetime import timezone
    now = datetime(2026, 10, 4, 18, 0, tzinfo=timezone.utc)
    gap, warn = run_once.duty_gap_info('2026-10-04T17:57:00Z', now)
    check('гэп: 3 мин — тихо', (gap, warn) == (180, False), (gap, warn))
    gap, warn = run_once.duty_gap_info('2026-10-04T17:52:00Z', now)
    check('гэп: 8 мин — варнинг', (gap, warn) == (480, True), (gap, warn))
    gap, warn = run_once.duty_gap_info('2026-10-04T17:56:00Z', now)
    check('гэп: ровно порог — тихо (строго больше)',
          (gap, warn) == (240, False), (gap, warn))
    for bad in (None, 'xx', '2026-10-04T18:05:00Z'):
        gap, warn = run_once.duty_gap_info(bad, now)
        check(f'гэп: {bad} — молчим', (gap, warn) == (None, False), (gap, warn))

    saved = (duty_github.leader_read, duty_github.standby_read)
    try:
        duty_github.leader_read = lambda: (
            {'run_id': 'old/1', 'heartbeat_utc': '2026-10-04T17:50:00Z'}, 'a')
        duty_github.standby_read = lambda: (
            {'run_id': 'me/1', 'heartbeat_utc': '2026-10-04T17:59:00Z'}, 'b')
        hb, run = duty_github.prev_duty_heartbeat('me/1')
        check('гэп: свой свежий standby дыру не маскирует',
              (hb, run) == ('2026-10-04T17:50:00Z', 'old/1'), (hb, run))
        duty_github.leader_read = lambda: (None, None)
        hb, run = duty_github.prev_duty_heartbeat('me/1')
        check('гэп: остался только свой — базы нет',
              (hb, run) == (None, None), (hb, run))
    finally:
        duty_github.leader_read, duty_github.standby_read = saved


def test_work_wedge():
    """Маркер прогресса: свергаем только зависшего текущего лидера."""
    from datetime import timezone
    now = datetime(2026, 10, 5, 8, 0, tzinfo=timezone.utc)
    leader = {'run_id': 'old/1', 'heartbeat_utc': '2026-10-05T07:59:00Z'}
    fresh = {'run_id': 'old/1', 'last_work_utc': '2026-10-05T07:59:00Z'}
    check('маркер: свежий прогресс — не завис',
          run_once.work_is_wedged(fresh, leader, now) is False)
    stale = {'run_id': 'old/1', 'last_work_utc': '2026-10-05T07:00:00Z'}
    check('маркер: час без прогресса — завис',
          run_once.work_is_wedged(stale, leader, now) is True)
    edge = {'run_id': 'old/1', 'last_work_utc': '2026-10-05T07:45:00Z'}
    check('маркер: ровно порог (15 мин) — ещё не завис (строго больше)',
          run_once.work_is_wedged(edge, leader, now) is False)
    slow = {'run_id': 'old/1', 'last_work_utc': '2026-10-05T07:44:00Z'}
    check('маркер: 16 мин — завис (худший честный чанк ~12 мин уже позади)',
          run_once.work_is_wedged(slow, leader, now) is True)
    чужой = {'run_id': 'older/9', 'last_work_utc': '2026-10-05T07:00:00Z'}
    check('маркер: протухший чужой run_id — не трогаем',
          run_once.work_is_wedged(чужой, leader, now) is False)
    for bad in (None, 'xx', {'run_id': 'old/1'}):
        check(f'маркер: {bad} — по отсутствию данных не свергаем',
              run_once.work_is_wedged(bad, leader, now) is False)
    check('маркер: нет лидера — не свергаем',
          run_once.work_is_wedged(stale, None, now) is False)
    future = {'run_id': 'old/1', 'last_work_utc': '2026-10-05T08:05:00Z'}
    check('маркер: будущее — не завис',
          run_once.work_is_wedged(future, leader, now) is False)
    ds = run_once.DutyState()
    duty_github.note_work_progress(ds)
    ts = run_once._parse_utc(ds.last_work_utc)
    check('маркер: note ставит свежую метку', ts is not None)
    ds.last_work_utc = None


def test_leader_watch_inherit():
    """Наследование дедлайна: свежий лидер — полный вотч, promoted — остаток."""
    check('наследование: свежий лидер берёт полный вотч',
          run_once.leader_watch_seconds(None, 19800) == 19800)
    check('наследование: promotion берёт остаток',
          run_once.leader_watch_seconds(10380.5, 19800) == 10380.5)
    check('наследование: нулевой остаток — сразу retiring',
          run_once.leader_watch_seconds(0, 19800) == 0)
    check('наследование: отрицательный остаток — в ноль, не в минус',
          run_once.leader_watch_seconds(-42, 19800) == 0)


def test_timeout_budget():
    """Бюджет джоба: вотч + хвост + установка ≤ таймаут (урок ночи 05.10)."""
    yml = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       '.github', 'workflows', 'summarize.yml')
    text = open(yml, encoding='utf-8').read()
    timeout = int(re.search(r'timeout-minutes:\s*(\d+)', text).group(1))
    watch = int(re.search(r'WATCH_SECONDS="\$\{WATCH_SECONDS:-(\d+)\}"', text).group(1))
    tail, setup = 900, 60  # допущение «хвост ≤15 мин» + замер установки ~47с
    check('бюджет: вотч+хвост+установка влезают в таймаут',
          (watch + tail + setup) <= timeout * 60, (watch, timeout))
    check('бюджет: запас не меньше 5 мин',
          timeout * 60 - (watch + tail + setup) >= 300, timeout)


def test_gap_warning_format():
    """Формат варнинга: две строки, время МСК (UTC+3)."""
    text = run_once.format_gap_warning(720, '2026-10-05T05:52:27Z')
    check('варнинг: короткий формат с МСК',
          text == '⚠️ Дежурство прерывалось на 12 мин.\n'
                  'Последний heartbeat 2026-10-05 08:52:27', repr(text))
    text = run_once.format_gap_warning(300, 'мусор')
    check('варнинг: мусор не роняет, строка как есть',
          text == '⚠️ Дежурство прерывалось на 5 мин.\n'
                  'Последний heartbeat мусор', repr(text))


def test_liveness():
    """Маяк дежурства: формат МСК, подхват поиском, правка, перепост при сносе."""
    from datetime import timezone
    now = datetime(2026, 10, 5, 9, 46, tzinfo=timezone.utc)  # 12:46 МСК
    check('маяк: одна строка без конца вахты',
          run_once.format_liveness_text(now) == 'heartbeat 05.10 12:46',
          repr(run_once.format_liveness_text(now)))
    check('маяк: две строки с next leader (всё МСК)',
          run_once.format_liveness_text(now, '2026-10-05T12:13:00Z')
          == 'heartbeat 05.10 12:46\nnext leader: 05.10 15:13',
          repr(run_once.format_liveness_text(now, '2026-10-05T12:13:00Z')))
    check('маяк: префикс свой/чужой',
          run_once.is_liveness_text('heartbeat 05.10 12:46\nnext leader: 05.10 15:13') is True
          and run_once.is_liveness_text('hello') is False
          and run_once.is_liveness_text(None) is False)

    class FakeMsg:
        def __init__(self, id, text):
            self.id = id
            self.text = text

    class FakeClient:
        def __init__(self, msgs):
            self.msgs = list(msgs)
            self.sent = []
            self.edited = []
            self.fail_edit = False
            self._next = 100

        async def iter_messages(self, dest, limit=None):
            msgs = self.msgs[-int(limit):] if limit else self.msgs
            for m in msgs:
                yield m

        async def send_message(self, dest, text):
            self._next += 1
            m = FakeMsg(self._next, text)
            self.msgs.append(m)
            self.sent.append(text)
            return m

        async def edit_message(self, dest, msg_id, text):
            if self.fail_edit:
                raise RuntimeError('deleted')
            self.edited.append((msg_id, text))
            for m in self.msgs:
                if m.id == msg_id:
                    m.text = text

    class FakeMain:
        RESULTS_DESTINATION = 'test-general'

        def __init__(self, client):
            self.telegram_client = client

    loop = asyncio.get_event_loop()
    try:
        # Подхват: максимальный id среди маяков, чужое игнорируем, поста нет
        c1 = FakeClient([FakeMsg(1, 'hello'),
                         FakeMsg(7, 'heartbeat 05.10 09:00 (по москве)'),
                         FakeMsg(9, '📄 саммари'),
                         FakeMsg(12, 'heartbeat 05.10 10:00 (по москве)')])
        ds = run_once.DutyState()
        got = loop.run_until_complete(duty_liveness.liveness_ensure(FakeMain(c1), ds))
        check('маяк: подхват последнего маяка без поста',
              got == 12 and c1.sent == [], (got, c1.sent))

        # Нечего подхватить — постим новый
        c2 = FakeClient([FakeMsg(1, 'hello')])
        ds = run_once.DutyState()
        got = loop.run_until_complete(duty_liveness.liveness_ensure(FakeMain(c2), ds))
        check('маяк: без истории — пост нового',
              got == 101 and len(c2.sent) == 1, (got, c2.sent))

        # Тик правит in-memory id
        ds = run_once.DutyState()
        ds.liveness_msg_id = 12
        ds.liveness_next_utc = None
        got = loop.run_until_complete(duty_liveness.liveness_tick(FakeMain(c1), ds))
        check('маяк: тик правит in-memory id',
              got == 12 and c1.edited and c1.edited[-1][0] == 12,
              (got, c1.edited))

        # Тик несёт строку next leader, если конец вахты известен
        ds.liveness_msg_id = 12
        ds.liveness_next_utc = '2026-10-05T12:13:00Z'
        got = loop.run_until_complete(duty_liveness.liveness_tick(FakeMain(c1), ds))
        check('маяк: тик пишет next leader',
              got == 12 and c1.edited and c1.edited[-1][1].endswith(
                  '\nnext leader: 05.10 15:13'),
              (got, c1.edited[-1] if c1.edited else None))
        ds.liveness_next_utc = None

        # Правка упала (удалён вручную) — перепост + новый id запомнен
        c1.fail_edit = True
        ds.liveness_msg_id = 12
        got = loop.run_until_complete(duty_liveness.liveness_tick(FakeMain(c1), ds))
        check('маяк: снос лечится перепостом',
              got == 101 and len(c1.sent) == 1, (got, c1.sent))
        check('маяк: новый id запомнен', ds.liveness_msg_id == 101,
              ds.liveness_msg_id)

        # Ритм: heartbeat-loop правит маяк каждый 5-й тик
        saved = (duty_leader.LEADER_HEARTBEAT_SEC, duty_github.leader_claim,
                 duty_github.push_state_best_effort, duty_github.work_claim)
        try:
            duty_leader.LEADER_HEARTBEAT_SEC = 0.05
            duty_github.leader_claim = lambda doc: True
            duty_github.push_state_best_effort = lambda path: True
            duty_github.work_claim = lambda doc: True
            c3 = FakeClient([FakeMsg(5, 'heartbeat 05.10 08:00 (по москве)')])
            ds = run_once.DutyState()
            ds.liveness_msg_id = 5
            fm = FakeMain(c3)

            async def run_ticks():
                me = {'run_id': 't', 'ready': True, 'heartbeat_utc': 'old',
                      'watch_started_utc': '2026-10-05T09:00:00Z'}
                task = asyncio.create_task(
                    run_once._heartbeat_loop(me, '/tmp/x.json', ds, fm))
                await asyncio.sleep(0.4)  # ~8 тиков → правка на 5-м
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            loop.run_until_complete(run_ticks())
            check('маяк: heartbeat-loop правит каждый 5-й тик',
                  len(c3.edited) >= 1 and c3.edited[0][0] == 5, c3.edited)
        finally:
            (duty_leader.LEADER_HEARTBEAT_SEC, duty_github.leader_claim,
             duty_github.push_state_best_effort, duty_github.work_claim) = saved
    finally:
        pass  # состояние маяка теперь в DutyState, модульных глобалов нет


def test_due_fail_renew():
    """Возобновляемый скип: окно истекло — новый эпизод, иначе серия растёт."""
    from datetime import timezone, timedelta
    now = datetime(2026, 10, 6, 0, 0, tzinfo=timezone.utc)
    iso = lambda dt: dt.strftime('%Y-%m-%dT%H:%M:%SZ')

    r = run_once.due_fail_record({}, 'k', now)
    check('скип: первый провал — n=1, метки свежие',
          r == {'n': 1, 'first_utc': iso(now), 'last_utc': iso(now)}, r)

    r2 = run_once.due_fail_record({'k': r}, 'k', now + timedelta(minutes=3))
    check('скип: повтор в окне — n=2, first kept, last движется',
          r2['n'] == 2 and r2['first_utc'] == iso(now)
          and r2['last_utc'] == iso(now + timedelta(minutes=3)), r2)
    check('скип: 2 провала — работаем',
          run_once.due_skip_info({'k': r2}, 'k', now + timedelta(minutes=3)) is False)
    r3 = run_once.due_fail_record({'k': r2}, 'k', now + timedelta(minutes=6))
    check('скип: 3 свежих провала — пропуск',
          run_once.due_skip_info({'k': r3}, 'k', now + timedelta(minutes=6)) is True)

    r4 = run_once.due_fail_record({'k': r3}, 'k', now + timedelta(minutes=20))
    check('скип: окно истекло — новый эпизод n=1',
          r4 == {'n': 1, 'first_utc': iso(now + timedelta(minutes=20)),
                 'last_utc': iso(now + timedelta(minutes=20))}, r4)
    check('скип: новый эпизод — работаем',
          run_once.due_skip_info({'k': r4}, 'k', now + timedelta(minutes=20)) is False)

    stale = {'k': {'n': 46, 'first_utc': '2026-10-05T17:12:34Z'}}
    check('скип: stale без last_utc — не скипаем (fallback first_utc)',
          run_once.due_skip_info(stale, 'k', now) is False)
    r5 = run_once.due_fail_record(stale, 'k', now)
    check('скип: stale самозалечивается новым эпизодом', r5['n'] == 1, r5)

    r6 = run_once.due_fail_record({'k': {'n': 'xx'}}, 'k', now)
    check('скип: мусор — новый эпизод', r6['n'] == 1, r6)


def test_quota_diag():
    """Диагностика 429: видно измерение квоты и время сброса; мусор — ''."""
    from types import SimpleNamespace

    def err(payload):
        return SimpleNamespace(
            status_code=429,
            response=SimpleNamespace(json=lambda: payload))

    daily = {'error': {'message': 'quota',
                       'details': [{'@type': 'x/QuotaFailure',
                                    'violations': [{'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier'}]},
                                   {'@type': 'x/RetryInfo', 'retryDelay': '24445s'}]}}
    check('диагностика: дневная квота + сброс',
          bot.format_quota_diagnostic(err(daily))
          == 'HTTP 429 · GenerateRequestsPerDayPerProjectPerModel · retry 6h47m',
          bot.format_quota_diagnostic(err(daily)))
    per_min = {'error': {'details': [{'@type': 'x/QuotaFailure',
                                      'violations': [{'quotaId': 'GenerateRequestsPerMinutePerProjectPerModel-FreeTier'}]},
                                     {'@type': 'x/RetryInfo', 'retryDelay': '25s'}]}}
    check('диагностика: поминутная квота отличима',
          bot.format_quota_diagnostic(err(per_min))
          == 'HTTP 429 · GenerateRequestsPerMinutePerProjectPerModel · retry 25s',
          bot.format_quota_diagnostic(err(per_min)))
    check('диагностика: retry 90с → минуты',
          bot._short_retry_delay('90s') == '1m', bot._short_retry_delay('90s'))
    for bad in (None, 'xx', {}, {'error': {}}, {'error': {'details': 'xx'}}):
        check(f'диагностика: мусор {bad} → пусто',
              bot.format_quota_diagnostic(err(bad)) == '',
              repr(bot.format_quota_diagnostic(err(bad))))
    check('диагностика: нет response → пусто',
          bot.format_quota_diagnostic(SimpleNamespace(status_code=429)) == '')


def test_server_overload_diag():
    """Диагностика 503: в TG — дословный текст Google; заголовки — в лог."""
    from types import SimpleNamespace
    import contextlib
    import io

    demand = ('This model is currently experiencing high demand. '
              'Spikes in demand are usually temporary. Please try again later.')

    def err(message):
        return SimpleNamespace(
            status_code=503,
            response=SimpleNamespace(
                json=lambda: {'error': {'message': message}},
                headers={'retry-after': '5', 'x-request-id': 'abc'}))

    check('503-диагностика: дословный текст Google',
          bot.format_server_overload_diagnostic(err(demand)) == demand,
          bot.format_server_overload_diagnostic(err(demand)))
    check('503-диагностика: пустое сообщение → пусто',
          bot.format_server_overload_diagnostic(err('')) == '',
          repr(bot.format_server_overload_diagnostic(err(''))))
    check('503-диагностика: нет response → пусто (без исключения)',
          bot.format_server_overload_diagnostic(
              SimpleNamespace(status_code=503)) == '',
          repr(bot.format_server_overload_diagnostic(
              SimpleNamespace(status_code=503))))
    check('503-диагностика: 429 не выдаёт себя за перегрузку',
          bot.is_server_overloaded(
              'Error code: 429 - quota exceeded') is False, '')

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        bot._log_response_headers(err(demand))
    out = buf.getvalue()
    check('503-лог: заголовки пишутся в stdout',
          'retry-after=5' in out and 'x-request-id=abc' in out, repr(out))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        bot._log_response_headers(SimpleNamespace(status_code=503))
    check('503-лог: нет заголовков — строка, без исключения',
          'недоступны' in buf.getvalue(), repr(buf.getvalue()))


def test_model_display_label():
    """Подпись модели: effort показывается всегда, если задан (включая none)."""
    check('подпись: модель + effort',
          APP.model_display_label('gemini-3.8-flash', 'medium') == 'gemini-3.8-flash medium',
          APP.model_display_label('gemini-3.8-flash', 'medium'))
    check('подпись: effort none → показывается явно',
          APP.model_display_label('gemini-3.8-flash', 'none') == 'gemini-3.8-flash none',
          APP.model_display_label('gemini-3.8-flash', 'none'))
    check('подпись: effort пусто → только модель',
          APP.model_display_label('gemini-3.8-flash', '') == 'gemini-3.8-flash',
          APP.model_display_label('gemini-3.8-flash', ''))
    check('подпись: effort регистр/пробелы нормализуются',
          APP.model_display_label('gemini-3.8-flash', ' HIGH ') == 'gemini-3.8-flash high',
          APP.model_display_label('gemini-3.8-flash', ' HIGH '))
    check('подпись: без модели — не падает',
          APP.model_display_label('', 'medium') == 'medium',
          repr(APP.model_display_label('', 'medium')))


def test_reasoning_effort_config():
    """'none' уходит в запрос явно; пусто — параметр не шлём (дефолт модели)."""
    saved = APP.GEMINI_REASONING_EFFORT
    saved_provider = APP.LLM_PROVIDER
    try:
        APP.LLM_PROVIDER = 'google'
        for effort in ('none', 'low', 'medium', 'high'):
            APP.GEMINI_REASONING_EFFORT = effort
            cfg = APP.get_model_generation_config('gemini-3.6-flash')
            check(f'effort: {effort} передаётся как есть',
                  cfg['reasoning_effort'] == effort, cfg['reasoning_effort'])
        APP.GEMINI_REASONING_EFFORT = ''
        cfg = APP.get_model_generation_config('gemini-3.6-flash')
        check('effort: пусто → None (параметр не шлём)',
              cfg['reasoning_effort'] is None, cfg['reasoning_effort'])
    finally:
        APP.GEMINI_REASONING_EFFORT = saved
        APP.LLM_PROVIDER = saved_provider


def test_api_error_diag():
    """Диагностика LLM-ошибок: дословный текст Google для любого статуса."""
    from types import SimpleNamespace
    import contextlib
    import io

    def err(status, message, text=None):
        resp = SimpleNamespace(
            json=lambda: {'error': {'message': message}},
            headers={'x-request-id': f'r{status}'})
        if text is not None:
            resp.text = text
        return SimpleNamespace(status_code=status, response=resp)

    check('диагностика API: 400 отдаёт текст Google',
          bot.format_api_error_diagnostic(err(400, 'API key not valid.'))
          == 'API key not valid.',
          bot.format_api_error_diagnostic(err(400, 'API key not valid.')))
    check('диагностика API: 500 отдаёт текст Google',
          bot.format_api_error_diagnostic(err(500, 'Internal error')) == 'Internal error',
          bot.format_api_error_diagnostic(err(500, 'Internal error')))
    check('диагностика API: пустое сообщение → пусто',
          bot.format_api_error_diagnostic(err(403, '')) == '',
          repr(bot.format_api_error_diagnostic(err(403, ''))))
    check('диагностика API: нет response → пусто',
          bot.format_api_error_diagnostic(SimpleNamespace(status_code=500)) == '',
          repr(bot.format_api_error_diagnostic(SimpleNamespace(status_code=500))))
    check('диагностика API: 503 тег — алиас',
          bot.format_server_overload_diagnostic(err(503, 'overloaded')) == 'overloaded',
          bot.format_server_overload_diagnostic(err(503, 'overloaded')))

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        bot.format_api_error_diagnostic(err(500, 'boom'), 'HTTP 500')
    check('диагностика API: заголовки дампятся в лог по тегу',
          'HTTP 500' in buf.getvalue() and 'x-request-id=r500' in buf.getvalue(),
          repr(buf.getvalue()))


def test_payment_required_402():
    """402 OpenRouter: резерв под вход + потолок ответа больше баланса.

    Живой замер 27.10.2026 (Qwen, чанк 47.6K символов): 'You requested up to
    65536 tokens, but can only afford 30741'. Провайдер сам называет, сколько
    тянет баланс, — по этому числу потолок ответа ужимается один раз.
    """
    import asyncio
    import httpx
    from openai import APIStatusError
    from types import SimpleNamespace

    msg = ('This request requires more credits, or fewer max_tokens. You '
           'requested up to 65536 tokens, but can only afford 30741.')
    check('402: потолок из текста вытащен',
          bot._affordable_output_tokens(msg) == 30741,
          bot._affordable_output_tokens(msg))
    check('402: без числа — None',
          bot._affordable_output_tokens('requires more credits') is None, '')
    check('402: опознан как нехватка денег',
          bot.is_payment_required_error(msg) is True, '')
    check('402: квота — не нехватка денег',
          bot.is_payment_required_error('quota exceeded') is False, '')
    check('402: пусто — не нехватка денег',
          bot.is_payment_required_error('') is False, '')
    check('402: пол усечения 2000',
          APP.MIN_AFFORDABLE_OUTPUT_TOKENS == 2000,
          APP.MIN_AFFORDABLE_OUTPUT_TOKENS)

    payload = {'error': {'code': 402, 'message': msg}}
    req = httpx.Request('POST', 'https://openrouter.ai/api/v1/chat/completions')
    err402 = APIStatusError(
        message=msg, response=httpx.Response(402, json=payload, request=req),
        body=payload)

    class _FakeClient:
        """Клиент-заглушка: первый вызов падает 402, второй отдаёт ответ."""

        def __init__(self, always_fail=False):
            self.calls = []
            self.always_fail = always_fail
            self.chat = SimpleNamespace(completions=self)

        def with_options(self, **_kw):
            return self

        async def create(self, **params):
            self.calls.append(params)
            if self.always_fail or len(self.calls) == 1:
                raise err402
            return {'ok': True, 'cap': params.get('max_completion_tokens')}

    saved = APP.get_active_llm_client
    try:
        fake = _FakeClient()
        APP.get_active_llm_client = lambda: fake
        params = {'model': 'qwen/qwen3.8-flash', 'messages': [],
                  'max_completion_tokens': 65536}
        out = asyncio.get_event_loop().run_until_complete(
            APP._execute_single_key_request(params))
        check('402: повтор с урезанным потолком (90%)',
              len(fake.calls) == 2
              and fake.calls[1]['max_completion_tokens'] == 27666,
              [c.get('max_completion_tokens') for c in fake.calls])
        check('402: dict вызывателя не испорчен',
              params['max_completion_tokens'] == 65536, params)
        check('402: ответ вернулся после ужима', out == {'ok': True, 'cap': 27666}, out)

        # Ужим ровно один раз: второй 402 уходит наружу, а не крутит цикл.
        fake2 = _FakeClient(always_fail=True)
        APP.get_active_llm_client = lambda: fake2
        raised = False
        try:
            asyncio.get_event_loop().run_until_complete(
                APP._execute_single_key_request(dict(params)))
        except APIStatusError:
            raised = True
        check('402: второй 402 уходит наружу (без марафона)',
              raised and len(fake2.calls) == 2,
              (raised, len(fake2.calls)))
    finally:
        APP.get_active_llm_client = saved


def test_flat_rotation():
    """Плоская ротация: квота → сразу дальше; retry-время из текста message."""
    import httpx
    from openai import APIStatusError

    def _resp(status, payload):
        req = httpx.Request('POST', 'https://generativelanguage.googleapis.com/x')
        return httpx.Response(status, json=payload, request=req)

    msg = ('You exceeded your current quota, please check your plan and billing details. '
           '* Quota exceeded for metric: generativelanguage.googleapis.com/'
           'generate_content_free_tier_requests, limit: 20, model: gemini-3.6-flash'
           '\nPlease retry in 17h1m40.176678811s.')
    payload = {'error': {'code': 429, 'message': msg, 'status': 'RESOURCE_EXHAUSTED',
               'details': [{'@type': 'type.googleapis.com/google.rpc.Help', 'links': []},
                           {'@type': 'type.googleapis.com/google.rpc.QuotaFailure',
                            'violations': [{'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier'}]}]}}
    quota_err = APIStatusError(message='429', response=_resp(429, payload), body=payload)
    check('плоская: 429-квота опознана',
          bot.is_quota_rate_limit(quota_err) is True, '')
    check('плоская: retry из текста трейса → TG',
          bot.format_quota_diagnostic(quota_err)
          == 'HTTP 429 · GenerateRequestsPerDayPerProjectPerModel · retry 17h01m',
          bot.format_quota_diagnostic(quota_err))
    storm = APIStatusError(message='503',
                           response=_resp(503, {'error': {'message': 'Service Unavailable'}}),
                           body={})
    check('плоская: 503 — не квота (идёт путём с повторами)',
          bot.is_quota_rate_limit(storm) is False, '')
    check('плоская: обычное исключение — не квота',
          bot.is_quota_rate_limit(ValueError('x')) is False, '')
    check('плоская: пауза проигранного круга 60с',
          APP.FULL_CIRCLE_FAIL_PAUSE_SEC == 60, APP.FULL_CIRCLE_FAIL_PAUSE_SEC)
    for raw, want in (('17h1m40.176678811s', '17h01m'), ('1m30s', '1m'),
                      ('45s', '45s'), ('24445s', '6h47m'), ('xx', 'xx')):
        check(f'плоская: retry {raw} → {want}',
              bot._short_retry_delay(raw) == want, bot._short_retry_delay(raw))
    check('503: пауза 60 с',
          APP.SERVER_OVERLOAD_PAUSE_SEC == 60, APP.SERVER_OVERLOAD_PAUSE_SEC)
    for text in ('Error code: 503 - Service Unavailable',
                 'UNAVAILABLE: server overloaded',
                 'HTTP 503: upstream overloaded'):
        check(f'503: держим ключ ({text[:24]}…)',
              bot.is_server_overloaded(text) is True, '')
    for text in ('Error code: 429 - quota exceeded',
                 'GenerateRequestsPerDayPerProjectPerModel-FreeTier',
                 'timeout awaiting response', 'Error code: 500',
                 'Error code: 502', 'Error code: 504', '', None):
        check(f'503: чужое ({str(text)[:24]}) — не держим',
              bot.is_server_overloaded(text) is False, '')


def test_gateway_quota_429():
    """429-запас OpenAI-совместимого шлюза — квота, а не «временный сбой».

    Живой случай 2026-11-08 (Token Harbor, free_tier_limit_reached): текст
    шлюза не подходил под google-шаблоны, сухой 429 уходил в ветку повторов
    и трижды долбил тот же исчерпанный ключ (10с+20с) × 5 попыток внешнего
    цикла. Минутный лимит по-прежнему идёт путём повторов.
    """
    import httpx
    from openai import APIStatusError, RateLimitError
    from types import SimpleNamespace

    gateway_msg = (
        "You've used this period's free allowance. Your next rolling "
        "7-day period starts on 11 Nov 2026 at 13:51 UTC. Use the paid "
        "model 'deepseek-v4.1-flash' to keep going, or subscribe to a "
        "Token Harbor Pass for a recurring included allowance across more "
        "models. https://tokenharbor.ai/pricing")
    payload = {'error': {'message': gateway_msg,
                         'type': 'free_tier_limit_reached',
                         'code': 'free_tier_limit_reached'}}
    req = httpx.Request('POST', 'https://tokenharbor.ai/v1/chat/completions')
    err429 = RateLimitError(
        message=f"Error code: 429 - {payload}",
        response=httpx.Response(429, json=payload, request=req),
        body=payload)

    check('шлюз: 429-запас опознан как квота',
          bot.is_quota_exceeded_error(gateway_msg) is True, '')
    check('шлюз: RateLimitError шлюза → is_quota_rate_limit',
          bot.is_quota_rate_limit(err429) is True, '')
    check('шлюз: 429 виден в тексте ошибки', '429' in str(err429), str(err429)[:60])
    for text in ('insufficient_quota', 'exceeded your current quota'):
        check(f'шлюз: квота по шаблону ({text})',
              bot.is_quota_exceeded_error(text) is True, '')

    # Минутный лимит: повтор на том же ключе лечит — не квота.
    per_minute = ('Rate limit reached for default-model on requests per min '
                  '(RPM): Limit 60, Used 60. Please try again in 1.1s.')
    pm_payload = {'error': {'message': per_minute, 'type': 'rate_limit_exceeded'}}
    pm_err = APIStatusError(
        message='429',
        response=httpx.Response(429, json=pm_payload, request=req),
        body=pm_payload)
    check('шлюз: минутный лимит — не квота',
          bot.is_quota_exceeded_error(per_minute) is False, '')
    check('шлюз: минутный лимит — RateLimitError не квота',
          bot.is_quota_rate_limit(pm_err) is False, '')

    # Поведение: сухая квота уходит наружу СРАЗУ — один запрос, без повторов.
    # Ключ у провайдера один (иначе ротация по ключам — отдельный тест).
    calls = {'n': 0}

    class _FakeClient:
        def __init__(self):
            self.chat = SimpleNamespace(completions=self)

        def with_options(self, **_kw):
            return self

        async def create(self, **_params):
            calls['n'] += 1
            raise err429

    saved = (APP.get_active_llm_client, dict(APP.LLM_API_KEYS))
    raised = False
    try:
        APP.LLM_API_KEYS = {**APP.LLM_API_KEYS, APP.LLM_PROVIDER: ['only']}
        APP.get_active_llm_client = lambda: _FakeClient()
        try:
            with _quiet():
                asyncio.get_event_loop().run_until_complete(
                    APP._execute_single_key_request(
                        {'model': 'deepseek-v4.1-flash:free'}))
        except Exception as e:
            raised = 'free_tier_limit_reached' in str(e)
    finally:
        APP.get_active_llm_client, APP.LLM_API_KEYS = saved
    check('шлюз: сухая квота — 1 запрос и наружу (без 10/20с-повторов)',
          raised and calls['n'] == 1, (raised, calls['n']))


def test_collect_order_and_parents():
    """К1/К2: ключ сортировки (date, id); родители по r не вылетают как шум."""
    msgs = [
        {'sender': 'B', 'text': 'второе', 'date': '2026-10-06 10:00:00',
         'message_id': 5, 'reply_to': None},
        {'sender': 'A', 'text': 'первое', 'date': '2026-10-06 10:00:00',
         'message_id': 3, 'reply_to': None},
        {'sender': 'C', 'text': 'раннее', 'date': '2026-10-06 09:59:59',
         'message_id': 7, 'reply_to': None},
    ]
    ordered = sorted(msgs, key=bot._message_sort_key)
    check('сортировка: (date, id)',
          [m['message_id'] for m in ordered] == [7, 3, 5],
          [m['message_id'] for m in ordered])
    # Родитель-шум, на который есть ссылка, сохраняется как контекст
    noisy = [
        {'sender': 'A', 'text': 'ok', 'date': '2026-10-06 10:00:00',
         'message_id': 10, 'reply_to': None},
        {'sender': 'B', 'text': 'развёрнутый ответ по существу вопроса', 'date': '2026-10-06 10:00:01',
         'message_id': 11, 'reply_to': 10},
        {'sender': 'C', 'text': 'ok', 'date': '2026-10-06 10:00:02',
         'message_id': 12, 'reply_to': None},
    ]
    with _quiet():
        kept = APP.optimize_messages([dict(m) for m in noisy], '193')
    kept_ids = sorted(m['message_id'] for m in kept)
    check('родитель по r не вылетает как шум', 10 in kept_ids, kept_ids)
    check('несвязанный шум вылетает', 12 not in kept_ids, kept_ids)
    # Родитель из списка исключённых остаётся, если на него есть «r»:
    # висячая ссылка оставляла цитату без источника. Без ответов
    # исключённый вылетает вместе с текстом (защита от кейса CALISTA).
    saved = APP.EXCLUDED_USERS
    APP.EXCLUDED_USERS = ['Spammer']
    try:
        excl = [
            {'sender': 'Spammer', 'text': 'длинный пост с разбором по существу темы',
             'date': '2026-10-06 10:00:00', 'message_id': 20, 'reply_to': None},
            {'sender': 'B', 'text': 'возражение с аргументами по пунктам',
             'date': '2026-10-06 10:00:01', 'message_id': 21, 'reply_to': 20},
            {'sender': 'Spammer', 'text': 'монолог без ответов и реакции чата',
             'date': '2026-10-06 10:00:02', 'message_id': 22, 'reply_to': None},
        ]
        with _quiet():
            kept2 = APP.optimize_messages([dict(m) for m in excl], '193')
        kept2_ids = sorted(m['message_id'] for m in kept2)
        check('родитель-исключённый с r остаётся', 20 in kept2_ids, kept2_ids)
        parent = next(m for m in kept2 if m['message_id'] == 20)
        check('текст родителя-исключённого цел (r разрешается)',
              parent.get('text') == 'длинный пост с разбором по существу темы',
              parent.get('text'))
        check('ответ на исключённого остаётся', 21 in kept2_ids, kept2_ids)
        check('исключённый без ответов вылетает', 22 not in kept2_ids, kept2_ids)
        # Регистр не важен: в файле CAPS, в чате — как отдаст Telegram
        APP.EXCLUDED_USERS = ['CALISTA']
        with _quiet():
            kept3 = APP.optimize_messages(
                [{'sender': 'Calista', 'text': 'развёрнутый пост по существу темы',
                  'date': '2026-10-06 10:00:00', 'message_id': 30, 'reply_to': None}],
                '193')
        check('исключение регистронезависимо',
              all(m['sender'] != 'Calista' for m in kept3),
              [m['sender'] for m in kept3])
    finally:
        APP.EXCLUDED_USERS = saved


def test_handoff():
    """Лидерство: уступаем только живому готовому более новому флагу."""
    from datetime import timezone
    now = datetime(2026, 10, 4, 10, 0, tzinfo=timezone.utc)

    def doc(run, ready, hb_sec_ago, started, retiring=False):
        hb = (now - timedelta(seconds=hb_sec_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')
        d = {'run_id': run, 'ready': ready,
             'heartbeat_utc': hb, 'watch_started_utc': started}
        if retiring:
            d['retiring'] = True
        return d

    mine = doc('111/1', True, 0, '2026-10-04T09:00:00Z')

    # Свой run_id — не уступаем
    check('handoff: свой флаг — не уступаем',
          run_once.leader_should_yield(mine, dict(mine), now) is False)
    # Нет флага — не уступаем
    check('handoff: нет флага — не уступаем',
          run_once.leader_should_yield(mine, None, now) is False)
    # Мёртвый лидер (heartbeat 30 мин при stale 300с) — не уступаем
    dead = doc('222/1', True, 1800, '2026-10-04T09:30:00Z')
    check('handoff: мёртвый лидер — не уступаем',
          run_once.leader_should_yield(mine, dead, now) is False)
    check('handoff: мёртвый — не live', run_once.leader_is_live(dead, now) is False)
    # Граница stale: 299с — жив, 301с — мёртв
    edge_live = doc('x', True, 299, '2026-10-04T09:30:00Z')
    edge_dead = doc('x', True, 301, '2026-10-04T09:30:00Z')
    check('handoff: 299с — live', run_once.leader_is_live(edge_live, now) is True)
    check('handoff: 301с — не live', run_once.leader_is_live(edge_dead, now) is False)
    # Стартущий (ready=false), но новее — НЕ уступаем, он ещё не дежурит
    starting = doc('333/1', False, 0, '2026-10-04T09:30:00Z')
    check('handoff: стартущий — не уступаем',
          run_once.leader_should_yield(mine, starting, now) is False)
    check('handoff: стартущий — live', run_once.leader_is_live(starting, now) is True)
    # Готовый новее — уступаем (передача флага)
    newer = doc('444/1', True, 0, '2026-10-04T09:30:00Z')
    check('handoff: готовый новее — уступаем',
          run_once.leader_should_yield(mine, newer, now) is True)
    # Готовый старше — не уступаем (мы новее, флаг наш)
    older = doc('000/1', True, 0, '2026-10-04T08:00:00Z')
    check('handoff: готовый старше — не уступаем',
          run_once.leader_should_yield(mine, older, now) is False)
    # Равный старт в одну секунду: побеждает больший run_id (оба не уступают —
    # дыры «остались без лидера» нет)
    tie_a = doc('aaa', True, 0, '2026-10-04T09:30:00Z')
    tie_b = doc('zzz', True, 0, '2026-10-04T09:30:00Z')
    check('handoff: tie — меньший уступает',
          run_once.leader_should_yield(tie_a, tie_b, now) is True)
    check('handoff: tie — больший остаётся',
          run_once.leader_should_yield(tie_b, tie_a, now) is False)
    # Битый heartbeat — не live, не уступаем
    broken = {'run_id': 'x', 'ready': True, 'heartbeat_utc': 'мусор',
              'watch_started_utc': '2026-10-04T09:30:00Z'}
    check('handoff: битый heartbeat — не уступаем',
          run_once.leader_should_yield(mine, broken, now) is False)

    # merge_completed: объединение, побеждает свежая дата
    merged = run_once.merge_completed({'a': '2026-10-04', 'b': '2026-10-03'},
                                      {'b': '2026-10-04', 'c': '2026-10-04'})
    check('handoff: merge union + свежая побеждает',
          merged == {'a': '2026-10-04', 'b': '2026-10-04', 'c': '2026-10-04'}, merged)

    # my_run_id: формат GitHub и локальный фолбэк (без сети)
    saved = (os.getenv('GITHUB_RUN_ID'), os.getenv('GITHUB_RUN_ATTEMPT'))
    try:
        os.environ['GITHUB_RUN_ID'] = '123'
        os.environ['GITHUB_RUN_ATTEMPT'] = '2'
        check('handoff: run_id из env', duty_github.my_run_id() == '123/2', duty_github.my_run_id())
        del os.environ['GITHUB_RUN_ID']
        os.environ.pop('GITHUB_RUN_ATTEMPT', None)
        rid = duty_github.my_run_id()
        check('handoff: локальный фолбэк', rid.startswith('local-'), rid)
        # Без токена — соло, сеть не трогаем
        os.environ.pop('GITHUB_TOKEN', None)
        check('handoff: без токена выключен', duty_github.handoff_enabled() is False)
    finally:
        for k, v in (('GITHUB_RUN_ID', saved[0]), ('GITHUB_RUN_ATTEMPT', saved[1])):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_startup_election():
    """Выборы на старте: подключается ровно один. Проигравший уходит
    в standby без Telegram; проигрыш после connect — с disconnect.
    Ручной прогон при живом лидере отклоняется без connect."""
    from datetime import timezone
    now = datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc)

    def doc(run, ready, hb_sec_ago, started, retiring=False):
        hb = (now - timedelta(seconds=hb_sec_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')
        d = {'run_id': run, 'ready': ready,
             'heartbeat_utc': hb, 'watch_started_utc': started}
        if retiring:
            d['retiring'] = True
        return d

    mine = doc('111/1', False, 0, '2026-10-14T09:58:00Z')
    newer_ready = doc('222/1', True, 0, '2026-10-14T09:59:00Z')
    check('выборы: готовый новее — уступаем',
          run_once.startup_should_yield(mine, newer_ready, now) is True)
    newer_starting = doc('222/1', False, 0, '2026-10-14T09:59:00Z')
    check('выборы: стартующий новее — уступаем',
          run_once.startup_should_yield(mine, newer_starting, now) is True)
    check('выборы: порядок готовых стартущего игнорит',
          run_once.leader_should_yield(mine, newer_starting, now) is False)
    older_ready = doc('000/1', True, 0, '2026-10-14T09:00:00Z')
    older_starting = doc('000/1', False, 0, '2026-10-14T09:00:00Z')
    check('выборы: готовый старше — не уступаем',
          run_once.startup_should_yield(mine, older_ready, now) is False)
    check('выборы: стартующий старше — не уступаем',
          run_once.startup_should_yield(mine, older_starting, now) is False)
    check('выборы: tie — меньший уступает',
          run_once.startup_should_yield(
              doc('aaa', False, 0, '2026-10-14T09:58:00Z'),
              doc('zzz', False, 0, '2026-10-14T09:58:00Z'), now) is True)
    check('выборы: свой флаг — не уступаем',
          run_once.startup_should_yield(mine, dict(mine), now) is False)
    check('выборы: нет флага — не уступаем',
          run_once.startup_should_yield(mine, None, now) is False)
    stale = doc('999/1', False, 1800, '2026-10-14T09:59:00Z')
    check('выборы: протухший стартущий — не конкурент',
          run_once.startup_should_yield(mine, stale, now) is False)
    retiring = doc('555/1', True, 0, '2026-10-14T09:59:00Z', retiring=True)
    check('выборы: retiring — не конкурент',
          run_once.startup_should_yield(mine, retiring, now) is False)

    class FakeTg:
        def __init__(self):
            self.starts = 0
            self.disconnects = 0

        async def start(self, phone=None):
            self.starts += 1

        async def disconnect(self):
            self.disconnects += 1

    class FakeMain:
        def __init__(self, tg):
            self.telegram_client = tg
            self.PHONE = 'x'
            self.PROGRESS_HOOK = None
            self._parse_suffixes = bot._parse_suffixes

    def live_doc(run, ready, started):
        return {'run_id': run, 'ready': ready,
                'heartbeat_utc': run_once._utc_str(run_once._utc_now()),
                'watch_started_utc': started}

    loop = asyncio.get_event_loop()
    saved = (duty_leader.STARTUP_BARRIER_SEC, duty_github.leader_claim,
             duty_github.leader_read, duty_github.prev_duty_heartbeat,
             duty_github.pull_state_best_effort, duty_core.load_state,
             duty_github.restore_key_cursor,
             duty_due.refresh_runtime_files_best_effort,
             duty_github.note_work_progress, duty_liveness.liveness_ensure)
    try:
        duty_leader.STARTUP_BARRIER_SEC = 0
        duty_github.leader_claim = lambda doc: True
        duty_github.prev_duty_heartbeat = lambda rid: (None, None)
        duty_github.pull_state_best_effort = lambda path: True
        duty_core.load_state = lambda path: {}
        duty_github.restore_key_cursor = lambda m, s: None
        duty_due.refresh_runtime_files_best_effort = lambda m, fresh=None: True
        duty_github.note_work_progress = lambda ds: None

        async def fake_liveness(m, ds, dest=None):
            return None
        duty_liveness.liveness_ensure = fake_liveness

        # Проигравший: конкурент новее уже на барьере — start не вызван
        tg1 = FakeTg()
        duty_github.leader_read = lambda: (
            live_doc('222/1', False, '2026-10-14T09:59:00Z'), 'sha')
        with _quiet():
            res = loop.run_until_complete(run_once._leader_startup(
                FakeMain(tg1), object(), {}, '/tmp/x.json',
                live_doc('111/1', False, '2026-10-14T09:58:00Z'), 0,
                run_once.DutyState()))
        check('выборы: проигравший — standby без connect',
              res == 'standby' and tg1.starts == 0, (res, tg1.starts))

        # Победитель: конкурентов нет — один connect, итог leader
        tg2 = FakeTg()
        duty_github.leader_read = lambda: (None, None)
        with _quiet():
            res = loop.run_until_complete(run_once._leader_startup(
                FakeMain(tg2), object(), {}, '/tmp/x.json',
                live_doc('333/1', False, '2026-10-14T09:58:00Z'), 0,
                run_once.DutyState()))
        check('выборы: победитель — leader с одним connect',
              res == 'leader' and tg2.starts == 1, (res, tg2.starts))

        # Гонка после connect: флаг у более нового — standby С disconnect
        tg3 = FakeTg()
        reads = iter([(None, None),
                      (live_doc('999/1', True, '2026-10-14T09:59:30Z'), 'sha')])
        duty_github.leader_read = lambda: next(reads)
        with _quiet():
            res = loop.run_until_complete(run_once._leader_startup(
                FakeMain(tg3), object(), {}, '/tmp/x.json',
                live_doc('111/1', False, '2026-10-14T09:58:00Z'), 0,
                run_once.DutyState()))
        check('выборы: проигрыш после connect — standby + disconnect',
              res == 'standby' and tg3.starts == 1 and tg3.disconnects == 1,
              (res, tg3.starts, tg3.disconnects))

        # Ручной прогон при живом лидере отклоняется без connect
        tg4 = FakeTg()
        saved2 = (duty_github.state_path, duty_github.handoff_enabled,
                  duty_github.leader_read)
        saved_env = (os.getenv('GITHUB_RUN_ID'),
                     os.getenv('GITHUB_RUN_ATTEMPT'))
        try:
            duty_github.state_path = lambda: '/tmp/x.json'
            duty_github.handoff_enabled = lambda: True
            os.environ['GITHUB_RUN_ID'] = '777'
            os.environ['GITHUB_RUN_ATTEMPT'] = '1'
            duty_github.leader_read = lambda: (
                live_doc('888/1', True, '2026-10-14T09:00:00Z'), 'sha')

            class Args:
                chat_id = '1'
                period = '1d'
                post_source = False
                post_tg = False

            with _quiet():
                res = loop.run_until_complete(
                    run_once.run_manual(FakeMain(tg4), Args()))
            check('ручной: при живом лидере — отказ без connect',
                  res == 1 and tg4.starts == 0, (res, tg4.starts))
        finally:
            (duty_github.state_path, duty_github.handoff_enabled,
             duty_github.leader_read) = saved2
            for k, v in (('GITHUB_RUN_ID', saved_env[0]),
                         ('GITHUB_RUN_ATTEMPT', saved_env[1])):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    finally:
        (duty_leader.STARTUP_BARRIER_SEC, duty_github.leader_claim,
         duty_github.leader_read, duty_github.prev_duty_heartbeat,
         duty_github.pull_state_best_effort, duty_core.load_state,
         duty_github.restore_key_cursor,
         duty_due.refresh_runtime_files_best_effort,
         duty_github.note_work_progress, duty_liveness.liveness_ensure) = saved


def test_duty():
    """Standby/promote, due-backoff, inbox-попытки, merge state, prune счётчиков."""
    from datetime import timezone
    now = datetime(2026, 10, 4, 10, 0, tzinfo=timezone.utc)

    def doc(run, ready, hb_sec_ago, started, retiring=False):
        hb = (now - timedelta(seconds=hb_sec_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')
        d = {'run_id': run, 'ready': ready,
             'heartbeat_utc': hb, 'watch_started_utc': started}
        if retiring:
            d['retiring'] = True
        return d

    live = doc('111/1', True, 10, '2026-10-04T09:00:00Z')
    stale = doc('111/1', True, 400, '2026-10-04T09:00:00Z')
    retiring = doc('111/1', True, 10, '2026-10-04T09:00:00Z', retiring=True)

    # Promotion: нет флага / retiring — сразу; живому — нет; протухшему —
    # только со второго подряд чтения
    check('duty: нет флага — promote', run_once.standby_should_promote(None, 0, now) is True)
    check('duty: retiring — promote', run_once.standby_should_promote(retiring, 0, now) is True)
    check('duty: живой — ждём', run_once.standby_should_promote(live, 9, now) is False)
    check('duty: 1-е протухшее чтение — ждём',
          run_once.standby_should_promote(stale, 1, now) is False)
    check('duty: 2-е протухшее чтение — promote',
          run_once.standby_should_promote(stale, 2, now) is True)

    # Due-backoff: <3 провалов — работаем; 3 свежих — пропуск 10 мин; старые (>10 мин) — снова работаем
    fresh_ts = (now - timedelta(minutes=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
    hour2_ts = (now - timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
    old_ts = (now - timedelta(hours=4)).strftime('%Y-%m-%dT%H:%M:%SZ')
    check('duty: 2 провала — работаем',
          run_once.due_skip_info({'k': {'n': 2, 'first_utc': fresh_ts}}, 'k', now) is False)
    check('duty: 3 свежих провала — пропуск',
          run_once.due_skip_info({'k': {'n': 3, 'first_utc': fresh_ts}}, 'k', now) is True)
    check('duty: 3 провала 2ч назад — снова работаем (скип 10 мин)',
          run_once.due_skip_info({'k': {'n': 3, 'first_utc': hour2_ts}}, 'k', now) is False)
    check('duty: 3 старых провала — снова работаем',
          run_once.due_skip_info({'k': {'n': 3, 'first_utc': old_ts}}, 'k', now) is False)
    check('duty: нет записи — работаем',
          run_once.due_skip_info({}, 'k', now) is False)

    # Inbox-попытки: рост до 5, exhausted на пределе; без state — финал сразу
    mem = {'state': {}}
    for i in range(1, 5):
        n, exh = run_once._attempt_bump(mem, 777)
        check(f'duty: попытка {i} — не exhausted', (n, exh) == (i, False), (n, exh))
    check('duty: номер предстоящей — 5', run_once._attempt_number(mem, 777) == 5)
    n, exh = run_once._attempt_bump(mem, 777)
    check('duty: 5-я — exhausted', (n, exh) == (5, True), (n, exh))
    check('duty: без state — финал сразу',
          run_once._attempt_bump({}, 777) == (1, True))
    run_once._attempt_clear(mem, 777)
    check('duty: clear сбрасывает', run_once._attempt_number(mem, 777) == 1)

    # merge_states: union completed + max счётчиков + свежий last_run
    local = {'completed': {'a': '2026-10-04'}, 'inbox_attempts': {'m1': {'n': 2, 'ts': 'x'}},
             'due_fails': {}, 'last_run_utc': '2026-10-04T08:00:00Z'}
    remote = {'completed': {'b': '2026-10-04'}, 'inbox_attempts': {'m1': {'n': 4, 'ts': 'y'}},
              'due_fails': {'k': {'n': 1, 'first_utc': 'z'}}, 'last_run_utc': '2026-10-04T09:00:00Z'}
    m = run_once.merge_states(local, remote)
    check('duty: merge completed union',
          m['completed'] == {'a': '2026-10-04', 'b': '2026-10-04'}, m['completed'])
    check('duty: merge attempts max', m['inbox_attempts']['m1']['n'] == 4, m['inbox_attempts'])
    check('duty: merge due_fails union', 'k' in m['due_fails'], m['due_fails'])
    check('duty: merge last_run свежий',
          m['last_run_utc'] == '2026-10-04T09:00:00Z', m['last_run_utc'])

    # prune счётчиков: старше 3 суток — вылетают, свежие — живут
    st = {'completed': {},
          'inbox_attempts': {'old': {'n': 5, 'ts': '2026-09-01T00:00:00Z'},
                             'new': {'n': 1, 'ts': _now_utc()}},
          'due_fails': {'old': {'n': 3, 'first_utc': '2026-09-01T00:00:00Z'}}}
    run_once.prune_state(st)
    check('duty: prune чистит старые счётчики',
          'old' not in st['inbox_attempts'] and 'new' in st['inbox_attempts']
          and 'old' not in st['due_fails'], st)

    # Курсор ротации при merge: побеждает максимум (без отката)
    check('duty: merge курсор max (7,3)',
          run_once.merge_states({'google_key_cursor': 3},
                                {'google_key_cursor': 7})['google_key_cursor'] == 7)
    check('duty: merge курсор max (9,4)',
          run_once.merge_states({'google_key_cursor': 9},
                                {'google_key_cursor': 4})['google_key_cursor'] == 9)

    # _verify_push: всё на месте — True без лишних PUT; дыра — повторный PUT
    saved_get = duty_github.gh_state_file_get
    saved_put = duty_github.gh_state_file_put
    puts = []
    remote_doc = {'completed': {'a': '2026-10-04'}}
    try:
        duty_github.gh_state_file_get = lambda p: (dict(remote_doc), 'sha1')
        duty_github.gh_state_file_put = lambda p, t, sha=None, message=None: (
            puts.append((p, message)) or True)
        check('duty: verify ок — True',
              duty_github._verify_push('/tmp/x', {'completed': {'a': '2026-10-04'}}) is True
              and puts == [], puts)
        check('duty: verify дыра — повторный PUT и True',
              duty_github._verify_push('/tmp/x', {'completed': {'a': '2026-10-04',
                                                             'b': '2026-10-04'}}) is True
              and len(puts) == 1 and 'verify-retry' in puts[0][1], puts)
        duty_github.gh_state_file_get = lambda p: (None, None)
        check('duty: verify без ветки — False',
              duty_github._verify_push('/tmp/x', {'completed': {'a': 'x'}}) is False)
    finally:
        duty_github.gh_state_file_get = saved_get
        duty_github.gh_state_file_put = saved_put


def test_heartbeat_loop():
    """Фоновый heartbeat бьёт по времени (не по итерациям) и останавливается отменой."""
    saved_sec = duty_leader.LEADER_HEARTBEAT_SEC
    saved_claim = duty_github.leader_claim
    saved_push = duty_github.push_state_best_effort
    saved_work = duty_github.work_claim
    calls = {'claim': 0, 'push': 0, 'work': 0}
    me = {'run_id': 't', 'ready': True, 'heartbeat_utc': 'old',
          'watch_started_utc': '2026-10-04T09:00:00Z'}
    try:
        duty_leader.LEADER_HEARTBEAT_SEC = 0.05
        duty_github.leader_claim = lambda doc: calls.__setitem__('claim', calls['claim'] + 1) or True
        duty_github.push_state_best_effort = lambda path: calls.__setitem__('push', calls['push'] + 1) or True
        duty_github.work_claim = lambda doc: calls.__setitem__('work', calls['work'] + 1) or True
        loop = asyncio.get_event_loop()

        async def run_briefly():
            task = asyncio.create_task(
                run_once._heartbeat_loop(me, '/tmp/x.json', run_once.DutyState()))
            await asyncio.sleep(0.22)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        loop.run_until_complete(run_briefly())
        check('heartbeat: claim+push бились несколько раз за 0.22с',
              calls['claim'] >= 2 and calls['push'] >= 2, calls)
        check('heartbeat: маркер прогресса едет тем же ритмом',
              calls['work'] >= 2, calls)
        check('heartbeat: метка обновлена', me['heartbeat_utc'] != 'old', me['heartbeat_utc'])
    finally:
        duty_leader.LEADER_HEARTBEAT_SEC = saved_sec
        duty_github.leader_claim = saved_claim
        duty_github.push_state_best_effort = saved_push
        duty_github.work_claim = saved_work


def test_tg_dead_watchdog():
    """Немая вахта: мёртвый Telegram — reconnect каждую итерацию,
    на пределе TG_MAX_DEAD_STREAK — retiring (standby принимает ~за минуту)."""
    from types import SimpleNamespace

    class DeadClient:
        def __init__(self):
            self.connects = 0

        def is_connected(self):
            return False

        async def connect(self):
            self.connects += 1

        async def iter_messages(self, dest, **kw):
            raise ConnectionError('Cannot send requests while disconnected')
            yield  # async-генератор: raise на первом next

    class FlakyClient(DeadClient):
        """Один обрыв, дальше reconnect чинит."""
        def __init__(self):
            super().__init__()
            self.dead = True

        def is_connected(self):
            return not self.dead

        async def connect(self):
            self.connects += 1
            self.dead = False

        async def iter_messages(self, dest, **kw):
            if self.dead:
                raise ConnectionError('Cannot send requests while disconnected')
            return
            yield

    class FakeMain:
        RESULTS_DESTINATION = 'test-inbox'
        SCHEDULE_FILE = '/tmp/opencode/test_watchdog_sched.txt'
        load_schedule = staticmethod(lambda path: [])

        def __init__(self, client):
            self.telegram_client = client

    check('watchdog: disconnect опознаётся',
          run_once._is_tg_disconnect_error(
              ConnectionError('Cannot send requests while disconnected')) is True)
    check('watchdog: чужие ошибки — не disconnect',
          run_once._is_tg_disconnect_error(ValueError('x')) is False
          and run_once._is_tg_disconnect_error(None) is False)

    loop = asyncio.get_event_loop()
    args = SimpleNamespace(watch_seconds=18000)

    # Мёртвый клиент: 5 подряд — retiring, reconnect дёргали каждый раз
    client = DeadClient()
    me = {'run_id': 't/1'}
    with _quiet():
        loop.run_until_complete(run_once._run_leader_loop(
            FakeMain(client), args, {}, '/tmp/opencode/test_watchdog_state.json',
            me, 0.01, False, run_once.DutyState(), watch_remaining=60))
    check('watchdog: 5 мёртвых итераций — retiring', me.get('retiring') is True, me)
    check('watchdog: reconnect каждую мёртвую итерацию',
          client.connects >= 5, client.connects)

    # Разовый обрыв + успешный reconnect — дежурим дальше, не сдаёмся
    flaky = FlakyClient()
    me2 = {'run_id': 't/2'}
    with _quiet():
        loop.run_until_complete(run_once._run_leader_loop(
            FakeMain(flaky), args, {}, '/tmp/opencode/test_watchdog_state.json',
            me2, 0.01, False, run_once.DutyState(), watch_remaining=0.15))
    check('watchdog: разовый обрыв — без retiring',
          me2.get('retiring') is None, me2)
    check('watchdog: reconnect был ровно один', flaky.connects == 1, flaky.connects)


def test_due_cap():
    """Кап due: за вызов — не больше max_tasks, остаток — следующими вызовами."""
    from types import SimpleNamespace
    entries = [
        {'chat_id': -101, 'hour': 6, 'minute': 0, 'period': '1d',
         'post_to_source': False, 'post_as_telegram': False},
        {'chat_id': -102, 'hour': 6, 'minute': 0, 'period': '1d',
         'post_to_source': False, 'post_as_telegram': False},
        {'chat_id': -103, 'hour': 6, 'minute': 0, 'period': '1d',
         'post_to_source': False, 'post_as_telegram': False},
    ]
    calls = []

    class FakeMain:
        # Путь-заглушка в /tmp: run_due_once теперь обновляет SCHEDULE.txt
        # перед задачами (refresh_before_command), dummy обязан быть
        # записываемым и не мусорить в корне репо.
        SCHEDULE_FILE = '/tmp/opencode/test_due_cap_sched.txt'

        @staticmethod
        def load_schedule(path):
            return entries

        @staticmethod
        async def scheduled_analysis_job(chat_id, period, post_to_source,
                                         post_as_telegram=False, **kw):
            calls.append(chat_id)
            return True

    saved_handoff = duty_github.handoff_enabled
    duty_github.handoff_enabled = lambda: False  # без сети в юнит-тесте
    path = '/tmp/opencode/test_due_cap.json'
    if os.path.exists(path):
        os.remove(path)
    state = {'completed': {}, 'last_run_utc': None}
    loop = asyncio.get_event_loop()
    try:
        with _quiet():
            r1 = loop.run_until_complete(
                run_once.run_due_once(FakeMain(), SimpleNamespace(), state, path,
                                      max_tasks=1))
            r2 = loop.run_until_complete(
                run_once.run_due_once(FakeMain(), SimpleNamespace(), state, path,
                                      max_tasks=1))
            r3 = loop.run_until_complete(
                run_once.run_due_once(FakeMain(), SimpleNamespace(), state, path,
                                      max_tasks=1))
            r4 = loop.run_until_complete(
                run_once.run_due_once(FakeMain(), SimpleNamespace(), state, path,
                                      max_tasks=1))
        check('due-кап: по одной задаче за вызов', calls == [-101, -102, -103], calls)
        check('due-кап: первые три вызова без неуспехов', (r1, r2, r3) == (0, 0, 0), (r1, r2, r3))
        check('due-кап: четвёртый — нечего делать', r4 == 0 and len(calls) == 3, (r4, calls))
        check('due-кап: все три помечены', len(state['completed']) == 3, state['completed'])
        # Без капа (ручной --due) — всё сразу одним вызовом
        calls.clear()
        state2 = {'completed': {}, 'last_run_utc': None}
        with _quiet():
            r = loop.run_until_complete(
                run_once.run_due_once(FakeMain(), SimpleNamespace(), state2, path))
        check('due-кап: без капа всё сразу', calls == [-101, -102, -103] and r == 0, calls)
    finally:
        duty_github.handoff_enabled = saved_handoff


def test_due_drain_on_start():
    """Ручной старт: --drain-all снимает кап ТОЛЬКО в первой итерации."""
    check('дренаж: по умолчанию кап 1',
          run_once.due_max_tasks(1) == run_once.MAX_DUE_PER_ITERATION,
          run_once.due_max_tasks(1))
    check('дренаж: первая итерация с флагом — без капа',
          run_once.due_max_tasks(1, True) is None)
    check('дренаж: вторая итерация снова под капом',
          run_once.due_max_tasks(2, True) == run_once.MAX_DUE_PER_ITERATION)
    check('дренаж: флаг живёт рядом с --watch',
          run_once.parse_args(['--watch', '--drain-all']).drain_all is True)


def test_telegraph_toc():
    md_two = (
        '💡 **Вспышка кори в США**\n'
        '*Ключевая идея.*\n'
        '\n'
        '[User](https://t.me/c/123/1): суть\n'
        '\n'
        '---\n'
        '\n'
        '💡 **Токен LayerZero (ZRO) & рынок**\n'
        '*Ключевая идея.*\n'
        '\n'
        '[User](https://t.me/c/123/2): суть\n'
    )
    titles = bot.extract_topic_titles(md_two)
    check('toc: разбор двух заголовков',
          titles == ['Вспышка кори в США', 'Токен LayerZero (ZRO) & рынок'], titles)
    check('toc: пустой ввод — пусто', bot.extract_topic_titles('') == [])
    check('toc: строки без эмодзи — мимо',
          bot.extract_topic_titles('Просто текст\n---\n') == [])
    check('toc: снятие разметки зеркалит ветку h3',
          bot.extract_topic_titles('💡 **A *B* C**') == ['A B C'],
          bot.extract_topic_titles('💡 **A *B* C**'))

    check('toc: слаг пробелы->дефисы',
          bot.telegraph_slug('Вспышка кори в США') == '💡-Вспышка-кори-в-США',
          bot.telegraph_slug('Вспышка кори в США'))
    check('toc: слаг держит «ёлочки» и скобки',
          bot.telegraph_slug('Угроза «жизни» (ZRO)') == '💡-Угроза-«жизни»-(ZRO)',
          bot.telegraph_slug('Угроза «жизни» (ZRO)'))
    check('toc: слаг экранирует &',
          bot.telegraph_slug('Слеш & проверка') == '💡-Слеш-&amp;-проверка',
          bot.telegraph_slug('Слеш & проверка'))

    check('toc: один топик — без содержания', bot.build_toc_html(['Один']) == '')
    check('toc: пусто — без содержания', bot.build_toc_html([]) == '')
    toc = bot.build_toc_html(titles)
    check('toc: два пункта', toc.count('<li>') == 2, toc)
    check('toc: без меток времени — голые заголовки с нумерацией',
          '<li><a href="#💡-Вспышка-кори-в-США"><b>Вспышка кори в США</b></a></li>' in toc
          and '<ol>' in toc, toc)
    check('toc: href первого', 'href="#💡-Вспышка-кори-в-США"' in toc, toc)
    check('toc: & в href с двойным экранированием',
          'href="#💡-Токен-LayerZero-(ZRO)-&amp;amp;-рынок"' in toc, toc)
    check('toc: текст пункта экранирован',
          'ZRO) &amp; рынок' in toc, toc)
    check('toc: только разрешённые API теги',
          all(bad not in toc for bad in ('<div', '<span', '<h1', '<h2', 'id=')), toc)

    html_two = bot.convert_markdown_to_html(md_two)
    check('toc: содержание в Telegraph-вёрстке',
          '<h4>Темы по популярности</h4>' in html_two and '<ol>' in html_two, html_two[:200])
    check('toc: href пережил санитарку',
          'href="#💡-Вспышка-кори-в-США"' in html_two, html_two[:400])
    check('toc: содержание до первого топика',
          html_two.index('Темы по популярности') < html_two.index('<h3'))
    md_one = '💡 **Один топик**\n*Идея.*\n'
    check('toc: один топик — без содержания',
          'Темы по популярности' not in bot.convert_markdown_to_html(md_one))
    tg_html = bot.convert_markdown_to_html(md_two, for_telegram=True)
    check('toc: Telegram-ветка — без содержания',
          'Темы по популярности' not in tg_html and '<ol>' not in tg_html, tg_html[:200])
    dup = bot.build_toc_html(['Повтор', 'Повтор'])
    check('toc: дубли — одинаковый href (прыжок на первое вхождение)',
          dup.count('href="#💡-Повтор"') == 2, dup)

    md_timed = (
        '💡 **Вспышка кори в США**\n'
        '*Ключевая идея.*\n'
        '\n'
        '- *10.08 10:24* -\n'
        '[User](https://t.me/c/123/1): суть\n'
        '\n'
        '---\n'
        '\n'
        '💡 **Токен LayerZero (ZRO) & рынок**\n'
        '*Ключевая идея.*\n'
        '\n'
        '- *10.08 11:05* -\n'
        '[User](https://t.me/c/123/2): суть\n'
    )
    entries = bot.extract_toc_entries(md_timed)
    check('toc: время первой цитаты каждого топика',
          entries == [('Вспышка кори в США', '10:24'),
                      ('Токен LayerZero (ZRO) & рынок', '11:05')], entries)
    toc_timed = bot.build_toc_html(entries)
    check('toc: пункт — жирный заголовок, время в конце обычным',
          '<li><a href="#💡-Вспышка-кори-в-США"><b>Вспышка кори в США</b> - 10:24</a></li>'
          in toc_timed, toc_timed)
    check('toc: время со спецсимволом в заголовке',
          '<b>Токен LayerZero (ZRO) &amp; рынок</b> - 11:05' in toc_timed, toc_timed)
    check('toc: нумерация списка на месте', '<ol>' in toc_timed, toc_timed)
    mixed = bot.build_toc_html([('A', '09:01'), ('B', None)])
    check('toc: без метки — голый жирный заголовок',
          '<li><a href="#💡-B"><b>B</b></a></li>' in mixed
          and '<b>A</b> - 09:01' in mixed, mixed)
    html_timed = bot.convert_markdown_to_html(md_timed)
    check('toc: время дожило до вёрстки',
          '<b>Вспышка кори в США</b> - 10:24' in html_timed, html_timed[:300])
    check('якоря: h3 несёт id тем же слагом, что ссылка содержания',
          '<h3 id="💡-Вспышка-кори-в-США">' in html_timed, html_timed[:300])
    check('якоря: id со спецсимволом экранирован как href',
          '<h3 id="💡-Токен-LayerZero-(ZRO)-&amp;amp;-рынок">' in html_timed,
          html_timed[:600])
    hrefs = re.findall(r'<li><a href="(#[^"]+)">', html_timed)
    check('якоря: каждой ссылке содержания есть парный h3',
          len(hrefs) == 2
          and all(f'<h3 id="{h[1:]}">' in html_timed for h in hrefs), hrefs)
    check('якоря: Telegram-ветка — без h3 и id',
          '<h3' not in tg_html and 'id=' not in tg_html, tg_html[:200])
    dup_html = bot.convert_markdown_to_html('💡 **Повтор**\n*Идея.*\n\n---\n\n💡 **Повтор**\n*Идея.*\n')
    check('якоря: дубли — одинаковый id (прыжок на первое, как href)',
          dup_html.count('<h3 id="💡-Повтор">') == 2, dup_html[:200])


def test_telegraph_link_stars():
    # Инцидент 08.10: ник со звездой («Head (Mr.D)*») в цитатах одного
    # абзаца спаривался через *курсив* и рвал скобки ссылок — незакрытый
    # <a> глотал весь остаток второй части публикации.
    md = (
        '💡 **Токен Ketkes (Киткеш)**\n'
        '*Идея.*\n'
        '\n'
        '[Head (Mr.D)*](https://t.me/c/123/1): раз\n'
        '[Unknown](https://t.me/c/123/2): два\n'
        '[Head (Mr.D)](https://t.me/c/123/3): три\n'
        '[Unknown](https://t.me/c/123/4): четыре\n'
        '[Head (Mr.D)*](https://t.me/c/123/5): пять\n'
        '\n'
        '---\n'
        '\n'
        '💡 **Второй топик**\n'
        '*Идея два.*\n'
        '\n'
        '[User](https://t.me/c/123/6): шесть\n'
    )
    html = bot.convert_markdown_to_html(md)
    # 6 цитат + 2 ссылки содержания.
    check('звёзды: все 8 ссылок закрыты', html.count('</a>') == 8, html)
    check('звёзды: ники со звездой целы',
          html.count('Head (Mr.D)*</a>') == 2, html)
    check('звёзды: без кривой вложенности',
          '<i></a>' not in html and '</i></a>' not in html, html)
    check('звёзды: второй топик не проглочен',
          'шесть' in html
          and html.index('<h3 id="💡-Второй-топик">💡 <b>Второй топик</b></h3>') > html.index('четыре'),
          html[:120])
    tg = bot.convert_markdown_to_html(md, for_telegram=True)
    check('звёзды: Telegram-ветка — все ссылки закрыты',
          tg.count('</a>') == 6, tg)

    # Страховка вложенности: разрыв чинится на месте, а не глотает документ.
    broken = '<p><a href="u1">x<i></a>y</p><p>tail</p>'
    check('nesting: разрыв закрыт на месте',
          bot.fix_html_nesting(broken) == '<p><a href="u1">x<i></i></a>y</p><p>tail</p>',
          bot.fix_html_nesting(broken))
    check('nesting: stray-закрытие выкинуто',
          bot.fix_html_nesting('<p>a</i>b</p>') == '<p>ab</p>',
          bot.fix_html_nesting('<p>a</i>b</p>'))

    check('этапы: 1 этап', bot.plural_stages(1) == 'этап', bot.plural_stages(1))
    check('этапы: 2 этапа', bot.plural_stages(2) == 'этапа', bot.plural_stages(2))
    check('этапы: 4 этапа', bot.plural_stages(4) == 'этапа', bot.plural_stages(4))
    check('этапы: 5 этапов', bot.plural_stages(5) == 'этапов', bot.plural_stages(5))
    check('этапы: 11 этапов', bot.plural_stages(11) == 'этапов', bot.plural_stages(11))
    check('этапы: 21 этап', bot.plural_stages(21) == 'этап', bot.plural_stages(21))
    check('этапы: 22 этапа', bot.plural_stages(22) == 'этапа', bot.plural_stages(22))


def test_telegraph_part_nav():
    # Навигация по частям: «назад» сверху, «вперёд» снизу перед подписью.
    footer = '\n---\ncreated by [ChatSumBot](https://github.com/Hohlas/ChatSum) \n'
    body = '💡 **Тема**\n*Идея.*\n'
    b = bot.build_part_page_content

    check('nav: единственная часть — без ссылок', b(body, footer) == body + footer,
          repr(b(body, footer)))
    only_prev = b(body, footer, prev_part=(2, 'https://telegra.ph/P2'))
    check('nav: назад сверху, жирным заглавными',
          only_prev.startswith('**[← ЧАСТЬ 2](https://telegra.ph/P2)**\n\n'), only_prev)
    check('nav: без следующей — внизу пусто', '→' not in only_prev, only_prev)
    both = b(body, footer, prev_part=(2, 'https://telegra.ph/P2'),
             next_part=(4, 'https://telegra.ph/P4'))
    check('nav: вперёд внизу отдельным абзацем',
          '\n\n**[ЧАСТЬ 4 →](https://telegra.ph/P4)**\n' in both, both)
    check('nav: порядок назад-тело-вперёд-подпись',
          both.index('ЧАСТЬ 2') < both.index('💡') < both.index('ЧАСТЬ 4') < both.index('created by'),
          both)

    check('path: из адреса страницы', bot.telegraph_path('https://telegra.ph/CHast-1-10-27')
          == 'CHast-1-10-27')
    check('path: пустой адрес', bot.telegraph_path(None) == '')

    html = bot.convert_markdown_to_html(both)
    check('nav: обе ссылки выжили санитарку',
          html.count('href="https://telegra.ph/') == 2, html)
    check('nav: ссылки до и после тела',
          html.index('ЧАСТЬ 2') < html.index('<h3') < html.index('ЧАСТЬ 4'), html)
    check('nav: на странице ссылки жирные и отдельными абзацами',
          html.count('<b><a href="https://telegra.ph/') == 2
          and '<p><b><a href="https://telegra.ph/P2">← ЧАСТЬ 2</a></b></p>' in html
          and '<p><b><a href="https://telegra.ph/P4">ЧАСТЬ 4 →</a></b></p>' in html,
          html)


def test_telegraph_payload_limit():
    """Размер части меряется нагрузкой API (JSON узлов), а не байтами HTML.

    Инцидент 07.11.2026: часть с 49265 байт HTML отвергнута с CONTENT_TOO_BIG.
    Живой замер API: 65512 байт нагрузки принято, 65541 — отклонено
    (предел 65536 = 64 КиБ). На саммари с обилием ссылок JSON примерно в
    1.3 раза больше HTML, поэтому порог 50000 «по HTML» не защищал.
    """
    md = (
        '💡 **Тема**\n'
        '*Идея.*\n\n'
        + '\n'.join(f'[User{i}](https://t.me/c/1/{i}): строка текста номер {i}'
                    for i in range(40))
        + '\n'
    )
    html = bot.convert_markdown_to_html(md)
    size = bot.telegraph_payload_size(html)
    expected = len(json.dumps(html_to_nodes(html), ensure_ascii=False,
                              separators=(',', ':')).encode('utf-8'))
    check('payload: совпадает с нагрузкой библиотеки', size == expected, (size, expected))
    check('payload: JSON больше HTML на ссылках',
          size > len(html.encode('utf-8')), (size, len(html.encode('utf-8'))))
    check('payload: пустой HTML — мизер', bot.telegraph_payload_size('') < 10,
          bot.telegraph_payload_size(''))
    check('payload: наш порог ниже предела API',
          bot.MAX_TELEGRAPH_PAYLOAD < 65536, bot.MAX_TELEGRAPH_PAYLOAD)

    footer = '\n---\ncreated by [ChatSumBot](https://github.com/Hohlas/ChatSum) \n'
    with_nav = bot.build_part_page_content(
        '💡 **Тема**\nтекст', footer,
        prev_part=(1, 'https://telegra.ph/CHast-1-11-07'),
        next_part=(3, 'https://telegra.ph/CHast-3-11-07'))
    overhead = (bot.telegraph_payload_size(bot.convert_markdown_to_html(with_nav))
                - bot.telegraph_payload_size(bot.convert_markdown_to_html('💡 **Тема**\nтекст' + footer)))
    check('payload: ссылки «назад/вперёд» укладываются в запас',
          0 < overhead < 65536 - bot.MAX_TELEGRAPH_PAYLOAD, overhead)

    class FakeTooBig:
        def create_page(self, **kwargs):
            raise TelegraphException('CONTENT_TOO_BIG')

    loop = asyncio.get_event_loop()
    raised = False
    with _quiet():
        try:
            loop.run_until_complete(bot.publish_to_telegraph(
                'Заголовок', '💡 **Тема**\nтекст',
                telegraph_client=FakeTooBig(), raise_too_big=True))
        except bot.TelegraphContentTooBig:
            raised = True
        r = loop.run_until_complete(bot.publish_to_telegraph(
            'Заголовок', '💡 **Тема**\nтекст', telegraph_client=FakeTooBig()))
    check('too_big: выброшено исключение для переразбиения', raised)
    check('too_big: без флага — прежнее поведение (None)', r is None, r)


def test_html_report_spoilers():
    # Локальный HTML-отчёт: список тем заменён спойлерами под заголовками.
    content = (
        '*(26.10 04:33 - 27.10 04:06)*\n\n'
        '💡 **Тема один**\n*Идея.*\n\n- *26.10 17:00* -\n'
        '[U](https://t.me/c/1/1): текст один\n\n---\n\n'
        '💡 **Тема два**\n*Идея два.*\n\n- *27.10 00:20* -\n'
        '[U](https://t.me/c/1/2): текст два\n'
        '\n---\ncreated by [ChatSumBot](https://github.com/Hohlas/ChatSum) \n'
    )
    b = bot.build_html_report_body

    body = b(content)
    check('spoiler: заголовок блока тем один', body.count('<h4>Темы по популярности</h4>') == 1, body)
    check('spoiler: список-оглавление убран', '<ol>' not in body and '<li>' not in body, body[:200])
    check('spoiler: по спойлеру на тему', body.count('<details>') == 2
          and body.count('</details>') == 2, body)
    check('spoiler: заголовок темы в строке спойлера',
          '<summary><b>Тема один</b> - 17:00</summary>' in body, body)
    check('spoiler: текст темы спрятан', body.index('текст один') > body.index('<summary><b>Тема один'),
          body)
    check('spoiler: метка времени не дублируется в теле',
          '— 26.10 17:00 —' not in body, body)
    check('spoiler: вводная строка периода вне спойлеров',
          body.index('27.10 04:06') < body.index('<details>'), body[:200])
    check('spoiler: подпись бота после спойлеров',
          body.index('created by') > body.index('</details>'), body[-200:])
    check('spoiler: разделитель тем не стал <hr> внутри спойлера',
          body.count('<hr>') == 0, body)
    check('spoiler: заголовок темы не остался в теле', '<h3' not in body, body)

    one = b('💡 **Единственная**\n*Идея.*\n\n[U](https://t.me/c/1/7): текст\n')
    check('spoiler: одна тема — без заголовка блока',
          '<h4>' not in one and '<details>' in one, one)
    tricky = b('💡 **Слеш & <проверка>**\n*Идея.*\n')
    check('spoiler: заголовок экранирован',
          '<b>Слеш &amp; &lt;проверка&gt;</b>' in tricky, tricky)
    check('spoiler: пустой ввод — пусто', b('') == '', repr(b('')))


def test_dedupe_topics():
    def blk(name, *ids):
        cites = '\n'.join(f'[{name}](https://t.me/c/1/{i}): суть' for i in ids)
        return f'💡 **{name}**\n*Идея.*\n\n{cites}'

    d = bot.dedupe_topics_across_chunks

    one = [(1, 10, blk('A', 1) + '\n---\n' + blk('B', 2), False)]
    check('dedupe: один чанк — без изменений', d(one) == one, d(one))

    c1 = (1, 10, blk('A', 1) + '\n---\n' + blk('B', 2), False)
    c2 = (8, 20, blk('A2', 1) + '\n---\n' + blk('C', 3), False)
    out = d([c1, c2])
    check('dedupe: дубль с подмножеством id удалён',
          'A2' not in out[1][2] and 'C' in out[1][2], out[1][2])
    check('dedupe: первая (ранняя) тема сохранена',
          'B' in out[0][2] and 'A' in out[0][2], out[0][2])

    # надмножество — не дубль, сохраняем
    c3 = (8, 20, blk('A2', 1, 9) + '\n---\n' + blk('C', 3), False)
    out3 = d([c1, c3])
    check('dedupe: надмножество id сохранено', 'A2' in out3[1][2], out3[1][2])

    # не более одного удаления на пару чанков
    c4 = (8, 20,
          blk('D1', 1) + '\n---\n' + blk('D2', 2) + '\n---\n' + blk('E', 3), False)
    out4 = d([c1, c4])
    check('dedupe: не более одного удаления на пару чанков',
          'D1' not in out4[1][2] and 'D2' in out4[1][2] and 'E' in out4[1][2],
          out4[1][2])

    # три чанка: по одному контролю на каждую пару (2 удаления на 3 чанка)
    t1 = (1, 10, blk('A', 1), False)
    t2 = (8, 20, blk('dup1', 1) + '\n---\n' + blk('B', 2), False)
    t3 = (18, 30, blk('dup2', 2) + '\n---\n' + blk('C', 3), False)
    out5 = d([t1, t2, t3])
    check('dedupe: 3 чанка — по одному контролю на пару',
          'dup1' not in out5[1][2] and 'dup2' not in out5[2][2]
          and 'B' in out5[1][2] and 'C' in out5[2][2], out5)

    # тема без ссылок сохраняется (дедуп невозможен)
    c5 = (8, 20, '💡 **Без ссылок**\n*Идея.*', False)
    out6 = d([c1, c5])
    check('dedupe: блок без ссылок сохранён', 'Без ссылок' in out6[1][2], out6[1][2])

    # ошибочная часть не трогается
    err = (8, 20, '⚠️ Чанк пропущен', True)
    out7 = d([c1, err])
    check('dedupe: ошибочный чанк не тронут', out7[1] == err, out7[1])


def test_rank_topics_by_importance():
    def blk(name, *ids):
        cites = '\n'.join(f'[{name}](https://t.me/c/1/{i}): суть' for i in ids)
        return f'💡 **{name}**\n*Идея.*\n\n{cites}'

    def m(mid, sender, nwords, reply_to=None):
        return {'message_id': mid, 'sender': sender,
                'text': ' '.join(['слово'] * nwords), 'reply_to': reply_to}

    def title(b):
        return b.split('**')[1]

    # Широкое обсуждение: 5 авторов по 100 слов + ответы 4 авторов.
    msgs = [m(100 + i, f'U{i}', 100) for i in range(5)]
    msgs += [m(200 + i, f'R{i}', 10, reply_to=100 + i) for i in range(4)]
    # Монолог: один автор, 500 слов.
    msgs.append(m(1, 'Solo', 500))
    # Флуд-плоскость: 20 однострочек по 5 слов от 3 авторов, без ответов.
    for i in range(20):
        msgs.append(m(10 + i, f'F{i % 3}', 5))
    lookup = {x['message_id']: {'sender': x['sender'], 'text': x['text'],
                                'reply_to': x['reply_to']} for x in msgs}

    broad = blk('Broad', 100, 101, 102, 103, 104)
    mono = blk('Mono', 1)
    flood = blk('Flood', 10, 11)
    ordered = bot.rank_topic_blocks([mono, flood, broad], lookup)
    check('rank: широкое выше монолога выше флуда',
          [title(b) for b in ordered] == ['Broad', 'Mono', 'Flood'],
          [round(bot.topic_importance_score(
              {int(x) for x in __import__('re').findall(
                  r'https://t\.me/c/\d+/(\d+)', b)}, lookup), 2) for b in ordered])

    # Глушение накрутки: 19 ответов одного автора весят как 1 отвечающий,
    # а 19 ответов 19 авторов — на порядок больше (считаем уникальных,
    # а не сырое число ответов).
    same = {50: {'sender': 'A', 'text': 'слово ' * 50, 'reply_to': None}}
    same.update({60 + i: {'sender': 'B', 'text': 'слово ' * 5, 'reply_to': 50}
                         for i in range(19)})
    diff = {50: {'sender': 'A', 'text': 'слово ' * 50, 'reply_to': None}}
    diff.update({60 + i: {'sender': f'B{i}', 'text': 'слово ' * 5, 'reply_to': 50}
                         for i in range(19)})
    s_same = bot.topic_importance_score({50}, same)
    s_diff = bot.topic_importance_score({50}, diff)
    check('rank: уникальные отвечающие давят накрутку',
          s_diff > 5 * s_same, (round(s_same, 2), round(s_diff, 2)))

    # Тема без ответов не обнуляется (старый дефект: ln(1+0) = 0).
    check('rank: тема без ответов имеет балл > 0',
          bot.topic_importance_score({1}, lookup) > 0,
          bot.topic_importance_score({1}, lookup))

    # Блоки без ссылок тонут в конец, сохраняя взаимный порядок.
    no_a = '💡 **Без ссылок A**\n*Идея.*'
    no_b = '💡 **Без ссылок B**\n*Идея.*'
    ordered2 = bot.rank_topic_blocks([no_a, broad, no_b], lookup)
    check('rank: блоки без ссылок в конце, порядок стабилен',
          [title(b) for b in ordered2] == ['Broad', 'Без ссылок A', 'Без ссылок B'],
          [title(b) for b in ordered2])

    # Равные баллы: исходный порядок держится.
    twin1 = blk('Twin1', 1)
    twin2 = blk('Twin2', 1)
    check('rank: ничья — порядок модели сохранён',
          [title(b) for b in bot.rank_topic_blocks([twin1, twin2], lookup)]
          == ['Twin1', 'Twin2'])

    # Неизвестные ID: балл 0, без падения.
    ghost = blk('Ghost', 999999)
    check('rank: неизвестные ID дают 0',
          bot.topic_importance_score({999999}, lookup) == 0.0)
    check('rank: неизвестные ID не роняют сортировку',
          len(bot.rank_topic_blocks([ghost, broad], lookup)) == 2)

    # sort_topics_in_summary_text: один блок — без изменений дословно.
    check('sort-text: один блок не тронут',
          bot.sort_topics_in_summary_text(mono, lookup) == mono)
    two = mono + '\n---\n' + broad
    check('sort-text: два блока переупорядочены',
          bot.sort_topics_in_summary_text(two, lookup) == broad + '\n---\n' + mono,
          bot.sort_topics_in_summary_text(two, lookup)[:60])
    check('sort-text: текст без цитат не тронут',
          bot.sort_topics_in_summary_text('💡 **A**\n*Идея.*\n---\nX', lookup)
          == '💡 **A**\n*Идея.*\n---\nX')
    check('sort-text: пусто/None безопасны',
          bot.sort_topics_in_summary_text('', lookup) == ''
          and bot.sort_topics_in_summary_text(None, lookup) is None)

    # build_message_lookup: перехлёст чанков схлопывается по id.
    dup = m(7, 'U', 3)
    lk = bot.build_message_lookup([([dup], 1, 1), ([dup], 1, 1)])
    check('lookup: дубли id схлопываются', lk == {
        7: {'sender': 'U', 'text': 'слово слово слово', 'reply_to': None}}, lk)

    # Сквозная: важная тема второго чанка всплывает первой после склейки.
    from types import SimpleNamespace
    real_exec = APP.execute_gemini_request
    real_pause = APP.CHUNK_DELAY_SECONDS
    APP.CHUNK_DELAY_SECONDS = 0
    try:
        class FakeResp:
            def __init__(self, text):
                self.choices = [SimpleNamespace(
                    message=SimpleNamespace(content=text))]

        lo = blk('Low', 1)
        hi = blk('High', 2, 3)

        async def fake(params, **kw):
            fake.n += 1
            return FakeResp(lo if fake.n == 1 else hi)
        fake.n = 0
        APP.execute_gemini_request = fake
        ch1 = ([m(1, 'Solo', 5)], 1, 1)
        ch2 = ([m(2, 'A', 100), m(3, 'B', 100),
                m(4, 'C', 10, reply_to=2), m(5, 'D', 10, reply_to=3)], 2, 5)
        loop = asyncio.get_event_loop()
        with _quiet():
            combined, _ = loop.run_until_complete(
                APP.create_summary([ch1, ch2], '1', model='test-model'))
        check('rank e2e: тема 2-го чанка первая после склейки',
              'High' in combined and 'Low' in combined
              and combined.index('High') < combined.index('Low'),
              combined[:200])

        # Сквозная одночанковая: тот же ранкер внутри единственного чанка.
        async def fake2(params, **kw):
            return FakeResp(lo + '\n---\n' + hi)
        APP.execute_gemini_request = fake2
        ch = ([m(1, 'Solo', 5), m(2, 'A', 100), m(3, 'B', 100),
               m(4, 'C', 10, reply_to=2), m(5, 'D', 10, reply_to=3)], 1, 5)
        with _quiet():
            single, _ = loop.run_until_complete(
                APP.create_summary([ch], '1', model='test-model'))
        check('rank e2e: один чанк переупорядочен',
              single.index('High') < single.index('Low'), single[:120])
    finally:
        APP.execute_gemini_request = real_exec
        APP.CHUNK_DELAY_SECONDS = real_pause


def test_chunk_rebalance():
    def m(mid, text_len):
        return {'message_id': mid, 'text': 'x' * text_len}

    check('overlap: абсолютный дефолт (60k -> 3000)',
          bot.chunk_overlap_for(60000) == 3000, bot.chunk_overlap_for(60000))
    check('overlap: не растёт с размером чанка',
          bot.chunk_overlap_for(100000) == 3000, bot.chunk_overlap_for(100000))
    check('overlap: потолок 1/4 на малых лимитах',
          bot.chunk_overlap_for(8000) == 2000, bot.chunk_overlap_for(8000))
    check('overlap: CHUNK_OVERLAP_CHARS абсолютный',
          APP.CHUNK_OVERLAP_CHARS == 3000, APP.CHUNK_OVERLAP_CHARS)

    # 9 сообщений по 100 символов + одно на 151 => жадная нарезка даёт
    # чанки 900 и 251 символа; меньший делит сумму как 0.22, хуже 60/40.
    msgs = [m(i, 68) for i in range(1, 10)] + [m(10, 113)]
    chunks = bot.split_messages_by_chars(msgs, max_chars=1000, overlap_chars=100)
    check('rebalance: число чанков сохранено', len(chunks) == 2, len(chunks))
    last_size = bot.estimate_messages_size(chunks[1][0])
    first_size = bot.estimate_messages_size(chunks[0][0])
    check('rebalance: последний чанк больше не огрызок', last_size >= 500, last_size)
    check('rebalance: два чанка примерно равны', abs(first_size - last_size) <= 60,
          (first_size, last_size))
    check('rebalance: границы пересчитаны',
          (chunks[0][1], chunks[0][2], chunks[1][1], chunks[1][2]) == (1, 6, 6, 10),
          (chunks[0][1:], chunks[1][1:]))
    check('rebalance: перехлёст между чанками сохранён',
          chunks[1][0][0]['message_id'] == msgs[5]['message_id'],
          chunks[1][0][0].get('message_id'))

    # косая пара хуже 60/40 (200/651, доля 0.24) пересобирается в те же (1,6,6,10)
    ch_skewed = [
        ([m(1, 68), m(2, 68)], 1, 3),
        ([m(5, 68), m(6, 68), m(7, 68), m(8, 68), m(9, 68), m(10, 113)], 3, 9),
    ]
    rebalanced = bot.rebalance_last_two_chunks(ch_skewed, msgs, 1000, 100)
    check('rebalance: косая пара 60/40 выровнена',
          (rebalanced[0][1], rebalanced[0][2],
           rebalanced[1][1], rebalanced[1][2]) == (1, 6, 6, 10),
          (rebalanced[0][1:], rebalanced[1][1:]))
    # ровная пара в пределах 60/40 (400/551, доля 0.42) не трогается
    ch_even = [
        ([m(1, 68), m(2, 68), m(3, 68), m(4, 68)], 1, 4),
        ([m(5, 68), m(6, 68), m(7, 68), m(8, 68), m(10, 113)], 4, 9),
    ]
    check('rebalance: ровная пара 60/40 не тронута',
          bot.rebalance_last_two_chunks(ch_even, msgs, 1000, 100) is ch_even)
    check('rebalance: один чанк не трогается',
          bot.rebalance_last_two_chunks([(msgs, 1, 10)], msgs, 1000, 100)[0][0] is msgs)

    # Инвариант: в исходный чат — только полностью успешное саммари.
    # Отчёты с ошибками API уходят только в группу (кейс 09.10: саммари
    # с «⚠️ Ошибки API» попало в исходный чат).
    check('source-post: чистый успех — можно',
          bot.source_post_allowed(True, []) is True)
    check('source-post: флаг выключен — нельзя',
          bot.source_post_allowed(False, []) is False)
    check('source-post: есть ошибки API — нельзя',
          bot.source_post_allowed(True, ['❌ модель недоступна']) is False)
    check('source-post: часть не опубликована — нельзя',
          bot.source_post_allowed(True, [], 1) is False)
    check('source-post: всё опубликовано, ошибок нет — можно',
          bot.source_post_allowed(True, [], 0) is True)


def test_chunk_redrive():
    # Добой битых чанков (вариант C, 09.10): точечный всплеск перегрузки —
    # дырка досчитывается одной попыткой после паузы; счётчики чистятся.
    # Квота/затяжной шторм — добоя нет (паузой не лечатся, 503 жжёт лимит).
    from types import SimpleNamespace

    def fake_msg(mid, sender):
        return {'message_id': mid, 'sender': sender,
                'date': '2026-10-09 10:00:00', 'text': f'текст {mid}'}

    chunks = [
        ([fake_msg(1, 'U1')], 1, 1),
        ([fake_msg(2, 'U2')], 2, 2),
    ]
    good1 = '💡 **Тема один**\n*Идея один.*\n\n[U1](https://t.me/c/1/1): суть один\n'
    good2 = '💡 **Тема два**\n*Идея два.*\n\n[U2](https://t.me/c/1/2): суть два\n'

    class FakeResp:
        def __init__(self, text):
            self.choices = [SimpleNamespace(message=SimpleNamespace(content=text))]

    real_exec = APP.execute_gemini_request
    real_redrive_pause = APP.CHUNK_REDRIVE_PAUSE_SEC
    real_chunk_pause = APP.CHUNK_DELAY_SECONDS
    APP.CHUNK_REDRIVE_PAUSE_SEC = 0
    APP.CHUNK_DELAY_SECONDS = 0
    try:
        calls = []

        async def flaky(params, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise Exception('boom-spike')
            return FakeResp(good2 if len(calls) == 2 else good1)

        APP.execute_gemini_request = flaky
        loop = asyncio.get_event_loop()
        combined, usage = loop.run_until_complete(
            APP.create_summary(chunks, '1', model='test-model'))
        check('redrive: дырка досчитана',
              'Тема один' in combined and 'Тема два' in combined, combined[:200])
        check('redrive: тел ошибок не осталось',
              '❌' not in combined and usage['errors'] == [], usage['errors'])
        check('redrive: три запроса (2 чанка + 1 добой)', len(calls) == 3, len(calls))

        # Добой не помог — ошибка остаётся, попыток больше нет (4 запроса).
        calls2 = []

        async def always_fail(params, **kw):
            calls2.append(1)
            raise Exception('still-down')

        APP.execute_gemini_request = always_fail
        combined2, usage2 = loop.run_until_complete(
            APP.create_summary(chunks, '1', model='test-model'))
        check('redrive: неубиваемая ошибка остаётся',
              combined2.count('❌') == 2 and len(usage2['errors']) == 2,
              (combined2.count('❌'), usage2['errors']))
        check('redrive: ровно одна попытка добоя на чанк', len(calls2) == 4, len(calls2))

        # Стоп-флаг перегрузки — добоя нет вообще (1 запрос, второй чанк пропущен).
        calls3 = []

        def no_json():
            raise Exception('no json')

        fake_http = SimpleNamespace(
            status_code=503, request=object(), headers={},
            text='UNAVAILABLE: backend overloaded', json=no_json)

        async def overloaded(params, **kw):
            calls3.append(1)
            raise bot.APIStatusError('overloaded', response=fake_http, body=None)

        APP.execute_gemini_request = overloaded
        combined3, usage3 = loop.run_until_complete(
            APP.create_summary(chunks, '1', model='test-model'))
        check('redrive: шторм 503 — добоя нет',
              len(calls3) == 1 and 'Чанк пропущен' in combined3,
              (len(calls3), combined3[:200]))
        check('redrive: шторм 503 — ошибки учтены', len(usage3['errors']) == 1,
              usage3['errors'])
    finally:
        APP.execute_gemini_request = real_exec
        APP.CHUNK_REDRIVE_PAUSE_SEC = real_redrive_pause
        APP.CHUNK_DELAY_SECONDS = real_chunk_pause


def test_resume_cache():
    # Досчёт частичных сводок: удачный чанк прошлой попытки переиспользуется
    # (в API не ходим), битый досчитывается; сдвинувшаяся нарезка — заново.
    from types import SimpleNamespace

    def fake_msg(mid, sender):
        return {'message_id': mid, 'sender': sender,
                'date': '2026-10-09 10:00:00', 'text': f'текст {mid}'}

    chunks = [
        ([fake_msg(1, 'U1')], 1, 1),
        ([fake_msg(2, 'U2')], 2, 2),
    ]
    good1 = '💡 **Тема один**\n*Идея один.*\n\n[U1](https://t.me/c/1/1): суть один\n'
    good2 = '💡 **Тема два**\n*Идея два.*\n\n[U2](https://t.me/c/1/2): суть два\n'

    class FakeResp:
        def __init__(self, text):
            self.choices = [SimpleNamespace(message=SimpleNamespace(content=text))]

    def no_json():
        raise Exception('no json')

    fake_http = SimpleNamespace(
        status_code=503, request=object(), headers={},
        text='UNAVAILABLE: backend overloaded', json=no_json)

    real_exec = APP.execute_gemini_request
    real_redrive_pause = APP.CHUNK_REDRIVE_PAUSE_SEC
    real_chunk_pause = APP.CHUNK_DELAY_SECONDS
    APP.CHUNK_REDRIVE_PAUSE_SEC = 0
    APP.CHUNK_DELAY_SECONDS = 0
    loop = asyncio.get_event_loop()
    try:
        APP._resume_cache.clear()

        # Отпечаток: нет id — None; порядок id значим.
        check('resume: fp без id — None',
              bot._chunk_fingerprint([{'sender': 'U'}]) is None,
              bot._chunk_fingerprint([{'sender': 'U'}]))
        check('resume: fp по message_id',
              bot._chunk_fingerprint(chunks[0][0]) == (1,),
              bot._chunk_fingerprint(chunks[0][0]))

        # Попытка 1: чанк 1 ок, чанк 2 — 503 (стоп-флаг, добоя нет).
        calls = []

        async def storm_then_heal(params, **kw):
            calls.append(1)
            if len(calls) == 1:
                return FakeResp(good1)
            if len(calls) == 2:
                raise bot.APIStatusError('overloaded', response=fake_http, body=None)
            return FakeResp(good2)

        APP.execute_gemini_request = storm_then_heal
        with _quiet():
            combined1, usage1 = loop.run_until_complete(
                APP.create_summary(chunks, '1', model='test-model',
                                   resume_key='test-resume-1'))
        check('resume: попытка 1 частичная',
              len(usage1['errors']) == 1 and 'Тема один' in combined1,
              (usage1['errors'], combined1[:100]))
        check('resume: попытка 1 — два запроса', len(calls) == 2, len(calls))

        # Попытка 2 с тем же ключом: чанк 1 из кэша, чанк 2 досчитан.
        with _quiet():
            combined2, usage2 = loop.run_until_complete(
                APP.create_summary(chunks, '1', model='test-model',
                                   resume_key='test-resume-1'))
        check('resume: попытка 2 — один запрос (второй чанк)',
              len(calls) == 3, len(calls))
        check('resume: попытка 2 полная',
              'Тема один' in combined2 and 'Тема два' in combined2
              and usage2['errors'] == [],
              (combined2[:150], usage2['errors']))
        check('resume: токены кэша приплюсованы',
              usage2['total_tokens'] >= usage1['total_tokens'],
              (usage1['total_tokens'], usage2['total_tokens']))

        # detail: позиции ошибок для маркировки диапазонов.
        detail = []
        APP.execute_gemini_request = storm_then_heal
        calls.clear()
        with _quiet():
            loop.run_until_complete(
                APP.create_summary(chunks, '1', model='test-model',
                                   resume_key='test-resume-2', detail=detail))
        check('resume: detail отмечает битый чанк',
              detail == [(1, 1, False), (2, 2, True)], detail)

        # Сдвинувшаяся нарезка: запись есть, но отпечатки не совпали —
        # кэш не применим, всё считается заново (2 свежих запроса).
        calls.clear()
        with _quiet():
            loop.run_until_complete(
                APP.create_summary(chunks, '1', model='test-model',
                                   resume_key='test-resume-3'))
        shifted = [
            ([fake_msg(11, 'U1')], 1, 1),
            ([fake_msg(12, 'U2')], 2, 2),
        ]
        calls.clear()
        with _quiet():
            combined3, usage3 = loop.run_until_complete(
                APP.create_summary(shifted, '1', model='test-model',
                                   resume_key='test-resume-3'))
        check('resume: сдвиг — полный пересчёт без переиспользования',
              len(calls) == 2, len(calls))
        check('resume: сдвиг — тоже частичный (шторм в моке)',
              len(usage3['errors']) == 1 and 'Тема один' in combined3,
              (usage3['errors'], combined3[:100]))

        # Жизненным циклом записи владеет run_analysis (успех/тотал — drop):
        # create_summary только кладёт, не чистит.
        check('resume: успех не трогает чужой слой (чистит run_analysis)',
              'test-resume-1' in APP._resume_cache, list(APP._resume_cache))
        APP.resume_cache_drop('test-resume-1')
        check('resume: drop чистит ключ',
              'test-resume-1' not in APP._resume_cache, list(APP._resume_cache))
    finally:
        APP.execute_gemini_request = real_exec
        APP.CHUNK_REDRIVE_PAUSE_SEC = real_redrive_pause
        APP.CHUNK_DELAY_SECONDS = real_chunk_pause
        APP._resume_cache.clear()


def test_resume_messages():
    # Повтор берёт тот же собранный JSON, а не грузит заново; битого нет.
    msgs = [{'message_id': 1, 'sender': 'U', 'text': 'a'},
            {'message_id': 2, 'sender': 'U', 'text': 'b'}]
    try:
        APP._resume_cache.clear()
        check('resume-msg: пусто — None',
              APP.resume_cache_take_messages('k-msg') is None,
              list(APP._resume_cache))
        APP.resume_cache_store_messages('k-msg', msgs, '-1001', '2026-10-11')
        got = APP.resume_cache_take_messages('k-msg')
        check('resume-msg: roundtrip тот же JSON',
              got is not None and got[0] == msgs and got[1] == '-1001'
              and got[2] == '2026-10-11', got)
        APP.resume_cache_store_messages('k-empty', [], '-1001', None)
        check('resume-msg: пустое не храним',
              APP.resume_cache_take_messages('k-empty') is None,
              list(APP._resume_cache))
        APP.resume_cache_drop('k-msg')
        check('resume-msg: drop чистит вместе с сообщениями',
              APP.resume_cache_take_messages('k-msg') is None,
              list(APP._resume_cache))
    finally:
        APP._resume_cache.clear()


def test_analysis_retried_loop():
    # Общий цикл повторов: held — дальше, True — стоп, финал без hold.
    real = APP.run_analysis
    try:
        calls = []

        held = {'held_partial': True, 'errors': 1}
        loop = asyncio.get_event_loop()

        # Успех с третьей: два held, затем True.
        async def script1(**kw):
            calls.append(kw)
            return [held, held, True][min(len(calls) - 1, 2)]
        APP.run_analysis = script1
        with _quiet():
            ok = loop.run_until_complete(
                APP.run_analysis_retried(resume_key='t-retry', attempts=5,
                                         pause_sec=0, chat_id=-1,
                                         chat_name='t'))
        check('retried: успех с 3-й — True',
              ok is True and len(calls) == 3, (ok, len(calls)))
        check('retried: один ключ на серию',
              all(c.get('resume_key') == 't-retry' for c in calls), calls)
        check('retried: hold до последней попытки',
              [c.get('hold_partial') for c in calls] == [True, True, True],
              [c.get('hold_partial') for c in calls])

        # Все held: финал тоже held-маркер, итог False.
        calls.clear()

        async def script2(**kw):
            calls.append(kw)
            return held
        APP.run_analysis = script2
        with _quiet():
            ok2 = loop.run_until_complete(
                APP.run_analysis_retried(resume_key='t-retry', attempts=3,
                                         pause_sec=0, chat_id=-1,
                                         chat_name='t'))
        check('retried: все held — False, три попытки, финал без hold',
              ok2 is False and len(calls) == 3
              and [c.get('hold_partial') for c in calls] == [True, True, False],
              (ok2, len(calls), [c.get('hold_partial') for c in calls]))

        # Первая сразу True: один вызов, стоп сразу.
        calls.clear()

        async def script3(**kw):
            calls.append(kw)
            return True
        APP.run_analysis = script3
        with _quiet():
            ok3 = loop.run_until_complete(
                APP.run_analysis_retried(resume_key='t-retry', attempts=5,
                                         pause_sec=0, chat_id=-1,
                                         chat_name='t'))
        check('retried: успех с первой — один вызов',
              ok3 is True and len(calls) == 1, (ok3, len(calls)))
    finally:
        APP.run_analysis = real


def test_notify_progress():
    # Краткая диагностика: 503-сон и ход чанков уходят в notify
    # однострочниками; без notify — тишина и старое поведение.
    from types import SimpleNamespace
    loop = asyncio.get_event_loop()

    # 1. Настоящий execute_gemini_request, 503: сон 60 + строка в notify.
    saved = (APP.GOOGLE_API_KEYS, APP.current_google_key_index,
             APP.google_analysis_counter, APP.google_client,
             bot.asyncio.sleep, APP.LLM_PROVIDER)
    saved_set_index = APP.set_google_api_key_index
    sleeps = []
    noted = []

    async def fake_sleep(sec):
        sleeps.append(sec)

    async def fake_notify(text):
        noted.append(text)

    class FakeCompletions503:
        async def create(self, **kw):
            raise Exception(
                "Error code: 503 - high demand, status UNAVAILABLE")

    class FakeClient503:
        chat = type('C', (), {'completions': FakeCompletions503()})()

    def fake_set_index(idx):
        APP.current_google_key_index = idx % len(APP.GOOGLE_API_KEYS)

    try:
        APP.LLM_PROVIDER = 'google'
        APP.GOOGLE_API_KEYS = ['k1', 'k2', 'k3']
        APP.current_google_key_index = 1
        APP.google_analysis_counter = 0
        bot.asyncio.sleep = fake_sleep
        APP.google_client = FakeClient503()
        APP.set_google_api_key_index = fake_set_index
        try:
            with _quiet():
                loop.run_until_complete(
                    APP.execute_gemini_request({}, notify=fake_notify))
            check('notify 503: должен был raise', False)
        except Exception:
            pass
        check('notify 503: сон 60 и строка про 503/ключ/сон',
              sleeps == [60] and len(noted) == 1
              and '503' in noted[0] and '1 мин' in noted[0]
              and '2/3' in noted[0],
              (sleeps, noted))
        # Без notify — тот же сон, тишина.
        noted.clear()
        sleeps.clear()
        try:
            with _quiet():
                loop.run_until_complete(APP.execute_gemini_request({}))
            check('notify 503: без notify должен был raise', False)
        except Exception:
            pass
        check('notify 503: без notify — сон есть, строк нет',
              sleeps == [60] and noted == [], (sleeps, noted))
    finally:
        (APP.GOOGLE_API_KEYS, APP.current_google_key_index,
         APP.google_analysis_counter, APP.google_client,
         bot.asyncio.sleep, APP.LLM_PROVIDER) = saved
        APP.set_google_api_key_index = saved_set_index

    # 2. Здоровый прогон: тишина, как раньше (доп. строк нет).
    saved_provider = APP.LLM_PROVIDER
    saved_exec = APP.execute_gemini_request
    saved_redrive = APP.CHUNK_REDRIVE_PAUSE_SEC
    saved_delay = APP.CHUNK_DELAY_SECONDS
    try:
        APP.LLM_PROVIDER = 'google'
        APP.CHUNK_REDRIVE_PAUSE_SEC = 0
        APP.CHUNK_DELAY_SECONDS = 0

        class FakeResp:
            def __init__(self, text):
                self.choices = [SimpleNamespace(
                    message=SimpleNamespace(content=text))]
                self.usage = SimpleNamespace(prompt_tokens=10,
                                             completion_tokens=5,
                                             total_tokens=15)

        async def ok_text(params, **kw):
            return FakeResp('💡 **T**\nтекст\n\n[U](https://t.me/c/1/1): суть\n')
        APP.execute_gemini_request = ok_text
        chunks = [([{'message_id': 1, 'sender': 'U',
                     'date': '2026-10-09 10:00:00', 'text': 'hi'}], 1, 1),
                  ([{'message_id': 2, 'sender': 'U',
                     'date': '2026-10-09 10:01:00', 'text': 'hi2'}], 2, 2)]
        noted2 = []

        async def collect(text):
            noted2.append(text)

        with _quiet():
            loop.run_until_complete(
                APP.create_summary(chunks, '1', model='gemini-3.8-flash',
                                   notify=collect))
        check('notify: здоровый прогон — тишина', noted2 == [], noted2)

        # 3. Битый чанк: строка с ❌ и добой в ленте.
        async def always_empty(params, **kw):
            return FakeResp(None)
        APP.execute_gemini_request = always_empty
        noted3 = []

        async def collect3(text):
            noted3.append(text)

        with _quiet():
            loop.run_until_complete(
                APP.create_summary(chunks, '1', model='gemini-3.8-flash',
                                   notify=collect3))
        check('notify чанки: ошибка чанка и добой видны',
              any('📦 Чанк' in t and '❌' in t for t in noted3)
              and any('Добой' in t for t in noted3),
              noted3)

        # 4. Падающий notify анализ не роняет.
        async def bad_notify(text):
            raise RuntimeError('канал недоступен')

        with _quiet():
            combined, _usage = loop.run_until_complete(
                APP.create_summary(chunks[:1], '1',
                                   model='gemini-3.8-flash',
                                   notify=bad_notify))
        check('notify: падающий колбэк не роняет анализ',
              'Пустой ответ модели' in combined, combined[:120])
    finally:
        APP.LLM_PROVIDER = saved_provider
        APP.execute_gemini_request = saved_exec
        APP.CHUNK_REDRIVE_PAUSE_SEC = saved_redrive
        APP.CHUNK_DELAY_SECONDS = saved_delay


def test_big_volume_warning_first_attempt_only():
    """⚠️ Большой объем: первая попытка (даже hold_partial) — есть;
    повтор досчёта с готовыми чанками в кэше — нет."""
    loop = asyncio.get_event_loop()
    saved = (APP.get_or_create_topic, APP.collect_messages,
             APP.optimize_messages, analysis_mod.count_messages_with_urls,
             APP.get_model_generation_config, analysis_mod.split_messages_by_chars,
             APP.create_summary, APP.telegram_client, APP.GOOGLE_API_KEYS)

    class _StopEarly(Exception):
        pass

    sent = []

    class FakeTg:
        async def send_message(self, *a, **kw):
            if len(a) >= 2:
                sent.append(a[1])
            elif 'message' in kw:
                sent.append(kw['message'])
            return None

    msgs = [{'message_id': i, 'sender': 'U',
             'date': '2026-10-09 10:00:00',
             'text': f'содержательный текст сообщения номер {i} для объёма'}
            for i in range(1, 7)]
    chunks = [(msgs[:3], 1, 3), (msgs[3:], 4, 6)]

    async def fake_topic(name):
        return 777

    async def fake_collect(*a, **kw):
        return (msgs, '1', '2026-10-09')

    async def fake_summary(*a, **kw):
        raise _StopEarly()

    APP.get_or_create_topic = fake_topic
    APP.collect_messages = fake_collect
    APP.optimize_messages = lambda m, c: m
    analysis_mod.count_messages_with_urls = lambda m: (0, [])
    APP.get_model_generation_config = lambda model: {
        'chunk_max_chars': 1000, 'chunk_overlap_chars': 100}
    analysis_mod.split_messages_by_chars = (
        lambda m, max_chars=0, overlap_chars=0: chunks)
    APP.create_summary = fake_summary
    APP.telegram_client = FakeTg()
    APP.GOOGLE_API_KEYS = []
    try:
        async def drive():
            try:
                await APP.run_analysis('1', 'ТестЧат', limit=6,
                                       resume_key='t-bigwarn',
                                       hold_partial=True)
            except _StopEarly:
                pass

        with _quiet():
            loop.run_until_complete(drive())
        check('предупреждение: первая попытка hold_partial — есть',
              any('Большой объем' in t for t in sent), sent)
        # Повтор: готовые чанки уже в кэше — молчим.
        APP.resume_cache_store('t-bigwarn', chunks,
                               {0: 'готовый текст один',
                                1: 'готовый текст два'},
                               {0: {}, 1: {}})
        sent.clear()
        with _quiet():
            loop.run_until_complete(drive())
        check('предупреждение: повтор досчёта — нет',
              not any('Большой объем' in t for t in sent), sent)
    finally:
        (APP.get_or_create_topic, APP.collect_messages,
         APP.optimize_messages, analysis_mod.count_messages_with_urls,
         APP.get_model_generation_config, analysis_mod.split_messages_by_chars,
         APP.create_summary, APP.telegram_client,
         APP.GOOGLE_API_KEYS) = saved
        APP.resume_cache_drop('t-bigwarn')


def test_run_analysis_reuses_passed_topic():
    """run_analysis(topic_id=...): стартавый резолв пропущен — ровно один
    вызов get_or_create_topic (из error-ветки сторожа), дубля
    'Найдена существующая тема' нет."""
    loop = asyncio.get_event_loop()
    saved = (APP.get_or_create_topic, APP.collect_messages,
             APP.optimize_messages, analysis_mod.count_messages_with_urls,
             APP.get_model_generation_config, analysis_mod.split_messages_by_chars,
             APP.create_summary, APP.telegram_client, APP.GOOGLE_API_KEYS)

    class _StopEarly(Exception):
        pass

    calls = []

    async def counting_topic(name):
        calls.append(name)
        return 777

    class FakeTg:
        async def send_message(self, *a, **kw):
            return None

    msgs = [{'message_id': 1, 'sender': 'U',
             'date': '2026-10-09 10:00:00', 'text': 'раз два три'}]
    one_chunk = [(msgs, 1, 1)]

    async def fake_collect(*a, **kw):
        return (msgs, '1', '2026-10-09')

    async def fake_summary(*a, **kw):
        raise _StopEarly()

    APP.get_or_create_topic = counting_topic
    APP.collect_messages = fake_collect
    APP.optimize_messages = lambda m, c: m
    analysis_mod.count_messages_with_urls = lambda m: (0, [])
    APP.get_model_generation_config = lambda model: {
        'chunk_max_chars': 1000, 'chunk_overlap_chars': 100}
    analysis_mod.split_messages_by_chars = (
        lambda m, max_chars=0, overlap_chars=0: one_chunk)
    APP.create_summary = fake_summary
    APP.telegram_client = FakeTg()
    APP.GOOGLE_API_KEYS = []
    try:
        async def drive():
            try:
                await APP.run_analysis('1', 'ТестЧат', limit=1,
                                       topic_id=777)
            except _StopEarly:
                pass

        with _quiet():
            loop.run_until_complete(drive())
        check('run_analysis: переданный topic_id — без стартового резолва',
              calls == ['ТестЧат'], calls)
    finally:
        (APP.get_or_create_topic, APP.collect_messages,
         APP.optimize_messages, analysis_mod.count_messages_with_urls,
         APP.get_model_generation_config, analysis_mod.split_messages_by_chars,
         APP.create_summary, APP.telegram_client,
         APP.GOOGLE_API_KEYS) = saved


def test_reply_topic_id():
    """reply_topic_id: id темы из заголовка ответа (General → None)."""
    from types import SimpleNamespace as NS

    msg = NS(reply_to=None)
    check('topic-reply: нет reply_to → None', bot.reply_topic_id(msg) is None)
    msg.reply_to = NS(forum_topic=True, reply_to_msg_id=7, reply_to_top_id=None)
    check('topic-reply: корень темы → reply_to_msg_id',
          bot.reply_topic_id(msg) == 7, bot.reply_topic_id(msg))
    msg.reply_to = NS(forum_topic=True, reply_to_msg_id=9, reply_to_top_id=7)
    check('topic-reply: ответ внутри темы → reply_to_top_id',
          bot.reply_topic_id(msg) == 7, bot.reply_topic_id(msg))
    msg.reply_to = NS(forum_topic=False, reply_to_msg_id=7, reply_to_top_id=None)
    check('topic-reply: обычный ответ → None', bot.reply_topic_id(msg) is None)


def test_topic_command_re():
    """Без слеша в теме: sum/copy/sch/unsch/HH:MM — команда; прочее — текст."""
    yes = ['sum', 'sum1d-', 'sum 1d+', 'copy 3h', 'Sum2d', 'sch', 'sch_list',
           'unsch', '22:33 sum1d', '9:05 1d+', 'unsch t.me/chat',
           'model', 'models', 'model 2', 'Models 3']
    no = ['/sum1d', 'summer', 'summary', 'help', '12:30 встреча',
          'доклад 12:30', 'isch', 'model2', 'modeling', 'models x']
    for text in yes:
        check(f'topic-cmd: {text!r} — команда',
              bool(bot.TOPIC_COMMAND_RE.match(text)), text)
    for text in no:
        check(f'topic-cmd: {text!r} — не команда',
              bot.TOPIC_COMMAND_RE.match(text) is None, text)


def test_topic_command_public_re():
    """Публичный шаблон темы: sum/copy/sch/unsch/HH:MM — да; model/число — нет."""
    yes = ['sum', 'sum1d-', 'sum 1d+', 'copy 3h', 'Sum2d', 'sch', 'sch_list',
           'unsch', '22:33 sum1d', '9:05 1d+', 'unsch t.me/chat']
    no = ['model', 'models', 'model 2', 'Models 3', '12:30 встреча',
          'доклад 12:30', 'summary', 'help', '/sum1d']
    for text in yes:
        check(f'public-topic: {text!r} — команда',
              bool(bot.TOPIC_COMMAND_PUBLIC_RE.match(text)), text)
    for text in no:
        check(f'public-topic: {text!r} — не команда',
              bot.TOPIC_COMMAND_PUBLIC_RE.match(text) is None, text)


def test_sender_is_results_admin():
    """Права отправителя: админ/создатель → True; 'me'/пусто/ошибка → False."""
    calls = []

    class Perms:
        def __init__(self, is_admin=False, is_creator=False):
            self.is_admin = is_admin
            self.is_creator = is_creator

    class Client:
        async def get_permissions(self, dest, user):
            calls.append(user)
            if user == 999:
                raise RuntimeError('api down')
            return Perms(is_admin=(user == 1), is_creator=(user == 3))

    saved = (APP.telegram_client, APP.RESULTS_DESTINATION,
             dict(APP._RESULTS_ADMIN_CACHE))
    APP.telegram_client = Client()
    APP.RESULTS_DESTINATION = -100
    APP._RESULTS_ADMIN_CACHE.clear()
    loop = asyncio.get_event_loop()
    try:
        check('admin-check: админ → True',
              loop.run_until_complete(APP.sender_is_results_admin(1)) is True)
        check('admin-check: создатель → True',
              loop.run_until_complete(APP.sender_is_results_admin(3)) is True)
        check('admin-check: не-админ → False',
              loop.run_until_complete(APP.sender_is_results_admin(2)) is False)

        calls.clear()
        loop.run_until_complete(APP.sender_is_results_admin(1))
        check('admin-check: успешный ответ из кэша без запроса', calls == [], calls)

        check('admin-check: ошибка API → отказ',
              loop.run_until_complete(APP.sender_is_results_admin(999)) is False)
        calls.clear()
        loop.run_until_complete(APP.sender_is_results_admin(999))
        check('admin-check: ошибка не кэшируется', calls == [999], calls)

        calls.clear()
        APP.RESULTS_DESTINATION = 'me'
        check('admin-check: «me» → False',
              loop.run_until_complete(APP.sender_is_results_admin(1)) is False)
        check('admin-check: «me» без запроса', calls == [], calls)

        APP.RESULTS_DESTINATION = -100
        check('admin-check: пустой id → False',
              loop.run_until_complete(APP.sender_is_results_admin(None)) is False)
    finally:
        (APP.telegram_client, APP.RESULTS_DESTINATION, _cache) = saved
        APP._RESULTS_ADMIN_CACHE.clear()
        APP._RESULTS_ADMIN_CACHE.update(_cache)


def test_safe_delete_event():
    """Удаление best-effort: отказ Telegram не роняет обработку команды."""
    class BadEvent:
        async def delete(self):
            raise RuntimeError('нет прав на удаление')

    class OkEvent:
        deleted = False

        async def delete(self):
            self.deleted = True

    loop = asyncio.get_event_loop()
    with _quiet():
        try:
            loop.run_until_complete(bot._safe_delete_event(BadEvent()))
            ok = True
        except Exception:
            ok = False
    check('safe-delete: отказ удаления не роняет обработку', ok)

    ev = OkEvent()
    with _quiet():
        loop.run_until_complete(bot._safe_delete_event(ev))
    check('safe-delete: обычное удаление работает', ev.deleted is True)


def _topic_fakes():
    """Фейки группы результатов: форум с темами + чаты-источники в диалогах."""
    from types import SimpleNamespace as NS
    from telethon.tl.types import Channel, User

    dest = -1000000000999
    source = Channel(id=111, title='PairChat', photo=None, date=None)
    user = User(id=5, first_name='Ann', last_name='Lee')

    class Client:
        async def get_entity(self, peer):
            return NS(title='Результаты', forum=True)

        async def __call__(self, request):
            return NS(topics=[NS(id=7, title='PairChat'),
                              NS(id=8, title='Ушедший'),
                              NS(id=9, title='pairchat'),
                              NS(id=10, title='Ann Lee')])

        def iter_dialogs(self):
            async def gen():
                yield NS(entity=source)
                yield NS(entity=user)
                yield NS(entity=NS(title='Ушедший'))  # без id — пропускается
            return gen()

    return dest, source.id, user.id, Client()


def test_topic_command_context():
    """Тема группы результатов → чат по названию темы; General/другие — None."""
    dest, _, _, client = _topic_fakes()
    from types import SimpleNamespace as NS

    saved = (APP.telegram_client, APP.RESULTS_DESTINATION)
    APP.telegram_client = client
    APP.RESULTS_DESTINATION = dest
    loop = asyncio.get_event_loop()
    try:
        def ctx_for(topic, chat_id=dest):
            event = NS(chat_id=chat_id, message=NS(reply_to=(
                NS(forum_topic=True, reply_to_msg_id=topic, reply_to_top_id=None)
                if topic else None)))
            return event, loop.run_until_complete(
                APP.topic_command_context(event))

        event, ctx = ctx_for(7)
        check('topic-ctx: тема → чат-источник', ctx == (-1000000000111, 'PairChat', 7), ctx)
        check('topic-ctx: тема опознана', APP.is_results_topic_message(event) is True)

        _, ctx = ctx_for(None)
        check('topic-ctx: General → None', ctx is None, ctx)

        _, ctx = ctx_for(7, chat_id=-1000000000111)
        check('topic-ctx: другой чат → None', ctx is None, ctx)

        event, ctx = ctx_for(8)
        check('topic-ctx: тема без чата → None, но это тема',
              ctx is None and APP.is_results_topic_message(event) is True, ctx)

        _, ctx = ctx_for(9)
        check('topic-ctx: регистр названия — запасной матч',
              ctx == (-1000000000111, 'PairChat', 9), ctx)

        _, ctx = ctx_for(10)
        check('topic-ctx: личный чат по имени', ctx == (5, 'Ann Lee', 10), ctx)
    finally:
        APP.telegram_client, APP.RESULTS_DESTINATION = saved


def test_topic_command_routing():
    """process_chat_command из темы: анализ чата-источника, ответы в тему."""
    from types import SimpleNamespace as NS

    dest, source_id = -1000000000999, -1000000000111
    sent, deleted, calls = [], [], []

    class Event:
        chat_id = dest
        id = 55
        raw_text = 'sum1d-'
        message = NS(reply_to=NS(forum_topic=True, reply_to_msg_id=7,
                                 reply_to_top_id=None))

        async def get_chat(self):
            return NS(title='Результаты')

        async def delete(self):
            deleted.append(self.id)

    class Client:
        async def send_message(self, dest, text, reply_to=None):
            sent.append((dest, text, reply_to))

    async def fake_run(**kw):
        calls.append(kw)
        return True

    async def no_topic(name):
        raise AssertionError(f'тема не должна создаваться: {name}')

    saved = (APP.telegram_client, APP.run_analysis_retried,
             APP.get_or_create_topic, APP.RESULTS_DESTINATION)
    APP.telegram_client = Client()
    APP.run_analysis_retried = fake_run
    APP.get_or_create_topic = no_topic
    APP.RESULTS_DESTINATION = dest
    try:
        with _quiet():
            asyncio.get_event_loop().run_until_complete(
                APP.process_chat_command(Event(), use_ai=True,
                                         topic_ctx=(source_id, 'PairChat', 7)))
    finally:
        (APP.telegram_client, APP.run_analysis_retried,
         APP.get_or_create_topic, APP.RESULTS_DESTINATION) = saved

    kw = calls[0] if calls else {}
    check('topic-sum: команда удалена', deleted == [55], deleted)
    check('topic-sum: анализ исходного чата',
          kw.get('chat_id') == source_id and kw.get('chat_name') == 'PairChat', kw)
    check('topic-sum: тема передана в run_analysis', kw.get('topic_id') == 7, kw)
    check('topic-sum: суффикс "-" — TG-сообщение вместо Telegraph',
          kw.get('post_as_telegram') is True, kw)
    check('topic-sum: ответы только в тему источника',
          sent and all(r == 7 for _, _, r in sent), sent)


def test_topic_schedule_helpers():
    """Запись/снятие слота из темы: тот же SCHEDULE.txt, прежний слот заменён."""
    path = '/tmp/opencode/test_topic_sched.txt'
    if os.path.exists(path):
        os.remove(path)
    reloads = []
    saved = (APP.SCHEDULE_FILE, APP.reload_schedule)
    APP.SCHEDULE_FILE = path
    APP.reload_schedule = lambda: reloads.append(1)
    loop = asyncio.get_event_loop()
    try:
        with _quiet():
            ok, msg = loop.run_until_complete(
                APP._schedule_add_slot(-100111, 'PairChat', 22, 33, 'sum1d-'))
        entries = bot.load_schedule(path)
        check('topic-sch: слот записан',
              ok and len(entries) == 1 and entries[0]['chat_id'] == -100111
              and (entries[0]['hour'], entries[0]['minute']) == (22, 33)
              and entries[0]['period'] == '1d'
              and entries[0]['post_as_telegram'] is True, entries)
        check('topic-sch: подтверждение с чатом и временем',
              'PairChat' in msg and '22:33' in msg, msg)
        check('topic-sch: планировщик перезагружен', reloads == [1], reloads)

        with _quiet():
            ok2, _ = loop.run_until_complete(
                APP._schedule_add_slot(-100111, 'PairChat', 8, 0, '12h'))
        entries = bot.load_schedule(path)
        check('topic-sch: прежний слот этого чата заменён',
              ok2 and len(entries) == 1
              and (entries[0]['hour'], entries[0]['minute']) == (8, 0)
              and entries[0]['period'] == '12h', entries)

        with _quiet():
            ok3, msg3 = loop.run_until_complete(
                APP._schedule_add_slot(-100111, 'PairChat', 8, 0, 'cat'))
        check('topic-sch: битый период — отказ', ok3 is False and 'период' in msg3, msg3)

        with _quiet():
            ok4, _ = loop.run_until_complete(
                APP._schedule_remove_chat(-100222, 'Other'))
        check('topic-sch: чужого чата в расписании нет', ok4 is False)

        with _quiet():
            ok5, msg5 = loop.run_until_complete(
                APP._schedule_remove_chat(-100111, 'PairChat'))
        check('topic-sch: unsch убирает чат',
              ok5 and bot.load_schedule(path) == [], msg5)
    finally:
        APP.SCHEDULE_FILE, APP.reload_schedule = saved
        if os.path.exists(path):
            os.remove(path)


def test_topic_dispatch():
    """Диспетчер без слеша: 'sum1d-' → анализ, 'sch' → расписание в тему."""
    from types import SimpleNamespace as NS

    posted, deleted, ran = [], [], []

    class Event:
        chat_id = -1000000000999
        id = 77
        raw_text = 'sum1d-'
        message = NS(reply_to=NS(forum_topic=True, reply_to_msg_id=7))

        async def delete(self):
            deleted.append(self.id)

    class Client:
        async def send_message(self, dest, text, reply_to=None):
            posted.append((text, reply_to))

    async def fake_ctx(event):
        return (-1000000000111, 'PairChat', 7)

    async def fake_process(event, use_ai=True, topic_ctx=None):
        ran.append((use_ai, topic_ctx))

    async def fake_list():
        return 'LISTING'

    saved = (APP.telegram_client, APP.topic_command_context,
             APP.process_chat_command, APP._schedule_list_text)
    APP.telegram_client = Client()
    APP.topic_command_context = fake_ctx
    APP.process_chat_command = fake_process
    APP._schedule_list_text = fake_list
    loop = asyncio.get_event_loop()
    try:
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command(Event()))
        check('topic-dispatch: sum1d- → process_chat_command с темой',
              ran == [(True, (-1000000000111, 'PairChat', 7))], ran)
        check('topic-dispatch: sum не удалён диспетчером', deleted == [], deleted)

        event = Event()
        event.raw_text = 'sch'
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command(event))
        check('topic-dispatch: sch → список в ту же тему',
              posted == [('LISTING', 7)] and deleted == [77], (posted, deleted))
    finally:
        (APP.telegram_client, APP.topic_command_context, APP.process_chat_command,
         APP._schedule_list_text) = saved


def test_topic_command_incoming():
    """Чужой админ в теме → выполняется; не-админ → отказ без выполнения."""
    from types import SimpleNamespace as NS

    dest = -1000000000999
    posted, dispatched = [], []

    class Event:
        chat_id = dest
        id = 88
        sender_id = 555
        raw_text = 'sum20'
        message = NS(reply_to=NS(forum_topic=True, reply_to_msg_id=7))

    class Foreign(Event):
        chat_id = -1000000000777

    class Client:
        async def send_message(self, d, text, reply_to=None):
            posted.append((d, text, reply_to))

    async def fake_dispatch(event):
        dispatched.append(event.raw_text)

    async def is_admin(sid):
        return True

    async def not_admin(sid):
        return False

    saved = (APP.telegram_client, APP.RESULTS_DESTINATION, bot._is_actions_mode,
             APP.sender_is_results_admin, APP._dispatch_topic_command)
    APP.telegram_client = Client()
    APP.RESULTS_DESTINATION = dest
    bot._is_actions_mode = lambda: False
    APP._dispatch_topic_command = fake_dispatch
    loop = asyncio.get_event_loop()
    try:
        APP.sender_is_results_admin = is_admin
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command_incoming(Event()))
        check('incoming-topic: админ → команда выполнена',
              dispatched == ['sum20'] and posted == [], (dispatched, posted))

        dispatched.clear()
        posted.clear()
        APP.sender_is_results_admin = not_admin
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command_incoming(Event()))
        check('incoming-topic: не-админ → отказ без выполнения',
              dispatched == [] and posted
              and posted[0][0] == dest and posted[0][2] == 7
              and 'Нет прав' in posted[0][1], (dispatched, posted))

        dispatched.clear()
        posted.clear()
        APP.sender_is_results_admin = is_admin
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command_incoming(Foreign()))
        check('incoming-topic: чужой чат → тишина',
              dispatched == [] and posted == [], (dispatched, posted))

        APP.RESULTS_DESTINATION = 'me'
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command_incoming(Event()))
        check('incoming-topic: «me» → тишина',
              dispatched == [] and posted == [], (dispatched, posted))
    finally:
        (APP.telegram_client, APP.RESULTS_DESTINATION, bot._is_actions_mode,
         APP.sender_is_results_admin, APP._dispatch_topic_command) = saved


def test_topic_model_command():
    """Голая 'model'/'models' в группе результатов: список в ту же тему.

    Команда модели не зависит от чата-источника, поэтому работает в любой
    теме группы результатов, включая General, и не зовёт topic_command_context.
    """
    from types import SimpleNamespace as NS

    dest = -1000000000999
    posted, deleted, ctx_calls = [], [], []

    class Event:
        def __init__(self, text, chat_id=dest, topic=7):
            self.chat_id = chat_id
            self.id = 91
            self.raw_text = text
            self.reply_to = (
                None if topic is None
                else NS(forum_topic=True, reply_to_msg_id=topic))
            self.message = NS(reply_to=self.reply_to)

        async def get_chat(self):
            return NS(title='Результаты')

        async def delete(self):
            deleted.append(self.raw_text)

    class Client:
        async def send_message(self, d, text, reply_to=None):
            posted.append((d, text, reply_to))

    async def fake_ctx(event):
        ctx_calls.append(event.raw_text)
        return None

    saved = (APP.telegram_client, APP.topic_command_context,
             APP.RESULTS_DESTINATION, APP._MODEL_CHOICE_PENDING,
             APP._REASONING_CHOICE_PENDING)
    APP.telegram_client = Client()
    APP.topic_command_context = fake_ctx
    APP.RESULTS_DESTINATION = dest
    APP._MODEL_CHOICE_PENDING = {'chat_id': None, 'expires_at': 0.0}
    APP._REASONING_CHOICE_PENDING = {
        'chat_id': None, 'provider': None, 'model': None, 'expires_at': 0.0}
    loop = asyncio.get_event_loop()
    try:
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command(Event('model')))
        check('topic-model: список ушёл в ту же тему',
              bool(posted) and posted[0][0] == dest and posted[0][2] == 7, posted)
        check('topic-model: в списке четыре модели',
              bool(posted) and '4. GLM-5.3-Flash' in posted[0][1], posted)
        check('topic-model: команда удалена', deleted == ['model'], deleted)
        check('topic-model: ожидание номера в этом чате',
              APP._MODEL_CHOICE_PENDING['chat_id'] == dest, APP._MODEL_CHOICE_PENDING)
        check('topic-model: чат-источник не нужен', ctx_calls == [], ctx_calls)

        # General: reply_to нет вовсе — ответ уходит в группу.
        posted.clear()
        deleted.clear()
        APP._MODEL_CHOICE_PENDING = {'chat_id': None, 'expires_at': 0.0}
        with _quiet():
            loop.run_until_complete(
                APP.handle_topic_command(Event('models', topic=None)))
        check('topic-model: «models» в General — список без темы',
              bool(posted) and posted[0][2] is None and 'GLM-5.3-Flash' in posted[0][1],
              posted)

        # Номер вне диапазона — предупреждение, файл конфигурации не трогаем.
        posted.clear()
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command(Event('model 9')))
        check('topic-model: «model 9» — предупреждение о диапазоне',
              bool(posted) and 'от 1 до 5' in posted[0][1], posted)

        # Чужой чат: голая 'model' — обычный текст, диспетчер не срабатывает.
        posted.clear()
        deleted.clear()
        ctx_calls.clear()
        with _quiet():
            loop.run_until_complete(APP.handle_topic_command(
                Event('model', chat_id=-1000000000777)))
        check('topic-model: в чужом чате — тишина',
              posted == [] and deleted == [] and ctx_calls == ['model'],
              (posted, deleted, ctx_calls))
    finally:
        (APP.telegram_client, APP.topic_command_context,
         APP.RESULTS_DESTINATION, APP._MODEL_CHOICE_PENDING,
         APP._REASONING_CHOICE_PENDING) = saved


def test_model_choice_commands():
    """Команда /model (и псевдоним /models): список, разбор номера, запись.

    Проверяет и подпись списка, и настоящую запись в MODEL_CONFIG.txt на
    временном файле (боевой файл не трогаем).
    """
    # 1. Каталог выбора: пять моделей владельца, порядок = номера.
    check('model: пять позиций в списке', len(bot.MODEL_CHOICES) == 5, bot.MODEL_CHOICES)
    check('model: №1 — Qwen через OpenRouter',
          bot.MODEL_CHOICES[0][:2] == ('openrouter', 'qwen/qwen3.8-flash'),
          bot.MODEL_CHOICES[0])
    check('model: №2 — DeepSeek через OpenCode Go',
          bot.MODEL_CHOICES[1][:2] == ('opencode', 'deepseek-v4.1-flash'),
          bot.MODEL_CHOICES[1])
    check('model: №3 — Gemini',
          bot.MODEL_CHOICES[2][:2] == ('google', 'gemini-3.8-flash'),
          bot.MODEL_CHOICES[2])
    check('model: No4 — GLM-5.3-Flash через OpenCode Go',
          bot.MODEL_CHOICES[3][:2] == ('opencode', 'glm-5.3-flash'),
          bot.MODEL_CHOICES[3])
    check('model: No5 — DeepSeek Free через Token Harbor',
          bot.MODEL_CHOICES[4][:2] == ('tokenharbor', 'deepseek-v4.1-flash:free'),
          bot.MODEL_CHOICES[4])

    # 2. Текст списка: номера, провайдеры и отметка текущей модели.
    menu = APP.format_model_menu('openrouter', 'qwen/qwen3.8-flash')
    check('model: в списке есть «1. Qwen 3.8 Flash — OpenRouter»',
          '1. Qwen 3.8 Flash — OpenRouter ✅' in menu, menu)
    check('model: в списке есть DeepSeek через OpenCode Go',
          '2. DeepSeek V4.1 Flash — OpenCode Go' in menu, menu)
    check('model: в списке есть Gemini',
          '3. Gemini 3.8 Flash — Google Gemini' in menu, menu)
    check('model: в списке есть GLM-5.3-Flash через OpenCode Go',
          '4. GLM-5.3-Flash — OpenCode Go' in menu, menu)
    check('model: подсказка про срок ожидания',
          '5 минут' in menu, menu)
    check('model: текущая модель названа', '`qwen/qwen3.8-flash`' in menu, menu)
    other = APP.format_model_menu('google', 'gemini-3.8-flash')
    check('model: отметка переезжает на выбранную строку',
          '✅' in other.split('\n')[4] and '✅' not in other.split('\n')[2], other)

    # 3. Разбор номера.
    check('model: «1» → 1', bot.parse_model_choice('1') == 1, bot.parse_model_choice('1'))
    check('model: « 3 » → 3', bot.parse_model_choice(' 3 ') == 3)
    check('model: «4» → 4', bot.parse_model_choice('4') == 4)
    check('model: «5» → 5', bot.parse_model_choice('5') == 5)
    check('model: «6» вне списка → None', bot.parse_model_choice('6') is None)
    check('model: «0» → None', bot.parse_model_choice('0') is None)
    check('model: «1a» → None', bot.parse_model_choice('1a') is None)
    check('model: пусто → None', bot.parse_model_choice('') is None)

    # 3a. Меню reasoning: четыре уровня, текущее значение отмечено.
    saved_th_eff = (APP.OPENCODE_REASONING_EFFORT, APP.TOKENHARBOR_REASONING_EFFORT)
    try:
        APP.OPENCODE_REASONING_EFFORT = 'medium'
        rmenu = APP.format_reasoning_menu('opencode', 'deepseek-v4.1-flash')
        check('reasoning-menu: четыре уровня',
              all(f'{i}. {eff}' in rmenu for i, eff in enumerate(bot.REASONING_CHOICES, 1)),
              rmenu)
        check('reasoning-menu: текущее значение отмечено',
              'medium — средний ✅' in rmenu, rmenu)
        check('reasoning-menu: модель и провайдер названы',
              'deepseek-v4.1-flash' in rmenu and 'OpenCode Go' in rmenu, rmenu)
        check('reasoning-menu: без ответа останется текущее',
              'останется текущее значение' in rmenu, rmenu)
        APP.TOKENHARBOR_REASONING_EFFORT = ''
        empty = APP.format_reasoning_menu('tokenharbor', 'deepseek-v4.1-flash:free')
        check('reasoning-menu: пусто → дефолт модели, без отметки',
              'не задан → дефолт модели' in empty and '✅' not in empty, empty)
        check('reasoning-menu: разбор «1» → 1',
              bot.parse_reasoning_choice('1') == 1)
        check('reasoning-menu: разбор «4» → 4',
              bot.parse_reasoning_choice('4') == 4)
        check('reasoning-menu: разбор «5» вне списка → None',
              bot.parse_reasoning_choice('5') is None)
        check('reasoning-menu: разбор «x» → None',
              bot.parse_reasoning_choice('x') is None)
    finally:
        (APP.OPENCODE_REASONING_EFFORT, APP.TOKENHARBOR_REASONING_EFFORT) = saved_th_eff

    # 3b. Разбор самой команды: /model, псевдоним /models, голая форма.
    check('model-cmd: «/model» — команда без номера',
          bot.parse_model_command('/model') == {'number': None},
          bot.parse_model_command('/model'))
    check('model-cmd: «/models» — тот же разбор',
          bot.parse_model_command('/models') == {'number': None})
    check('model-cmd: «model 2» → номер 2',
          bot.parse_model_command('model 2') == {'number': 2})
    check('model-cmd: « Models 3 » → номер 3',
          bot.parse_model_command(' Models 3 ') == {'number': 3})
    check('model-cmd: «modeling» — не команда',
          bot.parse_model_command('modeling') is None)
    check('model-cmd: «model2» — не команда',
          bot.parse_model_command('model2') is None)
    check('model-cmd: «sum 1d» — не команда',
          bot.parse_model_command('sum 1d') is None)

    # 4. Ожидание номера: только свой чат и только до дедлайна.
    pending = {'chat_id': -100, 'expires_at': 100.0}
    check('model: свой чат в срок — ждём', bot.model_choice_is_active(pending, -100, now=50.0))
    check('model: чужой чат — не ждём', not bot.model_choice_is_active(pending, -200, now=50.0))
    check('model: срок вышел — не ждём', not bot.model_choice_is_active(pending, -100, now=101.0))
    check('model: пустое ожидание — не ждём', not bot.model_choice_is_active(None, -100, now=0))
    check('model: ожидание не задано — не ждём',
          not bot.model_choice_is_active(APP._MODEL_CHOICE_PENDING, -100))

    # 5. Профиль Qwen и модели OpenCode в get_model_generation_config.
    #    Чанк из MODEL_CONFIG.txt (OPENROUTER_/OPENCODE_CHUNK_MAX_CHARS) важнее
    #    профиля, поэтому здесь эти переопределения временно очищены.
    saved_provider = APP.LLM_PROVIDER
    saved_chunks = (APP.OPENROUTER_CHUNK_MAX_CHARS, APP.OPENCODE_CHUNK_MAX_CHARS)
    try:
        APP.OPENROUTER_CHUNK_MAX_CHARS = ''
        qwen = APP.get_model_generation_config('qwen/qwen3.8-flash', provider='openrouter')
        check('qwen: окно 1M', qwen['context_limit_tokens'] == 1000000, qwen)
        check('qwen: выход 30000 (резерв 402)',
              qwen['output_max_tokens'] == 30000, qwen)
        check('qwen: чанк 100K', qwen['chunk_max_chars'] == 100000, qwen)
        APP.OPENCODE_CHUNK_MAX_CHARS = ''
        ds = APP.get_model_generation_config('deepseek-v4.1-flash', provider='opencode')
        check('deepseek: чанк 60K из профиля', ds['chunk_max_chars'] == 60000, ds)
        # OpenCode Go: потолок 32 768 — рассуждения идут из него же, на счётных
        # задачах доходили до 20 685 токенов (замер 28.10), 16 384 обрезало бы.
        check('deepseek OpenCode: выход 32768',
              ds['output_max_tokens'] == 32768, ds)
        # GLM-5.3-Flash — та же подписка OpenCode Go: окно 1M, выход в
        # каталоге до 131 072, в запросе режем 32 768 (рассуждения из него же).
        glm = APP.get_model_generation_config('glm-5.3-flash', provider='opencode')
        check('glm: окно 1M', glm['context_limit_tokens'] == 1000000, glm)
        check('glm: выход 32768', glm['output_max_tokens'] == 32768, glm)
        check('glm: чанк 100K из профиля', glm['chunk_max_chars'] == 100000, glm)
        # Token Harbor: та же модель DeepSeek, что на OpenCode Go, но бесплатный
        # шлюз. Чанк из MODEL_CONFIG.txt (TOKENHARBOR_CHUNK_MAX_CHARS) важнее
        # профиля, поэтому здесь переопределение временно очищено.
        saved_th_chunk = APP.TOKENHARBOR_CHUNK_MAX_CHARS
        APP.TOKENHARBOR_CHUNK_MAX_CHARS = ''
        th = APP.get_model_generation_config('deepseek-v4.1-flash:free', provider='tokenharbor')
        check('tokenharbor: окно 1 048 576', th['context_limit_tokens'] == 1048576, th)
        check('tokenharbor: выход 120000', th['output_max_tokens'] == 120000, th)
        check('tokenharbor: чанк 60K из профиля', th['chunk_max_chars'] == 60000, th)
        APP.TOKENHARBOR_CHUNK_MAX_CHARS = saved_th_chunk

        # 5b. Подпись reasoning для сообщений о смене модели: значение из
        #     конфига + имя ключа, чтобы владелец видел, где это править.
        saved_effort = (APP.GEMINI_REASONING_EFFORT, APP.OPENROUTER_REASONING_EFFORT,
                        APP.NVIDIA_REASONING_EFFORT, APP.OPENCODE_REASONING_EFFORT,
                        APP.TOKENHARBOR_REASONING_EFFORT)
        try:
            APP.OPENCODE_REASONING_EFFORT = 'medium'
            check('reasoning: opencode — значение и имя ключа',
                  APP.reasoning_display('opencode') == 'medium (OPENCODE_REASONING_EFFORT)',
                  APP.reasoning_display('opencode'))
            APP.TOKENHARBOR_REASONING_EFFORT = 'low'
            check('reasoning: tokenharbor — значение и имя ключа',
                  APP.reasoning_display('tokenharbor') == 'low (TOKENHARBOR_REASONING_EFFORT)',
                  APP.reasoning_display('tokenharbor'))
            APP.GEMINI_REASONING_EFFORT = 'high'
            check('reasoning: google — свой ключ',
                  APP.reasoning_display('google') == 'high (GEMINI_REASONING_EFFORT)',
                  APP.reasoning_display('google'))
            APP.NVIDIA_REASONING_EFFORT = ''
            check('reasoning: пусто → дефолт модели',
                  APP.reasoning_display('nvidia') == 'не задан → дефолт модели',
                  APP.reasoning_display('nvidia'))
            check('reasoning: неизвестный провайдер → дефолт модели',
                  APP.reasoning_display('nope') == 'не задан → дефолт модели')
            check('reasoning: провайдер по умолчанию — активный',
                  APP.reasoning_display() == APP.reasoning_display(APP.LLM_PROVIDER))
        finally:
            (APP.GEMINI_REASONING_EFFORT, APP.OPENROUTER_REASONING_EFFORT,
             APP.NVIDIA_REASONING_EFFORT, APP.OPENCODE_REASONING_EFFORT,
             APP.TOKENHARBOR_REASONING_EFFORT) = saved_effort
        ds_nv = APP.get_model_generation_config('deepseek-ai/deepseek-v4.1-flash',
                                                provider='nvidia')
        check('deepseek NVIDIA: выход 16384 (как было)',
              ds_nv['output_max_tokens'] == 16384, ds_nv)
    finally:
        APP.LLM_PROVIDER = saved_provider
        APP.OPENROUTER_CHUNK_MAX_CHARS, APP.OPENCODE_CHUNK_MAX_CHARS = saved_chunks

    # 6. Настоящий путь /model на временном конфиге: провайдер + модель в файл,
    #    глобалы перечитаны. Раскладка файла — как в боевом MODEL_CONFIG.txt:
    #    блок на провайдера (заголовок + его параметры) и хвостовой раздел
    #    «АКТИВНАЯ МОДЕЛЬ». Строка модели активного провайдера лежит дважды:
    #    в блоке и в хвосте (читается последней), и обе копии ведёт бот.
    path = '/tmp/opencode/test_model_choice_cfg.txt'
    keys = ('LLM_PROVIDER', 'CURRENT_MODEL', 'USE_REASONING', 'USE_HTML_EXPORT',
            'MODEL_CONFIG_FILE', 'GEMINI_DEFAULT_MODEL', 'OPENROUTER_DEFAULT_MODEL',
            'NVIDIA_DEFAULT_MODEL', 'OPENCODE_DEFAULT_MODEL', 'TOKENHARBOR_DEFAULT_MODEL')
    snap = {k: _state_get(k) for k in keys}
    gkeys = ('GEMINI_TEMPERATURE', 'OPENROUTER_TEMPERATURE', 'OPENCODE_TEMPERATURE')
    gsnap = {k: _state_get(k) for k in gkeys}

    def tail_lines(text):
        """Живые строки хвостового раздела «АКТИВНАЯ МОДЕЛЬ». Чистая."""
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if '═══ АКТИВНАЯ МОДЕЛЬ' in line:
                return [x.strip() for x in lines[i + 1:]
                        if x.strip() and not x.strip().startswith('#')]
        return []

    try:
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('# ═══ GOOGLE / GEMINI ═══\n'
                     'GEMINI_MODEL=gemini-3.8-flash\n'
                     '# ═══ OPENROUTER ═══\n'
                     'OPENROUTER_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free\n'
                     '# ═══ OPENCODE GO ═══\n'
                     'OPENCODE_MODEL=\n'
                     'OPENCODE_REASONING_EFFORT=low\n'
                     'OPENCODE_CHUNK_MAX_CHARS=40000\n'
                     '# ═══ АКТИВНАЯ МОДЕЛЬ (строки пишет бот командой /model) ═══\n'
                     'LLM_PROVIDER=google\n')
        APP.MODEL_CONFIG_FILE = path
        new_model = APP.apply_model_selection('opencode', 'deepseek-v4.1-flash')
        text = open(path, encoding='utf-8').read()
        check('model: выбор применён — активная модель DeepSeek',
              new_model == 'deepseek-v4.1-flash' and APP.CURRENT_MODEL == new_model,
              (new_model, APP.CURRENT_MODEL))
        check('model: провайдер переключён', APP.LLM_PROVIDER == 'opencode',
              APP.LLM_PROVIDER)
        check('model: OPENCODE_MODEL записан',
              'OPENCODE_MODEL=deepseek-v4.1-flash' in text, text)
        check('model: чужой провайдер не тронут',
              'OPENROUTER_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free' in text, text)
        check('model: ровно одна строка LLM_PROVIDER',
              text.count('LLM_PROVIDER=') == 1, text)
        check('model: строка модели — копия в блоке и копия в хвосте',
              text.count('OPENCODE_MODEL=deepseek-v4.1-flash') == 2, text)
        check('model: в хвосте — провайдер и его модель',
              tail_lines(text) == ['LLM_PROVIDER=opencode',
                                   'OPENCODE_MODEL=deepseek-v4.1-flash'],
              tail_lines(text))

        # Повторный выбор другой модели: строки не плодятся.
        APP.apply_model_selection('google', 'gemini-3.8-flash')
        text2 = open(path, encoding='utf-8').read()
        check('model: повторный выбор — одна строка LLM_PROVIDER',
              text2.count('LLM_PROVIDER=') == 1, text2)
        check('model: повторный выбор — Gemini активен',
              APP.LLM_PROVIDER == 'google' and APP.CURRENT_MODEL == 'gemini-3.8-flash',
              (APP.LLM_PROVIDER, APP.CURRENT_MODEL))
        check('model: правка не съела OPENCODE_MODEL',
              'OPENCODE_MODEL=deepseek-v4.1-flash' in text2, text2)
        check('model: в хвосте остался только активный провайдер',
              tail_lines(text2) == ['LLM_PROVIDER=google',
                                    'GEMINI_MODEL=gemini-3.8-flash'],
              tail_lines(text2))
        check('model: у Gemini тоже две копии',
              text2.count('GEMINI_MODEL=gemini-3.8-flash') == 2, text2)

        # OPENCODE_* из файла доходят до глобалов.
        check('opencode: effort из файла', APP.OPENCODE_REASONING_EFFORT == 'low',
              APP.OPENCODE_REASONING_EFFORT)
        check('opencode: чанк из файла', APP.OPENCODE_CHUNK_MAX_CHARS == '40000',
              APP.OPENCODE_CHUNK_MAX_CHARS)

        # 6b. Копии разъехались (правка файла руками): действует последняя
        #     строка, но загрузчик говорит об этом вслух — раньше молчал.
        import contextlib
        import io
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('OPENCODE_MODEL=OLD-MODEL\n'
                     'LLM_PROVIDER=opencode\n'
                     'OPENCODE_MODEL=deepseek-v4.1-flash\n')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            got = APP.load_model_config(path)[0]
        check('model: расхождение копий — победила последняя строка',
              got == 'deepseek-v4.1-flash', got)
        check('model: о расхождении копий сказано в логе',
              'Дубликат ключа OPENCODE_MODEL' in buf.getvalue(), buf.getvalue())
    finally:
        for k, v in snap.items():
            _state_set(k, v)
        for k, v in gsnap.items():
            _state_set(k, v)
        try:
            os.remove(path)
        except OSError:
            pass

    # 7. Клиент OpenCode Go: без x-opencode-session шлюз отвечает 400
    #    MissingSessionID (проверено живым запросом 27.10), поэтому заголовок
    #    обязан быть в клиенте, а не только в документации.
    headers = dict(APP.opencode_client.default_headers or {})
    check('opencode: в клиенте есть x-opencode-session',
          bool(headers.get('x-opencode-session')), headers)
    check('opencode: клиент называет себя своим user-agent',
          str(headers.get('user-agent', '')).startswith('ChatSumBot/'), headers)
    check('opencode: адрес шлюза — Go-инференс',
          str(APP.opencode_client.base_url).startswith(
              'https://opencode.ai/inference/go/openai/v1'),
          APP.opencode_client.base_url)

    # 7b. Клиент Token Harbor: адрес шлюза tokenharbor.ai, без спец-заголовков
    #     (шлюз OpenAI-совместимый, ключ — обычный Bearer).
    check('tokenharbor: клиент создан',
          APP.tokenharbor_client is not None, APP.tokenharbor_client)
    check('tokenharbor: адрес шлюза — tokenharbor.ai/v1',
          str(APP.tokenharbor_client.base_url).startswith('https://tokenharbor.ai/v1'),
          APP.tokenharbor_client.base_url)


def test_model_command_flow():
    """Сценарий /model: список → номер в том же чате → переключение.

    Файл конфигурации — временный; Telegram-клиент подменён, сети нет.
    """
    from types import SimpleNamespace as NS

    posted, deleted = [], []

    class Event:
        def __init__(self, text, number=None, chat_id=-1000000000123):
            self.raw_text = text
            self.chat_id = chat_id
            self.id = 5
            self.reply_to = None
            self._number = number
            self.pattern_match = NS(group=lambda i: self._number)

        async def get_chat(self):
            return NS(title='Проверка')

        async def delete(self):
            deleted.append(self.raw_text)

    class Client:
        async def send_message(self, dest, text, reply_to=None):
            posted.append((dest, text))

    path = '/tmp/opencode/test_model_flow_cfg.txt'
    keys = ('LLM_PROVIDER', 'CURRENT_MODEL', 'MODEL_CONFIG_FILE',
            'GEMINI_DEFAULT_MODEL', 'OPENROUTER_DEFAULT_MODEL',
            'OPENCODE_DEFAULT_MODEL', 'NVIDIA_DEFAULT_MODEL',
            'GEMINI_REASONING_EFFORT', 'OPENROUTER_REASONING_EFFORT',
            'OPENCODE_REASONING_EFFORT', 'TOKENHARBOR_REASONING_EFFORT',
            'USE_REASONING')
    snap = {k: _state_get(k) for k in keys}
    # Провайдер на входе — из живого MODEL_CONFIG.txt: он может быть любым
    # (бот пишет туда выбор командой /model), привязываться к 'google' нельзя.
    initial_provider = APP.LLM_PROVIDER
    saved = (APP.telegram_client, APP._MODEL_CHOICE_PENDING,
             APP._REASONING_CHOICE_PENDING)
    loop = asyncio.get_event_loop()
    chat_id = -1000000000123
    try:
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('LLM_PROVIDER=google\n'
                     'GEMINI_MODEL=gemini-3.8-flash\n'
                     'OPENROUTER_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free\n'
                     'OPENCODE_MODEL=\n')
        APP.MODEL_CONFIG_FILE = path
        APP.telegram_client = Client()
        APP._MODEL_CHOICE_PENDING = {'chat_id': None, 'expires_at': 0.0}
        APP._REASONING_CHOICE_PENDING = {
            'chat_id': None, 'provider': None, 'model': None, 'expires_at': 0.0}

        # 1. /model без номера: список ушёл в тот же чат, ожидание включено.
        with _quiet():
            loop.run_until_complete(APP.handle_model_command(Event('/model')))
        check('flow: список отправлен в чат команды',
              bool(posted) and posted[0][0] == chat_id, posted)
        check('flow: в списке все пять моделей',
              all(x in posted[0][1] for x in ('1. Qwen 3.8 Flash', '2. DeepSeek',
                                              '3. Gemini 3.8 Flash',
                                              '4. GLM-5.3-Flash',
                                              '5. DeepSeek V4.1 Flash Free')), posted[0][1])
        check('flow: команда /model удалена', deleted == ['/model'], deleted)
        check('flow: ожидание номера включено',
              APP._MODEL_CHOICE_PENDING['chat_id'] == chat_id,
              APP._MODEL_CHOICE_PENDING)

        # 2. Цифра в чужом чате ничего не меняет.
        posted.clear()
        with _quiet():
            loop.run_until_complete(
                APP.handle_model_choice_number(Event('2', chat_id=-1000000000999)))
        check('flow: цифра в чужом чате — тишина', posted == [] and deleted == ['/model'],
              (posted, deleted))
        check('flow: провайдер не сменился', APP.LLM_PROVIDER == initial_provider,
              (APP.LLM_PROVIDER, initial_provider))

        # 3. Цифра в том же чате: переключение и подтверждение.
        with _quiet():
            loop.run_until_complete(APP.handle_model_choice_number(Event('2')))
        check('flow: №2 — провайдер opencode', APP.LLM_PROVIDER == 'opencode',
              APP.LLM_PROVIDER)
        check('flow: №2 — модель DeepSeek', APP.CURRENT_MODEL == 'deepseek-v4.1-flash',
              APP.CURRENT_MODEL)
        check('flow: подтверждение с названием модели',
              bool(posted) and 'DeepSeek V4.1 Flash' in posted[0][1], posted)
        check('flow: в подтверждении текущий reasoning',
              bool(posted) and f'Reasoning: {APP.reasoning_display()}' in posted[0][1],
              posted)
        check('flow: цифра удалена', deleted == ['/model', '2'], deleted)
        check('flow: ожидание сброшено',
              APP._MODEL_CHOICE_PENDING['chat_id'] is None, APP._MODEL_CHOICE_PENDING)
        text = open(path, encoding='utf-8').read()
        check('flow: запись в файл — провайдер и модель',
              'LLM_PROVIDER=opencode' in text and 'OPENCODE_MODEL=deepseek-v4.1-flash' in text,
              text)

        # 3b. Сразу после модели — список reasoning для неё.
        check('flow: reasoning-список показан',
              len(posted) >= 2 and 'Выберите уровень рассуждений' in posted[1][1], posted)
        check('flow: reasoning ждёт номер в этом чате',
              APP._REASONING_CHOICE_PENDING['chat_id'] == chat_id,
              APP._REASONING_CHOICE_PENDING)
        check('flow: reasoning привязан к выбранной модели',
              APP._REASONING_CHOICE_PENDING['provider'] == 'opencode'
              and APP._REASONING_CHOICE_PENDING['model'] == 'deepseek-v4.1-flash',
              APP._REASONING_CHOICE_PENDING)

        # 3c. Номер reasoning пишет OPENCODE_REASONING_EFFORT и сбрасывает ожидание.
        posted.clear()
        deleted.clear()
        with _quiet():
            loop.run_until_complete(APP.handle_model_choice_number(Event('3')))
        check('flow: reasoning выбран (medium)',
              APP.OPENCODE_REASONING_EFFORT == 'medium', APP.OPENCODE_REASONING_EFFORT)
        check('flow: reasoning записан в файл',
              'OPENCODE_REASONING_EFFORT=medium' in open(path, encoding='utf-8').read())
        check('flow: подтверждение reasoning',
              bool(posted) and 'medium' in posted[0][1], posted)
        check('flow: ожидание reasoning сброшено',
              APP._REASONING_CHOICE_PENDING['chat_id'] is None,
              APP._REASONING_CHOICE_PENDING)
        check('flow: цифра reasoning удалена', deleted == ['3'], deleted)
        check('flow: USE_REASONING включён', APP.USE_REASONING is True,
              APP.USE_REASONING)

        # 4. /model 1 выбирает сразу, без ожидания. Reasoning не отправляем —
        #    у openrouter должно остаться прежнее значение.
        openrouter_effort_before = APP.OPENROUTER_REASONING_EFFORT
        posted.clear()
        with _quiet():
            loop.run_until_complete(APP.handle_model_command(Event('/model 1', number='1')))
        check('flow: /model 1 — Qwen без ожидания',
              APP.LLM_PROVIDER == 'openrouter' and APP.CURRENT_MODEL == 'qwen/qwen3.8-flash',
              (APP.LLM_PROVIDER, APP.CURRENT_MODEL))
        check('flow: /model 1 — подтверждение', bool(posted) and 'Qwen 3.8 Flash' in posted[0][1],
              posted)
        check('flow: /model 1 не включает ожидание',
              APP._MODEL_CHOICE_PENDING['chat_id'] is None, APP._MODEL_CHOICE_PENDING)
        check('flow: /model 1 — reasoning ждёт номер',
              APP._REASONING_CHOICE_PENDING['chat_id'] == chat_id
              and APP._REASONING_CHOICE_PENDING['provider'] == 'openrouter',
              APP._REASONING_CHOICE_PENDING)
        check('flow: без ответа прежний reasoning не тронут',
              APP.OPENROUTER_REASONING_EFFORT == openrouter_effort_before,
              (APP.OPENROUTER_REASONING_EFFORT, openrouter_effort_before))

        # 4b. Псевдоним /models: тот же список и то же ожидание номера.
        posted.clear()
        deleted.clear()
        with _quiet():
            loop.run_until_complete(APP.handle_model_command(Event('/models')))
        check('flow: /models — тот же список',
              bool(posted) and '4. GLM-5.3-Flash' in posted[0][1], posted)
        check('flow: /models удалён', deleted == ['/models'], deleted)
        check('flow: /models включает ожидание',
              APP._MODEL_CHOICE_PENDING['chat_id'] == chat_id, APP._MODEL_CHOICE_PENDING)
        check('flow: /models отменил ожидание reasoning',
              APP._REASONING_CHOICE_PENDING['chat_id'] is None,
              APP._REASONING_CHOICE_PENDING)
        APP._MODEL_CHOICE_PENDING = {'chat_id': None, 'expires_at': 0.0}

        # 5. Номер вне диапазона — предупреждение, без переключения.
        posted.clear()
        with _quiet():
            loop.run_until_complete(APP.handle_model_command(Event('/model 9', number='9')))
        check('flow: №9 — предупреждение', bool(posted) and 'от 1 до 5' in posted[0][1], posted)
        check('flow: №9 — провайдер прежний', APP.LLM_PROVIDER == 'openrouter',
              APP.LLM_PROVIDER)
    finally:
        (APP.telegram_client, APP._MODEL_CHOICE_PENDING,
         APP._REASONING_CHOICE_PENDING) = saved
        for k, v in snap.items():
            _state_set(k, v)
        try:
            os.remove(path)
        except OSError:
            pass


def _now_utc():
    from datetime import timezone
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _quiet():
    """Контекстный менеджер: подавить stdout для тихих прогонов."""
    import contextlib
    import io
    return contextlib.redirect_stdout(io.StringIO())


# pytest: 74 хелпера test_* гоняет main(); отдельными тестами их не собираем
# (иначе двойной прогон и потеря встроенных проверок из тела main()).
for _name, _obj in list(globals().items()):
    if _name.startswith('test_') and callable(_obj):
        _obj.__test__ = False


def test_suite():
    """Единственный pytest-вход: полный прогон main(), падает на любом провале.

    Все проверки и их порядок сохранены как в исходном раннере (check копит
    FAILURES, main() возвращает код). CLI-режим ниже работает как раньше.
    """
    assert main() == 0, f"{len(FAILURES)} failed: {FAILURES}"


if __name__ == '__main__':
    sys.exit(main())