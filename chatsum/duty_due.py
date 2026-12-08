"""Due tasks and runtime config refresh for the duty watch.

Owns the per-slot due drain (`run_due_once`/`run_due`), the best-effort
SCHEDULE.txt / MODEL_CONFIG.txt refresh from origin/main, the SCHEDULE.txt
git push, `cmd_list` and the preflight env checks.
"""
import os
from datetime import datetime

from . import duty_core
from . import duty_github as gh
from .constants import MSK
from .duty_core import (
    DUE_FAIL_THRESHOLD,
    compute_due,
    due_fail_record,
    due_skip_info,
    prune_state,
    task_key,
    _utc_now,
    _utc_str,
)


def fetch_main_files_once(paths=('SCHEDULE.txt', 'MODEL_CONFIG.txt')):
    """Один git fetch + git show на каждый файл. Возвращает {path: text|None}.

    Рабочее дерево не трогается (только чтение origin/main) — безопасно
    посреди дежурства. Ошибка сети → None по всем файлам, ран не падает.
    """
    import subprocess
    texts = {p: None for p in paths}
    try:
        f = subprocess.run(['git', 'fetch', '--quiet', '--depth=1', 'origin', 'main'],
                           capture_output=True, text=True, timeout=60)
        if f.returncode != 0:
            return texts
        for p in paths:
            s = subprocess.run(['git', 'show', f'origin/main:{p}'],
                               capture_output=True, text=True, timeout=30)
            if s.returncode == 0 and s.stdout.strip():
                texts[p] = s.stdout if s.stdout.endswith('\n') else s.stdout + '\n'
    except Exception:
        pass
    return texts


def _read_local_text(path):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return fh.read()
    except Exception:
        return None


def _apply_schedule_text(bot, fresh):
    """Записать SCHEDULE.txt, если отличается от локального.

    Тихо при отсутствии изменений (частый случай при опросе перед
    каждой командой). Возвращает True/False.
    """
    if fresh is None:
        return False
    try:
        if _read_local_text(bot.SCHEDULE_FILE) == fresh:
            return True
        with open(bot.SCHEDULE_FILE, 'w', encoding='utf-8') as fh:
            fh.write(fresh)
        print("🔄 SCHEDULE.txt обновлён из origin/main")
        return True
    except Exception as e:
        print(f"⚠️ Не удалось обновить SCHEDULE.txt: {e}")
        return False


def _apply_model_text(bot, fresh):
    """Записать MODEL_CONFIG.txt (если отличается) + перечитать в рантайм.

    Перечитывание через bot.refresh_model_config() обновляет всё, включая
    LLM_PROVIDER, температуры, чанки и клиентов. Тихо без изменений.
    Возвращает True/False.
    """
    if fresh is None:
        return False
    try:
        if _read_local_text(bot.MODEL_CONFIG_FILE) == fresh:
            return True
        old_provider = getattr(bot, 'LLM_PROVIDER', '?')
        old_model = getattr(bot, 'CURRENT_MODEL', '?')
        with open(bot.MODEL_CONFIG_FILE, 'w', encoding='utf-8') as fh:
            fh.write(fresh)
    except Exception as e:
        print(f"⚠️ Не удалось обновить MODEL_CONFIG.txt: {e}")
        return False
    try:
        refresh = getattr(bot, 'refresh_model_config', None)
        if callable(refresh):
            refresh()
        else:
            bot.CURRENT_MODEL, bot.USE_REASONING, bot.USE_HTML_EXPORT = \
                bot.load_model_config(bot.MODEL_CONFIG_FILE)
        new_provider = getattr(bot, 'LLM_PROVIDER', '?')
        new_model = getattr(bot, 'CURRENT_MODEL', '?')
        if new_provider != old_provider or new_model != old_model:
            print(f"🔄 MODEL_CONFIG обновлён: "
                  f"провайдер {old_provider}→{new_provider}, модель {old_model}→{new_model}")
        else:
            print(f"🔄 MODEL_CONFIG обновлён (провайдер {new_provider}, модель {new_model})")
        return True
    except Exception as e:
        print(f"⚠️ Не удалось перечитать MODEL_CONFIG.txt: {e}")
        return False


def refresh_schedule_best_effort(bot):
    """Обновить локальный SCHEDULE.txt из origin/main.

    За 5-часовой ран файл протухает: правки владельца и других ранов
    иначе не видны. Локальных незапушенных правок у дежурного не бывает
    (_sched_add/_sched_unsch пушат сразу либо откатывают), так что
    перезапись безопасна. Возвращает True/False.
    """
    texts = fetch_main_files_once(('SCHEDULE.txt',))
    return _apply_schedule_text(bot, texts.get('SCHEDULE.txt'))


