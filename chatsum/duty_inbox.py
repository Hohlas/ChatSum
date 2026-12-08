"""Inbox: forward/commands in the results channel + schedule edit commands.

Polls the results channel (all topics) for `sum`/`copy` commands and the
schedule/help commands, resolves their source chat and executes them through
the bot. Also provides the sched add/unsch flows (SCHEDULE.txt + git push).
"""
import re

from . import duty_core
from . import duty_due as due
from . import duty_github as gh
from .duty_core import _utc_now, _utc_str

INBOX_MAX_ATTEMPTS = 5       # попыток inbox-команды, дальше — удалить

INBOX_INITIAL_LIMIT = 100  # глубина первого опроса (покрывает межрановый зазор)
FIRST_SWEEP_MAX_PAGES = 10  # потолок глубокой пагинации первого прохода (10×100)

# Ссылка на чат в тексте команды: t.me/chatname | @chatname | t.me/c/ID[/msgid].
LINK_RE = re.compile(
    r'(?:https?://)?t\.me/(c/(\d+)(?:/\d+)?|[A-Za-z0-9_]{5,})', re.IGNORECASE)
AT_RE = re.compile(r'(?<![\w@/])@([A-Za-z0-9_]{5,})')
# Служебные t.me-пути — не чаты (joinchat требует вступления, такое не умеем).
LINK_RESERVED = frozenset({'joinchat', 'iv', 'share', 'socks', 'proxy', 'addstickers',
                           'addemoji', 'boost', 'setlanguage', 'c'})

# Команда расписания: [sch HH:MM] <команда|период>. Время обязательно.
#   22:33 sum1d t.me/Чат   22:33 sum20      /sch 09:00 1d      22:33 1d+
# sum/copy — c digit-guard как в parse_chat_command_args ('summary' не команда).
SCHED_RE = re.compile(
    r'^(?:/?sch\s+)?(\d{1,2}):(\d{2})\s+'
    r'(/?(?:sum|copy)(?=[\d+\-]|\s).*|\d+[hd][+-]*|\d+[+-]*)$', re.IGNORECASE)


def extract_chat_link(text):
    """Ссылка на чат из текста команды или None.

    Возвращает ('username', name) | ('internal', -100ID).
    Голые слова ссылками НЕ считаются (только t.me/… или @…), иначе опечатка
    будет вечно ретраиться как резолв.
    """
    m = LINK_RE.search(text or '')
    if m:
        if m.group(2) is not None:
            return ('internal', int(f"-100{m.group(2)}"))
        name = m.group(1)
        if name.lower() not in LINK_RESERVED:
            return ('username', name)
        return None
    m = AT_RE.search(text or '')
    if m:
        return ('username', m.group(1))
    return None


async def fetch_forum_topics(bot, dest):
    """{topic_id: title} канала результатов (кэш за ран берёт вызыватель)."""
    try:
        from telethon.tl.functions.channels import GetForumTopicsRequest
        result = await bot.telegram_client(GetForumTopicsRequest(
            channel=dest, offset_date=0, offset_id=0, offset_topic=0, limit=100))
        return {t.id: t.title for t in getattr(result, 'topics', [])
                if getattr(t, 'id', None) and getattr(t, 'title', None)}
    except Exception as e:
        print(f"⚠️ Inbox: не удалось получить список топиков: {e}")
        return {}


async def fetch_dialog_names(bot):
    """{точное название: chat_id} по всем диалогам + список дублей названий."""
    from telethon.utils import get_peer_id
    names = {}
    dups = set()
    try:
        async for d in bot.telegram_client.iter_dialogs():
            ent = getattr(d, 'entity', None)
            if ent is None:
                continue
            title = getattr(ent, 'title', None) or None
            if not title:
                first = getattr(ent, 'first_name', None)
                if first:
                    title = first + (f" {ent.last_name}" if getattr(ent, 'last_name', None) else "")
            if not title:
                continue
            try:
                cid = get_peer_id(ent)
            except Exception:
                continue
            if title in names and names[title] != cid:
                dups.add(title)
            else:
                names[title] = cid
    except Exception as e:
        print(f"⚠️ Inbox: не удалось получить диалоги: {e}")
    return names, dups


async def resolve_topic_source(bot, mem, dest, top_id):
    """Источник команды, написанной в топике: название топика = название чата.

    Возвращает chat_id или None. Кэширует топики и диалоги за ран в mem.
    Неопознанное логирует вызыватель (один раз за ран).
    """
    if dest == 'me':
        return None
    if mem.get('topics') is None:
        mem['topics'] = await fetch_forum_topics(bot, dest)
    title = mem['topics'].get(top_id)
    if not title:
        return None
    if mem.get('dialogs') is None:
        names, dups = await fetch_dialog_names(bot)
        mem['dialogs'] = names
        for dup in sorted(dups):
            print(f"⚠️ Inbox: название '{dup}' есть у нескольких чатов — беру первый")
    src = mem['dialogs'].get(title)
    return src


