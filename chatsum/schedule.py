"""SCHEDULE.txt parsing/editing and APScheduler reload (step 4d).

Pure parsers (`load_schedule`, `save_schedule`, `schedule_period_from_parsed`,
`schedule_free_slot`, `_period_text`) are stateless; the runtime helpers take
the application object (`self`, a ChatSumBot) first and app.py binds them onto
ChatSumBot. Nothing here imports main.py.
"""
import os
import re

from apscheduler.triggers.cron import CronTrigger

from chatsum.constants import MSK
from chatsum.textutil import _parse_suffixes, parse_chat_command_args


def load_schedule(filename):
    """Загружает расписание из файла. Формат: chat_id|HH:MM|период[+][-]"""
    if not os.path.exists(filename):
        return []
    entries = []
    try:
        with open(filename, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = line.split('|')
                if len(parts) < 3:
                    continue
                chat_id_str, time_str, period_str = [p.strip() for p in parts[:3]]
                try:
                    chat_id = int(chat_id_str)
                except ValueError:
                    continue
                time_match = re.fullmatch(r'(\d{1,2}):(\d{2})', time_str)
                if not time_match:
                    continue
                hour = int(time_match.group(1))
                minute = int(time_match.group(2))
                if hour < 0 or hour > 23 or minute < 0 or minute > 59:
                    continue
                clean_period, post_to_source, post_as_telegram = _parse_suffixes(period_str)
                # Период: Nd / Nh / голый лимит сообщений (например 20 = sum20)
                if not re.fullmatch(r'\d+[hd]|\d+', clean_period):
                    continue
                entries.append({
                    'chat_id': chat_id, 'hour': hour, 'minute': minute,
                    'period': clean_period, 'post_to_source': post_to_source,
                    'post_as_telegram': post_as_telegram
                })
    except Exception as e:
        print(f"⚠️ Ошибка при чтении {filename}: {e}")
    return entries


def save_schedule(filename, entries):
    """Сохраняет расписание в файл."""
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            f.write("# Расписание ежедневных саммари\n")
            f.write("# Формат: chat_id|HH:MM|период\n")
            f.write("# + после периода = публикация в исходном чате\n")
            f.write("# - после периода = вместо Telegraph — сообщение в канал\n\n")
            for entry in entries:
                period = entry['period']
                if entry['post_to_source']:
                    period += '+'
                if entry.get('post_as_telegram'):
                    period += '-'
                f.write(f"{entry['chat_id']}|{entry['hour']:02d}:{entry['minute']:02d}|{period}\n")
        return True
    except Exception as e:
        print(f"❌ Ошибка при сохранении {filename}: {e}")
        return False


def schedule_period_from_parsed(parsed):
    """Период для SCHEDULE.txt из parse_chat_command_args → '1d'/'12h'/'20'.

    Суффиксы +/- переносятся. None — если команда не сводится к одному
    периоду (диапазоны, time_range, mix дней+часов, copy — в расписании
    только sum, scheduled_analysis_job всегда use_ai).
    """
    if not parsed or not parsed.get('use_ai'):
        return None
    if (parsed.get('range_start') is not None or parsed.get('range_end') is not None
            or parsed.get('time_range_start') is not None
            or parsed.get('time_range_end') is not None):
        return None
    if parsed.get('days') and parsed.get('hours'):
        return None  # 'sum1d 6h' в расписание не переносится
    if parsed.get('days'):
        period = f"{int(parsed['days'])}d"
    elif parsed.get('hours'):
        period = f"{int(parsed['hours'])}h"
    elif parsed.get('limit'):
        period = str(int(parsed['limit']))
    else:
        period = '24h'  # голая 'sum'
    if parsed.get('post_to_source'):
        period += '+'
    if parsed.get('post_as_telegram'):
        period += '-'
    return period


def schedule_free_slot(entries, hour, minute, step=5, max_slots=None):
    """Ближайший свободный HH:MM, шаг step минут, переход через полночь.

    Занятым считается слот ЛЮБОГО чата. None — если за max_slots
    (по умолч. сутки/step) свободного не нашлось.
    """
    taken = {(e['hour'], e['minute']) for e in entries}
    if max_slots is None:
        max_slots = (24 * 60) // step
    h, m = hour, minute
    for _ in range(max_slots):
        if (h, m) not in taken:
            return h, m
        m += step
        if m >= 60:
            h = (h + m // 60) % 24
            m %= 60
    return None


async def schedule_listing_text(self):
    """Полное расписание одной строкой-сообщением (SCHEDULE.txt, имена чатов)."""
    entries = load_schedule(self.SCHEDULE_FILE)
    if not entries:
        return "📅 Расписание пусто."
    lines = ["📅 Расписание:"]
    for i, entry in enumerate(entries, 1):
        try:
            chat_entity = await self.telegram_client.get_entity(entry['chat_id'])
            name = getattr(chat_entity, 'title', None) \
                or f"чат {entry['chat_id']}"
        except Exception:
            name = f"чат {entry['chat_id']}"
        period = entry['period']
        if entry['post_to_source']:
            period += '+'
        if entry.get('post_as_telegram'):
            period += '-'
        lines.append(f"{i}. {name} — {entry['hour']:02d}:{entry['minute']:02d}, {period}")
    return "\n".join(lines)


def _period_text(period):
    """'1d' → '1 день', '12h' → '12 часов', '20' → 'последние 20'."""
    if period.endswith('d'):
        days, hours = int(period[:-1]), 0
    elif period.endswith('h'):
        days, hours = 0, int(period[:-1])
    else:
        return f"последние {period} сообщений"
    if days == 1:
        return "1 день"
    if days in (2, 3, 4):
        return f"{days} дня"
    if days > 0:
        return f"{days} дней"
    if hours == 1:
        return "1 час"
    return f"{hours} часов"


async def _schedule_list_text(self):
    """Текст расписания для /sch_list и команды 'sch' из темы."""
    entries = load_schedule(self.SCHEDULE_FILE)
    if not entries:
        return ("📅 **Расписание пусто**\n\n"
                "Используйте `/sch 09:00 1d` в нужном чате, чтобы добавить.")
    lines = ["📅 **Текущее расписание:**\n"]
    for i, entry in enumerate(entries, 1):
        try:
            chat_entity = await self.telegram_client.get_entity(entry['chat_id'])
            display_name = chat_entity.title if hasattr(chat_entity, 'title') else f"чат {entry['chat_id']}"
        except:
            display_name = f"чат {entry['chat_id']}"
        post_suffix = " (в чат)" if entry['post_to_source'] else ""
        tg_suffix = " (TG-сообщение)" if entry.get('post_as_telegram') else ""
        lines.append(f"{i}. **{display_name}**: {entry['hour']:02d}:{entry['minute']:02d}, {entry['period']}{post_suffix}{tg_suffix}")
    return "\n".join(lines)


async def _schedule_add_slot(self, chat_id, chat_display, hour, minute, period_raw):
    """Записать слот чата в SCHEDULE.txt (прежний слот этого чата заменяется).

        period_raw: готовый период ('1d', '12h', '20', '1d+') или sum-команда
        ('sum1d', 'sum 12h-') — как в теме группы результатов.
        Возвращает (ok, text): text — готовое сообщение в канал (успех или причина).
        """
    token = (period_raw or '').strip()
    if re.match(r'^/?(?:sum|copy)(?=[\d+\-]|\s|$)', token, re.IGNORECASE):
        parsed = parse_chat_command_args(token)
        normalized = schedule_period_from_parsed(parsed) if parsed else None
        if normalized is None:
            return False, (
                "⚠️ В расписание ставится только sum с одиночным периодом "
                "(sum1d, sum12h, sum20) — диапазоны и copy не поддерживаются.")
        period, post_to_source, post_as_telegram = _parse_suffixes(normalized)
    else:
        period, post_to_source, post_as_telegram = _parse_suffixes(token)
    if not re.fullmatch(r'\d+[hd]|\d+', period):
        return False, (
            f"⚠️ Неверный формат периода: `{token}`. Используйте `1d`, `12h`, `2d` или лимит `20`.\n"
            f"`+` после периода — публикация в исходном чате.\n"
            f"`-` после периода — вместо Telegraph — сообщение в канал.")
    entries = [e for e in load_schedule(self.SCHEDULE_FILE) if e['chat_id'] != chat_id]
    entries.append({
        'chat_id': chat_id,
        'hour': hour,
        'minute': minute,
        'period': period,
        'post_to_source': post_to_source,
        'post_as_telegram': post_as_telegram
    })
    if not save_schedule(self.SCHEDULE_FILE, entries):
        return False, "❌ Ошибка при сохранении расписания."
    self.reload_schedule()
    post_text = "да ✅" if post_to_source else "нет"
    tg_text = "да ✅" if post_as_telegram else "нет"
    return True, (
        f"✅ **Расписание добавлено**\n\n"
        f"Чат: **{chat_display}**\n"
        f"Время: `{hour:02d}:{minute:02d}`\n"
        f"Период: {_period_text(period)}\n"
        f"Публикация в чате: {post_text}\n"
        f"Вместо Telegraph (TG-сообщение): {tg_text}"
    )


async def _schedule_remove_chat(self, chat_id, chat_display):
    """Убрать чат из SCHEDULE.txt. Возвращает (ok, text) — сообщение в канал."""
    entries = load_schedule(self.SCHEDULE_FILE)
    remain = [e for e in entries if e['chat_id'] != chat_id]
    if len(remain) == len(entries):
        return False, f"❌ Чат **{chat_display}** не найден в расписании."
    if not save_schedule(self.SCHEDULE_FILE, remain):
        return False, "❌ Ошибка при сохранении расписания."
    self.reload_schedule()
    return True, f"✅ **Чат {chat_display} удален из расписания**"


def reload_schedule(self):
    """Перезагружает расписание из SCHEDULE.txt в планировщик."""
    self.scheduler.remove_all_jobs()
    entries = load_schedule(self.SCHEDULE_FILE)
    for entry in entries:
        self.scheduler.add_job(
            self.scheduled_analysis_job,
            trigger=CronTrigger(hour=entry['hour'], minute=entry['minute'], timezone=MSK),
            args=[entry['chat_id'], entry['period'], entry['post_to_source'], entry.get('post_as_telegram', False)],
            id=str(entry['chat_id']),
            replace_existing=True
        )
        print(f"   📅 Запланирован анализ чата {entry['chat_id']} на {entry['hour']:02d}:{entry['minute']:02d}, период {entry['period']}" + (" (в чат)" if entry['post_to_source'] else "") + (" (TG-сообщение)" if entry.get('post_as_telegram') else ""))

