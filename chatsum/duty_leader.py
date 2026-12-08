"""Duty watch: leader/standby leadership, heartbeat, watch loops, entry points.

The leader runs the hot loop (inbox first, one due task, background heartbeat
with liveness beacon and work marker); the standby observes the leader flag
without touching Telegram and promotes itself when the leader is gone. The
per-run mutable duty state (beacon id, watch end, work marker) is carried on
the explicit DutyState passed in from run_watch.
"""
import asyncio
import functools
import os
import re
import time
from datetime import timedelta

from . import duty_core
from . import duty_due as due
from . import duty_github as gh
from . import duty_inbox as inbox
from . import duty_liveness as lv
from .duty_core import (
    DutyState,
    duty_gap_info,
    due_max_tasks,
    format_gap_warning,
    leader_is_live,
    leader_should_yield,
    leader_watch_seconds,
    new_leader_doc,
    standby_should_promote,
    startup_should_yield,
    work_is_wedged,
    _utc_now,
    _utc_str,
)

LEADER_HEARTBEAT_SEC = 120   # период heartbeat + push state
SCHEDULE_REFRESH_SEC = 600   # период обновления SCHEDULE.txt из origin/main
STARTUP_BARRIER_SEC = 15     # пауза claim→connect: конкурентная заявка должна
                             # успеть отразиться во флаге до подключения Telegram.
                             # Два одновременных подключения с одной сессией
                             # сжигают ключ (Telegram: "used under two different
                             # IP addresses simultaneously"), платим один раз
                             # за старт/промоушен, не за итерацию.
TG_MAX_DEAD_STREAK = 5       # подряд итераций с мёртвым Telegram-соединением
                             # ('Cannot send requests while disconnected') —
                             # сдаём дежурство: reconnect каждую итерацию, на
                             # пределе — retiring, standby принимает (~1 мин).
                             # Иначе немая вахта: heartbeat/work едут по HTTP,
                             # standby считает лидера живым до 5.5ч (2026-10-14).
try:
    IDLE_LOG_EVERY = int((os.getenv('IDLE_LOG_EVERY', '') or '').strip() or 20)
except ValueError:
    IDLE_LOG_EVERY = 20        # прореживание пустых итераций лидера: заголовок
                               # «Итерация» + «Нет необработанных слотов» печатаем
                               # на 1-й пустой после работы и дальше каждую 20-ю
                               # подряд пустую (~10 мин при опросе 30с); занятые
                               # итерации (команды/слоты/ошибки) печатаем всегда
if IDLE_LOG_EVERY < 1:
    IDLE_LOG_EVERY = 1


async def _watch_cleanup(bot, state, path, use_handoff=False):
    """Единая финализация watch: pull-merge, курсор ключей, save, disconnect.

    pull-merge перед save обязателен при handoff: свежая ветка могла уйти
    вперёд (преемник уже пушил), запись обязана быть надмножеством — иначе
    финальный Persist затёр бы чужой прогресс stale-снапшотом. Перезагрузка
    идёт in-place (clear+update), чтобы живая ссылка mem['state'] не протухла.
    """
    if use_handoff:
        gh.pull_state_best_effort(path)
        try:
            fresh = duty_core.load_state(path)
            state.clear()
            state.update(fresh)
        except Exception as e:
            print(f"⚠️ Не удалось перечитать state: {e}")
    gh.store_key_cursor(bot, state)
    try:
        duty_core.save_state(path, state)
    except Exception as e:
        print(f"⚠️ Не удалось сохранить state: {e}")
    try:
        bot.PROGRESS_HOOK = None  # маркер прогресса: дежурство сдано
    except AttributeError:
        pass
    try:
        await bot.telegram_client.disconnect()
    except Exception as e:
        print(f"⚠️ Ошибка при disconnect: {e}")
    try:
        await bot.http_client.aclose()
    except Exception as e:
        print(f"⚠️ Ошибка при закрытии http_client: {e}")


