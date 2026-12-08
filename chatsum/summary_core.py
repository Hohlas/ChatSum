"""Summary core: the per-chat LLM summarisation loop and the two
wait-time estimators (step 4d-3).

`create_summary` and the estimators take the application object (`self`, a
ChatSumBot) as their first argument; main.py imports them and binds each onto
ChatSumBot (`ChatSumBot.<name> = <name>`), so they run as instance methods.
Nothing here imports main.py: shared helpers come from chatsum.summary_text /
chunking / llm_diagnostics / textutil and `_safe_notify` from
chatsum.llm_service.
"""
import asyncio
import json
import os
from datetime import datetime

from openai import APIStatusError, AuthenticationError

from chatsum.chunking import estimate_message_json_size
from chatsum.llm_diagnostics import (
    extract_api_error_message,
    format_api_error_diagnostic,
    format_quota_diagnostic,
    is_payment_required_error,
    is_quota_exceeded_error,
    is_server_overloaded,
)
from chatsum.llm_service import _safe_notify
from chatsum.summary_text import (
    _empty_response_error,
    _first_choice_text,
    build_message_lookup,
    build_optimized_json_structure,
    clean_summary_response,
    dedupe_topics_across_chunks,
    is_valid_summary,
    rank_topic_blocks,
    sort_topics_in_summary_text,
)
from chatsum.textutil import _format_pause_sec, _short_err, safe_str