async def resolve_name_source(bot, mem, text, exclude):
    """Источник команды из General: чат, упомянутый названием в тексте команды.

    Нужно, т.к. в General нет заголовка топика, а распознать чат можно и без
    ссылки. Ищем название диалога (от длинных к коротким) как подстроку текста.
    exclude — id командного чата, чтобы '@username' не сматчился на себя.
    Возвращает chat_id или None. Кэш диалогов — в mem за ран.
    """
    if mem.get('dialogs') is None:
        names, dups = await fetch_dialog_names(bot)
        mem['dialogs'] = names
        for dup in sorted(dups):
            print(f"⚠️ Inbox: название '{dup}' есть у нескольких чатов — беру первый")
    low = (text or '').lower()
    for title, cid in sorted(mem['dialogs'].items(), key=lambda kv: -len(kv[0])):
        if cid == exclude:
            continue
        if len(title) >= 3 and title.lower() in low:
            return cid
    return None


def msg_topic_id(msg):
    """id топика из заголовка ответа Telethon или None (General/не топик).

    У Telethon.Message НЕТ атрибута reply_to_top_id — только заголовок
    reply_to: forum_topic + reply_to_msg_id (+ reply_to_top_id, если ответ
    не на корень). id корня топика совпадает с id топика, поэтому
    reply_to_msg_id — рабочая замена. Важно: опрос итерирует ВСЕ топики
    канала, General отдельно не выделяется — топик определяем только так.
    """
    r = getattr(msg, 'reply_to', None)
    if r is None or not getattr(r, 'forum_topic', False):
        return None
    return getattr(r, 'reply_to_top_id', None) or getattr(r, 'reply_to_msg_id', None)


def new_inbox_mem():
    """Память inbox внутри одного рана: кэши топиков/диалогов + антиспам лога.

    Вызыватель-лидер дополнительно кладёт mem['state'] = state (тот же dict):
    счётчик попыток команд переживает handoff через state.json. Без 'state'
    (юнит-тесты) — старое поведение: провал удаляет команду сразу.
    """
    return {'topics': None, 'dialogs': None, 'skip_logged': set()}


def _inbox_attempts(mem):
    """Словарь попыток из state (или None, если mem без state)."""
    st = (mem or {}).get('state')
    if not isinstance(st, dict):
        return None
    return st.setdefault('inbox_attempts', {})


def _inbox_state_save(mem):
    """Сохранить state после изменения счётчика (файл + API-push преемнику)."""
    st = (mem or {}).get('state')
    if not isinstance(st, dict):
        return
    try:
        duty_core.save_state(gh.state_path(), st)
    except Exception as e:
        print(f"⚠️ Не удалось сохранить state (попытки): {e}")
        return
    if gh.handoff_enabled():
        gh.push_state_best_effort(gh.state_path())


def _drop_resume_cache(bot, resume_key):
    """Убрать запись досчёта (терминальный исход: саммари сформировано).

    Best-effort через getattr: у тестовых фейков метода нет — молча мимо.
    """
    try:
        drop = getattr(bot, 'resume_cache_drop', None)
        if callable(drop):
            drop(resume_key)
    except Exception:
        pass


def _attempt_bump(mem, msg_id):
    """Зарегистрировать провал: возвращает (n, exhausted).

    Без state в mem — (1, True): старое поведение, финал сразу.
    Иначе n растёт до INBOX_MAX_ATTEMPTS, exhausted на пределе.
    """
    att = _inbox_attempts(mem)
    if att is None:
        return 1, True
    key = str(msg_id)
    rec = att.get(key)
    if not isinstance(rec, dict):
        rec = {}
    try:
        n = int(rec.get('n', 0)) + 1
    except (TypeError, ValueError):
        n = 1
    rec['n'] = n
    rec['ts'] = _utc_str(_utc_now())
    att[key] = rec
    return n, n >= INBOX_MAX_ATTEMPTS


def _attempt_clear(mem, msg_id):
    """Сбросить счётчик после успеха (команда выполнена и удаляется)."""
    att = _inbox_attempts(mem)
    if att is None:
        return
    att.pop(str(msg_id), None)


def _attempt_number(mem, msg_id):
    """Номер предстоящей попытки (для прогресс-сообщения)."""
    att = _inbox_attempts(mem)
    if att is None:
        return 1
    rec = att.get(str(msg_id))
    if not isinstance(rec, dict):
        return 1
    try:
        return int(rec.get('n', 0)) + 1
    except (TypeError, ValueError):
        return 1


def _log_once(mem, key, text):
    """Пропуск логируем один раз за ран (не засоряем лог каждые 20 сек)."""
    if key not in mem['skip_logged']:
        mem['skip_logged'].add(key)
        print(text)