async def _leader_startup(bot, args, state, path, me, poll, ds):
    """Заявить лидерство и подняться. Возвращает 'leader' | 'standby'.

    Claim неготовым → барьер → перечитать флаг: конкурент-новичок новее
    меня — ухожу в standby БЕЗ подключения (две одновременные сессии
    с одним ключом сжигают его на стороне Telegram). Победитель:
    connect → ready + pull предшественника + пауза → проверка: флаг уже
    у более нового (стартовали толпой) — disconnect и в standby, держать
    второе подключение до конца standby-вахты запрещено.
    Самодиагностика пропусков: чужой heartbeat читаем ДО claim'а (свой claim
    его перезапишет); если тишина дольше GAP_WARN_SEC — варнинг в General
    по факту восстановления (слать раньше некому).
    """
    prev_hb, prev_run = gh.prev_duty_heartbeat(me['run_id'])
    print(f"👑 Заявляю лидерство (run {me['run_id']})...")
    gh.leader_claim(me)
    await asyncio.sleep(STARTUP_BARRIER_SEC)
    remote, _ = gh.leader_read()
    if startup_should_yield(me, remote):
        print(f"👑 Конкурент {remote.get('run_id')} новее — ухожу в standby "
              f"без подключения Telegram.")
        return 'standby'
    try:
        await bot.telegram_client.start(phone=bot.PHONE)
    except Exception as e:
        print(f"❌ Не удалось подключиться к Telegram: {e}")
        if 'two different ip' in str(e).lower():
            print("   ⚠️ Telegram сжёг ключ сессии: она использовалась с двух "
                  "адресов одновременно. Проверьте второй потребитель "
                  "(VPS-бот рядом с Actions, ручной прогон во время дежурства, "
                  "два лидера), затем создайте новую сессию: "
                  "tools/gen_session.py → scripts/push_github_secrets.sh. "
                  "Старая строка больше не оживёт.")
        else:
            print("   Проверьте TELEGRAM_SESSION / TELEGRAM_API_ID / TELEGRAM_API_HASH.")
        return 'fail'
    me['ready'] = True
    me['heartbeat_utc'] = _utc_str(_utc_now())
    gh.leader_claim(me)
    gh.note_work_progress(ds)
    try:
        bot.PROGRESS_HOOK = functools.partial(gh.note_work_progress, ds)  # маркер между чанками
    except AttributeError:
        pass
    gh.pull_state_best_effort(path)
    try:
        fresh = duty_core.load_state(path)
        state.clear()
        state.update(fresh)
    except Exception as e:
        print(f"⚠️ Не удалось перечитать state: {e}")
    gh.restore_key_cursor(bot, state)
    due.refresh_runtime_files_best_effort(bot)
    print(f"👑 Дежурство заявлено, пауза {poll}с перед проверкой флага...")
    await asyncio.sleep(poll)
    remote, _ = gh.leader_read()
    if leader_should_yield(me, remote):
        print(f"👑 Пока я стартовал, флаг у {remote.get('run_id')} — "
              f"отключаю Telegram и ухожу в standby.")
        try:
            bot.PROGRESS_HOOK = None
        except AttributeError:
            pass
        try:
            await bot.telegram_client.disconnect()
        except Exception as e:
            print(f"⚠️ Ошибка при disconnect: {e}")
        return 'standby'
    gap_sec, warn = duty_gap_info(prev_hb)
    if gap_sec is not None:
        print(f"👑 Тишина дежурства перед заступлением: {gap_sec // 60} мин "
              f"(последний heartbeat {prev_hb} от {prev_run}).")
        if warn:
            await inbox._notify_inbox(
                bot, bot.RESULTS_DESTINATION, 1,
                format_gap_warning(gap_sec, prev_hb))
    await lv.liveness_ensure(bot, ds)  # маяк дежурства: подхват поиском или новый
    return 'leader'