def refresh_model_config_best_effort(bot):
    """Обновить локальный MODEL_CONFIG.txt из origin/main + перечитать.

    Один push в main меняет настройки модели без смены Secrets/Variables
    и без перезапуска дежурства: следующая команда уже работает
    с новыми значениями. Возвращает True/False.
    """
    texts = fetch_main_files_once(('MODEL_CONFIG.txt',))
    return _apply_model_text(bot, texts.get('MODEL_CONFIG.txt'))


def refresh_runtime_files_best_effort(bot, fresh=None):
    """Refresh SCHEDULE.txt + MODEL_CONFIG.txt: один fetch на оба файла.

    fresh — предзагруженный dict fetch_main_files_once() (точка перед
    командой и тесты); None — дотянуть самому. Тихо без изменений.
    """
    texts = fresh if fresh is not None else fetch_main_files_once()
    ok_sched = _apply_schedule_text(bot, texts.get('SCHEDULE.txt'))
    ok_model = _apply_model_text(bot, texts.get('MODEL_CONFIG.txt'))
    return ok_sched and ok_model


def refresh_before_command(bot, why):
    """Обновить настройки перед исполнением команды (best-effort).

    Коммит владельца в main применяется без перезапуска дежурства;
    конфиг дальше заморожен на время задачи (переключения посреди
    чанков нет). Не сработало — команда идёт на текущем конфиге, тихо:
    fetch-падения и так молчаливые, спам в лог не нужен.
    Возвращает True/False.
    """
    try:
        return bool(refresh_runtime_files_best_effort(bot))
    except Exception:
        return False


def git_push_schedule(message):
    """Коммитит SCHEDULE.txt и пушит в origin main (rebase-retry при гонке).

    Возвращает True/False. Вызывается только когда расписание уже сохранено
    в файл; при False файл локально изменён, но в GitHub ничего не ушло.
    """
    import subprocess

    def run(args):
        return subprocess.run(['git', *args], capture_output=True, text=True)

    if run(['add', '--', 'SCHEDULE.txt']).returncode != 0:
        print("⚠️ git add SCHEDULE.txt не прошёл")
        return False
    r = run(['-c', 'user.name=chatsum-bot',
             '-c', 'user.email=chatsum-bot@users.noreply.github.com',
             'commit', '-m', message])
    if r.returncode != 0:
        out = (r.stdout or '') + (r.stderr or '')
        if 'nothing to commit' in out:
            return True  # содержимое уже закоммичено
        print(f"⚠️ git commit не прошёл: {out.strip()}")
        return False
    for attempt in range(1, 4):
        # HEAD:main — работает и на detached HEAD (так чекаутит checkout@v4)
        r = run(['push', 'origin', 'HEAD:main'])
        if r.returncode == 0:
            return True
        print(f"⚠️ git push отклонён (попытка {attempt}/3): "
              f"{(r.stderr or r.stdout).strip()}")
        # Гонка с чужим пушем: подтянуть историю (shallow → unshallow) и rebase.
        run(['fetch', '--unshallow', 'origin'])  # не shallow → ошибка, неважно
        f = run(['fetch', 'origin', 'main'])
        if f.returncode != 0:
            print(f"⚠️ git fetch не прошёл: {(f.stderr or f.stdout).strip()}")
            return False
        p = run(['rebase', 'origin/main'])
        if p.returncode != 0:
            print(f"⚠️ rebase не удался: {(p.stderr or p.stdout).strip()}")
            run(['rebase', '--abort'])
            return False
    return False


# ──────────────────────────────────────────────
# Preflight окружения (понятные ошибки до start())
# ──────────────────────────────────────────────