async def _notify_inbox(bot, dest, topic_id, text):
    """Диагностика inbox: в топик (reply_to=top) или в General (без reply_to).

    Best-effort: неуспех отправки ран не роняет.
    """
    try:
        if topic_id and topic_id != 1:
            await bot.telegram_client.send_message(dest, text, reply_to=topic_id)
        else:
            await bot.telegram_client.send_message(dest, text)
    except Exception as e:
        print(f"⚠️ Inbox: не удалось отправить диагностику: {e}")


async def _drop_command(bot, dest, msg, why):
    """Удаление отработанной/проваленной команды. Best-effort, ран не роняет."""
    try:
        await bot.telegram_client.delete_messages(dest, [msg.id])
        print(f"🗑️ Inbox {msg.id}: команда удалена ({why})")
        return True
    except Exception as e:
        print(f"⚠️ Inbox {msg.id}: не удалось удалить команду ({why}): {e}")
        return False


INBOX_HELP_TEXT = """📖 Справка (дежурный режим)

Разбор чата — сообщением в канал (без слеша):
• `sum` — за последние 24 часа
• `sum 3h` / `sum 2d` — за период
• `sum 45` / `sum 100` — последние N сообщений
• `sum 600-800` — диапазон от конца
• `sum 2d-3d` — окно по времени
• `+` — ответ и в исходный чат (`sum 1d+`); `-` — ответ сообщением в канал вместо Telegraph (`sum 1d-`)
• `copy ...` — те же периоды, вывоз без AI (JSON + текст)

Где писать:
• прямо в топике чата: просто `sum 1d`
• в General: со ссылкой или названием — `sum 1d t.me/...` / `sum 1d Название чата`
• команда удаляется после выполнения; провал повторяется (до 5 попыток)

Расписание:
• `HH:MM sum1d [ссылка]` — добавить слот (в топике — без ссылки)
• `sch` или `sch_list` — показать расписание
• `unsch [ссылка]` — убрать чат из расписания

Своим сообщением со слешем (срабатывают, пока дежурный на связи):
• `/sum ...`, `/copy ...` — разбор прямо из исходного чата; шлите из него, а не из канала — иначе сработает дважды
• `/help`, `/sch_list` — полная справка и расписание
• `/config`, `/show_excluded`, `/show_priority`, `/show_prompt`, `/show_model` — текущие настройки

В дежурстве — не командами, только через git:
• `/sch`, `/unsch`, `/set_model`, `/set_provider`, `/add_*`, `/remove_*`, `/reload_config` — правки живут в файлах и пушатся коммитом; своими сообщениями в Actions они либо молча гаснут, либо слетят при смене дежурного

Эта справка: `help`
Команды в канал — без ведущего `/`: слеш зовёт чужих ботов."""

HELP_RE = re.compile(r'^/?help(@[\w_]+)?$', re.IGNORECASE)


async def _inbox_help(bot, mem, dest, msg):
    """'help' → публикация справки. Команда удаляется."""
    top_id = msg_topic_id(msg)
    home = top_id if top_id and top_id != 1 else None
    await _drop_command(bot, dest, msg, 'выполнено')
    await _notify_inbox(bot, dest, home, INBOX_HELP_TEXT)
    print(f"📖 Inbox {msg.id}: help — справка опубликована")
    return 'ok'


async def _sched_list(bot, mem, dest, msg):
    """'sch' → публикация полного расписания. Команда удаляется."""
    top_id = msg_topic_id(msg)
    home = top_id if top_id and top_id != 1 else None
    text = await bot.schedule_listing_text()
    await _drop_command(bot, dest, msg, 'выполнено')
    await _notify_inbox(bot, dest, home, text)
    print(f"📋 Inbox {msg.id}: sch — расписание опубликовано")
    return 'ok'


