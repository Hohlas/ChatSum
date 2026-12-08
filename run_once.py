#!/usr/bin/env python3
"""Однократный запуск срочных заданий — точка входа для GitHub Actions.

Дежурный watch-цикл (лидер + standby через флаги в ветке state) опрашивает
inbox каждые ~30 сек и крутит due-задачи из SCHEDULE.txt. Слот due, если
в state.completed нет отметки за дату его последнего наступления (МСК), —
опоздание любой длины догоняется одним разом. Выполняет через общее ядро
ChatSumBot.scheduled_analysis_job / ChatSumBot.run_analysis.
В режиме --watch дополнительно опрашивает inbox (тема General канала
результатов): команда со ссылкой (`sum20 t.me/…`) либо команда в топике чата →
выполнение через ChatSumBot.run_analysis.

Тяжёлая логика живёт в пакете chatsum (duty_github/duty_liveness/duty_due/
duty_inbox/duty_leader); здесь — только разбор аргументов и тонкий вход.
Все прежние имена реэкспортируются, чтобы оставаться доступными как
`run_once.<name>` (контракт тестов и внешних вызовов).

Режимы:
  python run_once.py --due                              # всё, что в окне
  python run_once.py --watch [--watch-seconds 18000] [--poll-interval 30]
  python run_once.py --chat-id -100... --period 1d [--post-source] [--post-tg]
  python run_once.py --list                             # напечатать расписание
"""

import argparse
import asyncio
import sys

from dotenv import load_dotenv

# private.txt используем только на VPS; на Actions env приходит из секретов.
# override=False: уже заданные env (секреты Actions) не затираются.
load_dotenv('private.txt', override=False)

from chatsum.constants import MSK  # noqa: E402
from chatsum.duty_core import (  # noqa: E402
    DutyState,
    MAX_DUE_PER_ITERATION,
    _as_dict,
    _parse_utc,
    _utc_now,
    _utc_str,
    compute_due,
    due_fail_record,
    due_max_tasks,
    due_skip_info,
    duty_gap_info,
    format_gap_warning,
    format_liveness_text,
    is_liveness_text,
    leader_is_live,
    leader_should_yield,
    leader_watch_seconds,
    load_state,
    merge_completed,
    merge_states,
    new_leader_doc,
    prune_state,
    save_state,
    standby_should_promote,
    startup_should_yield,
    task_key,
    work_is_wedged,
)
from chatsum.duty_github import (  # noqa: E402
    KEY_CURSOR_STATE_FIELD,
    LEADER_FILE,
    LLM_KEY_CURSOR_STATE_FIELD,
    STATE_DEFAULT,
    STANDBY_FILE,
    WORK_FILE,
    gh_state_file_get,
    gh_state_file_put,
    handoff_enabled,
    leader_claim,
    leader_read,
    my_run_id,
    note_work_progress,
    prev_duty_heartbeat,
    pull_state_best_effort,
    push_state_best_effort,
    push_work_best_effort,
    restore_key_cursor,
    standby_claim,
    standby_read,
    state_path,
    store_key_cursor,
    work_claim,
    work_read,
    _verify_push,
)
from chatsum.duty_liveness import (  # noqa: E402
    liveness_ensure,
    liveness_find,
    liveness_post,
    liveness_set_next,
    liveness_tick,
)
from chatsum.duty_due import (  # noqa: E402
    cmd_list,
    fetch_main_files_once,
    git_push_schedule,
    preflight_actions_env,
    preflight_import_env,
    refresh_before_command,
    refresh_model_config_best_effort,
    refresh_runtime_files_best_effort,
    refresh_schedule_best_effort,
    run_due,
    run_due_once,
    _apply_model_text,
    _apply_schedule_text,
)
from chatsum.duty_inbox import (  # noqa: E402
    INBOX_MAX_ATTEMPTS,
    extract_chat_link,
    msg_topic_id,
    new_inbox_mem,
    poll_inbox_first,
    poll_inbox_once,
    process_inbox_message,
    _attempt_bump,
    _attempt_clear,
    _attempt_number,
    _inbox_state_save,
    _log_once,
    _notify_inbox,
)
from chatsum.duty_leader import (  # noqa: E402
    LEADER_HEARTBEAT_SEC,
    SCHEDULE_REFRESH_SEC,
    STARTUP_BARRIER_SEC,
    TG_MAX_DEAD_STREAK,
    run_manual,
    run_watch,
    _heartbeat_loop,
    _is_tg_disconnect_error,
    _leader_startup,
    _run_leader_loop,
    _run_standby_loop,
    _tg_try_reconnect,
    _watch_cleanup,
)