def preflight_import_env():
    """Минимум для безопасного импорта main (на верхнем уровне читается int(API_ID)).

    Проверяем до import main: int(API_ID) и конструктивность StringSession,
    иначе битый/пустой TELEGRAM_SESSION уронит import (ValueError).
    """
    api_id = os.getenv('TELEGRAM_API_ID', '').strip()
    if not api_id:
        print("❌ TELEGRAM_API_ID не задан (GitHub Secret TELEGRAM_API_ID).")
        return False
    try:
        int(api_id)
    except ValueError:
        print(f"❌ TELEGRAM_API_ID должен быть числом, получено: {api_id!r}")
        return False

    # В Actions env TELEGRAM_SESSION всегда определён (часто пустой, если секрет
    # не заполнен). Пустой секрет — это ОШИБКА конфигурации: со строкой-пустышкой
    # main.py трактует маршрут как VPS-файловую сессию. Отличаем «пуст» от «не задан».
    if 'TELEGRAM_SESSION' in os.environ and not os.environ['TELEGRAM_SESSION'].strip():
        print("❌ TELEGRAM_SESSION пуст (секрет TELEGRAM_SESSION не заполнен).")
        print("   Перевыпустите сессию: python gen_session.py, обновите секрет.")
        return False

    session_str = os.getenv('TELEGRAM_SESSION', '').strip()
    if session_str:
        from telethon.sessions import StringSession
        try:
            StringSession(session_str)
        except Exception:
            print("❌ TELEGRAM_SESSION повреждён/некорректен (StringSession не создаётся).")
            print("   Перевыпустите сессию: python gen_session.py, обновите секрет.")
            return False
    return True


def preflight_actions_env():
    """Полный набор env для выполнения задач — до client.start()."""
    ok = True
    for var, label in [
        ('TELEGRAM_API_HASH', 'TELEGRAM_API_HASH'),
        ('TELEGRAM_PHONE', 'TELEGRAM_PHONE'),
        ('TELEGRAM_SESSION', 'TELEGRAM_SESSION (StringSession)'),
    ]:
        if not os.getenv(var, '').strip():
            print(f"❌ Не задан {label}. Проверьте Secrets в настройках репозитория.")
            ok = False
    if (not os.getenv('GOOGLE_API_KEY', '').strip()
            and not os.getenv('GOOGLE_API_KEYS', '').strip()
            and not os.getenv('OPENROUTER_API_KEY', '').strip()
            and not os.getenv('OPENCODE_GO_API_KEY', '').strip()
            and not os.getenv('TOKENHARBOR_API_KEY', '').strip()
            and not os.getenv('NVIDIA_API_KEY', '').strip()):
        print("❌ Не задан ни один LLM-ключ (GOOGLE_API_KEY/GOOGLE_API_KEYS, OPENROUTER_API_KEY, OPENCODE_GO_API_KEY, TOKENHARBOR_API_KEY или NVIDIA_API_KEY). Проверьте Secrets в настройках репозитория.")
        ok = False
    return ok


# ──────────────────────────────────────────────
# Команды
# ──────────────────────────────────────────────

def cmd_list(bot):
    entries = bot.load_schedule(bot.SCHEDULE_FILE)
    if not entries:
        print("(расписание пусто)")
        return 0
    print("Расписание (МСК):")
    for e in entries:
        period = e['period'] + ('+' if e['post_to_source'] else '') + ('-' if e.get('post_as_telegram') else '')
        sched_key = task_key(e)
        print(f"  {e['chat_id']} | {e['hour']:02d}:{e['minute']:02d} | {period}   (key: {sched_key})")
    return 0