async def _sched_unsch(bot, mem, dest, msg, text):
    """'unsch [ссылка]' → убрать чат из расписания (источник: ссылка/топик)."""
    from telethon.utils import get_peer_id
    snippet = text if len(text) <= 60 else text[:57] + '...'
    top_id = msg_topic_id(msg)
    home = top_id if top_id and top_id != 1 else None

    async def fail(log_text, notice_text):
        print(f"{log_text} | {snippet!r}")
        if await _drop_command(bot, dest, msg, 'провал'):
            await _notify_inbox(bot, dest, home,
                                f"{notice_text}\nКоманда: {snippet!r}")
        return 'fail'

    source_id = None
    link = extract_chat_link(text)
    if link is not None:
        kind, value = link
        if kind == 'internal':
            source_id = value
        else:
            try:
                entity = await bot.telegram_client.get_entity(value)
                source_id = get_peer_id(entity)
            except Exception as e:
                return await fail(
                    f"❌ Inbox {msg.id}: unsch — не резолвится {value!r}: {e}",
                    f"❌ Inbox {msg.id}: не резолвится ссылка — команда удалена.")
    if source_id is None:
        if home and home != 1:
            source_id = await resolve_topic_source(bot, mem, dest, home)
        if source_id is None:
            return await fail(
                f"❌ Inbox {msg.id}: unsch без ссылки и вне топика",
                f"❌ Inbox {msg.id}: укажите чат — ссылку t.me/... или "
                f"напишите unsch в топике чата. Удалена, ничего не снято.")

    entries = bot.load_schedule(bot.SCHEDULE_FILE)
    remain = [e for e in entries if e['chat_id'] != source_id]
    if len(remain) == len(entries):
        await _drop_command(bot, dest, msg, 'выполнено')
        await _notify_inbox(bot, dest, home,
                            f"ℹ️ Чат {source_id} не найден в расписании.")
        return 'ok'
    if not bot.save_schedule(bot.SCHEDULE_FILE, remain):
        return await fail(f"❌ Inbox {msg.id}: ошибка записи SCHEDULE.txt",
                          f"❌ Inbox {msg.id}: ошибка записи расписания.")
    if not due.git_push_schedule(f"sched: unsch {source_id}"):
        bot.save_schedule(bot.SCHEDULE_FILE, entries)  # откат локально
        return await fail(f"❌ Inbox {msg.id}: git push не прошёл (unsch)",
                          f"❌ Inbox {msg.id}: не удалось запушить в GitHub — "
                          f"расписание не изменено.")
    await _drop_command(bot, dest, msg, 'выполнено')
    listing = await bot.schedule_listing_text()
    await _notify_inbox(bot, dest, home,
                        f"✅ Чат {source_id} убран из расписания.\n\n{listing}")
    print(f"🗑️ Inbox {msg.id}: unsch {source_id} — снято и запушено")
    return 'ok'