__all__ = (
    # entry points
    'parse_args', 'run',
    # constants
    'MSK', 'STATE_DEFAULT', 'LEADER_FILE', 'STANDBY_FILE', 'WORK_FILE',
    'MAX_DUE_PER_ITERATION', 'KEY_CURSOR_STATE_FIELD',
    'LLM_KEY_CURSOR_STATE_FIELD', 'LEADER_HEARTBEAT_SEC',
    'SCHEDULE_REFRESH_SEC', 'STARTUP_BARRIER_SEC', 'TG_MAX_DEAD_STREAK',
    'INBOX_MAX_ATTEMPTS',
    # state / duty_core
    'DutyState', 'load_state', 'save_state', 'prune_state', 'merge_states',
    'merge_completed', 'task_key', 'compute_due', 'due_max_tasks',
    'due_fail_record', 'due_skip_info', 'duty_gap_info',
    'format_gap_warning', 'format_liveness_text', 'is_liveness_text',
    'leader_is_live', 'leader_should_yield', 'startup_should_yield',
    'standby_should_promote', 'work_is_wedged', 'leader_watch_seconds',
    'new_leader_doc', '_utc_now', '_utc_str', '_parse_utc', '_as_dict',
    # github handoff
    'handoff_enabled', 'my_run_id', 'state_path', 'gh_state_file_get',
    'gh_state_file_put', 'leader_read', 'leader_claim', 'standby_read',
    'standby_claim', 'work_read', 'work_claim', 'prev_duty_heartbeat',
    'pull_state_best_effort', 'push_state_best_effort',
    'push_work_best_effort', 'note_work_progress', 'restore_key_cursor',
    'store_key_cursor', '_verify_push',
    # liveness
    'liveness_ensure', 'liveness_find', 'liveness_post', 'liveness_set_next',
    'liveness_tick',
    # due / runtime refresh / preflight / list
    'run_due', 'run_due_once', 'cmd_list', 'git_push_schedule',
    'fetch_main_files_once', 'refresh_runtime_files_best_effort',
    'refresh_schedule_best_effort', 'refresh_model_config_best_effort',
    'refresh_before_command', 'preflight_import_env', 'preflight_actions_env',
    '_apply_schedule_text', '_apply_model_text',
    # inbox
    'new_inbox_mem', 'poll_inbox_first', 'poll_inbox_once',
    'process_inbox_message', 'extract_chat_link', 'msg_topic_id',
    '_attempt_bump', '_attempt_clear', '_attempt_number', '_inbox_state_save',
    '_log_once', '_notify_inbox',
    # leader / watch
    'run_watch', 'run_manual', '_watch_cleanup', '_leader_startup',
    '_heartbeat_loop', '_run_leader_loop', '_run_standby_loop',
    '_is_tg_disconnect_error', '_tg_try_reconnect',
)



def parse_args(argv):
    p = argparse.ArgumentParser(description='Выполнить одну срочную задачу саммари и выйти.')
    g = p.add_mutually_exclusive_group()
    g.add_argument('--due', action='store_true',
                   help='Выполнить все задания из SCHEDULE.txt, попавшие в текущее окно')
    g.add_argument('--watch', action='store_true',
                   help='Цикл ~watch-seconds: due-задачи + опрос inbox (форвард + sum/copy)')
    g.add_argument('--list', action='store_true', help='Напечатать расписание и выйти')
    g.add_argument('--chat-id', type=int, help='Chat ID для ручного прогона')
    p.add_argument('--watch-seconds', type=int, default=7200,
                   help='Длительность цикла --watch, секунд (по умолчанию 7200 = 2 ч)')
    p.add_argument('--drain-all', action='store_true',
                   help='Только с --watch: в первой итерации выполнить все '
                        'накопившиеся слоты расписания, дальше обычный кап')
    p.add_argument('--poll-interval', type=int, default=30,
                   help='Пауза между итерациями --watch, секунд (по умолчанию 30)')
    p.add_argument('--period', default='1d', help='Период анализа (1d, 12h)')
    p.add_argument('--post-source', action='store_true', help='Публиковать результат в исходном чате')
    p.add_argument('--post-tg', action='store_true', help='Отправлять как сообщение Telegram вместо Telegraph')
    args = p.parse_args(argv)
    if not (args.due or args.list or args.watch or args.chat_id is not None):
        p.error('Укажите --due, --watch, --list или --chat-id')
    return args


def run(argv):
    args = parse_args(argv)

    if not preflight_import_env():
        return 2

    # main.py на уровне модуля создаёт TelegramClient. Telethon 1.34 при
    # конструировании обращается к текущему event loop (свойство loop →
    # get_running_loop()), поэтому на Python 3.11+ без запущенного цикла
    # импорт падает с RuntimeError. Создаём цикл явно до импорта main.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.get_event_loop()
        except RuntimeError:
            asyncio.set_event_loop(asyncio.new_event_loop())

    import main  # noqa: F401  (импорт безопасен после preflight)

    # Step 4b: one application object owns the LLM state; pass it (instead of
    # the module) as the context run_once helpers already accept.
    bot = main.ChatSumBot.from_env()

    if args.list:
        return cmd_list(bot)

    if not preflight_actions_env():
        return 2

    try:
        bot.load_env_config()
    except SystemExit:
        print("Ошибка конфигурации (см. выше). Проверьте Secrets/Variables репозитория.")
        return 2

    if args.due:
        return asyncio.run(run_due(bot, args))
    if args.watch:
        return asyncio.run(run_watch(bot, args))
    return asyncio.run(run_manual(bot, args))


if __name__ == '__main__':
    sys.exit(run(sys.argv[1:]))
