"""Analysis cluster: the chat command handler and the analysis core
(step 4d-4).

`process_chat_command`, `run_analysis`, `run_analysis_retried` and
`scheduled_analysis_job` take the application object (`self`, a ChatSumBot) as
their first argument; main.py imports them and binds each onto ChatSumBot
(`ChatSumBot.<name> = <name>`), so they run as instance methods. Nothing here
imports main.py: shared helpers come from chatsum.* plus the two helpers that
used to live in main.py (`parse_chat_command_args` in chatsum.textutil,
`_safe_delete_event` in chatsum.telegram_bootstrap).
"""
import asyncio
import json
import os
import re
import time
from datetime import datetime

from chatsum.chunking import split_messages_by_chars
from chatsum.constants import MSK, RETRY_MAX_ATTEMPTS, RETRY_PAUSE_SEC
from chatsum.llm_diagnostics import _is_timeout_text
from chatsum.llm_service import _safe_notify
from chatsum.messages import count_messages_with_urls
from chatsum.publish import (
    TelegraphContentTooBig,
    build_summary_stats_message,
    create_html_report,
    create_telegraph_account,
    edit_telegraph_page,
    publish_to_telegraph,
    save_analysis,
)
from chatsum.publish_format import (
    MAX_TELEGRAPH_PAYLOAD,
    MAX_TELEGRAPH_RESPLITS,
    build_part_page_content,
    convert_markdown_to_html,
    source_post_allowed,
    telegraph_payload_size,
)
from chatsum.summary_text import (
    build_optimized_json_structure,
    calculate_period_info,
    enrich_summary_with_timestamps,
    extract_summary_time_range,
)
from chatsum.telegram_bootstrap import _safe_delete_event
from chatsum.textutil import (
    build_processed_label,
    format_period_text,
    format_timedelta_short,
    parse_chat_command_args,
    plural_messages,
    plural_stages,
    trim_text_for_telegram,
)


async def process_chat_command(self, event, use_ai=True, topic_ctx=None):
    """
    Универсальная функция обработки команд /sum и /copy

    Args:
        event: Событие Telegram
        use_ai: True для /sum (с AI анализом), False для /copy (только экспорт)
        topic_ctx: заранее разрешённая тема результатов
            (chat_id, chat_name, topic_id) — чтобы не резолвить её дважды
    """
    home_topic = None
    chat_name = None
    try:
        # Парсим параметры команды (общий парсер с inbox-режимом run_once.py)
        message_text = event.raw_text
        parsed = parse_chat_command_args(message_text)
        if parsed is None:
            return
        # use_ai определяется маршрутизатором событий; парсер — authoritative
        # для текста, расхождение возможно лишь на вырожденных входах.
        post_to_source = parsed['post_to_source']
        post_as_telegram = parsed['post_as_telegram']
        hours = parsed['hours']
        days = parsed['days']
        limit = parsed['limit']
        range_start = parsed['range_start']
        range_end = parsed['range_end']
        time_range_start = parsed['time_range_start']
        time_range_end = parsed['time_range_end']

        # parts нужен только для строки логирования ниже (сплит зеркалит парсер)
        parts = message_text.split()
        if len(parts) == 1:
            m = re.match(r'^(/(?:sum|copy))(.+)$', parts[0], re.IGNORECASE)
            if m:
                parts = [m.group(1), m.group(2)]
        else:
            m = re.match(r'^(/(?:sum|copy))(\d.*)$', parts[0], re.IGNORECASE)
            if m:
                parts = [m.group(1), m.group(2)] + parts[1:]

        # Получаем чат один раз и используем для логирования и далее
        chat = await event.get_chat()
        chat_name_log = chat.title if hasattr(chat, 'title') else "Private"
        chat_name = chat.title if hasattr(chat, 'title') else "чата"

        # Команда из темы группы результатов: источник — чат, чьё название
        # совпадает с названием темы (а не сама группа результатов).
        ctx = topic_ctx if topic_ctx is not None else await self.topic_command_context(event)
        if ctx is not None:
            source_chat_id, chat_name, home_topic = ctx
            chat_name_log = f"{chat_name} (тема)"
        elif self.is_results_topic_message(event):
            await self._drop_topic_command(
                event, "❌ В этой теме нет чата с таким названием — команда удалена.")
            return
        else:
            source_chat_id = event.chat_id

        command_name = "/sum" if use_ai else "/copy"
        params = " ".join(parts[1:]) if len(parts) > 1 else "(по умолчанию 24h)"
        print(f"\n📥 Команда: {command_name} {params} | Чат: {chat_name_log}")

        # Удаляем команду из чата (для приватности). Best-effort: своё
        # сообщение уходит всегда, чужое — только с админ-правом «Удалять
        # сообщения», и Telegram может отказать молча — анализ всё равно идём.
        await _safe_delete_event(event)

        # Тема уже известна, если команда пришла из неё — не ищем заново
        topic_id = home_topic or await self.get_or_create_topic(chat_name)

        # Формируем сообщение о начале
        action = "анализ" if use_ai else "экспорт"
        if time_range_start and time_range_end:
            status_msg = f"🔄 Начинаю {action} сообщений за диапазон {format_timedelta_short(time_range_start)}-{format_timedelta_short(time_range_end)} назад из чата '{chat_name}'..."
        elif range_start and range_end:
            status_msg = f"🔄 Начинаю {action} сообщений {range_start}-{range_end} от конца чата '{chat_name}'..."
        elif limit:
            status_msg = f"🔄 Начинаю {action} последних {limit} сообщений из чата '{chat_name}'..."
        else:
            status_msg = f"🔄 Начинаю {action} чата '{chat_name}' за последние {days or 0} дней и {hours or 0} часов..."
        status_msg += f"\nМодель {self.model_display_label()}"

        await self.telegram_client.send_message(
            self.RESULTS_DESTINATION,
            status_msg,
            reply_to=topic_id
        )

        # Та же логика, что у дежурства: повторы с досчётом готовых чанков.
        async def _vps_progress(n, total):
            await self.telegram_client.send_message(
                self.RESULTS_DESTINATION,
                f"🔁 Попытка {n}/{total}: досчитываем недостающее...",
                reply_to=topic_id
            )

        await self.run_analysis_retried(
            resume_key=f"vps:{event.chat_id}:{event.id}",
            final_note=(f"⛔ Попытки исчерпаны ({RETRY_MAX_ATTEMPTS}/"
                        f"{RETRY_MAX_ATTEMPTS}) — результат частичный"),
            progress_cb=_vps_progress,
            chat_id=source_chat_id,
            chat_name=chat_name,
            hours=hours,
            days=days,
            limit=limit,
            range_start=range_start,
            range_end=range_end,
            time_range_start=time_range_start,
            time_range_end=time_range_end,
            use_ai=use_ai,
            post_to_source=post_to_source,
            post_as_telegram=post_as_telegram,
            scheduled=False,
            topic_id=topic_id
        )

    except Exception as e:
        error_msg = f"❌ Ошибка при выполнении команды: {e}"
        print(error_msg)
        import traceback
        traceback.print_exc()

        try:
            if home_topic is not None:
                await self.telegram_client.send_message(
                    self.RESULTS_DESTINATION, error_msg, reply_to=home_topic)
            elif chat_name:
                topic_id = await self.get_or_create_topic(chat_name)
                await self.telegram_client.send_message(self.RESULTS_DESTINATION, error_msg, reply_to=topic_id)
            else:
                await self.telegram_client.send_message(self.RESULTS_DESTINATION, error_msg)
        except:
            await self.telegram_client.send_message(self.RESULTS_DESTINATION, error_msg)