async def _sched_add(bot, mem, dest, msg, m):
    """'HH:MM sum1d [ссылка]' → запись в SCHEDULE.txt + git push.

    Период: из sum-команды (schedule_period_from_parsed) либо готовый
    ('1d', '20', '1d+'). Чат: ссылка → топик (название = чат).
    Занятый слот → сдвиг +5 мин. Успех → удаление + подтверждение + список.
    """
    from telethon.utils import get_peer_id
    hour, minute, cmd = int(m.group(1)), int(m.group(2)), m.group(3).strip()
    snippet = m.group(0) if len(m.group(0)) <= 60 else m.group(0)[:57] + '...'
    top_id = msg_topic_id(msg)
    home = top_id if top_id and top_id != 1 else None

    async def fail(log_text, notice_text):
        print(f"{log_text} | {snippet!r}")
        if await _drop_command(bot, dest, msg, 'провал'):
            await _notify_inbox(bot, dest, home,
                                f"{notice_text}\nКоманда: {snippet!r}")
        return 'fail'

    if hour > 23 or minute > 59:
        return await fail(f"❌ Inbox {msg.id}: неверное время {hour:02d}:{minute:02d}",
                          f"❌ Inbox {msg.id}: неверное время — нужно 00:00–23:59. "
                          f"Команда удалена.")

    # Период: sum/copy-команда → производный; иначе готовый '1d'/'20'/'1d+'
    if re.match(r'^/?(?:sum|copy)(?=[\d+\-]|\s)', cmd, re.IGNORECASE):
        try:
            parsed = bot.parse_chat_command_args(cmd)
        except Exception as e:
            return await fail(f"❌ Inbox {msg.id}: не распарсить {cmd!r}: {e}",
                              f"❌ Inbox {msg.id}: команда не распознана — удалена.")
        if parsed is None:
            return await fail(f"❌ Inbox {msg.id}: не команда {cmd!r}",
                              f"❌ Inbox {msg.id}: команда не распознана — удалена.")
        if not parsed.get('use_ai'):
            return await fail(f"❌ Inbox {msg.id}: в расписании только sum (copy)",
                              f"❌ Inbox {msg.id}: в расписании поддерживается "
                              f"только sum (не copy). Команда удалена.")
        period = bot.schedule_period_from_parsed(parsed)
        if period is None:
            return await fail(f"❌ Inbox {msg.id}: период не сводится к SCHEDULE",
                              f"❌ Inbox {msg.id}: в расписание ставятся только "
                              f"одиночные периоды (sum1d, sum12h, sum20) — "
                              f"диапазоны/time_range не поддерживаются. Удалена.")
    else:
        period = cmd.lower()  # готовый формат SCHEDULE ('1d', '20', '1d+')
        clean, _, _ = bot._parse_suffixes(period)
        if not re.fullmatch(r'\d+[hd]|\d+', clean):
            return await fail(f"❌ Inbox {msg.id}: битый период {cmd!r}",
                              f"❌ Inbox {msg.id}: период {cmd!r} не понятен "
                              f"(ожидалось 1d/12h/20). Команда удалена.")

    # Источник: ссылка → топик
    source_id = None
    link = extract_chat_link(cmd)
    if link is not None:
        kind, value = link
        if kind == 'internal':
            source_id = value
        else:
            try:
                entity = await bot.telegram_client.get_entity(value)
                source_id = get_peer_id(entity)
            except Exception as e:
                return await fail(
                    f"❌ Inbox {msg.id}: не резолвится ссылка {value!r}: {e}",
                    f"❌ Inbox {msg.id}: не резолвится ссылка {value!r} — "
                    f"команда удалена, повтора не будет.")
    if source_id is None:
        if home and home != 1:
            source_id = await resolve_topic_source(bot, mem, dest, home)
        if source_id is None:
            source_id = await resolve_name_source(bot, mem, cmd, exclude=dest)
        if source_id is None:
            return await fail(
                f"❌ Inbox {msg.id}: расписание без ссылки и вне топика",
                f"❌ Inbox {msg.id}: не нашёл чат — нужна ссылка t.me/.../@... "
                f"или точное название чата, либо команда в топике чата. "
                f"Удалена, ничего не добавлено.")

    # Дубль (точное совпадение чат+время+период) — не плодим
    clean, plus, minus = bot._parse_suffixes(period)
    entry_args = dict(chat_id=source_id, hour=hour, minute=minute, period=clean,
                      post_to_source=plus, post_as_telegram=minus)
    entries = bot.load_schedule(bot.SCHEDULE_FILE)
    for e in entries:
        if (e['chat_id'] == source_id and e['hour'] == hour
                and e['minute'] == minute and e['period'] == clean
                and bool(e.get('post_to_source')) == plus
                and bool(e.get('post_as_telegram')) == minus):
            await _drop_command(bot, dest, msg, 'выполнено')
            await _notify_inbox(bot, dest, home,
                                f"ℹ️ Такая запись уже есть: {source_id} "
                                f"{hour:02d}:{minute:02d}, {period}")
            return 'ok'

    slot = bot.schedule_free_slot(entries, hour, minute)
    if slot is None:
        return await fail(f"❌ Inbox {msg.id}: нет свободного слота за сутки",
                          f"❌ Inbox {msg.id}: все 5-мин слоты заняты — "
                          f"не добавлено. Команда удалена.")
    h, mi = slot
    entries.append(dict(entry_args, hour=h, minute=mi))
    if not bot.save_schedule(bot.SCHEDULE_FILE, entries):
        return await fail(f"❌ Inbox {msg.id}: ошибка записи SCHEDULE.txt",
                          f"❌ Inbox {msg.id}: ошибка записи расписания.")
    if not due.git_push_schedule(f"sched: {source_id} {h:02d}:{mi:02d} {period}"):
        bot.save_schedule(bot.SCHEDULE_FILE, entries[:-1])  # откат локально
        return await fail(f"❌ Inbox {msg.id}: git push не прошёл",
                          f"❌ Inbox {msg.id}: не удалось запушить в GitHub — "
                          f"расписание локально откатлено, повторите позже.")

    await _drop_command(bot, dest, msg, 'выполнено')
    shifted = (h, mi) != (hour, minute)
    time_note = f"{hour:02d}:{minute:02d}→{h:02d}:{mi:02d} (слот был занят)" \
        if shifted else f"{h:02d}:{mi:02d}"
    listing = await bot.schedule_listing_text()
    await _notify_inbox(
        bot, dest, home,
        f"✅ Расписание добавлено: {source_id}, {time_note}, {period}\n\n{listing}")
    print(f"📅 Inbox {msg.id}: sched +{source_id} {h:02d}:{mi:02d} {period} — запушено")
    return 'ok'


def _model_diag_label(bot):
    """Подпись 'модель effort' для стартовых TG-уведомлений.

    Чисто диагностика: хелпера нет или упал — '?' вместо падения команды.
    """
    fn = getattr(bot, 'model_display_label', None)
    if callable(fn):
        try:
            return fn()
        except Exception:
            pass
    return '?'


