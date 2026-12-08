"""Liveness beacon in General: find/pick up/edit/post one duty message.

The beacon ("heartbeat DD.MM HH:MM" + "next leader: ...") lives as one
message in the results channel. Its id and the expected watch end were
module globals in run_once; they now live on the passed-in DutyState, so no
module-level mutable state exists. Pure formatting comes from duty_core.
"""
from .duty_core import format_liveness_text, is_liveness_text

LIVENESS_EVERY = 5              # каждый 5-й тик heartbeat (120с × 5 = 10 мин)
LIVENESS_SCAN_LIMIT = 50        # глубина поиска маяка при заступлении


def liveness_set_next(ds, end_utc_iso):
    """Запомнить ожидаемый конец вахты (in-memory, для строки next leader)."""
    ds.liveness_next_utc = end_utc_iso


async def liveness_find(bot, dest=None):
    """Найти id последнего маяка в General (подхват при смене дежурного).

    Возвращает max id среди своих сообщений с префиксом, иначе None.
    Best-effort: неуспех — None, вызыватель запостит новый.
    """
    try:
        dest = dest or bot.RESULTS_DESTINATION
        best = None
        async for m in bot.telegram_client.iter_messages(dest, limit=LIVENESS_SCAN_LIMIT):
            if is_liveness_text(getattr(m, 'text', None)) and getattr(m, 'id', 0):
                if best is None or m.id > best:
                    best = m.id
        return best
    except Exception as e:
        print(f"⚠️ Маяк: не удалось найти прошлое сообщение: {e}")
        return None


async def liveness_post(bot, ds, dest=None):
    """Опубликовать новый маяк. Возвращает msg_id|None. Best-effort."""
    try:
        dest = dest or bot.RESULTS_DESTINATION
        msg = await bot.telegram_client.send_message(
            dest, format_liveness_text(next_utc=ds.liveness_next_utc))
        mid = getattr(msg, 'id', None)
        print(f"💓 Маяк: опубликован ({mid})")
        return mid
    except Exception as e:
        print(f"⚠️ Маяк: не удалось опубликовать: {e}")
        return None


async def liveness_ensure(bot, ds, dest=None):
    """Подхват поиском или пост нового при заступлении. Возвращает msg_id|None.

    Новое сообщение — только если старого нет (первый запуск, удалено
    вручную): обычный handoff подхватывает чужой маяк и правит его.
    """
    try:
        found = await liveness_find(bot, dest)
        if found:
            print(f"💓 Маяк: подхватил {found}")
            ds.liveness_msg_id = found
            return found
        ds.liveness_msg_id = await liveness_post(bot, ds, dest)
        return ds.liveness_msg_id
    except Exception as e:
        print(f"⚠️ Маяк: не удалось подняться: {e}")
        return None


async def liveness_tick(bot, ds, dest=None):
    """Одна плановая правка маяка (каждый N-й тик heartbeat).

    Возвращает актуальный msg_id. Правка упала (сообщение удалили) —
    один перепост вместо правки. Ран не роняем никогда.
    """
    try:
        dest = dest or bot.RESULTS_DESTINATION
        if ds.liveness_msg_id:
            try:
                await bot.telegram_client.edit_message(
                    dest, ds.liveness_msg_id,
                    format_liveness_text(next_utc=ds.liveness_next_utc))
                return ds.liveness_msg_id
            except Exception as e:
                print(f"⚠️ Маяк {ds.liveness_msg_id}: не удалось править "
                      f"({e}) — перепощу")
        ds.liveness_msg_id = await liveness_post(bot, ds, dest)
        return ds.liveness_msg_id
    except Exception as e:
        print(f"⚠️ Маяк: тик не удался: {e}")
        return ds.liveness_msg_id