async def run_analysis(self, chat_id, chat_name, hours=None, days=None, limit=None,
                         range_start=None, range_end=None, time_range_start=None,
                         time_range_end=None, use_ai=True, post_to_source=False, post_as_telegram=False, scheduled=False,
                         resume_key=None, hold_partial=False, extra_stats_line=None,
                         notify=None, topic_id=None):
    """
    Ядро анализа: выполняет сбор сообщений, AI анализ и публикацию.

    Args:
        chat_id: ID чата
        chat_name: Имя чата (для отображения)
        hours, days, limit, range_start, range_end, time_range_start, time_range_end: параметры сбора
        use_ai: True для /sum, False для /copy
        post_to_source: публиковать ли результат в исходном чате
        scheduled: True при вызове из планировщика
        resume_key: Ключ досчёта частичных сводок (см. create_summary).
            Повторная попытка той же команды досчитывает только битые чанки.
        hold_partial: Не публиковать частичный результат (с ошибками чанков),
            а вернуть маркер {'held_partial': True, ...} для повтора вызывателем.
            Полный успех и тотальный провал идут как раньше. Без hold частичное
            публикуется сразу и считается успехом (старое поведение VPS).
        extra_stats_line: Дополнительная строка в блок статистики (например,
            пометка об исчерпании попыток при финальной публикации частичного).
        notify: async fn(text) — краткая диагностика в канал (ход чанков,
            503-сон, добой). None — построится отправка в топик
            RESULTS_DESTINATION.
        topic_id: ID темы уже найден вызывателем (inbox резолвит её для
            стартового уведомления). None — найти здесь. Избавляет от
            повторного запроса к API и дубля 'Найдена существующая тема'.

    Returns:
        True — полный успех (опубликовано); False — провал (повторяемо);
        dict с held_partial — частичное при hold_partial (повторяемо,
        не опубликовано); dict с published_partial — частичное, опубликованное
        с маркировкой (финалы без внешнего цикла; тоже не успех).
    """
    try:
        # Тему мог уже найти вызыватель (inbox резолвит её для стартового
        # уведомления) — повторный запрос к API и дубль в логе не нужны.
        if topic_id is None:
            topic_id = await self.get_or_create_topic(chat_name)

        # Диагностика в канал: по умолчанию — в тот же топик, куда уйдёт
        # итог. Никогда не роняет анализ (ошибки отправки гасятся внутри).
        if notify is None:
            async def notify(text):
                try:
                    await self.telegram_client.send_message(
                        self.RESULTS_DESTINATION, text, reply_to=topic_id)
                except Exception as e:
                    print(f"⚠️ Прогресс в канал не ушёл: {e}")

        if scheduled:
            action = "анализ" if use_ai else "экспорт"
            status_msg = f"🔄 Запланированный {action} чата '{chat_name}'..."
            await self.telegram_client.send_message(self.RESULTS_DESTINATION, status_msg, reply_to=topic_id)
        # Собираем сообщения. Повтор той же команды (тот же resume_key) берёт
        # ТОТ ЖЕ собранный JSON из кэша досчёта, а не грузит заново: иначе в
        # живом чате нарезка чанков сдвинется и готовое не переиспользуется.
        reused = self.resume_cache_take_messages(resume_key)
        if reused is not None:
            messages_data, chat_id_str, period_start_date = reused
            print(f"♻️ Досчёт: {len(messages_data)} сообщений взяты из прошлой "
                  f"попытки (без повторной загрузки)")
            await _safe_notify(
                notify,
                f"♻️ Досчёт: {len(messages_data)} сообщений из прошлой попытки")
        else:
            messages_data, chat_id_str, period_start_date = await self.collect_messages(
                chat_id,
                hours=hours,
                days=days,
                limit=limit,
                range_start=range_start,
                range_end=range_end,
                time_range_start=time_range_start,
                time_range_end=time_range_end
            )
            self.resume_cache_store_messages(resume_key, messages_data, chat_id_str,
                                        period_start_date)

        if not messages_data:
            await self.telegram_client.send_message(
                self.RESULTS_DESTINATION,
                f"❌ За указанный период не найдено сообщений в чате '{chat_name}'",
                reply_to=topic_id
            )
            # Штатная ситуация, а не сбой: задание «отработано» (отчёт уже отправлен),
            # повтор в пределах окна бессмыслен. True разрешает дедупликацию в run_once.py.
            return True

        if use_ai and self.LLM_PROVIDER == 'google' and self.GOOGLE_API_KEYS:
            self.select_google_api_key_for_new_analysis()
        if use_ai and self.LLM_PROVIDER != 'google':
            print(f"🔑 Активный провайдер: {self.provider_display_name()} "
                  f"(ключ {self.get_active_llm_key_masked()})")

        # Оптимизируем сообщения (фильтруем шум)
        optimized_messages = self.optimize_messages(messages_data, chat_id_str)

        # Подсчитываем уникальные внешние URL (без t.me)
        url_count, url_messages = count_messages_with_urls(optimized_messages)
        if url_count > 0:
            print(f"\n📎 Найдено внешних URL: {url_count}")

        # Разбиваем сообщения на чанки заранее (используется и для предупреждения, и для анализа)
        # Используем разбиение по символам вместо количества сообщений
        summary_model = self.CURRENT_MODEL if use_ai else None
        model_config = self.get_model_generation_config(summary_model) if summary_model else {
            'chunk_max_chars': self.CHUNK_MAX_CHARS,
            'chunk_overlap_chars': self.CHUNK_OVERLAP_CHARS,
        }
        chunks = split_messages_by_chars(
            optimized_messages,
            max_chars=model_config['chunk_max_chars'],
            overlap_chars=model_config['chunk_overlap_chars']
        )
        num_chunks = len(chunks)

        # Предупреждение о больших запросах (особенно для AI анализа).
        # Первая попытка всегда предупреждает. Повторы досчёта (готовые
        # чанки уже лежат в кэше) и финальная сборка частичного — нет:
        # там оценка времени не про новые запросы.
        resumed_ready = self.resume_cache_lookup(resume_key, chunks)
        if use_ai and num_chunks > 1 and not resumed_ready:
            # Расчет примерного полного времени: AI + паузы + публикация
            wait_time_seconds = self.estimate_total_ai_processing_seconds(
                chunks,
                use_ai=use_ai,
                use_html_export=self.USE_HTML_EXPORT,
                thinking=self.USE_REASONING
            )

            wait_info = ""
            if wait_time_seconds > 0:
                minutes = wait_time_seconds // 60
                seconds = wait_time_seconds % 60
                if minutes > 0:
                    wait_info = f"\n⏳ Примерное время обработки: **{minutes} мин {seconds} сек**"
                else:
                    wait_info = f"\n⏳ Примерное время обработки: **{seconds} сек**"

            await self.telegram_client.send_message(
                self.RESULTS_DESTINATION,
                f"⚠️ Большой объем сообщений ({len(optimized_messages)})\n"
                f"Будет выполняться в {num_chunks} {plural_stages(num_chunks)}.{wait_info}\n",
                reply_to=topic_id
            )

        if not optimized_messages:
            await self.telegram_client.send_message(
                self.RESULTS_DESTINATION,
                f"⚠️ После фильтрации не осталось сообщений.\n"
                f"Загружено: {len(messages_data)}, все отфильтрованы.",
                reply_to=topic_id
            )
            # Штатная ситуация: slot отработан (отчёт отправлен), повторять не нужно.
            return True

        # Ветвление: с AI или без
        missing_ranges = []  # диапазоны чанков с ошибками (только /sum)
        if use_ai:
            # Режим /sum - анализ с AI
            chunk_detail = []
            summary, usage_info = await self.create_summary(
                chunks, chat_id_str, model=self.CURRENT_MODEL,
                use_reasoning=self.USE_REASONING, resume_key=resume_key,
                detail=chunk_detail, notify=notify)
            missing_ranges = [(s, e) for s, e, is_err in chunk_detail if is_err]

            # Проверяем, что summary не является сообщением об ошибке
            if summary.startswith('❌'):
                # Если получили ошибку, отправляем её пользователю и выходим
                if _is_timeout_text(summary):
                    hint = ("⚠️ Модель думала дольше предела ожидания (600 с). "
                            "Повтор идёт сам по внешнему циклу.")
                elif ('connection error' in summary.lower()
                        or 'APIConnectionError' in summary):
                    hint = ("⚠️ Соединение с моделью оборвалось. "
                            "Повтор идёт сам по внешнему циклу.")
                else:
                    hint = ("⚠️ Анализ прерван. Попробуйте позже "
                            "или уменьшите количество сообщений.")
                await self.telegram_client.send_message(
                    self.RESULTS_DESTINATION,
                    f"{summary}\n\n{hint}",
                    reply_to=topic_id
                )
                self.resume_cache_drop(resume_key)
                return False

            if missing_ranges and hold_partial:
                # Частичное при досчёте: не публикуем и не засчитываем успех —
                # вызыватель повторит команду, взяв готовые чанки из кэша.
                print(f"   ⏳ Частично: {len(missing_ranges)} из {len(chunk_detail)} "
                      f"частей с ошибками — держим для досчёта "
                      f"(resume_key={resume_key})")
                return {'held_partial': True, 'errors': len(missing_ranges)}
            self.resume_cache_drop(resume_key)

            summary = enrich_summary_with_timestamps(summary, optimized_messages, period_start_date)

            analysis_filename = save_analysis(optimized_messages, summary)

            # Подсчитываем количество тем (по разделителю "---")
            # Темы разделяются строкой "---" на отдельной строке
            # Количество тем = количество разделителей + 1 (если есть хотя бы одна тема)
            separator_count = summary.count('\n---\n')
            topics_count = separator_count + 1 if separator_count > 0 or summary.strip() else 0

            # Вычисляем информацию о периоде (перед формированием статистики)
            period_info, period_start_time, period_end_time, period_start_dt, period_end_dt = calculate_period_info(
                messages_data, optimized_messages, period_start_date, label="анализа"
            )

            # Вычисляем длительность для вывода
            period_text = ""
            if period_start_dt and period_end_dt:
                delta = period_end_dt - period_start_dt
                period_hours = abs(round(delta.total_seconds() / 3600))
                period_text = format_period_text(period_hours)

            # Добавляем информацию о токенах и стоимости
            prompt_tokens = None
            completion_tokens = None
            total_tokens = None
            total_cost = None

            if usage_info:
                prompt_tokens = usage_info['prompt_tokens']
                completion_tokens = usage_info['completion_tokens']
                total_tokens = usage_info['total_tokens']

                # Стоимость не рассчитываем без явных тарифов
                total_cost = None

            # Формируем статистику в компактном формате
            msg_count = len(optimized_messages)
            stats_message = f"• {msg_count} {plural_messages(msg_count)}"
            if topics_count > 0:
                stats_message += f", {topics_count} Тем"
            if url_count > 0:
                stats_message += f", {url_count} URL"
            stats_message += "\n"
            if period_text and period_start_time and period_end_time:
                stats_message += f"• За {period_text} с {period_start_time} по {period_end_time}\n"
            model_label = self.model_display_label()
            if usage_info and total_tokens:
                stats_message += f"• {model_label} / {total_tokens:,} токенов\n"
            else:
                stats_message += f"• Модель: {model_label}\n"
            if usage_info and usage_info.get('errors'):
                stats_message += "\n⚠️ Ошибки API:\n"
                for error_text in usage_info['errors'][:3]:
                    stats_message += f"• {trim_text_for_telegram(error_text, max_length=500)}\n"
                if len(usage_info['errors']) > 3:
                    stats_message += f"• ... и ещё {len(usage_info['errors']) - 3}\n"
            if missing_ranges:
                # Честная маркировка неполноты: какие диапазоны не вошли.
                ranges_txt = ", ".join(f"{s}–{e}" for s, e in missing_ranges)
                stats_message += (f"\n⚠️ Неполный результат: не вошли сообщения "
                                  f"{ranges_txt} — досчёт не удался\n")
            if extra_stats_line:
                stats_message += f"{extra_stats_line}\n"

            # Инвариант source_post_allowed: отчёт с ошибками API — только
            # в группу, в исходный чат уходит лишь полностью успешное саммари.
            has_api_errors = bool(usage_info and usage_info.get('errors'))
            if post_to_source and not source_post_allowed(post_to_source, has_api_errors):
                post_to_source = False
                print("⚠️  Саммари содержит ошибки API — дублирование в исходный чат отключено")

            # Убираем разделители чанков Gemini из саммари
            clean_summary = re.sub(r'📊 Обработано \d+ сообщений в \d+ частях\n\n?', '', summary)
            clean_summary = re.sub(r'⚠️ Внимание: \d+ из \d+ частей обработаны с ошибками\n\n?', '', clean_summary)
            clean_summary = re.sub(r'═+\nЧАСТЬ \d+ \(сообщения \d+-\d+\):.*?\n═+\n', '', clean_summary)

            # Формируем полный контент для Telegraph (с статистикой в конце)
            overall_first, overall_last = extract_summary_time_range(clean_summary)
            if overall_first and overall_last:
                overall_time_line = f"*({overall_first} - {overall_last})*\n\n"
                if overall_first == overall_last:
                    overall_time_line = f"*({overall_first})*\n\n"
                full_content = overall_time_line + clean_summary
            else:
                full_content = clean_summary
            # Закомментировано: статистика токенов в конце статьи Telegraph
            # if usage_info and prompt_tokens is not None:
            #     full_content += f"\n\n---\n\n"
            #     full_content += f"📊 **Использовано токенов:**\n"
            #     full_content += f"• Промпт: {prompt_tokens:,}\n"
            #     full_content += f"• Ответ: {completion_tokens:,}\n"
            #     full_content += f"• Всего: {total_tokens:,}\n"
            #     full_content += f"💰 Стоимость: ${total_cost:.4f}\n"

            # Добавляем информацию о боте в конец статьи (для HTML и обычного режима)
            bot_footer = f"\n---\ncreated by [ChatSumBot](https://github.com/Hohlas/ChatSum) \n"
            full_content += bot_footer

            def _split_content(items, separator, footer, max_size):
                res = []
                cur = []
                for item in items:
                    test = separator.join(cur + [item]) + footer
                    if telegraph_payload_size(convert_markdown_to_html(test)) > max_size and cur:
                        res.append(separator.join(cur))
                        cur = [item]
                    else:
                        cur.append(item)
                if cur:
                    res.append(separator.join(cur))
                return res

            article_title = f"Саммари чата: {chat_name}"

            # Делим очищенный саммари на темы для публикации в Telegraph.
            # Меряем не байты HTML: библиотека шлёт JSON дерева узлов
            # (create_page → html_to_nodes → json_dumps), и CONTENT_TOO_BIG
            # считается по этой нагрузке (см. telegraph_payload_size).
            topics = [t.strip() for t in clean_summary.split('\n---\n') if t.strip()]

            def _split_into_parts(payload_limit):
                """Части по темам; крупная часть дробится по абзацам, затем по строкам."""
                result = []
                for part in _split_content(topics, '\n---\n', bot_footer, payload_limit):
                    if telegraph_payload_size(convert_markdown_to_html(part + bot_footer)) > payload_limit:
                        sub_topics = [p.strip() for p in part.split('\n\n') if p.strip()]
                        for sp in _split_content(sub_topics, '\n\n', bot_footer, payload_limit):
                            if telegraph_payload_size(convert_markdown_to_html(sp + bot_footer)) > payload_limit:
                                lines = [l for l in sp.split('\n') if l.strip()]
                                result.extend(_split_content(lines, '\n', bot_footer, payload_limit))
                            else:
                                result.append(sp)
                    else:
                        result.append(part)
                return result

            def _summary_parts_from(parts_list):
                if len(parts_list) > 1:
                    return [(f"Часть {i + 1}", content, None, None)
                            for i, content in enumerate(parts_list)]
                return [(None, parts_list[0] if parts_list else clean_summary, None, None)]

            parts = _split_into_parts(MAX_TELEGRAPH_PAYLOAD)
            summary_parts = _summary_parts_from(parts)

            if len(summary_parts) > 1:
                if post_as_telegram:
                    print(f"📝 Публикация {len(summary_parts)} частей как Telegram-сообщений...")
                    # await _send_telegram_summary_parts(chat_name, chat_id, topic_id, summary_parts, bot_footer, post_to_source)
                    await self.send_summary_message(build_summary_stats_message(stats_message, f"📄 Саммари чата: «<b>{chat_name}</b>» ({len(summary_parts)} частей)\n\n"), topic_id, post_to_source=post_to_source, source_chat_id=chat_id)
                    if self.USE_HTML_EXPORT:
                        html_file = create_html_report(article_title, full_content, author_name="ChatSumBot")
                        if html_file:
                            await self.telegram_client.send_file(
                                self.RESULTS_DESTINATION,
                                html_file,
                                reply_to=topic_id
                            )
                            print(f"✅ HTML отчет отправлен в Telegram")
                else:
                    # ═══════════════════════════════════════════════════════════════
                    # РЕЖИМ НЕСКОЛЬКИХ ЧАСТЕЙ: публикуем каждую часть отдельно в Telegraph
                    # ═══════════════════════════════════════════════════════════════
                    print(f"📝 Публикация {len(summary_parts)} частей в Telegraph...")

                    # Создаем один аккаунт Telegraph для всех публикаций (избегаем flood control)
                    telegraph_client = await create_telegraph_account("ChatSumBot")

                    article_urls = []
                    published_pages = []
                    current_limit = MAX_TELEGRAPH_PAYLOAD

                    async def _publish_parts(parts_to_publish):
                        """Публикует части по порядку.

                        Returns:
                            (article_urls, published_pages, too_big): too_big —
                            API отверг часть по размеру, набор надо переразбить.
                        """
                        urls, pages = [], []
                        for part_idx, (part_title, part_content, start_idx, end_idx) in enumerate(parts_to_publish, 1):
                            # Ссылка «назад» известна сразу (предыдущая часть уже
                            # опубликована); «вперёд» — только после публикации
                            # следующей, её дописываем вторым проходом.
                            prev_page = pages[-1] if pages else None
                            prev_part = (prev_page['num'], prev_page['url']) if prev_page else None
                            part_with_footer = build_part_page_content(
                                part_content, bot_footer, prev_part=prev_part)
                            part_article_title = f"Саммари чата: {chat_name} - Часть {part_idx}"

                            try:
                                part_url = await publish_to_telegraph(
                                    part_article_title,
                                    part_with_footer,
                                    author_name="ChatSumBot",
                                    telegraph_client=telegraph_client,
                                    raise_too_big=True,
                                )
                            except TelegraphContentTooBig:
                                # Дальше публиковать нет смысла — набор будет
                                # переразбит целиком (см. цикл ниже).
                                print(f"   ❌ Часть {part_idx} отклонена API: CONTENT_TOO_BIG")
                                urls.append((part_title, None))
                                return urls, pages, True

                            if part_url:
                                urls.append((part_title, part_url))
                                pages.append({
                                    'num': part_idx,
                                    'url': part_url,
                                    'title': part_article_title,
                                    'body': part_content,
                                    'prev': prev_part,
                                })
                                print(f"   ✅ Часть {part_idx}: {part_url}")
                            else:
                                print(f"   ❌ Не удалось опубликовать часть {part_idx}")
                                urls.append((part_title, None))

                            # Пауза между публикациями (кроме последней части)
                            if part_idx < len(parts_to_publish):
                                print(f"   ⏳ Пауза 4 секунды перед следующей публикацией...")
                                await asyncio.sleep(4)
                        return urls, pages, False

                    for resplit in range(MAX_TELEGRAPH_RESPLITS + 1):
                        article_urls, published_pages, too_big = await _publish_parts(summary_parts)
                        if not too_big or resplit == MAX_TELEGRAPH_RESPLITS:
                            break
                        # API отверг часть по размеру, хотя наш замер был в норме:
                        # делим ВЕСЬ текст на N+1 частей (порог уменьшается
                        # пропорционально), а не только ту часть, на которой
                        # сработала ошибка. Страницы, созданные в этой попытке,
                        # остаются без ссылок — удалять их API не умеет.
                        target_count = len(summary_parts) + 1
                        current_limit = int(current_limit * len(summary_parts) / target_count)
                        print(f"⚠️  Переразбиваю весь текст на {target_count} частей "
                              f"(порог {current_limit} байт нагрузки)...")
                        summary_parts = _summary_parts_from(_split_into_parts(current_limit))

                    # Второй проход: ссылка «вперёд» на каждой части, кроме
                    # последней опубликованной. Правка содержимого — единственный
                    # способ: адреса следующей части до её создания не существует.
                    for pos, page in enumerate(published_pages[:-1]):
                        if pos:
                            # Та же пауза, что и между публикациями.
                            await asyncio.sleep(4)
                        next_page = published_pages[pos + 1]
                        edited = await edit_telegraph_page(
                            page['url'],
                            page['title'],
                            build_part_page_content(
                                page['body'],
                                bot_footer,
                                prev_part=page['prev'],
                                next_part=(next_page['num'], next_page['url'])
                            ),
                            telegraph_client=telegraph_client
                        )
                        if edited:
                            print(f"   🔗 Часть {page['num']}: добавлена ссылка на часть {next_page['num']}")
                        else:
                            print(f"   ⚠️  Часть {page['num']}: ссылка на часть {next_page['num']} не добавлена")

                    # Формируем сообщение со ссылками на все части
                    if any(url for _, url in article_urls):
                        header = f"📄 Саммари чата: «<b>{chat_name}</b>»\n"
                        # header += f"📊 Обработано в {len(summary_parts)} частях:\n\n"

                        for part_title, part_url in article_urls:
                            if part_url:
                                header += f"• <a href=\"{part_url}\"><u>{part_title}</u></a>\n\n"
                            else:
                                header += f"• {part_title} (⚠️ ошибка публикации)\n"

                        header += "\n"
                        stats_message = build_summary_stats_message(stats_message, header)

                        # Не все части опубликованы — в исходный чат не дублируем.
                        unpublished = sum(1 for _, url in article_urls if not url)
                        if post_to_source and not source_post_allowed(post_to_source, False, unpublished):
                            post_to_source = False
                            print(f"⚠️  {unpublished} из {len(article_urls)} частей не опубликованы — дублирование в исходный чат отключено")

                        # Отправляем сообщение с ссылками (в destination и при необходимости в исходный чат)
                        await self.send_summary_message(
                            stats_message,
                            topic_id,
                            post_to_source=post_to_source,
                            source_chat_id=chat_id
                        )

                        # Если USE_HTML_EXPORT=true, создаем ОБЩИЙ HTML файл со всеми частями
                        if self.USE_HTML_EXPORT:
                            html_file = create_html_report(article_title, full_content, author_name="ChatSumBot")

                            if html_file:
                                await self.telegram_client.send_file(
                                    self.RESULTS_DESTINATION,
                                    html_file,
                                    reply_to=topic_id
                                )
                                print(f"✅ Общий HTML отчет отправлен в Telegram")
                            else:
                                await self.telegram_client.send_message(
                                    self.RESULTS_DESTINATION,
                                    "⚠️ Не удалось создать HTML отчет",
                                    parse_mode='html',
                                    reply_to=topic_id
                                )
                    else:
                        # Все публикации провалились - сохраняем в файл
                        stats_message += f"\n⚠️ Не удалось опубликовать в Telegraph. Сохраняю в файл..."
                        filename = f"analysis_{chat_name.replace(' ', '_')}_{datetime.now(MSK).strftime('%Y%m%d_%H%M%S')}.md"
                        with open(filename, 'w', encoding='utf-8') as f:
                            f.write(full_content)

                        await self.telegram_client.send_file(
                            self.RESULTS_DESTINATION,
                            filename,
                            caption=f"📄 **Полный анализ чата '{chat_name}'**\n\n"
                                   f"Тем: {topics_count}\n"
                                   f"Сообщений проанализировано: {len(optimized_messages)}",
                            reply_to=topic_id
                        )
                        os.remove(filename)

                        # Все публикации провалились — отчёт о сбое только в группу.
                        await self.send_summary_message(
                            self.telegram_client,
                            build_summary_stats_message(stats_message),
                            topic_id,
                            post_to_source=False,
                            source_chat_id=chat_id
                        )

                # Удаляем временный файл
                try:
                    if os.path.exists(analysis_filename):
                        os.remove(analysis_filename)
                        print(f"🗑️  Временный файл {analysis_filename} удален")
                except Exception as e:
                    print(f"⚠️  Не удалось удалить файл {analysis_filename}: {e}")

            else:
                if post_as_telegram:
                    # await _send_telegram_single(chat_name, chat_id, topic_id, full_content, post_to_source)
                    await self.send_summary_message(build_summary_stats_message(stats_message, f"📄 Саммари чата: «<b>{chat_name}</b>»\n\n"), topic_id, post_to_source=post_to_source, source_chat_id=chat_id)
                    if self.USE_HTML_EXPORT:
                        html_file = create_html_report(article_title, full_content, author_name="ChatSumBot")
                        if html_file:
                            await self.telegram_client.send_file(
                                self.RESULTS_DESTINATION,
                                html_file,
                                reply_to=topic_id
                            )
                            print(f"✅ HTML отчет отправлен в Telegram")
                else:
                    # ═══════════════════════════════════════════════════════════════
                    # ОБЫЧНЫЙ РЕЖИМ: одна публикация в Telegraph
                    # ═══════════════════════════════════════════════════════════════
                    single_article_title = article_title

                    article_url = await publish_to_telegraph(single_article_title, full_content, author_name="ChatSumBot")

                    if article_url:
                        # Вставляем заголовок с саммари в начало сообщения
                        header = f"📄 <a href=\"{article_url}\"><u>Саммари чата: «<b>{chat_name}</b>»</u></a>\n\n"
                        stats_message = build_summary_stats_message(stats_message, header)

                        # отправляем сообщение с статистикой и ссылкой на Telegraph (в destination и при необходимости в исходный чат)
                        await self.send_summary_message(
                            stats_message,
                            topic_id,
                            post_to_source=post_to_source,
                            source_chat_id=chat_id
                        )

                        # Если USE_HTML_EXPORT=true, дополнительно создаем и отправляем HTML файл
                        if self.USE_HTML_EXPORT:
                            html_file = create_html_report(single_article_title, full_content, author_name="ChatSumBot")

                            if html_file:
                                #  отправляем HTML файл отдельным сообщением
                                await self.telegram_client.send_file(
                                    self.RESULTS_DESTINATION,
                                    html_file,
                                    reply_to=topic_id
                                )
                                print(f"✅ HTML отчет отправлен в Telegram")
                            else:
                                # Если не удалось создать HTML, отправляем просто статистику
                                await self.telegram_client.send_message(
                                    self.RESULTS_DESTINATION,
                                    stats_message + "\n⚠️ Не удалось создать HTML отчет",
                                    parse_mode='html',
                                    reply_to=topic_id
                                )


                        # Удаляем временный файл анализа после успешной публикации
                        try:
                            if os.path.exists(analysis_filename):
                                os.remove(analysis_filename)
                                print(f"🗑️  Временный файл {analysis_filename} удален")
                        except Exception as e:
                            print(f"⚠️  Не удалось удалить файл {analysis_filename}: {e}")
                    else:
                        # Если не удалось опубликовать в Telegraph, сохраняем в файл как запасной вариант
                        stats_message += f"\n⚠️ Не удалось опубликовать в Telegraph. Сохраняю в файл..."
                        filename = f"analysis_{chat_name.replace(' ', '_')}_{datetime.now(MSK).strftime('%Y%m%d_%H%M%S')}.md"
                        with open(filename, 'w', encoding='utf-8') as f:
                            f.write(full_content)

                        await self.telegram_client.send_file(
                            self.RESULTS_DESTINATION,
                            filename,
                            caption=f"📄 **Полный анализ чата '{chat_name}'**\n\n"
                                   f"Тем: {topics_count}\n"
                                   f"Сообщений проанализировано: {len(optimized_messages)}",
                            reply_to=topic_id
                        )
                        os.remove(filename)

                        # Публикация провалилась — отчёт о сбое только в группу.
                        await self.send_summary_message(
                            self.telegram_client,
                            build_summary_stats_message(stats_message),
                            topic_id,
                            post_to_source=False,
                            source_chat_id=chat_id
                        )

            print("✅ Анализ с AI успешно завершён")
        else:
            processed_label = build_processed_label(
                len(optimized_messages),
                range_start=range_start,
                range_end=range_end,
                time_range_start=time_range_start,
                time_range_end=time_range_end
            )

            # Режим /copy - экспорт без AI
            # Используем общую функцию для формирования структуры (такая же как в /sum)
            export_data = build_optimized_json_structure(
                optimized_messages,
                chat_id_str,
                chat_name=chat_name,
                total_messages=len(messages_data),
                filtered_messages=len(optimized_messages)
            )

            # Вычисляем информацию о периоде
            period_info, period_start_time, period_end_time, period_start_dt, period_end_dt = calculate_period_info(
                messages_data, optimized_messages, period_start_date, label="экспорта"
            )

            # Создаем JSON строку (компактный формат для внешнего анализа)
            json_export = json.dumps(export_data, ensure_ascii=False)

            # Сохраняем в файл
            filename = f"export_{chat_name.replace(' ', '_')}_{datetime.now(MSK).strftime('%Y%m%d_%H%M%S')}.json"
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(json_export)

            # Вычисляем длительность для caption
            period_text = ""
            if period_start_dt and period_end_dt:
                delta = period_end_dt - period_start_dt
                period_hours = abs(round(delta.total_seconds() / 3600))
                period_text = format_period_text(period_hours)

            # Формируем caption в компактном формате
            caption = f"📋 Экспорт завершен\n\n"
            caption += f"• Обработано: {processed_label}\n"
            if period_text and period_start_time and period_end_time:
                caption += f"• За {period_text} (с {period_start_time} по {period_end_time})\n"
            caption += f"\n💡 Готово для копирования в Google AI Studio!\n"
            caption += f"📊 Формат: JSON v2.0 (s/t/r)"

            # Отправляем файл
            await self.telegram_client.send_file(
                self.RESULTS_DESTINATION,
                filename,
                caption=caption,
                reply_to=topic_id
            )

            # Удаляем временный файл
            os.remove(filename)

            print(f"✅ Экспорт завершен: {len(optimized_messages)} сообщений")

        if missing_ranges:
            # Опубликованное частичное — не успех: вызыватели с проверкой
            # `is True` пойдут в повтор/провал, а не в зачёт.
            return {'published_partial': True, 'errors': len(missing_ranges)}
        return True

    except Exception as e:
        error_msg = f"❌ Ошибка при выполнении анализа: {e}"
        print(error_msg)
        import traceback
        traceback.print_exc()

        try:
            topic_id = await self.get_or_create_topic(chat_name)
            await self.telegram_client.send_message(self.RESULTS_DESTINATION, error_msg, reply_to=topic_id)
        except:
            await self.telegram_client.send_message(self.RESULTS_DESTINATION, error_msg)
        return False