async def process_inbox_message(bot, mem, dest, msg):
    """Обработка одного inbox-сообщения. Возвращает 'ok' | 'fail' | 'skip' | 'retry'.

    Источник команды (строго по порядку): явная ссылка → топик (только если
    msg_topic_id указывает на известный топик канала результатов; заголовок
    есть у сообщений ВСЕХ топиков — опрос их не разделяет). Всё остальное —
    General: резолв по названию чата, иначе провал.
    Успех — удаление команды. Провал — счётчик попыток в state (до
    INBOX_MAX_ATTEMPTS команда НЕ удаляется и повторяется; смерть процесса
    посреди анализа — тоже повтор, сообщение переживает смерть). Исчерпание —
    удаление + диагностика. Без mem['state'] (тесты) — старое поведение:
    провал удаляет сразу. 'retry' в счёт failed_total не входит.
    Не-команды не трогаем никогда.
    """
    from telethon.utils import get_peer_id

    text = (getattr(msg, 'text', None) or '').strip()
    if not text:
        return 'skip'

    # Справка: 'help' | '/help' (точное совпадение; '@bot' Telegram
    # дописывает сам в группах с несколькими ботами — тоже принимаем).
    if HELP_RE.match(text):
        return await _inbox_help(bot, mem, dest, msg)
    # Команды расписания: 'sch' | 'unsch [link]' | 'HH:MM sum1d [link]' | '/sch HH:MM 1d'
    # 'sch_list' — та же выдача расписания словами VPS-справки (исходящий
    # /sch_list тоже живёт, пока лидер на связи; inbox — страховка для дыр).
    if text.lower() in ('sch', '/sch', 'sch_list', '/sch_list'):
        return await _sched_list(bot, mem, dest, msg)
    if re.match(r'^/?unsch(\s|$)', text, re.IGNORECASE):
        return await _sched_unsch(bot, mem, dest, msg, text)
    m_sc = SCHED_RE.match(text)
    if m_sc:
        return await _sched_add(bot, mem, dest, msg, m_sc)

    try:
        parsed = bot.parse_chat_command_args(text)
    except Exception as e:
        # Битый параметр ('sum abh'): не команда и не провал анализа —
        # пропускаем, не удаляем, опрос не отравляем.
        print(f"⚠️  Inbox {msg.id}: не удалось распарсить {text!r}: {e} — пропускаю")
        return 'skip'
    if parsed is None:
        return 'skip'  # не команда — не трогаем

    # Топик-команда: заголовок reply_to → id топика → он должен быть в
    # списке топиков канала (иначе это ответ ВНУТРИ General на конкретное
    # сообщение — трактуем как General, т.е. нужна ссылка).
    top_id = msg_topic_id(msg)
    is_topic = False
    if top_id and top_id != 1 and dest != 'me':
        if mem.get('topics') is None:
            mem['topics'] = await fetch_forum_topics(bot, dest)
        is_topic = top_id in mem['topics']
    home = top_id if is_topic else None  # куда слать диагностику при неудаче

    snippet = text if len(text) <= 60 else text[:57] + '…'

    async def fail(notice_topic, log_text, notice_text):
        n, exhausted = _attempt_bump(mem, msg.id)
        _inbox_state_save(mem)
        if not exhausted:
            print(f"{log_text} | {snippet!r} "
                  f"(попытка {n}/{INBOX_MAX_ATTEMPTS} — команда оставлена для повтора)")
            return 'retry'
        print(f"{log_text} | {snippet!r} (попытки исчерпаны: {n})")
        if await _drop_command(bot, dest, msg, 'провал'):
            await _notify_inbox(bot, dest, notice_topic,
                                f"{notice_text}\nКоманда: {snippet!r}")
        else:
            _log_once(mem, f"dropfail:{msg.id}",
                      f"⚠️ Inbox {msg.id}: команда не удалена — повторится следующим опросом")
        return 'fail'

    source_id = None
    via = ""
    link = extract_chat_link(text)
    if link is not None:
        kind, value = link
        if kind == 'internal':
            source_id = value
            via = " (ссылка)"
        else:
            try:
                entity = await bot.telegram_client.get_entity(value)
                source_id = get_peer_id(entity)
                via = " (ссылка)"
            except Exception as e:
                return await fail(
                    home,
                    f"❌ Inbox {msg.id}: не резолвится ссылка {value!r}: {e}",
                    f"❌ Inbox {msg.id}: не резолвится ссылка {value!r} — "
                    f"команда удалена, повтора не будет.")
    if source_id is None:
        if is_topic:
            source_id = await resolve_topic_source(bot, mem, dest, top_id)
            if source_id is None:
                return await fail(
                    home,
                    f"❌ Inbox {msg.id}: топик {top_id} не сопоставлен ни с одним чатом",
                    f"❌ Inbox {msg.id}: топик не сопоставлен ни с одним чатом — "
                    f"команда удалена, повтора не будет.")
            via = " (топик)"
        else:
            source_id = await resolve_name_source(bot, mem, text, exclude=dest)
            if source_id is None:
                return await fail(
                    None,
                    f"❌ Inbox {msg.id}: команда без ссылки и вне топика — не выполнена",
                    f"❌ Inbox {msg.id}: не нашёл чат — укажите ссылку t.me/... "
                    f"или @username, либо точное название чата, либо напишите "
                    f"sum прямо в топике чата. Удалена, ничего не выполнено.")
            via = " (название)"

    try:
        chat_entity = await bot.telegram_client.get_entity(source_id)
        if getattr(chat_entity, 'title', None):
            chat_name = chat_entity.title
        elif getattr(chat_entity, 'first_name', None):
            chat_name = chat_entity.first_name
            if getattr(chat_entity, 'last_name', None):
                chat_name += f" {chat_entity.last_name}"
        else:
            chat_name = f"чат {source_id}"
    except Exception as e:
        return await fail(
            home,
            f"❌ Inbox {msg.id}: нет доступа к чату {source_id}: {e}",
            f"❌ Inbox {msg.id}: нет доступа к чату-источнику — "
            f"команда удалена, повтора не будет.")

    use_ai = parsed['use_ai']
    print(f"▶️  Inbox {msg.id}: {'sum' if use_ai else 'copy'} из '{chat_name}' ({source_id}){via}")

    # Handoff-гонка: пир мог взять ту же команду секундами раньше (оба рана
    # видят её до удаления). Перечитываем: сообщения уже нет — значит, взято
    # пиром, пропускаем без повтора. Ошибка проверки — продолжаем (fail-open).
    try:
        still = await bot.telegram_client.get_messages(dest, ids=msg.id)
        if not still:
            print(f"⏭️ Inbox {msg.id}: команда уже взята другим раном — пропускаю")
            return 'skip'
    except Exception as e:
        print(f"⚠️ Inbox {msg.id}: не удалось перепроверить команду ({e}) — продолжаю")

    # Свежий конфиг к моменту исполнения (MODEL_CONFIG/SCHEDULE из origin/main):
    # коммит владельца применяется без перезапуска дежурства; дальше конфиг
    # заморожен на время задачи. Не сработало — едем на текущем, тихо.
    due.refresh_before_command(bot, f"Inbox {msg.id}")

    notify_topic = home
    attempt_no = _attempt_number(mem, msg.id)
    retry_note = f" 🔁 Попытка {attempt_no}/{INBOX_MAX_ATTEMPTS}." if attempt_no > 1 else ""
    # Досчёт частичных сводок: повтор той же команды берёт готовые чанки из
    # кэша (main.py), в API ходят только битые. Ритм повторов прежний (~30с).
    resume_key = f"inbox:{msg.id}"
    inbox_kwargs = dict(
        chat_id=source_id,
        chat_name=chat_name,
        hours=parsed['hours'],
        days=parsed['days'],
        limit=parsed['limit'],
        range_start=parsed['range_start'],
        range_end=parsed['range_end'],
        time_range_start=parsed['time_range_start'],
        time_range_end=parsed['time_range_end'],
        use_ai=use_ai,
        post_to_source=parsed['post_to_source'],
        post_as_telegram=parsed['post_as_telegram'],
        scheduled=False,
    )
    try:
        topic_out = await bot.get_or_create_topic(chat_name)
        notify_topic = topic_out
        action = "анализ" if use_ai else "экспорт"
        await bot.telegram_client.send_message(
            dest, f"🔄 Начинаю {action} по команде из inbox, чат '{chat_name}'...{retry_note}"
                  f"\nМодель {_model_diag_label(bot)}",
            reply_to=topic_out)
        ok = await bot.run_analysis(
            **inbox_kwargs,
            resume_key=resume_key,
            hold_partial=True,
            topic_id=topic_out,
        )
    except Exception as e:
        ok = False
        print(f"❌ Inbox {msg.id}: исключение при выполнении: {e}")

    if ok is True:
        _attempt_clear(mem, msg.id)
        _inbox_state_save(mem)
        _drop_resume_cache(bot, resume_key)  # саммари готово — кэш больше не нужен
        await _drop_command(bot, dest, msg, 'выполнено')
        print(f"✅ Inbox {msg.id}: выполнено")
        return 'ok'
    held = isinstance(ok, dict) and ok.get('held_partial')
    if held:
        # Частичное: опубликовано ничего, готовые чанки в кэше — следующий
        # повтор досчитает только битые.
        print(f"⏳ Inbox {msg.id}: частично ({ok.get('errors', '?')} ч. с ошибками) — "
              f"досчёт следующим повтором")
    else:
        print(f"❌ Inbox {msg.id}: НЕ выполнено")
    n, exhausted = _attempt_bump(mem, msg.id)
    _inbox_state_save(mem)
    if not exhausted:
        print(f"⏳ Inbox {msg.id}: попытка {n}/{INBOX_MAX_ATTEMPTS} — команда оставлена для повтора")
        return 'retry'
    if held:
        # Попытки кончились: финальная сборка из кэша (целый кэш — без новых
        # запросов к API) и публикация честно помеченного частичного.
        try:
            await bot.run_analysis(
                **inbox_kwargs,
                resume_key=resume_key,
                hold_partial=False,
                extra_stats_line=(f"⛔ Попытки исчерпаны ({n}/{INBOX_MAX_ATTEMPTS}) — "
                                  f"результат частичный"),
                topic_id=topic_out,
            )
        except Exception as e:
            print(f"⚠️ Inbox {msg.id}: финальная публикация частичного не удалась: {e}")
            await _notify_inbox(bot, dest, notify_topic,
                                f"⛔ Inbox {msg.id}: не выполнено после {n} попыток — "
                                f"команда удалена.\nКоманда: {snippet!r}")
        if not await _drop_command(bot, dest, msg, 'провал'):
            _log_once(mem, f"dropfail:{msg.id}",
                      f"⚠️ Inbox {msg.id}: команда не удалена — повторится следующим опросом")
        _drop_resume_cache(bot, resume_key)  # финал опубликован — кэш больше не нужен
        return 'fail'
    if await _drop_command(bot, dest, msg, 'провал'):
        # Детали провала анализа уже в топике (error-path run_analysis) —
        # здесь однострочник, чтобы не ждали впустую.
        await _notify_inbox(bot, dest, notify_topic,
                            f"⛔ Inbox {msg.id}: не выполнено после {n} попыток — "
                            f"команда удалена.\nКоманда: {snippet!r}")
    else:
        _log_once(mem, f"dropfail:{msg.id}",
                  f"⚠️ Inbox {msg.id}: команда не удалена — повторится следующим опросом")
    return 'fail'