async def _heartbeat_loop(me, path, ds, bot=None):
    """Фоновый heartbeat лидера каждые LEADER_HEARTBEAT_SEC (best-effort).

    Отдельной задачей — осознанно: итерация лидера с тяжёлым саммари длится
    дольше STALE_SEC, heartbeat по счётчику итераций протухал прямо посреди
    задачи и standby объявлял живого мёртвым (наблюдалось в проде 2026-10-04).
    Фоновая задача interleaves на await'ах (Telegram/Gemini HTTP) и бьёт
    ровно по времени. Останавливается отменой от вызывателя.
    Каждый LIVENESS_EVERY-й тик — правка маяка в General (сессия 20).
    Без main (тесты, сольный режим) — только heartbeat, без маяка.
    """
    tick = 0
    try:
        while True:
            await asyncio.sleep(LEADER_HEARTBEAT_SEC)
            me['heartbeat_utc'] = _utc_str(_utc_now())
            gh.leader_claim(me)
            gh.push_state_best_effort(path)
            gh.push_work_best_effort(ds, me['run_id'])  # маркер прогресса тем же ритмом
            if bot is not None:
                tick += 1
                if tick % lv.LIVENESS_EVERY == 0:
                    await lv.liveness_tick(bot, ds)
    except asyncio.CancelledError:
        pass


def _is_tg_disconnect_error(e):
    """Мёртвое Telegram-соединение: запросы бьют мимо ('Cannot send requests
    while disconnected' от Telethon). Чистая, тестируется."""
    if e is None:
        return False
    return 'while disconnected' in f"{type(e).__name__}: {e}".lower()


async def _tg_try_reconnect(bot):
    """Best-effort переподключение Telegram. True — соединение живо."""
    client = getattr(bot, 'telegram_client', None)
    if client is None:
        return False
    try:
        is_conn = getattr(client, 'is_connected', None)
        if callable(is_conn) and is_conn():
            return True
        conn = getattr(client, 'connect', None)
        if callable(conn):
            await conn()
        ok = is_conn() if callable(is_conn) else True
        print("✅ Telegram переподключён" if ok
              else "⚠️ Telegram reconnect: соединение всё ещё мёртво")
        return ok
    except Exception as e:
        print(f"⚠️ Telegram reconnect не удался: {e}")
        return False