async def run_analysis_retried(self, resume_key=None, attempts=RETRY_MAX_ATTEMPTS,
                               pause_sec=RETRY_PAUSE_SEC, final_note=None,
                               progress_cb=None, **kwargs):
    """Анализ с повторами и досчётом для режимов без внешнего цикла.

    VPS-команда, VPS-планировщик, ручной --due: повтор той же задачи берёт
    готовые чанки и собранные сообщения из кэша досчёта (тот же resume_key
    на все попытки), в API ходят только битые. Последняя попытка публикует
    что есть (полное или честно помеченное частичное).

    Args:
        resume_key: Ключ досчёта; None — разовый сгенерированный на серию.
        attempts: Попыток всего (включая первую).
        pause_sec: Пауза между попытками.
        final_note: Строка в статистику финальной публикации частичного.
        progress_cb: async fn(n, attempts) перед попытками 2+ (заметки в чат).
        kwargs: Аргументы run_analysis.

    Returns:
        True — только полный успех. Иначе False (частичное опубликовано
        финалом либо тотальный провал).
    """
    key = resume_key or f"adhoc:{time.monotonic_ns()}"
    for n in range(1, attempts + 1):
        last = (n == attempts)
        if n > 1:
            print(f"🔁 Попытка {n}/{attempts} (досчёт по кэшу, ключ {key})")
            if progress_cb is not None:
                try:
                    await progress_cb(n, attempts)
                except Exception:
                    pass
        call_kw = dict(kwargs)
        if last and final_note and not call_kw.get('extra_stats_line'):
            call_kw['extra_stats_line'] = final_note
        try:
            ok = await self.run_analysis(
                resume_key=key,
                hold_partial=not last,
                **call_kw)
        except Exception as e:
            ok = False
            print(f"❌ Попытка {n}/{attempts} упала исключением: {e}")
        if ok is True:
            return True
        if not last:
            await asyncio.sleep(pause_sec)
    return False