async def _process_batch(bot, mem, dest, batch):
    """Прогнать батч по process_inbox_message.

    Возвращает (failed, new_last_seen). 'retry' (попытка записана, команда
    оставлена) провалом не считается — ран остаётся зелёным, пока идёт
    борьба. new_last_seen откатывается к (старейший retry − 1), чтобы
    оставленные команды перечитались уже следующим опросом (через ~30 сек),
    а не только после рестарта рана. Повторно подхваченные поглощённые
    сообщения безопасны: команды-однодневки уже удалены, не-команды — skip.
    """
    failed = 0
    top = None
    retry_ids = []
    for msg in batch:
        status = await process_inbox_message(bot, mem, dest, msg)
        mid = getattr(msg, 'id', 0) or 0
        if top is None or mid > top:
            top = mid
        if status == 'fail':
            failed += 1
        elif status == 'retry':
            retry_ids.append(mid)
    if retry_ids:
        return failed, min(retry_ids) - 1
    return failed, top


async def poll_inbox_first(bot, mem):
    """Глубокий первый проход: листаем назад, пока страница полная.

    Штатный первый опрос берёт только свежие INBOX_INITIAL_LIMIT сообщений:
    при 5-часовом зазоре, забитом собственными саммари бота, команда старше
    окна вывалилась бы за границу и была бы пропущена навсегда (last_seen
    встал бы на свежий максимум). Пагинация по offset_id закрывает это.
    Потолок FIRST_SWEEP_MAX_PAGES страниц — от перебора всего канала.
    Возвращает (new_last_seen, failed_count).
    """
    dest = bot.RESULTS_DESTINATION
    collected = []
    offset_id = 0
    for _ in range(FIRST_SWEEP_MAX_PAGES):
        page = [m async for m in bot.telegram_client.iter_messages(
            dest, limit=INBOX_INITIAL_LIMIT, offset_id=offset_id)]
        page = [m for m in page if getattr(m, 'id', 0)]
        if not page:
            break
        collected.extend(page)
        offset_id = min(m.id for m in page)
        if len(page) < INBOX_INITIAL_LIMIT:
            break
    collected.sort(key=lambda m: m.id)
    if not collected:
        return None, 0
    if len(collected) > INBOX_INITIAL_LIMIT:
        print(f"📥 Inbox: глубокий проход — {len(collected)} сообщений "
              f"(зазор был больше {INBOX_INITIAL_LIMIT})")
    failed, new_last_seen = await _process_batch(bot, mem, dest, collected)
    return new_last_seen, failed


async def poll_inbox_once(bot, last_seen, mem):
    """Один опрос inbox-канала. Возвращает (new_last_seen, failed_count).

    Итерация отдаёт сообщения ВСЕХ топиков канала (не только General) —
    топик каждой команды определяет process_inbox_message по reply_to.
    last_seen=None → глубокий первый проход poll_inbox_first (см.).
    Дальше — только id > last_seen. last_seen растёт всегда (in-memory).
    """
    dest = bot.RESULTS_DESTINATION
    if last_seen is None:
        return await poll_inbox_first(bot, mem)
    batch = [m async for m in bot.telegram_client.iter_messages(dest, min_id=last_seen)]
    batch.sort(key=lambda m: m.id)

    if not batch:
        return last_seen, 0
    failed, new_last_seen = await _process_batch(bot, mem, dest, batch)
    return new_last_seen, failed