async def create_summary(self, chunks, chat_id_str, model=None, use_reasoning=False,
                         resume_key=None, detail=None, notify=None):
    """
    Создает выжимку из сообщений с помощью LLM активного провайдера.
    Использует предварительно разбитые на чанки сообщения.

    Args:
        chunks: Список кортежей (chunk_messages, start_index, end_index)
        chat_id_str: ID чата для ссылок
        model: Название модели (например, значение из MODEL_CONFIG.txt). Если None, используется CURRENT_MODEL
        use_reasoning: Использовать ли reasoning режим (для моделей с поддержкой)
        resume_key: Ключ досчёта (кэш удачных чанков прошлой попытки той же
            команды). Удачные чанки с тем же отпечатком сообщений в API не
            ходят. None — обычный полный расчёт.
        detail: Список, куда допишутся тройки (start_idx, end_idx, is_error)
            по чанкам в порядке их обработки (для решения «успех/частично»
            и маркировки пропущенных диапазонов). None — не собирать.
        notify: async fn(text) — краткая диагностика в канал (ход чанков,
            503-сон, добой). None — тишина.

    Returns:
        Кортеж (текст выжимки, информация об использовании токенов)
    """
    if not chunks:
        return "❌ Нет сообщений для анализа за указанный период (все отфильтровано)", None

    # Используем переданную модель или модель активного провайдера
    actual_model = model or self.CURRENT_MODEL
    if not actual_model:
        return "❌ Модель не задана: проверьте MODEL_CONFIG.txt (GEMINI/OPENROUTER/NVIDIA/OPENCODE/TOKENHARBOR_MODEL)", None
    model_config = self.get_model_generation_config(actual_model)
    output_max_tokens = model_config['output_max_tokens']
    reasoning_effort = model_config['reasoning_effort']
    chunk_max_chars = model_config['chunk_max_chars']
    chunk_overlap_chars = model_config['chunk_overlap_chars']
    active_temperature = self.provider_temperature()
    provider_label = self.provider_display_name()

    total_messages = sum(len(c[0]) for c in chunks)
    num_chunks = len(chunks)

    print(f"🤖 Отправка {total_messages} сообщений в {provider_label} для анализа...")
    if use_reasoning:
        print(f"   🧠 Reasoning включен (thinking: {reasoning_effort or 'дефолт модели'}), модель: {actual_model}")
    else:
        print(f"   ⚡ Reasoning выключен (thinking: none), модель: {actual_model}")

    max_tokens = model_config['context_limit_tokens']
    max_chars = int(max_tokens * 2.5 * 0.8)  # Для кириллицы с запасом 20%

    print(f"   🤖 Модель: {actual_model}")
    print(f"   📊 Лимит контекста: {max_tokens:,} токенов ({max_chars:,} символов для кириллицы)")
    print(f"   ✍️ Лимит генерации ответа: {output_max_tokens:,} токенов")
    if reasoning_effort:
        print(f"   🧠 Thinking: {reasoning_effort}")
    print(f"   📦 Лимит входа на чанк: {chunk_max_chars:,} символов")

    # Подготовка промпта с приоритетными пользователями
    # Извлекаем уникальные имена отправителей из всех чанков
    actual_senders = set()
    for chunk_messages, _, _ in chunks:
        for msg in chunk_messages:
            actual_senders.add(msg.get('sender', ''))

    # Фильтруем PRIORITY_USERS - оставляем только тех, кто есть в сообщениях
    relevant_priority_users = [user for user in self.PRIORITY_USERS if user in actual_senders]

    prompt_with_priority = self.ANALYSIS_PROMPT
    if relevant_priority_users:
        priority_list = ', '.join(relevant_priority_users)
        prompt_with_priority = prompt_with_priority.replace('{PRIORITY_USERS}', priority_list)
        skipped = len(self.PRIORITY_USERS) - len(relevant_priority_users)
        if skipped > 0:
            print(f"   👥 Приоритетные пользователи: {priority_list} (скрыто {skipped} отсутствующих в чате)")
        else:
            print(f"   👥 Приоритетные пользователи: {priority_list}")
    else:
        if self.PRIORITY_USERS:
            prompt_with_priority = prompt_with_priority.replace('{PRIORITY_USERS}', 'priority users (none present in this chat)')
            print(f"   👥 Приоритетные пользователи: нет в текущем чате (из {len(self.PRIORITY_USERS)} заданных)")
        else:
            prompt_with_priority = prompt_with_priority.replace('{PRIORITY_USERS}', 'priority users (none set)')
            print(f"   👥 Приоритетные пользователи: не заданы")
    system_content = safe_str(prompt_with_priority)

    # Проверяем, нужно ли разбивать на чанки
    if num_chunks > 1:
        # ═══════════════════════════════════════════════════════════════
        # РЕЖИМ ЧАНКОВ: работаем с переданными чанками
        # ═══════════════════════════════════════════════════════════════
        print(f"📦 Разбиение на {num_chunks} чанков (по символам, max={chunk_max_chars}, перехлест={chunk_overlap_chars})")

        chunk_summaries = []  # Список кортежей: (start_idx, end_idx, summary_text, is_error)
        total_usage = {
            'prompt_tokens': 0,
            'completion_tokens': 0,
            'thinking_tokens': 0,
            'total_tokens': 0,
            'errors': []
        }
        errors_count = 0
        stop_due_to_quota = False
        stop_due_to_overload = False
        stop_due_to_payment = False
        # Досчёт: удачные чанки прошлой попытки той же команды (по отпечатку
        # message_id; сдвинувшиеся не совпадут и посчитаются заново).
        resumed = self.resume_cache_lookup(resume_key, chunks)
        fresh_texts = {}   # позиция чанка -> текст (для кэша досчёта)
        fresh_usages = {}  # позиция чанка -> токены (для кэша досчёта)
        if resumed:
            print(f"♻️ Досчёт: {len(resumed)} из {num_chunks} чанков уже готовы (кэш), "
                  f"досчитываем остальные")
            await _safe_notify(
                notify,
                f"♻️ Досчёт: {len(resumed)} из {num_chunks} ч. уже готовы — "
                f"считаю остальные")

        for chunk_idx, (chunk_messages, start_idx, end_idx) in enumerate(chunks, 1):
            # Маркер прогресса для дежурства: честная длинная работа доказывает,
            # что жива, между чанками (сессия 12). Best-effort, ран не роняет.
            if self.PROGRESS_HOOK is not None:
                try:
                    self.PROGRESS_HOOK()
                except Exception:
                    pass
            if stop_due_to_quota or stop_due_to_overload or stop_due_to_payment:
                if stop_due_to_payment:
                    reason = (f"нехватки денег на {provider_label}: резерв под "
                              f"потолок ответа не покрыт балансом")
                    reason_short = "нет денег на API"
                elif stop_due_to_quota:
                    reason = "исчерпания квоты API"
                    reason_short = "квота API"
                else:
                    reason = (f"затяжной перегрузки сервера ({provider_label}, "
                              f"{_format_pause_sec(self.SERVER_OVERLOAD_PAUSE_SEC)} "
                              f"ожидания не помогли)")
                    reason_short = "перегрузка сервера"
                skipped_msg = f"⚠️ Чанк пропущен: обработка остановлена после {reason}"
                chunk_summaries.append((start_idx, end_idx, skipped_msg, True))
                errors_count += 1
                await _safe_notify(
                    notify,
                    f"📦 Чанк {chunk_idx}/{num_chunks} — пропуск "
                    f"(остановка: {reason_short})")
                continue

            if (chunk_idx - 1) in resumed:
                # Готово в прошлой попытке: в API не ходим, токены приплюсовываем.
                cached_text, cached_usage = resumed[chunk_idx - 1]
                print(f"\n♻️ Чанк {chunk_idx} из {num_chunks} взят из кэша "
                      f"(сообщения {start_idx}-{end_idx}, без запроса к API)")
                for _k in ('prompt_tokens', 'completion_tokens',
                           'thinking_tokens', 'total_tokens'):
                    total_usage[_k] += (cached_usage or {}).get(_k, 0)
                chunk_summaries.append((start_idx, end_idx, cached_text, False))
                continue

            chunk_size = len(chunk_messages)
            print(f"\n📦 Обработка чанка {chunk_idx} из {num_chunks} ({chunk_size} сообщений: {start_idx}-{end_idx})")

            # Формируем JSON для текущего чанка
            optimized_structure = build_optimized_json_structure(chunk_messages, chat_id_str)
            messages_json = json.dumps(optimized_structure, ensure_ascii=False)

            # Примечание: Размер чанка уже проверен в split_messages_by_chars()
            # Эта проверка здесь на всякий случай
            if len(messages_json) > max_chars:
                print(f"   ⚠️  Чанк слишком большой ({len(messages_json)} символов), используем ограничение")

            user_content = safe_str(f'Данные сообщений для анализа (JSON):\n\n{messages_json}')

            # Санитизация: удаляем NULL bytes которые могут быть проблемой
            user_content = user_content.replace('\x00', '')

            request_params = {
                'model': actual_model,
                'messages': [
                    {'role': 'system', 'content': system_content},
                    {'role': 'user', 'content': user_content}
                ],
                'temperature': active_temperature,
                'max_completion_tokens': output_max_tokens
            }

            if reasoning_effort is not None:
                request_params['reasoning_effort'] = reasoning_effort

            total_chars = len(system_content) + len(user_content)
            print(f"   📊 Размер запроса: {total_chars:,} символов")

            # Отправляем запрос
            try:
                response = await self.execute_gemini_request(request_params,
                                                        notify=notify)

                chunk_summary = _first_choice_text(response)

                # Проверяем, что ответ содержит саммари, а не JSON
                if not is_valid_summary(chunk_summary):
                    print(f"   ⚠️  Ответ содержит JSON вместо текста, повторяем с усиленным промптом...")
                    # Диагностика (шаг 1 лечения JSON-ответов): сохраняем сырой
                    # первый ответ, чтобы видеть реальную форму ответа модели.
                    # Только непустой текст: для пустоты есть своя ветка ниже,
                    # файл со строкой 'None' диагностической ценности не имеет.
                    # Папка html_reports/ в .gitignore — наружу не утечёт.
                    if chunk_summary and str(chunk_summary).strip():
                        try:
                            dbg_dir = 'html_reports'
                            if not os.path.exists(dbg_dir):
                                os.makedirs(dbg_dir)
                            dbg_name = (f"debug_raw_{chat_id_str}_chunk{chunk_idx}_"
                                        f"{start_idx}-{end_idx}_"
                                        f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
                            dbg_path = os.path.join(dbg_dir, dbg_name)
                            with open(dbg_path, 'w', encoding='utf-8') as dbg_f:
                                dbg_f.write(f"model={actual_model} chunk={chunk_idx} "
                                            f"messages={start_idx}-{end_idx}\n\n")
                                dbg_f.write(str(chunk_summary))
                            print(f"   🔍 Сырой ответ сохранён: {dbg_path}")
                        except Exception as dbg_err:
                            print(f"   ⚠️  Не удалось сохранить сырой ответ: {dbg_err}")
                    # Добавляем усиленную инструкцию в промпт
                    enhanced_system = system_content + "\n\nВАЖНО: Верни ТОЛЬКО текстовое саммари в виде обычного текста. НЕ возвращай JSON, НЕ используй кодовые блоки ```json. Пиши непосредственно текст."
                    request_params['messages'] = [
                        {'role': 'system', 'content': enhanced_system},
                        {'role': 'user', 'content': user_content}
                    ]

                    # Retry с усиленным промптом
                    retry_valid_count = 0
                    max_valid_retries = 2
                    validation_passed = False
                    while retry_valid_count <= max_valid_retries:
                        try:
                            response = await self.execute_gemini_request(
                                request_params, notify=notify)
                            chunk_summary = _first_choice_text(response)
                            if is_valid_summary(chunk_summary):
                                print(f"   ✅ Валидация пройдена после retry {retry_valid_count}")
                                validation_passed = True
                                break
                            retry_valid_count += 1
                            print(f"   ⚠️  Повторная попытка валидации {retry_valid_count}/{max_valid_retries}...")
                        except Exception as retry_valid_error:
                            print(f"   ⚠️  Ошибка при retry: {retry_valid_error}")
                            break

                    # Если валидация так и не прошла - применяем очистку
                    if not validation_passed:
                        print(f"   ⚠️  Все retry исчерпаны, применяем очистку ответа...")
                        chunk_summary = clean_summary_response(chunk_summary)
                        print(f"   ✅ Ответ очищен и сконвертирован в текст")

                # Пустой ответ (content=None: модель вернула только служебные
                # токены или пустой choice) — это ошибка чанка, а не успех:
                # иначе None упадёт ниже в dedupe/join и убьёт весь анализ
                # после всех успешных чанков. Ошибка уходит в обычный добой.
                if not chunk_summary or not str(chunk_summary).strip():
                    error_msg = _empty_response_error(
                        actual_model, response,
                        f" (чанк {chunk_idx}, сообщения {start_idx}-{end_idx})")
                    print(f"   {error_msg}")
                    await _safe_notify(
                        notify,
                        f"📦 Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")
                    chunk_summaries.append((start_idx, end_idx, error_msg, True))
                    total_usage['errors'].append(error_msg)
                    errors_count += 1
                    if chunk_idx < num_chunks:
                        print(f"   ⏳ Пауза {self.CHUNK_DELAY_SECONDS} секунд перед следующим чанком...")
                        await asyncio.sleep(self.CHUNK_DELAY_SECONDS)
                    continue

                print(f"   ✅ Чанк {chunk_idx} обработан успешно")

                # Собираем статистику токенов
                chunk_usage = {'prompt_tokens': 0, 'completion_tokens': 0,
                               'thinking_tokens': 0, 'total_tokens': 0}
                if hasattr(response, 'usage'):
                    usage = response.usage
                    prompt_tokens = usage.prompt_tokens if hasattr(usage, 'prompt_tokens') else 0
                    completion_tokens = usage.completion_tokens if hasattr(usage, 'completion_tokens') else 0
                    chunk_total = usage.total_tokens if hasattr(usage, 'total_tokens') else 0
                    # total_tokens включает мышление, completion_tokens — нет.
                    thinking_tokens = max(0, chunk_total - prompt_tokens - completion_tokens)

                    total_usage['prompt_tokens'] += prompt_tokens
                    total_usage['completion_tokens'] += completion_tokens
                    total_usage['thinking_tokens'] += thinking_tokens
                    total_usage['total_tokens'] += chunk_total
                    chunk_usage = {'prompt_tokens': prompt_tokens,
                                   'completion_tokens': completion_tokens,
                                   'thinking_tokens': thinking_tokens,
                                   'total_tokens': chunk_total}

                    print(
                        f"   📊 Токены чанка {chunk_idx}: промпт {prompt_tokens:,} + "
                        f"ответ {completion_tokens:,} + мышление {thinking_tokens:,} = "
                        f"{chunk_total:,}"
                    )

                chunk_summaries.append((start_idx, end_idx, chunk_summary, False))
                fresh_texts[chunk_idx - 1] = chunk_summary
                fresh_usages[chunk_idx - 1] = chunk_usage

            except AuthenticationError as e:
                api_message = extract_api_error_message(e)
                # Дословный текст Google, если он есть; шаблон — фолбэк.
                text = format_api_error_diagnostic(e)
                error_msg = (f"❌ {text}" if text
                             else f"❌ Ошибка доступа к API: {api_message}")
                print(f"   {error_msg}")
                await _safe_notify(
                    notify,
                    f"📦 Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")
                chunk_summaries.append((start_idx, end_idx, error_msg, True))
                total_usage['errors'].append(error_msg)
                errors_count += 1

            except APIStatusError as e:
                status_code = getattr(e, 'status_code', 'неизвестен')
                api_message = extract_api_error_message(e)
                if is_payment_required_error(api_message) or status_code == 402:
                    text = format_api_error_diagnostic(e, 'HTTP 402')
                    error_msg = (f"❌ Баланс {provider_label} не покрывает резерв "
                                 f"под ответ: {text}" if text
                                 else f"❌ Баланс {provider_label} не покрывает "
                                      f"резерв под ответ (HTTP 402).")
                elif status_code == 429:
                    diag = format_quota_diagnostic(e)
                    error_msg = (f"❌ Ошибка API ({diag})" if diag
                                 else f"❌ Ошибка API (HTTP {status_code}): {api_message}")
                else:
                    # Дословный текст Google, если он есть; шаблон — фолбэк.
                    tag = ('503' if is_server_overloaded(api_message)
                           else f'HTTP {status_code}')
                    text = format_api_error_diagnostic(e, tag)
                    error_msg = (f"❌ {text}" if text
                                 else f"❌ Ошибка API (HTTP {status_code}): {api_message}")
                print(f"   {error_msg}")
                await _safe_notify(
                    notify,
                    f"📦 Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")
                chunk_summaries.append((start_idx, end_idx, error_msg, True))
                total_usage['errors'].append(error_msg)
                errors_count += 1

                if status_code == 402 or is_payment_required_error(api_message):
                    stop_due_to_payment = True
                    print("   ⛔ Обработка следующих чанков остановлена: баланс "
                          "провайдера не покрывает резерв под ответ")
                elif is_quota_exceeded_error(api_message):
                    stop_due_to_quota = True
                    print("   ⛔ Обработка следующих чанков остановлена: исчерпана квота API")
                elif is_server_overloaded(api_message):
                    # Затяжной 503 (пауза SERVER_OVERLOAD_PAUSE_SEC на чанке
                    # не помогла): остальные чанки упрутся в тот же шторм —
                    # не ждём на каждый, гасим сразу.
                    stop_due_to_overload = True
                    print("   ⛔ Обработка следующих чанков остановлена: затяжная перегрузка сервера")

            except Exception as e:
                error_msg = f"❌ Ошибка: {type(e).__name__}: {e}"
                print(f"   {error_msg}")
                await _safe_notify(
                    notify,
                    f"📦 Чанк {chunk_idx}/{num_chunks} — {_short_err(error_msg)}")
                chunk_summaries.append((start_idx, end_idx, error_msg, True))
                total_usage['errors'].append(error_msg)
                errors_count += 1

            # Пауза между запросами (кроме последнего чанка; взятые из кэша
            # запросов не делали — им пауза не нужна).
            if chunk_idx < num_chunks and (chunk_idx - 1) not in resumed:
                print(f"   ⏳ Пауза {self.CHUNK_DELAY_SECONDS} секунд перед следующим чанком...")
                await asyncio.sleep(self.CHUNK_DELAY_SECONDS)

        # Добой битых чанков (вариант C): секундный всплеск перегрузки к этому
        # моменту обычно проходит — по одной попытке после короткой паузы.
        # Каждый чанк добивается отдельно однопроходным режимом (рекурсия
        # всегда в 1 чанк, повтора внутри повтора нет). Добиваем только
        # genuine-ошибки API (текст с ❌; пропуски после стоп-флагов не трогаем)
        # и только без стоп-флагов: квоту, нехватку денег и затяжной шторм
        # паузой не лечат, а каждый 503 жжёт дневной лимит.
        failed_for_redrive = [
            i for i, (_, _, text, is_err) in enumerate(chunk_summaries)
            if is_err and isinstance(text, str) and text.startswith('❌')
        ]
        if (failed_for_redrive and not stop_due_to_quota
                and not stop_due_to_overload and not stop_due_to_payment):
            print(f"\n🔁 Добой {len(failed_for_redrive)} битых чанков "
                  f"(пауза {self.CHUNK_REDRIVE_PAUSE_SEC}с, по одному)...")
            await _safe_notify(
                notify,
                f"🔁 Добой {len(failed_for_redrive)} бит. ч. "
                f"(пауза {self.CHUNK_REDRIVE_PAUSE_SEC}с)…")
            if self.PROGRESS_HOOK is not None:
                try:
                    self.PROGRESS_HOOK()
                except Exception:
                    pass
            await asyncio.sleep(self.CHUNK_REDRIVE_PAUSE_SEC)
            for n, list_idx in enumerate(failed_for_redrive):
                start_idx, end_idx, old_error, _ = chunk_summaries[list_idx]
                chunk_messages = next(
                    (c[0] for c in chunks if c[1] == start_idx and c[2] == end_idx), None)
                if chunk_messages is None:
                    print(f"   ⚠️ Добой пропущен: чанк {start_idx}-{end_idx} не найден")
                    continue
                if n > 0:
                    await asyncio.sleep(self.CHUNK_DELAY_SECONDS)
                print(f"\n📦 Добой чанка (сообщения {start_idx}-{end_idx})")
                healed, healed_usage = await self.create_summary(
                    [(chunk_messages, start_idx, end_idx)],
                    chat_id_str, model=model, use_reasoning=use_reasoning,
                    notify=notify,
                )
                if healed and not healed.startswith('❌'):
                    chunk_summaries[list_idx] = (start_idx, end_idx, healed, False)
                    errors_count -= 1
                    try:
                        total_usage['errors'].remove(old_error)
                    except ValueError:
                        pass
                    if healed_usage:
                        total_usage['prompt_tokens'] += healed_usage.get('prompt_tokens', 0)
                        total_usage['completion_tokens'] += healed_usage.get('completion_tokens', 0)
                        total_usage['thinking_tokens'] += healed_usage.get('thinking_tokens', 0)
                        total_usage['total_tokens'] += healed_usage.get('total_tokens', 0)
                        fresh_usages[list_idx] = {
                            k: healed_usage.get(k, 0) for k in
                            ('prompt_tokens', 'completion_tokens',
                             'thinking_tokens', 'total_tokens')}
                    else:
                        fresh_usages[list_idx] = {'prompt_tokens': 0, 'completion_tokens': 0,
                                                  'thinking_tokens': 0, 'total_tokens': 0}
                    fresh_texts[list_idx] = healed
                    print(f"   ✅ Добой удался: чанк {start_idx}-{end_idx} досчитан")
                    await _safe_notify(
                        notify, f"✅ Добой: чанк {start_idx}-{end_idx} досчитан")
                else:
                    print(f"   ⚠️ Добой не помог, оставляем ошибку чанка {start_idx}-{end_idx}")
                    await _safe_notify(
                        notify, f"⚠️ Добой не помог: чанк {start_idx}-{end_idx}")

        # ═══════════════════════════════════════════════════════════════
        # Объединение саммари всех чанков
        # ═══════════════════════════════════════════════════════════════
        print(f"\n✅ Обработано {num_chunks} чанков")
        print(
            f"   📊 Токены (итог): промпт {total_usage['prompt_tokens']:,} + "
            f"ответ {total_usage['completion_tokens']:,} + "
            f"мышление {total_usage['thinking_tokens']:,} = "
            f"{total_usage['total_tokens']:,}"
        )
        if errors_count > 0:
            print(f"   ⚠️  Ошибок при обработке: {errors_count}")

        # Дедупликация тем, задвоенных перехлёстом соседних чанков
        # (один контроль на пару чанков, не более одного удаления на пару).
        chunk_summaries = dedupe_topics_across_chunks(chunk_summaries)

        # Глобальная сортировка тем по важности ПОСЛЕ склейки: границы
        # чанков — техническая нарезка под вход модели, а не смысловая
        # граница, поэтому темы всех неошибочных частей складываются
        # в один список и упорядочиваются один раз по полному множеству
        # сообщений. Ошибочные части — не темы, идут следом без изменений.
        lookup_all = build_message_lookup(chunks)
        topic_fragments = []
        error_sections = []
        for start_idx, end_idx, summary_text, is_error in chunk_summaries:
            if is_error:
                error_sections.append((start_idx, end_idx, summary_text))
            elif summary_text and str(summary_text).strip():
                topic_fragments.extend(
                    b for b in str(summary_text).split('\n---\n') if b.strip())

        # Формируем объединенный текст
        combined_parts = []
        combined_parts.append(f"📊 Обработано {total_messages} сообщений в {num_chunks} частях")
        if errors_count > 0:
            combined_parts.append(f"⚠️ Внимание: {errors_count} из {num_chunks} частей обработаны с ошибками")
        combined_parts.append("")

        if topic_fragments:
            combined_parts.append(
                '\n---\n'.join(rank_topic_blocks(topic_fragments, lookup_all)))
            combined_parts.append("")

        for err_idx, (start_idx, end_idx, summary_text) in enumerate(error_sections, 1):
            combined_parts.append("═══════════════════════════════════════")
            combined_parts.append(f"ЧАСТЬ {err_idx} (сообщения {start_idx}-{end_idx}): ⚠️ ОШИБКА")
            combined_parts.append("═══════════════════════════════════════")
            combined_parts.append(summary_text)
            combined_parts.append("")

        combined_summary = "\n".join(combined_parts)

        # Досчёт: кладём удачные чанки попытки в кэш (следующий повтор той же
        # команды возьмёт их без запросов). Промах кэша позже — полный пересчёт.
        if resume_key:
            self.resume_cache_store(resume_key, chunks, fresh_texts, fresh_usages)
        if detail is not None:
            detail.extend((s, e, bool(err)) for s, e, _t, err in chunk_summaries)

        return combined_summary, total_usage

    # ═══════════════════════════════════════════════════════════════════
    # ОБЫЧНЫЙ РЕЖИМ: все сообщения в одном запросе
    # ═══════════════════════════════════════════════════════════════════

    chunk_messages, start_idx, end_idx = chunks[0]

    # Формируем JSON
    optimized_structure = build_optimized_json_structure(chunk_messages, chat_id_str)
    messages_json = json.dumps(optimized_structure, ensure_ascii=False)

    # Проверяем размер и при необходимости ограничиваем
    if len(messages_json) > max_chars:
        print(f"⚠️  Данных слишком много ({len(messages_json)} символов)")
        print(f"   Максимум для модели {actual_model}: {max_chars} символов")

        # Защита от деления на ноль и слишком маленьких данных
        if len(messages_json) < 100:
            print("⚠️ Слишком мало данных для анализа")
            return "❌ Недостаточно данных для анализа", None

        ratio = max_chars / len(messages_json)
        limit = int(total_messages * ratio * 0.95)

        print(f"   📌 Решение: Берем последние {limit} сообщений (самые актуальные)")
        print(f"   ⚠️  ПОТЕРЯ ДАННЫХ: {total_messages - limit} старых сообщений не попадут в анализ")
        print(f"   💡 Рекомендация: уменьшите период анализа (например /analyze 12h вместо 24h)")

        chunk_messages_limited = chunk_messages[-limit:]
        optimized_structure = build_optimized_json_structure(chunk_messages_limited, chat_id_str)
        messages_json = json.dumps(optimized_structure, ensure_ascii=False)

    try:
        user_content = safe_str(f'Данные сообщений для анализа (JSON):\n\n{messages_json}')

        # Санитизация: удаляем NULL bytes которые могут быть проблемой
        user_content = user_content.replace('\x00', '')

        request_params = {
            'model': actual_model,
            'messages': [
                {'role': 'system', 'content': system_content},
                {'role': 'user', 'content': user_content}
            ],
            'temperature': active_temperature,
            'max_completion_tokens': output_max_tokens
        }

        if reasoning_effort is not None:
            request_params['reasoning_effort'] = reasoning_effort

        total_chars = len(system_content) + len(user_content)
        print(f"   📊 Размер запроса: {total_chars:,} символов")

        estimated_time = max(30, total_chars // 500)
        if estimated_time > 60:
            print(f"   ⏱️  Ожидаемое время обработки: ~{estimated_time} сек")
            print(f"   ⏳ Пожалуйста, подождите...")

        # Отправляем запрос
        response = await self.execute_gemini_request(request_params, notify=notify)

        summary = _first_choice_text(response)

        # Проверяем, что ответ содержит саммари, а не JSON
        if not is_valid_summary(summary):
            print("   ⚠️  Ответ содержит JSON вместо текста, применяем очистку...")
            summary = clean_summary_response(summary)
            print("   ✅ Ответ очищен и сконвертирован в текст")

        # Пустой ответ (content=None) — честная ошибка, а не успех:
        # иначе None упадёт у вызывателя на .startswith/.
        if not summary or not str(summary).strip():
            return (_empty_response_error(actual_model, response), None)

        # Порядок тем по важности (тот же ранкер, что и в многочанковом
        # пути; здесь множество сообщений — единственный чанк).
        summary = sort_topics_in_summary_text(
            summary, build_message_lookup([(chunk_messages, start_idx, end_idx)]))

        print("✅ Выжимка успешно создана")

        # Собираем статистику использования токенов
        usage_info = None
        if hasattr(response, 'usage'):
            usage = response.usage
            prompt_tokens = usage.prompt_tokens if hasattr(usage, 'prompt_tokens') else 0
            completion_tokens = usage.completion_tokens if hasattr(usage, 'completion_tokens') else 0
            total_tokens = usage.total_tokens if hasattr(usage, 'total_tokens') else 0
            usage_info = {
                'prompt_tokens': prompt_tokens,
                'completion_tokens': completion_tokens,
                # total_tokens включает мышление, completion_tokens — нет.
                'thinking_tokens': max(0, total_tokens - prompt_tokens - completion_tokens),
                'total_tokens': total_tokens
            }
            print(f"   📊 Использовано токенов:")
            print(f"      Промпт: {usage_info['prompt_tokens']}")
            print(f"      Ответ: {usage_info['completion_tokens']}")
            print(f"      Мышление: {usage_info['thinking_tokens']}")
            print(f"      Всего: {usage_info['total_tokens']}")

        return summary, usage_info

    except AuthenticationError as e:
        # Дословный текст Google, если он есть; шаблон — только фолбэк.
        text = format_api_error_diagnostic(e)
        error_msg = (f"❌ {text}" if text
                     else "❌ Ошибка доступа к Google AI Studio: "
                          "ключ недействителен или доступ ограничен.")
        print(error_msg)
        print(f"   Модель: {actual_model}")
        print(f"   Размер данных: {len(messages_json)} символов")
        print(f"   Тип ошибки: {type(e).__name__}")

        # Подробный traceback для отладки
        import traceback
        print("   Подробная трассировка:")
        traceback.print_exc()

        return error_msg, None
    except APIStatusError as e:
        status_code = getattr(e, 'status_code', None)
        if status_code == 401:
            error_msg = "❌ Ошибка доступа к Google AI Studio: ключ недействителен или доступ ограничен."
        elif status_code == 402:
            # OpenRouter: резерв под вход + потолок ответа больше баланса.
            # Шаблон «оплата Google» тут врал: провайдер может быть любой.
            text = format_api_error_diagnostic(e, 'HTTP 402')
            error_msg = (f"❌ Баланс {provider_label} не покрывает резерв "
                         f"под ответ: {text}" if text
                         else f"❌ Баланс {provider_label} не покрывает "
                              f"резерв под ответ (HTTP 402).")
        else:
            code_text = status_code if status_code is not None else "неизвестен"
            if status_code == 429:
                # Какая квота и когда сброс — прямо в текст для топика:
                # иначе дневной и поминутный 429 неразличимы.
                diag = format_quota_diagnostic(e)
                error_msg = (f"❌ Ошибка Google AI Studio ({diag})." if diag
                             else f"❌ Ошибка Google AI Studio (HTTP {code_text}).")
            else:
                # Все прочие статусы: дословный текст ответа Google, если он
                # есть; шаблон — только фолбэк (единый путь с 503).
                tag = '503' if is_server_overloaded(str(e)) else f'HTTP {code_text}'
                text = format_api_error_diagnostic(e, tag)
                error_msg = (f"❌ {text}" if text
                             else f"❌ Ошибка Google AI Studio (HTTP {code_text}).")

        print(error_msg)
        print(f"   Модель: {actual_model}")
        print(f"   Размер данных: {len(messages_json)} символов")
        print(f"   Тип ошибки: {type(e).__name__}")
        if status_code is not None:
            print(f"   HTTP статус: {status_code}")

        # Подробный traceback для отладки
        import traceback
        print("   Подробная трассировка:")
        traceback.print_exc()

        return error_msg, None
    except Exception as e:
        error_msg = f"❌ Ошибка при создании выжимки ({type(e).__name__}): {e}"
        print(error_msg)
        print(f"   Модель: {actual_model}")
        print(f"   Размер данных: {len(messages_json)} символов")
        print(f"   Тип ошибки: {type(e).__name__}")

        # Подробный traceback для отладки (в stdout: в журнале Actions
        # виден целиком, в отличие от stderr-варианта print_exc).
        import traceback
        print("   Подробная трассировка:")
        print(traceback.format_exc())

        return error_msg, None


def estimate_chunk_request_chars(self, chunk_messages):
    """
    Грубая оценка размера одного AI-запроса в символах.
    Нужна только для пользовательской оценки времени ожидания.
    """
    messages_chars = sum(estimate_message_json_size(msg) for msg in chunk_messages)
    prompt_chars = len(self.ANALYSIS_PROMPT) if self.ANALYSIS_PROMPT else 0
    # Запас на JSON-обертку, system/user роли и служебные поля.
    overhead_chars = 2500
    return prompt_chars + messages_chars + overhead_chars


def estimate_total_ai_processing_seconds(self, chunks, use_ai=True, use_html_export=True,
                                           thinking=False):
    """
    Консервативная оценка полного времени анализа:
    AI-обработка чанков + паузы между чанками + публикация результатов.

    Калибровка по прод-замеру 2026-10-04 (1505 сообщений, 8 чанков, thinking=medium):
    факт 26 мин против 7:48 по старой формуле. Разница — генерация при thinking
    (~2 мин/чанк вместо 45 сек) и ретраи при перегрузке/квоте Gemini
    (паузы 10с+20с + ротации ключей, ~30 сек бюджета на чанк).
    Загрузка сообщений из Telegram и финальная склейка сюда не входят.
    """
    if not use_ai or not chunks:
        return 0

    ai_seconds = 0
    for chunk_messages, _, _ in chunks:
        request_chars = self.estimate_chunk_request_chars(chunk_messages)
        # Генерация при thinking заметно медленнее; без thinking хватает старой эвристики.
        gen_per_chunk = 120 if thinking else 45
        gen_divisor = 800 if thinking else 2000
        retry_budget_per_chunk = 30
        ai_seconds += (max(gen_per_chunk, request_chars // gen_divisor)
                       + retry_budget_per_chunk)

    chunk_pause_seconds = max(0, len(chunks) - 1) * self.CHUNK_DELAY_SECONDS
    publish_pause_seconds = max(0, len(chunks) - 1) * 4
    publish_overhead_seconds = 10 if use_html_export else 5

    return ai_seconds + chunk_pause_seconds + publish_pause_seconds + publish_overhead_seconds