async def _run_leader_loop(bot, args, state, path, me, poll, use_handoff, ds,
                         watch_remaining=None):
    """Дежурный цикл лидера: due + inbox до дедлайна. Возвращает exit-код.

    watch_remaining — остаток вотча при promotion (сессия 12); None — свежий
    лидер берёт полный args.watch_seconds.
    """
    failed_total = 0
    last_seen = None
    inbox_mem = inbox.new_inbox_mem()
    inbox_mem['state'] = state  # счётчик попыток живёт в state (переживает handoff)
    sched_every = max(1, SCHEDULE_REFRESH_SEC // poll)
    iteration = 0
    idle_streak = 0  # подряд пустых итераций (сброс при любой активности)
    dc_streak = 0  # подряд итераций с мёртвым Telegram (сторож немой вахты)
    hb_task = None
    # Догон «всё сразу» — только на входе в дежурство (свежий лидер), не при
    # промоушене из standby: у промоушена watch_remaining не None, и там уже
    # идёт обычная работа, а не ручной старт.
    drain_all = bool(getattr(args, 'drain_all', False)) and watch_remaining is None
    if use_handoff:
        hb_task = asyncio.create_task(_heartbeat_loop(me, path, ds, bot))
    try:
        deadline = time.monotonic() + leader_watch_seconds(watch_remaining,
                                                             args.watch_seconds)
        try:
            lv.liveness_set_next(ds, _utc_str(
                _utc_now() + timedelta(seconds=max(0.0, deadline - time.monotonic()))))
        except Exception as e:
            print(f"⚠️ Маяк: не удалось посчитать конец вахты: {e}")
        while True:
            iteration += 1
            # Прореживание пустого лога: заголовок печатаем на 1-й пустой
            # после работы и дальше каждую IDLE_LOG_EVERY-ю подряд пустую
            # (~10 мин при опросе 30с). Занятые итерации допечатываем после
            # (ниже): команда/слот/ошибка никогда не остаются без заголовка.
            show_idle = (idle_streak == 0 or
                         (idle_streak + 1) % IDLE_LOG_EVERY == 0)
            if show_idle:
                print(f"─── Итерация {iteration} ───")
            gh.note_work_progress(ds)  # маркер: цикл жив, даже если задач нет
            if use_handoff:
                remote, _ = gh.leader_read()
                if leader_should_yield(me, remote):
                    # Нормально такого нет (новички идут в standby), срабатывает
                    # как разруливатель сплит-брейна: старший молча выходит.
                    print(f"👑 Обнаружен более новый лидер {remote.get('run_id')} — выхожу.")
                    break
            # Страховочная сетка поверх обновления перед каждой командой:
            # тик общий для handoff и сольного режима, тихо без изменений.
            if iteration % sched_every == 0:
                due.refresh_runtime_files_best_effort(bot)
            # Inbox всегда первый: команды не ждут догона расписания.
            old_last_seen = last_seen
            completed_before = dict(state.get('completed') or {})
            inbox_failed = 0
            inbox_error = False
            try:
                last_seen, inbox_failed = await inbox.poll_inbox_once(bot, last_seen, inbox_mem)
                failed_total += inbox_failed
            except Exception as e:
                inbox_error = True
                print(f"⚠️ Ошибка опроса inbox (итерация {iteration}): {e}")
                if _is_tg_disconnect_error(e):
                    dc_streak += 1
                    await _tg_try_reconnect(bot)
                else:
                    dc_streak = 0
            else:
                dc_streak = 0
            if dc_streak >= TG_MAX_DEAD_STREAK:
                # Немая вахта: опрос мёртв, а heartbeat/work свежие (HTTP) —
                # standby не перехватит сам. Сдаёмся: преемник поднимется
                # со свежим соединением (~1 мин), due не жжёт провалы.
                me['retiring'] = True
                me['heartbeat_utc'] = _utc_str(_utc_now())
                if use_handoff:
                    gh.leader_claim(me)
                    gh.push_state_best_effort(path)
                print(f"👑 Telegram disconnected {dc_streak} итераций подряд — "
                      f"сдаю дежурство (reconnect не поднял соединение).")
                break
            due_failed = await due.run_due_once(bot, args, state, path,
                                              max_tasks=due_max_tasks(
                                                  iteration, drain_all),
                                              quiet_idle=not show_idle,
                                              hold_partial=True)
            failed_total += due_failed
            # Успех due из возврата не виден (0 и при простое, и при успехе),
            # поэтому смотрим на приросший completed; провал виден по счётчику.
            had_work = (
                inbox_error
                or (last_seen != old_last_seen)
                or (due_failed > 0)
                or (dict(state.get('completed') or {}) != completed_before)
            )
            # failed_total уже вобрал оба счётчика выше.
            if had_work:
                idle_streak = 0
                if not show_idle:
                    print(f"─── Итерация {iteration} ───")
            else:
                idle_streak += 1
            now = time.monotonic()
            if now >= deadline:
                if use_handoff:
                    # Мягкая передача: standby проснётся сразу, а не через stale.
                    me['retiring'] = True
                    me['heartbeat_utc'] = _utc_str(_utc_now())
                    gh.leader_claim(me)
                    gh.push_state_best_effort(path)
                    print("👑 Дедлайн — объявляю retiring, standby принимает дежурство.")
                break
            await asyncio.sleep(min(poll, deadline - now))
    finally:
        if hb_task is not None:
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
        await _watch_cleanup(bot, state, path, use_handoff)

    print(f"🏁 Watch завершён ({iteration} итераций, неуспехов: {failed_total}).")
    return 1 if failed_total else 0


async def _run_standby_loop(bot, args, state, path, me, poll, ds):
    """Лёгкий наблюдатель без Telegram: следит за флагом, принимает дежурство.

    Новый standby вытесняет старый по правилу «новее побеждает» (флаг один —
    толпа не копится). Promotion при пропавшем/протухшем (два подряд чтения)
    / retiring лидере; дальше — обычный подъём через _leader_startup.
    Возвращает exit-код (0 — спокойное дежурство/передача).
    """
    me['ready'] = True
    me['heartbeat_utc'] = _utc_str(_utc_now())
    gh.standby_claim(me)
    print(f"🛡️ Standby {me['run_id']}: слежу за лидером, Telegram не подключаю.")
    stale_reads = 0
    wedge_reads = 0
    sb_every = max(1, LEADER_HEARTBEAT_SEC // poll)
    iteration = 0
    try:
        deadline = time.monotonic() + args.watch_seconds
        while True:
            iteration += 1
            now = time.monotonic()
            if now >= deadline:
                print("🛡️ Standby: дедлайн — выхожу, лидер жив и без меня.")
                break
            await asyncio.sleep(min(poll, deadline - time.monotonic()))
            sremote, _ = gh.standby_read()
            if leader_should_yield(me, sremote):
                print(f"🛡️ Более новый standby {sremote.get('run_id')} — выхожу.")
                break
            remote, _ = gh.leader_read()
            takeover_why = None
            if isinstance(remote, dict) and not remote.get('retiring') and leader_is_live(remote):
                stale_reads = 0
                # Лидер дышит, но работа стоит? Маркер прогресса отличает залипшего
                # от занятого длинной задачей (честная работа дёргает маркер между
                # чанками). Нет маркера (старый код) — не свергаем по бездействию.
                try:
                    wdoc, _ = gh.work_read()
                except Exception:
                    wdoc = None
                if work_is_wedged(wdoc, remote):
                    wedge_reads += 1
                    if wedge_reads >= duty_core.PROMOTE_CONFIRM_READS:
                        takeover_why = (f"завис (heartbeat свеж, а прогресса нет "
                                        f"дольше {duty_core.WORK_STALE_SEC // 60} мин)")
                else:
                    wedge_reads = 0
            else:
                wedge_reads = 0
                if not isinstance(remote, dict) or remote.get('retiring'):
                    stale_reads = duty_core.PROMOTE_CONFIRM_READS  # пропал/уходит — сразу
                else:
                    stale_reads += 1
                if standby_should_promote(remote, stale_reads):
                    takeover_why = 'retiring' if isinstance(remote, dict) and remote.get('retiring') \
                        else ('пропал' if not isinstance(remote, dict) else 'мёртв')
            if takeover_why:
                    print(f"🛡️ Лидер {takeover_why} — принимаю дежурство.")
                    res = await _leader_startup(bot, args, state, path, me, poll, ds)
                    if res == 'leader':
                        # Наследуем остаток СОБСТВЕННОГО вотча, а не полный заново:
                        # свежий дедлайн пережил бы джоб → килл по таймауту.
                        remaining = max(0.0, deadline - time.monotonic())
                        return await _run_leader_loop(bot, args, state, path,
                                                      me, poll, True, ds, remaining)
                    if res == 'standby':
                        stale_reads = 0  # кто-то успел раньше — снова наблюдаем
                        wedge_reads = 0
                        continue
                    return 1  # 'fail' — Telegram не поднялся
            if iteration % sb_every == 0:
                me['heartbeat_utc'] = _utc_str(_utc_now())
                gh.standby_claim(me)
    finally:
        await _watch_cleanup(bot, state, path, True)

    return 0


async def run_watch(bot, args):
    """Дежурство watch: лидер работает, standby страхует, disconnect один раз.

    Без handoff (нет GITHUB_TOKEN) — сольный режим: сразу лидерский цикл.
    С handoff: при живом лидере новорождённый идёт в standby (Telegram не
    трогает); иначе — подъём лидером. Heartbeat + push state каждые
    LEADER_HEARTBEAT_SEC, refresh SCHEDULE.txt каждые SCHEDULE_REFRESH_SEC.
    """
    ds = DutyState()
    path = gh.state_path()
    state = duty_core.load_state(path)
    gh.restore_key_cursor(bot, state)

    use_handoff = gh.handoff_enabled()
    me = new_leader_doc(gh.my_run_id())
    poll = max(1, args.poll_interval)

    if not use_handoff:
        print("👑 Handoff выключен (нет GITHUB_TOKEN/GITHUB_REPOSITORY) — сольный режим.")
        try:
            await bot.telegram_client.start(phone=bot.PHONE)
        except Exception as e:
            print(f"❌ Не удалось подключиться к Telegram: {e}")
            print("   Проверьте TELEGRAM_SESSION / TELEGRAM_API_ID / TELEGRAM_API_HASH.")
            return 1
        me['ready'] = True
        return await _run_leader_loop(bot, args, state, path, me, poll, False, ds)

    remote, _ = gh.leader_read()
    if (isinstance(remote, dict) and remote.get('run_id') != me['run_id']
            and not remote.get('retiring') and leader_is_live(remote)):
        print(f"👑 Лидер {remote.get('run_id')} жив — становлюсь standby.")
        return await _run_standby_loop(bot, args, state, path, me, poll, ds)

    res = await _leader_startup(bot, args, state, path, me, poll, ds)
    if res == 'leader':
        return await _run_leader_loop(bot, args, state, path, me, poll, True, ds)
    if res == 'standby':
        return await _run_standby_loop(bot, args, state, path, me, poll, ds)
    # 'fail' — Telegram не поднялся; чистим клиентов и выходим с ошибкой.
    try:
        await bot.telegram_client.disconnect()
    except Exception:
        pass
    try:
        await bot.http_client.aclose()
    except Exception:
        pass
    return 1


async def run_manual(bot, args):
    clean, plus, minus = bot._parse_suffixes(args.period)
    post_to_source = args.post_source or plus
    post_as_telegram = args.post_tg or minus
    if not re.fullmatch(r'\d+[hd]', clean):
        print(f"❌ Некорректный период: {args.period!r}. Ожидалось, например, 1d или 12h.")
        return 2
    print(f"▶️  Ручной прогон: chat {args.chat_id}, период {clean}"
          + (" (+в исходный чат)" if post_to_source else "")
          + (" (как TG-сообщение)" if post_as_telegram else ""))
    path = gh.state_path()
    state = duty_core.load_state(path)
    gh.restore_key_cursor(bot, state)
    if gh.handoff_enabled():
        # Ручной прогон во время живой вахты — второе подключение с той же
        # сессией: Telegram сжигает ключ ("two different IP addresses").
        remote, _ = gh.leader_read()
        if (isinstance(remote, dict) and remote.get('run_id') != gh.my_run_id()
                and not remote.get('retiring') and leader_is_live(remote)):
            print(f"❌ Ручной прогон отклонён: дежурство держит живой лидер "
                  f"{remote.get('run_id')} — второе подключение с той же сессией "
                  f"сжигает ключ Telegram. Дождитесь конца вахты или остановите "
                  f"workflow.")
            return 1
    try:
        await bot.telegram_client.start(phone=bot.PHONE)
    except Exception as e:
        print(f"❌ Не удалось подключиться к Telegram: {e}")
        print("   Проверьте TELEGRAM_SESSION / TELEGRAM_API_ID / TELEGRAM_API_HASH.")
        return 1
    ok = False
    try:
        ok = await bot.scheduled_analysis_job(args.chat_id, clean, post_to_source, post_as_telegram)
    except Exception as e:
        print(f"❌ Исключение при выполнении: {e}")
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
    return 0 if ok is True else 1