async def scheduled_analysis_job(self, chat_id, period, post_to_source, post_as_telegram=False,
                                 resume_key=None, hold_partial=False, extra_stats_line=None):
    """Job wrapper для запланированного анализа — разрешает chat_name и вызывает run_analysis.

    hold_partial=True (дежурный цикл Actions): одна попытка, частичное
    возвращается маркером — повторами владеет вызыватель. Иначе (VPS-планировщик,
    ручной --due): серия повторов с досчётом внутри, наружу только итог.
    """
    try:
        chat_entity = await self.telegram_client.get_entity(chat_id)
        chat_name = chat_entity.title if hasattr(chat_entity, 'title') else f"чат {chat_id}"
    except Exception as e:
        print(f"❌ Не удалось получить информацию о чате {chat_id}: {e}")
        return False

    hours = None
    days = None
    limit = None
    period_clean = period.lower().strip()
    if period_clean.endswith('h'):
        hours = int(period_clean[:-1])
    elif period_clean.endswith('d'):
        days = int(period_clean[:-1])
    elif period_clean.isdigit():
        limit = int(period_clean)  # голый лимит: 20 = последние 20 сообщений
    else:
        days = 1

    if hold_partial:
        return await self.run_analysis(
            chat_id=chat_id,
            chat_name=chat_name,
            hours=hours,
            days=days,
            limit=limit,
            post_to_source=post_to_source,
            post_as_telegram=post_as_telegram,
            use_ai=True,
            scheduled=True,
            resume_key=resume_key,
            hold_partial=True,
            extra_stats_line=extra_stats_line
        )
    return await self.run_analysis_retried(
        resume_key=resume_key,
        final_note=(extra_stats_line
                    or "⛔ Попытки исчерпаны — результат частичный"),
        chat_id=chat_id,
        chat_name=chat_name,
        hours=hours,
        days=days,
        limit=limit,
        post_to_source=post_to_source,
        post_as_telegram=post_as_telegram,
        use_ai=True,
        scheduled=True,
    )