async def run_due_once(bot, args, state, path, max_tasks=None, quiet_idle=False,
                     hold_partial=False):
    """Одна итерация due-задач: compute → dedup → выполнение → save.

    Соединение уже установлено вызывателем (run_due / run_watch).
    Отметка completed — строго при ok is True (флаг в самом конце).
    Провал — счётчик due_fails (общий через API-push), пропуск 10 мин после
    трёх подряд провалов. max_tasks ограничивает число задач за вызов
    (watch ставит MAX_DUE_PER_ITERATION, чтобы догон не хоронил inbox;
    None = все, для ручного --due). Возвращает число невыполненных задач.
    quiet_idle=True — пустые исходы («нет слотов» / «всё на backoff»)
    молчат (для прореживания лога лидера); рабочая печать не трогается.
    hold_partial=True — частичное не публикуется сразу, а возвращается
    маркером для досчёта повтором слота (только дежурный цикл; ручной --due
    без повторов публикует как раньше).
    """
    now_msk = datetime.now(MSK)
    now_naive = now_msk.replace(second=0, microsecond=0)
    entries = bot.load_schedule(bot.SCHEDULE_FILE)
    due = compute_due(entries, now_naive, state.get('completed'))
    if not due:
        if not quiet_idle:
            print(f"[{now_msk.strftime('%Y-%m-%d %H:%M:%S')} МСК] Нет необработанных слотов.")
        return 0

    completed = state.setdefault('completed', {})
    due_fails = state.setdefault('due_fails', {})

    pending = []
    for entry, occurrence, date_key in due:
        key = task_key(entry)
        if completed.get(key) == date_key:
            print(f"⏭️  Уже выполнено: {key} ({date_key})")
            continue
        if due_skip_info(due_fails, key):
            print(f"⏭️  Пропускаю до восстановления: {key} "
                  f"({due_fails[key].get('n')} провалов подряд)")
            continue
        pending.append((entry, occurrence, key, date_key))

    if not pending:
        if not quiet_idle:
            print("Все должные задания выполнены или на backoff.")
        return 0

    if max_tasks is not None and len(pending) > max_tasks:
        print(f"⏳ Due-кап: беру {max_tasks} из {len(pending)}, "
              f"остальные — следующими итерациями (inbox вперёд).")
        pending = pending[:max_tasks]

    # Свежий конфиг к старту задач (коммит без перезапуска); при сбое молча
    # едем на текущем. Только когда есть работа — в простое fetch не нужен.
    refresh_before_command(bot, 'Due')

    failed = 0
    for entry, occurrence, key, date_key in pending:
        print(f"▶️  Выполняю: {key} (слот {occurrence} МСК)")
        # Досчёт как у inbox: повтор слота берёт готовые чанки из кэша.
        resume_key = f"due:{key}:{date_key}"
        try:
            ok = await bot.scheduled_analysis_job(
                entry['chat_id'],
                entry['period'],
                entry['post_to_source'],
                entry.get('post_as_telegram', False),
                resume_key=resume_key,
                hold_partial=hold_partial,
            )
        except Exception as e:
            ok = False
            print(f"❌ Исключение при выполнении {key}: {e}")
        if ok is True:
            completed[key] = date_key
            state['last_run_utc'] = _utc_str(_utc_now())
            due_fails.pop(key, None)
            prune_state(state)
            duty_core.save_state(path, state)
            # Длинный ран: сразу делимся прогрессом с преемником (best-effort).
            if gh.handoff_enabled():
                gh.push_state_best_effort(path)
            print(f"✅ {key} выполнено, записано в state")
        else:
            failed += 1
            held = isinstance(ok, dict) and ok.get('held_partial')
            if held:
                print(f"⏳ {key} частично ({ok.get('errors', '?')} ч. с ошибками) — "
                      f"досчёт следующим повтором слота")
            due_fails[key] = due_fail_record(due_fails, key)
            rec = due_fails[key]
            duty_core.save_state(path, state)
            if gh.handoff_enabled():
                gh.push_state_best_effort(path)
            print(f"❌ {key} НЕ выполнено (провал {rec['n']}) — повтор позже")
            if held and hold_partial and rec.get('n') == DUE_FAIL_THRESHOLD:
                # Только вошли в тишину скипа: отдать честно помеченное
                # частичное (пересборка из кэша; целый кэш — без запросов к
                # API). Слот всё равно досчитается после окна.
                try:
                    await bot.scheduled_analysis_job(
                        entry['chat_id'],
                        entry['period'],
                        entry['post_to_source'],
                        entry.get('post_as_telegram', False),
                        resume_key=resume_key,
                        hold_partial=False,
                        extra_stats_line=(f"⏳ Слот уходит в тишину после {rec['n']} провалов — "
                                          f"результат частичный, досчёт продолжится"),
                    )
                except Exception as e:
                    print(f"⚠️ {key}: публикация частичного при входе в скип не удалась: {e}")
    return failed


async def run_due(bot, args):
    path = gh.state_path()
    state = duty_core.load_state(path)
    gh.restore_key_cursor(bot, state)

    try:
        await bot.telegram_client.start(phone=bot.PHONE)
    except Exception as e:
        print(f"❌ Не удалось подключиться к Telegram: {e}")
        print("   Проверьте TELEGRAM_SESSION / TELEGRAM_API_ID / TELEGRAM_API_HASH.")
        return 1

    try:
        failed = await run_due_once(bot, args, state, path)
    finally:
        gh.store_key_cursor(bot, state)
        try:
            duty_core.save_state(path, state)
        except Exception as e:
            print(f"⚠️ Не удалось сохранить state: {e}")
        try:
            await bot.telegram_client.disconnect()
        except Exception as e:
            print(f"⚠️ Ошибка при disconnect: {e}")
        try:
            await bot.http_client.aclose()
        except Exception as e:
            print(f"⚠️ Ошибка при закрытии http_client: {e}")

    return 1 if failed else 0
